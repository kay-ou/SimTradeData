"""SEC financials must respect disclosure dates, amendments and split units."""

import copy

import pandas as pd
import pytest

from simtradedata.fetchers.sec_facts import valuation_from_facts
from simtradedata.writers.duckdb_writer import DuckDBWriter


def facts():
    units = {}
    quarters = [("2025-01-01", "2025-03-31", "2025-05-01"),
                ("2025-04-01", "2025-06-30", "2025-08-01"),
                ("2025-07-01", "2025-09-30", "2025-11-01"),
                ("2025-10-01", "2025-12-31", "2026-01-05")]
    for tag, value in [("NetIncomeLoss", 25), ("Revenues", 250), ("StockholdersEquity", 1000)]:
        rows = []
        for i, (start, end, filed) in enumerate(quarters):
            row = dict(end=end, filed=filed, val=value, form="10-Q", accn=str(i))
            if tag != "StockholdersEquity":
                row["start"] = start
            rows.append(row)
        units[tag] = {"units": {"USD": rows}}
    shares = {"units": {"shares": [dict(end="2025-12-31", filed="2026-01-05",
                                        val=100, form="10-Q", accn="3")]}}
    return {"facts": {"us-gaap": units, "dei": {"EntityCommonStockSharesOutstanding": shares}}}


@pytest.mark.parametrize("ratio", [4., .25])
def test_disclosures_and_splits_use_matching_share_basis(ratio):
    prices = pd.DataFrame({"close": [100., 100., 100./ratio], "volume": [10., 10., 10.*ratio]},
                          index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]))
    valuation, fundamentals = valuation_from_facts(facts(), prices, pd.Series([ratio], index=prices.index[-1:]))
    assert prices.index[0] not in valuation.index  # filing day is still unavailable
    assert valuation.pe_ttm.tolist() == pytest.approx([100., 100.])
    assert valuation.pb.tolist() == pytest.approx([10., 10.])
    assert valuation.ps_ttm.tolist() == pytest.approx([10., 10.])
    assert valuation.turnover_rate.tolist() == pytest.approx([10., 10.])
    assert valuation.total_shares.tolist() == pytest.approx([100., 100.*ratio])
    assert valuation.a_floats.isna().all()
    assert fundamentals.loc["2025-12-31", "publ_date"] == "2026-01-06"


def test_future_amendment_cannot_change_earlier_valuations():
    payload = facts()
    amendment = copy.copy(payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"][-1])
    amendment.update(filed="2026-02-01", val=125, form="10-Q/A", accn="amendment")
    payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].append(amendment)
    prices = pd.DataFrame({"close": 100., "volume": 10.}, index=pd.to_datetime(["2026-01-06", "2026-02-02"]))
    valuation, _ = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.tolist() == pytest.approx([100., 50.])


def test_missing_quarter_and_stale_disclosures_stay_unknown():
    payload = facts()
    payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].pop(1)
    prices = pd.DataFrame({"close": 100., "volume": 10.}, index=pd.to_datetime(["2026-01-06", "2026-10-01"]))
    valuation, _ = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.isna().all()
    assert prices.index[1] not in valuation.index


def test_ytd_subtraction_supplies_the_fourth_quarter():
    payload = facts()
    rows = payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
    rows[-1].update(start="2025-01-01", val=100, form="10-K")
    rows.append(dict(start="2025-01-01", end="2025-09-30", filed="2025-11-01", val=75, form="10-Q", accn="2"))
    prices = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    valuation, fundamentals = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.iloc[0] == pytest.approx(100.)
    assert fundamentals.loc["2025-12-31", "net_profit_ratio"] == pytest.approx(10.)


def test_goods_only_revenue_is_not_used_as_total_company_revenue():
    payload = facts()
    us_gaap = payload["facts"]["us-gaap"]
    us_gaap["SalesRevenueGoodsNet"] = us_gaap.pop("Revenues")
    prices = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    valuation, fundamentals = valuation_from_facts(payload, prices, None)
    assert valuation.ps_ttm.isna().all()
    assert "net_profit_ratio" not in fundamentals


@pytest.mark.parametrize("ambiguous_issuer", [False, True])
def test_rebuild_replaces_unsafe_values_and_keeps_backup(tmp_path, monkeypatch, ambiguous_issuer):
    import json
    import zipfile
    from concurrent.futures import ThreadPoolExecutor
    from scripts import repair_us_valuation

    # Threads make this small integration test independent of OS process IPC.
    monkeypatch.setattr(repair_us_valuation, "ProcessPoolExecutor", ThreadPoolExecutor)
    database = tmp_path / "us.duckdb"
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [100.], "volume": [10.]},
            index=pd.DatetimeIndex(["2026-01-06"], name="date")))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": [999.]},
            index=pd.DatetimeIndex(["2026-01-06"], name="date")))
    payload = facts()
    payload["cik"] = 123
    archive = tmp_path / "facts.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("CIK0000000123.json", json.dumps(payload))
    mapping = tmp_path / "tickers.json"
    issuer_rows = [[123, "Test", "TEST", "Nasdaq"]]
    if ambiguous_issuer:
        issuer_rows.insert(0, [456, "Other issuer", "TEST", "Nasdaq"])
    mapping.write_text(json.dumps({"fields": ["cik", "name", "ticker", "exchange"],
                                   "data": issuer_rows}))
    quotes = tmp_path / "quotes"
    quotes.mkdir()
    (quotes / "batch-0000.json").write_text(json.dumps({"quoteResponse": {
        "result": [{"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY"}]}}))
    output = tmp_path / "audit"
    repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    with DuckDBWriter(str(database)) as writer:
        if ambiguous_issuer:
            assert writer.conn.execute("SELECT COUNT(*) FROM valuation").fetchone()[0] == 0
            assert json.loads((output / "result.json").read_text())["unresolved"] == [
                {"symbol": "TEST.US", "reason": "ambiguous SEC issuer mapping"}]
        else:
            assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == pytest.approx(100.)
            assert writer.conn.execute("SELECT date,publ_date FROM fundamentals ORDER BY date").fetchall() == [
                (pd.Timestamp("2025-09-30").date(), "20251102"),
                (pd.Timestamp("2025-12-31").date(), "20260106")]
    import duckdb
    with duckdb.connect(str(output / "us.before.duckdb"), read_only=True) as reader:
        assert reader.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.


@pytest.mark.parametrize("export_method", ["full", "delta"])
@pytest.mark.parametrize("daily_ttm", [5., None])
def test_us_export_enrichment_waits_for_publication(tmp_path, export_method, daily_ttm):
    dates = pd.to_datetime(["2026-01-05", "2026-01-06"])
    output = tmp_path / "valuation"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": 100., "volume": 10.}, index=dates))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": 100., "roe_ttm": daily_ttm}, index=dates))
        # Simulate an existing legacy row whose disclosure date was unknown.
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,roe,roe_ttm) VALUES ('TEST.US','2025-09-30',999,999)")
        writer.write_fundamentals("TEST.US", pd.DataFrame({"roe": [20.], "roe_ttm": [999.],
            "publ_date": ["2026-01-06"]}, index=pd.to_datetime(["2025-12-31"])))
        if export_method == "full":
            writer._export_valuation_batch(output, market="us")
        else:
            writer._export_delta_valuation_table(output, "2026-01-01", "2026-01-06", market="us")
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert pd.isna(exported.roe.iloc[0])
    assert exported.roe.iloc[1] == 20.
    if daily_ttm is None:
        assert exported.roe_ttm.isna().all()
    else:
        assert exported.roe_ttm.tolist() == [5., 5.]


@pytest.mark.parametrize("export_method", ["full", "delta"])
@pytest.mark.parametrize("split_on_zero_volume", [False, True])
def test_us_export_preserves_zero_volume_source_quotes(tmp_path, export_method, split_on_zero_volume):
    dates = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"])
    source = pd.DataFrame({"open": [10., 11., 12.], "close": [10., 11., 12.],
                          "high": [10., 11., 12.], "low": [10., 11., 12.],
                          "volume": [0, 100, 0]}, index=dates)
    if split_on_zero_volume:
        source[["open", "close", "high", "low"]] = [[100.] * 4, [25.] * 4, [26.] * 4]
        source["volume"] = [100, 0, 100]
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", source)
        if split_on_zero_volume:
            writer.write_exrights("TEST.US", pd.DataFrame({"allotted_ps": [3.]}, index=dates[1:2]))
        if export_method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-01", "2026-01-07", market="us")
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert exported.close.tolist() == source.close.tolist()
    assert exported.volume.tolist() == source.volume.tolist()
    if split_on_zero_volume:
        assert exported.preclose.iloc[1:].tolist() == [25., 25.]


@pytest.mark.parametrize("export_method", ["full", "delta"])
def test_us_generated_halt_row_does_not_hide_split_reference(tmp_path, export_method):
    dates = pd.to_datetime(["2026-01-05", "2026-01-07"])
    source = pd.DataFrame({"open": [100., 25.], "close": [100., 25.],
                          "high": [100., 25.], "low": [100., 25.],
                          "volume": [100, 100]}, index=dates)
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", source)
        writer.write_exrights("TEST.US", pd.DataFrame({"allotted_ps": [3.]},
                              index=pd.to_datetime(["2026-01-06"])))
        writer.conn.execute("INSERT INTO stock_status(date,status_type,symbols) VALUES ('20260106','HALT','[\"TEST.US\"]')")
        if export_method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-01", "2026-01-07", market="us")
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert exported.preclose.iloc[-1] == 25.


