"""Read-only acceptance checks shared by update and publication entry points."""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import uuid

import numpy as np
import pandas as pd
from simtradedata.source_policy import open_database
from simtradedata.config.markets import MARKETS

from simtradedata.web.completeness import INVALID_DAILY, calendar_covers, daily_quality_condition
from simtradedata.web.coverage import inspect_coverage, trading_dates, quarter_dates


class UpdateValidationError(RuntimeError):
    pass


def completed_session(market, through=None):
    if market == 'cn':
        from simtradedata.etf_research import default_end_date
        return (default_end_date(through) if through is not None else default_end_date()).date().isoformat()
    import exchange_calendars as xc
    now = pd.Timestamp.now(tz='UTC')
    if through is not None:
        requested = pd.Timestamp(through).normalize().tz_localize(MARKETS[market]['timezone']) + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1)
        now = min(now, requested.tz_convert('UTC'))
    calendar = xc.get_calendar(MARKETS[market]['calendar'])
    schedule = calendar.schedule.loc[str(now.date() - pd.Timedelta(days=35)):str(now.date())]
    closed = schedule[schedule['close'] <= now]
    if closed.empty:
        raise ValueError(f'无法确认最近已结束的 {market.upper()} 交易日')
    return closed.index[-1].date().isoformat()


def _source_gaps(conn, source, start, end, symbols, require_fresh=False, table='stocks'):
    from scripts.import_tdx_day import (CN_HISTORY_START_INT, filename_to_ptrade_code, is_stock_code,
                                       iter_day_files_from_zip, iter_day_files_from_dir)
    found, gaps, expected_count, latest = set(), [], 0, None
    frames = []
    from simtradedata.config.field_mappings import BENCHMARK_CONFIG
    metadata_join, lifecycle = '', ''
    if table == 'stocks' and 'stock_metadata' in {row[0] for row in conn.execute('SHOW TABLES').fetchall()}:
        metadata_join = 'LEFT JOIN stock_metadata m ON m.symbol=e.symbol'
        columns = {row[0] for row in conn.execute('DESCRIBE stock_metadata').fetchall()}
        if 'listed_date' in columns:
            lifecycle += ' AND (TRY_CAST(m.listed_date AS DATE) IS NULL OR e.date::DATE>=TRY_CAST(m.listed_date AS DATE))'
        if 'de_listed_date' in columns:
            lifecycle += ' AND (TRY_CAST(m.de_listed_date AS DATE) IS NULL OR e.date::DATE<TRY_CAST(m.de_listed_date AS DATE))'
    def flush():
        if not frames:
            return
        conn.register('acceptance_source_dates', pd.concat(frames, ignore_index=True))
        try:
            missing = conn.execute(f"""
                SELECT e.symbol,COUNT(*),MIN(e.date),MAX(e.date) FROM acceptance_source_dates e
                LEFT JOIN {table} s ON s.date=e.date::DATE {'AND s.symbol=e.symbol' if table == 'stocks' else ''}
                {metadata_join}
                WHERE s.date IS NULL {lifecycle} GROUP BY e.symbol
            """).fetchall()
            gaps.extend({'unit':symbol,'detail':f'源包有 {count} 条行情未入库：{first} 至 {last}'} for symbol,count,first,last in missing)
        finally:
            conn.unregister('acceptance_source_dates')
            frames.clear()
    if source.is_file() and source.suffix.lower() == '.zip':
        files = iter_day_files_from_zip(source)
    elif source.is_dir():
        files = iter_day_files_from_dir(source)
    else:
        raise ValueError(f'源文件不存在或类型无效：{source}')
    for name, data in files:
        if not name.endswith('.day') or (table == 'stocks' and not is_stock_code(name)):
            continue
        symbol = filename_to_ptrade_code(name)
        if table == 'stocks' and not symbols:
            from simtradedata.utils.code_utils import is_etf_code
            if is_etf_code(symbol):
                continue
        if table == 'benchmark' and symbol != BENCHMARK_CONFIG['default_index']:
            continue
        if symbols and symbol not in symbols:
            continue
        if not data:
            continue
        if len(data) % 32:
            raise ValueError(f'{name} 包含不完整日线记录')
        dates = np.frombuffer(data, dtype='<u4').reshape(-1,8)[:,0]
        years, months, days = dates // 10000, dates % 10000 // 100, dates % 100
        dates = dates[(years>=1990) & (years<=2100) & (months>=1) & (months<=12) & (days>=1) & (days<=31)]
        if CN_HISTORY_START_INT is not None:
            dates = dates[dates>=CN_HISTORY_START_INT]
        if not len(dates):
            continue
        found.add(symbol)
        maximum = pd.Timestamp(str(dates.max())).date().isoformat()
        latest = max(latest or maximum, maximum)
        dates = dates[(dates>=int(start.replace('-',''))) & (dates<=int(end.replace('-','')))]
        expected_count += len(dates)
        if not len(dates):
            continue
        frames.append(pd.DataFrame({'symbol':symbol,'date':pd.to_datetime(dates.astype(str),format='%Y%m%d')}))
        if len(frames)>=128:
            flush()
    flush()
    if not found:
        gaps.append({'unit': 'daily', 'detail': '源文件没有可验收的证券'})
    elif not expected_count:
        gaps.append({'unit': 'daily', 'detail': '源文件在请求范围没有可校验的行情'})
    if require_fresh and (latest is None or latest < end):
        gaps.append({'unit': 'daily_freshness', 'detail': f'源包最新日期 {latest}，未达到应有日期 {end}'})
    if require_fresh and latest and latest > end:
        gaps.append({'unit':'daily_freshness','detail':f'源包包含未完成交易日 {latest} 的行情，可验收截止日为 {end}'})
    gaps.extend({'unit': symbol, 'detail': '所选证券不在源文件中'} for symbol in sorted(set(symbols) - found))
    return gaps


