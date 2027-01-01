"""Conservative annual SEC statements for verified cross-listed issuers."""

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

from simtradedata.deskx_release import sha256
from simtradedata.fetchers.sec_facts import SEC_USER_AGENT, _cached_payload

# Exact legal issuer identities from the regional catalogue and SEC ticker map.
ISSUERS = {
    'de': {'SAP.DE': (1000184, 'SAP SE', 'EUR'),
           'DBK.DE': (1159508, 'DEUTSCHE BANK AKTIENGESELLSCHAFT', 'EUR'),
           '22UA.DE': (1776985, 'BioNTech SE', 'EUR'),
           'FME.DE': (1333141, 'Fresenius Medical Care AG', 'EUR'),
           'QIA.DE': (1015820, 'QIAGEN N.V.', 'USD'),
           'LIN.DE': (1707925, 'LINDE PLC', 'USD')},
    'tw': {'2330.TW': (1046179, 'Taiwan Semiconductor Manufacturing Company Limited', 'TWD'),
           '2303.TW': (1033767, 'UNITED MICROELECTRONICS CORP', 'TWD'),
           '2412.TW': (1132924, 'Chunghwa Telecom Co., Ltd.', 'TWD'),
           '3711.TW': (1122411, 'ASE Technology Holding Co., Ltd.', 'TWD'),
           '8150.TW': (1123134, 'ChipMOS TECHNOLOGIES INC.', 'TWD')},
    'hk': {'9988.HK': (1577552, 'Alibaba Group Holding Ltd', 'CNY'),
           '9618.HK': (1549802, 'JD.com, Inc.', 'CNY'),
           '9888.HK': (1329099, 'Baidu, Inc.', 'CNY'),
           '9999.HK': (1110646, 'NetEase, Inc.', 'CNY'),
           '9961.HK': (1269238, 'Trip.com Group Ltd', 'CNY'),
           '9866.HK': (1736541, 'NIO Inc.', 'CNY'),
           '9868.HK': (1810997, 'XPENG INC.', 'CNY'),
           '2015.HK': (1791706, 'Li Auto Inc.', 'CNY'),
           '9987.HK': (1673358, 'Yum China Holdings, Inc.', 'USD'),
           '0005.HK': (1089113, 'HSBC HOLDINGS PLC', 'USD'),
           '0945.HK': (1086888, 'MANULIFE FINANCIAL CORPORATION', 'CAD'),
           '9626.HK': (1723690, 'Bilibili Inc.', 'CNY'),
           '9698.HK': (1526125, 'GDS Holdings Limited', 'CNY')},
}
ANNUAL_TAGS = {
    'net_profit': ('NetIncomeLoss', 'ProfitLoss'),
    'operating_revenue': ('RevenueFromContractWithCustomerExcludingAssessedTax', 'Revenues', 'Revenue'),
    'total_assets': ('Assets',),
    'total_shareholder_equity': ('StockholdersEquity', 'EquityAttributableToOwnersOfParent'),
    'total_liability': ('Liabilities',),
    'total_current_assets': ('AssetsCurrent', 'CurrentAssets'),
    'total_current_liability': ('LiabilitiesCurrent', 'CurrentLiabilities'),
}
CASHFLOW_TAGS = {
    'net_operate_cash_flow': ('NetCashProvidedByUsedInOperatingActivities', 'CashFlowsFromUsedInOperatingActivities'),
    'net_invest_cash_flow': ('NetCashProvidedByUsedInInvestingActivities', 'CashFlowsFromUsedInInvestingActivities'),
    'net_finance_cash_flow': ('NetCashProvidedByUsedInFinancingActivities', 'CashFlowsFromUsedInFinancingActivities'),
}
OPTIONAL_ANNUAL_TAGS = {**CASHFLOW_TAGS,
                       'np_parent_company_owners': ('NetIncomeLoss', 'ProfitLossAttributableToOwnersOfParent')}


