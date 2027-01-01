"""Resume daily updates of stocks and ETFs across the supported markets."""

import argparse
import json
import logging
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from urllib.request import urlopen

import exchange_calendars as xc
import pandas as pd
import yfinance as yf

from simtradedata.config.markets import MARKETS
from simtradedata.daily_import import import_daily
from simtradedata.fetchers.yfinance_fetcher import YFinanceFetcher
from simtradedata.writers.duckdb_writer import DuckDBWriter


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def completed_session(market, now=None):
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    calendar = xc.get_calendar(
        "XSHG" if market == "cn" else MARKETS[market]["calendar"]
    )
    schedule = calendar.schedule.loc[
        str(now.date() - timedelta(days=35)) : str(now.date())
    ]
    closed = schedule[schedule["close"] <= now]
    if closed.empty:
        raise ValueError("No completed trading session")
    return closed.index[-1].date()


def session_on_or_before(market, day):
    day = pd.Timestamp(day).date()
    calendar = xc.get_calendar(MARKETS[market]["calendar"],
                               start=str(day - timedelta(days=35)), end=str(day + timedelta(days=35)))
    return calendar.date_to_session(str(day), direction="previous").date()


def effective_end(market, requested=None):
    closed = completed_session(market)
    return session_on_or_before(market, min(closed, pd.Timestamp(requested).date())) if requested else closed


def market_sessions(market, start, end):
    first, last = pd.Timestamp(start).date(), pd.Timestamp(end).date()
    if first > last:
        return pd.DatetimeIndex([])
    calendar = xc.get_calendar(MARKETS[market]["calendar"],
                               start=str(first - timedelta(days=35)), end=str(last + timedelta(days=35)))
    return calendar.sessions_in_range(str(first), str(last))


def valid_symbol(symbol, market, kind):
    import re

    patterns = {
        "us": r"[A-Z]{1,6}(?:-[A-Z])?",
        "hk": r"\d{4}\.HK",
        "tw": r"\d{4}\.(TW|TWO)" if kind == "EQUITY" else r"\d{4,6}[A-Z]?\.(TW|TWO)",
        "de": r"[A-Z0-9][A-Z0-9.-]*\.DE",
    }
    return bool(isinstance(symbol, str) and re.fullmatch(patterns[market], symbol))


def taiwan_companies():
    import re

    result = {}
    sources = [
        (
            "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
            "TW",
            "公司代號",
            "公司簡稱",
            "上市日期",
        ),
        (
            "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
            "TWO",
            "SecuritiesCompanyCode",
            "CompanyAbbreviation",
            "DateOfListing",
        ),
    ]
    for url, suffix, code_field, name_field, date_field in sources:
        with urlopen(url, timeout=60) as response:
            rows = json.load(response)
        for row in rows:
            code = str(row.get(code_field, "")).strip()
            if not re.fullmatch(r"\d{4}", code):
                continue
            day = str(row.get(date_field, "")).strip()
            epoch = None
            if re.fullmatch(r"\d{8}", day):
                epoch = int(pd.Timestamp(day, tz="Asia/Taipei").timestamp() * 1000)
            symbol = code + "." + suffix
            result[symbol] = {
                "symbol": symbol,
                "name": row.get(name_field),
                "kind": "EQUITY",
                "currency": "TWD",
                "first_trade_ms": epoch,
            }
    if not result:
        raise ValueError("Official Taiwan company lists were empty")
    return result


def catalogue_current(stored):
    observed = pd.Timestamp(stored.get("observed_at", "1970-01-01"))
    observed = observed.tz_localize("UTC") if observed.tzinfo is None else observed.tz_convert("UTC")
    return timedelta(0) <= pd.Timestamp.now(tz="UTC") - observed < timedelta(days=1)


