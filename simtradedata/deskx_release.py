"""Explicit regional releases for DeskX, separate from the default CN bundle."""

import hashlib
import json
import re
import shutil
import tarfile
import tempfile
from xml.etree import ElementTree
from zipfile import ZipFile
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pandas as pd

from simtradedata.config.markets import MARKETS
from simtradedata.utils.directory_publication import directory_publication
from simtradedata.writers.duckdb_writer import DuckDBWriter, cn_stock_filter_sql

LANGUAGE_MARKETS = {'zh': 'cn', 'en': 'us', 'de': 'de', 'zh-TW': 'tw', 'zh-HK': 'hk'}
_INVALID_PRICE = """open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL
    OR NOT isfinite(open) OR NOT isfinite(high) OR NOT isfinite(low) OR NOT isfinite(close)
    OR least(open,high,low,close)<=0 OR high<greatest(open,close,low) OR low>least(open,close,high)"""


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def read_hkex_board_lots(path):
    """Read the official XLSX using its named columns, without guessing lot sizes."""
    namespace = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with ZipFile(path) as archive:
        strings = [''.join(item.itertext()) for item in ElementTree.fromstring(
            archive.read('xl/sharedStrings.xml')).findall('s:si', namespace)]
        rows = ElementTree.fromstring(archive.read('xl/worksheets/sheet1.xml')).findall('.//s:row', namespace)
    header, result = None, {}
    for row in rows:
        values = {}
        for cell in row:
            value = cell.find('s:v', namespace)
            value = value.text if value is not None else ''
            if cell.get('t') == 's' and value:
                value = strings[int(value)]
            values[re.sub(r'\d', '', cell.get('r', ''))] = value or ''
        if 'Stock Code' in values.values():
            header = {value: key for key, value in values.items()}
            if not {'Stock Code', 'Category', 'Board Lot', 'Trading Currency'} <= header.keys():
                raise ValueError('Official HKEX lot-size columns changed')
            continue
        if not header or values.get(header['Category']) != 'Equity' or values.get(header['Trading Currency']) != 'HKD':
            continue
        code, lot = values.get(header['Stock Code'], ''), values.get(header['Board Lot'], '').replace(',', '')
        if re.fullmatch(r'\d{4,5}', code) and re.fullmatch(r'\d+', lot) and int(lot) > 0:
            result[f'{int(code):04d}.HK'] = int(lot)
    if not result:
        raise ValueError('No official HKD equity board lots found')
    return result


