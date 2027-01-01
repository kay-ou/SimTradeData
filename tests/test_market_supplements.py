import copy
import json

import pandas as pd
import pytest

from simtradedata.market_supplements import parse_actions
from simtradedata.fetchers.sec_facts import filing_snapshots
from tests.test_sec_facts import facts


@pytest.mark.parametrize('partial,interrupted', [(False, False), (True, False), (False, True)])
def test_refresh_retains_failed_and_unattempted_supplements(tmp_path, monkeypatch, partial, interrupted):
    from simtradedata import market_supplements
    from simtradedata.writers.duckdb_writer import DuckDBWriter

    output = tmp_path / 'supplements'
    previous = output / 'de'
    for dataset in ['exrights', 'fundamentals', 'valuation']:
        (previous / dataset).mkdir(parents=True)
    for symbol in ['SAP.DE', 'ADS.DE']:
        pd.DataFrame({'date': pd.to_datetime(['2026-01-15']), 'dividend': [1.]}).to_parquet(previous / 'exrights' / (symbol + '.parquet'))
    pd.DataFrame({'date': pd.to_datetime(['2025-12-31']), 'total_assets': [100.]}).to_parquet(previous / 'fundamentals/ADS.DE.parquet')
    pd.DataFrame({'date': pd.to_datetime(['2026-01-15']), 'pe_ratio': [10.]}).to_parquet(previous / 'valuation/ADS.DE.parquet')
    old = {'market': 'de', 'datasets': {'exrights': 2, 'fundamentals': 1, 'valuation': 1},
           'evidence': {'SAP.DE': {'exrights': {'source': 'old-sap'}},
                        'ADS.DE': {'exrights': {'source': 'official-adidas'}, 'financials': {'source': 'official-financials'}}},
           'corporate_financials': {'ADS.DE': {'rows': 1}},
           'unresolved': [{'symbol': 'OTHER.DE', 'dataset': 'exrights', 'reason': 'pending'}]}
    (previous / 'manifest.json').write_text(json.dumps(old))
    preserved = {str(path.relative_to(previous)): path.read_bytes() for path in previous.rglob('*.parquet')}
    if interrupted:
        previous.rename(output / '.de.previous')
    with DuckDBWriter(str(tmp_path / 'de.duckdb')) as writer:
        for symbol in ['SAP.DE', 'ADS.DE']:
            frame = prices()
            for field in ['open', 'high', 'low']:
                frame[field] = frame.close
            frame['money'] = float('nan')
            writer.write_market_data(symbol, frame)
            writer.write_exrights(symbol, pd.DataFrame({'date': pd.to_datetime(['2026-01-15']), 'dividend': [1.]}))

    class InlinePool:
        def __init__(self, initializer, initargs, **kwargs):
            initializer(*initargs)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def map(self, function, items):
            return map(function, items)

    def fetch(symbol, *args):
        if symbol == 'SAP.DE' and partial:
            return pd.DataFrame({'allotted_ps': [0.], 'dividend': [2.]}, index=pd.DatetimeIndex(['2026-01-15'], name='date')), {'source': 'new-sap'}
        raise ValueError('No verified cached source; upstream refresh is pending')

    monkeypatch.setattr(market_supplements, 'ProcessPoolExecutor', InlinePool)
    monkeypatch.setattr(market_supplements, 'fetch_actions', fetch)
    catalogue = [{'symbol': symbol, 'kind': 'EQUITY'} for symbol in ['SAP.DE', 'ADS.DE']]
    result = market_supplements.build_supplements(tmp_path, output, 'de', catalogue, workers=1, offline=True)
    assert result['datasets'] == old['datasets']
    assert result['corporate_financials'] == old['corporate_financials']
    assert result['evidence']['ADS.DE'] == old['evidence']['ADS.DE']
    assert any(item['symbol'] == 'ADS.DE' for item in result['unresolved'])
    assert any(item['symbol'] == 'OTHER.DE' for item in result['unresolved'])
    for path, content in preserved.items():
        if path == 'exrights/SAP.DE.parquet' and partial:
            assert pd.read_parquet(previous / path).dividend.tolist() == [2.]
            assert result['evidence']['SAP.DE']['exrights']['source'] == 'new-sap'
        else:
            assert (previous / path).read_bytes() == content
    assert not (output / '.de.previous').exists()


def chart():
    def stamp(day):
        return int(pd.Timestamp(day, tz='UTC').timestamp())
    return {'chart': {'error': None, 'result': [{
        'meta': {'symbol': 'AAPL', 'currency': 'USD', 'instrumentType': 'EQUITY'},
        'timestamp': [stamp('2026-01-02T14:30:00'), stamp('2026-02-02T14:30:00')],
        'indicators': {'quote': [{'close': [25., 26.]}]},
        'events': {'dividends': {'a': {'date': stamp('2026-01-15T14:30:00'), 'amount': .25}},
                   'splits': {'b': {'date': stamp('2026-02-02T14:30:00'), 'numerator': 4, 'denominator': 1}}},
    }]}}