def catalogue(market, cache, refresh=False):
    path = Path(cache) / "catalogue.json"
    if path.is_file():
        stored = json.loads(path.read_text(encoding="utf-8"))
        if not refresh and catalogue_current(stored) and market == "tw" and not stored.get("official_companies"):
            merged = {row["symbol"]: row for row in stored["securities"]}
            merged.update(taiwan_companies())
            stored.update(
                securities=sorted(merged.values(), key=lambda item: item["symbol"]),
                official_companies=True,
            )
            save(path, stored)
        if not refresh and catalogue_current(stored):
            return stored["securities"]
    config = MARKETS[market]
    securities = {}
    for kind, query_type in (("EQUITY", yf.EquityQuery), ("ETF", yf.ETFQuery)):
        query = query_type(
            "and",
            [
                query_type("eq", ["region", config["region"]]),
                query_type("is-in", ["exchange", *config["exchanges"]]),
            ],
        )
        offset = 0
        while True:
            response = None
            for attempt in range(3):
                try:
                    response = yf.screen(
                        query, size=250, offset=offset, sortField="ticker", sortAsc=True
                    )
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(attempt + 1)
            quotes = response.get("quotes", [])
            total = response.get("total")
            if not isinstance(total, int) or total < 0:
                raise ValueError("Catalogue did not declare its size")
            if not quotes:
                if offset < total:
                    raise ValueError("Catalogue pagination stopped before completion")
                break
            for quote in quotes:
                symbol = quote.get("symbol")
                if quote.get("quoteType") != kind or not valid_symbol(
                    symbol, market, kind
                ):
                    continue
                code = symbol + ".US" if market == "us" else symbol
                securities[code] = {
                    "symbol": code,
                    "name": quote.get("longName") or quote.get("shortName"),
                    "kind": kind,
                    "currency": quote.get("currency"),
                    "first_trade_ms": quote.get("firstTradeDateMilliseconds"),
                }
            offset += len(quotes)
            if offset >= total:
                break
            time.sleep(0.2)
    if not securities:
        raise ValueError("No supported stocks or ETFs found")
    if market == "tw":
        securities.update(taiwan_companies())
    result = sorted(securities.values(), key=lambda item: item["symbol"])
    save(
        path,
        {
            "observed_at": pd.Timestamp.now(tz="UTC").isoformat(),
            "market": market,
            "securities": result,
            "historical_universe_verified": False,
            "official_companies": market == "tw",
        },
    )
    return result