def package_directory(source, output, tag, prefix, manifest):
    """Publish archive and checksum together after preparing both in isolation."""
    source, output = Path(source), Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.release-', dir=output.parent) as work:
        prepared = Path(work) / 'assets'
        prepared.mkdir()
        archive = prepared / f'{tag}.tar.gz'
        with tarfile.open(archive, 'w:gz', compresslevel=1) as target:
            for path in sorted(source.rglob('*')):
                if path.is_symlink():
                    raise ValueError('Release sources must not contain symbolic links')
                if path.is_file():
                    target.add(path, arcname=str(Path(prefix) / path.relative_to(source)), recursive=False)
        if archive.stat().st_size >= 2 * 1024**3:
            raise ValueError('Archive exceeds the GitHub single-asset limit; publication was not performed')
        receipt = {**manifest, 'tag': tag, 'archive': archive.name,
                   'archive_size': archive.stat().st_size, 'archive_sha256': sha256(archive)}
        (prepared / f'{tag}.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
        (prepared / f'{tag}.sha256').write_text(f"{receipt['archive_sha256']}  {archive.name}\n")
        with directory_publication(prepared, output):
            pass
    return receipt


def _select_stocks(connection, market, catalogue):
    if market == 'cn':
        condition = cn_stock_filter_sql('s.symbol')
        rows = connection.execute(f'SELECT DISTINCT s.symbol FROM stocks s WHERE {condition}').fetchdf()
    else:
        if not catalogue:
            raise ValueError('Overseas releases require a verified security catalogue')
        rows = pd.DataFrame([{'symbol': row['symbol']} for row in catalogue if row.get('kind') == 'EQUITY'])
        if rows.empty:
            raise ValueError('No verified stocks in catalogue')
    rows = rows.drop_duplicates('symbol')
    connection.register('_candidates', rows)
    price_check = f'({_INVALID_PRICE})' if market != 'cn' else f'(volume>0 AND ({_INVALID_PRICE}))'
    invalid = f'volume IS NULL OR NOT isfinite(volume) OR volume<0 OR {price_check}'
    selected = connection.execute(f"""SELECT c.symbol FROM _candidates c JOIN stocks s USING(symbol)
        GROUP BY c.symbol HAVING count(*) FILTER (WHERE {invalid})=0 ORDER BY c.symbol""").fetchdf()
    if selected.empty:
        raise ValueError('No existing stock history passed quality checks')
    connection.register('_selected', selected)
    return selected


def _public_stock_query(connection):
    tables = {row[0] for row in connection.execute('SHOW TABLES').fetchall()}
    provenance = '' if 'daily_sources' not in tables else """AND NOT EXISTS (
        SELECT 1 FROM daily_sources d WHERE d.symbol=s.symbol AND d.date=s.date AND NOT d.github_allowed)"""
    return f'SELECT s.* FROM stocks s JOIN _selected x USING(symbol) WHERE true {provenance}'


def build_market_release(data_root, output_root, market, catalogue=(), hk_lots=None, evidence=None):
    """Export all existing, classified stocks that pass checks; retain the source DB."""
    if market not in MARKETS:
        raise ValueError('Unsupported market')
    database = Path(data_root) / f'{market}.duckdb'
    output = Path(output_root) / market
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f'.deskx-{market}-', dir=output.parent) as work:
        work = Path(work)
        package = work / market
        with duckdb.connect(str(database), read_only=True) as connection:
            connection.execute('SET threads=1')
            connection.execute("SET memory_limit='1GB'")
            selected = _select_stocks(connection, market, catalogue)
            if market == 'hk':
                if not hk_lots:
                    raise ValueError('HK packages require official board lots')
                selected = selected[selected.symbol.isin(hk_lots)].copy()
                if selected.empty:
                    raise ValueError('No HK stocks have verified board lots')
                connection.register('_selected', selected)
            query = _public_stock_query(connection)
            first, last, rows = connection.execute(f'SELECT min(date),max(date),count(*) FROM ({query})').fetchone()
            if not rows:
                raise ValueError('No publicly distributable stock records')
            source_symbols = connection.execute('SELECT count(distinct symbol) FROM stocks').fetchone()[0]
            if market == 'cn':
                snapshot = work / 'cn.duckdb'
                shutil.copyfile(database, snapshot)
                with DuckDBWriter(str(snapshot)) as writer:
                    writer.conn.register('_selected', selected)
                    catalog = writer.conn.execute('SELECT current_database()').fetchone()[0].replace('"', '""')
                    qualified = query.replace('FROM stocks s', f'FROM "{catalog}".main.stocks s')
                    writer.conn.execute(f'CREATE TEMP VIEW stocks AS {qualified}')
                    writer.export_to_parquet(str(package), market='cn')
            else:
                _export_foreign(connection, query, package, market, catalogue, hk_lots)
        manifest_path = package / 'manifest.json'
        manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
        manifest.update({'package_format': 'simtrade-data-market-v1', 'market': market.upper(),
            'mode': 'full', 'version': last.isoformat(), 'date_range': {'start': first.isoformat(), 'end': last.isoformat()},
            'data_category': 'ptrade' if market == 'cn' else 'extension', 'asset_scope': 'stocks',
            'languages': [language for language, region in LANGUAGE_MARKETS.items() if region == market],
            'extensions_included': False, 'source_stock_symbols': source_symbols,
            'included_stock_symbols': len(list((package / 'stocks').glob('*.parquet'))),
            'source_rows': rows, 'complete_universe_verified': False,
            'coverage_verified': False, 'generated_at': datetime.now(timezone.utc).isoformat()})
        if market != 'cn':
            manifest.update({'currency': MARKETS[market]['currency'], 'timezone': MARKETS[market]['timezone'],
                'benchmark': MARKETS[market]['benchmark'], 'calendar': MARKETS[market]['calendar'],
                'data_interfaces': {'mode': 'allowlist', 'available': ['get_price', 'get_history']},
                'requires_trading_rules': True, 'trading_rules_verified': False})
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        if evidence:
            (package / 'metadata/source_evidence.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
        _validate_package(package, market)
        return package_directory(package, output, f'data-{market}-{last.isoformat()}', market, manifest)


def _export_foreign(connection, query, package, market, catalogue, hk_lots):
    stocks, metadata = package / 'stocks', package / 'metadata'
    stocks.mkdir(parents=True)
    metadata.mkdir()
    path = str(stocks).replace("'", "''")
    connection.execute(f"COPY ({query} ORDER BY symbol,date) TO '{path}' (FORMAT PARQUET, PARTITION_BY(symbol))")
    for directory in list(stocks.iterdir()):
        symbol = directory.name.removeprefix('symbol=')
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9.-]*\.(US|DE|HK|TW|TWO)', symbol):
            raise ValueError('Unsafe stock symbol in export')
        files = list(directory.glob('*.parquet'))
        if len(files) != 1:
            raise ValueError('Unexpected partitioned export layout')
        files[0].rename(stocks / f'{symbol}.parquet')
        directory.rmdir()
    selected = {path.stem for path in stocks.glob('*.parquet')}
    names = {row['symbol']: row.get('name') for row in catalogue}
    rows = [{'symbol': symbol, 'stock_name': names.get(symbol), 'security_type': 'stock',
             **({'board_lot': hk_lots[symbol]} if market == 'hk' else {})} for symbol in sorted(selected)]
    pd.DataFrame(rows).to_parquet(metadata / 'stock_metadata.parquet', index=False)
    connection.execute(f"COPY (SELECT DISTINCT date FROM ({query}) ORDER BY date) TO '{str(metadata / 'trade_days.parquet')}' (FORMAT PARQUET)")
    connection.execute(f"COPY (SELECT * FROM benchmark ORDER BY date) TO '{str(metadata / 'benchmark.parquet')}' (FORMAT PARQUET)")


