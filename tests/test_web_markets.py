"""The UI uses the selected market for preview, coverage and download jobs."""

import json
from datetime import date

import pandas as pd
import pytest

from simtradedata.market_update import save
from simtradedata.web import market_daily, operations
from simtradedata.web.jobs import JobManager
from simtradedata.web.plans import validate_request
from simtradedata.writers.duckdb_writer import DuckDBWriter

MARKETS = [("cn", "600000.SS"), ("us", "AAPL.US"), ("de", "SAP.DE"), ("tw", "2330.TW"), ("hk", "0700.HK")]


@pytest.fixture(autouse=True)
def market_catalogues(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "settings_path", lambda: tmp_path / "user" / "settings.json")
    for market, symbol in MARKETS[1:]:
        save(tmp_path / "user" / "market-downloads" / market / "catalogue.json", {
            "observed_at": pd.Timestamp.now(tz="UTC").isoformat(),
            "securities": [{"symbol": symbol, "first_trade_ms": None}],
        })


def request(market, symbols=None):
    return {"market": market, "dataset": "daily", "mode": "auto", "start_date": "2026-11-19",
            "end_date": "2026-11-20", "symbols": symbols or []}


@pytest.mark.parametrize("market,symbol", MARKETS)
def test_request_accepts_each_market_without_accepting_other_symbols(market, symbol):
    assert validate_request(request(market, [symbol]))["symbols"] == [symbol]
    with pytest.raises(ValueError, match="所选市场"):
        validate_request(request(market, ["AAPL.US" if market == "cn" else "600000.SS"]))


