"""Rebuild US financials from an official SEC bulk snapshot, with a backup.

Usage: python -m scripts.repair_us_valuation --facts-archive companyfacts.zip --ticker-map company_tickers_exchange.json --quote-dir <Yahoo-quote-receipts> --output <audit-directory>
The snapshot must be downloaded from SEC's documented XBRL bulk endpoint.
"""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import uuid
import zipfile

import duckdb
import pandas as pd

from simtradedata.fetchers.sec_facts import _cached_payload, _valid_quote, _write_json, ordinary_share_unit, security_names, valuation_from_facts
from simtradedata.utils.process_lock import ProcessLock
from simtradedata.writers.duckdb_writer import DuckDBWriter


def _sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _fundamentals_in_window(fundamentals, first_date, last_date):
    if fundamentals.empty:
        return fundamentals
    published = pd.to_datetime(fundamentals.publ_date)
    preceding = published[published < first_date]
    baseline = preceding.max() if not preceding.empty else first_date
    return fundamentals[(published >= baseline) & (published <= last_date)]


def _stage(task):
    symbol, cik, database, archive, output, share_unit_verified = task
    output = Path(output)
    with zipfile.ZipFile(archive) as source:
        raw = source.read(f"CIK{cik:010d}.json")
    payload = json.loads(raw)
    # Some official bulk records omit the redundant CIK field. The validated
    # archive member name still identifies the issuer.
    if int(payload.get("cik", cik)) != cik:
        raise ValueError("SEC snapshot issuer identity mismatch")
    with duckdb.connect(database, read_only=True) as conn:
        prices = conn.execute("SELECT date,close,volume FROM stocks WHERE symbol=? ORDER BY date", [symbol]).fetchdf().set_index("date")
        actions = conn.execute("SELECT date,1+allotted_ps AS ratio,bonus_ps FROM exrights WHERE symbol=? AND allotted_ps!=0 ORDER BY date", [symbol]).fetchdf()
    prices = prices[prices.close.gt(0) & prices.volume.ge(0)]
    splits = pd.Series(actions.ratio.to_numpy(), index=pd.DatetimeIndex(actions.date))
    splits.attrs["unverified_dates"] = actions.loc[actions.bonus_ps.ne(0), "date"].tolist()
    valuation, fundamentals = valuation_from_facts(payload, prices if share_unit_verified else prices.iloc[:0], splits)
    fundamentals = _fundamentals_in_window(fundamentals, prices.index.min(), prices.index.max())
    valuation.to_parquet(output / f"{symbol}-valuation.parquet")
    fundamentals.to_parquet(output / f"{symbol}-fundamentals.parquet")
    # Preserve the exact company response, also reusable by the normal downloader.
    raw_path = output / f"CIK{cik:010d}.json"
    raw_path.write_bytes(raw)
    return dict(symbol=symbol, cik=cik, valuation_rows=len(valuation), fundamentals_rows=len(fundamentals),
                last_valuation=str(valuation.index.max().date()) if len(valuation) else None,
                sha256=hashlib.sha256(raw).hexdigest(), source_file=raw_path.name)