def _daily_symbols(conn, market, end):
    from scripts.check_integrity import _stock_universe, _is_cn_symbol
    symbols = _stock_universe(conn, market, end)[0]
    if market == 'cn':
        symbols = sorted(set(symbols) | {row[0] for row in conn.execute('SELECT DISTINCT symbol FROM stocks').fetchall()
                                        if _is_cn_symbol(row[0])})
        from simtradedata.utils.code_utils import is_etf_code
        symbols = [symbol for symbol in symbols if not is_etf_code(symbol)]
    return symbols


def _market_trading_dates(start, end, market):
    import exchange_calendars as xc
    calendar = xc.get_calendar(MARKETS[market]['calendar'], start=pd.Timestamp(start) - pd.Timedelta(days=7),
                               end=pd.Timestamp(end) + pd.Timedelta(days=7))
    return [str(day.date()) for day in calendar.sessions_in_range(start, end)]


def _market_quality_condition(conn, market, benchmark=False):
    if market != 'cn':
        # Yahoo supplies OHLCV, but no observed traded amount.
        bad = ("s.open IS NULL OR s.high IS NULL OR s.low IS NULL OR s.close IS NULL OR s.volume IS NULL "
               "OR NOT isfinite(s.open) OR NOT isfinite(s.high) OR NOT isfinite(s.low) OR NOT isfinite(s.close) "
               "OR s.open<=0 OR s.high<=0 OR s.low<=0 OR s.close<=0 OR s.volume<0 "
               "OR (s.money IS NOT NULL AND (NOT isfinite(s.money) OR s.money<0))")
    else:
        bad = INVALID_DAILY if benchmark else daily_quality_condition(conn)
    return f'({bad}) OR s.high<greatest(s.open,s.close,s.low) OR s.low>least(s.open,s.close,s.high)'