@pytest.mark.parametrize("quote_type", ["EQUITY", "ETF"])
def test_sec_identity_rejects_non_common_equity(tmp_path, monkeypatch, quote_type):
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    monkeypatch.setattr("yfinance.Ticker", lambda ticker: SimpleNamespace(
        info={"symbol": ticker, "currency": "USD", "quoteType": quote_type}))
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    if quote_type == "EQUITY":
        assert fetcher.cik_for_symbol("TEST.US") == 123
    else:
        with pytest.raises(ValueError, match="common-equity identity"):
            fetcher.cik_for_symbol("TEST.US")


def test_sec_cached_quote_identity_is_hash_verified(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    info = {"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY"}
    requests = []
    def ticker(symbol):
        requests.append(symbol)
        return SimpleNamespace(info=info)
    monkeypatch.setattr("yfinance.Ticker", ticker)
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    assert fetcher.cik_for_symbol("TEST.US") == 123
    (tmp_path / "TEST.US.quote.json").write_text(json.dumps({**info, "currency": "EUR"}))
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert requests == ["TEST", "TEST"]


def test_rejected_quotes_remain_retryable_after_later_dates_are_stored(tmp_path, monkeypatch):
    from scripts.download_us import USDownloader
    downloader = USDownloader(str(tmp_path / "us.duckdb"))
    dates = pd.to_datetime(["2026-01-05", "2026-01-07"])
    partial = pd.DataFrame({"close": [100., 100.], "volume": [10., 10.]}, index=dates)
    partial.attrs["source_invalid_dates"] = ["2026-01-06"]
    partial.attrs["source_actions"] = [{"date": "2026-01-06", "split": 4., "dividend": 0.}]
    monkeypatch.setattr(downloader.fetcher, "fetch_batch_ohlcv", lambda *args: ({"TEST.US": partial}, {}))
    assert downloader.download_ohlcv_batch(["TEST.US"], "2026-01-05", "2026-01-08") == 0
    downloader.writer.close()
    resumed = USDownloader(str(tmp_path / "us.duckdb"))
    assert resumed.get_incremental_start_date("TEST.US", "2015-01-01") == "2026-01-06"
    assert resumed.writer.conn.execute("SELECT date,allotted_ps FROM exrights WHERE symbol='TEST.US'").fetchone() == (
        pd.Timestamp("2026-01-06").date(), 3.)
    fixed = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    monkeypatch.setattr(resumed.fetcher, "fetch_batch_ohlcv", lambda *args: ({"TEST.US": fixed}, {}))
    assert resumed.download_ohlcv_batch(["TEST.US"], "2026-01-05", "2026-01-08") == 1
    assert resumed.get_incremental_start_date("TEST.US", "2015-01-01") == "2026-01-08"
    resumed.writer.close()


def test_unverified_refresh_cannot_overwrite_verified_us_financials():
    from simtradedata.validators.data_validator import DataQualityError
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("TEST.US", pd.DataFrame({"date": ["2025-12-31"],
            "publ_date": ["2026-01-06"], "roe": [20.]}))
        with pytest.raises(DataQualityError, match="verified publication"):
            writer.write_fundamentals("TEST.US", pd.DataFrame({"date": ["2025-12-31"], "roe": [99.]}))
        assert writer.conn.execute("SELECT roe FROM fundamentals").fetchone()[0] == 20.
        estimate = pd.DataFrame({"date": ["2026-01-06"], "pe_ttm": [100.]})
        estimate.attrs["publication_times_verified"] = False
        with pytest.raises(DataQualityError, match="publication dates are unverified"):
            writer.write_valuation("TEST.US", estimate)


def test_combined_cash_share_action_is_withheld_until_new_disclosed_shares():
    payload = facts()
    payload["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"].append(
        dict(end="2026-01-08", filed="2026-01-09", val=100, form="10-Q", accn="after_action"))
    prices = pd.DataFrame({"close": 100., "volume": 10.}, index=pd.date_range("2026-01-06", "2026-01-12"))
    splits = pd.Series([1.319], index=pd.to_datetime(["2026-01-07"]))
    splits.attrs["unverified_dates"] = [pd.Timestamp("2026-01-07")]
    valuation, _ = valuation_from_facts(payload, prices, splits)
    assert valuation.index.min() == pd.Timestamp("2026-01-10")
    assert valuation.total_shares.tolist() == [100.] * len(valuation)


@pytest.mark.parametrize("export_method", ["full", "delta"])
def test_exports_preserve_raw_history_but_limit_unverified_adjustment_intervals(tmp_path, export_method):
    dates = pd.date_range("2026-01-05", periods=3)
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"open": 100., "close": 100.,
            "high": 100., "low": 100., "volume": 10.}, index=dates))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": 100.}, index=dates))
        writer.write_exrights("TEST.US", pd.DataFrame({"date": [dates[1]], "allotted_ps": [.319], "bonus_ps": [10.]}))
        writer.write_trade_days(pd.DataFrame({"date": dates}))
        if export_method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-05", "2026-01-07", market="us")
        assert writer.conn.execute("SELECT count(*) FROM stocks").fetchone()[0] == 3
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert exported.date.tolist() == [dates[2]]