def update_market(market, data_dir, cache_dir, start="2015-01-01", batch_size=25,
                  end_date=None, symbols=None, progress_callback=None):
    config = MARKETS[market]
    cache = Path(cache_dir) / market
    cache.mkdir(parents=True, exist_ok=True)
    calendar_end = effective_end(market, end_date)
    if pd.Timestamp(start).date() > calendar_end:
        return {"market": market, "start": start, "end": str(calendar_end), "status": "completed",
                "completed": {}, "failed": {}, "written_rows": 0, "run_written_rows": 0,
                "missing_dates": {}, "minutes_downloaded": False}
    securities = catalogue(market, cache)
    if any(item.get('kind') not in {'EQUITY', 'ETF'} for item in securities):
        securities = catalogue(market, cache, refresh=True)
    catalogue_types = [{'symbol': item['symbol'], 'security_type': item['kind']} for item in securities]
    if symbols:
        unknown = set(symbols) - {item["symbol"] for item in securities}
        if unknown:
            securities = catalogue(market, cache, refresh=True)
            unknown = set(symbols) - {item["symbol"] for item in securities}
        if unknown:
            raise ValueError("所选证券不在此市场目录中：" + ", ".join(sorted(unknown)))
        securities = [item for item in securities if item["symbol"] in symbols]
    else:
        securities = [item for item in securities if item['kind'] == 'EQUITY']
    def publish(event):
        print(json.dumps(event), flush=True)
        if progress_callback:
            progress_callback(event)
    fetcher = YFinanceFetcher()
    prices = ["open", "high", "low", "close"]
    probe = fetcher.fetch_benchmark(
        str(calendar_end - timedelta(days=35)),
        str(calendar_end + timedelta(days=1)),
        symbol=config["benchmark"],
    )
    probe = probe.loc[
        probe[prices].notna().all(axis=1) & probe[prices].gt(0).all(axis=1)
    ]
    if probe.empty:
        raise ValueError("No completed daily data published by the source")
    end = session_on_or_before(market, min(calendar_end, probe.index.max().date()))
    if end < pd.Timestamp(start).date():
        raise ValueError("No daily data published within the requested range")
    exclusive = (end + timedelta(days=1)).isoformat()
    writer = DuckDBWriter(str(Path(data_dir) / f"{market}.duckdb"))
    writer.write_stock_metadata(pd.DataFrame(catalogue_types))
    state_path = cache / "update.json"
    previous = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    report = {
        "market": market,
        "start": start,
        "end": str(end),
        "calendar_end": str(calendar_end),
        "securities": len(securities),
        "written_rows": previous.get("written_rows", 0),
        "run_written_rows": 0,
        "completed": {},
        "failed": {} if end == calendar_end else {
            "daily_freshness": f"Source daily data published only through {end}; requested completed session is {calendar_end}"
        },
        "previous_failures": {
            **previous.get("previous_failures", {}), **previous.get("failed", {})
        },
        "rejected_dates": previous.get("rejected_dates", {}),
        "source_notes": {
            **previous.get("source_notes", {}),
            **{
                s: detail
                for s, detail in previous.get("failed", {}).items()
                if detail.startswith("Source returned")
            },
        },
        "source": "yfinance",
        "minutes_downloaded": False,
    }
    try:
        ranges = {
            symbol: (first, last)
            for symbol, first, last in
            writer.conn.execute(
                "SELECT symbol,min(date),max(date) FROM stocks GROUP BY symbol"
            ).fetchall()
        }
        latest = {symbol: dates[1] for symbol, dates in ranges.items()}
        stored_listing = dict(writer.conn.execute("SELECT symbol,listed_date FROM stock_metadata").fetchall())
        expected = expected_securities(writer.conn, market, start, end,
                                       symbols=[item["symbol"] for item in securities], catalogue_rows=securities)
        gaps = missing_daily_dates(writer.conn, market, start, end, securities=expected)
        groups = defaultdict(list)
        metadata = []
        for item in securities:
            symbol = item["symbol"]
            epoch = item["first_trade_ms"]
            listed = (
                pd.Timestamp(epoch, unit="ms", tz="UTC")
                .tz_convert(config["timezone"])
                .date()
                if epoch
                else listing_day(stored_listing.get(symbol))
            )
            metadata.append(
                {
                    "symbol": symbol,
                    "stock_name": item["name"],
                    "security_type": item['kind'],
                    "listed_date": str(listed) if epoch else stored_listing.get(symbol),
                }
            )
            first = download_start(start, listed, ranges.get(symbol))
            rejected = [pd.Timestamp(day).date() for day in report["rejected_dates"].get(symbol, [])
                        if pd.Timestamp(start).date() <= pd.Timestamp(day).date() <= end]
            missing = [gaps[symbol]] if symbol in gaps else []
            if rejected or missing:
                first = min(first, *rejected, *missing)
            if first > end:
                report["completed"][symbol] = str(latest.get(symbol, listed))
                continue
            groups[first.isoformat()[:7] + "-01"].append(symbol)
        writer.write_stock_metadata(pd.DataFrame(metadata))
        pending = sum(len(items) for items in groups.values())
        publish(
                {
                    "market": market,
                    "stage": "daily",
                    "securities": len(securities),
                    "pending": pending,
                }
        )
        batch_number = 0
        empty_batches = 0
        for first, group_symbols in sorted(groups.items()):
            for offset in range(0, len(group_symbols), batch_size):
                batch = group_symbols[offset : offset + batch_size]
                data, _ = fetcher.fetch_batch_ohlcv(batch, first, exclusive, workers=4)
                frames = []
                actions = []
                for symbol in batch:
                    frame = data.get(symbol)
                    if frame is not None:
                        frame = frame.loc[(frame.index >= pd.Timestamp(start)) & (frame.index <= pd.Timestamp(end))]
                    if frame is None or frame.empty:
                        report["failed"][symbol] = "No usable daily bars returned"
                        continue
                    invalid = frame.attrs.get("source_invalid_dates", [])
                    if invalid:
                        report["source_notes"][
                            symbol
                        ] = f"Source returned {len(invalid)} invalid trading dates"
                    observed_actions = frame.attrs.get("source_actions", [])
                    for event in observed_actions:
                        actions.append(
                            {
                                "symbol": symbol,
                                "date": event["date"],
                                "dividend": event.get("dividend", 0.0),
                                "bonus_ps": event.get("dividend", 0.0),
                                "allotted_ps": (
                                    event["split"] - 1 if event.get("split") else 0.0
                                ),
                            }
                        )
                    frame = frame.copy().rename_axis("date").reset_index()
                    frame["date"] = (
                        pd.to_datetime(frame["date"])
                        .dt.tz_localize(None)
                        .dt.normalize()
                    )
                    frame["symbol"] = symbol
                    frame["money"] = float("nan")
                    returned = set(frame["date"].dt.date.astype(str))
                    unresolved = (set(report["rejected_dates"].get(symbol, [])) | set(invalid)) - returned
                    report["rejected_dates"][symbol] = sorted(unresolved)
                    frames.append(frame)
                    report["completed"][symbol] = str(frame["date"].max().date())
                    if frame["date"].max().date() < end:
                        report["failed"][
                            symbol
                        ] = "Source does not reach the latest completed session"
                if frames:
                    empty_batches = 0
                    batch_dir = cache / "batches" / f"{first}-{batch_number:05d}"
                    batch_dir.mkdir(parents=True, exist_ok=True)
                    pd.concat(frames, ignore_index=True).to_parquet(
                        batch_dir / "daily.parquet", index=False
                    )
                    save(
                        batch_dir / "report.json",
                        {
                            "source": "yfinance",
                            "period": "day",
                            "observed_at": pd.Timestamp.now(tz="UTC").isoformat(),
                            "datasets": {"daily": {"status": "validated"}},
                        },
                    )
                    imported = import_daily(
                        writer.db_path, batch_dir / "daily.parquet", "yfinance", market
                    )
                    report["written_rows"] += imported["inserted_rows"]
                    report["run_written_rows"] += imported["inserted_rows"]
                    if actions:
                        action_frame = pd.DataFrame(actions)
                        for symbol, frame in action_frame.groupby("symbol"):
                            writer.write_exrights(symbol, frame.drop(columns="symbol"))
                else:
                    empty_batches += 1
                batch_number += 1
                save(state_path, report)
                publish(
                        {
                            "market": market,
                            "completed": len(report["completed"]),
                            "failed": len(report["failed"]),
                            "written_rows": report["written_rows"],
                        }
                )
                if empty_batches >= 3 and len(batch) >= batch_size:
                    raise RuntimeError(
                        "Three empty batches; stop and resume after the source recovers"
                    )
                time.sleep(0.3)
        benchmark = fetcher.fetch_benchmark(
            start, exclusive, symbol=config["benchmark"]
        )
        benchmark = benchmark.loc[
            benchmark[prices].notna().all(axis=1) & benchmark[prices].gt(0).all(axis=1)
        ]
        if not benchmark.empty:
            writer.write_benchmark(benchmark)
        else:
            report["failed"][config["benchmark"]] = "Benchmark unavailable"
        writer.write_trade_days(
            pd.DataFrame(
                {"date": market_sessions(market, start, end).tz_localize(None), "is_trading_day": True}
            )
        )
        report["missing_dates"] = {
            symbol: str(day) for symbol, day in missing_daily_dates(writer.conn, market, start, end, securities=expected).items()
        }
        report["invalid_dates"] = {
            symbol: str(day) for symbol, day in writer.conn.execute("""
                SELECT symbol,min(date) FROM stocks WHERE date BETWEEN ? AND ?
                AND symbol IN (SELECT unnest(?::VARCHAR[])) AND (
                    open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL OR volume IS NULL
                    OR NOT isfinite(open) OR NOT isfinite(high) OR NOT isfinite(low) OR NOT isfinite(close)
                    OR NOT isfinite(volume) OR least(open,high,low,close)<=0 OR volume<0
                    OR high<greatest(open,close,low) OR low>least(open,close,high))
                GROUP BY symbol
            """, [start, calendar_end, [item["symbol"] for item in securities]]).fetchall()
        }
        for symbol in report["completed"]:
            rejected = any(pd.Timestamp(start).date() <= pd.Timestamp(day).date() <= calendar_end
                           for day in report["rejected_dates"].get(symbol, []))
            if symbol in report["missing_dates"] or rejected:
                report["failed"][symbol] = "Source still has missing or rejected daily dates"
        for symbol in report["invalid_dates"]:
            report["failed"][symbol] = "Stored daily quotes still have invalid OHLCV fields"
        report["status"] = "partial" if report["failed"] else "completed"
        save(state_path, report)
        return report
    finally:
        writer.close()


