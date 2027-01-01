"""Tencent public transport, source fallback and raw OHLCV invariants."""

from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from simtradedata.fetchers.tencent_fetcher import TencentFetcher, fetch_tencent_daily
from simtradedata.resilience.cooldown import SmartCooldown
from simtradedata.router.smart_router import SmartRouter


@pytest.fixture(autouse=True)
def isolated_cooldown(monkeypatch):
    monkeypatch.setattr('simtradedata.fetchers.base_fetcher.cooldown_manager', SmartCooldown())


def response(ticker='sh600000', **overrides):
    security = {'day': [['2026-12-30', '10', '10.5', '11', '9', '100', {}, '1', '10.5']]}
    security.update(overrides)
    return Mock(json=lambda: {'code': 0, 'data': {ticker: security}})


@pytest.mark.parametrize('symbol,ticker', [
    ('600000.SS', 'sh600000'), ('000001.SZ', 'sz000001'),
    ('510300.SS', 'sh510300'), ('159919.SZ', 'sz159919'),
])
def test_raw_stock_and_etf_units(monkeypatch, symbol, ticker):
    get = Mock(return_value=response(ticker))
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get', get)
    with TencentFetcher() as fetcher:
        frame = fetcher.fetch_daily_bars(symbol, '2026-12-30', '2026-12-30')
    row = frame.iloc[0]
    assert (row['open'], row['high'], row['low'], row['close']) == (10, 11, 9, 10.5)
    assert row['volume'] == 10000
    assert row['amount'] == 105000
    assert frame.attrs == {'source': 'tencent', 'adjustment': 'none'}
    assert get.call_args.kwargs['params']['param'].startswith(ticker + ',day,')
    assert get.call_args.kwargs['params']['param'].endswith(',640,')


@pytest.mark.parametrize('symbol', ['600000.US', '00700.HK', '430047.BJ', '000001.SS', 'bad'])
def test_unsupported_symbols_do_not_contact_provider(monkeypatch, symbol):
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get',
                        lambda *a, **k: pytest.fail('Invalid symbol contacted provider'))
    with pytest.raises(ValueError, match='Shanghai/Shenzhen'):
        fetch_tencent_daily(symbol, '2026-12-30', '2026-12-30')


def test_reversed_date_range_does_not_contact_provider(monkeypatch):
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get',
                        lambda *a, **k: pytest.fail('Invalid range contacted provider'))
    with pytest.raises(ValueError, match='start_date'):
        fetch_tencent_daily('600000.SS', '2026-12-31', '2026-12-30')


@pytest.mark.parametrize('field,value', [(1, 'nan'), (3, '9'), (4, '-1'), (5, '-100'), (8, '0'), (8, '1050')])
def test_invalid_prices_or_trade_units_are_rejected(monkeypatch, field, value):
    bar = ['2026-12-30', '10', '10.5', '11', '9', '100', {}, '1', '10.5']
    bar[field] = value
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get',
                        lambda *a, **k: response(day=[bar]))
    with pytest.raises(ValueError):
        fetch_tencent_daily('600000.SS', '2026-12-30', '2026-12-30')


def test_adjusted_only_response_is_not_used(monkeypatch):
    payload = {'code': 0, 'data': {'sh600000': {'qfqday': [['2026-12-30', '1']]}}}
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get',
                        lambda *a, **k: Mock(json=lambda: payload))
    with pytest.raises(ValueError, match='unadjusted'):
        fetch_tencent_daily('600000.SS', '2026-12-30', '2026-12-30')


@pytest.mark.parametrize('status', [403, 429])
def test_http_throttle_is_not_retried_and_shared_across_fetchers(monkeypatch, status):
    error = requests.HTTPError(f'{status} provider response')
    error.response = SimpleNamespace(status_code=status)
    get = Mock(return_value=Mock(raise_for_status=Mock(side_effect=error)))
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get', get)
    with TencentFetcher() as fetcher:
        with pytest.raises(requests.HTTPError):
            fetcher.fetch_daily_bars('600000.SS', '2026-12-30', '2026-12-30')
        assert fetcher.fetch_daily_bars('000001.SZ', '2026-12-30', '2026-12-30').empty
    with TencentFetcher() as other:
        assert other.fetch_daily_bars('510300.SS', '2026-12-30', '2026-12-30').empty
    assert get.call_count == 1


@pytest.mark.parametrize('primary_error', [False, True])
def test_router_falls_back_to_real_tencent_adapter(monkeypatch, primary_error):
    def primary(*args):
        if primary_error:
            raise ConnectionError('Primary failed')
        return pd.DataFrame()
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get',
                        lambda *a, **k: response())
    with SmartRouter() as router:
        router._fetchers.update({
            'mootdx': SimpleNamespace(fetch_daily_data=primary, logout=lambda: None),
            'eastmoney': SimpleNamespace(fetch_daily_bars=primary, logout=lambda: None),
            'baostock': SimpleNamespace(fetch_unified_daily_data=lambda *a: pytest.fail('Unexpected fallback'),
                                       logout=lambda: None),
        })
        frame = router.get_daily_bars('600000.SS', '2026-12-30', '2026-12-30')
    assert frame.attrs['source'] == 'tencent'
    assert frame.iloc[0]['amount'] == 105000