def prices():
    return pd.DataFrame({'close': [100., 100., 26.], 'volume': [10., 10., 40.]},
                        index=pd.to_datetime(['2026-01-15','2026-01-30','2026-02-02']))


def test_dividends_restore_event_date_units_and_match_saved_month_close():
    frame, checked = parse_actions(chart(), 'AAPL.US', 'us', prices())
    assert checked == 1
    assert frame.loc['2026-01-15', 'dividend'] == 1.
    assert frame.loc['2026-02-02', 'allotted_ps'] == 3.
    assert frame.exer_forward_a.notna().all()


@pytest.mark.parametrize('field,value', [('symbol','MSFT'),('currency','EUR'),('instrumentType','ETF')])
def test_actions_reject_wrong_identity_currency_and_type(field, value):
    payload = chart()
    payload['chart']['result'][0]['meta'][field] = value
    with pytest.raises(ValueError, match='identity'):
        parse_actions(payload, 'AAPL.US', 'us', prices())


def test_unmatched_split_adjusted_prices_cannot_enable_exrights():
    frame = prices()
    frame.loc['2026-01-30','close'] = 25.
    with pytest.raises(ValueError, match='split basis'):
        parse_actions(chart(), 'AAPL.US', 'us', frame)


def test_exact_daily_quote_resolves_a_missing_calendar_month_end():
    payload = chart()
    payload['chart']['result'][0]['indicators']['quote'][0]['close'][0] = 25.5
    frame, checked = parse_actions(payload, 'AAPL.US', 'us', prices(), {pd.Timestamp('2026-01-30'): 25.})
    assert checked == 1 and frame.loc['2026-01-15','dividend'] == 1.


def test_sec_financial_amounts_retain_first_disclosure_after_amendment():
    payload = facts()
    first = filing_snapshots(payload)[1]
    assert first.loc['2025-12-31','net_profit'] == 25
    assert first.loc['2025-12-31','operating_revenue'] == 250
    assert first.loc['2025-12-31','total_shareholder_equity'] == 1000
    amendment = copy.copy(payload['facts']['us-gaap']['NetIncomeLoss']['units']['USD'][-1])
    amendment.update(val=125, filed='2026-02-01', form='10-Q/A', accn='amended')
    payload['facts']['us-gaap']['NetIncomeLoss']['units']['USD'].append(amendment)
    after = filing_snapshots(payload)[1]
    assert after.loc['2025-12-31','net_profit'] == 25
    assert after.loc['2025-12-31','publ_date'] == '2026-01-06'


def test_official_tw_cash_events_do_not_invent_share_ratios(tmp_path, monkeypatch):
    import json
    from simtradedata.writers.duckdb_writer import DuckDBWriter
    from simtradedata.market_supplements import supplement_tw_official
    frame = pd.DataFrame({'open':[10.,10.], 'high':[10.,10.], 'low':[10.,10.], 'close':[10.,10.],
                          'volume':[100.,100.]},index=pd.to_datetime(['2015-02-02','2015-02-03']))
    with DuckDBWriter(str(tmp_path / 'tw.duckdb')) as writer:
        writer.write_market_data('2330.TW',frame)
        writer.write_market_data('1234.TW',frame)
    output = tmp_path / 'supplements'
    (output / 'tw/exrights').mkdir(parents=True)
    (output / 'tw/manifest.json').write_text(json.dumps({'evidence':{},'unresolved':[], 'datasets':{'exrights':0}}))
    payload = {'stat':'OK','fields':['資料日期','股票代號','權/息','權值+息值','除權息前收盤價','除權息參考價'],
               'data':[['104年02月02日','2330','息','0.300020','10.00','9.69'],
                       ['104年02月02日','1234','權息','0.5','10.00','9.50']]}
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return payload
    monkeypatch.setattr('simtradedata.market_supplements.requests.get', lambda *a, **k: Response())
    result = supplement_tw_official(tmp_path,output,[{'symbol':'2330.TW','kind':'EQUITY'},{'symbol':'1234.TW','kind':'EQUITY'}])
    assert result['datasets']['exrights'] == 1
    assert not (output / 'tw/exrights/1234.TW.parquet').exists()
    cash = pd.read_parquet(output / 'tw/exrights/2330.TW.parquet')
    assert cash.dividend.iloc[0] == .300020 and cash.allotted_ps.iloc[0] == 0