def listing_day(value):
    if value in (None, ""):
        return None
    text = str(value)
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def expected_securities(connection, market, start, end, symbols=None, catalogue_rows=()):
    """Build per-security listing bounds from the requested universe and stored metadata."""
    bounds = {}
    tables = {row[0] for row in connection.execute("SHOW TABLES").fetchall()}
    if "stocks" in tables:
        bounds.update({symbol: [None, None] for (symbol,) in connection.execute("SELECT DISTINCT symbol FROM stocks").fetchall()})
    if "stock_metadata" in tables:
        columns = {row[0] for row in connection.execute("DESCRIBE stock_metadata").fetchall()}
        listed = "listed_date" if "listed_date" in columns else "NULL"
        exited = "de_listed_date" if "de_listed_date" in columns else "NULL"
        for symbol, first, last in connection.execute(f"SELECT symbol,{listed},{exited} FROM stock_metadata").fetchall():
            bounds[symbol] = [listing_day(first), listing_day(last)]
    for item in catalogue_rows:
        symbol = item["symbol"]
        bounds.setdefault(symbol, [None, None])
        if item.get("first_trade_ms"):
            bounds[symbol][0] = pd.Timestamp(item["first_trade_ms"], unit="ms", tz="UTC").tz_convert(MARKETS[market]["timezone"]).date()
    selected = list(symbols) if symbols is not None else sorted({item["symbol"] for item in catalogue_rows} if catalogue_rows else bounds)
    if symbols is None:
        funds = {item['symbol'] for item in catalogue_rows if item.get('kind') == 'ETF'}
        if 'stock_metadata' in tables and 'security_type' in columns:
            funds.update(row[0] for row in connection.execute("SELECT symbol FROM stock_metadata WHERE lower(security_type)='etf'").fetchall())
        selected = [symbol for symbol in selected if symbol not in funds]
    first, last = pd.Timestamp(start).date(), pd.Timestamp(end).date()
    rows = []
    for symbol in selected:
        listed, exited = bounds.get(symbol, [None, None])
        rows.append({"symbol": symbol, "first_date": max(first, listed) if listed else first,
                     "last_date": min(last, exited - timedelta(days=1)) if exited else last})
    return pd.DataFrame(rows, columns=["symbol", "first_date", "last_date"])