def test_router_normalizes_eastmoney_lots_before_switching_sources():
    router = SmartRouter({'daily_bars': {'cn': ['eastmoney']}})
    router._fetchers['eastmoney'] = SimpleNamespace(fetch_daily_bars=lambda *a: pd.DataFrame({
        'date': ['2026-12-30'], 'open': [10], 'high': [11], 'low': [9],
        'close': [10.5], 'volume': [100], 'amount': [105000],
    }))
    frame = router.get_daily_bars('600000.SS', '2026-12-30', '2026-12-30')
    assert frame.iloc[0]['volume'] == 10000
    assert frame.attrs['source'] == 'eastmoney'


def test_web_selected_stock_fills_archive_gaps_without_overwriting_existing(tmp_path, monkeypatch):
    import struct
    import zipfile

    import duckdb

    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    from simtradedata.web.plans import build_plan
    from simtradedata.writers.duckdb_writer import DuckDBWriter

    seed(tmp_path)
    record = struct.pack('<IIIIIfII', 20261118, 1000, 1100, 900, 1050, 10500., 1000, 0)
    monkeypatch.setattr('scripts.download_tdx_day.get_remote_file_info',
                        lambda *a: {'size': None, 'last_modified': None})
    with zipfile.ZipFile(tmp_path / 'downloads' / 'hsjday.zip', 'w') as archive:
        archive.writestr('vipdoc/sh/lday/sh600000.day', record)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stock_metadata(symbol,listed_date) VALUES ('600000.SS','2026-11-18')")

    class Primary:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def fetch_daily_bars(self, *args): return pd.DataFrame()

    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher', Primary)
    bars = [[day, '20', '20.5', '21', '19', '100', {}, '1', '20.5']
            for day in ['2026-11-18', '2026-11-19', '2026-11-20']]
    get = Mock(return_value=response(day=bars))
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get', get)
    request = {'dataset': 'daily', 'mode': 'auto', 'start_date': '2026-11-18',
               'end_date': '2026-11-20', 'symbols': ['600000.SS']}
    result = update_daily(tmp_path, build_plan(tmp_path, request))
    assert result['failed_units'] == []
    assert result['written'] == 2
    assert ',2026-11-20,640,' in get.call_args.kwargs['params']['param']
    with duckdb.connect(str(tmp_path / 'cn.duckdb'), read_only=True) as conn:
        rows = conn.execute("SELECT date,close,volume,money FROM stocks WHERE symbol='600000.SS' "
                            "AND date>='2026-11-18' ORDER BY date").fetchall()
    assert [row[1] for row in rows] == [10.5, 10.5, 20.5]
    assert rows[-1][2:] == (10000, 205000)


@pytest.mark.parametrize('primary_error', [False, True])
def test_web_stock_missing_from_archive_uses_tencent(tmp_path, monkeypatch, primary_error):
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    from simtradedata.web.plans import build_plan

    seed(tmp_path)

    class Primary:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def fetch_daily_bars(self, *args):
            if primary_error:
                raise ConnectionError('TDX unavailable')
            return pd.DataFrame()

    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher', Primary)
    bars = [[day, '10', '10.5', '11', '9', '100', {}, '1', '10.5']
            for day in ['2026-11-18', '2026-11-19', '2026-11-20']]
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get',
                        lambda *a, **k: response('sh600001', day=bars))
    request = {'dataset': 'daily', 'mode': 'auto', 'start_date': '2026-11-18',
               'end_date': '2026-11-20', 'symbols': ['600001.SS']}
    result = update_daily(tmp_path, build_plan(tmp_path, request))
    assert result['failed_units'] == []
    assert result['written'] == 3


@pytest.mark.parametrize('primary_error', [False, True])
def test_cli_fallback_writes_tencent_raw_units(tmp_path, monkeypatch, primary_error):
    from scripts.download_mootdx import MootdxDownloader

    def primary(*args):
        if primary_error:
            raise ConnectionError('TDX unavailable')
        return pd.DataFrame()

    monkeypatch.setattr('simtradedata.fetchers.mootdx_unified_fetcher.MootdxUnifiedFetcher.fetch_daily_data', primary)
    monkeypatch.setattr('simtradedata.fetchers.mootdx_unified_fetcher.MootdxUnifiedFetcher.fetch_xdxr',
                        lambda *a: pd.DataFrame())
    monkeypatch.setattr('simtradedata.fetchers.eastmoney_fetcher.EastMoneyFetcher.fetch_daily_bars', primary)
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get', lambda *a, **k: response())
    downloader = MootdxDownloader(str(tmp_path / 'cn.duckdb'))
    try:
        assert downloader.download_stock_data('600000.SS', '2026-12-30', '2026-12-30')
        row = downloader.writer.conn.execute('SELECT close,volume,money FROM stocks').fetchone()
        assert row == (10.5, 10000, 105000)
        assert downloader.failed_stocks == []
    finally:
        downloader.writer.close()


def test_web_complete_archive_avoids_tencent_requests(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    from simtradedata.web.plans import build_plan
    from simtradedata.writers.duckdb_writer import DuckDBWriter

    seed(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stock_metadata(symbol,listed_date) VALUES ('600000.SS','2026-11-18')")
    monkeypatch.setattr('simtradedata.fetchers.tencent_fetcher.requests.get',
                        lambda *a, **k: pytest.fail('Complete archive must avoid Tencent'))
    request = {'dataset': 'daily', 'mode': 'auto', 'start_date': '2026-11-18',
               'end_date': '2026-11-20', 'symbols': ['600000.SS']}
    result = update_daily(tmp_path, build_plan(tmp_path, request))
    assert result['failed_units'] == []
    assert result['written'] == 2
