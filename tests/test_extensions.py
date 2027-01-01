"""ETF extensions are separate K-line packages, never default Desk assets."""

import json
from pathlib import Path

import pandas as pd
import pytest

from simtradedata import extensions
from simtradedata.writers.duckdb_writer import DuckDBWriter


def bars():
    frame = pd.DataFrame({'date': pd.to_datetime(['2026-11-19', '2026-11-20']),
                          'open': [1.2, 1.21], 'high': [1.25, 1.25], 'low': [1.19, 1.2],
                          'close': [1.23, 1.24], 'volume': [10000, 20000], 'amount': [12300, 24800]})
    frame.attrs['source'] = 'tencent'
    return frame


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr(extensions, 'date_range', lambda start, end: (start, pd.Timestamp(end)))
    monkeypatch.setattr(extensions.TencentFetcher, 'fetch_daily_bars', lambda *a: bars())


def test_extension_has_only_selected_etf_and_kline_data_interfaces(tmp_path, source):
    result = extensions.download_etf('159919.SZ', '2026-11-19', '2026-11-20', tmp_path)
    target = Path(result['path'])
    manifest = json.loads((target / 'manifest.json').read_text())
    assert manifest['data_category'] == 'extension' and manifest['asset_type'] == 'etf'
    assert manifest['symbol'] == '159919.SZ'
    assert manifest['data_interfaces'] == {'mode': 'allowlist', 'available': ['get_price', 'get_history']}
    assert manifest['trading_rules_verified'] is False and manifest['requires_trading_rules'] is True
    frame = pd.read_parquet(target / 'bars.parquet')
    assert frame.volume.tolist() == [10000, 20000]
    assert frame.money.tolist() == [12300, 24800]
    assert set(p.name for p in target.iterdir()) == {'manifest.json', 'bars.parquet'}
    assert not list(tmp_path.rglob('*.duckdb'))


def test_failed_extension_refresh_keeps_previous_package(tmp_path, source, monkeypatch):
    result = extensions.download_etf('159919.SZ', '2026-11-19', '2026-11-20', tmp_path)
    target = Path(result['path'])
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    monkeypatch.setattr(extensions.TencentFetcher, 'fetch_daily_bars', lambda *a: pd.DataFrame())
    with pytest.raises(ValueError, match='保留'):
        extensions.download_etf('159919.SZ', '2026-11-19', '2026-11-20', tmp_path)
    assert before == {p.name: p.read_bytes() for p in target.iterdir()}


@pytest.mark.parametrize('symbol', ['600000.SS', 'BTCUSDT', '159006.SZ', '../159919.SZ'])
def test_etf_download_rejects_wrong_or_nontrading_symbols(tmp_path, symbol, monkeypatch):
    monkeypatch.setattr(extensions.TencentFetcher, 'fetch_daily_bars', lambda *a: pytest.fail('Unexpected request'))
    with pytest.raises(ValueError):
        extensions.download_etf(symbol, '2026-11-19', '2026-11-20', tmp_path)


@pytest.mark.parametrize('market,stock,fund', [('cn','600000.SS','159919.SZ'), ('us','AAPL.US','SPY.US'),
                                              ('hk','0700.HK','2800.HK'), ('tw','2330.TW','0050.TW'), ('de','SAP.DE','VWCE.DE')])
def test_default_full_and_delta_prices_exclude_etfs_and_keep_source_data(tmp_path, market, stock, fund):
    writer = DuckDBWriter(str(tmp_path / 'data.duckdb'))
    try:
        for symbol in [stock, fund]:
            frame = bars().rename(columns={'amount':'money'}).set_index('date')
            writer.write_market_data(symbol, frame)
        writer.write_stock_metadata(pd.DataFrame({'symbol':[stock,fund],'security_type':['stock','ETF']}))
        full, delta = tmp_path / 'full', tmp_path / 'delta'
        full.mkdir()
        delta.mkdir()
        writer._export_stocks_batch(full, market)
        writer._export_delta_stocks_table(delta, '2026-11-19','2026-11-20',market)
        assert (full / (stock + '.parquet')).exists() and (delta / (stock + '.parquet')).exists()
        assert not (full / (fund + '.parquet')).exists() and not (delta / (fund + '.parquet')).exists()
        assert writer.conn.execute('SELECT count(*) FROM stocks WHERE symbol=?',[fund]).fetchone()[0] == 2
    finally:
        writer.close()