def _validate_package(package, market):
    for name in ['stock_metadata', 'trade_days', *(['index_constituents'] if market == 'cn' else [])]:
        path = package / 'metadata' / f'{name}.parquet'
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f'Missing required metadata: {name}')
    stocks = list((package / 'stocks').glob('*.parquet'))
    if not stocks:
        raise ValueError('No stock files')
    if market == 'hk':
        metadata = pd.read_parquet(package / 'metadata/stock_metadata.parquet').set_index('symbol')
        for path in stocks:
            value = metadata.loc[path.stem, 'board_lot']
            if not pd.notna(value) or value <= 0 or value != int(value):
                raise ValueError('Invalid HK board lot: ' + path.stem)


def build_extension_release(source, output_root):
    """Package one selected instrument independently, with its existing capability list."""
    source = Path(source)
    manifest = json.loads((source / 'manifest.json').read_text())
    if manifest.get('package_format') != 'simtrade-extension-v1' or manifest.get('data_category') != 'extension':
        raise ValueError('Invalid extension manifest')
    symbol, kind = manifest['symbol'], manifest['asset_type']
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9.-]*', symbol) or kind not in {'etf', 'crypto'}:
        raise ValueError('Invalid extension identity')
    if set(path.name for path in source.iterdir()) != {'manifest.json', 'bars.parquet'}:
        raise ValueError('Unexpected extension files')
    if sha256(source / 'bars.parquet') != manifest['files'][0]['sha256']:
        raise ValueError('Extension hash mismatch')
    bars = pd.read_parquet(source / 'bars.parquet')
    if len(bars) != manifest['rows'] or bars.date.duplicated().any():
        raise ValueError('Extension row count or dates mismatch')
    version = manifest['date_range']['end']
    tag = f"extension-{kind}-{symbol.replace('.', '-')}-{version}"
    return package_directory(source, Path(output_root) / 'extensions' / symbol, tag,
                             f'extensions/{kind}/{symbol}/1d', manifest)


