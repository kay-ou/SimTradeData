"""Financial amounts from the issuer's published annual statement tables."""

import re
import json
from datetime import datetime, timezone
from pathlib import Path
from io import StringIO

import pandas as pd
from lxml import html

from simtradedata.deskx_release import sha256


def parse_basf_annual(balance_html, income_html, year, cutoff):
    """Keep EUR millions and the actual publication day, including restated comparatives."""
    def text(value):
        return ' '.join(str(value).replace('\xad', '').split()).casefold()

    published, pages = [], []
    for source in [balance_html, income_html]:
        page = ' '.join(html.fromstring(source).xpath('//text()[not(ancestor::script)]'))
        pages.append(page)
        dates = re.findall(r'Published on\s+([A-Za-z]+\s+\d{1,2},\s*\d{4})', page)
        if not dates or not re.search(rf'BASF\s+(?:Online\s+)?Report\s+{year}', page):
            raise ValueError('BASF report identity or publication date is not established')
        published.append(pd.Timestamp(dates[0]).normalize())
    available = max(published) + pd.Timedelta(days=1)
    if available > pd.Timestamp(cutoff):
        raise ValueError('BASF report is published after the package price cutoff')
    tables = [pd.read_html(StringIO(source), flavor='lxml')[0] for source in [balance_html, income_html]]
    records, labels = {}, {}
    for table, income, page in zip(tables, [False, True], pages):
        columns = [str(column[-1] if isinstance(column, tuple) else column) for column in table.columns]
        if not re.search(r'million\s*€', page, re.I):
            raise ValueError('BASF monetary unit is not EUR millions')
        years = {index: int(match.group()) for index, column in enumerate(columns)
                 if index >= 2 and (match := re.search(r'20\d{2}', column))}
        if year not in years.values() or not set(years.values()) <= {year, year - 1}:
            raise ValueError('BASF statement periods changed')
        for row in table.itertuples(index=False, name=None):
            label = text(row[0])
            field = {'total assets': 'total_assets', 'current assets': 'total_current_assets',
                     'current liabilities': 'total_current_liability', 'noncurrent liabilities': '_noncurrent_liability',
                     'equity attributable to shareholders of basf se': 'total_shareholder_equity',
                     'equity': '_equity', 'sales revenue': 'operating_revenue'}.get(label)
            if income and 'attributable to shareholders of basf se' in label and 'income' in label:
                field = 'net_profit'
            if not field:
                continue
            labels[field] = str(row[0])
            for index, period in years.items():
                if period < 2014 or pd.isna(row[index]):
                    continue
                value = float(str(row[index]).replace(',', '').replace('–', '-').replace('−', '-')) * 1000000
                record = records.setdefault(period, {'date': pd.Timestamp(period, 12, 31), 'publ_date': available})
                if field in record:
                    raise ValueError('Ambiguous BASF financial statement item')
                record[field] = value
    for record in records.values():
        if '_noncurrent_liability' in record and 'total_current_liability' in record:
            record['total_liability'] = record['_noncurrent_liability'] + record['total_current_liability']
        if {'total_assets', 'total_liability', '_equity'} <= record.keys():
            if abs(record['total_assets'] - record['total_liability'] - record['_equity']) > 2000000:
                raise ValueError('BASF balance sheet does not reconcile within rounding')
        record.pop('_noncurrent_liability', None)
        record.pop('_equity', None)
    if not records:
        raise ValueError('BASF financial amounts are unavailable')
    frame = pd.DataFrame(records.values()).sort_values('date').reset_index(drop=True)
    if not frame.select_dtypes('number').map(lambda value: pd.isna(value) or abs(value) != float('inf')).all().all():
        raise ValueError('BASF financial amounts are unavailable or invalid')
    proof = {'currency': 'EUR', 'unit_scale': 1000000, 'report_year': year,
             'available_from': available.date().isoformat(), 'publication_day': max(published).date().isoformat(),
             'availability': 'after_issuer_report_publication_day', 'period_basis': 'annual_income; balance_at_report_end',
             'equity_basis': 'attributable_to_parent', 'parsed_item_labels': labels,
             'comparative_values_may_be_restated': True}
    return frame, proof