def test_stock_status_export_filters_etf_members(tmp_path):
    writer = DuckDBWriter(':memory:')
    try:
        writer.conn.execute("INSERT INTO benchmark VALUES ('2015-01-01',1,1,1,1,1,1)")
        writer.conn.execute("INSERT INTO stock_status VALUES ('20261120','HALT','[\"600000.SS\",\"159919.SZ\"]')")
        writer._export_metadata(tmp_path)
        assert pd.read_parquet(tmp_path / 'stock_status.parquet').symbols.iloc[0].tolist() == ['600000.SS']
    finally:
        writer.close()


def test_shorter_extension_refresh_keeps_earlier_history(tmp_path, source, monkeypatch):
    result = extensions.download_etf('159919.SZ', '2026-11-19', '2026-11-20', tmp_path)
    monkeypatch.setattr(extensions.TencentFetcher, 'fetch_daily_bars', lambda *a: bars().iloc[1:].copy())
    extensions.download_etf('159919.SZ', '2026-11-20', '2026-11-20', tmp_path)
    assert len(pd.read_parquet(Path(result['path']) / 'bars.parquet')) == 2


def test_interrupted_extension_refresh_recovers_before_merging_history(tmp_path, source, monkeypatch):
    result = extensions.download_etf('159919.SZ', '2026-11-19', '2026-11-20', tmp_path)
    target = Path(result['path'])
    backup = target.with_name('.1d.previous')
    target.rename(backup)
    monkeypatch.setattr(extensions.TencentFetcher, 'fetch_daily_bars', lambda *a: bars().iloc[1:].copy())
    refreshed = extensions.download_etf('159919.SZ', '2026-11-20', '2026-11-20', tmp_path)
    assert pd.read_parquet(target / 'bars.parquet').date.dt.strftime('%Y-%m-%d').tolist() == ['2026-11-19', '2026-11-20']
    assert refreshed['manifest']['rows'] == 2
    assert not backup.exists()


def test_interrupted_corrupt_extension_is_restored_and_preserved(tmp_path, source):
    target = Path(extensions.download_etf('159919.SZ', '2026-11-19', '2026-11-20', tmp_path)['path'])
    (target / 'bars.parquet').write_bytes(b'corrupted')
    target.rename(target.with_name('.1d.previous'))
    with pytest.raises(ValueError, match='哈希'):
        extensions.download_etf('159919.SZ', '2026-11-20', '2026-11-20', tmp_path)
    assert (target / 'bars.parquet').read_bytes() == b'corrupted'


def test_corrupt_extension_cannot_be_replaced_by_partial_history(tmp_path, source):
    result = extensions.download_etf('159919.SZ', '2026-11-19', '2026-11-20', tmp_path)
    path = Path(result['path']) / 'bars.parquet'
    path.write_bytes(b'corrupted')
    with pytest.raises(ValueError, match='哈希'):
        extensions.download_etf('159919.SZ', '2026-11-20', '2026-11-20', tmp_path)
    assert path.read_bytes() == b'corrupted'


def test_invalid_etf_data_does_not_block_default_stock_bundle(tmp_path):
    from tests.test_web_exports import source as seed_export
    from simtradedata.web.exports import export_bundle
    seed_export(tmp_path)
    writer = DuckDBWriter(str(tmp_path / 'cn.duckdb'))
    try:
        writer.conn.execute("UPDATE stocks SET volume=NULL,close=NULL WHERE symbol='159919.SZ'")
    finally:
        writer.close()
    result = export_bundle(tmp_path, 'cn')
    assert result['files']['stocks'] == 1 and result['files']['etfs'] == 0


@pytest.mark.parametrize('market,symbol,currency', [('us','AAPL.US','USD'), ('hk','0700.HK','HKD'),
                                                 ('tw','2330.TW','TWD'), ('de','SAP.DE','EUR')])
