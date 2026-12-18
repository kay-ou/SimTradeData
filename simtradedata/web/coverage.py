"""Read-only coverage inspection; never creates or migrates a database."""

from datetime import date
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from simtradedata.config.mootdx_finvalue_map import FULL_FUNDAMENTAL_FIELDS
from simtradedata.web.daily_categories import DAILY_CATEGORIES, ETF_SYMBOL_PATTERN, STOCK_SYMBOL_PATTERN, NON_TRADING_ETF_CODES
from simtradedata.utils.ttm_calculator import get_quarters_in_range
from simtradedata.source_policy import open_database

CORE_FIELDS = ["basic_eps", "total_assets", "good_will", "administration_expense", "total_operating_revenue", "diluted_eps"]


def quarter_dates(start, end):
    return [date(year, quarter * 3, [31, 30, 30, 31][quarter - 1]).isoformat()
            for year, quarter in get_quarters_in_range(start, end)]


def trading_dates(conn, start, end):
    tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
    if "exchange_calendar" in tables:
        source = "SELECT date FROM exchange_calendar WHERE is_trading_day IS TRUE"
        if "trade_days" in tables:
            source += """ UNION SELECT t.date FROM trade_days t WHERE NOT EXISTS (
                SELECT 1 FROM exchange_calendar c WHERE c.date=t.date AND c.is_trading_day IS NOT NULL)"""
    elif "trade_days" in tables:
        source = "SELECT date FROM trade_days"
    else:
        return []
    return [str(row[0]) for row in conn.execute(
        f"SELECT date FROM ({source}) WHERE date BETWEEN ? AND ? ORDER BY date", [start, end],
    ).fetchall()]


