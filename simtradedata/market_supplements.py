"""Verified corporate actions and filing-aware financial data for regional packages."""

import json
import time
import tempfile
import re
import shutil
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from multiprocessing import get_context
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import yfinance as yf
import requests

from simtradedata.config.markets import MARKETS
from simtradedata.deskx_release import _select_stocks, _public_stock_query, sha256
from simtradedata.fetchers.sec_facts import _cached_payload, _valid_quote, ordinary_share_unit, security_names, valuation_from_facts, filing_snapshots
from simtradedata.fetchers.yfinance_fetcher import YFinanceFetcher
from simtradedata.utils.code_utils import convert_from_ptrade_code
from simtradedata.utils.directory_publication import directory_publication, recover_directory
from simtradedata.writers.duckdb_writer import _fill_exer_factors


class PriceBasisMismatch(ValueError):
    def __init__(self, message, quote_date):
        super().__init__(message)
        self.quote_date = quote_date


def parse_actions(payload, symbol, market, prices, daily_closes=None):
    """Restore event-date amounts and verify their share basis against saved prices."""
    if payload.get('chart', {}).get('error'):
        raise ValueError('Yahoo chart returned an error')
    rows = payload.get('chart', {}).get('result')
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError('Missing Yahoo chart result')
    row, config = rows[0], MARKETS[market]
    meta = row['meta']
    ticker = convert_from_ptrade_code(symbol, 'yfinance')
    if meta.get('symbol') != ticker or meta.get('currency') != config['currency'] or meta.get('instrumentType') != 'EQUITY':
        raise ValueError('Chart security identity or currency mismatch')
    events = row.get('events', {})
    dates = {}
    for kind, values in events.items():
        if kind not in {'dividends', 'splits'}:
            continue
        for event in values.values():
            day = pd.Timestamp(event['date'], unit='s', tz='UTC').tz_convert(config['timezone']).tz_localize(None).normalize()
            record = dates.setdefault(day, {'Dividends': 0., 'Stock Splits': 0.})
            if kind == 'dividends':
                amount = float(event['amount'])
                if not np.isfinite(amount) or amount < 0:
                    raise ValueError('Invalid cash dividend')
                record['Dividends'] += amount
            else:
                ratio = float(event['numerator']) / float(event['denominator'])
                if not np.isfinite(ratio) or ratio <= 0 or record['Stock Splits']:
                    raise ValueError('Invalid or duplicate split')
                record['Stock Splits'] = ratio
    actions = pd.DataFrame.from_dict(dates, orient='index', columns=['Dividends', 'Stock Splits']).sort_index()
    actions.index = pd.DatetimeIndex(actions.index)
    actions = YFinanceFetcher._unadjust_splits(actions)
    raw_closes = row['indicators']['quote'][0]['close']
    monthly_dates = pd.to_datetime(row['timestamp'], unit='s', utc=True).tz_convert(config['timezone']).tz_localize(None)
    monthly = pd.Series(raw_closes, index=monthly_dates.to_period('M'), dtype=float)
    monthly = monthly.groupby(level=0).last()
    stored = prices.copy()
    stored['quote_date'] = stored.index
    stored = stored.groupby(stored.index.to_period('M')).last()
    checked = 0
    last_month = prices.index.max().to_period('M')
    for month, quote in stored.iterrows():
        if month >= last_month:
            continue  # The final month can be an incomplete saved/requested month.
        exact = (daily_closes or {}).get(quote.quote_date)
        if exact is None and (month not in monthly or pd.isna(monthly[month])):
            raise PriceBasisMismatch('Monthly source coverage is incomplete', quote.quote_date)
        splits = actions.loc[actions.index > quote.quote_date, 'Stock Splits']
        future = splits[splits > 0].prod()
        value = monthly[month] if exact is None else exact
        if not np.isclose(quote.close, value * future, rtol=5e-4, atol=1e-4):
            raise PriceBasisMismatch('Saved prices do not match the event-date split basis', quote.quote_date)
        checked += 1
    if checked == 0:
        raise ValueError('No complete month available to verify split units')
    actions = actions.loc[(actions.index >= prices.index.min()) & (actions.index <= prices.index.max())]
    result = pd.DataFrame(index=actions.index)
    result.index.name = 'date'
    result['dividend'] = actions.Dividends
    result['bonus_ps'] = actions.Dividends
    result['allotted_ps'] = actions['Stock Splits'].where(actions['Stock Splits'] > 0, 1.) - 1.
    result['rationed_ps'] = 0.
    result['rationed_px'] = 0.
    result['exer_backward_a'] = np.nan
    result['exer_backward_b'] = np.nan
    if not result.empty:
        _fill_exer_factors(result)
    return result, checked


