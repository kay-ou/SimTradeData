import pytest
import pandas as pd
from types import SimpleNamespace

from simtradedata.router.exceptions import NoSourceAvailable
from simtradedata.router.smart_router import SmartRouter


class TestDetectMarket:
    def test_shanghai_ss(self):
        router = SmartRouter()
        assert router._detect_market("600000.SS") == "cn"

    def test_shenzhen_sz(self):
        router = SmartRouter()
        assert router._detect_market("000001.SZ") == "cn"

    def test_us(self):
        router = SmartRouter()
        assert router._detect_market("AAPL.US") == "us"

    def test_unknown_suffix_raises(self):
        router = SmartRouter()
        with pytest.raises(ValueError, match="Unknown market suffix"):
            router._detect_market("1234.XX")


class TestResolveSources:
    def test_daily_bars_cn(self):
        router = SmartRouter()
        sources = router._resolve_sources("daily_bars", "cn")
        assert sources == ["mootdx", "eastmoney", "tencent", "baostock"]

    def test_daily_bars_us(self):
        router = SmartRouter()
        sources = router._resolve_sources("daily_bars", "us")
        assert sources == ["yfinance"]

    def test_no_source_raises(self):
        router = SmartRouter()
        with pytest.raises(NoSourceAvailable):
            router._resolve_sources("minute_bars", "us")

    def test_unknown_data_type_raises(self):
        router = SmartRouter()
        with pytest.raises(NoSourceAvailable):
            router._resolve_sources("nonexistent", "cn")

    def test_custom_config(self):
        custom = {"daily_bars": {"cn": ["eastmoney"]}}
        router = SmartRouter(config=custom)
        assert router._resolve_sources("daily_bars", "cn") == ["eastmoney"]


class TestPublicAPISignatures:
    """Verify all public API methods exist and are callable."""

    METHODS = [
        "get_daily_bars", "get_xdxr",
        "get_money_flow", "get_lhb", "get_margin",
        "get_stock_list", "get_trade_calendar", "get_index_data",
        "get_realtime_quotes", "get_minute_bars",
        "get_fundamentals", "get_valuation",
    ]

    def test_all_methods_exist(self):
        router = SmartRouter()
        for method_name in self.METHODS:
            assert hasattr(router, method_name), f"Missing method: {method_name}"
            assert callable(getattr(router, method_name))


class TestModuleExports:
    def test_import_from_package(self):
        from simtradedata.router import SmartRouter, DataSourceError, NoSourceAvailable
        assert SmartRouter is not None
        assert issubclass(NoSourceAvailable, DataSourceError)


@pytest.mark.parametrize("missing_event_bar", [False, True])
def test_us_valuation_uses_filing_dates_and_includes_earlier_splits(monkeypatch, missing_event_bar):
    from simtradedata.fetchers.sec_facts import valuation_from_facts
    report = dict(end="2025-12-31", filed="2026-01-05", form="10-K", accn="annual")
    income = dict(report, start="2025-01-01", val=100.)
    shares = dict(report, val=100.)
    payload = {"facts": {
        "us-gaap": {"NetIncomeLoss": {"units": {"USD": [income]}}},
        "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [shares]}}}}}
    dates = pd.to_datetime(["2026-01-07", "2026-01-08"])
    prices = pd.DataFrame({"close": [25., 25.], "volume": [40., 40.], "Stock Splits": [4., 0.]}, index=dates)
    if missing_event_bar:
        prices = prices.iloc[1:].copy()
        prices.attrs["source_actions"] = [{"date": "2026-01-07", "split": 4., "dividend": 0.}]
    requests = []
    def download(symbols, start, end):
        requests.append(start)
        return {"TEST.US": prices}, {}
    router = SmartRouter()
    router._sec_facts = SimpleNamespace(fetch_stock_detail=lambda symbol, bars, splits:
        (pd.DataFrame(), valuation_from_facts(payload, bars, splits)[0]))
    monkeypatch.setattr(router, "_try_fetch", lambda kind, callback, **kwargs:
        callback(SimpleNamespace(fetch_batch_ohlcv=download), "yfinance"))
    result = router.get_valuation("TEST.US", "2026-01-08", "2026-01-09")
    assert requests[0] < "2026-01-07"
    assert result.index.tolist() == [dates[1]]
    assert result.pe_ttm.iloc[0] == pytest.approx(100.)


@pytest.mark.parametrize("source", ["sec", "yfinance"])
def test_sec_fundamentals_do_not_use_yahoo_health_boundary(monkeypatch, source):
    router = SmartRouter({"fundamentals": {"us": [source]}})
    expected = pd.DataFrame({"roe": [10.]})
    router._sec_facts = SimpleNamespace(fetch_fundamentals=lambda symbol: expected)
    monkeypatch.setattr(router, "_get_fetcher", lambda _: pytest.fail("Yahoo health boundary must not gate SEC"))
    assert router.get_fundamentals(symbol="AAPL.US") is expected
