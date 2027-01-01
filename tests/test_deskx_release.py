import hashlib
import json
import tarfile

import pandas as pd
import pytest

from simtradedata.deskx_release import LANGUAGE_MARKETS, build_market_release, build_extension_release, enrich_market_release
from simtradedata.writers.duckdb_writer import DuckDBWriter


@pytest.mark.parametrize('market,symbol,fund', [('us','AAPL.US','SPY.US'), ('de','SAP.DE','VWCE.DE'),
                                             ('tw','2330.TW','0050.TW'), ('hk','0700.HK','2800.HK')])
def test_regional_release_contains_verified_stock_history_and_client_metadata(tmp_path, market, symbol, fund):
    database = tmp_path / f'{market}.duckdb'
    frame = pd.DataFrame({'open': 10., 'high': 11., 'low': 9., 'close': 10.5,
                          'volume': 1000, 'money': float('nan')}, index=pd.to_datetime(['2026-11-19','2026-11-20']))
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data(symbol, frame)
        writer.write_market_data(fund, frame)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    catalogue = [{'symbol': symbol, 'kind': 'EQUITY', 'name': 'Stock'}, {'symbol': fund, 'kind': 'ETF'}]
    output = tmp_path / 'releases'
    receipt = build_market_release(tmp_path, output, market, catalogue, {symbol: 100})
    archive = output / market / receipt['archive']
    assert receipt['version'] == '2026-11-20' and receipt['data_category'] == 'extension'
    assert receipt['archive_sha256'] == hashlib.sha256(archive.read_bytes()).hexdigest()
    with tarfile.open(archive) as package:
        assert f'{market}/stocks/{symbol}.parquet' in package.getnames()
        assert f'{market}/stocks/{fund}.parquet' not in package.getnames()
        manifest = json.load(package.extractfile(f'{market}/manifest.json'))
        assert manifest['included_stock_symbols'] == 1 and manifest['source_rows'] == 2
        assert manifest['data_interfaces']['available'] == ['get_price','get_history']
        assert manifest['coverage_verified'] is False and manifest['trading_rules_verified'] is False
        assert {f'{market}/metadata/{name}.parquet' for name in ['stock_metadata','trade_days','benchmark']} <= set(package.getnames())
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_failed_hk_build_preserves_previous_published_assets(tmp_path):
    with DuckDBWriter(str(tmp_path / 'hk.duckdb')) as writer:
        frame = pd.DataFrame({'open':[1.], 'high':[1.], 'low':[1.], 'close':[1.], 'volume':[1.]},
                             index=pd.to_datetime(['2026-11-20']))
        writer.write_market_data('0700.HK', frame)
    output = tmp_path / 'releases/hk'
    output.mkdir(parents=True)
    previous = output / 'previous.tar.gz'
    previous.write_bytes(b'preserved')
    with pytest.raises(ValueError, match='board lots'):
        build_market_release(tmp_path, tmp_path / 'releases', 'hk', [{'symbol':'0700.HK','kind':'EQUITY'}])
    assert previous.read_bytes() == b'preserved' and list(output.iterdir()) == [previous]


def test_five_deskx_language_markets_are_independent():
    assert LANGUAGE_MARKETS == {'zh':'cn','en':'us','de':'de','zh-TW':'tw','zh-HK':'hk'}


def test_independent_extension_archive_retains_capabilities_and_checks_hash(tmp_path, monkeypatch):
    from simtradedata import extensions
    frame = pd.DataFrame({'open':[1.], 'high':[1.], 'low':[1.], 'close':[1.], 'volume':[1.], 'money':[None]},
                         index=pd.to_datetime(['2026-11-20']))
    monkeypatch.setattr(extensions.YFinanceFetcher, 'fetch_batch_ohlcv', lambda *a: ({'BTC-USD':frame}, {}))
    source = extensions.download_crypto('BTC-USD', '2026-11-20', '2026-11-20', tmp_path / 'data')
    receipt = build_extension_release(source['path'], tmp_path / 'releases')
    archive = tmp_path / 'releases/extensions/BTC-USD' / receipt['archive']
    with tarfile.open(archive) as package:
        manifest = json.load(package.extractfile('extensions/crypto/BTC-USD/1d/manifest.json'))
        assert manifest['data_interfaces']['available'] == ['get_price','get_history']
        assert len(package.getnames()) == 2
    from pathlib import Path
    (Path(source['path']) / 'bars.parquet').write_bytes(b'corrupted')
    before = archive.read_bytes()
    with pytest.raises(ValueError, match='hash'):
        build_extension_release(source['path'], tmp_path / 'releases')
    assert archive.read_bytes() == before


def test_enrichment_keeps_stock_scope_and_declares_only_verified_interfaces(tmp_path):
    from pathlib import Path
    frame = pd.DataFrame({'open':[10.], 'high':[10.], 'low':[10.], 'close':[10.], 'volume':[100.]},
                          index=pd.to_datetime(['2026-11-20']))
    with DuckDBWriter(str(tmp_path / 'us.duckdb')) as writer:
        writer.write_market_data('AAPL.US',frame)
    base = tmp_path / 'base'
    build_market_release(tmp_path,base,'us',[{'symbol':'AAPL.US','kind':'EQUITY'}])
    supplements = tmp_path / 'supplements'
    (supplements / 'fundamentals').mkdir(parents=True)
    pd.DataFrame({'date':pd.to_datetime(['2026-09-30']),'publ_date':['2026-11-01'],'net_profit':[100.]}).to_parquet(
        supplements / 'fundamentals/AAPL.US.parquet',index=False)
    (supplements / 'manifest.json').write_text(json.dumps({'market':'us','observed_at':'2026-12-31',
        'evidence':{'AAPL.US':{'financials':{'source':'SEC','companyfacts_sha256':'checked'}}}}))
    receipt = enrich_market_release(base / 'us',supplements,tmp_path / 'enriched','us')
    assert receipt['data_interfaces']['available'] == ['get_price','get_history','get_fundamentals']
    with tarfile.open(Path(tmp_path / 'enriched/us') / receipt['archive']) as package:
        assert 'us/fundamentals/AAPL.US.parquet' in package.getnames()
        assert not any(name.startswith('us/exrights/') for name in package.getnames())


def test_tw_valuation_enrichment_requires_daily_availability_proof(tmp_path):
    from pathlib import Path
    frame = pd.DataFrame({'open': [10.], 'high': [10.], 'low': [10.], 'close': [10.], 'volume': [100.]},
                         index=pd.to_datetime(['2026-11-20']))
    with DuckDBWriter(str(tmp_path / 'tw.duckdb')) as writer:
        writer.write_market_data('2330.TW', frame)
    base = tmp_path / 'base'
    build_market_release(tmp_path, base, 'tw', [{'symbol': '2330.TW', 'kind': 'EQUITY'}])
    supplements = tmp_path / 'supplements'
    (supplements / 'valuation').mkdir(parents=True)
    pd.DataFrame({'date': pd.to_datetime(['2026-11-20']), 'pe_ttm': [10.], 'pb': [1.]}).to_parquet(
        supplements / 'valuation/2330.TW.parquet', index=False)
    proof = {'market': 'tw', 'observed_at': '2026-12-31', 'evidence': {
        '2330.TW': {'valuation': {'source': 'TWSE', 'point_in_time_verified': False,
                                'availability': 'after_market_close_on_date'}}}}
    manifest = supplements / 'manifest.json'
    manifest.write_text(json.dumps(proof))
    with pytest.raises(ValueError, match='availability'):
        enrich_market_release(base / 'tw', supplements, tmp_path / 'enriched', 'tw')
    proof['evidence']['2330.TW']['valuation']['point_in_time_verified'] = True
    manifest.write_text(json.dumps(proof))
    research = tmp_path / 'research'
    research.mkdir()
    (research / 'snapshot.csv').write_text('symbol,value\n2330,100\n')
    (research / 'manifest.json').write_text(json.dumps({'data_category': 'research',
        'data_interfaces': {'available': ['get_fundamentals']}}))
    with pytest.raises(ValueError, match='research'):
        enrich_market_release(base / 'tw', supplements, tmp_path / 'enriched', 'tw', research=research)
    (research / 'manifest.json').write_text(json.dumps({'data_category': 'research',
        'data_interfaces': {'available': []}}))
    receipt = enrich_market_release(base / 'tw', supplements, tmp_path / 'enriched', 'tw', research=research)
    assert receipt['version'] == '2026-11-20' and receipt['package_revision']
    assert receipt['tag'] == 'data-tw-2026-11-20' and receipt['date_range']['end'] == '2026-11-20'
    assert receipt['data_interfaces']['available'] == ['get_price', 'get_history', 'get_fundamentals']
    assert receipt['historical_evidence']['valuation_availability'] == 'after_market_close_on_date'
    assert receipt['data_interfaces']['coverage_by_dataset']['valuation']['date_coverage']['2330.TW'] == {
        'rows': 1, 'first_date': '2026-11-20', 'last_date': '2026-11-20'}
    with tarfile.open(Path(tmp_path / 'enriched/tw') / receipt['archive']) as package:
        assert 'tw/valuation/2330.TW.parquet' in package.getnames()
        assert 'tw/research/snapshot.csv' in package.getnames()
        assert receipt['research_data']['data_interfaces']['available'] == []