def fetch_actions(symbol, market, prices, root, offline=False):
    root = Path(root) / 'actions' / market
    root.mkdir(parents=True, exist_ok=True)
    path, receipt = root / f'{symbol}.json', root / f'{symbol}.receipt.json'
    first, last = prices.index.min().date().isoformat(), prices.index.max().date().isoformat()
    request_start = (prices.index.min() - pd.Timedelta(days=40)).date().isoformat()
    payload = None
    if path.is_file() and receipt.is_file():
        record = json.loads(receipt.read_text())
        if (record.get('start') == first and record.get('end') == last
                and record.get('request_start') == request_start and record.get('sha256') == sha256(path)):
            payload = json.loads(path.read_text())
    if payload is None:
        if offline:
            raise ValueError('No verified cached source; upstream refresh is pending')
        ticker = convert_from_ptrade_code(symbol, 'yfinance')
        url = 'https://query1.finance.yahoo.com/v8/finance/chart/' + ticker
        params = {'period1': int(pd.Timestamp(request_start, tz='UTC').timestamp()),
                  'period2': int(datetime.now(timezone.utc).timestamp()), 'interval': '1mo', 'events': 'div,splits'}
        time.sleep(.2)
        response = yf.Ticker(ticker)._data.get(url=url, params=params, timeout=30)
        response.raise_for_status()
        payload = response.json()
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(payload))
        temporary.replace(path)
        record = {'source': url, 'start': first, 'end': last, 'request_start': request_start, 'sha256': sha256(path),
                  'observed_at': datetime.now(timezone.utc).isoformat()}
        receipt.write_text(json.dumps(record))
    daily_closes, daily_hashes = {}, {}
    while True:
        try:
            frame, months = parse_actions(payload, symbol, market, prices, daily_closes)
            break
        except PriceBasisMismatch as error:
            day = error.quote_date
            if day in daily_closes:
                raise
            ticker = convert_from_ptrade_code(symbol, 'yfinance')
            exact_path = root / f'{symbol}.{day.date().isoformat()}.json'
            if exact_path.exists():
                exact = json.loads(exact_path.read_text())
            else:
                if offline:
                    raise ValueError('Exact daily source check is pending')
                response = yf.Ticker(ticker)._data.get(
                    url='https://query1.finance.yahoo.com/v8/finance/chart/' + ticker,
                    params={'period1': int((day.tz_localize('UTC') - pd.Timedelta(days=1)).timestamp()),
                            'period2': int((day.tz_localize('UTC') + pd.Timedelta(days=2)).timestamp()),
                            'interval': '1d'}, timeout=30)
                response.raise_for_status()
                exact = response.json()
                exact_path.write_text(json.dumps(exact))
            chart = exact['chart']['result'][0]
            meta = chart['meta']
            if meta.get('symbol') != ticker or meta.get('currency') != MARKETS[market]['currency']:
                raise ValueError('Daily chart identity or currency mismatch')
            dates = pd.to_datetime(chart['timestamp'], unit='s', utc=True).tz_convert(
                MARKETS[market]['timezone']).tz_localize(None).normalize()
            closes = pd.Series(chart['indicators']['quote'][0]['close'], index=dates)
            if day not in closes or not np.isfinite(closes[day]):
                raise ValueError('Exact saved quote date missing in daily source')
            daily_closes[day] = float(closes[day])
            daily_hashes[exact_path.name] = sha256(exact_path)
    return frame, {**record, 'checked_months': months, 'daily_check_hashes': daily_hashes,
                   'price_units_verified': True}


@lru_cache(maxsize=4)
def _sec_mapping(root, digest):
    root = Path(root)
    payload = _cached_payload(root / 'tickers.json', root / 'tickers.receipt.json', max_age=None)
    if payload is None:
        raise ValueError('SEC ticker map receipt is missing or invalid')
    return [dict(zip(payload['fields'], row)) for row in payload['data']]


