"""Rebuild US financials from an official SEC bulk snapshot, with a backup.

Usage: python -m scripts.repair_us_valuation --facts-archive companyfacts.zip
       --ticker-map company_tickers_exchange.json --quote-dir <Yahoo quote receipts>
       --output <audit-directory>
The snapshot must be downloaded from SEC's documented XBRL bulk endpoint.
"""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zipfile

import duckdb
import pandas as pd

from simtradedata.fetchers.sec_facts import valuation_from_facts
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
    symbol, cik, database, archive, output = task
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
    valuation, fundamentals = valuation_from_facts(payload, prices, splits)
    fundamentals = _fundamentals_in_window(fundamentals, prices.index.min(), prices.index.max())
    valuation.to_parquet(output / f"{symbol}-valuation.parquet")
    fundamentals.to_parquet(output / f"{symbol}-fundamentals.parquet")
    # Preserve the exact company response, also reusable by the normal downloader.
    raw_path = output / f"CIK{cik:010d}.json"
    raw_path.write_bytes(raw)
    return dict(symbol=symbol, cik=cik, valuation_rows=len(valuation), fundamentals_rows=len(fundamentals),
                last_valuation=str(valuation.index.max().date()) if len(valuation) else None,
                sha256=hashlib.sha256(raw).hexdigest(), source_file=raw_path.name)


def rebuild(database, archive, ticker_map, quote_dir, output):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    stage = output / "staged"
    stage.mkdir()
    mapping = json.loads(Path(ticker_map).read_text())
    rows = [dict(zip(mapping["fields"], row)) for row in mapping["data"]]
    groups = defaultdict(set)
    tickers = defaultdict(set)
    for row in rows:
        tickers[row["ticker"]].add(row["cik"])
        if re.fullmatch(r"[A-Z]{1,5}(?:[.-][A-Z])?", row["ticker"]):
            groups[row["cik"]].add(row["ticker"])
    quotes = {}
    for path in Path(quote_dir).glob("batch-*.json"):
        for row in json.loads(path.read_text())["quoteResponse"]["result"]:
            quotes[row["symbol"]] = row
    archive_sha = _sha(archive)
    report = dict(database=str(database), archive=str(Path(archive).resolve()), archive_sha256=archive_sha,
                  ticker_map_sha256=_sha(ticker_map), results=[], unresolved=[],
                  method="SEC USD 10-K/10-Q facts; filing date + 1 day; latest disclosed shares adjusted for splits; 190-day maximum observation age",
                  limitations=["Common shares are disclosed counts, not an observed daily issuance history.",
                               "Public float, non-USD accounts, ADR ratios and ambiguous share classes remain unknown.",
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
            tasks = []
            with zipfile.ZipFile(archive) as source:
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
                elif groups[cik] != {ticker}:
                    reason = "ambiguous common share classes"
                elif (quotes.get(ticker, {}).get("currency") != "USD"
                      or quotes.get(ticker, {}).get("quoteType") != "EQUITY"):
                    reason = "USD common-equity quote identity not verified"
                if reason:
                    report["unresolved"].append(dict(symbol=symbol, reason=reason))
                else:
                    tasks.append((symbol, cik, str(database), str(archive), str(stage)))
            with ProcessPoolExecutor(max_workers=4) as pool:
                for number, result in enumerate(pool.map(_stage, tasks, chunksize=1), 1):
                    report["results"].append(result)
                    if not result["valuation_rows"]:
                        report["unresolved"].append(dict(symbol=result["symbol"], reason="no supported dated share/financial observations"))
                    if number % 50 == 0 or number == len(tasks):
                        (output / "progress.json").write_text(json.dumps(report, indent=2))
                        print(f"SEC staged {number}/{len(tasks)}", flush=True)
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
                assert report["after"]["stocks"] == report["before"]["stocks"]
                assert report["after"]["valuation"] == sum(r["valuation_rows"] for r in report["results"])
                assert report["after"]["fundamentals"] == sum(r["fundamentals_rows"] for r in report["results"])
                assert writer.conn.execute("""SELECT count(*) FROM fundamentals
                    WHERE coalesce(TRY_CAST(publ_date AS DATE),try_strptime(publ_date,'%Y%m%d')::DATE) IS NULL
                    OR coalesce(TRY_CAST(publ_date AS DATE),try_strptime(publ_date,'%Y%m%d')::DATE)<date""").fetchone()[0] == 0
                writer.commit()
            except BaseException:
                writer.rollback()
                raise
        cache = Path(database).parent / "us_facts"
        cache.mkdir(exist_ok=True)
        retrieved = pd.Timestamp.now(tz="UTC").isoformat()
        for result in report["results"]:
            name = result["source_file"]
            target = cache / name
            subprocess.run(["cp", str(stage / name), str(target)], check=True)
            target.with_suffix(".receipt.json").write_text(json.dumps(dict(
                url=f'https://data.sec.gov/api/xbrl/companyfacts/CIK{result["cik"]:010d}.json',
                sha256=result["sha256"], retrieved_at_utc=retrieved,
                bulk_archive_sha256=archive_sha)))
            quote_path = cache / (result["symbol"] + ".quote.json")
            quote_path.write_text(json.dumps(quotes[result["symbol"].removesuffix(".US")]))
            quote_path.with_suffix(".receipt.json").write_text(json.dumps(dict(
                sha256=_sha(quote_path), source="Yahoo Finance quoteResponse", retrieved_at_utc=retrieved)))
        target = cache / "tickers.json"
        subprocess.run(["cp", str(ticker_map), str(target)], check=True)
        target.with_suffix(".receipt.json").write_text(json.dumps(dict(
            url="https://www.sec.gov/files/company_tickers_exchange.json",
            sha256=_sha(target), retrieved_at_utc=retrieved)))
        report["status"] = "verified_with_explicit_unknowns"
        report["backup"] = str(backup)
        (output / "result.json").write_text(json.dumps(report, indent=2))
        (Path(database).parent / "us_financial_sources.json").write_text(json.dumps(report, indent=2))
        print(json.dumps(report["after"]), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="data/us.duckdb", type=Path)
    parser.add_argument("--facts-archive", required=True, type=Path)
    parser.add_argument("--ticker-map", required=True, type=Path)
    parser.add_argument("--quote-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    rebuild(args.database.resolve(), args.facts_archive.resolve(), args.ticker_map.resolve(), args.quote_dir, args.output)