def _daily_gaps(conn, table, market, start, end, symbols, data_dir, database, expected_dates=None):
    from scripts.check_integrity import _stock_universe
    if expected_dates is not None:
        days = expected_dates
    elif market == 'cn':
        if not calendar_covers(data_dir, start, end, db_path=database):
            return [{'unit': 'calendar', 'detail': '交易日历未覆盖验收范围，不能确认历史缺口'}]
        days = trading_dates(conn, start, end)
    else:
        days = _market_trading_dates(start, end, market)
    if not days:
        return []
    if not symbols:
        symbols = _daily_symbols(conn, market, end) if table == 'stocks' else _stock_universe(conn, market, end)[0]
    if not symbols:
        return [{'unit': table, 'detail': '没有可验收的证券池'}]
    if len(symbols) > 128:
        gaps = []
        for offset in range(0, len(symbols), 128):
            gaps.extend(_daily_gaps(conn, table, market, start, end, symbols[offset:offset + 128],
                                    data_dir, database, expected_dates=days))
        return gaps
    tables = {row[0] for row in conn.execute('SHOW TABLES').fetchall()}
    lifecycle = ''
    join = ''
    if 'stock_metadata' in tables:
        columns = {row[0] for row in conn.execute('DESCRIBE stock_metadata').fetchall()}
        join = 'LEFT JOIN stock_metadata m ON m.symbol=w.symbol'
        if 'listed_date' in columns:
            lifecycle += ' AND (TRY_CAST(m.listed_date AS DATE) IS NULL OR t.date>=TRY_CAST(m.listed_date AS DATE))'
        if 'de_listed_date' in columns:
            lifecycle += ' AND (TRY_CAST(m.de_listed_date AS DATE) IS NULL OR t.date<TRY_CAST(m.de_listed_date AS DATE))'
    halt = """AND NOT EXISTS (SELECT 1 FROM stock_status h WHERE h.status_type='HALT'
        AND coalesce(TRY_CAST(h.date AS DATE),try_strptime(h.date,'%Y%m%d')::DATE)=e.date
        AND json_contains(TRY_CAST(h.symbols AS JSON),to_json(e.symbol)))""" if market == 'cn' and 'stock_status' in tables else ''
    rows = conn.execute(f"""WITH wanted AS (SELECT unnest(?::VARCHAR[]) symbol),
        expected AS (SELECT w.symbol,t.date FROM wanted w {join}
        JOIN (SELECT unnest(?::DATE[]) date) t ON TRUE WHERE TRUE {lifecycle})
        SELECT e.symbol,COUNT(*),MIN(e.date),MAX(e.date) FROM expected e
        LEFT JOIN (SELECT symbol,date FROM {table}
                   WHERE symbol IN (SELECT symbol FROM wanted) AND date BETWEEN ? AND ?) s
            ON s.symbol=e.symbol AND s.date=e.date
        WHERE s.symbol IS NULL {halt} GROUP BY e.symbol ORDER BY e.symbol
    """, [symbols, days, start, end]).fetchall()
    unknown = {}
    if join and 'listed_date' in columns:
        bounds = conn.execute(f"""SELECT s.symbol,MIN(s.date) FROM {table} s
            LEFT JOIN stock_metadata m ON m.symbol=s.symbol WHERE TRY_CAST(m.listed_date AS DATE) IS NULL
            AND s.symbol IN (SELECT unnest(?::VARCHAR[])) GROUP BY s.symbol""", [symbols]).fetchall()
        unknown = {symbol:str(first) for symbol,first in bounds if first and str(first)>start}
    unknown_exit = set()
    if join and {'listing_status', 'de_listed_date'} <= columns:
        unknown_exit = {row[0] for row in conn.execute("""SELECT symbol FROM stock_metadata
            WHERE listing_status='0' AND TRY_CAST(de_listed_date AS DATE) IS NULL
            AND symbol IN (SELECT unnest(?::VARCHAR[]))""", [symbols]).fetchall()}
    return [{'unit': symbol, 'detail': '已确认退市，但终止上市日期未核实，无法确认历史覆盖边界'}
            for symbol in sorted(unknown_exit)] + [
            {'unit': symbol, 'detail': (f'上市日期未核实，无法确认从 {start} 开始的历史覆盖；首条本地记录为 {unknown[symbol]}'
                                      if symbol in unknown else f'{table} 缺少 {count} 个应有交易日：{first} 至 {last}')}
            for symbol, count, first, last in rows if symbol not in unknown_exit]