def inspect_coverage(data_dir: Path, start: str, end: str, symbols=None, include_pcf=True, *, db_path=None, financial_dir=None):
    symbols = symbols or []
    result = {"start_date": start, "end_date": end, "symbols": symbols, "busy": False,
              "datasets": [], "calendar_available": False}
    db_path = Path(db_path) if db_path is not None else data_dir / "cn.duckdb"
    if financial_dir is None:
        financial_dir = db_path.resolve().parent / "mootdx_financial"
    result["database"] = str(db_path)
    tables = set()
    expected = []
    conn = None
    try:
        if db_path.exists():
            conn = open_database(db_path, read_only=True)
            tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
            expected = trading_dates(conn, start, end)
            result["calendar_available"] = bool(expected)
        for key, table, label in [("daily", "stocks", "日线行情"), ("fundamentals", "fundamentals", "季度财务")]:
            item = {"key": key, "name": label, "kind": "historical", "records": 0, "securities": 0,
                    "first_date": None, "last_date": None, "dates": [], "missing_dates": [], "null_fields": []}
            if conn and table in tables:
                where = "date BETWEEN ? AND ?"
                params = [start, end]
                if symbols:
                    where += " AND symbol IN (" + ",".join("?" for _ in symbols) + ")"
                    params.extend(symbols)
                counts = conn.execute(
                    f"SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(date), MAX(date) FROM {table} WHERE {where}", params,
                ).fetchone()
                item.update(records=counts[0], securities=counts[1],
                            first_date=str(counts[2]) if counts[2] else None,
                            last_date=str(counts[3]) if counts[3] else None)
                item["dates"] = [str(row[0]) for row in conn.execute(
                    f"SELECT DISTINCT date FROM {table} WHERE {where} ORDER BY date", params,
                ).fetchall()]
                columns = {row[0] for row in conn.execute(f"DESCRIBE {table}").fetchall()}
                fields = CORE_FIELDS if key == "fundamentals" else ["open", "high", "low", "close", "volume", "money"]
                present = [field for field in fields if field in columns]
                if present:
                    counts = conn.execute("SELECT " + ",".join(
                        f"COUNT(*) FILTER (WHERE {field} IS NULL OR NOT isfinite({field}))" for field in present
                    ) + f" FROM {table} WHERE {where}", params).fetchone()
                    item["null_fields"] = [{"field": field, "missing": count} for field, count in zip(present, counts)]
                item["absent_fields"] = [field for field in fields if field not in columns]
                if key == "fundamentals":
                    item["mapped_columns"] = len(set(FULL_FUNDAMENTAL_FIELDS) & columns)
                    item["supported_columns"] = len(set(FULL_FUNDAMENTAL_FIELDS))
                    mapped = sorted(set(FULL_FUNDAMENTAL_FIELDS) & columns)
                    counts = conn.execute("SELECT " + ",".join(
                        f"COUNT(*) FILTER (WHERE {field} IS NULL OR NOT isfinite({field}))" for field in mapped
                    ) + f" FROM {table} WHERE {where}", params).fetchone() if mapped else []
                    item["mapped_null_fields"] = [{"field": field, "missing": count} for field, count in zip(mapped, counts)]
                    item["missing_mapped_columns"] = sorted(set(FULL_FUNDAMENTAL_FIELDS) - columns)
                    if "publ_date" in columns:
                        publication = "coalesce(TRY_CAST(publ_date AS DATE), try_strptime(publ_date,'%Y%m%d')::DATE)"
                        unknown, before_end = conn.execute(
                            f"SELECT COUNT(*) FILTER (WHERE {publication} IS NULL), COUNT(*) FILTER (WHERE {publication}<date) FROM fundamentals WHERE {where}", params,
                        ).fetchone()
                        item.update(publication_unknown=unknown, publication_before_period_end=before_end)
                    else:
                        item.update(publication_unknown=item["records"], publication_before_period_end=0)
            candidates = quarter_dates(start, end) if key == "fundamentals" else expected
            if key == "fundamentals":
                item["quarter_imports"] = financial_imports(conn, tables, data_dir, candidates, financial_dir)
                # The quarterly vendor snapshot can contain later revisions even
                # when it includes a valid original publication date.
                item["point_in_time_verified"] = False
            item["expected_dates"] = len(candidates)
            item["missing_dates"] = sorted(set(candidates) - set(item["dates"]))
            if key == 'daily':
                item['categories'] = daily_categories(conn if 'stocks' in tables else None,
                                                     where if 'stocks' in tables else '',
                                                     params if 'stocks' in tables else [], expected)
            result["datasets"].append(item)
        result["historical_metadata"] = {"complete_universe_verified": False, "versions": []}
        if conn and "metadata_versions" in tables:
            result["historical_metadata"]["versions"] = [
                {"kind": kind, "records": count, "keys": keys,
                 "first_observed_at": first.isoformat(), "last_observed_at": last.isoformat()}
                for kind, count, keys, first, last in conn.execute("""
                    SELECT kind,COUNT(*),COUNT(DISTINCT record_key),MIN(observed_at),MAX(observed_at)
                    FROM metadata_versions GROUP BY kind ORDER BY kind
                """).fetchall()]
    finally:
        if conn:
            conn.close()

    result['calendar_dates'] = expected
    if not include_pcf:
        return result

    item = {"key": "pcf", "name": "ETF 历史 PCF", "kind": "historical", "records": 0,
            "securities": 0, "first_date": None, "last_date": None, "dates": [], "missing_dates": [],
            "null_fields": [], "archives": [], "invalid_archives": []}
    pcf_dir = data_dir / "etf_pcf"
    dates = set()
    securities = set()
    for path in sorted(pcf_dir.glob("*/*.parquet")):
        if symbols and path.parent.name not in symbols:
            continue
        if not start <= path.stem <= end:
            continue
        try:
            data = read_pcf_archive(path, path.parent.name, path.stem)
            dates.add(path.stem)
            securities.add(path.parent.name)
            item["records"] += len(data)
            item["archives"].append({"symbol": path.parent.name, "date": path.stem, "rows": len(data)})
        except Exception as error:
            item["invalid_archives"].append({"file": path.name, "symbol": path.parent.name, "detail": str(error)})
    item.update(securities=len(securities), dates=sorted(dates),
                first_date=min(dates) if dates else None, last_date=max(dates) if dates else None)
    # Count ETF/date pairs, not just dates with at least one archived ETF.
    targets = [symbol for symbol in symbols if symbol.startswith(("15", "5"))] if symbols else sorted(securities)
    archived = {(row["symbol"], row["date"]) for row in item["archives"]}
    item["missing_dates"] = [f"{symbol} · {day}" for symbol in targets for day in expected if (symbol, day) not in archived]
    item["expected_dates"] = len(targets) * len(expected)
    result["datasets"].append(item)
    result["calendar_dates"] = expected
    return result


