import json
import time
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest
import hashlib
from datetime import datetime, timezone

from simtradedata.web.coverage import inspect_coverage
from simtradedata.web.jobs import JobManager
from simtradedata.web.plans import build_plan, validate_request
from simtradedata.writers.duckdb_writer import DuckDBWriter


@pytest.fixture(autouse=True)
def offline_etf_directory(monkeypatch):
    from simtradedata.web import recommendations, plans
    class FixtureDate(date):
        @classmethod
        def today(cls): return cls(2026, 11, 22)
    monkeypatch.setattr(recommendations, 'date', FixtureDate)
    monkeypatch.setattr(plans, 'date', FixtureDate)
    monkeypatch.setattr('simtradedata.web.etf_catalogue.load_etfs', lambda: ([], []))
    monkeypatch.setattr('simtradedata.web.etf_history.fetch_etf_daily_tencent', lambda *args: pd.DataFrame())
    monkeypatch.setattr('simtradedata.web.etf_history.fetch_etf_daily_fallback', lambda *args: pd.DataFrame())


def request(**kwargs):
    return {"dataset": "daily", "mode": "incremental", "start_date": "2026-11-18",
            "end_date": "2026-11-20", "symbols": [], **kwargs}


def record_fixture_source_checks(directory):
    with DuckDBWriter(str(directory / "cn.duckdb")) as writer:
        for file in (directory / "mootdx_financial").glob("gpcw*.zip"):
            day = file.stem[4:]
            writer.conn.execute("INSERT OR REPLACE INTO fundamentals_source_checks VALUES (?,?,?,?)",
                                [int(day[:4]), int(day[4:6]) // 3, datetime.now(timezone.utc), hashlib.sha256(file.read_bytes()).hexdigest()])


def seed_current_financials(directory):
    from simtradedata.web.coverage import quarter_dates
    from simtradedata.web.cache_state import file_signature, financial_signature
    cache = directory / "mootdx_financial"
    cache.mkdir(exist_ok=True)
    with DuckDBWriter(str(directory / "cn.duckdb")) as writer:
        for day in quarter_dates("2015-01-01", "2026-11-20"):
            file = cache / f"gpcw{day.replace('-', '')}.zip"
            file.write_bytes(b"verified source fixture")
            writer.conn.execute("INSERT OR REPLACE INTO fundamentals(symbol,date,total_assets) VALUES ('600000.SS',?,100)", [day])
            writer.mark_fundamental_quarter_completed(int(day[:4]), int(day[5:7]) // 3, 1, filename=file.name,
                                                     file_hash="local:" + file_signature(file) + financial_signature())
    record_fixture_source_checks(directory)


@pytest.mark.parametrize("change", [
    {"command": "echo bad"}, {"dataset": "shell"}, {"mode": "delete"},
    {"start_date": "bad"}, {"end_date": "2026-11-17"}, {"end_date": "2099-01-01"},
    {"symbols": ["../../file"]}, {"symbols": "600000.SS"},
    {"dataset": "pcf", "symbols": []}, {"dataset": "pcf", "symbols": ["510300.SS"]},
    {"dataset": "pcf", "symbols": ["159919.SZ"], "mode": "reparse"},
    {"dataset": "fundamentals", "symbols": ["600000.SS"]},
])
def test_update_request_rejects_unsafe_or_unsupported_intents(change):
    with pytest.raises(ValueError):
        validate_request(request(**change))


def test_empty_coverage_does_not_create_database(tmp_path):
    result = inspect_coverage(tmp_path, "2026-11-18", "2026-11-20")
    assert all(row["records"] == 0 for row in result["datasets"])
    assert not (tmp_path / "cn.duckdb").exists()
    assert not result["calendar_available"]


def test_coverage_cli_uses_selected_database_without_migrating_it(tmp_path, capsys):
    import duckdb
    from simtradedata.web.coverage import main

    database = tmp_path / "legacy.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute("CREATE TABLE fundamentals(symbol VARCHAR,date DATE,total_assets DOUBLE)")
        conn.execute("INSERT INTO fundamentals VALUES ('600519.SS','2026-09-30',100)")
    before = database.read_bytes()
    assert main(["--data-dir", str(tmp_path), "--db-path", str(database),
                 "--start-date", "2026-07-01", "--end-date", "2026-09-30"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["database"] == str(database)
    financial = result["datasets"][1]
    assert financial["publication_unknown"] == 1
    assert "trading_assets" in financial["missing_mapped_columns"]
    assert database.read_bytes() == before
    assert not (tmp_path / "cn.duckdb").exists()


@pytest.mark.parametrize('override', [False, True])
def test_coverage_uses_selected_database_cache_and_preserves_override(tmp_path, capsys, override):
    from simtradedata.web.coverage import main
    data_dir = tmp_path / 'default'
    database = tmp_path / 'selected' / 'cn.duckdb'
    cache = tmp_path / 'override' if override else database.parent / 'mootdx_financial'
    cache.mkdir(parents=True)
    (cache / 'gpcw20260930.zip').write_bytes(b'available cached quarter')
    with DuckDBWriter(str(database)) as writer:
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,total_assets) VALUES ('600000.SS','2026-09-30',100)")
        writer.mark_fundamental_quarter_completed(2026, 3, 1)
    before = database.read_bytes()
    args = ['--data-dir', str(data_dir), '--db-path', str(database),
            '--start-date', '2026-07-01', '--end-date', '2026-09-30']
    if override:
        args.extend(['--download-dir', str(cache)])
    assert main(args) == 0
    financial = json.loads(capsys.readouterr().out)['datasets'][1]
    assert financial['quarter_imports'][0]['status'] == 'reparse'
    assert financial['quarter_imports'][0]['cached'] is True
    assert database.read_bytes() == before
    assert not (data_dir / 'cn.duckdb').exists()


def test_coverage_counts_real_gaps_and_missing_values(tmp_path):
    writer = DuckDBWriter(str(tmp_path / "cn.duckdb"))
    writer.conn.execute("INSERT INTO trade_days VALUES ('2026-11-18'), ('2026-11-19'), ('2026-11-20')")
    writer.conn.execute("INSERT INTO stocks(symbol, date, open, close) VALUES ('600000.SS', '2026-11-19', 10, 11)")
    writer.close()
    result = inspect_coverage(tmp_path, "2026-11-18", "2026-11-20")
    daily = result["datasets"][0]
    assert daily["records"] == 1 and daily["securities"] == 1
    assert daily["missing_dates"] == ["2026-11-18", "2026-11-20"]
    assert {row["field"] for row in daily["null_fields"] if row["missing"] == 1} == {"high", "low", "volume", "money"}


def test_reparse_requires_existing_cache_and_pcf_requires_calendar(tmp_path):
    with pytest.raises(ValueError, match="缓存"):
        build_plan(tmp_path, request(mode="reparse"))
    with pytest.raises(ValueError, match="交易日历"):
        build_plan(tmp_path, request(dataset="pcf", symbols=["159919.SZ"]))


def test_quarter_plan_and_exact_cache_names(tmp_path):
    plan = build_plan(tmp_path, request(dataset="fundamentals", start_date="2026-01-01"))
    assert plan["units"] == ["2026-03-31", "2026-06-30", "2026-09-30"]
    assert plan["unit_count"] == 3
    with pytest.raises(ValueError, match="季度缓存"):
        build_plan(tmp_path, request(dataset="fundamentals", mode="reparse", start_date="2026-01-01"))


def test_dated_pcf_coverage_does_not_count_mislabeled_archive(tmp_path):
    folder = tmp_path / "etf_pcf" / "159919.SZ"
    folder.mkdir(parents=True)
    pd.DataFrame({"date": ["2026-11-19"], "etf_code": ["159919.SZ"]}).to_parquet(folder / "2026-11-20.parquet")
    item = inspect_coverage(tmp_path, "2026-11-18", "2026-11-20")["datasets"][2]
    assert item["records"] == 0
    assert len(item["invalid_archives"]) == 1


def test_real_cached_job_preserves_other_dates_and_rejects_reused_preview(tmp_path):
    from tests.ui_server import seed

    seed(tmp_path)
    pcf_path = tmp_path / "etf_pcf" / "159919.SZ" / "2026-11-20.parquet"
    pcf_before = pcf_path.read_bytes()
    manager = JobManager(tmp_path)
    preview = manager.preview(request(mode="reparse", symbols=["600000.SS"]))
    assert preview["existing_records"] == 1
    job = manager.start(preview["plan_id"])
    deadline = time.monotonic() + 30
    while manager.active and time.monotonic() < deadline:
        time.sleep(.05)
    finished = manager.list_jobs()[0]
    assert finished["status"] == "completed", finished["logs"]
    assert finished["result"]["written"] == 3
    assert finished["before"][0]["records"] == 1
    assert finished["after"][0]["records"] == 3
    assert pcf_path.read_bytes() == pcf_before
    import duckdb
    with duckdb.connect(str(tmp_path / "cn.duckdb"), read_only=True) as conn:
        assert conn.execute("SELECT close FROM stocks WHERE date='2026-11-17'").fetchone() == (5.5,)
        assert conn.execute("SELECT COUNT(*) FROM stocks WHERE date='2026-11-21'").fetchone() == (0,)
    assert inspect_coverage(tmp_path, "2026-11-18", "2026-11-20")["datasets"][2]["records"] == 301
    assert job["id"] == finished["id"]
    with pytest.raises(ValueError, match="预览"):
        manager.start(preview["plan_id"])
    assert not (tmp_path / "ui-jobs" / "history.json").exists()


def test_only_one_task_and_cancellation_targets_owned_process(tmp_path, monkeypatch):
    import simtradedata.web.jobs as jobs

    manager = JobManager(tmp_path)
    manager.active = "owned"
    manager.jobs = [{"id": "owned", "status": "running"}]
    manager.process = Mock(pid=1234)
    manager.process.poll.return_value = None
    killed = []
    if jobs.os.name != "nt":
        monkeypatch.setattr(jobs.os, "killpg", lambda *args: killed.append(args))
    with pytest.raises(RuntimeError):
        manager.preview(request())
    with pytest.raises(ValueError):
        manager.cancel("unrelated")
    manager.cancel("owned")
    assert manager.jobs[0]["status"] == "cancelling"
    if jobs.os.name != "nt":
        assert killed[0][0] == 1234


def test_history_is_not_loaded_and_old_files_are_removed(tmp_path):
    directory = tmp_path / "ui-jobs"
    directory.mkdir()
    (directory / "history.json").write_text(json.dumps([{"id": "old", "status": "running"}]))
    assert JobManager(tmp_path).list_jobs() == []
    assert not (directory / "history.json").exists()


def test_calendar_plan_and_operation_use_real_source_dates(tmp_path, monkeypatch):
    from simtradedata.web.operations import update_calendar
    import simtradedata.router as routers
    import duckdb

    plan = build_plan(tmp_path, request(dataset="calendar"))
    assert plan["unit_count"] == 1
    with pytest.raises(ValueError):
        validate_request(request(dataset="calendar", mode="refresh"))

    class Router:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get_trade_calendar(self, start, end):
            return pd.DataFrame({"calendar_date": ["2026-11-18", "2026-11-19", "2026-11-20"], "is_trading_day": ["1", "0", "1"]})

    monkeypatch.setattr(routers, "SmartRouter", Router)
    assert update_calendar(tmp_path, plan)["written"] == 2
    with duckdb.connect(str(tmp_path / "cn.duckdb"), read_only=True) as conn:
        assert [str(row[0]) for row in conn.execute("SELECT date FROM trade_days ORDER BY date").fetchall()] == ["2026-11-18", "2026-11-20"]
        assert conn.execute("SELECT COUNT(*) FROM stocks").fetchone() == (0,)


def test_financial_reparse_populates_new_fields_and_commits_quarter(tmp_path, monkeypatch):
    import numpy as np
    import duckdb
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
    from simtradedata.web.operations import update_fundamentals

    cache = tmp_path / "mootdx_financial"
    cache.mkdir()
    (cache / "gpcw20260930.zip").write_bytes(b"fixture")
    raw = pd.DataFrame(np.zeros((1, 659)), index=["600519"])
    raw.iloc[0, 0] = 260930
    raw.iloc[0, 40] = 100
    raw.iloc[0, 501] = 1.25
    monkeypatch.setattr(MootdxAffairFetcher, "parse_local", lambda *args: raw)
    plan = build_plan(tmp_path, request(dataset="fundamentals", mode="reparse", start_date="2026-07-01"))
    result = update_fundamentals(tmp_path, plan)
    assert result["failed_units"] == [] and result["written"] == 1
    assert result["timings"]["download"] == 0
    assert result["timings"]["parse"] > 0 and result["timings"]["write"] > 0
    with duckdb.connect(str(tmp_path / "cn.duckdb"), read_only=True) as conn:
        assert conn.execute("SELECT total_assets, diluted_eps FROM fundamentals WHERE symbol='600519.SS'").fetchone() == (100, 1.25)
        assert conn.execute("SELECT year, quarter, stock_count FROM fundamentals_progress").fetchone() == (2026, 3, 1)


def test_financial_coverage_reports_mapping_drift_all_fields_and_unknown_publication(tmp_path):
    from simtradedata.web.cache_state import financial_signature, file_signature

    cache = tmp_path / "mootdx_financial"
    cache.mkdir()
    source = cache / "gpcw20260930.zip"
    source.write_bytes(b"fixture")
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,total_assets) VALUES ('600519.SS','2026-09-30',100)")
        writer.mark_fundamental_quarter_completed(2026, 3, 1, filename=source.name, file_hash="old mapping")
    financial = inspect_coverage(tmp_path, "2026-07-01", "2026-09-30")["datasets"][1]
    assert financial["quarter_imports"][0]["status"] == "reparse"
    assert financial["publication_unknown"] == 1
    assert financial["point_in_time_verified"] is False
    assert any(field["field"] == "trading_assets" and field["missing"] == 1 for field in financial["mapped_null_fields"])
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.mark_fundamental_quarter_completed(2026, 3, 1, filename=source.name, file_hash="local:" + file_signature(source) + financial_signature())
    financial = inspect_coverage(tmp_path, "2026-07-01", "2026-09-30")["datasets"][1]
    assert financial["quarter_imports"][0]["status"] == "check_source"


def test_financial_auto_repairs_deleted_rows_from_matching_cache(tmp_path, monkeypatch):
    import numpy as np
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
    from simtradedata.web.cache_state import financial_signature, file_signature
    from simtradedata.web import operations

    cache = tmp_path / "mootdx_financial"
    cache.mkdir()
    source = cache / "gpcw20260930.zip"
    source.write_bytes(b"two companies")
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,total_assets) VALUES ('600519.SS','2026-09-30',100)")
        writer.mark_fundamental_quarter_completed(2026, 3, 2, filename=source.name,
                                                 file_hash="local:" + file_signature(source) + financial_signature())
    raw = pd.DataFrame(np.zeros((2, 659)), index=["600519", "600000"])
    raw.iloc[:, 0] = 260930
    raw.iloc[:, 40] = [100, 200]
    monkeypatch.setattr(MootdxAffairFetcher, "parse_local", lambda *args: raw)
    monkeypatch.setattr(operations, "fetch_financial_with_progress", lambda *args: pytest.fail("Matching cache must repair rows offline"))
    record_fixture_source_checks(tmp_path)
    plan = build_plan(tmp_path, request(dataset="fundamentals", mode="auto", start_date="2026-07-01", end_date="2026-09-30"))
    assert plan["units"] == ["2026-09-30"]
    result = operations.update_fundamentals(tmp_path, plan)
    assert result["failed_units"] == [] and result["written"] == 2
    assert build_plan(tmp_path, plan["request"])["work_pending"] is False


def test_financial_source_refresh_keeps_previous_snapshot(tmp_path, monkeypatch):
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
    from simtradedata.web import operations

    cache = tmp_path / "mootdx_financial"
    cache.mkdir()
    source = cache / "gpcw20260930.zip"
    source.write_bytes(b"previous snapshot")
    frame = pd.DataFrame({"code": ["600519"], "end_date": pd.to_datetime(["2026-09-30"]), "total_assets": [100]})
    monkeypatch.setattr(MootdxAffairFetcher, "list_available_reports", lambda *args: [])
    def fetch(*args):
        source.write_bytes(b"revised snapshot")
        return frame
    monkeypatch.setattr(operations, "fetch_financial_with_progress", fetch)
    plan = build_plan(tmp_path, request(dataset="fundamentals", mode="refresh", start_date="2026-07-01", end_date="2026-09-30"))
    assert operations.update_fundamentals(tmp_path, plan)["failed_units"] == []
    versions = sorted((cache / "history" / "2026-09-30").glob("*.zip"))
    assert {path.read_bytes() for path in versions} == {b"previous snapshot", b"revised snapshot"}
    for path in versions:
        receipt = json.loads(path.with_suffix(".json").read_text())
        assert receipt["retrieved_at_utc"] is None
        assert receipt["first_observed_at_utc"]
        assert receipt["point_in_time_verified"] is False
    receipts = {path: path.with_suffix(".json").read_bytes() for path in versions}
    assert operations.update_fundamentals(tmp_path, plan)["failed_units"] == []
    assert all(path.with_suffix(".json").read_bytes() == content for path, content in receipts.items())


def test_pcf_invalid_download_preserves_valid_existing_archive(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web.operations import update_pcf
    import simtradedata.fetchers.etf_pcf_fetcher as pcf

    seed(tmp_path)
    path = tmp_path / "etf_pcf" / "159919.SZ" / "2026-11-20.parquet"
    before = path.read_bytes()
    invalid = pd.read_parquet(path)
    invalid["date"] = "2026-11-19"
    class Fetcher:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def fetch_pcf(self, symbol, day): return invalid
    monkeypatch.setattr(pcf, "EtfPcfFetcher", Fetcher)
    plan = build_plan(tmp_path, request(dataset="pcf", mode="refresh", symbols=["159919.SZ"], start_date="2026-11-20"))
    result = update_pcf(tmp_path, plan)
    assert len(result["failed_units"]) == 1 and result["written"] == 0
    assert path.read_bytes() == before
    assert not path.with_suffix(".parquet.tmp").exists()


def test_pcf_corrupt_parquet_is_downloaded_again(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web.operations import update_pcf
    import simtradedata.fetchers.etf_pcf_fetcher as pcf

    seed(tmp_path)
    path = tmp_path / "etf_pcf" / "159919.SZ" / "2026-11-20.parquet"
    valid = pd.read_parquet(path)
    path.write_bytes(b"corrupt parquet")
    class Fetcher:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def fetch_pcf(self, symbol, day): return valid
    monkeypatch.setattr(pcf, "EtfPcfFetcher", Fetcher)
    plan = build_plan(tmp_path, request(dataset="pcf", symbols=["159919.SZ"], start_date="2026-11-20"))
    result = update_pcf(tmp_path, plan)
    assert result["failed_units"] == [] and result["written"] == 301


def test_pcf_incremental_repairs_invalid_archive_then_skips_valid_one(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web.operations import update_pcf
    import simtradedata.fetchers.etf_pcf_fetcher as pcf

    seed(tmp_path)
    path = tmp_path / "etf_pcf" / "159919.SZ" / "2026-11-20.parquet"
    valid = pd.read_parquet(path)
    pd.DataFrame({"date": ["2026-11-20"], "etf_code": ["159919.SZ"]}).to_parquet(path)
    calls = []

    class Fetcher:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def fetch_pcf(self, symbol, day):
            calls.append((symbol, day))
            return valid

    monkeypatch.setattr(pcf, "EtfPcfFetcher", Fetcher)
    plan = build_plan(tmp_path, request(dataset="pcf", symbols=["159919.SZ"], start_date="2026-11-20"))
    assert update_pcf(tmp_path, plan)["written"] == 301
    result = update_pcf(tmp_path, plan)
    assert result["skipped"] == 1 and result["written"] == 0
    assert calls == [("159919.SZ", "2026-11-20")]


def test_smart_daily_reuses_cache_without_network_and_never_replaces_rows(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from scripts import download_tdx_day
    from simtradedata.web.operations import update_daily

    seed(tmp_path)
    monkeypatch.setattr(download_tdx_day, "get_remote_file_info", lambda *args: pytest.fail("Valid cache must avoid network"))
    monkeypatch.setattr(download_tdx_day, "download_file", lambda *args, **kwargs: pytest.fail("Must not redownload"))
    monkeypatch.setattr('scripts.import_tdx_day.TdxDayImporter.get_existing_date_range',
                        lambda *args: pytest.fail('Incremental updates must reuse batch-read ranges'))
    plan = build_plan(tmp_path, request(mode="auto"))
    result = update_daily(tmp_path, plan)
    assert result["written"] == 2
    assert {'archive_parse', 'etf_check', 'write', 'total', 'other', 'lifecycle_request'} <= set(result['timings'])
    assert sum(value for key, value in result['timings'].items() if key != 'total') == pytest.approx(result['timings']['total'])
    assert all(value >= 0 for value in result['timings'].values())
    from scripts.import_tdx_day import iter_day_files_from_zip
    def only_pending(path, wanted):
        assert wanted == set(), 'Complete stocks must be excluded before ZIP decompression'
        return iter_day_files_from_zip(path, wanted)
    monkeypatch.setattr('scripts.import_tdx_day.iter_day_files_from_zip', only_pending)
    monkeypatch.setattr('scripts.import_tdx_day.parse_tdx_day_file',
                        lambda *args, **kwargs: pytest.fail('Complete stocks must not be parsed'))
    repeat = update_daily(tmp_path, plan)
    assert repeat['written'] == 0 and repeat['skipped'] == 1
    assert repeat['timings']['archive_parse'] == 0
    assert not (tmp_path / "downloads" / "hsjday.inventory.json").exists()
    assert build_plan(tmp_path, request(mode="auto"))["daily_work_pending"] is False


def test_unchanged_stale_package_is_not_downloaded_and_missing_day_stays_unresolved(tmp_path, monkeypatch):
    import duckdb
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    seed(tmp_path)
    update_daily(tmp_path, build_plan(tmp_path, request(mode='auto')))
    with duckdb.connect(str(tmp_path / 'cn.duckdb')) as conn:
        conn.execute("INSERT INTO exchange_calendar VALUES ('2026-11-21',false),('2026-11-22',false),('2026-11-23',true)")
        conn.execute("INSERT INTO trade_days VALUES ('2026-11-23')")
    cache = tmp_path / 'downloads' / 'hsjday.zip'
    monkeypatch.setattr('scripts.download_tdx_day.get_remote_file_info', lambda *args:
                        {'size': cache.stat().st_size, 'last_modified': 'Mon, 01 Jan 2024 00:00:00 GMT'})
    monkeypatch.setattr('scripts.download_tdx_day.download_file',
                        lambda *args, **kwargs: pytest.fail('An unchanged package must not be downloaded'))
    result = update_daily(tmp_path, {'request': request(mode='auto', end_date='2026-11-23'),
                                    'before': {'calendar_dates': ['2026-11-23']}})
    assert result['written'] == 0
    assert result['failed_units'][0]['unit'] == '600000.SS'
    assert result['failed_units'][0]['missing_dates'] == ['2026-11-23']


def test_remote_timestamp_detects_same_size_daily_revision(tmp_path):
    import os
    from scripts.download_tdx_day import needs_update
    cache = tmp_path / 'daily.zip'
    cache.write_bytes(b'zip')
    os.utime(cache, (1704067200, 1704067200))  # 2024-01-01 UTC
    assert not needs_update(cache, {'size': 3, 'last_modified': 'Mon, 01 Jan 2024 00:00:00 GMT'})
    assert needs_update(cache, {'size': 3, 'last_modified': 'Tue, 02 Jan 2024 00:00:00 GMT'})


def test_unknown_listing_does_not_hide_history_before_first_database_bar(tmp_path, monkeypatch):
    import duckdb
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    seed(tmp_path)
    with duckdb.connect(str(tmp_path / 'cn.duckdb')) as conn:
        conn.execute("DELETE FROM stocks WHERE date='2026-11-17'")
        conn.execute("INSERT INTO exchange_calendar VALUES ('2026-11-17',true)")
    result = update_daily(tmp_path, build_plan(tmp_path, request(mode='auto', start_date='2026-11-17')))
    assert result['written'] == 3
    with duckdb.connect(str(tmp_path / 'cn.duckdb'), read_only=True) as conn:
        assert str(conn.execute('SELECT MIN(date) FROM stocks').fetchone()[0]) == '2026-11-17'


def test_smart_financial_reparses_old_cache_once_then_skips_it(tmp_path, monkeypatch):
    import numpy as np
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
    from simtradedata.web.operations import update_fundamentals

    folder = tmp_path / "mootdx_financial"
    folder.mkdir()
    (folder / "gpcw20260930.zip").write_bytes(b"fixture")
    raw = pd.DataFrame(np.zeros((1, 659)), index=["600519"])
    raw.iloc[0, 0] = 260930
    raw.iloc[0, 40] = 100
    calls = []
    def parse(*args):
        calls.append(True)
        return raw
    monkeypatch.setattr(MootdxAffairFetcher, "parse_local", parse)
    monkeypatch.setattr(MootdxAffairFetcher, "list_available_reports", lambda *args: pytest.fail("Cached financial package must avoid network"))
    record_fixture_source_checks(tmp_path)
    plan = build_plan(tmp_path, request(dataset="fundamentals", mode="auto", start_date="2026-07-01"))
    assert update_fundamentals(tmp_path, plan)["written"] == 1
    second = update_fundamentals(tmp_path, plan)
    assert second["written"] == 0 and second["skipped"] == 1
    assert len(calls) == 1
    assert build_plan(tmp_path, request(dataset="fundamentals", mode="auto", start_date="2026-07-01"))["work_pending"] is False
    assert not (folder / "imports.json").exists()


def test_noop_does_not_launch_process_or_create_task(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    import simtradedata.web.jobs as jobs

    seed(tmp_path)
    seed_current_financials(tmp_path)
    update_daily(tmp_path, build_plan(tmp_path, request(mode="auto")))
    manager = JobManager(tmp_path)
    preview = manager.preview(request(mode="auto"))
    assert preview["work_pending"] is False
    monkeypatch.setattr(jobs.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("No-op must not start process"))
    assert manager.start(preview["plan_id"])["status"] == "up_to_date"
    assert manager.list_jobs() == []


@pytest.mark.parametrize('available', [True, False])
def test_worker_preserves_explicit_etf_gaps_when_stock_dates_are_complete(tmp_path, monkeypatch, available):
    from contextlib import redirect_stdout
    from io import StringIO
    from tests.ui_server import seed
    from simtradedata.web import jobs, operations

    seed(tmp_path)
    seed_current_financials(tmp_path)
    body = request(mode='auto')
    operations.update_daily(tmp_path, build_plan(tmp_path, body))
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.write_market_data('551000.SS', pd.DataFrame(
            {'open': 1., 'high': 1.1, 'low': .9, 'close': 1., 'volume': 100., 'money': 100.},
            index=pd.to_datetime(['2026-11-20'])))
        writer.conn.execute("INSERT INTO stock_metadata(symbol,listed_date) VALUES ('551000.SS','2026-11-18')")
    assert build_plan(tmp_path, body)['daily_work_pending'] is False
    body = request(mode='auto', symbols=['551000.SS'])
    catalogue = [{'symbol': '551000.SS'}]
    monkeypatch.setattr('simtradedata.web.etf_catalogue.load_etfs', lambda: (catalogue, []))
    monkeypatch.setattr('simtradedata.etf_research.pending', lambda *args: False)
    monkeypatch.setattr(operations, 'update_etf_research', lambda *args: {'failed_units': []})
    monkeypatch.setattr('simtradedata.web.etf_listing.fetch_etf_listing_info', lambda *args: None)
    fetcher = Mock()
    fetcher.__enter__ = Mock(return_value=fetcher)
    fetcher.__exit__ = Mock(return_value=False)
    fetcher.fetch_daily_bars.return_value = pd.DataFrame({
        'date': pd.to_datetime(['2026-11-18', '2026-11-19']), 'open': 1., 'high': 1.1,
        'low': .9, 'close': 1., 'volume': 100., 'amount': 100.}) if available else pd.DataFrame()
    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher', lambda: fetcher)

    def run_worker(args, **kwargs):
        output = StringIO()
        with redirect_stdout(output):
            code = operations.main(args[4:])
        output.seek(0)
        return Mock(stdout=output, wait=Mock(return_value=code))

    monkeypatch.setattr(jobs.subprocess, 'Popen', run_worker)
    manager = JobManager(tmp_path)
    manager.etf_catalogue = Mock(get=lambda: {
        'running': False, 'error': None, 'warnings': [], 'etfs': catalogue})
    preview = manager.preview(body)
    assert preview['daily_work_pending'] is True
    manager.start(preview['plan_id'])
    deadline = time.monotonic() + 5
    while manager.active and time.monotonic() < deadline:
        time.sleep(.01)
    job = manager.list_jobs()[0]
    assert job['status'] == ('completed' if available else 'failed')
    fetcher.fetch_daily_bars.assert_called_once_with('551000.SS', '2026-11-18', '2026-11-19')
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        count = writer.conn.execute("SELECT COUNT(*) FROM stocks WHERE symbol='551000.SS'").fetchone()[0]
    assert count == (3 if available else 1)
    assert manager.preview(body)['work_pending'] is not available


def test_completion_is_invalidated_by_missing_database_rows(tmp_path):
    import duckdb
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily

    seed(tmp_path)
    update_daily(tmp_path, build_plan(tmp_path, request(mode="auto")))
    assert build_plan(tmp_path, request(mode="auto"))["daily_work_pending"] is False
    with duckdb.connect(str(tmp_path / "cn.duckdb")) as conn:
        conn.execute("DELETE FROM stocks WHERE date='2026-11-20'")
    assert build_plan(tmp_path, request(mode="auto"))["daily_work_pending"] is True
    assert not (tmp_path / "downloads" / "completed_scopes.json").exists()


@pytest.mark.parametrize("money", [None, float("inf"), float("-inf"), float("nan")])
def test_smart_daily_repairs_missing_values_from_cache_without_losing_other_fields(tmp_path, monkeypatch, money):
    import duckdb
    from tests.ui_server import seed
    from scripts import download_tdx_day
    from simtradedata.web.operations import update_daily

    seed(tmp_path)
    with duckdb.connect(str(tmp_path / "cn.duckdb")) as conn:
        conn.execute("UPDATE stocks SET money=?, high_limit=15 WHERE date='2026-11-19'", [money])
    monkeypatch.setattr(download_tdx_day, "get_remote_file_info", lambda *args: pytest.fail("Must use local cache"))
    monkeypatch.setattr('scripts.import_tdx_day.TdxDayImporter.get_existing_date_range',
                        lambda *args: pytest.fail('Batch-read ranges must still support field repairs'))
    plan = build_plan(tmp_path, request(mode="auto"))
    assert update_daily(tmp_path, plan)["written"] == 3
    with duckdb.connect(str(tmp_path / "cn.duckdb"), read_only=True) as conn:
        assert conn.execute("SELECT money, high_limit FROM stocks WHERE date='2026-11-19'").fetchone() == (10500, 15)
    assert build_plan(tmp_path, request(mode="auto"))["daily_work_pending"] is False


@pytest.mark.parametrize("damage", ["invalid", "truncated"])
def test_recommendation_recovers_from_damaged_daily_cache(tmp_path, monkeypatch, damage):
    from tests.ui_server import seed
    from scripts import download_tdx_day
    from simtradedata.web.recommendations import recommend
    from simtradedata.web.operations import update_daily

    seed(tmp_path)
    cache = tmp_path / "downloads" / "hsjday.zip"
    valid = cache.read_bytes()
    cache.write_bytes(b"invalid zip" if damage == "invalid" else valid[:40])
    result = recommend(tmp_path, "daily")
    assert result["work_pending"] is True
    assert result["request"]["start_date"] == "2026-11-18"
    monkeypatch.setattr(download_tdx_day, "get_remote_file_info", lambda *args: {})
    def download(url, destination, **kwargs):
        destination.write_bytes(valid)
        return True
    monkeypatch.setattr(download_tdx_day, "download_file", download)
    assert update_daily(tmp_path, build_plan(tmp_path, result["request"]))["written"] == 2


def test_recommendation_detects_gaps_from_actual_rows(tmp_path, monkeypatch):
    from datetime import date
    from tests.ui_server import seed
    from simtradedata.web import recommendations
    import duckdb

    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026, 11, 21)

    monkeypatch.setattr(recommendations, 'date', Today)
    seed(tmp_path)
    result = recommendations.recommend(tmp_path, 'daily')
    assert result['request']['start_date'] == '2026-11-18'
    assert result['request']['end_date'] == '2026-11-20'
    assert result['scope_start'] == '2026-11-17'
    assert result['work_pending']
    with duckdb.connect(str(tmp_path / 'cn.duckdb')) as conn:
        conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) SELECT symbol, DATE '2026-11-18', open, high, low, close, volume, money FROM stocks WHERE date='2026-11-19'")
        conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) SELECT symbol, DATE '2026-11-20', open, high, low, close, volume, money FROM stocks WHERE date='2026-11-19'")
    assert not recommendations.recommend(tmp_path, 'daily')['daily_work_pending']
    with duckdb.connect(str(tmp_path / 'cn.duckdb')) as conn:
        conn.execute("DELETE FROM stocks WHERE date='2026-11-19'")
    result = recommendations.recommend(tmp_path, 'daily')
    assert result['request']['start_date'] == result['request']['end_date'] == '2026-11-19'
    assert result['work_pending']


def test_recommendation_validates_symbols_before_access(tmp_path):
    from simtradedata.web.recommendations import recommend
    with pytest.raises(ValueError):
        recommend(tmp_path, 'pcf', ['../../file'])
    assert not list(tmp_path.iterdir())


def test_financial_failure_after_first_batch_rolls_back_whole_quarter(tmp_path, monkeypatch):
    import duckdb
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
    from simtradedata.web.operations import update_fundamentals
    cache = tmp_path / 'mootdx_financial'
    cache.mkdir()
    (cache / 'gpcw20260930.zip').write_bytes(b'fixture')
    frame = pd.DataFrame({'code': [f'{i:06d}' for i in range(1, 502)],
                          'end_date': pd.to_datetime(['2026-09-30'] * 501), 'total_assets': [100.] * 501})
    monkeypatch.setattr(MootdxAffairFetcher, 'parse_local', lambda *a: frame)
    monkeypatch.setattr(MootdxAffairFetcher, '_convert_to_ptrade_format', lambda self, raw: raw)
    original = DuckDBWriter.write_fundamentals_batch
    calls = []
    def write(self, frames):
        calls.append(len(frames))
        if len(calls) == 2:
            assert self.conn.execute('SELECT COUNT(*) FROM fundamentals').fetchone() == (500,)
            raise RuntimeError('second batch failed')
        return original(self, frames)
    monkeypatch.setattr(DuckDBWriter, 'write_fundamentals_batch', write)
    plan = build_plan(tmp_path, request(dataset='fundamentals', mode='reparse', start_date='2026-07-01'))
    result = update_fundamentals(tmp_path, plan)
    assert calls == [500, 1]
    assert result['written'] == 0 and len(result['failed_units']) == 1
    with duckdb.connect(str(tmp_path / 'cn.duckdb'), read_only=True) as conn:
        assert conn.execute('SELECT COUNT(*) FROM fundamentals').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM fundamentals_progress').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM data_change_log').fetchone() == (0,)


def test_daily_recommendation_scans_source_only_once(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web import recommendations
    seed(tmp_path)
    calls = []
    def pending(directory, request, coverage, gap):
        calls.append(True)
        gap.update(start_date='2026-11-18', end_date='2026-11-20')
        return True
    monkeypatch.setattr(recommendations, 'daily_database_pending', pending)
    monkeypatch.setattr(recommendations, 'build_plan', lambda *a: pytest.fail('must not repeat ZIP check'))
    result = recommendations.recommend(tmp_path, 'daily')
    assert calls == [True]
    assert result['existing_records'] == 1
    assert result['work_pending']


def test_default_daily_checks_never_open_zip(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web import completeness
    from simtradedata.web.recommendations import recommend
    seed(tmp_path)
    monkeypatch.setattr(completeness.zipfile, 'ZipFile', lambda *a, **k: pytest.fail('DB check must not open ZIP'))
    assert recommend(tmp_path, 'daily')['work_pending']
    assert build_plan(tmp_path, request(mode='auto'))['work_pending']


def test_financial_summary_distinguishes_cache_reuse_and_download(tmp_path):
    folder = tmp_path / 'mootdx_financial'
    folder.mkdir()
    for day in ['20260331', '20260630']:
        (folder / f'gpcw{day}.zip').write_bytes(b'fixture')
    record_fixture_source_checks(tmp_path)
    body = request(dataset='fundamentals', mode='auto', start_date='2026-01-01', end_date='2026-09-30')
    summary = build_plan(tmp_path, body)['update_summary']
    assert summary == {'quality_issues': 0, 'pending_units': 3, 'reuse_units': 2, 'download_units': 1, 'unit_label': '季度', 'source_checks': 1}
    assert build_plan(tmp_path, {**body, 'mode': 'refresh'})['update_summary']['download_units'] == 3


def test_job_retains_overall_progress_separately_from_current_company_progress(tmp_path):
    from simtradedata.web.operations import EVENT_PREFIX
    manager = JobManager(tmp_path)
    job = {'status': 'running', 'stage': 'write', 'current_unit': '2019-12-31', 'downloaded_bytes': 100, 'logs': [], 'request': request(), 'after': None}
    event = {'stage': 'write', 'overall_completed': 18, 'overall_total': 47,
             'current_unit': '2020-03-31', 'completed': 500, 'total': 5500}
    process = Mock()
    process.stdout = [EVENT_PREFIX + json.dumps(event)]
    process.wait.return_value = 0
    temporary = tmp_path / 'request.json'
    temporary.write_text('{}')
    manager._watch(job, process, temporary)
    assert job['overall_completed'] == 18 and job['overall_total'] == 47
    assert job['completed'] == 500 and job['total'] == 5500
    assert job['current_unit'] == '2020-03-31'
    assert 'downloaded_bytes' not in job


def test_quality_warning_does_not_repeat_completed_daily_download(tmp_path):
    import duckdb
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    from simtradedata.web.recommendations import recommend
    seed(tmp_path)
    seed_current_financials(tmp_path)
    update_daily(tmp_path, build_plan(tmp_path, request(mode='auto')))
    with duckdb.connect(str(tmp_path / 'cn.duckdb')) as conn:
        conn.execute("UPDATE stocks SET volume=NULL,money=NULL WHERE date='2026-11-19'")
    plan = build_plan(tmp_path, request(mode='auto'))
    assert not plan['daily_work_pending']
    assert plan['update_summary']['quality_issues'] == 1
    recommended = recommend(tmp_path, 'daily')
    assert not recommended['work_pending']
    assert recommended['update_summary']['quality_issues'] == 1
    manager = JobManager(tmp_path)
    assert manager.start(manager.preview(request(mode='auto'))['plan_id'])['status'] == 'up_to_date'
    assert not manager.list_jobs()


def test_daily_overview_and_plan_do_not_scan_pcf_archives(tmp_path, monkeypatch):
    from tests.ui_server import seed
    from simtradedata.web import coverage
    seed(tmp_path)
    monkeypatch.setattr(coverage, 'read_pcf_archive', lambda *args: pytest.fail('Daily checks must not read PCF'))
    result = coverage.inspect_coverage(tmp_path, '2026-11-18', '2026-11-20', include_pcf=False)
    assert [row['key'] for row in result['datasets']] == ['daily', 'fundamentals']
    assert result['datasets'][0]['records'] == 1
    assert len(result['calendar_dates']) == 3
    assert build_plan(tmp_path, request(mode='auto'))['work_pending']


@pytest.mark.parametrize("scope", ["selected", "all"])
def test_daily_supplements_dates_missing_inside_etf_archive(tmp_path, monkeypatch, scope):
    import struct
    import zipfile
    import duckdb
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily

    seed(tmp_path)
    with zipfile.ZipFile(tmp_path / "downloads" / "hsjday.zip", "a") as archive:
        archive.writestr("vipdoc/sz/lday/sz159919.day", b"".join(
            struct.pack("<IIIIIfII", day, 1000, 1100, 900, 1050, 1050., 1000, 0)
            for day in [20261118, 20261120]))
    calls = []

    class Fetcher:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def fetch_daily_bars(self, symbol, start, end):
            calls.append((symbol, start, end))
            return pd.DataFrame({"date": [start], "open": [1.], "high": [1.1],
                                 "low": [.9], "close": [1.05], "volume": [1000], "amount": [1050.]})

    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher', Fetcher)
    monkeypatch.setattr('simtradedata.web.etf_listing.fetch_etf_listing_info', lambda symbol: None)
    symbols = ['159919.SZ'] if scope == 'selected' else []
    plan = build_plan(tmp_path, request(mode='auto', symbols=symbols))
    result = update_daily(tmp_path, plan)
    assert result['failed_units'] == []
    assert calls == ([('159919.SZ', '2026-11-19', '2026-11-19')] if scope == 'selected' else [])
    with duckdb.connect(str(tmp_path / 'cn.duckdb'), read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM stocks WHERE symbol='159919.SZ'").fetchone()[0] == (3 if scope == 'selected' else 0)
    update_daily(tmp_path, plan)
    assert len(calls) == (1 if scope == 'selected' else 0)


@pytest.mark.parametrize('damage', ['zero_price', 'missing_field', 'invalid_date'])
def test_invalid_remote_etf_does_not_abort_subsequent_security(tmp_path, monkeypatch, damage):
    import duckdb
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily

    seed(tmp_path)
    calls = []

    class Fetcher:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def fetch_daily_bars(self, symbol, start, end):
            calls.append(symbol)
            frame = pd.DataFrame({'date': pd.date_range(start, end), 'open': 1., 'high': 1.1,
                                  'low': .9, 'close': 1.05, 'volume': 1000, 'amount': 1050.})
            if symbol == '159919.SZ':
                if damage == 'zero_price':
                    frame['open'] = 0
                elif damage == 'missing_field':
                    frame = frame.drop(columns='high')
                else:
                    frame['date'] = 'invalid'
            return frame

    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher', Fetcher)
    monkeypatch.setattr('simtradedata.web.etf_listing.fetch_etf_listing_info', lambda symbol: None)
    plan = build_plan(tmp_path, request(mode='auto', symbols=['159919.SZ', '159920.SZ']))
    result = update_daily(tmp_path, plan)
    assert calls == ['159919.SZ', '159920.SZ']
    assert [failure['unit'] for failure in result['failed_units']] == ['159919.SZ']
    with duckdb.connect(str(tmp_path / 'cn.duckdb'), read_only=True) as conn:
        assert conn.execute("SELECT DISTINCT symbol FROM stocks WHERE symbol LIKE '159%'").fetchall() == [('159920.SZ',)]


def test_all_market_etf_supplement_does_not_treat_lof_as_etf(tmp_path, monkeypatch):
    import struct
    import zipfile
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    seed(tmp_path)
    with zipfile.ZipFile(tmp_path/'downloads'/'hsjday.zip','a') as archive:
        archive.writestr('vipdoc/sz/lday/sz160323.day', b''.join(
            struct.pack('<IIIIIfII', day,1000,1100,900,1050,1050.,1000,0)
            for day in [20261118,20261120]))
    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher',lambda *a,**k:pytest.fail('LOF must not enter automatic ETF supplementation'))
    result=update_daily(tmp_path,build_plan(tmp_path,request(mode='auto')))
    assert result['failed_units']==[]


def test_plan_augmentation_receives_normalized_optional_symbols(tmp_path):
    manager = JobManager(tmp_path)
    manager.etf_catalogue = Mock()
    manager.etf_catalogue.get.return_value = {'running':True,'error':None,'warnings':[]}
    body = request(mode='auto')
    del body['symbols']
    plan = manager.preview(body)
    assert plan['request']['symbols'] == []
    assert 'checking_etfs' not in plan
    manager.etf_catalogue.get.assert_not_called()


@pytest.mark.parametrize('mode',['auto','incremental'])
def test_missing_etf_with_incomplete_calendar_is_not_marked_complete(tmp_path,monkeypatch,mode):
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    import duckdb
    seed(tmp_path)
    with duckdb.connect(str(tmp_path/'cn.duckdb')) as conn:
        conn.execute('DELETE FROM trade_days')
        conn.execute('DELETE FROM exchange_calendar')
    monkeypatch.setattr('simtradedata.web.operations.update_calendar',Mock(side_effect=ConnectionError('calendar unavailable')))
    monkeypatch.setattr('scripts.download_tdx_day.get_remote_file_info',lambda *a,**k:{})
    monkeypatch.setattr('scripts.download_tdx_day.download_file',lambda *a,**k:True)
    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher',lambda *a,**k:pytest.fail('calendar unknown; must report unresolved coverage'))
    result=update_daily(tmp_path,build_plan(tmp_path,request(mode=mode,symbols=['159919.SZ'])))
    assert result['written']==0 and result['skipped']==0
    assert result['failed_units']
    assert result['failed_units'][0]['unit']=='159919.SZ'


def test_etf_plan_cannot_claim_complete_when_calendar_is_incomplete(tmp_path):
    import duckdb
    from tests.ui_server import seed
    seed(tmp_path)
    with duckdb.connect(str(tmp_path/'cn.duckdb')) as conn:
        conn.execute("DELETE FROM exchange_calendar WHERE date='2026-11-18'")
    manager=JobManager(tmp_path)
    manager.etf_catalogue=Mock()
    manager.etf_catalogue.get.return_value={'running':False,'error':None,'warnings':[],
        'etfs':[{'symbol':'159919.SZ'}]}
    result=manager._include_etfs(request(mode='auto', symbols=['159919.SZ']),{'work_pending':False,'status':'up_to_date'})
    assert result['work_pending'] and result['status']=='ready'


@pytest.mark.parametrize("mode", ["incremental", "refresh"])
def test_pcf_partial_calendar_requires_sync(tmp_path, mode):
    from tests.ui_server import seed
    seed(tmp_path)
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("DELETE FROM exchange_calendar WHERE date='2026-11-19'")
    with pytest.raises(ValueError, match="同步交易日历"):
        build_plan(tmp_path, request(dataset="pcf", mode=mode, symbols=["159919.SZ"]))


@pytest.mark.parametrize("repaired", [True, False])
def test_invalid_etf_bar_missing_from_zip_is_repaired_or_reported(tmp_path, monkeypatch, repaired):
    import struct
    import zipfile
    from tests.ui_server import seed
    from simtradedata.web.operations import update_daily
    seed(tmp_path)
    with zipfile.ZipFile(tmp_path / "downloads" / "hsjday.zip", "a") as archive:
        archive.writestr("vipdoc/sz/lday/sz159919.day", b"".join(
            struct.pack("<IIIIIfII", day,1000,1100,900,1050,1050.,1000,0)
            for day in [20261118,20261120]))
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES ('159919.SZ','2026-11-19',0,1.1,.9,0,1000,1050)")
    fetcher = Mock()
    fetcher.__enter__ = Mock(return_value=fetcher)
    fetcher.__exit__ = Mock(return_value=False)
    fetcher.fetch_daily_bars.return_value = pd.DataFrame({"date":["2026-11-19"],"open":[1.],"high":[1.1],"low":[.9],"close":[1.05],"volume":[1000],"amount":[1050.]}) if repaired else pd.DataFrame()
    monkeypatch.setattr('simtradedata.fetchers.mootdx_fetcher.MootdxFetcher', lambda: fetcher)
    monkeypatch.setattr('simtradedata.web.etf_listing.fetch_etf_listing_info', lambda symbol: None)
    result = update_daily(tmp_path, build_plan(tmp_path, request(mode="auto", symbols=["159919.SZ"])))
    fetcher.fetch_daily_bars.assert_called_once_with("159919.SZ", "2026-11-19", "2026-11-19")
    if repaired:
        assert not result["failed_units"]
        with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
            assert writer.conn.execute("SELECT close FROM stocks WHERE symbol='159919.SZ' AND date='2026-11-19'").fetchone()[0] == 1.05
    else:
        assert result["failed_units"][0]["missing_dates"] == ["2026-11-19"]