def missing_daily_dates(connection, market, start, end, securities=None):
    """Find leading, interior and trailing session gaps for each intended security."""
    end = session_on_or_before(market, end)
    if pd.Timestamp(start).date() > end:
        return {}
    sessions = pd.DataFrame({"date": market_sessions(market, start, end).tz_localize(None).date})
    securities = expected_securities(connection, market, start, end) if securities is None else securities
    if securities.empty:
        return {}
    connection.register("expected_sessions", sessions)
    connection.register("expected_securities", securities)
    try:
        return dict(connection.execute("""SELECT r.symbol,min(c.date) FROM expected_securities r JOIN expected_sessions c
            ON c.date BETWEEN r.first_date AND r.last_date
        WHERE NOT EXISTS (SELECT 1 FROM stocks s WHERE s.symbol=r.symbol AND s.date=c.date)
        GROUP BY r.symbol""").fetchall())
    finally:
        connection.unregister("expected_sessions")
        connection.unregister("expected_securities")


def download_start(start, listed, stored):
    """Backfill a recent-only sample before switching to incremental updates."""
    expected = max(pd.Timestamp(start).date(), listed) if listed else pd.Timestamp(start).date()
    if stored is None or stored[0] > expected + timedelta(days=7):
        return expected
    return max(expected, stored[1] + timedelta(days=1))


def update_cn(data_dir, start):
    from simtradedata.web.operations import update_daily
    from simtradedata.web.plans import build_plan

    request = {
        "dataset": "daily",
        "mode": "auto",
        "start_date": start,
        "end_date": str(completed_session("cn")),
        "symbols": [],
    }
    plan = build_plan(data_dir, request)
    # A recent stock quote does not prove that all ETF dates are current.
    result = update_daily(data_dir, plan)
    return {
        "market": "cn",
        "end": request["end_date"],
        "status": "partial" if result["failed_units"] else "completed",
        **result,
    }


def _download_extensions(market, data_dir, start, symbols):
    from simtradedata.web.market_daily import run
    from simtradedata.web.plans import validate_request
    request = validate_request({'market': market, 'dataset': 'daily', 'mode': 'auto',
        'start_date': start, 'end_date': str(completed_session(market)),
        'symbols': [symbol.strip() for symbol in symbols]})
    result = run(data_dir, request, lambda **event: print(json.dumps(event), flush=True))
    return {'status': 'partial' if result['failed_units'] else 'completed', **result}


def main(argv=None):
    from simtradedata.utils.paths import get_data_path, get_project_root

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=get_data_path())
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--markets", default="cn")
    parser.add_argument("--symbols", help="Comma-separated overseas extension symbols; required for overseas markets")
    parser.add_argument("--start-date", default="2015-01-01")
    args = parser.parse_args(argv)
    logging.getLogger("simtradedata.fetchers.yfinance_fetcher").setLevel(
        logging.CRITICAL
    )
    if args.cache_dir.resolve().is_relative_to(get_project_root()):
        parser.error("Keep download caches outside the source repository")
    markets = args.markets.split(",")
    if not markets or any(market not in {*MARKETS, "cn"} for market in markets):
        parser.error("Expected cn,us,hk,tw,de market codes")
    if any(market != 'cn' for market in markets) and (len(markets) != 1 or not args.symbols):
        parser.error('Overseas extensions require one market and explicit --symbols')
    if args.symbols and markets == ['cn']:
        parser.error('Use download_extension.py for selected domestic ETFs')
    args.data_dir.mkdir(parents=True, exist_ok=True)
    summary_path = args.cache_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    for state_path in args.cache_dir.glob("*/update.json"):
        summary[state_path.parent.name] = json.loads(state_path.read_text(encoding="utf-8"))
    for market in markets:
        try:
            summary[market] = (
                update_cn(args.data_dir, args.start_date)
                if market == "cn"
                else _download_extensions(market, args.data_dir, args.start_date, args.symbols.split(','))
            )
        except Exception as error:  # noqa: BLE001
            summary[market] = {"status": "failed", "reason": str(error)}
            print(json.dumps({"market": market, **summary[market]}), flush=True)
        save(args.cache_dir / "summary.json", summary)
    return (
        0
        if all(summary[market].get("status") == "completed" for market in markets)
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
