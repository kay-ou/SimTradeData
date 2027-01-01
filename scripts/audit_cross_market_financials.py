"""Read-only feasibility audit; do not promote candidates into released datasets."""
import json
import tarfile
from collections import defaultdict
from pathlib import Path

from simtradedata.deskx_release import sha256
from simtradedata.fetchers.sec_facts import _cached_payload
from simtradedata.international_financials import ANNUAL_TAGS, annual_filing_amounts

root = Path('data')
def normalized(name):
    return ' '.join((name or '').split()).casefold()
index = defaultdict(set)
sources = json.loads((root / 'us_financial_sources.json').read_text())['results']
ciks = {row['symbol']: row['cik'] for row in sources}
catalogue = json.loads((root / 'deskx-releases/evidence/us/catalogue.json').read_text())['securities']
for row in catalogue:
    if row.get('kind') == 'EQUITY' and row.get('name') and row['symbol'] in ciks:
        index[normalized(row['name'])].add(ciks[row['symbol']])
for cik, title, *_ in json.loads((root / 'us_facts/tickers.json').read_text())['data']:
    if title:
        index[normalized(title)].add(cik)
loaded = {}
audit = {'method': 'exact legal issuer name ignoring case/whitespace; unique CIK and financial currency',
         'status': 'feasibility_only; not released', 'markets': {}}
for market in ['de', 'hk']:
    folder = root / 'deskx-releases-enriched' / market
    release = json.loads(next(folder.glob('data-*.json')).read_text())
    with tarfile.open(folder / release['archive']) as archive:
        stocks = {Path(m.name).stem for m in archive.getmembers()
                  if Path(m.name).parent.as_posix() == market + '/stocks' and m.name.endswith('.parquet')}
    assert len(stocks) == release['included_stock_symbols']
    catalogue = json.loads((root / 'deskx-releases/evidence' / market / 'catalogue.json').read_text())['securities']
    existing = set(release['data_interfaces']['coverage_by_dataset']['fundamentals']['symbols'])
    qualified, candidates, errors = [], 0, []
    for row in catalogue:
        if row['symbol'] not in stocks or row.get('kind') != 'EQUITY' or not row.get('name'):
            continue
        choices = index.get(normalized(row['name']), set())
        if len(choices) != 1:
            continue
        candidates += 1
        cik = next(iter(choices))
        if cik not in loaded:
            path = root / 'us_facts' / f'CIK{cik:010d}.json'
            url = f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json'
            loaded[cik] = _cached_payload(path, path.with_suffix('.receipt.json'), url, max_age=None)
        payload = loaded[cik]
        if not payload or int(payload['cik']) != cik or normalized(payload['entityName']) != normalized(row['name']):
            continue
        currencies = set()
        for namespace in ['us-gaap', 'ifrs-full']:
            facts = payload.get('facts', {}).get(namespace, {})
            for tags in ANNUAL_TAGS.values():
                for tag in tags:
                    currencies.update(unit for unit in facts.get(tag, {}).get('units', {})
                                      if len(unit) == 3 and unit.isupper())
        frames = []
        try:
            for currency in sorted(currencies):
                frame = annual_filing_amounts(payload, currency, release['date_range']['end'])
                if not frame.empty:
                    frames.append((currency, frame))
        except ValueError as error:
            errors.append({'symbol': row['symbol'], 'reason': str(error)})
            continue
        if len(frames) != 1:
            continue
        currency, frame = frames[0]
        qualified.append({'symbol': row['symbol'], 'name': row['name'], 'cik': cik,
                          'sec_issuer': payload['entityName'], 'financial_currency': currency,
                          'annual_rows': len(frame), 'first_report': str(frame.date.min().date()),
                          'last_report': str(frame.date.max().date()), 'already_released': row['symbol'] in existing})
    summary = {'stocks': len(stocks), 'unique_name_candidates': candidates,
               'qualified_stocks': len(qualified), 'new_stocks': sum(not row['already_released'] for row in qualified),
               'annual_rows': sum(row['annual_rows'] for row in qualified),
               'examples': qualified[:6], 'errors': errors}
    audit['markets'][market] = {'summary': summary, 'qualified': qualified}
    print(json.dumps({'market': market, **summary}, ensure_ascii=False), flush=True)
target = root / 'overseas-supplements/cross-market-financial-feasibility.json'
snapshots = root / 'overseas-supplements/raw/issuer-audits'
snapshots.mkdir(parents=True, exist_ok=True)
if target.exists():
    (snapshots / (sha256(target) + '.json')).write_bytes(target.read_bytes())
target.write_text(json.dumps(audit, ensure_ascii=False, indent=2))
(snapshots / (sha256(target) + '.json')).write_bytes(target.read_bytes())
