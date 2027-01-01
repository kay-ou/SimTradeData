"""Default financial updates detect upstream revisions without manual modes."""

import hashlib
from datetime import datetime, timedelta, timezone

import pandas as pd
import numpy as np
import pytest

from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
from simtradedata.web.cache_state import file_signature, financial_signature, financial_source_due
from simtradedata.web.operations import update_fundamentals
from simtradedata.web.plans import build_plan
from simtradedata.writers.duckdb_writer import DuckDBWriter


def seed(tmp_path, age=timedelta(hours=7)):
    cache = tmp_path / "mootdx_financial"
    cache.mkdir(exist_ok=True)
    file = cache / "gpcw20260930.zip"
    file.write_bytes(b"original")
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("INSERT OR REPLACE INTO fundamentals(symbol,date,total_assets) VALUES ('600000.SS','2026-09-30',100)")
        writer.mark_fundamental_quarter_completed(2026, 3, 1, filename=file.name,
                                                 file_hash="local:" + file_signature(file) + financial_signature())
        writer.conn.execute("INSERT OR REPLACE INTO fundamentals_source_checks VALUES (2026,3,?,?)",
                            [datetime.now(timezone.utc) - age, hashlib.sha256(file.read_bytes()).hexdigest()])
    return file


def seed_primary(tmp_path):
    from tests.test_webadmin import seed_current_financials
    seed_current_financials(tmp_path)
    return seed(tmp_path)


def source(monkeypatch, content=b"revised", valid=True):
    from mootdx.affair import Affair
    from pathlib import Path
    calls = []
    def fetch(self, **kwargs):
        calls.append(kwargs["filename"])
        (Path(kwargs["downdir"]) / kwargs["filename"]).write_bytes(content)
    def parse(self, filename):
        payload = (self._download_dir / filename).read_bytes()
        frame = pd.DataFrame(np.zeros((1, 659)), index=["600000"])
        frame.iloc[0, 0] = 260930 if valid else 260630
        frame.iloc[0, 40] = 200 if payload == b"revised" else 100
        return frame
    monkeypatch.setattr(Affair.fetch.__globals__["financial"].Financial, "fetch_only", fetch)
    monkeypatch.setattr(MootdxAffairFetcher, "parse_local", parse)
    monkeypatch.setattr(MootdxAffairFetcher, "list_available_reports", lambda self: [])
    return calls


def plan(tmp_path):
    return build_plan(tmp_path, {"dataset": "fundamentals", "mode": "auto", "start_date": "2026-07-01",
                                "end_date": "2026-09-30", "symbols": []})


def test_auto_detects_revision_then_disables_repeat_download(tmp_path, monkeypatch):
    file = seed(tmp_path)
    calls = source(monkeypatch)
    first = plan(tmp_path)
    assert first["work_pending"] is True
    assert first["update_summary"]["source_checks"] == 1
    result = update_fundamentals(tmp_path, first)
    assert result["failed_units"] == [] and result["written"] == 1
    assert file.read_bytes() == b"revised"
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        assert writer.conn.execute("SELECT total_assets FROM fundamentals").fetchone() == (200,)
    assert plan(tmp_path)["work_pending"] is False
    assert update_fundamentals(tmp_path, first)["skipped"] == 1
    assert calls == [file.name]


def test_unchanged_upstream_preserves_fingerprint_and_skips_database_write(tmp_path, monkeypatch):
    file = seed(tmp_path)
    fingerprint = file_signature(file)
    calls = source(monkeypatch, b"original")
    result = update_fundamentals(tmp_path, plan(tmp_path))
    assert result["failed_units"] == [] and result["written"] == 0 and result["checked"] == 1
    assert file_signature(file) == fingerprint
    assert calls == [file.name]
    assert plan(tmp_path)["work_pending"] is False


def test_invalid_upstream_preserves_cache_database_and_pending_check(tmp_path, monkeypatch):
    file = seed(tmp_path)
    source(monkeypatch, valid=False)
    result = update_fundamentals(tmp_path, plan(tmp_path))
    assert result["failed_units"] and result["written"] == 0
    assert file.read_bytes() == b"original"
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        assert writer.conn.execute("SELECT total_assets FROM fundamentals").fetchone() == (100,)
    assert plan(tmp_path)["work_pending"] is True


@pytest.mark.parametrize("day,age,due", [
    ("2026-09-30", timedelta(hours=5), False),
    ("2026-09-30", timedelta(hours=6), True),
    ("2020-09-30", timedelta(days=6), False),
    ("2020-09-30", timedelta(days=7), True),
])
def test_revision_checks_have_automatic_cadence(day, age, due):
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    assert financial_source_due(day, now - age, now) is due


@pytest.mark.parametrize('first,start,expected_start', [
    ('2020-03-31', '2026-11-18', '2015-01-01'),
    ('2014-12-31', '2026-11-18', '2014-12-31'),
    ('2020-03-31', '2010-01-01', '2010-01-01'),
])
def test_primary_financial_plan_preserves_baseline_and_earlier_history(tmp_path, monkeypatch, first, start, expected_start):
    from simtradedata.web import plans
    from simtradedata.web.coverage import quarter_dates
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,total_assets) VALUES ('600000.SS',?,100)", [first])
    monkeypatch.setattr(plans, 'daily_database_pending', lambda *args: False)
    primary = build_plan(tmp_path, {'dataset': 'daily', 'mode': 'auto', 'start_date': start,
                                   'end_date': '2026-11-20', 'symbols': ['600000.SS']})
    financial = primary['financial_plan']
    assert financial['request']['start_date'] == expected_start
    assert financial['units'] == quarter_dates(expected_start, '2026-11-20')


