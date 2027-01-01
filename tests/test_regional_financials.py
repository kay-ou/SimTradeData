import json
from pathlib import Path

import pandas as pd
import pytest
import requests

from simtradedata.international_financials import annual_filing_amounts
from simtradedata.tw_valuation import parse_tw_valuation, supplement_tw_valuation
from simtradedata.writers.duckdb_writer import DuckDBWriter


def test_dated_tw_archive_accepts_old_layout_and_preserves_unknown_ratios():
    payload = {'date': '20150105', 'stat': 'OK',
               'fields': ['證券代號', '本益比', '股價淨值比', '殖利率(%)'],
               'data': [['2330', '-', '-2.3', '0'], ['1101', '1,000.5', '-', '2.2']]}
    frame = parse_tw_valuation(payload, '20150105')
    assert pd.isna(frame.pe_ttm.iloc[0]) and frame.pb.iloc[0] == -2.3
    assert frame.dividend_yield_pct.iloc[0] == 0 and frame.pe_ttm.iloc[1] == 1000.5
    with pytest.raises(ValueError, match='requested date'):
        parse_tw_valuation(payload, '20150106')
    empty = parse_tw_valuation({'stat': '很抱歉，沒有符合條件的資料!'}, '20261023')
    assert empty.empty and set(empty) == {'date', 'symbol', 'pe_ttm', 'pb', 'dividend_yield_pct'}


def test_annual_sec_amounts_exclude_quarters_and_other_currency_and_delay_availability():
    def fact(value, filed, start='2024-01-01', currency='CNY'):
        return {'val': value, 'start': start, 'end': '2024-12-31', 'filed': filed,
                'form': '20-F', 'accn': filed + currency}
    payload = {'facts': {'us-gaap': {
        'NetIncomeLoss': {'units': {'CNY': [fact(10, '2025-03-01'), fact(99, '2026-03-01'),
                                          fact(5, '2025-02-01', '2024-10-01')],
                                  'USD': [fact(100, '2025-02-01', currency='USD')]}},
        'Assets': {'units': {'CNY': [{'val': 200, 'end': '2024-12-31', 'filed': '2025-03-03',
                                     'form': '20-F', 'accn': 'balance'}]}}}}}
    frame = annual_filing_amounts(payload, 'CNY', '2025-12-31')
    assert frame.net_profit.iloc[0] == 10 and frame.total_assets.iloc[0] == 200
    assert frame.publ_date.iloc[0] == pd.Timestamp('2025-03-04')
    assert annual_filing_amounts(payload, 'CNY', '2025-02-01').empty


def test_canadian_40f_reports_keep_cad_amounts_and_annual_periods():
    payload = {'facts': {'ifrs-full': {'ProfitLoss': {'units': {'CAD': [
        {'val': 100, 'start': '2024-01-01', 'end': '2024-12-31', 'filed': '2025-03-01',
         'form': '40-F', 'accn': 'annual'},
        {'val': 20, 'start': '2024-10-01', 'end': '2024-12-31', 'filed': '2025-03-01',
         'form': '40-F', 'accn': 'quarter'}]}}}}}
    frame = annual_filing_amounts(payload, 'CAD', '2025-12-31')
    assert frame.net_profit.tolist() == [100.]
    assert frame.publ_date.tolist() == [pd.Timestamp('2025-03-02')]


def test_annual_cashflows_do_not_delay_existing_records_or_expose_later_disclosures():
    def fact(value, filed, start='2024-01-01'):
        return {'val': value, 'start': start, 'end': '2024-12-31', 'filed': filed, 'form': '10-K', 'accn': filed}
    payload = {'facts': {'us-gaap': {
        'NetIncomeLoss': {'units': {'USD': [fact(100, '2025-03-01')]}},
        'NetCashProvidedByUsedInOperatingActivities': {'units': {'USD': [fact(200, '2025-03-01')]}},
        'NetCashProvidedByUsedInInvestingActivities': {'units': {'USD': [fact(-50, '2025-03-03')]}},
        'NetCashProvidedByUsedInFinancingActivities': {'units': {'USD': [fact(20, '2025-03-01', '2024-10-01')]}}
    }}}
    frame = annual_filing_amounts(payload, 'USD', '2025-12-31')
    assert frame.net_operate_cash_flow.tolist() == [200.]
    assert frame.publ_date.tolist() == [pd.Timestamp('2025-03-02')]
    assert 'net_invest_cash_flow' not in frame and 'net_finance_cash_flow' not in frame


def test_parent_income_is_added_only_when_available_with_existing_primary_fields():
    def fact(value, filed):
        return {'val': value, 'start': '2024-01-01', 'end': '2024-12-31', 'filed': filed, 'form': '20-F', 'accn': filed}
    payload = {'facts': {'ifrs-full': {
        'ProfitLoss': {'units': {'EUR': [fact(100, '2025-03-01')]}},
        'ProfitLossAttributableToOwnersOfParent': {'units': {'EUR': [fact(80, '2025-03-03')]}}}}}
    frame = annual_filing_amounts(payload, 'EUR', '2025-12-31')
    assert frame.net_profit.tolist() == [100.] and 'np_parent_company_owners' not in frame
    payload['facts']['ifrs-full']['ProfitLossAttributableToOwnersOfParent']['units']['EUR'][0]['filed'] = '2025-03-01'
    frame = annual_filing_amounts(payload, 'EUR', '2025-12-31')
    assert frame.np_parent_company_owners.tolist() == [80.]


