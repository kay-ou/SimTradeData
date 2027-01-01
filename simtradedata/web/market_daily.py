"""Plan, inspect and run regional daily updates using the existing updater."""

import json
from pathlib import Path

import pandas as pd

from simtradedata.config.local_settings import settings_path
from simtradedata.market_update import (
    catalogue_current,
    completed_session,
    expected_securities,
    market_sessions,
    missing_daily_dates,
    session_on_or_before,
)
from simtradedata.source_policy import open_database


def _extension_coverage(data_dir, market, start, end, symbols):
    row = {'key': 'daily', 'name': '扩展K线行情', 'data_category': 'extension', 'records': 0,
           'securities': 0, 'first_date': None, 'last_date': None, 'missing_dates': None,
           'null_fields': [], 'absent_fields': [], 'coverage_verified': False}
    for path in (Path(data_dir) / 'extensions' / market).glob('*/1d/bars.parquet'):
        if symbols and path.parent.parent.name not in symbols:
            continue
        try:
            dates = pd.read_parquet(path, columns=['date']).date
            dates = dates[(dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))]
        except (OSError, ValueError):
            row['null_fields'].append({'field': path.parent.parent.name, 'missing': 1})
            continue
        if dates.empty:
            continue
        first, last = dates.min().date().isoformat(), dates.max().date().isoformat()
        row['records'] += len(dates)
        row['securities'] += 1
        row['first_date'] = min(row['first_date'] or first, first)
        row['last_date'] = max(row['last_date'] or last, last)
    return row


def coverage(data_dir, market, start, end, symbols=()):
    end = str(session_on_or_before(market, min(end, str(completed_session(market)))))
    if start > end:
        return {"market": market, "start_date": start, "end_date": end,
                "datasets": [], "calendar_available": True, "work_pending": False}
    database = Path(data_dir) / f"{market}.duckdb"
    cache = settings_path().parent / "market-downloads" / market / "catalogue.json"
    stored = json.loads(cache.read_text(encoding="utf-8")) if cache.is_file() else {}
    row = {"key": "legacy_daily", "name": "海外旧数据库（研究核验）", "records": 0, "securities": 0,
           "first_date": None, "last_date": None, "missing_dates": [], "null_fields": [], "absent_fields": []}
    expected = {str(day.date()) for day in market_sessions(market, start, end)}
    row["expected_dates"] = len(expected)
    pending = True
    if database.is_file():
        with open_database(database) as connection:
            condition = "date BETWEEN ? AND ?"
            parameters = [start, end]
            if symbols:
                condition += " AND symbol IN (SELECT unnest(?::VARCHAR[]))"
                parameters.append(list(symbols))
            count, securities, first, last = connection.execute(
                f"SELECT count(*),count(distinct symbol),min(date),max(date) FROM stocks WHERE {condition}", parameters
            ).fetchone()
            intended = expected_securities(connection, market, start, end,
                                           symbols=list(symbols) if symbols else None,
                                           catalogue_rows=stored.get("securities", []))
            gaps = missing_daily_dates(connection, market, start, end, securities=intended)
            row.update(records=count, securities=securities, first_date=str(first) if first else None,
                       last_date=str(last) if last else None, missing_dates=sorted({str(day) for day in gaps.values()}))
            pending = bool(gaps) or (not symbols and not catalogue_current(stored))
            invalid = connection.execute(f"""SELECT count(*) FROM stocks WHERE {condition} AND (
                open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL OR volume IS NULL
                OR NOT isfinite(open) OR NOT isfinite(high) OR NOT isfinite(low) OR NOT isfinite(close)
                OR NOT isfinite(volume) OR least(open,high,low,close)<=0 OR volume<0
                OR high<greatest(open,close,low) OR low>least(open,close,high))""", parameters).fetchone()[0]
            row["null_fields"] = [{"field": "OHLCV", "missing": invalid}] if invalid else []
            pending = pending or bool(invalid)
    else:
        row["missing_dates"] = sorted(expected)
    extension = _extension_coverage(data_dir, market, start, end, symbols)
    return {"market": market, "start_date": start, "end_date": end,
            "datasets": [extension] + ([row] if database.is_file() else []),
            "calendar_available": True, "work_pending": True, "data_category": "extension"}


def plan(data_dir, request):
    if not request['symbols']:
        raise ValueError('海外扩展下载需要明确指定证券代码')
    end = str(session_on_or_before(request["market"], min(request["end_date"], str(completed_session(request["market"])))))
    pending = request['start_date'] <= end
    row = _extension_coverage(data_dir, request['market'], request['start_date'], end, request['symbols'])
    return {"request": request, "before": {"datasets": [row]}, "work_pending": pending,
            "daily_work_pending": pending, "status": "ready" if pending else "up_to_date",
            "units": request['symbols'], "unit_count": len(request['symbols']),
            "existing_records": row['records'], "cached_files": sum((Path(data_dir) / 'extensions' / request['market'] /
                symbol / '1d' / 'manifest.json').is_file() for symbol in request['symbols']),
            "data_category": "extension", "scope": "只刷新所选标的的独立K线扩展包，不写入默认股票数据库。",
            "note": "刷新按日期合并并保留已有历史；不以文件存在证明历史完整。",
            "update_summary": {"pending_units": len(request['symbols']) if pending else 0, "quality_issues": 0}}


def run(data_dir, request, emit):
    from simtradedata.extensions import download_foreign
    if not request['symbols']:
        raise ValueError('海外扩展下载需要明确指定证券代码')
    end = str(session_on_or_before(request['market'], min(request['end_date'], str(completed_session(request['market'])))))
    packages, failures = [], []
    for index, symbol in enumerate(request['symbols'], 1):
        emit(stage='download', message=f'正在下载扩展标的 {symbol}', completed=index-1, total=len(request['symbols']))
        try:
            packages.append(download_foreign(symbol, request['market'], request['start_date'], end,
                                             Path(data_dir) / 'extensions' / request['market']))
        except Exception as error:
            failures.append({'unit': symbol, 'detail': str(error)})
        emit(stage='write', message=f'扩展标的 {symbol} 处理完成', completed=index, total=len(request['symbols']))
    return {"written": sum(package['manifest']['rows'] for package in packages), "failed_units": failures,
            "validation": {"status": "fail" if failures else "pass", "failed_units": failures},
            "completed_securities": len(packages), "end_date": end,
            "data_category": "extension", "packages": packages, "coverage_verified": False}