@pytest.mark.parametrize('symbols,includes_financials', [
    ([], True), (['600000.SS'], True), (['600000.SS', '159919.SZ'], True),
    (['159919.SZ'], False), (['510300.SS'], False),
])
def test_primary_update_includes_stock_financials_only(tmp_path, monkeypatch, symbols, includes_financials):
    from simtradedata.web import plans
    seed_primary(tmp_path)
    monkeypatch.setattr(plans, 'daily_database_pending', lambda *args: False)
    request = {'dataset': 'daily', 'mode': 'auto', 'start_date': '2026-11-18',
               'end_date': '2026-11-20', 'symbols': symbols}
    primary = build_plan(tmp_path, request)
    assert primary['daily_work_pending'] is False
    assert primary['work_pending'] is includes_financials
    assert ('financial_plan' in primary) is includes_financials
    if includes_financials:
        assert primary['financial_plan']['request']['symbols'] == []
        assert primary['financial_plan']['units'] == ['2026-09-30']
        assert primary['update_summary']['financial_source_checks'] == 1


@pytest.mark.parametrize('valid', [True, False])
def test_primary_update_checks_financials_without_downloading_prices_or_pcf(tmp_path, monkeypatch, valid):
    import json
    from datetime import date
    from simtradedata.web import plans, operations, recommendations
    class RecommendationDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 11, 20)
    monkeypatch.setattr(recommendations, 'date', RecommendationDate)
    seed_primary(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute('CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)')
        for day in ['2026-11-18','2026-11-19','2026-11-20']:
            writer.conn.execute("INSERT INTO exchange_calendar VALUES (?,true)", [day])
            writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES ('600000.SS',?,10,11,9,10,100,1000)", [day])
    calls = source(monkeypatch, valid=valid)
    monkeypatch.setattr(plans, 'daily_database_pending', lambda *args: False)
    monkeypatch.setattr(recommendations, 'daily_database_pending', lambda *args: False)
    monkeypatch.setattr(operations, 'update_daily', lambda *args: pytest.fail('Prices are already current'))
    monkeypatch.setattr(operations, 'update_pcf', lambda *args: pytest.fail('No PCF requested'))
    monkeypatch.setattr(operations, 'update_etf_research', lambda *args: {'failed_units': []})
    events = []
    monkeypatch.setattr(operations, 'emit', lambda **event: events.append(event))
    request = {'dataset': 'daily', 'mode': 'auto', 'start_date': '2026-11-18',
               'end_date': '2026-11-20', 'symbols': ['600000.SS']}
    request_file = tmp_path / 'request.json'
    request_file.write_text(json.dumps(request))
    assert operations.main([str(tmp_path), str(request_file)]) == (0 if valid else 1)
    result = events[-1]['result']
    assert result['financials']['written'] == (1 if valid else 0)
    assert bool(result['failed_units']) is not valid
    assert calls == ['gpcw20260930.zip']
    next_plan = build_plan(tmp_path, request)
    assert next_plan['work_pending'] is not valid
    assert recommendations.recommend(tmp_path, 'daily', ['600000.SS'])['work_pending'] is not valid
    if valid:
        assert operations.main([str(tmp_path), str(request_file)]) == 0
        assert events[-1]['result']['financials']['skipped'] == 47
        assert calls == ['gpcw20260930.zip']


def test_shared_cache_keeps_each_database_fingerprint_with_its_parsed_source(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, local
    from simtradedata.web import operations

    cache = tmp_path / 'shared_cache'
    databases = {name: tmp_path / name / 'cn.duckdb' for name in ['first', 'second']}
    for database in databases.values():
        with DuckDBWriter(str(database)):
            pass
    first_parsed, release_first, second_started, second_fetching = Event(), Event(), Event(), Event()
    current = local()
    signatures = {}
    monkeypatch.setattr(MootdxAffairFetcher, 'list_available_reports', lambda self: [])

    def fetch(fetcher, filename, *args):
        name = current.name
        cached = fetcher._download_dir / filename
        cached.write_bytes(name.encode())
        signatures[name] = 'local:' + file_signature(cached) + financial_signature()
        frame = pd.DataFrame({'code': ['600000'], 'end_date': pd.to_datetime(['2026-09-30']),
                              'total_assets': [100 if name == 'first' else 200]})
        if name == 'first':
            first_parsed.set()
            assert release_first.wait(10)
        else:
            second_fetching.set()
        return frame

    monkeypatch.setattr(operations, 'fetch_financial_with_progress', fetch)

    def update(name):
        current.name = name
        if name == 'second':
            second_started.set()
        return update_fundamentals(databases[name].parent,
            {'request': {'mode': 'refresh'}, 'units': ['2026-09-30'], 'unit_count': 1},
            db_path=databases[name], download_dir=cache)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(update, 'first')
        try:
            assert first_parsed.wait(10)
            second = pool.submit(update, 'second')
            assert second_started.wait(10)
            assert not second_fetching.wait(1), 'Shared cache changed while the first source was still being imported'
        finally:
            release_first.set()
        for result in [first.result(timeout=10), second.result(timeout=10)]:
            assert result['failed_units'] == []
    for name, assets in [('first', 100), ('second', 200)]:
        with DuckDBWriter(str(databases[name])) as writer:
            assert writer.conn.execute('SELECT total_assets FROM fundamentals').fetchone() == (assets,)
            assert writer.conn.execute('SELECT file_hash FROM fundamentals_progress').fetchone() == (signatures[name],)
            assert writer.conn.execute('SELECT source_sha256 FROM fundamentals_source_checks').fetchone() == (hashlib.sha256(name.encode()).hexdigest(),)