def annual_filing_amounts(payload, currency, cutoff):
    """Use earliest recorded annual filings, preserving exact units and availability."""
    selected = {}
    for field, tags in {**ANNUAL_TAGS, **OPTIONAL_ANNUAL_TAGS}.items():
        for priority, tag in enumerate(tags):
            for namespace in ['us-gaap', 'ifrs-full']:
                values = payload.get('facts', {}).get(namespace, {}).get(tag, {}).get('units', {}).get(currency, [])
                for value in values:
                    if value.get('form') not in {'20-F', '20-F/A', '40-F', '40-F/A', '10-K', '10-K/A'} or not value.get('accn'):
                        continue
                    end, filed = pd.Timestamp(value['end']), pd.Timestamp(value['filed'])
                    available = filed + pd.Timedelta(days=1)
                    if end < pd.Timestamp('2014-01-01') or end > filed or available > pd.Timestamp(cutoff):
                        continue
                    if field in {'net_profit', 'operating_revenue', *OPTIONAL_ANNUAL_TAGS}:
                        if not value.get('start') or not 350 <= (end - pd.Timestamp(value['start'])).days <= 380:
                            continue
                    elif value.get('start'):
                        continue
                    amount = float(value['val'])
                    if not pd.notna(amount) or abs(amount) == float('inf'):
                        raise ValueError('Invalid SEC financial amount')
                    key, order = (end, field), (filed, priority, value['accn'])
                    if key not in selected or order < selected[key][0]:
                        selected[key] = (order, amount, available)
                    elif order == selected[key][0] and amount != selected[key][1]:
                        raise ValueError('Ambiguous annual fact within one filing')
    records = {}
    for (end, field), (_, amount, available) in selected.items():
        if field in OPTIONAL_ANNUAL_TAGS:
            continue
        record = records.setdefault(end, {'date': end, 'publ_date': available})
        record[field] = amount
        record['publ_date'] = max(record['publ_date'], available)
    for (end, field), (_, amount, available) in selected.items():
        if field in OPTIONAL_ANNUAL_TAGS and end in records and available <= records[end]['publ_date']:
            records[end][field] = amount
    frame = pd.DataFrame(records.values())
    return frame.sort_values('date').reset_index(drop=True) if not frame.empty else frame


