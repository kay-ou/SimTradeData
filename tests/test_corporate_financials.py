import json

import pandas as pd
import pytest

from simtradedata.corporate_financials import (
    parse_basf_annual,
    parse_published_european_annual,
    write_published_financials,
)
from simtradedata.deskx_release import sha256


def statements(unit='Million €', date='February 27, 2026'):
    footer = f'<p>BASF Report 2025</p><p>Published on {date}</p>'
    def table(rows):
        return footer + f'<table><thead><tr><th>{unit}</th><th>Note</th><th>2025</th><th>2024</th></tr></thead>' + ''.join(
            '<tr>' + ''.join(f'<td>{value}</td>' for value in row) + '</tr>' for row in rows) + '</table>'
    balance = table([['Total assets', '', '100', '90'], ['Equity', '', '40', '35'],
        ['Equity attributable to shareholders of BASF SE', '', '38', '33'],
        ['Current liabilities', '', '20', '20'], ['Noncurrent liabilities', '', '40', '35']])
    income = table([['Sales revenue', '', '50', '45'],
                    ['of which attributable to shareholders of BASF SE (net income)', '', '–1', '2']])
    return balance, income


def test_issuer_annuals_keep_parent_equity_units_and_delayed_comparative_availability():
    frame, proof = parse_basf_annual(*statements(), 2025, '2026-12-17')
    assert frame.total_assets.tolist() == [90000000, 100000000]
    assert frame.total_shareholder_equity.tolist() == [33000000, 38000000]
    assert frame.net_profit.tolist() == [2000000, -1000000]
    assert frame.publ_date.dt.strftime('%Y-%m-%d').tolist() == ['2026-02-28', '2026-02-28']
    assert proof['comparative_values_may_be_restated'] is True


@pytest.mark.parametrize('unit,date', [('Million $', 'February 27, 2026'), ('Million €', 'February 27, 2027')])
def test_issuer_annuals_reject_unverified_units_or_future_publication(unit, date):
    with pytest.raises(ValueError, match='unit|cutoff'):
        parse_basf_annual(*statements(unit, date), 2025, '2026-12-17')


def european_statements(day='2026-02-26', unit='€ millions'):
    report = '<script type="application/ld+json">' + json.dumps({'@graph': [
        {'@type': 'Report', 'name': 'Deutsche Telekom Annual Report 2025', 'datePublished': day}
    ]}) + '</script>'

    def table(rows):
        return f'<p>{unit}</p><table><tr><th>Item</th><th>2025</th><th>2024</th></tr>' + ''.join(
            '<tr>' + ''.join(f'<td>{value}</td>' for value in row) + '</tr>' for row in rows) + '</table>'

    balance = table([['Total assets', 100, 90], ['Liabilities', 60, 55],
                     ['Shareholders’ equity', 40, 35],
                     ['Issued capital and reserves attributable to owners of the parent', 38, 33]])
    income = table([['Net revenue', 50, 45],
                    ['Profit (loss) attributable to the owners of the parent (net profit (loss))', '(1)', 2]])
    return report, balance, income


def test_european_reports_distinguish_parent_equity_and_use_verified_publication():
    frame, proof = parse_published_european_annual(*european_statements(), 'DTE.DE', 2025, '2026-12-17')
    assert frame.total_shareholder_equity.tolist() == [33000000, 38000000]
    assert frame.net_profit.tolist() == [2000000, -1000000]
    assert frame.np_parent_company_owners.tolist() == frame.net_profit.tolist()
    assert frame.publ_date.dt.strftime('%Y-%m-%d').tolist() == ['2026-02-27'] * 2
    assert proof['currency'] == 'EUR'


@pytest.mark.parametrize('day,unit', [('2027-02-26', '€ millions'), ('2026-02-26', 'USD millions')])
def test_european_reports_reject_future_dates_or_wrong_currency(day, unit):
    with pytest.raises(ValueError, match='cutoff|unit'):
        parse_published_european_annual(*european_statements(day, unit), 'DTE.DE', 2025, '2026-12-17')


def test_european_reports_reject_ambiguous_structured_publication():
    report, balance, income = european_statements()
    with pytest.raises(ValueError, match='uniquely established'):
        parse_published_european_annual(report + report, balance, income, 'DTE.DE', 2025, '2026-12-17')


def published_fixture(tmp_path):
    data, output = tmp_path / 'data', tmp_path / 'supplements'
    evidence = data / 'deskx-releases/evidence/de'
    evidence.mkdir(parents=True)
    (evidence / 'catalogue.json').write_text(json.dumps({'securities': [{'symbol': 'ADS.DE', 'kind': 'EQUITY'}]}))
    release = data / 'deskx-releases/de'
    release.mkdir()
    (release / 'data-de.json').write_text(json.dumps({'date_range': {'end': '2026-12-17'}}))
    (output / 'de/fundamentals').mkdir(parents=True)
    (output / 'de/manifest.json').write_text(json.dumps({'evidence': {}, 'datasets': {}}))
    source = tmp_path / 'source.html'
    source.write_text('verified issuer statement')
    proof = {'source': 'https://issuer.example/report', 'currency': 'EUR',
             'source_receipts': [{'local_path': str(source), 'sha256': sha256(source)}]}
    return data, output, proof


def test_published_writer_preserves_earlier_records_and_source_hashes(tmp_path):
    data, output, proof = published_fixture(tmp_path)
    path = output / 'de/fundamentals/ADS.DE.parquet'
    old = pd.DataFrame({'date': pd.to_datetime(['2024-12-31']), 'publ_date': pd.to_datetime(['2025-03-05']),
                        'total_assets': [90.]})
    old.to_parquet(path, index=False)
    later = pd.DataFrame({'date': pd.to_datetime(['2024-12-31', '2025-12-31']),
                         'publ_date': pd.to_datetime(['2026-03-05', '2026-03-05']),
                         'total_assets': [91., 100.], 'net_operate_cash_flow': [1., 2.]})
    manifest = write_published_financials(data, output, 'de', 'ADS.DE', later, proof)
    result = pd.read_parquet(path)
    pd.testing.assert_frame_equal(result.iloc[:1][list(old)].reset_index(drop=True), old)
    assert pd.isna(result.iloc[0].net_operate_cash_flow)
    assert result.iloc[1].net_operate_cash_flow == 2
    assert manifest['evidence']['ADS.DE']['financials']['issuer_publications'] == [proof]


@pytest.mark.parametrize('invalid', ['hash', 'future', 'not_equity'])
def test_published_writer_rejects_invalid_source_or_eligibility(tmp_path, invalid):
    data, output, proof = published_fixture(tmp_path)
    if invalid == 'hash':
        proof['source_receipts'][0]['sha256'] = '0' * 64
    frame = pd.DataFrame({'date': pd.to_datetime(['2025-12-31']),
                          'publ_date': pd.to_datetime(['2027-01-01' if invalid == 'future' else '2026-03-05']),
                          'total_assets': [100.]})
    with pytest.raises(ValueError, match='hash|availability|equity'):
        write_published_financials(data, output, 'de', 'ETF.DE' if invalid == 'not_equity' else 'ADS.DE', frame, proof)