def test_foreign_extensions_use_selected_symbol_currency_and_inclusive_range(tmp_path, monkeypatch, market, symbol, currency):
    monkeypatch.setattr(extensions, 'date_range', lambda *a: pytest.fail('Overseas dates must not use Shanghai calendar'))
    requests = []
    frame = bars().rename(columns={'amount': 'money'}).set_index('date')
    frame['money'] = float('nan')
    def fetch(self, symbols, start, end):
        requests.append((symbols, start, end))
        return {symbol: frame}, {}
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', fetch)
    result = extensions.download_foreign(symbol, market, '2026-11-20', '2026-11-20', tmp_path)
    assert requests == [([symbol], '2026-11-20', '2026-11-21')]
    manifest = result['manifest']
    assert manifest['market'] == market.upper() and manifest['price_currency'] == currency
    assert manifest['data_category'] == 'extension' and manifest['source'] == 'yfinance'
    assert manifest['coverage_verified'] is False and manifest['trading_rules_verified'] is False
    assert manifest['data_interfaces']['available'] == ['get_price', 'get_history']
    assert manifest['date_range'] == {'start': '2026-11-20', 'end': '2026-11-20'}
    saved = pd.read_parquet(Path(result['path']) / 'bars.parquet')
    assert len(saved) == 1 and saved.money.isna().all()
    assert not list(tmp_path.rglob('*.duckdb'))


@pytest.mark.parametrize('market,symbol,now', [
    ('us', 'AAPL.US', '2026-11-20T22:00:00Z'),
    ('hk', '0700.HK', '2026-11-20T10:00:00Z'),
    ('tw', '2330.TW', '2026-11-20T07:00:00Z'),
    ('de', 'SAP.DE', '2026-11-20T18:00:00Z'),
])
def test_foreign_download_includes_same_day_closed_session(tmp_path, monkeypatch, market, symbol, now):
    from simtradedata.market_update import completed_session
    from simtradedata.web import market_daily
    def completed(selected):
        return completed_session(selected, now=now)
    monkeypatch.setattr(extensions, 'completed_session', completed)
    monkeypatch.setattr(market_daily, 'completed_session', completed)
    requests = []
    frame = bars().rename(columns={'amount': 'money'}).set_index('date')

    def fetch(self, symbols, start, end):
        requests.append((symbols, start, end))
        return {symbol: frame}, {}

    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', fetch)
    request = {'market': market, 'symbols': [symbol], 'start_date': '2026-11-20', 'end_date': '2026-11-20'}
    assert market_daily.plan(tmp_path, request)['work_pending'] is True
    result = extensions.download_foreign(symbol, market, '2026-11-20', '2026-11-20', tmp_path)
    assert requests == [([symbol], '2026-11-20', '2026-11-21')]
    assert result['manifest']['date_range']['end'] == '2026-11-20'


def test_foreign_download_excludes_an_unfinished_session(tmp_path, monkeypatch):
    from simtradedata.market_update import completed_session
    monkeypatch.setattr(extensions, 'completed_session', lambda market: completed_session(market, now='2026-11-20T18:00:00Z'))
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: pytest.fail('Session is still open'))
    with pytest.raises(ValueError, match='范围'):
        extensions.download_foreign('AAPL.US', 'us', '2026-11-20', '2026-11-20', tmp_path)


@pytest.mark.parametrize('symbol,market', [('AAPL.US','cn'), ('AAPL.US','hk'), ('../AAPL.US','us'),
                                         ('BTCUSDT','us'), ('','us')])
def test_invalid_foreign_extension_rejected_before_fetch(tmp_path, monkeypatch, symbol, market):
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: pytest.fail('Unexpected download'))
    with pytest.raises(ValueError):
        extensions.download_foreign(symbol, market, '2026-11-20', '2026-11-20', tmp_path)


def test_foreign_refresh_merges_history_and_failed_fetch_preserves_package(tmp_path, monkeypatch):
    frame = bars().rename(columns={'amount': 'money'}).set_index('date')
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: ({'AAPL.US': frame}, {}))
    result = extensions.download_foreign('AAPL.US', 'us', '2026-11-19', '2026-11-20', tmp_path)
    extensions.download_foreign('AAPL.US', 'us', '2026-11-20', '2026-11-20', tmp_path)
    target = Path(result['path'])
    assert len(pd.read_parquet(target / 'bars.parquet')) == 2
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: ({}, {}))
    with pytest.raises(ValueError, match='保留'):
        extensions.download_foreign('AAPL.US', 'us', '2026-11-20', '2026-11-20', tmp_path)
    assert before == {p.name: p.read_bytes() for p in target.iterdir()}


