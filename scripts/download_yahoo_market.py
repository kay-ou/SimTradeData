"""Build isolated Yahoo starter data for Germany, Taiwan and Hong Kong.

Reuses the existing Yahoo OHLCV, split and metadata fetcher. No SEC financial
history or synthetic valuation is added. Existing output is replaced only after
all requested symbols and the exchange calendar have passed validation.
"""
import argparse
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import exchange_calendars as xc
import numpy as np
import pandas as pd

from simtradedata.fetchers.yfinance_fetcher import YFinanceFetcher
from simtradedata.writers.duckdb_writer import _fill_exer_factors

MARKETS = {
    "DE": {"calendar": "XETR", "currency": "EUR", "timezone": "Europe/Berlin",
           "benchmark": "^GDAXI", "symbols": ["SAP.DE", "SIE.DE", "ALV.DE"]},
    "TW": {"calendar": "XTAI", "currency": "TWD", "timezone": "Asia/Taipei",
           "benchmark": "^TWII", "symbols": ["2330.TW", "2317.TW", "2454.TW"]},
    "HK": {"calendar": "XHKG", "currency": "HKD", "timezone": "Asia/Hong_Kong",
           "benchmark": "^HSI", "symbols": ["0700.HK", "0005.HK", "1299.HK"]},
}


def validate_symbols(market, symbols):
    suffixes = {"DE": (".DE",), "TW": (".TW", ".TWO"), "HK": (".HK",)}[market]
    if not symbols or len(set(symbols)) != len(symbols):
        raise ValueError("A nonempty, unique stock universe is required")
    for symbol in symbols:
        if not symbol.endswith(suffixes) or any(c in symbol for c in "/\\\x00"):
            raise ValueError("Invalid symbol for %s: %s" % (market, symbol))


def completed_session(market, now=None):
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    calendar = xc.get_calendar(MARKETS[market]["calendar"])
    schedule = calendar.schedule.loc[str(now.date() - timedelta(days=35)):str(now.date())]
    closed = schedule[schedule["close"] <= now]
    if closed.empty:
        raise ValueError("No completed exchange session")
    return closed.index[-1].date().isoformat()


def download_market(market, output, start="2015-01-01", symbols=None, fetcher=None, now=None):
    market = market.upper()
    config = MARKETS[market]
    symbols = list(config["symbols"] if symbols is None else symbols)
    validate_symbols(market, symbols)
    end = completed_session(market, now)
    if pd.Timestamp(start) >= pd.Timestamp(end):
        raise ValueError("start must precede the latest completed session")
    calendar = xc.get_calendar(config["calendar"], start=start, end=end)
    sessions = calendar.sessions.tz_localize(None)
    fetcher = fetcher or YFinanceFetcher()
    exclusive_end = (pd.Timestamp(end) + pd.Timedelta(days=1)).date().isoformat()
    bars, _ = fetcher.fetch_batch_ohlcv(symbols, start, exclusive_end)
    benchmark = fetcher.fetch_benchmark(start, exclusive_end, symbol=config["benchmark"])
    if benchmark.empty:
        raise ValueError("Missing benchmark")
    benchmark = benchmark.copy()
    benchmark.index = pd.to_datetime(benchmark.index).tz_localize(None).normalize()
    if benchmark.index.duplicated().any() or not sessions.isin(benchmark.index).all():
        raise ValueError("Incomplete benchmark calendar")
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".yahoo-market-", dir=output.parent) as work:
        prepared = Path(work) / "prepared"
        for directory in ("stocks", "exrights", "metadata"):
            (prepared / directory).mkdir(parents=True)
        metadata = []
        for symbol in symbols:
            frame = bars.get(symbol)
            if frame is None or frame.empty or frame.attrs.get("source_invalid_dates"):
                raise ValueError("Missing or invalid bars: " + symbol)
            frame = frame.copy()
            frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
            if frame.index.duplicated().any() or not np.isfinite(frame[["open", "high", "low", "close"]]).all().all():
                raise ValueError("Invalid bars: " + symbol)
            meta = fetcher.fetch_metadata(symbol)
            if not meta:
                raise ValueError("Missing metadata: " + symbol)
            first = max(pd.Timestamp(start), pd.Timestamp(meta["listed_date"])) if meta.get("listed_date") else pd.Timestamp(start)
            expected = sessions[sessions >= first]
            if not expected.isin(frame.index).all():
                raise ValueError("Incomplete session coverage: " + symbol)
            frame = frame.loc[frame.index.isin(sessions)]
            if market == "TW":
                frame["high_limit"] = frame["preclose"] * 1.1
                frame["low_limit"] = frame["preclose"] * 0.9
            frame.index.name = "date"
            frame.reset_index().to_parquet(prepared / "stocks" / (symbol + ".parquet"), index=False)
            actions = fetcher.fetch_exrights(symbol)
            events = frame.attrs.get("source_actions", [])
            observed = actions.copy()
            if not observed.empty:
                dates = observed["date"] if "date" in observed else observed.index
                observed.index = pd.to_datetime(dates).tz_localize(None).normalize()
                if observed.index.duplicated().any():
                    raise ValueError("Duplicate corporate actions: " + symbol)
            for event in events:
                day = pd.Timestamp(event["date"]).normalize()
                if day not in frame.index:
                    continue
                if observed.empty or day not in observed.index:
                    raise ValueError("Missing corporate actions: " + symbol)
                row = observed.loc[day]
                dividend = float(event.get("dividend", 0.0))
                split = float(event.get("split", 0.0))
                if not np.isclose(float(row.get("dividend", 0.0)), dividend):
                    raise ValueError("Corporate dividend mismatch: " + symbol)
                expected_allotted = split - 1.0 if split else 0.0
                if not np.isclose(float(row.get("allotted_ps", 0.0)), expected_allotted):
                    raise ValueError("Corporate split mismatch: " + symbol)
            if not actions.empty:
                actions = actions.sort_index()
                _fill_exer_factors(actions)
                actions.rename_axis("date").reset_index().to_parquet(
                    prepared / "exrights" / (symbol + ".parquet"), index=False)
            metadata.append({**meta, "currency": config["currency"], "timezone": config["timezone"]})
        pd.DataFrame(metadata).to_parquet(prepared / "metadata" / "stock_metadata.parquet", index=False)
        pd.DataFrame({"date": sessions}).to_parquet(prepared / "metadata" / "trade_days.parquet", index=False)
        benchmark.loc[sessions].rename_axis("date").reset_index().to_parquet(
            prepared / "metadata" / "benchmark.parquet", index=False)
        manifest = {"package_format": "simtrade-data-market-v1", "market": market,
                    "mode": "lite", "version": end, "date_range": {"start": start, "end": end},
                    "currency": config["currency"], "timezone": config["timezone"],
                    "benchmark": config["benchmark"], "symbols": symbols,
                    "capabilities": ["daily", "metadata", "exrights"],
                    "simulation_limits": ["broker-specific fees", "HK board lots", "TW tick rounding"]}
        (prepared / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        previous = Path(work) / "previous"
        if output.exists():
            output.rename(previous)
        try:
            prepared.rename(output)
        except BaseException:
            if previous.exists():
                previous.rename(output)
            raise
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, choices=list(MARKETS))
    parser.add_argument("--output", required=True)
    parser.add_argument("--start-date", default="2015-01-01")
    parser.add_argument("--symbols", help="Comma-separated Yahoo symbols; default is a local starter universe")
    args = parser.parse_args()
    download_market(args.market, args.output, args.start_date,
                    args.symbols.split(",") if args.symbols else None)