def _publish_repair(database, output, report):
    cache = Path(database).parent / "us_facts"
    cache.mkdir(exist_ok=True)
    prepared = Path(report["source_root"])
    artifacts = report.get("artifacts")
    if not artifacts:
        raise ValueError("Publication requires an expected source artifact manifest")
    for name, digest in artifacts.items():
        source = prepared / name
        if not source.is_file() or _sha(source) != digest:
            raise ValueError(f"Prepared artifact missing or hash mismatch: {source}")
    payloads = {name.removesuffix(".receipt.json") + ".json" if name.endswith(".receipt.json") else name for name in artifacts}
    for payload in sorted(payloads):
        names = (payload, Path(payload).with_suffix(".receipt.json").name)
        if any(name not in artifacts for name in names):
            raise ValueError("Publication requires complete payload/receipt pairs")
        path = cache / payload
        with ProcessLock(str(path.with_suffix(path.suffix + ".lock")), blocking=True, exit_on_contention=False):
            receipt_path = path.with_suffix(".receipt.json")
            staged_receipt = json.loads((prepared / names[1]).read_text())
            current = _cached_payload(path, receipt_path, staged_receipt.get("url"), max_age=None)
            if isinstance(current, dict):
                staged = json.loads((prepared / payload).read_text())
                identity = "symbol" if payload.endswith(".quote.json") else "cik" if payload.startswith("CIK") else None
                if identity == "symbol":
                    same_identity = _valid_quote(current, payload.removesuffix(".quote.json")) and current.get(identity) == staged.get(identity)
                elif identity == "cik":
                    expected_cik = int(payload.removeprefix("CIK").removesuffix(".json"))
                    same_identity = current.get("cik", expected_cik) == expected_cik and isinstance(current.get("facts"), dict)
                else:
                    same_identity = current.get("fields") == staged.get("fields") and isinstance(current.get("data"), list)
                current_time = pd.Timestamp(json.loads(receipt_path.read_text())["retrieved_at_utc"])
                staged_time = pd.Timestamp(staged_receipt.get("retrieved_at_utc"))
                if same_identity and (pd.isna(staged_time) or current_time > staged_time):
                    continue
            for name in names:
                source, destination = prepared / name, cache / name
                temporary = destination.with_name(destination.name + "." + uuid.uuid4().hex + ".tmp")
                try:
                    subprocess.run(["cp", "--reflink=auto", str(source), str(temporary)], check=True)
                    if _sha(temporary) != artifacts[name]:
                        raise ValueError(f"Prepared artifact changed during publication: {source}")
                    temporary.replace(destination)
                finally:
                    temporary.unlink(missing_ok=True)
    report["publication_status"] = "complete"
    with duckdb.connect(str(database)) as conn:
        conn.execute("UPDATE _us_repair_runs SET report=? WHERE run_path=?", [json.dumps(report), str(Path(output).resolve())])
    _write_json(Path(output) / "result.json", report)
    _write_json(Path(database).parent / "us_financial_sources.json", report)
    return report


def publish_repair(database, output):
    with ProcessLock(str(Path(database).parent / ".download_us.lock"), exit_on_contention=False):
        with duckdb.connect(str(database), read_only=True) as conn:
            exists = conn.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_name='_us_repair_runs'").fetchone()[0]
            stored = conn.execute("SELECT report FROM _us_repair_runs WHERE run_path=?", [str(Path(output).resolve())]).fetchone() if exists else None
            latest = conn.execute("SELECT run_path FROM _us_repair_runs ORDER BY committed_at DESC,rowid DESC LIMIT 1").fetchone() if exists else None
        if stored is None:
            raise ValueError("No committed repair is available to resume; use a new output directory to retry an uncommitted repair")
        if latest[0] != str(Path(output).resolve()):
            raise ValueError("This repair is superseded; only the latest committed repair can be published")
        return _publish_repair(database, output, json.loads(stored[0]))


def rebuild(database, archive, ticker_map, quote_dir, output, *, allow_empty=False, snapshot_time=None, security_directory=None):
    output = Path(output).resolve()
    if output.exists():
        raise ValueError("Output already exists; use --resume-publication to publish a committed repair, or a new output directory for a new rebuild")
    quote_dir = Path(quote_dir)
    if not quote_dir.is_dir():
        raise ValueError("quote-dir must be an existing directory of Yahoo quote receipts")
    directory_raw = Path(security_directory).read_bytes() if security_directory is not None else None
    descriptions = security_names(directory_raw) if directory_raw is not None else {}
    quotes = {}
    for path in sorted(quote_dir.glob("batch-*.json")):
        try:
            result = json.loads(path.read_text())["quoteResponse"]["result"]
            if not isinstance(result, list):
                raise ValueError("result must be a list")
            for row in result:
                if not isinstance(row, dict) or not isinstance(row.get("symbol"), str) or not row["symbol"]:
                    raise ValueError("quote identity is missing")
                quotes[row["symbol"]] = row
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ValueError(f"Invalid Yahoo quote receipt: {path}") from exc
    if not quotes:
        raise ValueError("quote-dir contains no usable Yahoo quote receipts")
    if snapshot_time is not None:
        timestamp = pd.Timestamp(snapshot_time)
        if pd.isna(timestamp) or timestamp.tzinfo is None:
            raise ValueError("snapshot-time must include a timezone")
        snapshot_time = timestamp.tz_convert("UTC").isoformat()
    try:
        mapping_raw = Path(ticker_map).read_bytes()
        mapping = json.loads(mapping_raw)
        if not isinstance(mapping, dict):
            raise ValueError("ticker map must be an object")
        fields, data = mapping.get("fields"), mapping.get("data")
        if (not isinstance(fields, list) or not all(isinstance(field, str) for field in fields)
                or len(fields) != len(set(fields)) or not {"ticker", "cik"}.issubset(fields)
                or not isinstance(data, list)):
            raise ValueError("ticker map requires fields and data arrays")
        for record in data:
            if not isinstance(record, list) or len(record) != len(fields):
                raise ValueError("ticker map row does not match its fields")
            row = dict(zip(fields, record))
            if (not isinstance(row["ticker"], str) or not row["ticker"]
                    or type(row["cik"]) is not int or row["cik"] <= 0):
                raise ValueError("ticker map row requires a ticker and positive integer CIK")
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError("Invalid SEC ticker map") from exc
    rows = [dict(zip(mapping["fields"], row)) for row in mapping["data"]]
    output.mkdir(parents=True, exist_ok=False)
    committed = False
    report = {}
    try:
        stage = output / "staged"
        stage.mkdir()
        groups = defaultdict(set)
        tickers = defaultdict(set)
        for row in rows:
            tickers[row["ticker"]].add(row["cik"])
            if re.fullmatch(r"[A-Z]{1,5}(?:[.-][A-Z])?", row["ticker"]):
                groups[row["cik"]].add(row["ticker"])
        archive_snapshot = output / "companyfacts.zip"
        subprocess.run(["cp", "--reflink=auto", str(archive), str(archive_snapshot)], check=True)
        archive_sha = _sha(archive_snapshot)
        if security_directory is not None:
            (output / "nasdaqtraded.txt").write_bytes(directory_raw)
        report = dict(database=str(database), archive=str(Path(archive).resolve()), archive_sha256=archive_sha,
                      archive_snapshot=str(archive_snapshot), source_snapshot_at_utc=snapshot_time,
                      ticker_map_sha256=hashlib.sha256(mapping_raw).hexdigest(),
                      security_directory_sha256=hashlib.sha256(directory_raw).hexdigest() if security_directory is not None else None,
                      results=[], unresolved=[],
                      method="SEC USD 10-K/10-Q facts; filing date + 1 day; latest disclosed shares adjusted for splits; 190-day maximum observation age",
                      limitations=["Common shares are disclosed counts, not an observed daily issuance history.",
                                   "Public float, non-USD accounts, ADR ratios and ambiguous share classes remain unknown.",
                                   "Current ordinary-share descriptions do not verify all historical unit conversions.",
                                   "A full export is required after replacing the unverified historical dataset."])
        with ProcessLock(str(Path(database).parent / ".download_us.lock"), exit_on_contention=False):
            with duckdb.connect(str(database), read_only=True) as reader:
                if Path(str(database) + ".wal").exists():
                    raise RuntimeError("Checkpoint the database before taking the backup")
                backup = output / "us.before.duckdb"
                subprocess.run(["cp", "--reflink=auto", str(database), str(backup)], check=True)
                symbols = [row[0] for row in reader.execute("SELECT DISTINCT symbol FROM stocks ORDER BY symbol").fetchall()]
                report["before"] = {table: reader.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                                    for table in ("stocks", "valuation", "fundamentals")}
                tasks, missing_quotes = [], []
                with zipfile.ZipFile(archive_snapshot) as source:
                    names = set(source.namelist())
                for symbol in symbols:
                    ticker = symbol.removesuffix(".US")
                    candidates = tickers.get(ticker, set())
                    cik = next(iter(candidates)) if len(candidates) == 1 else None
                    reason = None
                    if len(candidates) > 1:
                        reason = "ambiguous SEC issuer mapping"
                    elif not cik or f"CIK{cik:010d}.json" not in names:
                        reason = "no SEC companyfacts issuer mapping"
                    elif (ticker not in quotes or any(not isinstance(quotes[ticker].get(field), str)
                            or not quotes[ticker][field].strip() for field in ("currency", "quoteType"))):
                        missing_quotes.append(symbol)
                        reason = "missing complete Yahoo quote receipt"
                    elif (quotes.get(ticker, {}).get("currency") != "USD"
                          or quotes.get(ticker, {}).get("quoteType") != "EQUITY"):
                        reason = "USD common-equity quote identity not verified"
                    if reason:
                        report["unresolved"].append(dict(symbol=symbol, reason=reason))
                    else:
                        unique_class = groups[cik] == {ticker}
                        unit_verified = unique_class and ordinary_share_unit(quotes[ticker], descriptions.get(ticker))
                        if not unique_class:
                            report["unresolved"].append(dict(symbol=symbol, reason="ambiguous common share classes; issuer fundamentals retained"))
                        if not unit_verified:
                            report["unresolved"].append(dict(symbol=symbol, reason="ordinary share quote unit not verified; issuer fundamentals retained"))
                        tasks.append((symbol, cik, str(database), str(archive_snapshot), str(stage), unit_verified))
                if missing_quotes:
                    raise ValueError("Missing complete Yahoo quote receipts for eligible issuers: " + ", ".join(missing_quotes))
                with ProcessPoolExecutor(max_workers=4) as pool:
                    for number, result in enumerate(pool.map(_stage, tasks, chunksize=1), 1):
                        report["results"].append(result)
                        if not result["valuation_rows"]:
                            report["unresolved"].append(dict(symbol=result["symbol"], reason="no supported dated share/financial observations"))
                        if number % 50 == 0 or number == len(tasks):
                            (output / "progress.json").write_text(json.dumps(report, indent=2))
                            print(f"SEC staged {number}/{len(tasks)}", flush=True)
            if not any(r["valuation_rows"] or r["fundamentals_rows"] for r in report["results"]) and not allow_empty:
                report["status"] = "empty_rebuild_rejected"
                _write_json(output / "result.json", report)
                raise ValueError("Empty financial rebuild rejected; inspect the report and use --allow-empty with a new output directory only if intentional")
            imported = pd.Timestamp.now(tz="UTC").isoformat()
            report["source_root"] = str(stage)
            for result in report["results"]:
                target = stage / result["source_file"]
                _write_json(target.with_suffix(".receipt.json"), dict(
                    url=f'https://data.sec.gov/api/xbrl/companyfacts/CIK{result["cik"]:010d}.json',
                    sha256=result["sha256"], retrieved_at_utc=snapshot_time, imported_at_utc=imported,
                    bulk_archive_sha256=archive_sha))
                quote_path = stage / (result["symbol"] + ".quote.json")
                _write_json(quote_path, quotes[result["symbol"].removesuffix(".US")])
                _write_json(quote_path.with_suffix(".receipt.json"), dict(
                    sha256=_sha(quote_path), source="Yahoo Finance quoteResponse",
                    retrieved_at_utc=None, imported_at_utc=imported))
            target = stage / "tickers.json"
            target.write_bytes(mapping_raw)
            _write_json(target.with_suffix(".receipt.json"), dict(
                url="https://www.sec.gov/files/company_tickers_exchange.json",
                sha256=_sha(target), retrieved_at_utc=None, imported_at_utc=imported))
            report["status"] = "verified_with_explicit_unknowns"
            report["backup"] = str(backup)
            report["publication_status"] = "pending"
            report["artifacts"] = {path.name:_sha(path) for path in stage.glob("*.json")}
            _write_json(output / "prepared-report.json", report)
            # No source/database mutation occurred while staging. Now replace the
            # entire unsafe snapshot; never retain old values where SEC has no fact.
            with DuckDBWriter(str(database)) as writer:
                writer.begin()
                try:
                    for table in ("valuation", "fundamentals"):
                        writer.conn.execute(f"""INSERT INTO data_change_log
                            SELECT '{table}',symbol,date,CURRENT_TIMESTAMP FROM {table}
                            ON CONFLICT(table_name,symbol,date) DO UPDATE SET changed_at=EXCLUDED.changed_at""")
                        writer.conn.execute(f"DELETE FROM {table}")
                    for result in report["results"]:
                        symbol = result["symbol"]
                        writer.write_valuation(symbol, pd.read_parquet(stage / f"{symbol}-valuation.parquet"))
                        writer.write_fundamentals(symbol, pd.read_parquet(stage / f"{symbol}-fundamentals.parquet"))
                    report["after"] = {table: writer.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                                       for table in ("stocks", "valuation", "fundamentals")}
                    if (report["after"]["stocks"] != report["before"]["stocks"]
                            or report["after"]["valuation"] != sum(r["valuation_rows"] for r in report["results"])
                            or report["after"]["fundamentals"] != sum(r["fundamentals_rows"] for r in report["results"])):
                        raise ValueError("Financial replacement row counts do not match staged evidence")
                    if writer.conn.execute("""SELECT count(*) FROM fundamentals
                        WHERE coalesce(TRY_CAST(publ_date AS DATE),try_strptime(publ_date,'%Y%m%d')::DATE) IS NULL
                        OR coalesce(TRY_CAST(publ_date AS DATE),try_strptime(publ_date,'%Y%m%d')::DATE)<date""").fetchone()[0]:
                        raise ValueError("Financial replacement contains invalid publication dates")
                    writer.conn.execute("""CREATE TABLE IF NOT EXISTS _us_repair_runs (
                        run_path VARCHAR PRIMARY KEY,report VARCHAR NOT NULL,committed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )""")
                    writer.conn.execute("INSERT INTO _us_repair_runs(run_path,report) VALUES (?,?)", [str(output), json.dumps(report)])
                    writer.commit()
                    committed = True
                except BaseException:
                    writer.rollback()
                    raise
            _publish_repair(database, output, report)
            print(json.dumps(report["after"]), flush=True)
    except BaseException:
        if not committed and report.get("status") != "empty_rebuild_rejected":
            try:
                with duckdb.connect(str(database), read_only=True) as reader:
                    exists = reader.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_name='_us_repair_runs'").fetchone()[0]
                    committed = bool(exists and reader.execute(
                        "SELECT COUNT(*) FROM _us_repair_runs WHERE run_path=?", [str(output)]).fetchone()[0])
            except (duckdb.Error, OSError):
                # Retain evidence if a commit cannot be safely ruled out.
                committed = True
        if not committed and report.get("status") != "empty_rebuild_rejected":
            shutil.rmtree(output, ignore_errors=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="data/us.duckdb", type=Path)
    parser.add_argument("--facts-archive", type=Path)
    parser.add_argument("--ticker-map", type=Path)
    parser.add_argument("--quote-dir", type=Path)
    parser.add_argument("--security-directory", type=Path, help="Official Nasdaq nasdaqtraded.txt snapshot for ordinary-share unit evidence")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--allow-empty", action="store_true", help="Explicitly permit replacing financial history with an empty result")
    parser.add_argument("--snapshot-time", help="Verified source retrieval time with timezone; unknown times are not treated as fresh cache entries")
    parser.add_argument("--resume-publication", action="store_true", help="Publish a committed repair without replacing financial data again")
    args = parser.parse_args()
    if args.resume_publication:
        publish_repair(args.database.resolve(), args.output)
    else:
        if not all((args.facts_archive, args.ticker_map, args.quote_dir)):
            parser.error("--facts-archive, --ticker-map and --quote-dir are required for a new repair")
        rebuild(args.database.resolve(), args.facts_archive.resolve(), args.ticker_map.resolve(), args.quote_dir, args.output,
                allow_empty=args.allow_empty, snapshot_time=args.snapshot_time, security_directory=args.security_directory)
