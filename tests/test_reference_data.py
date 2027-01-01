"""Official VIX and Treasury reference data: units, timing and publication."""

import json

import pandas as pd
import pytest

from simtradedata import etf_research as research
from simtradedata.fetchers.etf_research_parsers import treasury_yield_frame, vix_frame


VIX = 'DATE,OPEN,HIGH,LOW,CLOSE\n11/19/2026,20,22,19,21\n11/20/2026,21,23,20,22\n'
RATES = ('observation_date,DGS3MO,DGS2,DGS10\n'
         '2026-11-19,4.5,4.0,3.8\n2026-11-20,4.4,3.9,4.1\n')


def test_vix_units_and_unknown_publication():
    frame = vix_frame(VIX, '2026-11-20', pd.Timestamp('2026-11-20'))
    assert frame.date.tolist() == [pd.Timestamp('2026-11-20')]
    assert frame.close.tolist() == [22]
    assert 'volume' not in frame and 'money' not in frame
    assert frame.available_at.isna().all() and frame.published_at.isna().all()
    assert not frame.signal_eligible.any()


@pytest.mark.parametrize('text', [
    'DATE,CLOSE\n11/20/2026,22\n',
    VIX + '11/20/2026,21,23,20,22\n',
    VIX.replace('21,23,20,22', '24,23,20,22'),
    VIX.replace('21,23,20,22', '21,23,20,nan'),
    VIX.replace('11/20/2026', 'bad-date'),
    VIX.replace('21,23,20,22', '21,23,20,-1'),
    '<html>blocked</html>',
])
def test_vix_invalid_schema_dates_and_prices_are_rejected(text):
    with pytest.raises(ValueError):
        vix_frame(text, '2026-11-19', pd.Timestamp('2026-11-20'))


def test_out_of_range_vix_prices_do_not_block_requested_history():
    text = 'DATE,OPEN,HIGH,LOW,CLOSE\n01/01/1992,25,10,9,10\n' + VIX.split('\n', 1)[1]
    frame = vix_frame(text, '2013-01-01', pd.Timestamp('2026-11-19'))
    assert frame.date.tolist() == [pd.Timestamp('2026-11-19')]


def test_treasury_percent_units_and_negative_spread():
    frame = treasury_yield_frame(RATES, '2026-11-19', pd.Timestamp('2026-11-20'))
    assert frame.yield_3m_pct.tolist() == [4.5, 4.4]
    assert frame.spread_10y_2y_pp.tolist() == pytest.approx([-.2, .2])
    assert frame.published_at.isna().all() and frame.available_at.isna().all()
    assert not frame.signal_eligible.any()


def test_missing_yields_remain_unknown_and_holidays_are_not_filled():
    text = RATES + '2026-11-23,.,3.8,\n2026-11-24,,,\n'
    frame = treasury_yield_frame(text, '2026-11-19', pd.Timestamp('2026-11-24'))
    assert frame.date.dt.strftime('%Y-%m-%d').tolist() == ['2026-11-19', '2026-11-20', '2026-11-23']
    assert pd.isna(frame.iloc[-1].yield_3m_pct)
    assert pd.isna(frame.iloc[-1].yield_10y_pct)
    assert pd.isna(frame.iloc[-1].spread_10y_2y_pp)


@pytest.mark.parametrize('text', [
    'observation_date,DGS10\n2026-11-20,4.1\n',
    RATES + '2026-11-20,4.4,3.9,4.1\n',
    RATES.replace('4.4,3.9,4.1', 'bad,3.9,4.1'),
    RATES.replace('4.4,3.9,4.1', 'inf,3.9,4.1'),
    RATES.replace('2026-11-20', 'invalid'),
    'observation_date,DGS3MO,DGS2,DGS10\n2026-11-20,,,\n',
])
def test_treasury_invalid_values_or_schema_are_rejected(text):
    with pytest.raises(ValueError):
        treasury_yield_frame(text, '2026-11-19', pd.Timestamp('2026-11-20'))


