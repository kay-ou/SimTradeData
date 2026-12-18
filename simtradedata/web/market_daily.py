"""Plan, inspect and run regional daily updates using the existing updater."""

import json
from pathlib import Path

from simtradedata.config.local_settings import settings_path
from simtradedata.market_update import (
    catalogue_current,
    completed_session,
    expected_securities,
    market_sessions,
    missing_daily_dates,
    session_on_or_before,
    update_market,
)
from simtradedata.source_policy import open_database


def coverage(data_dir, market, start, end, symbols=()):
    end = str(session_on_or_before(market, min(end, str(completed_session(market)))))
    if start > end:
        return {"market": market, "start_date": start, "end_date": end,
                "datasets": [], "calendar_available": True, "work_pending": False}
    database = Path(data_dir) / f"{market}.duckdb"
    cache = settings_path().parent / "market-downloads" / market / "catalogue.json"
    stored = json.loads(cache.read_text(encoding="utf-8")) if cache.is_file() else {}
    row = {"key": "daily", "name": "股票与ETF行情", "records": 0, "securities": 0,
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
    return {"market": market, "start_date": start, "end_date": end, "datasets": [row],
            "calendar_available": True, "work_pending": pending}


def plan(data_dir, request):
    end = str(session_on_or_before(request["market"], min(request["end_date"], str(completed_session(request["market"])))))
    before = coverage(data_dir, request["market"], request["start_date"], end, request["symbols"]) if request["start_date"] <= end else {
        "datasets": [], "work_pending": False}
    pending = before["work_pending"]
    return {"request": request, "before": before, "work_pending": pending, "daily_work_pending": pending,
            "status": "ready" if pending else "up_to_date", "units": [request["market"]], "unit_count": 1,
            "existing_records": sum(row["records"] for row in before["datasets"]), "cached_files": 0,
            "update_summary": {"pending_units": 1 if pending else 0, "quality_issues": sum(
                field["missing"] for row in before["datasets"] for field in row["null_fields"])}}


def run(data_dir, request, emit):
    state = {"total": 1}

    def progress(event):
        state["total"] = event.get("securities", state["total"])
        emit(stage="download" if event.get("stage") == "daily" else "write",
             message="正在更新股票与ETF日线", completed=event.get("completed", 0), total=state["total"])

    report = update_market(request["market"], data_dir, settings_path().parent / "market-downloads",
                           request["start_date"], end_date=request["end_date"],
                           symbols=request["symbols"] or None, progress_callback=progress)
    failures = [{"unit": symbol, "detail": detail} for symbol, detail in report["failed"].items()]
    expected_end = str(session_on_or_before(request["market"], min(request["end_date"], str(completed_session(request["market"])))))
    if report["end"] < expected_end:
        failures.append({"unit": "daily_freshness", "detail": f"来源日线仅公布至 {report['end']}，尚未达到 {expected_end}"})
    after = coverage(data_dir, request["market"], request["start_date"], report["end"], request["symbols"]) if request["start_date"] <= report["end"] else {"datasets": []}
    if any(field["missing"] for row in after["datasets"] for field in row["null_fields"]):
        failures.append({"unit": "daily_quality", "detail": "已有行情仍有异常字段"})
    if any(row["missing_dates"] for row in after["datasets"]):
        failures.append({"unit": "daily_history", "detail": "所选范围仍有缺失交易日"})
    return {"written": report["run_written_rows"], "failed_units": failures,
            "validation": {"status": "fail" if failures else "pass", "failed_units": failures},
            "completed_securities": len(report["completed"]), "end_date": report["end"]}