@pytest.mark.parametrize('market', ['us', 'hk', 'tw', 'de'])
def test_default_download_routes_reject_unselected_foreign_scope(tmp_path, market):
    from simtradedata.web.plans import validate_request
    from simtradedata.web.jobs import JobManager
    from simtradedata.web.exports import export_bundle, artifact_path, export_status
    request = {'market': market, 'dataset': 'daily', 'mode': 'auto', 'start_date': '2026-11-19',
               'end_date': '2026-11-20', 'symbols': []}
    with pytest.raises(ValueError, match='扩展'):
        validate_request(request)
    (tmp_path / 'export').mkdir()
    old = tmp_path / f'export/simtradedata-{market}.tar.gz'
    old.write_bytes(b'old overseas package')
    with pytest.raises(ValueError, match='扩展'):
        export_bundle(tmp_path, market)
    with pytest.raises(ValueError, match='扩展'):
        artifact_path(tmp_path, market)
    with pytest.raises(ValueError, match='扩展'):
        JobManager(tmp_path).start_export({'market': market})
    assert [row['market'] for row in export_status(tmp_path)['markets']] == ['cn']
    assert old.read_bytes() == b'old overseas package'


def test_web_foreign_worker_publishes_extensions_and_reports_individual_failure(tmp_path, monkeypatch):
    from datetime import date
    from simtradedata.web import market_daily
    request = {'market': 'us', 'dataset': 'daily', 'mode': 'auto', 'start_date': '2026-11-19',
               'end_date': '2026-11-20', 'symbols': ['AAPL.US', 'MSFT.US']}
    monkeypatch.setattr(market_daily, 'completed_session', lambda market: date(2026, 11, 20))
    frame = bars().rename(columns={'amount': 'money'}).set_index('date')
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv',
                        lambda self, symbols, *a: ({'AAPL.US': frame}, {}) if symbols == ['AAPL.US'] else ({}, {}))
    plan = market_daily.plan(tmp_path, request)
    assert plan['data_category'] == 'extension' and plan['units'] == request['symbols']
    result = market_daily.run(tmp_path, request, lambda **event: None)
    assert result['completed_securities'] == 1 and result['validation']['status'] == 'fail'
    assert result['failed_units'][0]['unit'] == 'MSFT.US'
    assert (tmp_path / 'extensions/us/AAPL.US/1d/bars.parquet').exists()
    assert not list(tmp_path.glob('*.duckdb'))
    overview = market_daily.coverage(tmp_path, 'us', '2026-11-19', '2026-11-20', ['AAPL.US'])
    assert overview['datasets'][0]['records'] == 2
    assert overview['datasets'][0]['securities'] == 1
    assert overview['datasets'][0]['coverage_verified'] is False
    assert market_daily.plan(tmp_path, request)['existing_records'] == 2


@pytest.mark.parametrize('market,symbol', [('us', 'AAPL.US'), ('hk', '0700.HK'), ('tw', '2330.TW'), ('de', 'SAP.DE')])
def test_overseas_web_job_launch_and_completion_accept_unknown_coverage(tmp_path, monkeypatch, market, symbol):
    from datetime import date
    from types import SimpleNamespace
    from simtradedata.web import jobs, market_daily
    monkeypatch.setattr(market_daily, 'completed_session', lambda market: date(2026, 11, 20))
    started = []

    def launch(args, **kwargs):
        started.append(json.loads(Path(args[5]).read_text()))
        return SimpleNamespace(stdout=[jobs.EVENT_PREFIX + json.dumps({'stage': 'complete', 'result': {'validation': {'status': 'pass'}}})],
                               wait=lambda: 0)

    monkeypatch.setattr(jobs.subprocess, 'Popen', launch)
    monkeypatch.setattr(jobs.threading, 'Thread', lambda target, args, **kwargs: SimpleNamespace(start=lambda: target(*args)))
    manager = jobs.JobManager(tmp_path)
    request = {'market': market, 'dataset': 'daily', 'mode': 'auto', 'symbols': [symbol],
               'start_date': '2026-11-19', 'end_date': '2026-11-20'}
    preview = manager.preview(request)
    result = manager.start(preview['plan_id'])
    assert started == [request]
    assert result['status'] == 'completed'
    assert result['before'][0]['missing_dates'] is None
    assert result['after'][0]['missing_dates'] is None
    assert not any('覆盖检查失败' in line for line in result['logs'])
    assert manager.active is None


