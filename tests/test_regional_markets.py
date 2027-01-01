"""Exercise regional markets through the shared routing and export paths."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from scripts.export_parquet import export_metadata
from simtradedata.config.markets import MARKETS
from simtradedata.router.smart_router import SmartRouter
from simtradedata.update_validation import (
    _market_quality_condition,
    _market_trading_dates,
)
from simtradedata.writers.duckdb_writer import DuckDBWriter

REGIONS = [("hk", "0700.HK"), ("tw", "2330.TW"), ("de", "SAP.DE")]


@pytest.mark.parametrize("market,symbol", REGIONS)
def test_daily_router_accepts_regional_symbols(market, symbol):
    frame = pd.DataFrame({"close": [10.]})
    router = SmartRouter()
    calls = []

    def fetch(symbols, start, end):
        calls.append(symbols)
        return {symbol: frame}, {}

    router._fetchers["yfinance"] = SimpleNamespace(fetch_batch_ohlcv=fetch)
    assert router._detect_market(symbol) == market
    assert router.get_daily_bars(symbol, "2026-11-02", "2026-11-03").equals(frame)
    assert calls == [[symbol]]


@pytest.mark.parametrize("market,symbol", REGIONS)
def test_regional_catalogue_and_benchmark_use_route_table(monkeypatch, market, symbol):
    from simtradedata import market_update

    monkeypatch.setattr(market_update, "catalogue", lambda region, cache: [{"symbol": symbol}])
    frame = pd.DataFrame({"close": [10.]})
    router = SmartRouter()
    router._fetchers["yfinance"] = SimpleNamespace(fetch_benchmark=lambda *args, **kwargs: frame)
    assert router.get_stock_list(market) == [symbol]
    assert router.get_index_data(MARKETS[market]["benchmark"], "2026-11-02", "2026-11-03").equals(frame)


@pytest.mark.parametrize("market,symbol", REGIONS)
def test_calendar_uses_regional_sessions(market, symbol):
    # US Thanksgiving is an ordinary session in all three regional markets.
    assert "2026-11-26" not in _market_trading_dates("2026-11-25", "2026-11-27", "us")
    assert "2026-11-26" in _market_trading_dates("2026-11-25", "2026-11-27", market)
    days = SmartRouter().get_trade_calendar("2026-11-25", "2026-11-27", market=market)
    assert "2026-11-26" in set(days.date.astype(str))


@pytest.mark.parametrize("market,symbol", REGIONS)
def test_core_full_delta_and_metadata_exports_keep_market_identity(tmp_path, market, symbol):
    database = tmp_path / f"{market}.duckdb"
    with DuckDBWriter(str(database)) as writer:
        frame = pd.DataFrame({"open": [10., 10., 10.], "high": [11., 11., 11.],
                              "low": [9., 9., 9.], "close": [10.5, 10.5, 10.5],
                              "volume": [1000, 0, 1000], "money": [None, None, None]},
                             index=pd.date_range("2026-11-02", "2026-11-04"))
        writer.write_market_data(symbol, frame)
        writer.write_exrights(symbol, pd.DataFrame({"date": [pd.Timestamp("2026-11-03")],
                                                   "allotted_ps": [1.], "bonus_ps": [.2], "dividend": [.2]}))
        writer.conn.execute("DELETE FROM data_change_log")
        writer.conn.execute("INSERT INTO data_change_log VALUES ('stocks',?,DATE '2026-11-03',CURRENT_TIMESTAMP)", [symbol])
        output = tmp_path / "full"
        writer.export_to_parquet(str(output), market=market)
        delta = tmp_path / "delta"
        writer.export_delta(str(delta), "2026-11-02", "2026-11-04", market=market)
        bad = writer.conn.execute(f"SELECT count(*) FROM stocks s WHERE {_market_quality_condition(writer.conn, market)}").fetchone()[0]
        assert bad == 0
    full = pd.read_parquet(output / "stocks" / f"{symbol}.parquet")
    assert len(full) == 3
    assert full.close.tolist() == [10.5, 10.5, 10.5]
    assert full.high_limit.isna().all() and full.low_limit.isna().all()
    assert full.money.isna().all()
    assert not (output / "fundamentals").exists()
    for directory in (output, delta):
        manifest = json.loads((directory / "manifest.json").read_text())
        assert manifest["market"] == market.upper()
        assert manifest["currency"] == MARKETS[market]["currency"]
        assert manifest["benchmark"] == MARKETS[market]["benchmark"]
        assert "history_id" not in manifest
    delta_rows = pd.read_parquet(delta / "stocks" / f"{symbol}.parquet")
    assert set(delta_rows.date.astype(str)) == {"2026-11-03", "2026-11-04"}
    metadata = tmp_path / "metadata-only"
    export_metadata(str(database), str(metadata), market)
    version = pd.read_parquet(metadata / "metadata" / "version.parquet")
    assert version.start_date.tolist() == ["2026-11-02"]


@pytest.mark.parametrize("market,symbol", REGIONS)
def test_cli_routes_overseas_metadata_to_independent_extensions(tmp_path, market, symbol):
    database = tmp_path / f"{market}.duckdb"
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data(symbol, pd.DataFrame({"open": [10.], "high": [11.], "low": [9.],
                                                       "close": [10.5], "volume": [1000], "money": [None]},
                                                      index=pd.to_datetime(["2026-11-02"])))
    script = Path(__file__).resolve().parents[1] / "scripts" / "export_parquet.py"
    output = tmp_path / "cli"
    result = subprocess.run([sys.executable, str(script), "--market", market, "--db", str(database),
                             "--metadata-only", "--output", str(output)], check=False, capture_output=True, text=True)
    assert result.returncode == 2, result.stderr
    assert "scripts/download_extension.py" in result.stderr
    assert not (output / "metadata" / "version.parquet").exists()


@pytest.mark.skipif(os.name == "nt", reason="Requires Linux shell")
@pytest.mark.parametrize("market,symbol", REGIONS)
def test_daily_pipeline_routes_regions_to_market_updater(tmp_path, market, symbol):
    script = Path(__file__).resolve().parents[1] / "scripts" / "run_daily.sh"
    body = "run_download() {" + script.read_text(encoding="utf-8").split("run_download() {", 1)[1].split("\nrun_pre_release_integrity", 1)[0]
    fake = tmp_path / "python-stub"
    fake.write_text("#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    fake.chmod(0o755)
    env = {**os.environ, "PYTHON": str(fake), "MARKET": market,
           "SIMTRADE_DATA_DIR": str(tmp_path / "project"), "SIMTRADE_DOWNLOAD_CACHE": str(tmp_path / "cache"),
           "DUCKDB_FILE": str(tmp_path / "project" / "data" / f"{market}.duckdb")}
    result = subprocess.run(["bash"], input=body + "\nrun_download\n", env=env,
                            check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == ["-m", "simtradedata.market_update", "--markets", market,
        "--data-dir", str(tmp_path / "project" / "data"), "--cache-dir", str(tmp_path / "cache"),
        "--start-date", "2015-01-01"]