def supplement_international_financials(data_root, output_root, market):
    root = Path(output_root)
    target = root / market
    manifest = json.loads((target / 'manifest.json').read_text())
    cache = root / 'raw/sec-international'
    cache.mkdir(parents=True, exist_ok=True)
    catalogue = json.loads((Path(data_root) / 'deskx-releases/evidence' / market / 'catalogue.json').read_text())['securities']
    names = {row['symbol']: row['name'] for row in catalogue if row.get('kind') == 'EQUITY'}
    release = json.loads(next((Path(data_root) / 'deskx-releases' / market).glob('data-*.json')).read_text())
    cutoff = release['date_range']['end']
    (target / 'fundamentals').mkdir(exist_ok=True)
    for symbol, (cik, name, currency) in ISSUERS[market].items():
        if symbol not in names:
            continue
        url = f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json'
        path = cache / f'CIK{cik:010d}.json'
        proof_path = path.with_suffix('.receipt.json')
        try:
            payload = _cached_payload(path, proof_path, url, max_age=None)
            if payload is None:
                legacy = Path(data_root) / 'us_facts' / path.name
                payload = _cached_payload(legacy, legacy.with_suffix('.receipt.json'), url, max_age=None)
                if payload is not None:
                    path.write_bytes(legacy.read_bytes())
                    proof_path.write_bytes(legacy.with_suffix('.receipt.json').read_bytes())
            if payload is None:
                time.sleep(.3)
                response = requests.get(url, headers={'User-Agent': SEC_USER_AGENT}, timeout=(10, 35))
                response.raise_for_status()
                payload = response.json()
                path.write_bytes(response.content)
                proof_path.write_text(json.dumps({'url': url, 'sha256': sha256(path),
                    'retrieved_at_utc': datetime.now(timezone.utc).isoformat()}))
            if int(payload['cik']) != cik or ' '.join(payload['entityName'].split()).casefold() != name.casefold():
                raise ValueError('SEC legal issuer identity changed; manual mapping review required')
            frame = annual_filing_amounts(payload, currency, cutoff)
            if frame.empty:
                raise ValueError('No annual amounts in the verified reporting currency')
            frame.to_parquet(target / 'fundamentals' / (symbol + '.parquet'), index=False)
            manifest['evidence'].setdefault(symbol, {})['financials'] = {
                'source': url, 'companyfacts_sha256': sha256(path), 'cik': cik,
                'sec_issuer': name, 'regional_catalogue_name': names[symbol],
                'currency': currency, 'period_basis': 'annual_income; balance_at_report_end',
                'availability': 'after_filing_day; earliest_fact_in_sec_cache',
                'share_counts_supported': False, 'valuation_supported': False,
                'upstream_freshness_verified': False}
            manifest['unresolved'] = [row for row in manifest['unresolved']
                                      if not (row.get('symbol') == symbol and row.get('dataset') == 'financials')]
            print(json.dumps({'market': market, 'financial_symbol': symbol, 'reports': len(frame)}), flush=True)
        except Exception as error:
            manifest['unresolved'].append({'symbol': symbol, 'dataset': 'financials', 'reason': str(error)})
            print(json.dumps({'market': market, 'symbol': symbol, 'error': str(error)}), flush=True)
            if isinstance(error, requests.HTTPError) and error.response.status_code in {403, 428, 429}:
                break
    manifest['datasets']['fundamentals'] = len(list((target / 'fundamentals').glob('*.parquet')))
    manifest['observed_at'] = datetime.now(timezone.utc).isoformat()
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def supplement_cross_market_financials(data_root, output_root, market):
    """Add audited issuer matches from verified SEC caches without deriving shares or FX."""
    if market not in {'de', 'hk'}:
        raise ValueError('Cross-market financial matches support DE and HK only')
    data, root = Path(data_root), Path(output_root)
    audit_path = root / 'cross-market-financial-feasibility.json'
    candidates = json.loads(audit_path.read_text())['markets'][market]['qualified']
    if len({row['symbol'] for row in candidates}) != len(candidates):
        raise ValueError('Duplicate cross-market issuer matches')
    catalogue = json.loads((data / 'deskx-releases/evidence' / market / 'catalogue.json').read_text())['securities']
    names = {row['symbol']: row['name'] for row in catalogue if row.get('kind') == 'EQUITY'}
    release = json.loads(next((data / 'deskx-releases' / market).glob('data-*.json')).read_text())
    target = root / market
    manifest = json.loads((target / 'manifest.json').read_text())
    def normalize(name):
        return ' '.join((name or '').split()).casefold()
    added = []
    for row in candidates:
        symbol, cik, currency = row['symbol'], int(row['cik']), row['financial_currency']
        path = target / 'fundamentals' / (symbol + '.parquet')
        if row.get('already_released') or path.exists():
            continue
        url = f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json'
        source = data / 'us_facts' / f'CIK{cik:010d}.json'
        payload = _cached_payload(source, source.with_suffix('.receipt.json'), url, max_age=None)
        if (payload is None or int(payload['cik']) != cik or symbol not in names
                or normalize(names[symbol]) != normalize(row['name'])
                or normalize(payload['entityName']) != normalize(names[symbol])):
            raise ValueError('Cross-market legal issuer identity or SEC cache is not verified: ' + symbol)
        currencies = {unit for namespace in ['us-gaap', 'ifrs-full'] for tags in ANNUAL_TAGS.values()
                      for tag in tags for unit in payload.get('facts', {}).get(namespace, {}).get(tag, {}).get('units', {})
                      if len(unit) == 3 and unit.isupper()}
        frames = {unit: annual_filing_amounts(payload, unit, release['date_range']['end']) for unit in currencies}
        frames = {unit: frame for unit, frame in frames.items() if not frame.empty}
        if set(frames) != {currency}:
            raise ValueError('Cross-market financial currency is ambiguous: ' + symbol)
        frame = frames[currency]
        path.parent.mkdir(exist_ok=True)
        frame.to_parquet(path, index=False)
        manifest['evidence'].setdefault(symbol, {})['financials'] = {
            'source': url, 'companyfacts_sha256': sha256(source), 'cik': cik,
            'sec_issuer': payload['entityName'], 'regional_catalogue_name': names[symbol],
            'currency': currency, 'period_basis': 'annual_income; balance_at_report_end',
            'availability': 'after_filing_day; earliest_fact_in_sec_cache',
            'issuer_match': 'exact legal name ignoring case and whitespace; unique audited CIK',
            'issuer_audit_sha256': sha256(audit_path), 'share_counts_supported': False,
            'valuation_supported': False, 'upstream_freshness_verified': False}
        manifest['unresolved'] = [item for item in manifest['unresolved']
                                  if not (item.get('symbol') == symbol and item.get('dataset') == 'financials')]
        added.append(symbol)
    manifest['cross_market_financials'] = {'audit_sha256': sha256(audit_path), 'added_symbols': added,
                                         'financial_currency_verified': True, 'price_currency_is_not_financial_currency': True}
    manifest['datasets']['fundamentals'] = len(list((target / 'fundamentals').glob('*.parquet')))
    manifest['observed_at'] = datetime.now(timezone.utc).isoformat()
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def download_hk_statement_research(output_root):
    """Preserve all-market core statement amounts without enabling historical APIs."""
    from concurrent.futures import ThreadPoolExecutor

    root = Path(output_root) / 'research/hk/statements'
    root.mkdir(parents=True, exist_ok=True)
    url = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
    datasets = {'balance': ('RPT_HKF10_FN_BALANCE_PC', ['004009999', '004025999', '004030999', '004036999']),
                'income': ('RPT_HKF10_FN_INCOME_PC', ['004001001', '004012999', '004025002']),
                'cashflow': ('RPT_HKF10_FN_CASHFLOW_PC', ['003999', '005999', '007999'])}
    results = []
    for name, (report, codes) in datasets.items():
        folder = root / name
        folder.mkdir(exist_ok=True)
        def fetch(page):
            path = folder / f'page-{page:04d}.json'
            receipt = path.with_suffix('.receipt.json')
            if path.exists() and receipt.exists() and json.loads(receipt.read_text())['sha256'] == sha256(path):
                return json.loads(path.read_text())
            params = {'reportName': report, 'columns': 'ALL',
                      'filter': "(REPORT_DATE>='2014-01-01')(STD_ITEM_CODE in (" + ','.join(json.dumps(c) for c in codes) + '))',
                      'pageNumber': page, 'pageSize': 2000, 'sortTypes': '-1,1,1,1',
                      'sortColumns': 'REPORT_DATE,SECUCODE,DATE_TYPE_CODE,STD_ITEM_CODE', 'source': 'F10', 'client': 'PC'}
            time.sleep(.4)
            response = requests.get(url, params=params, timeout=(10, 35))
            response.raise_for_status()
            payload = response.json()
            if not payload.get('success') or not (payload.get('result') or {}).get('data'):
                raise ValueError('Invalid HK statement pagination: ' + str(payload.get('message')))
            path.write_bytes(response.content)
            receipt.write_text(json.dumps({'source': response.url, 'sha256': sha256(path),
                'observed_at': datetime.now(timezone.utc).isoformat()}))
            return payload
        first = fetch(1)['result']
        records, pages, count = list(first['data']), int(first['pages']), int(first['count'])
        with ThreadPoolExecutor(max_workers=3) as pool:
            for start in range(2, pages + 1, 15):
                for payload in pool.map(fetch, range(start, min(start + 15, pages + 1))):
                    result = payload['result']
                    if int(result['pages']) != pages or int(result['count']) != count:
                        raise ValueError('HK pagination changed during collection; cached pages retained')
                    records.extend(result['data'])
                print(json.dumps({'hk_statements': name, 'pages': min(start + 14, pages), 'total_pages': pages}), flush=True)
        frame = pd.DataFrame(records)
        if len(frame) != count or frame.duplicated(['SECUCODE', 'REPORT_DATE', 'DATE_TYPE_CODE', 'STD_ITEM_CODE']).any():
            raise ValueError('HK statement pagination has missing or duplicate rows')
        if not set(frame.STD_ITEM_CODE) <= set(codes):
            raise ValueError('HK statement filter returned unexpected items')
        frame.to_parquet(folder / 'amounts.parquet', index=False)
        manifest = {'data_category': 'research', 'source': url, 'report_name': report,
                    'rows': len(frame), 'securities': int(frame.SECUCODE.nunique()),
                    'first_report_date': frame.REPORT_DATE.min(), 'last_report_date': frame.REPORT_DATE.max(),
                    'item_codes': codes, 'sha256': sha256(folder / 'amounts.parquet'),
                    'original_announcement_times_verified': False, 'reporting_currency_verified': False,
                    'data_interfaces': {'mode': 'allowlist', 'available': []},
                    'page_receipts': [json.loads((folder / f'page-{p:04d}.receipt.json').read_text()) for p in range(1, pages + 1)]}
        (folder / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        results.append(manifest)
    (root / 'manifest.json').write_text(json.dumps({'datasets': results, 'data_category': 'research',
        'data_interfaces': {'mode': 'allowlist', 'available': []}}, ensure_ascii=False, indent=2))
    return results