def test_job_summary_preserves_known_counts_and_unknown_categories():
    from simtradedata.web.jobs import summary
    result = summary({'datasets': [{'key': 'daily', 'records': 1, 'securities': 1, 'missing_dates': ['2026-11-19'],
                                    'null_fields': [], 'categories': [{'missing_dates': None}, {'missing_dates': []}]}]})
    assert result[0]['missing_dates'] == 1
    assert [row['missing_dates'] for row in result[0]['categories']] == [None, 0]


def test_extension_cli_uses_foreign_downloader(tmp_path, monkeypatch, capsys):
    from scripts.download_extension import main
    frame = bars().rename(columns={'amount': 'money'}).set_index('date')
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: ({'AAPL.US': frame}, {}))
    assert main(['--market', 'us', '--symbol', 'AAPL.US', '--start-date', '2026-11-19',
                 '--end-date', '2026-11-20', '--output-root', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)['manifest']['market'] == 'US'


def test_market_cli_defaults_to_domestic_and_requires_overseas_symbols(tmp_path, monkeypatch):
    from simtradedata import market_update
    calls = []
    monkeypatch.setattr(market_update, 'update_cn', lambda *args: calls.append('cn') or {'status': 'completed'})
    assert market_update.main(['--data-dir', str(tmp_path), '--cache-dir', str(tmp_path / 'cache')]) == 0
    assert calls == ['cn']
    with pytest.raises(SystemExit) as error:
        market_update.main(['--data-dir', str(tmp_path), '--cache-dir', str(tmp_path / 'cache'), '--markets', 'us'])
    assert error.value.code == 2


@pytest.mark.parametrize('mode', [[], ['--delta', '--base-version', '2026-11-19'], ['--metadata-only']])
def test_export_cli_rejects_overseas_before_touching_files(tmp_path, monkeypatch, mode):
    import sys
    from scripts.export_parquet import main
    database = tmp_path / 'us.duckdb'
    database.write_bytes(b'preserved source')
    monkeypatch.setattr(sys, 'argv', ['export_parquet.py', '--market', 'us', '--db', str(database),
                                   '--output', str(tmp_path / 'package'), *mode])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert database.read_bytes() == b'preserved source'
    assert not (tmp_path / 'package').exists()


@pytest.mark.parametrize('symbol', ['BTC-USD', 'ETH-USD'])
def test_crypto_extension_declares_continuous_calendar_and_source_volume(tmp_path, monkeypatch, symbol):
    frame = bars().rename(columns={'amount': 'money'}).set_index('date')
    frame.index = pd.DatetimeIndex(['2026-11-21', '2026-11-22'], name='date')
    monkeypatch.setattr(extensions, 'date_range', lambda *a: pytest.fail('Crypto dates must allow weekends'))
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: ({symbol: frame}, {}))
    result = extensions.download_crypto(symbol, '2026-11-21', '2026-11-22', tmp_path)
    manifest = result['manifest']
    assert manifest['market'] == 'CRYPTO' and manifest['asset_type'] == 'crypto'
    assert manifest['calendar'] == '24/7' and manifest['timezone'] == 'UTC'
    assert manifest['volume_unit'] == 'source_reported' and manifest['volume_semantics_verified'] is False
    assert manifest['data_interfaces']['available'] == ['get_price','get_history']
    assert manifest['rows'] == 2 and manifest['date_range']['end'] == '2026-11-22'
    assert not list(tmp_path.rglob('*.duckdb'))


def test_crypto_extension_does_not_substitute_a_different_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: pytest.fail('Unexpected fetch'))
    with pytest.raises(ValueError):
        extensions.download_crypto('BTCUSDT', '2026-11-19', '2026-11-20', tmp_path)