def enrich_market_release(base_assets, supplements, output_root, market, research=None):
    """Add only verified files for the stocks in an existing regional snapshot."""
    base_assets, supplements = Path(base_assets), Path(supplements)
    receipts = list(base_assets.glob('data-*.json'))
    if len(receipts) != 1:
        raise ValueError('Expected one base regional release')
    base = json.loads(receipts[0].read_text())
    archive = base_assets / base['archive']
    if sha256(archive) != base['archive_sha256']:
        raise ValueError('Base archive hash mismatch')
    proof = json.loads((supplements / 'manifest.json').read_text())
    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.enrich-', dir=output_root) as work:
        with tarfile.open(archive) as source:
            source.extractall(work, filter='data')
        package = Path(work) / market
        manifest = json.loads((package / 'manifest.json').read_text())
        tag = base['tag']
        if manifest['market'].lower() != market or proof['market'] != market:
            raise ValueError('Supplement market identity mismatch')
        symbols = {path.stem for path in (package / 'stocks').glob('*.parquet')}
        datasets = {}
        for dataset in ['exrights', 'fundamentals', 'valuation']:
            files = list((supplements / dataset).glob('*.parquet'))
            supported = []
            rows = 0
            field_coverage = {}
            date_coverage = {}
            for path in files:
                symbol = path.stem
                if symbol not in symbols:
                    continue
                evidence = proof['evidence'].get(symbol, {})
                receipt = evidence.get(dataset if dataset != 'fundamentals' else 'financials', {})
                if dataset == 'valuation' and not receipt:
                    receipt = evidence.get('financials', {})
                if dataset == 'valuation' and 'valuation' in evidence and (
                        not receipt.get('point_in_time_verified') or receipt.get('availability') != 'after_market_close_on_date'):
                    raise ValueError('Daily valuation availability is not verified')
                if not receipt or (dataset == 'exrights' and not receipt.get('price_units_verified')):
                    raise ValueError('Supplement lacks required source verification')
                frame = pd.read_parquet(path)
                if frame.empty or 'date' not in frame or frame.date.duplicated().any():
                    raise ValueError('Invalid supplement records')
                if dataset == 'fundamentals' and ('publ_date' not in frame or
                        (pd.to_datetime(frame.publ_date) < frame.date).any()):
                    raise ValueError('Financial availability date precedes report date')
                destination = package / dataset / path.name
                destination.parent.mkdir(exist_ok=True)
                shutil.copyfile(path, destination)
                rows += len(frame)
                supported.append(symbol)
                dates = pd.to_datetime(frame.date, errors='raise')
                date_coverage[symbol] = {'rows': len(frame), 'first_date': dates.min().date().isoformat(),
                                         'last_date': dates.max().date().isoformat()}
                if dataset == 'fundamentals':
                    published = pd.to_datetime(frame.publ_date)
                    date_coverage[symbol]['first_available_date'] = published.min().date().isoformat()
                    date_coverage[symbol]['last_available_date'] = published.max().date().isoformat()
                fields = {field for field in frame if field not in {'date','publ_date','symbol'} and frame[field].notna().any()}
                if dataset == 'exrights':
                    fields -= {'rationed_ps','rationed_px'}  # These sources do not establish rights issues.
                    if receipt.get('event_scope','').startswith('cash only'):
                        fields.discard('allotted_ps')
                for field in fields:
                    field_coverage.setdefault(field,[]).append(symbol)
            datasets[dataset] = {'symbols': supported, 'rows': rows, 'field_coverage': field_coverage,
                                 'date_coverage': date_coverage}
        available = ['get_price', 'get_history']
        if datasets['exrights']['symbols']:
            available.append('get_stock_exrights')
        if datasets['fundamentals']['symbols'] or datasets['valuation']['symbols']:
            available.append('get_fundamentals')
        manifest['data_interfaces'] = {'mode': 'allowlist', 'available': available,
                                       'coverage_by_dataset': datasets}
        manifest['supplement_observed_at'] = proof['observed_at']
        manifest['package_revision'] = datetime.now(timezone.utc).isoformat()
        manifest['historical_evidence'] = {'financial_availability': 'after_filing_day',
            'upstream_freshness_verified': False, 'complete_coverage_verified': False}
        if market == 'tw' and datasets['valuation']['symbols']:
            manifest['historical_evidence']['valuation_availability'] = 'after_market_close_on_date'
            manifest['valuation_basis'] = 'TWSE dated PE and PB archives; missing ratios remain unavailable'
        if market == 'us':
            manifest['financial_period_basis'] = 'single_quarter_income; balance_at_report_end'
            manifest['financial_amount_currency'] = 'USD'
        elif datasets['fundamentals']['symbols']:
            manifest['financial_period_basis'] = 'annual_income; balance_at_report_end'
            manifest['financial_currency_by_symbol'] = {
                symbol: proof['evidence'][symbol]['financials']['currency']
                for symbol in datasets['fundamentals']['symbols']}
        if proof.get('government_balance_snapshots'):
            manifest['historical_evidence']['financial_availability'] = 'per_record_publ_date; government snapshots after witness day'
            manifest['financial_period_basis'] = 'annual_income_when_present; balance_at_report_end'
        if proof.get('corporate_financials'):
            manifest['historical_evidence']['financial_availability'] = 'per_record_publ_date; source availability declared in supplement evidence'
        if any(field in datasets['fundamentals']['field_coverage'] for field in
               ['net_operate_cash_flow', 'net_invest_cash_flow', 'net_finance_cash_flow']):
            manifest['cashflow_period_basis'] = 'annual_cashflow; missing periods remain unavailable'
        if research is not None:
            research = Path(research)
            research_manifest = json.loads((research / 'manifest.json').read_text())
            if (research_manifest.get('data_category') != 'research'
                    or research_manifest.get('data_interfaces', {}).get('available') != []):
                raise ValueError('Bundled research must not enable strategy data interfaces')
            if research.is_symlink() or any(path.is_symlink() for path in research.rglob('*')):
                raise ValueError('Research sources must not contain symbolic links')
            shutil.copytree(research, package / 'research')
            manifest['research_data'] = {'data_category': 'research', 'data_interfaces': {'available': []},
                                         'manifest': 'research/manifest.json'}
        (package / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        (package / 'metadata/supplement_evidence.json').write_text(json.dumps(proof, ensure_ascii=False, indent=2))
        audit_hashes = {proof['evidence'][symbol]['financials'].get('issuer_audit_sha256')
                        for symbol in datasets['fundamentals']['symbols']}
        for digest in audit_hashes - {None}:
            audit = supplements.parent / 'raw/issuer-audits' / (digest + '.json')
            if sha256(audit) != digest:
                raise ValueError('Issuer audit snapshot hash mismatch')
            destination = package / 'metadata/issuer-audits'
            destination.mkdir(exist_ok=True)
            shutil.copyfile(audit, destination / audit.name)
        _validate_package(package, market)
        return package_directory(package, output_root / market, tag, market, manifest)