def validate_updates(data_dir, scopes, failed_units=(), db_path=None):
    """Return and persist an acceptance report; never infer success from write counts."""
    data_dir = Path(data_dir)
    report = {'generated_at': datetime.now(timezone.utc).isoformat(), 'status': 'fail',
              'scopes': scopes, 'checks': [], 'failed_units': list(failed_units),
              'effective_scopes': [],
              'source_completeness_verified': False,
              'verification_scope': 'declared update ranges, local records and available source evidence'}
    def check(scope, failures):
        report['checks'].append({'scope': scope, 'status': 'fail' if failures else 'pass', 'unresolved': len(failures)})
        report['failed_units'].extend(failures)
    if not scopes:
        report['failed_units'].append({'unit':'scope', 'detail':'没有声明验收范围'})
    for scope in scopes:
        dataset = scope['dataset']
        market = scope.get('market', 'cn')
        database = Path(db_path) if db_path is not None else data_dir / f'{market}.duckdb'
        try:
            end = scope.get('end_date') or completed_session(market)
            start = scope.get('start_date') or end
            if pd.Timestamp(start) > pd.Timestamp(end):
                raise ValueError('验收日期范围不合法')
            if dataset in {'daily', 'valuation', 'integrity', 'benchmark', 'stock_status'}:
                end = min(end, completed_session(market, end))
            if start > end:
                requested_end = scope.get('end_date') or start
                empty = False
                if market == 'cn' and calendar_covers(data_dir,start,requested_end,db_path=database):
                    with open_database(database, read_only=True) as conn:
                        empty = not trading_dates(conn,start,requested_end)
                if market != 'cn':
                    import exchange_calendars as xc
                    empty = len(xc.get_calendar(MARKETS[market]['calendar']).sessions_in_range(start,requested_end)) == 0
                check(scope, [] if empty else [{'unit':dataset,'detail':'请求范围尚无已结束的交易日，不能确认完整行情'}])
                continue
            report['effective_scopes'].append({**scope,'start_date':start,'end_date':end})
            symbols = scope.get('symbols', [])
            failures = []
            if dataset == 'etf_research':
                from simtradedata.etf_research import pending
                if pending(data_dir, start, end, symbols or None):
                    failures.append({'unit': 'etf_research', 'detail': 'ETF资料仍有未解决项、失效回执或缺失文件'})
            elif dataset == 'convertible_bonds':
                observed = pd.Timestamp(scope['observed_at'])
                expected = scope['expected_rows']
                if observed.tzinfo is None or not isinstance(expected, int) or expected <= 0:
                    raise ValueError('可转债验收需要带时区的观察时间和正数来源记录数')
                with open_database(database, read_only=True) as conn:
                    rows = conn.execute('SELECT * FROM convertible_bonds WHERE observed_at=?', [observed]).fetchdf()
                if len(rows) != expected:
                    failures.append({'unit': 'convertible_bonds', 'detail': '可转债快照入库数量与完整来源不符'})
                if not rows.empty:
                    import hashlib
                    from simtradedata.fetchers.convertible_bonds import CB_COLUMNS, parse_convertible_bonds
                    records = [json.loads(raw) for raw in rows.raw_record]
                    parsed = parse_convertible_bonds(records, observed, json.loads(rows.source_params.iloc[0]))
                    stored = rows[CB_COLUMNS].sort_values('bond_code').reset_index(drop=True)
                    if any(not ((parsed[column] == stored[column]) | (parsed[column].isna() & stored[column].isna())).all()
                           for column in CB_COLUMNS):
                        failures.append({'unit': 'convertible_bonds', 'detail': '可转债字段或来源证据与原始快照不符'})
                    if any(hashlib.sha256(raw.encode()).hexdigest() != digest for raw, digest in zip(rows.raw_record, rows.raw_sha256)):
                        failures.append({'unit': 'convertible_bonds', 'detail': '可转债原始记录哈希不符'})
            elif dataset == 'calendar':
                if not calendar_covers(data_dir, start, end, db_path=database):
                    failures.append({'unit': 'calendar', 'detail': '交易日历未完整覆盖请求范围'})
            elif dataset == 'a_floats':
                units = scope.get('expected_units', {})
                if not units:
                    failures.append({'unit':'a_floats','detail':'没有可验收的财务来源单位'})
                with open_database(database, read_only=True) as conn:
                    for day, selected in units.items():
                        present = dict(conn.execute('SELECT symbol,a_floats FROM fundamentals WHERE date=? AND symbol IN (SELECT unnest(?::VARCHAR[]))', [day,selected]).fetchall())
                        failures.extend({'unit':f'{symbol}/{day}','detail':'a_floats 缺失或无效'} for symbol in selected
                                        if symbol not in present or present[symbol] is None or not np.isfinite(present[symbol]) or present[symbol]<0)
            elif dataset == 'industry':
                from scripts.check_integrity import _stock_universe
                with open_database(database, read_only=True) as conn:
                    selected = symbols or _stock_universe(conn, market, end)[0]
                    present = dict(conn.execute('SELECT symbol,blocks FROM stock_metadata').fetchall())
                    for symbol in selected:
                        blocks = json.loads(present.get(symbol) or '{}')
                        if not isinstance(blocks, dict) or not blocks.get('ZJHHY'):
                            failures.append({'unit':symbol,'detail':'行业分类尚未核实'})
            elif dataset in {'fundamentals', 'pcf'}:
                if dataset == 'fundamentals' and market == 'us':
                    with open_database(database, read_only=True) as conn:
                        selected = symbols or [row[0] for row in conn.execute('SELECT DISTINCT symbol FROM stocks').fetchall()]
                        present = {row[0] for row in conn.execute('SELECT DISTINCT symbol FROM fundamentals WHERE date BETWEEN ? AND ?', [start,end]).fetchall()}
                    failures.extend({'unit': symbol, 'detail': '所选美股没有可验收的财务记录'} for symbol in selected if symbol not in present)
                    if not selected:
                        failures.append({'unit':'fundamentals','detail':'没有可验收的美股证券池'})
                    check(scope, failures)
                    continue
                coverage = inspect_coverage(data_dir, start, end, symbols, include_pcf=dataset == 'pcf',
                                            db_path=database, financial_dir=scope.get('financial_dir'))
                item = next(row for row in coverage['datasets'] if row['key'] == dataset)
                missing = item['missing_dates']
                if dataset == 'fundamentals':
                    if scope.get('financial_source') != 'baostock':
                        allowed = {'current','check_source'} if scope.get('mode') == 'reparse' else {'current'}
                        missing = [row['date'] for row in item['quarter_imports'] if row['status'] not in allowed]
                    else:
                        with open_database(database, read_only=True) as conn:
                            failures.extend(_daily_gaps(conn, 'fundamentals', market, start, end, symbols, data_dir, database, quarter_dates(start,end)))
                if dataset == 'pcf' and not calendar_covers(data_dir, start, end, db_path=database):
                    failures.append({'unit': 'calendar', 'detail': '无法确认PCF应有交易日'})
                failures.extend({'unit': unit, 'detail': f'{dataset} 请求单元尚未通过验收'} for unit in missing)
                failures.extend({'unit': row['file'], 'detail': row['detail']} for row in item.get('invalid_archives', []))
            elif dataset == 'integrity':
                from scripts.check_integrity import check_integrity
                integrity = check_integrity(str(database), market, end, scope.get('export_dir'))
                report['integrity'] = integrity
                failures.extend({'unit': row['name'], 'detail': json.dumps(row, ensure_ascii=False, default=str)}
                                for row in integrity['checks'] if row['status'] != 'pass' and row['severity'] == 'error')
            else:
                tables_by_dataset = {'daily': 'stocks', 'valuation': 'valuation', 'exrights': 'exrights',
                                     'money_flow': 'money_flow', 'lhb': 'lhb', 'margin_trading': 'margin_trading',
                                     'benchmark':'benchmark', 'stock_status':'stock_status', 'index_constituents':'index_constituents', 'metadata':'stock_metadata'}
                if dataset not in tables_by_dataset:
                    raise ValueError(f'没有 {dataset} 的验收规则')
                table = tables_by_dataset[dataset]
                if not database.is_file():
                    raise ValueError('目标数据库不存在')
                with open_database(database, read_only=True) as conn:
                    tables = {row[0] for row in conn.execute('SHOW TABLES').fetchall()}
                    if table not in tables:
                        raise ValueError(f'缺少 {table} 数据表')
                    columns = {row[0] for row in conn.execute(f'DESCRIBE {table}').fetchall()}
                    if dataset == 'metadata':
                        selected = symbols or [row[0] for row in conn.execute('SELECT DISTINCT symbol FROM stocks').fetchall()]
                        present = {row[0] for row in conn.execute('SELECT symbol FROM stock_metadata').fetchall()}
                        failures.extend({'unit':symbol,'detail':'证券元数据缺失'} for symbol in selected if symbol not in present)
                        if not selected:
                            failures.append({'unit':'metadata','detail':'没有可验收的证券池'})
                        check(scope, failures)
                        continue
                    where, params = 's.date BETWEEN ? AND ?', [start, end]
                    if symbols and 'symbol' in columns:
                        where += ' AND s.symbol IN (SELECT unnest(?::VARCHAR[]))'
                        params.append(symbols)
                    if dataset in {'daily', 'valuation'}:
                        if dataset == 'daily':
                            required = {'open','high','low','close','volume','money'}
                            if not required <= columns:
                                raise ValueError('行情缺少必要字段')
                            bad = _market_quality_condition(conn, market)
                            quality_symbols = symbols or _daily_symbols(conn,market,end)
                            count = conn.execute(f'SELECT COUNT(*) FROM stocks s WHERE {where} AND s.symbol IN (SELECT unnest(?::VARCHAR[])) AND ({bad})', [*params,quality_symbols]).fetchone()[0]
                            if count:
                                failures.append({'unit': 'daily_quality', 'detail': f'{count} 条行情字段异常'})
                        if scope.get('mode') == 'repair':
                            check(scope, failures)
                            continue
                        source = scope.get('source_path')
                        if dataset == 'daily' and source:
                            failures.extend(_source_gaps(conn, Path(source), start, end, symbols, scope.get('require_fresh', False)))
                        else:
                            failures.extend(_daily_gaps(conn, table, market, start, end, symbols, data_dir, database))
                    elif dataset == 'benchmark':
                        if not {'open','high','low','close','volume','money'} <= columns:
                            raise ValueError('基准行情缺少必要字段')
                        bad = _market_quality_condition(conn, market, benchmark=True)
                        if conn.execute(f'SELECT COUNT(*) FROM benchmark s WHERE s.date BETWEEN ? AND ? AND ({bad})', [start,end]).fetchone()[0]:
                            failures.append({'unit':'benchmark_quality','detail':'基准行情字段存在异常'})
                        if market == 'cn':
                            if not calendar_covers(data_dir,start,end,db_path=database):
                                raise ValueError('无法核实基准行情的历史交易日')
                            expected = set(trading_dates(conn,start,end))
                        else:
                            expected = set(_market_trading_dates(start,end,market))
                        target = max(expected) if expected else None
                        if target and not conn.execute('SELECT COUNT(*) FROM benchmark WHERE date=?', [target]).fetchone()[0]:
                            failures.append({'unit':'benchmark','detail':f'基准行情缺少应有日期 {target}'})
                        if scope.get('source_path'):
                            failures.extend(_source_gaps(conn,Path(scope['source_path']),start,end,[],table='benchmark'))
                            check(scope,failures)
                            continue
                        present = {str(row[0]) for row in conn.execute('SELECT date FROM benchmark WHERE date BETWEEN ? AND ?', [start,end]).fetchall()}
                        if expected-present:
                            failures.append({'unit':'benchmark_history','detail':f'基准行情缺少 {len(expected-present)} 个历史交易日'})
                    elif dataset == 'stock_status':
                        if market == 'cn':
                            if not calendar_covers(data_dir,start,end,db_path=database):
                                raise ValueError('无法核实状态快照的历史交易日')
                            days = trading_dates(conn,start,end)
                        else:
                            days = _market_trading_dates(start,end,market)
                        if days:
                            target = days[-1]
                            present = {row[0] for row in conn.execute("SELECT status_type FROM stock_status WHERE coalesce(TRY_CAST(date AS DATE),try_strptime(date,'%Y%m%d')::DATE)=?", [target]).fetchall()}
                            failures.extend({'unit':kind,'detail':f'{target} 状态快照缺失'} for kind in ['ST','HALT'] if kind not in present)
                    elif dataset == 'index_constituents':
                        from simtradedata.utils.sampling import CONSTITUENT_INDICES, generate_monthly_end_dates
                        rows = conn.execute("SELECT index_code,coalesce(TRY_CAST(date AS DATE),try_strptime(date,'%Y%m%d')::DATE),symbols FROM index_constituents").fetchall()
                        present = {}
                        for code, day, members in rows:
                            parsed = json.loads(members)
                            if day is None or not isinstance(parsed,list) or not parsed or any(not isinstance(member,str) for member in parsed):
                                failures.append({'unit':f'{code}/{day}','detail':'指数成分股日期或证券清单无效'})
                            else:
                                present[(code,str(day))] = True
                        expected = [(code,day.date().isoformat()) for day in generate_monthly_end_dates(start,end) for code in CONSTITUENT_INDICES]
                        failures.extend({'unit':f'{code}/{day}','detail':'指数月末成分股样本缺失'} for code,day in expected if (code,day) not in present)
                    elif not conn.execute(f'SELECT COUNT(*) FROM {table} s WHERE {where}', params).fetchone()[0] and not scope.get('source_empty'):
                        failures.append({'unit': dataset, 'detail': '请求范围没有记录，且没有来源为空的确认'})
            check(scope, failures)
        except Exception as error:
            check(scope, [{'unit': dataset, 'detail': f'验收失败：{error}'}])
    report['status'] = 'fail' if report['failed_units'] else 'pass'
    directory = data_dir / 'validation_runs'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:8] + '.json')
    report['report_path'] = str(path.resolve())
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    print(f"更新验收{'通过' if report['status'] == 'pass' else '失败'}：{path}", flush=True)
    for failure in report['failed_units'][:20]:
        print(f"  {failure['unit']}: {failure['detail']}", flush=True)
    return report


def require_updates(data_dir, scopes, failed_units=(), db_path=None):
    report = validate_updates(data_dir, scopes, failed_units, db_path)
    if report['status'] != 'pass':
        raise UpdateValidationError(f"更新未通过验收，未解决 {len(report['failed_units'])} 项；报告：{report['report_path']}")
    return report


def main():
    parser = argparse.ArgumentParser(description='更新及发布前的强制验收')
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--market', choices=['cn','us','hk','tw','de'], required=True)
    parser.add_argument('--export-dir')
    parser.add_argument('--last-sync', type=date.fromisoformat)
    args = parser.parse_args()
    scopes = [{'dataset':'integrity', 'market':args.market, 'export_dir':args.export_dir}]
    if args.last_sync is not None:
        end = completed_session(args.market)
        if args.last_sync.isoformat() >= end:
            parser.error('--last-sync must precede the completed session')
        start = (args.last_sync + timedelta(days=1)).isoformat()
        datasets = ['daily', 'valuation', 'benchmark', 'stock_status'] if args.market == 'cn' else ['daily', 'benchmark']
        scopes.extend({'dataset':dataset, 'market':args.market, 'start_date':start, 'end_date':end}
                      for dataset in datasets)
        if args.market == 'cn':
            from simtradedata.writers.duckdb_writer import cn_stock_filter_sql
            with open_database(args.data_dir / 'cn.duckdb', read_only=True) as conn:
                symbols = [row[0] for row in conn.execute(f'''SELECT symbol FROM
                    (SELECT symbol FROM stock_metadata UNION SELECT symbol FROM stocks) universe
                    WHERE {cn_stock_filter_sql('universe.symbol')} ORDER BY symbol''').fetchall()]
            if not symbols:
                parser.error('CN delta has no stock symbols to validate')
            for scope in scopes:
                if scope['dataset'] in {'daily', 'valuation'}:
                    scope['symbols'] = symbols
    elif args.market == 'cn':
        scopes.append({'dataset':'daily', 'start_date':'2015-01-01'})
        if (args.data_dir / 'etf_research/manifest.json').exists():
            scopes.append({'dataset':'etf_research', 'start_date':'2013-01-01'})
    try:
        require_updates(args.data_dir, scopes)
    except UpdateValidationError:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