def sec_financials(symbol, prices, splits, root, names):
    root = Path(root)
    digest = json.loads((root / 'tickers.receipt.json').read_text())['sha256']
    rows = _sec_mapping(str(root), digest)
    matches = [row for row in rows if row['ticker'] == symbol.removesuffix('.US')]
    if len(matches) != 1:
        raise ValueError('SEC issuer mapping missing or ambiguous')
    cik = int(matches[0]['cik'])
    path = root / f'CIK{cik:010d}.json'
    payload = _cached_payload(path, path.with_suffix('.receipt.json'),
        f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json', max_age=None)
    if payload is None or int(payload.get('cik', cik)) != cik:
        raise ValueError('SEC companyfacts receipt is missing or invalid')
    quote_path = root / f'{symbol}.quote.json'
    quote = _cached_payload(quote_path, quote_path.with_suffix('.receipt.json'), max_age=None)
    classes = {row['ticker'] for row in rows if row['cik'] == cik}
    common = (_valid_quote(quote, symbol) and ordinary_share_unit(quote, names.get(symbol.removesuffix('.US')))
              and classes == {symbol.removesuffix('.US')})
    if common and splits is not None:
        valuation, financials = valuation_from_facts(payload, prices, splits)
    else:
        _, financials = filing_snapshots(payload)
        valuation = pd.DataFrame()
        if 'total_shares' in financials:
            financials = financials.drop(columns='total_shares')
    if not financials.empty:
        financials = financials[pd.to_datetime(financials.publ_date) <= prices.index.max()]
    receipt = json.loads(path.with_suffix('.receipt.json').read_text())
    return financials, valuation, {'cik': cik, 'companyfacts_sha256': receipt['sha256'],
        'source': receipt['url'], 'source_observed_at': receipt['retrieved_at_utc'],
        'availability': 'after_filing_day', 'ordinary_share_class_verified': bool(common),
        'upstream_freshness_verified': False}


def _init_worker(data_root, output_root, target, market, names, offline):
    global _worker_config
    _worker_config = data_root, output_root, target, market, names, offline


def _supplement_symbol(item):
    data_root, output_root, target, market, names, offline = _worker_config
    symbol, prices = item
    record, errors, split_series = {}, [], None
    try:
        actions, proof = fetch_actions(symbol, market, prices, output_root / 'raw', offline)
        record['exrights'] = proof
        split_series = actions.allotted_ps.loc[actions.allotted_ps.ne(0)] + 1.
        if not actions.empty:
            actions.reset_index().to_parquet(target / 'exrights' / f'{symbol}.parquet', index=False)
    except Exception as error:
        errors.append({'symbol': symbol, 'dataset': 'exrights', 'reason': str(error)})
    if market == 'us':
        try:
            financials, valuation, proof = sec_financials(symbol, prices, split_series, data_root / 'us_facts', names)
            record['financials'] = proof
            for name, frame in [('fundamentals', financials), ('valuation', valuation)]:
                if not frame.empty:
                    frame.rename_axis('date').reset_index().to_parquet(target / name / f'{symbol}.parquet', index=False)
        except Exception as error:
            errors.append({'symbol': symbol, 'dataset': 'financials', 'reason': str(error)})
    return symbol, record, errors


def build_supplements(data_root, output_root, market, catalogue, hk_lots=None, workers=6, offline=False):
    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    previous = output_root / market
    recover_directory(previous)
    with tempfile.TemporaryDirectory(prefix=f'.supplement-{market}-', dir=output_root) as work:
        prepared = Path(work) / market
        manifest = _prepare_supplements(data_root, output_root, prepared, market, catalogue, hk_lots, workers, offline)
        if previous.exists():
            old = json.loads((previous / 'manifest.json').read_text())
            failed = {(item['symbol'], item['dataset']) for item in manifest['unresolved']}
            regenerated = {dataset: {path.stem for path in (prepared / dataset).glob('*.parquet')}
                           for dataset in ['fundamentals', 'valuation', 'exrights']}
            for source in previous.rglob('*'):
                if not source.is_file() or source == previous / 'manifest.json':
                    continue
                relative = source.relative_to(previous)
                dataset = 'financials' if relative.parts[0] in {'fundamentals', 'valuation'} else relative.parts[0]
                destination = prepared / relative
                if not destination.exists() or (source.stem, dataset) in failed:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
            evidence = old.get('evidence', {})
            for symbol, proof in manifest['evidence'].items():
                record = evidence.setdefault(symbol, {})
                for dataset, receipt in proof.items():
                    files = ['fundamentals', 'valuation'] if dataset == 'financials' else [dataset]
                    if ((symbol, dataset) not in failed and
                            (dataset not in record or any(symbol in regenerated.get(name, set()) for name in files))):
                        record[dataset] = receipt
            resolved = {(symbol, dataset) for symbol, proof in manifest['evidence'].items()
                        for dataset in proof if (symbol, dataset) not in failed}
            manifest['unresolved'] = [item for item in old.get('unresolved', [])
                                      if (item['symbol'], item['dataset']) not in failed | resolved] + manifest['unresolved']
            manifest = {**old, **manifest, 'evidence': evidence}
            manifest['datasets'] = {name: len(list((prepared / name).glob('*.parquet'))) for name in regenerated}
            (prepared / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        with directory_publication(prepared, previous):
            pass
    return manifest


def _prepare_supplements(data_root, output_root, target, market, catalogue, hk_lots, workers, offline):
    """Supplement eligible existing stocks; failed sources remain explicit in the receipt."""
    data_root, output_root = Path(data_root), Path(output_root)
    target.mkdir(parents=True, exist_ok=True)
    for dataset in ['exrights', 'fundamentals', 'valuation']:
        (target / dataset).mkdir(exist_ok=True)
    names_path = output_root / 'nasdaqtraded.txt'
    names = security_names(names_path.read_bytes()) if names_path.is_file() else {}
    failures, evidence, counts = [], {}, {dataset: 0 for dataset in ['exrights', 'fundamentals', 'valuation']}
    with duckdb.connect(str(data_root / f'{market}.duckdb'), read_only=True) as connection:
        selected = _select_stocks(connection, market, catalogue)
        if market == 'hk':
            selected = selected[selected.symbol.isin(hk_lots or {})]
            connection.register('_selected', selected)
        candidates = set(row[0] for row in connection.execute('SELECT DISTINCT e.symbol FROM exrights e JOIN _selected USING(symbol)').fetchall())
        if market == 'us':
            mapping = _cached_payload(data_root / 'us_facts/tickers.json', data_root / 'us_facts/tickers.receipt.json', max_age=None)
            if mapping:
                for row in mapping['data']:
                    item = dict(zip(mapping['fields'], row))
                    if (data_root / f"us_facts/CIK{int(item['cik']):010d}.json").is_file():
                        candidates.add(item['ticker'] + '.US')
        symbols = sorted(candidates & set(selected.symbol))
        public_query = _public_stock_query(connection)
        completed = 0
        with ProcessPoolExecutor(max_workers=workers, mp_context=get_context('spawn'), initializer=_init_worker,
                initargs=(data_root, output_root, target, market, names, offline)) as pool:
            for offset in range(0, len(symbols), 50):
                batch = symbols[offset:offset+50]
                frame = connection.execute(f'SELECT date,symbol,close,volume FROM ({public_query}) WHERE symbol IN (SELECT unnest(?::VARCHAR[])) ORDER BY symbol,date', [batch]).fetchdf()
                items = [(symbol, group.drop(columns='symbol').set_index('date')) for symbol, group in frame.groupby('symbol')]
                for symbol, proof, errors in pool.map(_supplement_symbol, items):
                    evidence[symbol] = proof
                    failures.extend(errors)
                    completed += 1
                print(json.dumps({'market': market, 'completed': completed, 'total': len(symbols), 'unresolved': len(failures)}), flush=True)
                if sum('rate limit' in error['reason'].lower() or '429' in error['reason']
                       for error in failures[-len(batch)*2:]) >= 5:
                    break  # Preserve results and stop requesting a rate-limited source.
    for dataset in counts:
        counts[dataset] = len(list((target / dataset).glob('*.parquet')))
    manifest = {'market': market, 'datasets': counts, 'evidence': evidence, 'unresolved': failures,
        'complete_coverage_verified': False, 'observed_at': datetime.now(timezone.utc).isoformat()}
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def _roc_day(text):
    match = re.fullmatch(r'(\d+)年(\d+)月(\d+)日', text)
    if not match:
        raise ValueError('Invalid official Taiwan event date')
    return pd.Timestamp(year=int(match[1])+1911, month=int(match[2]), day=int(match[3]))


def supplement_tw_official(data_root, output_root, catalogue):
    """Add explicit TWD cash events; mixed/share events remain unsupported."""
    root = Path(output_root)
    raw = root / 'raw/twse'
    raw.mkdir(parents=True, exist_ok=True)
    frames, receipts = [], []
    with duckdb.connect(str(Path(data_root) / 'tw.duckdb'), read_only=True) as connection:
        _select_stocks(connection, 'tw', catalogue)
        bounds = connection.execute('SELECT s.symbol,min(date),max(date) FROM stocks s JOIN _selected USING(symbol) GROUP BY s.symbol').fetchall()
        intervals = {symbol: (pd.Timestamp(first),pd.Timestamp(last)) for symbol, first,last in bounds}
        last = max(end for _,end in intervals.values())
        unsupported = set(row[0] for row in connection.execute('SELECT DISTINCT e.symbol FROM exrights e JOIN _selected USING(symbol) WHERE allotted_ps!=0 OR rationed_ps!=0').fetchall())
    for year in range(2015, last.year+1):
        path = raw / f'{year}.json'
        if not path.exists():
            response = requests.get('https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
                params={'startDate':f'{year}0101','endDate':min(f'{year}1231',last.strftime('%Y%m%d')),'response':'json'},timeout=45)
            response.raise_for_status()
            payload = response.json()
            if payload.get('stat') != 'OK' or not payload.get('data'):
                raise ValueError('Official TWSE event year is unavailable: ' + str(year))
            path.write_text(json.dumps(payload,ensure_ascii=False))
        payload = json.loads(path.read_text())
        frame = pd.DataFrame(payload['data'],columns=payload['fields'])
        frame['date'] = frame['資料日期'].map(_roc_day)
        if frame.date.min().year != year or frame.date.max().year != year:
            raise ValueError('Official event response ignored the requested year')
        frame['symbol'] = frame['股票代號'].astype(str) + '.TW'
        frame = frame[frame.symbol.isin(intervals)].copy()
        unsupported.update(frame.loc[frame['權/息'].ne('息'), 'symbol'])
        frame['dividend'] = pd.to_numeric(frame['權值+息值'].str.replace(',',''),errors='raise')
        frame['before'] = pd.to_numeric(frame['除權息前收盤價'].str.replace(',',''),errors='raise')
        frame['after'] = pd.to_numeric(frame['除權息參考價'].str.replace(',',''),errors='raise')
        # Official reference prices are displayed to two decimal places.
        if not np.isclose(frame.before-frame.after,frame.dividend,atol=.011).all():
            raise ValueError('Official Taiwan reference prices and event values disagree')
        frames.append(frame)
        receipts.append({'year':year,'sha256':sha256(path),'source':'https://www.twse.com.tw/rwd/zh/exRight/TWT49U'})
    events = pd.concat(frames,ignore_index=True)
    target = root / 'tw'
    manifest = json.loads((target / 'manifest.json').read_text())
    for symbol, group in events.groupby('symbol'):
        if symbol in unsupported:
            continue
        first, end = intervals[symbol]
        group = group[(group.date>=first)&(group.date<=end)]
        if group.empty:
            continue
        actions = group[['date','dividend']].sort_values('date').set_index('date')
        if actions.index.duplicated().any() or actions.dividend.lt(0).any():
            raise ValueError('Duplicate or negative official Taiwan cash event')
        actions['bonus_ps'] = actions.dividend
        for field in ['allotted_ps','rationed_ps','rationed_px']:
            actions[field] = 0.
        actions['exer_backward_a'] = np.nan
        actions['exer_backward_b'] = np.nan
        _fill_exer_factors(actions)
        actions.reset_index().to_parquet(target / 'exrights' / f'{symbol}.parquet', index=False)
        manifest['evidence'].setdefault(symbol,{})['exrights'] = {
            'source':'TWSE official cash ex-dividend reference values','currency':'TWD',
            'price_units_verified':True,'event_scope':'cash only; stocks with known share events excluded',
            'year_receipts':receipts}
    verified = {symbol for symbol, proof in manifest['evidence'].items() if 'exrights' in proof}
    manifest['unresolved'] = [row for row in manifest['unresolved'] if row['symbol'] not in verified]
    manifest['datasets']['exrights'] = len(list((target / 'exrights').glob('*.parquet')))
    manifest['unsupported_share_event_symbols'] = sorted(unsupported)
    (target / 'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    return manifest


def download_hk_financial_research(output_root):
    """Collect dated HK indicators; unknown announcement times stay research-only."""
    root = Path(output_root) / 'research/hk/eastmoney'
    root.mkdir(parents=True, exist_ok=True)
    url = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
    receipts, records, pages = [], [], 1
    page = 1
    while page <= pages:
        path = root / f'page-{page:03d}.json'
        if path.exists():
            payload = json.loads(path.read_text())
        else:
            response = requests.get(url, params={'reportName':'RPT_HKF10_FN_MAININDICATOR',
                'columns':'HKF10_FN_MAININDICATOR','filter':"(REPORT_DATE>='2014-01-01')",
                'pageNumber':page,'pageSize':500,'sortTypes':'-1','sortColumns':'REPORT_DATE',
                'source':'F10','client':'PC'}, timeout=30)
            response.raise_for_status()
            payload = response.json()
            if not payload.get('success') or not (payload.get('result') or {}).get('data'):
                raise ValueError('HK financial source returned invalid or empty pagination')
            path.write_text(json.dumps(payload,ensure_ascii=False))
            time.sleep(.2)
        result = payload['result']
        pages = int(result['pages'])
        records.extend(result['data'])
        receipts.append({'page':page,'sha256':sha256(path)})
        if page % 20 == 0:
            print(json.dumps({'hk_financial_pages':page,'total_pages':pages}),flush=True)
        page += 1
    frame = pd.DataFrame(records)
    frame.to_parquet(root / 'financial_indicators.parquet',index=False)
    manifest = {'data_category':'research','source':url,'rows':len(frame),
        'securities':int(frame.SECUCODE.nunique()),'first_report_date':frame.REPORT_DATE.min(),
        'last_report_date':frame.REPORT_DATE.max(),'page_receipts':receipts,
        'sha256':sha256(root / 'financial_indicators.parquet'),
        'original_announcement_times_verified':False,'reporting_currency_verified':False,
        'note':'CURRENCY can describe the quotation currency; original report currency requires separate evidence.'}
    (root / 'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    return manifest


def download_regional_research(output_root):
    """Retain free regional statements without inventing historical disclosure dates."""
    root = Path(output_root) / 'research'
    root.mkdir(parents=True, exist_ok=True)
    results = []
    for statement in ['06', '07']:
        for industry in ['ci', 'bd', 'fh', 'ins', 'mim', 'basi']:
            name = f't187ap{statement}_L_{industry}'
            url = 'https://openapi.twse.com.tw/v1/opendata/' + name
            target = root / 'tw' / (name + '.json')
            target.parent.mkdir(exist_ok=True)
            try:
                response = requests.get(url, timeout=30)
                response.raise_for_status()
                records = response.json()
                if not isinstance(records, list):
                    raise ValueError('Official financial snapshot must be an array')
                target.write_bytes(response.content)
                results.append({'market': 'tw', 'dataset': name, 'source': url, 'rows': len(records),
                                'sha256': sha256(target), 'historical_availability_verified': False})
            except Exception as error:
                results.append({'market': 'tw', 'dataset': name, 'source': url, 'error': str(error)})
    for market, symbol in [('de', 'SAP.DE'), ('hk', '0700.HK')]:
        target = root / market / symbol
        target.mkdir(parents=True, exist_ok=True)
        ticker = yf.Ticker(symbol)
        try:
            reporting_currency = ticker.info.get('financialCurrency')
        except Exception:
            reporting_currency = None
        for name, method in [('income', 'get_income_stmt'), ('balance', 'get_balance_sheet'), ('cashflow', 'get_cash_flow')]:
            try:
                frame = getattr(ticker, method)(freq='yearly')
                if frame.empty:
                    raise ValueError('Free annual statement source returned no records')
                path = target / (name + '.parquet')
                frame.T.rename_axis('report_date').reset_index().to_parquet(path, index=False)
                results.append({'market': market, 'symbol': symbol, 'dataset': name,
                    'source': 'Yahoo Finance annual statements', 'reports': len(frame.columns),
                    'sha256': sha256(path), 'current_reporting_currency': reporting_currency,
                    'historical_reporting_currency_verified': False, 'historical_availability_verified': False})
            except Exception as error:
                results.append({'market': market, 'symbol': symbol, 'dataset': name, 'error': str(error)})
    manifest = {'data_category': 'research', 'observed_at': datetime.now(timezone.utc).isoformat(),
                'datasets': results, 'data_interfaces': {'mode': 'allowlist', 'available': []}}
    (root / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest
