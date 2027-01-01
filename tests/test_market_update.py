import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from simtradedata import market_update
from simtradedata.market_export import export_market
from simtradedata.writers.duckdb_writer import DuckDBWriter


def test_supported_stock_and_etf_symbols():
    assert market_update.valid_symbol('2330.TW', 'tw', 'EQUITY')
    assert market_update.valid_symbol('006208.TW', 'tw', 'ETF')
    assert market_update.valid_symbol('0700.HK', 'hk', 'EQUITY')
    assert market_update.valid_symbol('SAP.DE', 'de', 'EQUITY')
    assert not market_update.valid_symbol('SAP.F', 'de', 'EQUITY')
    assert not market_update.valid_symbol('../AAPL', 'us', 'EQUITY')


def test_taiwan_official_catalogue_extends_cached_etfs(tmp_path, monkeypatch):
    stock = {'symbol': '2330.TW', 'name': 'TSMC', 'kind': 'EQUITY', 'currency': 'TWD', 'first_trade_ms': None}
    etf = {'symbol': '0050.TW', 'name': 'ETF', 'kind': 'ETF', 'currency': 'TWD', 'first_trade_ms': None}
    (tmp_path / 'catalogue.json').write_text(json.dumps({'securities': [etf], 'observed_at': pd.Timestamp.now(tz='UTC').isoformat()}), encoding='utf-8')
    monkeypatch.setattr(market_update, 'taiwan_companies', lambda: {stock['symbol']: stock})
    result = market_update.catalogue('tw', tmp_path)
    assert {row['symbol'] for row in result} == {'2330.TW', '0050.TW'}
    assert json.loads((tmp_path / 'catalogue.json').read_text())['official_companies']


def test_completed_session_uses_exchange_close():
    end = market_update.completed_session('us', pd.Timestamp('2026-11-30T15:00:00Z'))
    assert end < date(2026, 11, 30)


@pytest.mark.parametrize("market,day,expected", [
    ("us", "2026-11-22", "2026-11-20"),
    ("us", "2026-11-26", "2026-11-25"),
    ("de", "2026-12-25", "2026-12-23"),
    ("hk", "2026-11-22", "2026-11-20"),
])
def test_historical_end_uses_exchange_session(market, day, expected):
    assert str(market_update.session_on_or_before(market, day)) == expected


def test_expired_catalogue_discovers_new_security(tmp_path, monkeypatch):
    market_update.save(tmp_path / "catalogue.json", {
        "observed_at": "2020-01-01T00:00:00Z", "securities": [{"symbol": "OLD.US"}]})
    responses = iter([{"total": 1, "quotes": [{"symbol": "NEW", "quoteType": "EQUITY", "shortName": "New"}]},
                      {"total": 0, "quotes": []}])
    monkeypatch.setattr(market_update.yf, "screen", lambda *args, **kwargs: next(responses))
    monkeypatch.setattr(market_update.time, "sleep", lambda seconds: None)
    assert [row["symbol"] for row in market_update.catalogue("us", tmp_path)] == ["NEW.US"]
    assert market_update.catalogue_current(json.loads((tmp_path / "catalogue.json").read_text(encoding="utf-8")))


def test_fresh_catalogue_is_reused_and_read_as_utf8(tmp_path):
    market_update.save(tmp_path / "catalogue.json", {"observed_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "securities": [{"symbol": "2330.TW", "name": "台積電"}], "official_companies": True})
    code = "from simtradedata.market_update import catalogue; import json,sys; print(json.dumps(catalogue('tw',sys.argv[1])))"
    env = {**os.environ, "PYTHONUTF8": "0", "PYTHONPATH": str(Path(__file__).resolve().parents[1]) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    result = subprocess.run([sys.executable, "-X", "utf8=0", "-c", code, str(tmp_path)], env=env,
                            check=True, capture_output=True, text=True)
    assert json.loads(result.stdout)[0]["name"] == "台積電"


def test_explicit_new_symbol_refreshes_fresh_catalogue(tmp_path, monkeypatch):
    calls = []

    def catalogue(market, cache, refresh=False):
        calls.append(refresh)
        return [{"symbol": "NEW.US" if refresh else "OLD.US", "name": "Company", "first_trade_ms": None, "kind": "EQUITY"}]

    frame = pd.DataFrame({"open": [1.], "high": [1.], "low": [1.], "close": [1.], "volume": [100]},
                         index=pd.to_datetime(["2026-11-20"]))
    monkeypatch.setattr(market_update, "catalogue", catalogue)
    monkeypatch.setattr(market_update, "completed_session", lambda market: date(2026, 11, 20))
    monkeypatch.setattr(market_update.time, "sleep", lambda seconds: None)

    class Fetcher:
        def fetch_benchmark(self, *args, **kwargs):
            return frame

        def fetch_batch_ohlcv(self, *args, **kwargs):
            return {"NEW.US": frame}, {}

    monkeypatch.setattr(market_update, "YFinanceFetcher", Fetcher)
    report = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-11-20",
                                          end_date="2026-11-22", symbols=["NEW.US"])
    assert calls == [False, True]
    assert report["end"] == "2026-11-20" and report["status"] == "completed"
    assert report["run_written_rows"] == 1


def test_per_security_leading_gap_is_backfilled(tmp_path, monkeypatch):
    symbol = "AAPL.US"
    frame = pd.DataFrame({"open": [1., 1., 1.], "high": [1., 1., 1.], "low": [1., 1., 1.],
                          "close": [1., 1., 1.], "volume": [100, 100, 100]},
                         index=pd.date_range("2026-11-02", "2026-11-04"))
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data(symbol, frame.iloc[[-1]])
    calls = []

    class Fetcher:
        def fetch_benchmark(self, *args, **kwargs):
            return frame

        def fetch_batch_ohlcv(self, symbols, first, end, **kwargs):
            calls.append(first)
            return {symbol: frame}, {}

    monkeypatch.setattr(market_update, "catalogue", lambda *args: [{"symbol": symbol, "name": "Apple", "first_trade_ms": None, "kind": "EQUITY"}])
    monkeypatch.setattr(market_update, "completed_session", lambda market: date(2026, 11, 4))
    monkeypatch.setattr(market_update, "YFinanceFetcher", Fetcher)
    monkeypatch.setattr(market_update.time, "sleep", lambda seconds: None)
    report = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-11-02")
    assert report["run_written_rows"] == 2 and report["status"] == "completed"
    assert calls and calls[0] <= "2026-11-02"


def test_recent_sample_does_not_skip_initial_history():
    assert market_update.download_start('2015-01-01', None,
        (date(2026, 11, 20), date(2026, 12, 16))) == date(2015, 1, 1)
    assert market_update.download_start('2015-01-01', None,
        (date(2015, 1, 2), date(2026, 12, 16))) == date(2026, 12, 17)
    assert market_update.download_start('2015-01-01', date(2026, 11, 20),
        (date(2026, 11, 20), date(2026, 12, 16))) == date(2026, 12, 17)


@pytest.mark.parametrize('market,symbol,currency', [('hk', '0700.HK', 'HKD'), ('tw', '2330.TW', 'TWD'), ('de', 'SAP.DE', 'EUR')])
def test_new_markets_export_the_existing_daily_contract(tmp_path, monkeypatch, market, symbol, currency):
    monkeypatch.setenv('SIMTRADE_DATA_INCLUDE_FUNDAMENTALS', '0')
    with DuckDBWriter(str(tmp_path / f'{market}.duckdb')) as writer:
        frame = pd.DataFrame({'open': [10., 10.5], 'high': [11., 11.5], 'low': [9., 10.],
                              'close': [10.5, 11.], 'volume': [1000, 2000], 'money': [None, None]},
                             index=pd.to_datetime(['2026-11-02', '2026-11-03']))
        writer.write_market_data(symbol, frame)
        output = tmp_path / 'package'
        with pytest.raises(ValueError, match='扩展'):
            export_market(writer, output, market)
        writer.export_to_parquet(str(output), market=market)
    manifest = json.loads((output / 'manifest.json').read_text())
    assert manifest['market'] == market.upper()
    assert manifest['data_category'] == 'extension'
    assert manifest['currency'] == currency
    daily = pd.read_parquet(output / 'stocks' / f'{symbol}.parquet')
    assert daily['money'].isna().all()
    assert daily['close'].tolist() == [10.5, 11.]
    assert {'date', 'preclose', 'high_limit', 'low_limit'} <= set(daily.columns)


@pytest.mark.parametrize("failure", ["transient", "rejected", "omitted"])
def test_resume_retries_same_session_and_interior_gaps(tmp_path, monkeypatch, failure):
    dates = pd.date_range("2026-11-02", "2026-11-04")
    frame = pd.DataFrame({"open": 10., "high": 11., "low": 9., "close": 10.5,
                          "volume": 1000}, index=dates)
    calls = []

    class Fetcher:
        def fetch_benchmark(self, *args, **kwargs):
            return frame

        def fetch_batch_ohlcv(self, symbols, start, end, **kwargs):
            calls.append(start)
            if len(calls) == 1:
                if failure == "transient":
                    return {}, {}
                incomplete = frame.iloc[[0, 2]].copy()
                if failure == "rejected":
                    incomplete.attrs["source_invalid_dates"] = ["2026-11-03"]
                return {"AAPL.US": incomplete}, {}
            return {"AAPL.US": frame}, {}

    monkeypatch.setattr(market_update, "YFinanceFetcher", Fetcher)
    monkeypatch.setattr(market_update, "completed_session", lambda market: date(2026, 11, 4))
    monkeypatch.setattr(market_update, "catalogue", lambda *args: [
        {"symbol": "AAPL.US", "name": "Apple", "first_trade_ms": None, "kind": "EQUITY"}])
    monkeypatch.setattr(market_update.time, "sleep", lambda seconds: None)
    first = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-11-02")
    assert first["status"] == "partial"
    second = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-11-02")
    assert len(calls) == 2
    assert calls[1] <= "2026-11-03"
    assert second["status"] == "completed"
    assert second["failed"] == {}
    assert "AAPL.US" in second["previous_failures"]
    assert second["missing_dates"] == {}
    assert not second["rejected_dates"].get("AAPL.US")
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        assert writer.conn.execute("SELECT count(*) FROM stocks").fetchone()[0] == 3


@pytest.fixture
def existing_history(tmp_path, monkeypatch):
    frame = pd.DataFrame({"open": 10., "high": 11., "low": 9., "close": 10.5,
                          "volume": 1000, "money": None}, index=pd.date_range("2026-11-02", "2026-11-04"))
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("AAPL.US", frame)

    class Fetcher:
        def fetch_benchmark(self, *args, **kwargs):
            return frame

        def fetch_batch_ohlcv(self, *args, **kwargs):
            return {}, {}

    monkeypatch.setattr(market_update, "YFinanceFetcher", Fetcher)
    monkeypatch.setattr(market_update, "completed_session", lambda market: date(2026, 11, 4))
    monkeypatch.setattr(market_update, "catalogue", lambda *args: [
        {"symbol": "AAPL.US", "name": "Apple", "first_trade_ms": None, "kind": "EQUITY"}])
    monkeypatch.setattr(market_update.time, "sleep", lambda seconds: None)
    return frame


@pytest.mark.parametrize("stored", ["2026-11-02", "20261102"])
def test_unknown_catalogue_date_preserves_stored_listing(tmp_path, existing_history, stored):
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_stock_metadata(pd.DataFrame([{"symbol": "AAPL.US", "listed_date": stored}]))
    for _ in range(2):
        report = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-10-01")
        assert report["status"] == "completed"
        assert report["missing_dates"] == {}
        with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
            assert writer.conn.execute("SELECT listed_date FROM stock_metadata WHERE symbol='AAPL.US'").fetchone()[0] == stored


def test_default_update_records_skipped_etf_type_and_preserves_legacy_bars(tmp_path, monkeypatch, existing_history):
    monkeypatch.setattr(market_update, 'catalogue', lambda *args: [
        {'symbol': 'AAPL.US', 'name': 'Apple', 'first_trade_ms': None, 'kind': 'EQUITY'},
        {'symbol': 'SPY.US', 'name': 'ETF', 'first_trade_ms': None, 'kind': 'ETF'},
    ])
    with DuckDBWriter(str(tmp_path / 'us.duckdb')) as writer:
        writer.write_market_data('SPY.US', existing_history)
        writer.conn.execute("UPDATE stocks SET close=NULL WHERE symbol='SPY.US'")
    report = market_update.update_market('us', tmp_path, tmp_path / 'cache', '2026-11-02')
    assert report['status'] == 'completed' and report['failed'] == {}
    with DuckDBWriter(str(tmp_path / 'us.duckdb')) as writer:
        assert writer.conn.execute("SELECT security_type FROM stock_metadata WHERE symbol='SPY.US'").fetchone() == ('ETF',)
        assert writer.conn.execute("SELECT count(*) FROM stocks WHERE symbol='SPY.US'").fetchone()[0] == 3
        assert market_update.expected_securities(writer.conn, 'us', '2026-11-02', '2026-11-04').symbol.tolist() == ['AAPL.US']


@pytest.mark.parametrize("bad", ["open=NULL", "high=8", "low=12", "close=-1",
                                  "volume=NULL", "volume=-1", "high='Infinity'::DOUBLE", "high='NaN'::DOUBLE"])
def test_existing_invalid_quotes_cannot_complete(tmp_path, existing_history, bad):
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.conn.execute(f"UPDATE stocks SET {bad} WHERE date='2026-11-03'")
    report = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-11-02")
    assert report["status"] == "partial"
    assert "AAPL.US" in report["failed"]
    assert report["invalid_dates"] == {"AAPL.US": "2026-11-03"}


def test_quote_quality_is_limited_to_requested_dates_and_securities(tmp_path, existing_history):
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("MSFT.US", existing_history)
        writer.conn.execute("UPDATE stocks SET close=-1 WHERE symbol='MSFT.US' OR date='2026-11-02'")
    report = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-11-03", symbols=["AAPL.US"])
    assert report["status"] == "completed"
    assert report["invalid_dates"] == {}


@pytest.mark.parametrize("rejected", [["2026-10-30"], ["2026-11-05"], ["2026-10-30", "2026-11-05"]])
def test_rejections_outside_historical_request_do_not_fail(tmp_path, existing_history, rejected):
    market_update.save(tmp_path / "cache/us/update.json", {"rejected_dates": {"AAPL.US": rejected}})
    report = market_update.update_market("us", tmp_path, tmp_path / "cache", "2026-11-02", end_date="2026-11-04")
    assert report["status"] == "completed"
    assert report["failed"] == {}
    assert report["rejected_dates"]["AAPL.US"] == rejected


def test_publication_lag_fails_legacy_updater_requested_session(tmp_path, monkeypatch, existing_history):
    frame = existing_history.iloc[:2]

    class Fetcher:
        def fetch_benchmark(self, *args, **kwargs):
            return frame

        def fetch_batch_ohlcv(self, *args, **kwargs):
            return {"AAPL.US": frame}, {}

    monkeypatch.setattr(market_update, "YFinanceFetcher", Fetcher)
    report = market_update.update_market('us', tmp_path, tmp_path / 'cache', '2026-11-02', symbols=['AAPL.US'])
    assert report["status"] == "partial"
    assert report["calendar_end"] == "2026-11-04"
    assert "daily_freshness" in report["failed"]
    assert "2026-11-03" in report["failed"]["daily_freshness"]
    assert "2026-11-04" in report["failed"]["daily_freshness"]