@pytest.fixture
def reference_sources(monkeypatch):
    calls = []
    monkeypatch.setattr(research, 'default_end_date', lambda through=None: pd.Timestamp('2026-11-20'))
    monkeypatch.setattr(research, 'REFERENCE_UNITS', ['vix', 'us_treasury'])
    monkeypatch.setattr(research, '_fund', lambda *a: [
        ('nav/513100.SS', pd.DataFrame({'date': [pd.Timestamp('2026-11-20')], 'unit_nav': [1.]}), {}, 'test')])

    def response(url, post, headers):
        calls.append(url)
        content = VIX if 'cboe.com' in url else RATES
        return type('Response', (), {'content': content.encode()})()

    monkeypatch.setattr(research, '_response', response)
    return calls


def test_update_export_and_cached_receipts_preserve_reference_evidence(tmp_path, reference_sources):
    result = research.update(tmp_path, ['513100.SS'], start='2026-11-19', end='2026-11-20')
    assert not result['failed_units']
    manifest = research._manifest(tmp_path / 'etf_research')
    assert {'indexes/vix', 'rates/us_treasury'} <= manifest['datasets'].keys()
    for key in ['indexes/vix', 'rates/us_treasury']:
        record = manifest['datasets'][key]
        assert not record['identity']['historical_vintages_verified']
        assert len(record['sources']) == 1
        evidence = json.loads((tmp_path / 'etf_research' / record['sources'][0]).read_text())
        assert evidence['retrieved_at_utc'] and evidence['sha256']
    repeat = research.update(tmp_path, ['513100.SS'], start='2026-11-19', end='2026-11-20')
    assert repeat['skipped'] == 3 and len(reference_sources) == 2
    output = tmp_path / 'export'
    assert research.export(tmp_path, output) == 3
    frame = pd.read_parquet(output / 'etf_research/rates/us_treasury.parquet')
    assert frame.spread_10y_2y_pp.tolist() == pytest.approx([-.2, .2])
    assert not frame.signal_eligible.any()
    exported = json.loads((output / 'etf_research/manifest.json').read_text())
    assert exported['datasets']['indexes/vix']['identity']['source'] == 'Cboe'


@pytest.mark.parametrize('failed_source', ['cboe.com', 'fred.stlouisfed.org'])
def test_failed_refresh_keeps_previous_reference_version(tmp_path, monkeypatch, reference_sources, failed_source):
    research.update(tmp_path, ['513100.SS'], start='2026-11-19', end='2026-11-20')
    root = tmp_path / 'etf_research'
    key = 'indexes/vix' if failed_source == 'cboe.com' else 'rates/us_treasury'
    previous = research._manifest(root)['datasets'][key]
    original_response = research._response

    def fail(url, post, headers):
        if failed_source in url:
            return type('Response', (), {'content': b'<html>unavailable</html>'})()
        return original_response(url, post, headers)

    monkeypatch.setattr(research, '_response', fail)
    result = research.update(tmp_path, ['513100.SS'], start='2026-11-19', end='2026-11-20', force=True)
    assert result['failed_units']
    assert research._manifest(root)['datasets'][key] == previous
    assert (root / previous['path']).exists()


def test_source_annual_rates_are_not_converted_to_daily_returns(tmp_path, reference_sources):
    client = research.SourceClient(tmp_path, 'test')
    key, frame, identity, _ = research._treasury(client, pd.Timestamp('2026-11-20'), '2026-11-19')[0]
    assert key == 'rates/us_treasury'
    assert identity['rate_unit'] == 'percent'
    assert identity['spread_unit'] == 'percentage_points'
    assert 'close' not in frame and 'daily_return' not in frame


def test_missing_entire_maturity_is_not_invented_or_discarded():
    text = 'observation_date,DGS3MO,DGS2,DGS10\n2026-11-20,,0,-0.1\n'
    frame = treasury_yield_frame(text, '2026-11-20', pd.Timestamp('2026-11-20'))
    assert len(frame) == 1 and frame.yield_3m_pct.isna().all()
    assert frame.yield_2y_pct.tolist() == [0]
    assert frame.spread_10y_2y_pp.tolist() == [-.1]
