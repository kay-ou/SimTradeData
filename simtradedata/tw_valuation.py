"""Dated TWSE valuation archives, kept separate from financial statement snapshots."""

import json
import io
import time
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import requests

from simtradedata.deskx_release import _public_stock_query, _select_stocks, sha256

TWSE_VALUATION_URL = 'https://www.twse.com.tw/exchangeReport/BWIBBU_d'
_session = None
_last_request = 0.
_requests_made = 0


def parse_tw_valuation(payload, day):
    """Read named columns across old/new layouts; missing ratios remain unknown."""
    if payload.get('stat') != 'OK':
        if not payload.get('data') and '沒有符合' in payload.get('stat', ''):
            return pd.DataFrame(columns=['date', 'symbol', 'pe_ttm', 'pb', 'dividend_yield_pct'])
        raise ValueError('TWSE valuation date is unavailable')
    if payload.get('date') != day:
        raise ValueError('TWSE valuation response ignored the requested date')
    frame = pd.DataFrame(payload['data'], columns=payload['fields'])
    required = {'證券代號', '本益比', '股價淨值比', '殖利率(%)'}
    if not required <= set(frame):
        raise ValueError('TWSE valuation columns changed')
    result = pd.DataFrame({'symbol': frame['證券代號'].astype(str) + '.TW'})
    result['date'] = pd.to_datetime(day, format='%Y%m%d')
    for source, target in [('本益比', 'pe_ttm'), ('股價淨值比', 'pb'), ('殖利率(%)', 'dividend_yield_pct')]:
        values = frame[source].astype(str).str.strip().str.replace(',', '', regex=False)
        values = pd.to_numeric(values.replace({'': None, '-': None, '--': None, 'N/A': None}), errors='raise')
        if not np.isfinite(values.dropna()).all() or (target != 'pb' and values.dropna().lt(0).any()):
            raise ValueError('Invalid official valuation ratio')
        result[target] = values.where(values.gt(0)) if target == 'pe_ttm' else values
    if result.symbol.duplicated().any():
        raise ValueError('Duplicate TWSE valuation security')
    return result


def _fetch_day(item):
    global _session, _last_request, _requests_made
    day, root, offline = item
    path = root / (day + '.json')
    receipt = root / (day + '.receipt.json')
    if path.exists() and receipt.exists():
        proof = json.loads(receipt.read_text())
        if proof.get('sha256') == sha256(path) and proof.get('date') == day:
            return parse_tw_valuation(json.loads(path.read_text()), day), proof
    if offline:
        raise ValueError('Historical date is not cached; source retry is pending')
    limit = root / 'access-limit.json'
    if limit.exists() and pd.Timestamp(json.loads(limit.read_text())['retry_after']) > pd.Timestamp.now(tz='UTC'):
        raise ValueError('TWSE access-limit cooldown is active; cached data retained')
    if _session is None:
        _session = requests.Session()
        _session.headers['User-Agent'] = 'SimTradeData/1.2 (public market data; kayou@duck.com)'
    time.sleep(max(0., 5. - (time.monotonic() - _last_request)))
    _last_request = time.monotonic()
    _requests_made += 1
    response = _session.get(TWSE_VALUATION_URL,
                            params={'response': 'json', 'date': day, 'selectType': 'ALL'}, timeout=(10, 35))
    unexpected_html = response.text.lstrip().startswith('<')
    if response.status_code in {403, 428, 429} or unexpected_html:
        limit.write_text(json.dumps({'status': response.status_code, 'date': day,
            'response_kind': 'unexpected_html' if unexpected_html else 'http_access_limit',
            'headers': {key: response.headers.get(key) for key in ['Retry-After', 'Content-Type', 'Server']},
            'retry_after': (pd.Timestamp.now(tz='UTC') + pd.Timedelta(hours=12)).isoformat()}))
        (root / 'access-limit-response.txt').write_text(response.text[:100000])
    response.raise_for_status()
    if unexpected_html:
        raise ValueError('TWSE returned HTML instead of dated data; cooldown applied')
    payload = response.json()
    frame = parse_tw_valuation(payload, day)
    path.write_bytes(response.content)
    proof = {'source': response.url, 'date': day, 'sha256': sha256(path),
             'observed_at': datetime.now(timezone.utc).isoformat(), 'rows': len(frame)}
    receipt.write_text(json.dumps(proof, ensure_ascii=False, indent=2))
    return frame, proof