@pytest.mark.parametrize("market,symbol", MARKETS[1:])
def test_preview_and_coverage_keep_legacy_database_outside_extensions(tmp_path, monkeypatch, market, symbol):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    manager = JobManager(tmp_path)
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_market_data("600000.SS", pd.DataFrame({"open": [1.], "high": [1.], "low": [1.],
            "close": [1.], "volume": [100], "money": [100.]}, index=pd.to_datetime(["2026-11-20"])))
    plan = manager.preview(request(market, [symbol]))
    assert plan["work_pending"] and plan["existing_records"] == 0
    assert not (tmp_path / f"{market}.duckdb").exists()
    with DuckDBWriter(str(tmp_path / f"{market}.duckdb")) as writer:
        writer.write_market_data(symbol, pd.DataFrame({"open": [2., 2.], "high": [2., 2.], "low": [2., 2.],
            "close": [2., 2.], "volume": [100, 100], "money": [None, None]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"])))
    coverage = manager.overview("2026-11-19", "2026-11-20", [symbol], market=market)
    assert coverage["market"] == market and coverage["datasets"][0]["records"] == 0
    assert coverage["datasets"][1]["key"] == 'legacy_daily'
    assert coverage["datasets"][1]["records"] == 2
    assert manager.preview(request(market, [symbol]))["work_pending"]


@pytest.mark.parametrize("market,symbol", MARKETS[1:])
def test_download_uses_selected_extension_with_range_and_progress(tmp_path, monkeypatch, market, symbol):
    monkeypatch.setattr(market_daily, "settings_path", lambda: tmp_path / "user-config" / "settings.json")
    calls, events = [], []
    monkeypatch.setattr(market_daily, 'completed_session', lambda market: date(2026, 11, 20))

    def download(selected_symbol, selected_market, start, end, directory):
        calls.append((selected_symbol, selected_market, start, end, directory))
        return {'manifest': {'rows': 2}}

    monkeypatch.setattr('simtradedata.extensions.download_foreign', download)
    result = market_daily.run(tmp_path, request(market, [symbol]), lambda **event: events.append(event))
    assert result["written"] == 2 and result["validation"]["status"] == "pass"
    assert calls == [(symbol, market, '2026-11-19', '2026-11-20', tmp_path / 'extensions' / market)]
    assert events[-1]["completed"] == events[-1]["total"] == 1


def test_market_recommendation_rejects_unknown_market(tmp_path):
    with pytest.raises(ValueError, match="市场"):
        JobManager(tmp_path).recommendation("daily", [], market="xx")


def test_regional_quality_errors_do_not_report_up_to_date(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "hk.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume) VALUES ('0700.HK','2026-11-20',1,0.5,1,1,100)")
    plan = JobManager(tmp_path).preview(request("hk", ['0700.HK']))
    assert plan["work_pending"]
    legacy = market_daily.coverage(tmp_path, 'hk', '2026-11-19', '2026-11-20')['datasets'][1]
    assert legacy['null_fields'] == [{'field': 'OHLCV', 'missing': 1}]


def test_complete_legacy_security_still_requires_extension_download(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "hk.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume) VALUES ('0700.HK','2026-11-20',1,1,1,1,100)")
        writer.write_stock_metadata(pd.DataFrame({"symbol": ["0700.HK"], "listed_date": ["2026-11-20"]}))
    plan = JobManager(tmp_path).preview(request("hk", ["0700.HK"]))
    assert plan["work_pending"] and plan['data_category'] == 'extension'


def test_unknown_listing_date_does_not_hide_missing_session(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "hk.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume) VALUES ('0700.HK','2026-11-20',1,1,1,1,100)")
    manager = JobManager(tmp_path)
    plan = manager.preview(request("hk", ["0700.HK"]))
    assert plan["work_pending"]
    data = manager.overview("2026-11-19", "2026-11-20", ["0700.HK"], market="hk")
    assert data["datasets"][0]["missing_dates"] is None
    assert data["datasets"][1]["missing_dates"] == ["2026-11-19"]


def test_one_complete_security_cannot_hide_another_leading_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        frame = pd.DataFrame({"open": [1., 1.], "high": [1., 1.], "low": [1., 1.],
                              "close": [1., 1.], "volume": [100, 100]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"]))
        writer.write_market_data("AAPL.US", frame)
        writer.write_market_data("MSFT.US", frame.iloc[[-1]])
    plan = JobManager(tmp_path).preview(request("us", ["AAPL.US", "MSFT.US"]))
    assert plan["work_pending"]


def test_full_market_extension_requires_explicit_securities(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    save(tmp_path / "user" / "market-downloads" / "us" / "catalogue.json", {
        "observed_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "securities": [{"symbol": "AAPL.US"}, {"symbol": "MSFT.US"}]})
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        frame = pd.DataFrame({"open": [1., 1.], "high": [1., 1.], "low": [1., 1.],
                              "close": [1., 1.], "volume": [100, 100]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"]))
        writer.write_market_data("AAPL.US", frame)
    with pytest.raises(ValueError, match='扩展'):
        JobManager(tmp_path).preview(request("us"))


def test_historical_weekend_download_uses_last_completed_session(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 27))
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        frame = pd.DataFrame({"open": [1., 1.], "high": [1., 1.], "low": [1., 1.],
                              "close": [1., 1.], "volume": [100, 100]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"]))
        writer.write_market_data("AAPL.US", frame)
    body = {**request("us", ["AAPL.US"]), "end_date": "2026-11-22"}
    calls = []
    monkeypatch.setattr('simtradedata.extensions.download_foreign',
                        lambda symbol, market, start, end, directory: calls.append(end) or {'manifest': {'rows': 2}})
    assert JobManager(tmp_path).preview(body)["work_pending"]
    assert market_daily.run(tmp_path, body, lambda **event: None)['validation']['status'] == 'pass'
    assert calls == ['2026-11-20']


@pytest.mark.parametrize("market,symbol", MARKETS[1:])
def test_background_operation_writes_only_selected_extension(tmp_path, monkeypatch, market, symbol):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    monkeypatch.setattr(market_daily, "settings_path", lambda: tmp_path / "user" / "settings.json")
    events = []
    monkeypatch.setattr(operations, "emit", lambda **event: events.append(event))

    def download(selected_symbol, selected_market, start, end, directory):
        from simtradedata.extensions import _publish_kline
        frame = pd.DataFrame({'date': pd.to_datetime(['2026-11-19', '2026-11-20']),
                              'open': 2., 'high': 2., 'low': 2., 'close': 2., 'volume': 100., 'money': float('nan')})
        return _publish_kline(frame, selected_symbol, start, pd.Timestamp(end), directory,
                              selected_market, 'security', 'test', 'shares')

    monkeypatch.setattr('simtradedata.extensions.download_foreign', download)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request(market, [symbol])))
    assert operations.main([str(tmp_path), str(path)]) == 0
    assert not (tmp_path / "cn.duckdb").exists()
    assert not (tmp_path / f'{market}.duckdb').exists()
    assert (tmp_path / 'extensions' / market / symbol / '1d/bars.parquet').is_file()
    assert events[-1]["result"]["validation"]["status"] == "pass"
    assert events[-1]["result"]["written"] == 2