def test_tw_source_access_limit_stops_batches_and_retains_verified_results(tmp_path, monkeypatch):
    frame = pd.DataFrame({'open': 10., 'high': 10., 'low': 10., 'close': 10., 'volume': 100.},
                         index=pd.bdate_range('2015-01-05', periods=40))
    with DuckDBWriter(str(tmp_path / 'tw.duckdb')) as writer:
        writer.write_market_data('2330.TW', frame)
    output = tmp_path / 'supplements'
    (output / 'tw').mkdir(parents=True)
    (output / 'tw/manifest.json').write_text(json.dumps({'market': 'tw', 'evidence': {},
                                                       'unresolved': [], 'datasets': {}}))
    calls = []
    def fetch(item):
        day, root, offline = item
        if not offline:
            calls.append(day)
        if day != '20150105':
            response = requests.Response()
            response.status_code = 428
            raise requests.HTTPError('access limit', response=response)
        result = pd.DataFrame({'date': [pd.Timestamp('2015-01-05')], 'symbol': ['2330.TW'],
                               'pe_ttm': [10.], 'pb': [1.], 'dividend_yield_pct': [2.]})
        return result, {'date': day, 'sha256': 'verified'}
    monkeypatch.setattr('simtradedata.tw_valuation._fetch_day', fetch)
    manifest = supplement_tw_valuation(tmp_path, output, [{'symbol': '2330.TW', 'kind': 'EQUITY'}])
    assert len(calls) == 1 and manifest['twse_valuation']['completed_dates'] == 1
    assert manifest['twse_valuation']['complete_coverage_verified'] is False
    saved = pd.read_parquet(Path(output / 'tw/valuation/2330.TW.parquet'))
    assert len(saved) == 1 and set(saved) == {'date', 'pe_ttm', 'pb'}


@pytest.mark.parametrize('status,body', [(428, b'Access conditions required'), (200, b'<html>Access blocked</html>')])
def test_tw_428_saves_diagnostics_and_prevents_followup_requests(tmp_path, monkeypatch, status, body):
    from simtradedata import tw_valuation
    calls = []
    class Session:
        headers = {}
        def get(self, *args, **kwargs):
            calls.append(kwargs['params']['date'])
            response = requests.Response()
            response.status_code = status
            response._content = body
            response.headers['Content-Type'] = 'text/html'
            response.headers['Retry-After'] = '3600'
            return response
    monkeypatch.setattr(tw_valuation, '_session', None)
    monkeypatch.setattr(tw_valuation, '_last_request', 0.)
    monkeypatch.setattr(tw_valuation.requests, 'Session', Session)
    with pytest.raises((requests.HTTPError, ValueError)):
        tw_valuation._fetch_day(('20261215', tmp_path, False))
    with pytest.raises(ValueError, match='cooldown'):
        tw_valuation._fetch_day(('20261214', tmp_path, False))
    assert calls == ['20261215']
    proof = json.loads((tmp_path / 'access-limit.json').read_text())
    assert proof['status'] == status and proof['headers']['Retry-After'] == '3600'
    assert (tmp_path / 'access-limit-response.txt').read_text() == body.decode()


def test_tw_batch_queries_only_its_budget_and_publishes_partial_coverage(tmp_path, monkeypatch):
    from simtradedata import tw_valuation
    frame = pd.DataFrame({'open': 10., 'high': 10., 'low': 10., 'close': 10., 'volume': 100.},
                         index=pd.bdate_range('2015-01-05', periods=40))
    with DuckDBWriter(str(tmp_path / 'tw.duckdb')) as writer:
        writer.write_market_data('2330.TW', frame)
    output = tmp_path / 'supplements'
    (output / 'tw').mkdir(parents=True)
    (output / 'tw/manifest.json').write_text(json.dumps({'market': 'tw', 'evidence': {},
                                                       'unresolved': [], 'datasets': {}}))
    calls = []
    class Session:
        headers = {}
        def get(self, url, params, **kwargs):
            calls.append(params['date'])
            response = requests.Response()
            response.status_code = 200
            response.url = url + '?date=' + params['date']
            response._content = json.dumps({'date': params['date'], 'stat': 'OK',
                'fields': ['證券代號', '本益比', '股價淨值比', '殖利率(%)'],
                'data': [['2330', '10', '1', '2']]}).encode()
            return response
    monkeypatch.setattr(tw_valuation, '_session', None)
    monkeypatch.setattr(tw_valuation.requests, 'Session', Session)
    monkeypatch.setattr(tw_valuation.time, 'sleep', lambda seconds: None)
    result = supplement_tw_valuation(tmp_path, output, [{'symbol': '2330.TW', 'kind': 'EQUITY'}], max_new_dates=2)
    assert calls == ['20150227', '20150226']
    assert result['twse_valuation']['completed_dates'] == 2
    assert result['twse_valuation']['new_requests_in_batch'] == 2
    assert result['twse_valuation']['all_requested_source_dates_resolved'] is False
    assert not (output / 'raw/twse-valuation/access-limit.json').exists()
    assert len(pd.read_parquet(output / 'tw/valuation/2330.TW.parquet')) == 2