def supplement_tw_valuation(data_root, output_root, catalogue, workers=1, offline=False, max_new_dates=200):
    """Collect every saved price date; preserve prior supplements on source failures."""
    global _requests_made
    _requests_made = 0
    root = Path(output_root)
    raw = root / 'raw/twse-valuation'
    raw.mkdir(parents=True, exist_ok=True)
    target = root / 'tw'
    manifest = json.loads((target / 'manifest.json').read_text())
    with duckdb.connect(str(Path(data_root) / 'tw.duckdb'), read_only=True) as connection:
        _select_stocks(connection, 'tw', catalogue)
        query = _public_stock_query(connection)
        keys = connection.execute(f'SELECT date,symbol FROM ({query}) ORDER BY date,symbol').fetchdf()
    keys['date'] = pd.to_datetime(keys.date)
    days = sorted(keys.date.dt.strftime('%Y%m%d').unique(), reverse=True)
    frames, receipts, errors = [], [], []
    blocked, failures = False, 0
    for offset, day in enumerate(days):
        try:
            paused = _requests_made >= max_new_dates
            frame, proof = _fetch_day((day, raw, offline or blocked or paused))
            if not frame.empty:
                frames.append(frame)
            receipts.append(proof)
            failures = 0
        except Exception as error:
            errors.append({'date': day, 'dataset': 'valuation', 'reason': str(error)})
            failures += 1
            if not offline and not blocked and not paused:
                print(json.dumps(errors[-1]), flush=True)
            if not offline and not paused and ((isinstance(error, requests.HTTPError) and error.response.status_code in {403, 428, 429})
                    or 'cooldown' in str(error) or failures >= 5):
                blocked = True  # Stop new requests immediately; still read every successful cache.
        if (offset + 1) % 30 == 0:
            print(json.dumps({'tw_valuation_dates': offset + 1, 'total': len(days),
                              'cached': len(receipts), 'source_blocked': blocked, 'unresolved': len(errors)}), flush=True)
    if not frames:
        raise ValueError('No official historical valuation dates available; previous files retained')
    combined = pd.concat(frames, ignore_index=True).merge(keys, on=['date', 'symbol'], how='inner', validate='one_to_one')
    research = root / 'research/tw/historical-valuation'
    research.mkdir(parents=True, exist_ok=True)
    combined.to_parquet(research / 'ratios.parquet', index=False)
    proof = {'source': TWSE_VALUATION_URL, 'currency': 'TWD', 'point_in_time_verified': True,
             'definition_source': 'https://www.twse.com.tw/zh/trading/historical/bwibbu-day.html',
             'definition': 'PE uses the disclosed near-four-quarter EPS; PB uses the latest disclosed quarter. TWSE states no retrospective recalculation.',
             'availability': 'after_market_close_on_date', 'fields': ['pe_ttm', 'pb'],
             'dividend_yield_unit': 'percent; research only', 'date_receipts': receipts,
             'unresolved_dates': errors, 'requested_dates': len(days),
             'completed_dates': len(receipts), 'complete_coverage_verified': not errors and len(receipts) == len(days)}
    proof['market_scope'] = 'TWSE listed securities only; TPEx is not covered'
    proof['all_requested_source_dates_resolved'] = proof['complete_coverage_verified']
    proof['complete_coverage_verified'] = False
    proof['new_requests_in_batch'] = _requests_made
    (research / 'manifest.json').write_text(json.dumps({**proof, 'data_category': 'research',
        'data_interfaces': {'mode': 'allowlist', 'available': []}, 'rows': len(combined),
        'sha256': sha256(research / 'ratios.parquet')}, ensure_ascii=False, indent=2))
    (target / 'valuation').mkdir(exist_ok=True)
    for symbol, group in combined.groupby('symbol'):
        frame = group[['date', 'pe_ttm', 'pb']].dropna(subset=['pe_ttm', 'pb'], how='all').sort_values('date')
        if frame.empty:
            continue
        path = target / 'valuation' / (symbol + '.parquet')
        if path.exists():
            frame = pd.concat([pd.read_parquet(path), frame]).drop_duplicates('date', keep='last').sort_values('date')
        frame.to_parquet(path, index=False)
        manifest['evidence'].setdefault(symbol, {})['valuation'] = {
            'source': TWSE_VALUATION_URL, 'currency': 'TWD', 'point_in_time_verified': True,
            'availability': 'after_market_close_on_date', 'source_manifest': 'twse_valuation'}
    manifest['twse_valuation'] = proof
    manifest['datasets']['valuation'] = len(list((target / 'valuation').glob('*.parquet')))
    manifest['observed_at'] = datetime.now(timezone.utc).isoformat()
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def download_mops_research(output_root):
    """Public listed/OTC snapshots; generated dates never become disclosure dates."""
    root = Path(output_root) / 'research/tw/mops'
    root.mkdir(parents=True, exist_ok=True)
    results, coverage = [], {'listed': set(), 'otc': set()}
    for venue, market in [('L', 'listed'), ('O', 'otc')]:
        names = [f't187ap{statement}_{venue}_{industry}' for statement in ['06', '07']
                 for industry in ['ci', 'bd', 'fh', 'ins', 'mim', 'basi']]
        names.append(f't187ap05_{venue}')
        for name in names:
            path = root / (name + '.csv')
            receipt = path.with_suffix('.receipt.json')
            url = 'https://mopsfin.twse.com.tw/opendata/' + path.name
            try:
                if not path.exists() or not receipt.exists() or json.loads(receipt.read_text()).get('sha256') != sha256(path):
                    time.sleep(1.)
                    response = requests.get(url, timeout=(10, 35))
                    response.raise_for_status()
                    frame = pd.read_csv(io.BytesIO(response.content), encoding='utf-8-sig', dtype=str, keep_default_na=False)
                    if '公司代號' not in frame:
                        raise ValueError('MOPS CSV security column changed')
                    path.write_bytes(response.content)
                else:
                    frame = pd.read_csv(path, encoding='utf-8-sig', dtype=str, keep_default_na=False)
                valid = frame[frame['公司代號'].str.fullmatch(r'\d{4,6}')]
                coverage[market].update(valid['公司代號'])
                proof = {'source': url, 'market': market, 'rows': len(frame), 'valid_security_rows': len(valid),
                         'securities': valid['公司代號'].nunique(), 'sha256': sha256(path),
                         'observed_at': datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(),
                         'report_years': sorted(valid['年度'].unique().tolist()) if '年度' in valid else [],
                         'quarters': sorted(valid['季別'].unique().tolist()) if '季別' in valid else [],
                         'historical_announcement_times_verified': False, 'generation_date_is_not_disclosure_date': True,
                         'units': 'raw source units; not normalized for backtest'}
                receipt.write_text(json.dumps(proof, ensure_ascii=False))
                results.append(proof)
            except Exception as error:
                results.append({'source': url, 'error': str(error)})
                if isinstance(error, requests.HTTPError) and error.response.status_code in {403, 428, 429}:
                    break
    manifest = {'data_category': 'research', 'data_interfaces': {'mode': 'allowlist', 'available': []},
                'datasets': results, 'coverage_by_market': {key: len(values) for key, values in coverage.items()}}
    (root / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest
