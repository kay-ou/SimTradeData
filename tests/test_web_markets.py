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
def test_preview_and_coverage_use_selected_database(tmp_path, monkeypatch, market, symbol):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    manager = JobManager(tmp_path)
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_market_data("600000.SS", pd.DataFrame({"open": [1.], "high": [1.], "low": [1.],
            "close": [1.], "volume": [100], "money": [100.]}, index=pd.to_datetime(["2026-11-20"])))
    plan = manager.preview(request(market))
    assert plan["work_pending"] and plan["existing_records"] == 0
    assert not (tmp_path / f"{market}.duckdb").exists()
    with DuckDBWriter(str(tmp_path / f"{market}.duckdb")) as writer:
        writer.write_market_data(symbol, pd.DataFrame({"open": [2., 2.], "high": [2., 2.], "low": [2., 2.],
            "close": [2., 2.], "volume": [100, 100], "money": [None, None]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"])))
    coverage = manager.overview("2026-11-19", "2026-11-20", market=market)
    assert coverage["market"] == market and coverage["datasets"][0]["records"] == 2
    assert not manager.preview(request(market))["work_pending"]


@pytest.mark.parametrize("market,symbol", MARKETS[1:])
def test_download_reuses_updater_with_selected_range_and_progress(tmp_path, monkeypatch, market, symbol):
    monkeypatch.setattr(market_daily, "settings_path", lambda: tmp_path / "user-config" / "settings.json")
    calls, events = [], []

    def update(selected, directory, cache, start, **kwargs):
        calls.append((selected, directory, cache, start, kwargs))
        kwargs["progress_callback"]({"stage": "daily", "securities": 1})
        kwargs["progress_callback"]({"completed": 1, "written_rows": 2})
        return {"run_written_rows": 2, "completed": {symbol: "2026-11-20"}, "failed": {}, "end": "2026-11-20"}

    monkeypatch.setattr(market_daily, "update_market", update)
    result = market_daily.run(tmp_path, request(market, [symbol]), lambda **event: events.append(event))
    assert result["written"] == 2 and result["validation"]["status"] == "fail"
    selected, directory, cache, start, options = calls[0]
    assert selected == market and directory == tmp_path and start == "2026-11-19"
    assert cache == tmp_path / "user-config" / "market-downloads"
    assert options["end_date"] == "2026-11-20" and options["symbols"] == [symbol]
    assert events[-1]["completed"] == events[-1]["total"] == 1


def test_market_recommendation_rejects_unknown_market(tmp_path):
    with pytest.raises(ValueError, match="市场"):
        JobManager(tmp_path).recommendation("daily", [], market="xx")


def test_regional_quality_errors_do_not_report_up_to_date(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "hk.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume) VALUES ('0700.HK','2026-11-20',1,0.5,1,1,100)")
    plan = JobManager(tmp_path).preview(request("hk"))
    assert plan["work_pending"] and plan["update_summary"]["quality_issues"] == 1


def test_known_listing_date_excludes_pre_listing_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "hk.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume) VALUES ('0700.HK','2026-11-20',1,1,1,1,100)")
        writer.write_stock_metadata(pd.DataFrame({"symbol": ["0700.HK"], "listed_date": ["2026-11-20"]}))
    plan = JobManager(tmp_path).preview(request("hk", ["0700.HK"]))
    assert not plan["work_pending"]


def test_unknown_listing_date_does_not_hide_missing_session(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "hk.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume) VALUES ('0700.HK','2026-11-20',1,1,1,1,100)")
    manager = JobManager(tmp_path)
    plan = manager.preview(request("hk", ["0700.HK"]))
    assert plan["work_pending"]
    data = manager.overview("2026-11-19", "2026-11-20", ["0700.HK"], market="hk")
    assert data["datasets"][0]["missing_dates"] == ["2026-11-19"]


def test_one_complete_security_cannot_hide_another_leading_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        frame = pd.DataFrame({"open": [1., 1.], "high": [1., 1.], "low": [1., 1.],
                              "close": [1., 1.], "volume": [100, 100]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"]))
        writer.write_market_data("AAPL.US", frame)
        writer.write_market_data("MSFT.US", frame.iloc[[-1]])
    plan = JobManager(tmp_path).preview(request("us", ["AAPL.US", "MSFT.US"]))
    assert plan["work_pending"]


def test_full_market_checks_securities_absent_from_stocks(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    save(tmp_path / "user" / "market-downloads" / "us" / "catalogue.json", {
        "observed_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "securities": [{"symbol": "AAPL.US"}, {"symbol": "MSFT.US"}]})
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        frame = pd.DataFrame({"open": [1., 1.], "high": [1., 1.], "low": [1., 1.],
                              "close": [1., 1.], "volume": [100, 100]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"]))
        writer.write_market_data("AAPL.US", frame)
    assert JobManager(tmp_path).preview(request("us"))["work_pending"]


def test_historical_weekend_end_does_not_create_false_staleness(tmp_path, monkeypatch):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 27))
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        frame = pd.DataFrame({"open": [1., 1.], "high": [1., 1.], "low": [1., 1.],
                              "close": [1., 1.], "volume": [100, 100]}, index=pd.to_datetime(["2026-11-19", "2026-11-20"]))
        writer.write_market_data("AAPL.US", frame)
    body = {**request("us", ["AAPL.US"]), "end_date": "2026-11-22"}
    assert not JobManager(tmp_path).preview(body)["work_pending"]


@pytest.mark.parametrize("market,symbol", MARKETS[1:])
def test_background_operation_writes_only_selected_market(tmp_path, monkeypatch, market, symbol):
    monkeypatch.setattr(market_daily, "completed_session", lambda market: date(2026, 11, 20))
    monkeypatch.setattr(market_daily, "settings_path", lambda: tmp_path / "user" / "settings.json")
    events = []
    monkeypatch.setattr(operations, "emit", lambda **event: events.append(event))

    def update(selected, directory, cache, start, **kwargs):
        with DuckDBWriter(str(directory / f"{selected}.duckdb")) as writer:
            writer.write_market_data(symbol, pd.DataFrame({"open": [2., 2.], "high": [2., 2.], "low": [2., 2.],
                "close": [2., 2.], "volume": [100, 100], "money": [None, None]},
                index=pd.to_datetime(["2026-11-19", "2026-11-20"])))
        kwargs["progress_callback"]({"securities": 1, "completed": 1})
        return {"run_written_rows": 2, "completed": {symbol: "2026-11-20"}, "failed": {}, "end": "2026-11-20"}

    monkeypatch.setattr(market_daily, "update_market", update)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request(market, [symbol])))
    assert operations.main([str(tmp_path), str(path)]) == 0
    assert not (tmp_path / "cn.duckdb").exists()
    assert events[-1]["result"]["validation"]["status"] == "pass"
    assert events[-1]["result"]["written"] == 2
