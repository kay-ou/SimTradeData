"""Quarter-end balances from dated government quality snapshots, not current downloads."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from simtradedata.deskx_release import sha256

BALANCE_FIELDS = {'資產總計': 'total_assets', '負債總計': 'total_liability',
                  '歸屬於母公司業主之權益合計': 'total_shareholder_equity',
                  '流動資產': 'total_current_assets', '流動負債': 'total_current_liability'}


def _twd_balance_schema(metadata):
    return any(field['name'] in {'資產總計', '負債總計', '權益總計'} and 'TWD' in field.get('uri', '')
               for field in metadata['data_fields'])


def _roc_date(value):
    value = str(value).strip()
    if len(value) != 7 or not value.isdecimal():
        raise ValueError('Government generation date must use ROC YYYMMDD')
    return pd.Timestamp(year=int(value[:3]) + 1911, month=int(value[3:5]), day=int(value[5:]))


def _numbers(values):
    return pd.to_numeric(values.astype(str).str.strip().str.replace(',', '', regex=False), errors='coerce')


def verified_balance_snapshot(balance, basic, metadata, basic_metadata, suffix, cutoff):
    """Require a historical government witness and uniquely calibrated TWD units."""
    balance = balance.rename(columns={'歸屬於母公司業主權益合計': '歸屬於母公司業主之權益合計'})
    if '政府資料開放授權條款' not in metadata['license_name']:
        raise ValueError('Government financial snapshot lacks open-data licensing')
    if not _twd_balance_schema(metadata):
        raise ValueError('Government schema does not establish TWD reporting currency')
    day = max(pd.Timestamp(m['quality_check_time']['date']).normalize() for m in [metadata, basic_metadata])
    available = day + pd.Timedelta(days=1)
    if available > pd.Timestamp(cutoff):
        raise ValueError('Government financial snapshot becomes available after the price cutoff')
    for frame, meta in [(balance, metadata), (basic, basic_metadata)]:
        generated = frame['出表日期'].map(_roc_date)
        if generated.max() > pd.Timestamp(meta['quality_check_time']['date']).normalize():
            raise ValueError('Government file is newer than its historical quality record')
    if balance['公司代號'].duplicated().any() or basic['公司代號'].duplicated().any():
        raise ValueError('Government issuer codes are ambiguous')
    merged = balance.merge(basic[['公司代號', '公司簡稱', '已發行普通股數或TDR原股發行股數']],
                           on='公司代號', validate='one_to_one')
    equity = _numbers(merged['歸屬於母公司業主之權益合計'])
    calibration_equity = equity
    if '權益總計' in merged:
        calibration_equity = equity.fillna(_numbers(merged['權益總計']))
    nav = _numbers(merged['每股參考淨值'])
    shares = _numbers(merged['已發行普通股數或TDR原股發行股數'])
    matched = (shares.gt(0) & nav.notna() & nav.ne(0) & calibration_equity.notna()
               & merged['公司代號'].str.fullmatch(r'\d{4,6}') & ~merged['公司代號'].str.startswith('91'))
    matched &= np.isclose(calibration_equity * 1000 / shares, nav, rtol=.03, atol=.02)
    for other_scale in [1, 1000000]:
        matched &= ~np.isclose(calibration_equity * other_scale / shares, nav, rtol=.03, atol=.02)
    merged = merged[matched].copy()
    result = pd.DataFrame({'symbol': merged['公司代號'] + suffix})
    years, quarters = _numbers(merged['年度']) + 1911, _numbers(merged['季別'])
    if not quarters.between(1, 4).all():
        raise ValueError('Invalid government financial quarter')
    result['date'] = pd.to_datetime({'year': years.astype(int), 'month': (quarters * 3).astype(int),
                                   'day': 1}) + pd.offsets.MonthEnd(0)
    if (result.date > available).any():
        raise ValueError('Financial reporting period is later than the archive witness')
    result['publ_date'] = available.strftime('%Y-%m-%d')
    for field, target in BALANCE_FIELDS.items():
        if field in merged:
            result[target] = _numbers(merged[field]) * 1000
    proof = {'source': 'https://data.gov.tw/api/front/dataset/detail?nid=' + str(metadata['nid']),
             'dataset_id': metadata['nid'], 'currency': 'TWD', 'available_from': available.strftime('%Y-%m-%d'),
             'availability': 'after_government_quality_snapshot_day', 'government_witness_day': day.strftime('%Y-%m-%d'),
             'unit_scale': 1000, 'unit_verification': 'equity/common shares agrees with reported NAV within 3% and 0.02; alternative scales rejected',
             'share_counts_used_only_for_unit_check': True, 'original_announcement_times_verified': False,
             'total_equity_fallback_for_unit_check_only': True,
             'equity_basis': 'attributable_to_parent',
             'period_basis': 'balance_at_report_end; no income values inferred', 'qualified_symbols': result.symbol.tolist()}
    return result.reset_index(drop=True), proof


def supplement_government_balances(data_root, output_root):
    root = Path(output_root)
    source = root / 'raw/government-vintage'
    target = root / 'tw'
    manifest = json.loads((target / 'manifest.json').read_text())
    base = json.loads(next((Path(data_root) / 'deskx-releases/tw').glob('data-*.json')).read_text())
    cutoff = base['date_range']['end']
    proofs = []
    def read(identifier):
        return pd.read_csv(source / f'{identifier}.csv', encoding='utf-8-sig', dtype=str, keep_default_na=False)
    for nid, basic_id, suffix in [(94831, 18419, '.TW'), (91967, 25036, '.TWO'),
                                  (94830, 18419, '.TW'), (94834, 18419, '.TW'), (94833, 18419, '.TW')]:
        if not (source / f'{nid}.csv').exists() or not (source / f'{nid}.metadata.json').exists():
            continue
        meta = json.loads((source / f'{nid}.metadata.json').read_text())['payload']
        basic_meta = json.loads((source / f'{basic_id}.metadata.json').read_text())['payload']
        if not _twd_balance_schema(meta):
            manifest.setdefault('government_balance_unresolved', {})[str(nid)] = 'Government schema does not establish TWD reporting currency'
            continue
        frame, proof = verified_balance_snapshot(read(nid), read(basic_id), meta, basic_meta, suffix, cutoff)
        proof.update(raw_csv_sha256=sha256(source / f'{nid}.csv'), share_reference_sha256=sha256(source / f'{basic_id}.csv'))
        proofs.append(proof)
        for symbol, group in frame.groupby('symbol'):
            path = target / 'fundamentals' / (symbol + '.parquet')
            group = group.drop(columns='symbol')
            if path.exists():
                old = pd.read_parquet(path)
                group = group[~group.date.isin(pd.to_datetime(old.date))]
                if not group.empty:
                    group = pd.concat([old, group], ignore_index=True).sort_values('date')
            if not group.empty:
                group['publ_date'] = pd.to_datetime(group.publ_date).dt.strftime('%Y-%m-%d')
                group.to_parquet(path, index=False)
            record = manifest['evidence'].setdefault(symbol, {}).setdefault('financials', {})
            record.update(currency='TWD', availability='per_record_publ_date')
            entry = {'dataset_id': nid, 'source': proof['source'], 'available_from': proof['available_from'],
                     'unit_scale': 1000, 'source_manifest': 'government_balance_snapshots'}
            sources = record.setdefault('supplementary_sources', [])
            if entry not in sources:
                sources.append(entry)
    manifest['government_balance_snapshots'] = proofs
    manifest['datasets']['fundamentals'] = len(list((target / 'fundamentals').glob('*.parquet')))
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest
