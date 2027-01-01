import hashlib
import json

import pandas as pd
import pytest

from simtradedata.international_financials import supplement_cross_market_financials


@pytest.fixture
def sources(tmp_path):
    data, output = tmp_path / 'data', tmp_path / 'supplements'
    catalogue = data / 'deskx-releases/evidence/de'
    catalogue.mkdir(parents=True)
    (catalogue / 'catalogue.json').write_text(json.dumps({'securities': [
        {'symbol': 'NEW.DE', 'name': 'Example Inc.', 'kind': 'EQUITY', 'currency': 'EUR'}]}))
    release = data / 'deskx-releases/de'
    release.mkdir(parents=True)
    (release / 'data-de-test.json').write_text(json.dumps({'date_range': {'end': '2025-12-31'}}))
    target = output / 'de'
    (target / 'fundamentals').mkdir(parents=True)
    old = pd.DataFrame({'date': [pd.Timestamp('2024-12-31')], 'publ_date': ['2025-03-02'], 'total_assets': [50.]})
    old.to_parquet(target / 'fundamentals/OLD.DE.parquet', index=False)
    (target / 'manifest.json').write_text(json.dumps({'market': 'de', 'datasets': {}, 'evidence': {},
        'unresolved': [{'symbol': 'NEW.DE', 'dataset': 'financials'}]}))
    audit = {'markets': {'de': {'qualified': [{'symbol': 'NEW.DE', 'name': 'Example Inc.',
        'cik': 123, 'financial_currency': 'USD', 'already_released': False}]}}}
    (output / 'cross-market-financial-feasibility.json').write_text(json.dumps(audit))
    facts = data / 'us_facts'
    facts.mkdir()
    payload = {'cik': 123, 'entityName': 'EXAMPLE INC.', 'facts': {'us-gaap': {'Assets': {'units': {'USD': [
        {'val': 100, 'end': '2024-12-31', 'filed': '2025-03-01', 'form': '10-K', 'accn': 'filing'}]}}}}}
    return data, output, payload


def write_cache(data, payload):
    path = data / 'us_facts/CIK0000000123.json'
    path.write_text(json.dumps(payload))
    path.with_suffix('.receipt.json').write_text(json.dumps({
        'url': 'https://data.sec.gov/api/xbrl/companyfacts/CIK0000000123.json',
        'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
        'retrieved_at_utc': pd.Timestamp.now(tz='UTC').isoformat()}))


def test_cross_market_financials_preserve_amount_units_and_existing_history(sources):
    data, output, payload = sources
    write_cache(data, payload)
    old = (output / 'de/fundamentals/OLD.DE.parquet').read_bytes()
    result = supplement_cross_market_financials(data, output, 'de')
    frame = pd.read_parquet(output / 'de/fundamentals/NEW.DE.parquet')
    assert frame.total_assets.tolist() == [100.]
    assert pd.to_datetime(frame.publ_date).tolist() == [pd.Timestamp('2025-03-02')]
    evidence = result['evidence']['NEW.DE']['financials']
    assert evidence['currency'] == 'USD' and evidence['valuation_supported'] is False
    assert set(frame) == {'date', 'publ_date', 'total_assets'}
    assert result['unresolved'] == []
    assert (output / 'de/fundamentals/OLD.DE.parquet').read_bytes() == old


@pytest.mark.parametrize('change', ['name', 'cik', 'currency', 'hash', 'etf'])
def test_cross_market_financials_reject_unverified_identity_currency_or_cache(sources, change):
    data, output, payload = sources
    if change == 'name':
        payload['entityName'] = 'Another Inc.'
    elif change == 'cik':
        payload['cik'] = 999
    elif change == 'currency':
        payload['facts']['us-gaap']['Assets']['units']['EUR'] = payload['facts']['us-gaap']['Assets']['units']['USD']
    elif change == 'etf':
        path = data / 'deskx-releases/evidence/de/catalogue.json'
        path.write_text(path.read_text().replace('EQUITY', 'ETF'))
    write_cache(data, payload)
    if change == 'hash':
        path = data / 'us_facts/CIK0000000123.json'
        path.write_text(path.read_text() + ' ')
    with pytest.raises(ValueError, match='ambiguous|not verified'):
        supplement_cross_market_financials(data, output, 'de')
    assert not (output / 'de/fundamentals/NEW.DE.parquet').exists()