def parse_published_european_annual(report_html, balance_html, income_html, symbol, year, cutoff):
    """Read the named IFRS totals and the issuer's structured report publication date."""
    identities = {'ADS.DE': 'adidas', 'DTE.DE': 'Deutsche Telekom'}
    if symbol not in identities:
        raise ValueError('Unsupported issuer statement identity')
    tree = html.fromstring(report_html)
    reports = []
    for source in tree.xpath('//script[@type="application/ld+json"]/text()'):
        payload = json.loads(source)
        reports.extend(payload.get('@graph', [payload]))
    matched = [report for report in reports if report.get('@type') == 'Report'
               and identities[symbol].casefold() in report.get('name', '').casefold()
               and str(year) in report.get('name', '') and report.get('datePublished')]
    if len(matched) != 1:
        raise ValueError('Issuer report publication is not uniquely established')
    day = pd.Timestamp(matched[0]['datePublished']).normalize()
    available = day + pd.Timedelta(days=1)
    if available > pd.Timestamp(cutoff):
        raise ValueError('Issuer publication is after the price cutoff')
    fields = {'total assets': 'total_assets', 'current assets': 'total_current_assets',
              'total current assets': 'total_current_assets', 'current liabilities': 'total_current_liability',
              'total current liabilities': 'total_current_liability', 'liabilities': 'total_liability',
              'non-current liabilities': '_noncurrent', 'total non-current liabilities': '_noncurrent',
              'total equity': '_equity', 'net sales': 'operating_revenue', 'net revenue': 'operating_revenue',
              'net income attributable to shareholders': 'net_profit',
              'profit (loss) attributable to the owners of the parent (net profit (loss))': 'net_profit',
              'issued capital and reserves attributable to owners of the parent': 'total_shareholder_equity'}
    if symbol == 'ADS.DE':
        fields['shareholders’ equity'] = 'total_shareholder_equity'
    else:
        fields['shareholders’ equity'] = '_equity'
    records, labels = {}, {}
    for source in [balance_html, income_html]:
        page = ' '.join(html.fromstring(source).xpath('//text()[not(ancestor::script)]'))
        if not re.search(r'(?:€\s*(?:in\s+)?millions?|millions?\s*(?:of\s+)?€)', page, re.I):
            raise ValueError('Statement unit is not EUR millions')
        for table in pd.read_html(StringIO(source), flavor='lxml'):
            columns = [str(column[-1] if isinstance(column, tuple) else column) for column in table.columns]
            periods = {index: int(match.group()) for index, column in enumerate(columns)
                       if index > 0 and (match := re.search(r'20\d{2}', column)) and int(match.group()) in {year, year - 1}}
            for row in table.itertuples(index=False, name=None):
                label = ' '.join(str(row[0]).replace('\xad', '').split()).casefold()
                field = fields.get(label)
                if not field:
                    continue
                labels[field] = str(row[0])
                for index, period in periods.items():
                    if pd.isna(row[index]):
                        continue
                    raw = str(row[index]).replace(',', '').replace('−', '-').replace('–', '-')
                    value = -float(raw[1:-1]) if raw.startswith('(') and raw.endswith(')') else float(raw)
                    record = records.setdefault(period, {'date': pd.Timestamp(period, 12, 31), 'publ_date': available})
                    if field in record:
                        raise ValueError('Ambiguous issuer statement total')
                    record[field] = value * 1000000
    for record in records.values():
        if 'total_liability' not in record and {'_noncurrent', 'total_current_liability'} <= record.keys():
            record['total_liability'] = record['_noncurrent'] + record['total_current_liability']
        if not {'total_assets', 'total_liability', '_equity'} <= record.keys():
            raise ValueError('Issuer balance totals are incomplete')
        if abs(record['total_assets'] - record['total_liability'] - record['_equity']) > 2000000:
            raise ValueError('Issuer balance sheet does not reconcile')
        record.pop('_noncurrent', None)
        record.pop('_equity', None)
    if not records:
        raise ValueError('No verified issuer periods')
    frame = pd.DataFrame(records.values()).sort_values('date').reset_index(drop=True)
    if not frame.select_dtypes('number').map(lambda value: pd.isna(value) or abs(value) != float('inf')).all().all():
        raise ValueError('Invalid issuer amount')
    if 'net_profit' in frame:
        frame['np_parent_company_owners'] = frame.net_profit
    return frame, {'currency': 'EUR', 'unit_scale': 1000000, 'publication_day': day.date().isoformat(),
                   'availability': 'after_issuer_report_publication_day', 'period_basis': 'annual_income; balance_at_report_end',
                   'equity_basis': 'attributable_to_parent', 'parsed_item_labels': labels}


def write_published_financials(data_root, output_root, market, symbol, frame, proof):
    """Merge a verified publication without moving later fields into earlier records."""
    data, root = Path(data_root), Path(output_root)
    catalogue = json.loads((data / 'deskx-releases/evidence' / market / 'catalogue.json').read_text())['securities']
    if symbol not in {item['symbol'] for item in catalogue if item.get('kind') == 'EQUITY'}:
        raise ValueError('Published financial issuer is not a verified equity')
    release = json.loads(next((data / 'deskx-releases' / market).glob('data-*.json')).read_text())
    if (frame.empty or frame.date.duplicated().any()
            or (pd.to_datetime(frame.publ_date) < pd.to_datetime(frame.date)).any()
            or (pd.to_datetime(frame.publ_date) > pd.Timestamp(release['date_range']['end'])).any()):
        raise ValueError('Invalid published financial periods or availability')
    for receipt in proof['source_receipts']:
        if sha256(receipt['local_path']) != receipt['sha256']:
            raise ValueError('Published financial source hash mismatch')
    target = root / market
    manifest = json.loads((target / 'manifest.json').read_text())
    path = target / 'fundamentals' / (symbol + '.parquet')
    if path.exists():
        old = pd.read_parquet(path)
        combined = pd.concat([old, frame], ignore_index=True)
        combined['date'] = pd.to_datetime(combined.date)
        combined['publ_date'] = pd.to_datetime(combined.publ_date)
        frame = combined.sort_values(['date', 'publ_date']).drop_duplicates('date', keep='first')
    frame.sort_values('date').to_parquet(path, index=False)
    record = manifest['evidence'].setdefault(symbol, {}).setdefault('financials', {})
    record.setdefault('issuer_publications', []).append(proof)
    record.update(currency=proof['currency'], availability='per_record_publ_date',
                  original_versions_verified=False, share_counts_supported=False, valuation_supported=False)
    if not record.get('source'):
        record['source'] = proof['source']
    manifest.setdefault('corporate_financials', {})[symbol] = {'rows': len(frame), 'source': proof['source']}
    manifest['datasets']['fundamentals'] = len(list((target / 'fundamentals').glob('*.parquet')))
    manifest['observed_at'] = datetime.now(timezone.utc).isoformat()
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest
