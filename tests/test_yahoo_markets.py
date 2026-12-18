import json

import pandas as pd
import pytest

from scripts.download_yahoo_market import MARKETS, completed_session, download_market, validate_symbols


class FakeYahoo:
    def __init__(self, symbol, missing=False):
        self.symbol = symbol
        self.missing = missing

    def fetch_batch_ohlcv(self, symbols, start, end):
        assert symbols == [self.symbol]
        frame = pd.DataFrame({"open": [100.], "high": [102.], "low": [99.],
                              "close": [101.], "volume": [1000.], "preclose": [100.],
                              "money": [float("nan")]}, index=pd.to_datetime(["2025-01-02"]))
        return ({} if self.missing else {self.symbol: frame}), {}

    def fetch_benchmark(self, start, end, symbol):
        assert symbol in [config["benchmark"] for config in MARKETS.values()]
        return self.fetch_batch_ohlcv([self.symbol], start, end)[0].get(self.symbol, pd.DataFrame())

    def fetch_metadata(self, symbol):
        return {"symbol": symbol, "stock_name": "Test", "listed_date": "2025-01-02"}

    def fetch_exrights(self, symbol):
        return pd.DataFrame()


@pytest.mark.parametrize("market,symbol", [("DE", "SAP.DE"), ("TW", "2330.TW"), ("HK", "0700.HK")])
def test_builds_isolated_starter_package(tmp_path, monkeypatch, market, symbol):
    monkeypatch.setattr("scripts.download_yahoo_market.completed_session", lambda *args: "2025-01-02")
    destination = tmp_path / market.lower()
    manifest = download_market(market, destination, "2025-01-01", [symbol], FakeYahoo(symbol))
    assert manifest["market"] == market
    assert manifest["mode"] == "lite"
    assert manifest["symbols"] == [symbol]
    assert json.loads((destination / "manifest.json").read_text())["currency"] == MARKETS[market]["currency"]
    assert (destination / "stocks" / (symbol + ".parquet")).is_file()
    assert pd.read_parquet(destination / "stocks" / (symbol + ".parquet"))["date"].iloc[0] == pd.Timestamp("2025-01-02")
    assert pd.read_parquet(destination / "metadata" / "benchmark.parquet")["date"].iloc[0] == pd.Timestamp("2025-01-02")
    assert not (destination / "fundamentals").exists()
    if market == "TW":
        assert pd.read_parquet(destination / "stocks" / (symbol + ".parquet"))["high_limit"].iloc[0] == pytest.approx(110.)


def test_failure_preserves_previous_data(tmp_path, monkeypatch):
    monkeypatch.setattr("scripts.download_yahoo_market.completed_session", lambda *args: "2025-01-02")
    destination = tmp_path / "de"
    destination.mkdir()
    (destination / "keep.txt").write_text("original")
    with pytest.raises(ValueError):
        download_market("DE", destination, "2025-01-01", ["SAP.DE"], FakeYahoo("SAP.DE", missing=True))
    assert (destination / "keep.txt").read_text() == "original"


@pytest.mark.parametrize("market,symbol", [("DE", "0700.HK"), ("TW", "../2330.TW"), ("HK", "AAPL.US")])
def test_rejects_mixed_or_unsafe_universe(market, symbol):
    with pytest.raises(ValueError):
        validate_symbols(market, [symbol])


@pytest.mark.parametrize("market", MARKETS)
def test_completed_session_uses_local_exchange(market):
    result = completed_session(market, "2025-01-06T00:00:00Z")
    assert result <= "2025-01-03"

@pytest.mark.parametrize("result", ["missing", "mismatch", "unexpected_split", "valid"])
def test_corporate_action_receipts_must_match_preserved_events(tmp_path, monkeypatch, result):
    class ActionsYahoo(FakeYahoo):
        def fetch_batch_ohlcv(self, *args):
            bars, adjust = super().fetch_batch_ohlcv(*args)
            bars[self.symbol].attrs["source_actions"] = [
                {"date": "2025-01-02", "split": 0. if result == "unexpected_split" else 2., "dividend": 1.}
            ]
            return bars, adjust

        def fetch_exrights(self, symbol):
            if result == "missing":
                return pd.DataFrame()
            return pd.DataFrame({"dividend": [1. if result in {"valid", "unexpected_split"} else 0.],
                                  "allotted_ps": [1.], "bonus_ps": [1.],
                                  "rationed_ps": [0.], "rationed_px": [0.]}, index=pd.to_datetime(["2025-01-02"]))

    monkeypatch.setattr("scripts.download_yahoo_market.completed_session", lambda *args: "2025-01-02")
    target = tmp_path / "de"
    target.mkdir()
    (target / "old.txt").write_text("original")
    if result == "valid":
        download_market("DE", target, "2025-01-01", ["SAP.DE"], ActionsYahoo("SAP.DE"))
        assert (target / "exrights" / "SAP.DE.parquet").is_file()
        events = pd.read_parquet(target / "exrights" / "SAP.DE.parquet")
        assert events["date"].iloc[0] == pd.Timestamp("2025-01-02")
        assert events["dividend"].iloc[0] == 1.
        assert events["allotted_ps"].iloc[0] == 1.
        assert events["exer_forward_a"].iloc[0] == pytest.approx(0.5)
        assert events["exer_forward_b"].iloc[0] == pytest.approx(-0.5)
    else:
        with pytest.raises(ValueError, match="corporate|Corporate"):
            download_market("DE", target, "2025-01-01", ["SAP.DE"], ActionsYahoo("SAP.DE"))
        assert (target / "old.txt").read_text() == "original"