def financial_imports(conn, tables, data_dir, days, financial_dir=None):
    from simtradedata.web.cache_state import file_signature, financial_signature, financial_source_due

    mapping = financial_signature()
    checks = {(year, quarter): checked for year, quarter, checked in conn.execute(
        "SELECT year,quarter,checked_at FROM fundamentals_source_checks").fetchall()} if conn and "fundamentals_source_checks" in tables else {}
    receipts = {}
    if conn and "fundamentals_progress" in tables:
        columns = {row[0] for row in conn.execute("DESCRIBE fundamentals_progress").fetchall()}
        if {"year", "quarter", "stock_count", "file_hash"} <= columns:
            receipts = {(year, quarter): (count, signature or "") for year, quarter, count, signature in
                        conn.execute("SELECT year,quarter,stock_count,file_hash FROM fundamentals_progress").fetchall()}
    counts = {str(day): count for day, count in conn.execute("SELECT date,COUNT(*) FROM fundamentals GROUP BY date").fetchall()} if conn and "fundamentals" in tables else {}
    result = []
    for day in days:
        directory = Path(financial_dir) if financial_dir is not None else data_dir / "mootdx_financial"
        cache = directory / f"gpcw{day.replace('-', '')}.zip"
        count, recorded = receipts.get((int(day[:4]), int(day[5:7]) // 3), (0, ""))
        signature = "local:" + file_signature(cache) + mapping if cache.is_file() else None
        matching = recorded == signature if signature else recorded.startswith("local:") and recorded.endswith(mapping)
        complete = count > 0 and counts.get(day, 0) >= count
        due = financial_source_due(day, checks.get((int(day[:4]), int(day[5:7]) // 3)))
        result.append({"date": day, "records": counts.get(day, 0), "expected_records": count,
                       "cached": cache.is_file(), "mapping_current": matching, "revision_check_due": due,
                       "status": "check_source" if matching and complete and due else "current" if matching and complete else "reparse" if cache.is_file() else "download"})
    return result


def daily_categories(conn, where, params, expected):
    result = []
    columns = {row[0] for row in conn.execute('DESCRIBE stocks').fetchall()} if conn is not None else set()
    if conn is not None:
        groups = conn.execute("""SELECT CASE
            WHEN regexp_full_match(symbol, ?) AND symbol NOT IN (SELECT unnest(?::VARCHAR[])) THEN 'etf_daily'
            WHEN regexp_full_match(symbol, ?) THEN 'stock_daily' ELSE 'other_daily' END AS category,
            COUNT(*),COUNT(DISTINCT symbol),MIN(date),MAX(date),list(DISTINCT date ORDER BY date),
            """ + ','.join(f'COUNT(*) FILTER (WHERE {field} IS NULL OR NOT isfinite({field}))' if field in columns else '0'
                           for field in ['open','high','low','close','volume','money']) +
            ' FROM stocks WHERE ' + where + ' GROUP BY category',
            [ETF_SYMBOL_PATTERN, list(NON_TRADING_ETF_CODES), STOCK_SYMBOL_PATTERN, *params]).fetchall()
        groups = {row[0]: row for row in groups}
    else:
        groups = {}
    for key, name in DAILY_CATEGORIES:
        row = groups.get(key)
        dates = [str(day) for day in row[5]] if row else []
        result.append({'key':key, 'name':name, 'kind':'historical', 'records':row[1] if row else 0,
                       'securities':row[2] if row else 0, 'first_date':str(row[3]) if row else None,
                       'last_date':str(row[4]) if row else None, 'dates':dates,
                       'expected_dates':len(expected), 'missing_dates':sorted(set(expected)-set(dates)),
                       'null_fields':[{'field':field,'missing':count} for field,count in
                                      zip(['open','high','low','close','volume','money'], row[6:] if row else [0]*6)],
                       'absent_fields':[field for field in ['open','high','low','close','volume','money'] if field not in columns]})
    return result


def read_pcf_archive(path, symbol, day):
    frame = pd.read_parquet(path)
    required = {"date", "etf_code", "code", "market_code", "code_num", "report_unit", "nav_percu", "nav_pre"}
    if frame.empty or not required <= set(frame.columns):
        raise ValueError("PCF 归档缺少必要字段")
    if set(frame["date"]) != {day} or set(frame["etf_code"]) != {symbol}:
        raise ValueError("归档日期或基金代码不匹配")
    numeric = frame[["code_num", "report_unit", "nav_percu", "nav_pre"]].apply(pd.to_numeric, errors="coerce")
    if not np.isfinite(numeric).all().all():
        raise ValueError("PCF 归档包含缺失值或非有限数值")
    if frame.duplicated(["code", "market_code"]).any() or frame["code_num"].isna().any() or (frame["code_num"] < 0).any():
        raise ValueError("PCF 归档存在重复证券或无效数量")
    if frame[["report_unit", "nav_percu", "nav_pre"]].isna().any().any() or (frame[["report_unit", "nav_percu", "nav_pre"]] <= 0).any().any():
        raise ValueError("PCF 归档缺少有效申赎单位或净值")
    return frame


def main(argv=None):
    """Print coverage and pending quarter repairs without opening a writer."""
    import argparse
    import json
    import re

    parser = argparse.ArgumentParser(description="Read-only local data coverage and historical evidence")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--download-dir", default=None, help="Financial ZIP cache directory")
    parser.add_argument("--start-date", required=True)
    parser.add_argument("--end-date", required=True)
    parser.add_argument("--symbols", nargs="*", default=[])
    args = parser.parse_args(argv)
    try:
        first, last = date.fromisoformat(args.start_date), date.fromisoformat(args.end_date)
        if first.isoformat() != args.start_date or last.isoformat() != args.end_date or first > last or last > date.today():
            raise ValueError("Invalid date range")
        if any(not re.fullmatch(r"\d{6}\.(SS|SZ|BJ)", symbol) for symbol in args.symbols):
            raise ValueError("Invalid security code")
    except ValueError as error:
        parser.error(str(error))
    result = inspect_coverage(Path(args.data_dir), args.start_date, args.end_date, args.symbols,
                              db_path=args.db_path, financial_dir=args.download_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
