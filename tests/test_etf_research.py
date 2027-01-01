import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import pandas as pd
import pytest

from simtradedata import etf_research as research
from simtradedata.writers.duckdb_writer import DuckDBWriter


def test_nasdaq_history_uses_official_datetime_request_format(tmp_path, monkeypatch):
    calls = []

    def fetch(url, name, post=None, referer=None):
        calls.append((url, post, referer))
        if 'nasdaqomx.com' in url:
            params = parse_qs(post)
            assert params['id'] == ['XNDX']
            assert params['startDate'] == ['2010-01-01T00:00:00.000']
            assert params['endDate'] == ['2026-12-04T00:00:00.000']
            assert referer.endswith('/Index/History/XNDX')
            if url.endswith('/HistoryData'):
                assert params['timeOfDay'] == ['EOD']
        path = tmp_path / name
        path.write_text('{}')
        return path

    frame = pd.DataFrame({'date': [pd.Timestamp('2026-12-04')], 'close': [32908.97]})
    monkeypatch.setattr(research.parsers, 'nasdaq_total_return', lambda chart, history, cutoff: frame)
    monkeypatch.setattr(research.parsers, 'yahoo_frame', lambda *args: (frame, {'symbol': '^NDX'}))
    result = research._index(SimpleNamespace(fetch=fetch), 'nasdaq100', pd.Timestamp('2026-12-04'))
    assert [item[0] for item in result] == ['indexes/nasdaq100_total_return', 'indexes/nasdaq100_price']
    assert len(calls) == 3


def fake_sources(monkeypatch, value=1.0):
    calls = []
    monkeypatch.setattr(
        research, "default_end_date", lambda through=None: pd.Timestamp("2026-11-26")
    )

    def dataset(key, cutoff):
        calls.append(key)
        return [
            (key, pd.DataFrame({"date": [cutoff], "close": [value]}), {}, "test source")
        ]

    monkeypatch.setattr(
        research,
        "_fund",
        lambda client, symbol, cutoff, directory: dataset("nav/" + symbol, cutoff),
    )
    monkeypatch.setattr(
        research,
        "_index",
        lambda client, unit, cutoff: dataset("indexes/" + unit, cutoff),
    )
    monkeypatch.setattr(
        research, "_csi300", lambda client, cutoff: dataset("indexes/csi300", cutoff)
    )
    monkeypatch.setattr(
        research, "_gold", lambda client, cutoff: dataset("indexes/au9999", cutoff)
    )
    monkeypatch.setattr(
        research,
        "_fx",
        lambda client, cutoff, start, emit: calls.append("fx/usd_cny") or [
            (
                "fx/usd_cny",
                pd.DataFrame(
                    {"date": [cutoff], "publication_date": [cutoff], "usd_cny": [7.0]}
                ),
                {},
                "test FX",
            )
        ],
    )
    monkeypatch.setattr(research, "_vix", lambda client, cutoff, start: dataset("indexes/vix", cutoff))
    monkeypatch.setattr(research, "_treasury", lambda client, cutoff, start: dataset("rates/us_treasury", cutoff))
    return calls


def test_csi300_reuses_complete_local_benchmark_and_invalidates_revised_cache(tmp_path):
    date = pd.Timestamp('2026-12-04')
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO benchmark(date,open,high,low,close,volume,money) VALUES ('2026-12-04',100,101,99,100,1000,100000)")
        writer.conn.execute("CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)")
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-12-04',true)")
    client = research.SourceClient(tmp_path / 'etf_research', 'test')
    client.fetch = lambda *args, **kwargs: pytest.fail('complete local benchmark must avoid remote query')
    key, frame, identity, _ = research._csi300(client, date)[0]
    assert key == 'indexes/csi300' and identity['code'] == '000300'
    assert frame.close.tolist() == [100.]
    assert frame.available_at.iloc[0] == pd.Timestamp('2026-12-04 07:00', tz='UTC')
    receipt = {'local_input_sha256': client.local_input_sha256, 'checked_end': '2026-12-04'}
    assert research._local_input_matches(tmp_path, 'csi300', receipt)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("UPDATE benchmark SET close=100.5")
    assert not research._local_input_matches(tmp_path, 'csi300', receipt)


@pytest.mark.parametrize('local_day,default_index', [('2026-12-03','000300.SS'), ('2026-12-04','000905.SS')])
def test_csi300_does_not_reuse_stale_or_different_local_index(tmp_path, monkeypatch, local_day, default_index):
    from simtradedata.config.field_mappings import BENCHMARK_CONFIG
    monkeypatch.setitem(BENCHMARK_CONFIG, 'default_index', default_index)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO benchmark(date,open,high,low,close,volume,money) VALUES (?,100,101,99,100,1000,100000)", [local_day])
        writer.conn.execute("CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)")
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-12-03',true),('2026-12-04',true)")
    source = tmp_path / 'csi300.json'
    source.write_text(json.dumps({'data': {'code':'000300','name':'沪深300','klines':['2026-12-04,200,200,201,199,1000,200000']}}))
    client = research.SourceClient(tmp_path / 'etf_research', 'test')
    calls = []
    client.fetch = lambda *args, **kwargs: calls.append(args) or source
    frame = research._csi300(client, pd.Timestamp('2026-12-04'))[0][1]
    assert len(calls) == 1 and frame.close.tolist() == [200.]


@pytest.mark.parametrize('field,value', [('high',99),('money',float('inf'))])
def test_csi300_local_reuse_rejects_invalid_benchmark_records(tmp_path, field, value):
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO benchmark(date,open,high,low,close,volume,money) VALUES ('2026-12-04',100,101,99,100,1000,100000)")
        writer.conn.execute(f'UPDATE benchmark SET {field}=?', [value])
        writer.conn.execute("CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)")
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-12-04',true)")
    client = research.SourceClient(tmp_path / 'etf_research', 'test')
    with pytest.raises(ValueError, match='本地沪深300'):
        research._csi300(client, pd.Timestamp('2026-12-04'))


@pytest.mark.parametrize("failure", ["parquet", "receipt", "publication"])
def test_failed_export_refresh_preserves_entire_previous_package(tmp_path, monkeypatch, failure):
    from pathlib import Path
    fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"])
    output = tmp_path / "export"
    research.export(tmp_path, output)
    target = output / "etf_research"
    before = {str(p.relative_to(target)): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    fake_sources(monkeypatch, value=2.0)
    research.update(tmp_path, ["513100.SS"], force=True)
    root = tmp_path / "etf_research"
    manifest = research._manifest(root)
    last = list(manifest["datasets"].values())[-1]
    if failure == "parquet":
        (root / last["path"]).write_bytes(b"corrupt last dataset")
    elif failure == "receipt":
        raw = root / "raw/late.txt"
        raw.parent.mkdir(exist_ok=True)
        raw.write_bytes(b"source")
        metadata = raw.with_suffix(".txt.meta.json")
        metadata.write_text(json.dumps({"sha256": "incorrect"}))
        last["sources"] = [str(metadata.relative_to(root))]
        (root / "manifest.json").write_text(json.dumps(manifest))
    else:
        original_rename = Path.rename

        def fail_publish(path, destination):
            if path.name == "etf_research" and path.parent.name.startswith(".etf-export-"):
                raise OSError("injected publication failure")
            return original_rename(path, destination)

        monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises((ValueError, OSError)):
        research.export(tmp_path, output)
    after = {str(p.relative_to(target)): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert after == before
    assert not list(output.glob(".etf-export-*"))


def test_successful_export_refresh_publishes_complete_new_package(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"])
    output = tmp_path / "export"
    research.export(tmp_path, output)
    fake_sources(monkeypatch, value=2.0)
    research.update(tmp_path, ["513100.SS"], force=True)
    assert research.export(tmp_path, output) == 8
    target = output / "etf_research"
    manifest = json.loads((target / "manifest.json").read_text())
    for record in manifest["datasets"].values():
        assert research.hashlib.sha256((target / record["path"]).read_bytes()).hexdigest() == record["sha256"]
    assert pd.read_parquet(target / "nav/513100.SS.parquet").close.tolist() == [2.0]
    assert not list(output.glob(".etf-export-*"))


@pytest.mark.parametrize("overlap", ["ancestor", "descendant"])
def test_export_cannot_replace_a_tree_containing_the_live_store(tmp_path, monkeypatch, overlap):
    fake_sources(monkeypatch)
    data_dir = tmp_path / "etf_research/live"
    data_dir.mkdir(parents=True)
    (data_dir / "cn.duckdb").write_bytes(b"live database")
    research.update(data_dir, ["513100.SS"])
    before = {str(p.relative_to(data_dir)): p.read_bytes() for p in data_dir.rglob("*") if p.is_file()}
    output = tmp_path if overlap == "ancestor" else data_dir / "etf_research/nested"
    with pytest.raises(ValueError, match="数据源"):
        research.export(data_dir, output)
    assert {str(p.relative_to(data_dir)): p.read_bytes() for p in data_dir.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("name", ["../outside.html", "/outside.html", "..\\outside.html"])
def test_source_cache_rejects_nonlocal_filenames_before_fetching(tmp_path, monkeypatch, name):
    monkeypatch.setattr(research, "_response", lambda *a, **k: pytest.fail("invalid filename reached provider"))
    client = research.SourceClient(tmp_path, "run")
    with pytest.raises(ValueError, match="single path component"):
        client.fetch("https://example.test/response", name)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("day", ["2026-11-23", "20261123/../outside", "20260230"])
def test_h10_calendar_rejects_malformed_dates_before_fetching_archives(tmp_path, monkeypatch, day):
    calendar = tmp_path / "calendar.json"
    calendar.write_text(json.dumps([{"Months": [{"Dates": [day]}]}]))
    monkeypatch.setattr(research, "ThreadPoolExecutor", lambda *a, **k: pytest.fail("invalid calendar reached workers"))
    client = SimpleNamespace(fetch=lambda *a, **k: calendar)
    with pytest.raises(ValueError):
        research._fx(client, pd.Timestamp("2026-11-23"), "2026-01-01", lambda **event: None)


def test_partial_unit_retries_and_recovers_newly_available_component(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    available, calls = [False], []

    def fund(client, symbol, cutoff, directory):
        calls.append(symbol)
        missing = [] if available[0] else ["reports/" + symbol]
        result = [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "unit_nav": [1.]}), {"missing_datasets": missing}, "test")]
        if available[0]:
            result.append(("reports/" + symbol, pd.DataFrame({"date": [cutoff], "notice_id": ["one"], "title": ["report"]}), {}, "test"))
        return result

    monkeypatch.setattr(research, "_fund", fund)
    assert research.update(tmp_path, ["513100.SS"])["failed_units"]
    available[0] = True
    assert not research.update(tmp_path, ["513100.SS"])["failed_units"]
    assert calls == ["513100.SS", "513100.SS"]
    assert research._manifest(tmp_path / "etf_research")["units"]["513100.SS"]["status"] == "ok"


def test_existing_etf_universe_excludes_stocks_and_uses_core_when_uninitialized(
    tmp_path,
):
    assert research.local_etfs(tmp_path) == research.CORE_ETFS
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        for symbol in ["600000.SS", "513100.SS", "159919.SZ", "159900.SZ"]:
            writer.conn.execute(
                "INSERT INTO stocks (symbol,date,close) VALUES (?, '2020-01-02', 1)",
                [symbol],
            )
    assert research.local_etfs(tmp_path) == ["159919.SZ", "513100.SS"]


def test_default_universe_excludes_verified_delisted_etfs_but_retains_history(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,close) VALUES ('159522.SZ','2024-08-19',1), ('513100.SS','2026-11-20',1)")
        writer.conn.execute("INSERT INTO stock_metadata(symbol,de_listed_date) VALUES ('159522.SZ','2024-08-28')")
    assert research.local_etfs(tmp_path) == ["513100.SS"]
    assert research.local_etfs(tmp_path, ["159522.SZ"]) == ["159522.SZ"]
    assert research.local_etfs(tmp_path, cutoff=pd.Timestamp("2024-08-20")) == ["159522.SZ", "513100.SS"]
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        assert writer.conn.execute("SELECT COUNT(*) FROM stocks WHERE symbol='159522.SZ'").fetchone()[0] == 1
        writer.conn.execute("DELETE FROM stocks WHERE symbol='513100.SS'")
    assert research.local_etfs(tmp_path) == []


def test_money_market_fund_saves_and_exports_yields_instead_of_nav(tmp_path, monkeypatch):
    fund = research._fund
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "_fund", fund)
    date = pd.Timestamp("2026-11-20")
    stamp = int(date.tz_localize("Asia/Shanghai").timestamp() * 1000)
    source = tmp_path / "fund.js"
    source.write_text('var fS_code="159001"; var fS_name="货币ETF"; var ishb=true; '
                      'var Data_millionCopiesIncome=' + json.dumps([[stamp, 0.25]]) + '; '
                      'var Data_sevenDaysYearIncome=' + json.dumps([[stamp, 0.95]]) + ';')
    monkeypatch.setattr(research.SourceClient, "fetch", lambda *args, **kwargs: source)
    monkeypatch.setattr(research.parsers, "profile_fields", lambda *args: {"基金代码": "159001"})
    monkeypatch.setattr(research.parsers, "share_history", lambda *args: pd.DataFrame({"date": [date]}))
    monkeypatch.setattr(research, "_reports", lambda *args: pd.DataFrame({"publication_date": [date], "notice_id": ["one"]}))
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_market_data("159001.SZ", pd.DataFrame({"open": [100.], "close": [100.], "high": [100.],
                                  "low": [100.], "volume": [1000.], "money": [100000.]}, index=[date]))
    result = research.update(tmp_path, ["159001.SZ"], end="2026-11-20")
    assert not result["failed_units"]
    manifest = research._manifest(tmp_path / "etf_research")
    assert "nav/159001.SZ" not in manifest["datasets"]
    record = manifest["datasets"]["money_market/159001.SZ"]
    assert record["identity"]["fund_type"] == "money_market"
    research.export(tmp_path, tmp_path / "export")
    frame = pd.read_parquet(tmp_path / "export/etf_research/money_market/159001.SZ.parquet")
    assert frame.income_per_10000.iloc[0] == 0.25
    assert "unit_nav" not in frame and not frame.signal_eligible.any()


def test_source_unavailable_is_classified_without_marking_refresh_complete(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    def missing(*args):
        raise research.parsers.SourceUnavailable("来源无行情记录")
    monkeypatch.setattr(research, "_fund", missing)
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert result["failed_units"][0]["category"] == "source_unavailable"
    assert result["failed_units"][0]["status"] == "failed"
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])


def test_browser_http_failure_is_reported_as_transport_error(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    def failed(*args):
        raise research.browser_requests.exceptions.HTTPError("provider refused request")
    monkeypatch.setattr(research, "_fund", failed)
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert result["failed_units"][0]["category"] == "transport_error"
    assert "provider refused request" in result["failed_units"][0]["detail"]


def test_cli_distinguishes_partial_data_from_failed_refresh(tmp_path, monkeypatch, capsys):
    from scripts import download_etf_research
    monkeypatch.setattr(download_etf_research, "update", lambda *args: {
        "written": 10, "skipped": 0, "failed_units": [
            {"unit": "158000.SZ", "status": "partial", "category": "source_empty", "detail": "没有公告"},
            {"unit": "159917.SZ", "status": "failed", "category": "source_unavailable", "detail": "页面不存在"},
        ]})
    assert download_etf_research.main(["--data-dir", str(tmp_path), "--symbols", "158000.SZ,159917.SZ",
                                      "--end-date", "2026-11-20"]) == 1
    output = capsys.readouterr().out
    assert "失败 1 个，资料不完整 1 个" in output
    assert "资料不完整，已保存可用数据" in output
    assert "source_unavailable" in output


@pytest.mark.parametrize(
    "current,expected",
    [
        ("2026-11-20 15:00", "2026-11-19"),
        ("2026-11-20 16:00", "2026-11-20"),
        ("2026-11-21 16:00", "2026-11-20"),
        ("2025-10-01 16:00", "2025-09-30"),
        ("2025-10-08 16:00", "2025-09-30"),
        ("2025-10-09 15:00", "2025-09-30"),
        ("2025-10-09 16:00", "2025-10-09"),
    ],
)
def test_default_date_tracks_current_china_time_without_fixed_research_cutoff(
    monkeypatch, current, expected
):
    real = pd.Timestamp(current, tz="Asia/Shanghai")
    monkeypatch.setattr(
        research,
        "pd",
        SimpleNamespace(
            Timestamp=SimpleNamespace(now=lambda **kwargs: real), Timedelta=pd.Timedelta
        ),
    )
    assert str(research.default_end_date().date()) == expected


@pytest.mark.parametrize('current,end,expected', [
    ('2027-01-01 18:00', '2026-11-20', '2026-11-20'),
    ('2027-01-01 18:00', '2026-11-22', '2026-11-20'),
    ('2026-11-20 15:00', '2026-11-20', '2026-11-19'),
])
def test_explicit_historical_cutoff_uses_requested_calendar_range(monkeypatch, current, end, expected):
    class Clock(pd.Timestamp):
        @classmethod
        def now(cls, **kwargs):
            return pd.Timestamp(current, tz='Asia/Shanghai')

    monkeypatch.setattr(research, 'pd', SimpleNamespace(Timestamp=Clock, Timedelta=pd.Timedelta, isna=pd.isna))
    assert research.date_range('2026-11-18', end) == ('2026-11-18', pd.Timestamp(expected))


def test_unknown_calendar_horizon_still_rejects_latest_and_explicit_requests(monkeypatch):
    class Clock(pd.Timestamp):
        @classmethod
        def now(cls, **kwargs):
            return pd.Timestamp('2027-01-05 18:00', tz='Asia/Shanghai')

    monkeypatch.setattr(research, 'pd', SimpleNamespace(Timestamp=Clock, Timedelta=pd.Timedelta, isna=pd.isna))
    with pytest.raises(ValueError, match='calendar does not cover'):
        research.default_end_date()
    with pytest.raises(ValueError, match='calendar does not cover'):
        research.date_range('2027-01-04', '2027-01-05')


def test_history_merge_keeps_committed_local_revision_over_new_fallback(tmp_path):
    from hashlib import sha256
    root = tmp_path
    old = pd.DataFrame({"date": pd.to_datetime(["2026-11-19"]), "close": [2.], "source": ["SimTradeData stocks 未复权日线"]})
    path = root / "old.parquet"
    old.to_parquet(path)
    previous = {"path": path.name, "sha256": sha256(path.read_bytes()).hexdigest()}
    new = pd.DataFrame({"date": pd.to_datetime(["2026-11-19", "2026-11-20"]), "close": [1., 3.], "source": ["EastMoney fqt=0"] * 2})
    merged, _ = research._merge_history(root, "unadjusted/513100.SS", new, previous)
    assert merged.close.tolist() == [2., 3.]
    corrected = old.assign(close=2.5)
    merged, _ = research._merge_history(root, "unadjusted/513100.SS", corrected, previous)
    assert merged.close.tolist() == [2.5]


def test_partial_refresh_keeps_the_entire_previous_dataset_group(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    def complete(client, symbol, cutoff, directory):
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "unit_nav": [1.]}), {}, ""),
                ("shares/" + symbol, pd.DataFrame({"date": [cutoff], "total_shares": [10.]}), {}, "")]
    monkeypatch.setattr(research, "_fund", complete)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    before = research._manifest(tmp_path / "etf_research")["datasets"]
    def partial(client, symbol, cutoff, directory):
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "unit_nav": [2.]}),
                 {"missing_datasets": ["shares/" + symbol]}, "")]
    monkeypatch.setattr(research, "_fund", partial)
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)
    assert result["failed_units"]
    assert research._manifest(tmp_path / "etf_research")["datasets"] == before


def test_same_scope_skips_but_refresh_requeries_and_preserves_history(
    tmp_path, monkeypatch
):
    calls = fake_sources(monkeypatch)
    first = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert not first["failed_units"]
    count = len(calls)
    assert not research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    repeat = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert repeat["skipped"] == 8 and len(calls) == count
    research.update(tmp_path, ["513100.SS"], end="2026-11-26", force=True)
    manifest = research._manifest(tmp_path / "etf_research")
    frame = pd.read_parquet(
        tmp_path / "etf_research" / manifest["datasets"]["nav/513100.SS"]["path"]
    )
    assert frame.date.dt.strftime("%Y-%m-%d").tolist() == ["2026-11-20", "2026-11-26"]


def test_failed_refresh_keeps_last_valid_dataset_and_remains_pending(
    tmp_path, monkeypatch
):
    fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    old = research._manifest(tmp_path / "etf_research")["datasets"]["nav/513100.SS"]
    assert not research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    monkeypatch.setattr(
        research,
        "_fund",
        lambda *args: (_ for _ in ()).throw(ValueError("source unavailable")),
    )
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)
    assert result["failed_units"][0]["unit"] == "513100.SS"
    assert (
        research._manifest(tmp_path / "etf_research")["datasets"]["nav/513100.SS"]
        == old
    )
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])


def test_partial_source_preserves_available_data_and_reports_missing_components(tmp_path, monkeypatch):
    calls = fake_sources(monkeypatch)
    def partial(client, symbol, cutoff, directory):
        calls.append("nav/" + symbol)
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "unit_nav": [1.]}),
                 {"missing_datasets": ["reports/" + symbol]}, "publication time unknown")]

    monkeypatch.setattr(research, "_fund", partial)
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert result["failed_units"][0]["unit"] == "513100.SS"
    manifest = research._manifest(tmp_path / "etf_research")
    assert manifest["units"]["513100.SS"]["status"] == "partial"
    assert result["failed_units"][0]["status"] == "partial"
    assert result["failed_units"][0]["category"] == "source_empty"
    assert manifest["units"]["513100.SS"]["category"] == "source_empty"
    assert "nav/513100.SS" in manifest["datasets"]
    assert "reports/513100.SS" not in manifest["datasets"]
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    before = research._manifest(tmp_path / "etf_research")["datasets"]
    count = len(calls)
    repeated = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert repeated["failed_units"] == result["failed_units"]
    assert research._manifest(tmp_path / "etf_research")["datasets"] == before
    assert len(calls) == count + 1


def test_empty_report_source_is_distinct_from_missing_page(tmp_path):
    path = tmp_path / "reports.json"
    path.write_text(json.dumps({"Data": [], "TotalCount": 0, "ErrCode": 0}))
    client = SimpleNamespace(fetch=lambda *args, **kwargs: path)
    result = research._reports(client, "158000", pd.Timestamp("2026-12-01"))
    assert result.empty and "available_at" in result.columns
    path.write_text(json.dumps({"Data": [], "TotalCount": 10, "ErrCode": 0}))
    with pytest.raises(ValueError, match="公告为空或分页缺失"):
        research._reports(client, "158000", pd.Timestamp("2026-12-01"))


def test_partial_manifest_write_failure_reports_only_the_final_failure(tmp_path, monkeypatch):
    from pathlib import Path
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "_fund", lambda client, symbol, cutoff, directory: [
        ("nav/" + symbol, pd.DataFrame({"date": [cutoff], "unit_nav": [1.]}),
         {"missing_datasets": ["reports/" + symbol]}, "publication time unknown")])
    original = Path.replace
    rejected = []
    def replace(path, target):
        if path.name == "manifest.json.tmp" and not rejected:
            rejected.append(True)
            raise OSError("simulated manifest write failure")
        return original(path, target)
    monkeypatch.setattr(Path, "replace", replace)
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert len(result["failed_units"]) == 1
    assert "simulated manifest write failure" in result["failed_units"][0]["detail"]
    assert research._manifest(tmp_path / "etf_research")["units"]["513100.SS"]["status"] == "failed"


def test_eastmoney_market_uses_the_working_browser_compatible_transport(monkeypatch):
    calls = []
    def request(method, url, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, content=b"{}", raise_for_status=lambda: None)
    monkeypatch.setattr(research.browser_requests, "request", request)
    result = research._response("https://push2his.eastmoney.com/api/qt/stock/kline/get", None, {"User-Agent": "Mozilla/5.0"})
    assert result.content == b"{}"
    assert calls[0]["impersonate"] == "chrome"


def test_fund_source_connection_failure_uses_browser_fallback_without_hiding_http_errors(monkeypatch):
    monkeypatch.setattr(research.requests, 'request', lambda *args, **kwargs: (_ for _ in ()).throw(research.requests.ConnectionError('closed')))
    calls = []
    def browser(method, url, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, content=b'fund data', raise_for_status=lambda: None)
    monkeypatch.setattr(research.browser_requests, 'request', browser)
    assert research._response('https://fund.eastmoney.com/pingzhongdata/511680.js', None, {'User-Agent':'Mozilla/5.0'}).content == b'fund data'
    assert calls[0]['impersonate'] == 'chrome' and 'User-Agent' not in calls[0]['headers']
    response = research.requests.Response()
    response.status_code = 403
    monkeypatch.setattr(research.requests, 'request', lambda *args, **kwargs: response)
    monkeypatch.setattr(research.browser_requests, 'request', lambda *args, **kwargs: pytest.fail('HTTP refusal must not be treated as a closed connection'))
    with pytest.raises(research.requests.HTTPError):
        research._response('https://fund.eastmoney.com/pingzhongdata/511680.js', None, {})


def test_export_includes_supplemental_data_and_rejects_corruption(
    tmp_path, monkeypatch
):
    fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    target = tmp_path / "export"
    assert research.export(tmp_path, target) == 8
    assert (target / "etf_research/nav/513100.SS.parquet").is_file()
    manifest = research._manifest(tmp_path / "etf_research")
    path = tmp_path / "etf_research" / manifest["datasets"]["nav/513100.SS"]["path"]
    path.write_bytes(b"damaged")
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    with pytest.raises(ValueError, match="损坏"):
        research.export(tmp_path, tmp_path / "another_export")


def test_invalid_symbols_are_rejected_before_network_or_filesystem_writes(tmp_path):
    with pytest.raises(ValueError, match="ETF"):
        research.update(tmp_path, ["../../not-an-etf"])
    assert not (tmp_path / "etf_research").exists()


def test_immutable_verified_fx_cache_survives_force_refresh(tmp_path, monkeypatch):
    client = research.SourceClient(tmp_path, "run")
    response = SimpleNamespace(
        content=b"historical release", status_code=200, raise_for_status=lambda: None
    )
    monkeypatch.setattr(research.requests, "request", lambda *args, **kwargs: response)
    path = client.fetch("https://example.test/history", "release.html", immutable=True)
    metadata = path.with_suffix(".html.meta.json")
    record = json.loads(metadata.read_text())
    record["validated"] = True
    metadata.write_text(json.dumps(record))
    monkeypatch.setattr(
        research.requests,
        "request",
        lambda *args, **kwargs: pytest.fail(
            "Immutable verified history must avoid network"
        ),
    )
    assert (
        research.SourceClient(tmp_path, "new-run", force=True).fetch(
            "https://example.test/history", "release.html", immutable=True
        )
        == path
    )


def test_web_stock_only_request_does_not_download_etf_sources(tmp_path, monkeypatch):
    from simtradedata.web.operations import update_etf_research

    monkeypatch.setattr(
        research, "update", lambda *args, **kwargs: pytest.fail("stock scope")
    )
    assert not update_etf_research(tmp_path, {"request": {"symbols": ["600000.SS"]}})[
        "failed_units"
    ]


@pytest.mark.parametrize("symbols,expected", [([], "2026-11-17"), (["159919.SZ"], "2026-11-18")])
def test_daily_supplement_covers_existing_history_outside_price_gap(tmp_path, monkeypatch, symbols, expected):
    from simtradedata.web.operations import update_etf_research
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        for symbol, day in [("600000.SS", "2026-11-17"), ("159919.SZ", "2026-11-18")]:
            writer.write_market_data(symbol, pd.DataFrame({"close": [1.], "volume": [100]}, index=pd.to_datetime([day])))
    observed = []
    monkeypatch.setattr(research, "update", lambda directory, selected, start, end, force, **kwargs:
                        observed.append((start, end)) or {"failed_units": []})
    update_etf_research(tmp_path, {"request": {"dataset": "daily", "symbols": symbols,
                        "start_date": "2026-11-19", "end_date": "2026-11-20", "mode": "auto"}})
    assert observed == [(expected, "2026-11-20")]


def test_web_auto_plan_checks_supplements_even_when_daily_prices_are_complete(
    tmp_path, monkeypatch
):
    from simtradedata.web.jobs import JobManager

    manager = JobManager(tmp_path)
    manager.etf_catalogue = SimpleNamespace()
    monkeypatch.setattr(research, "pending", lambda *args: True)
    request = {
        "dataset": "daily",
        "mode": "auto",
        "symbols": ["513100.SS"],
        "start_date": "2020-01-01",
        "end_date": "2020-01-03",
    }
    result = manager._include_etfs(request, {"work_pending": False})
    assert result["work_pending"]


def test_late_published_nav_is_rechecked_even_when_cutoff_date_has_not_changed(
    tmp_path, monkeypatch
):
    calls = fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    manifest_path = tmp_path / "etf_research/manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["units"]["513100.SS"]["checked_at_utc"] = str(
        pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=7)
    )
    manifest_path.write_text(json.dumps(manifest))
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    before = len(calls)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert calls[before:] == ["nav/513100.SS"]


def test_post_requests_send_form_content_type(tmp_path, monkeypatch):
    captured = []
    response = SimpleNamespace(
        content=b"{}", status_code=200, raise_for_status=lambda: None
    )
    monkeypatch.setattr(
        research.requests,
        "request",
        lambda *args, **kwargs: captured.append(kwargs) or response,
    )
    research.SourceClient(tmp_path, "run").fetch(
        "https://example.test/history", "history.json", post="id=XNDX"
    )
    assert captured[0]["headers"]["Content-Type"] == "application/x-www-form-urlencoded"


def test_mid_unit_failure_preserves_all_previous_datasets(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])

    def fund(client, symbol, cutoff, directory):
        return [
            (
                key + "/" + symbol,
                pd.DataFrame({"date": [cutoff], "value": [1.0]}),
                {},
                "test",
            )
            for key in ["nav", "shares"]
        ]

    monkeypatch.setattr(research, "_fund", fund)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    previous = research._manifest(tmp_path / "etf_research")["datasets"]
    previous_files = set((tmp_path / "etf_research/versions").rglob("*.parquet"))
    merge = research._merge_history

    def fail_second_dataset(root, key, frame, old):
        if key.startswith("shares/"):
            raise ValueError("second dataset failed")
        return merge(root, key, frame, old)

    monkeypatch.setattr(research, "_merge_history", fail_second_dataset)
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-26", force=True)
    assert result["failed_units"][0]["unit"] == "513100.SS"
    assert research._manifest(tmp_path / "etf_research")["datasets"] == previous
    assert result["written"] == 0
    assert (
        set((tmp_path / "etf_research/versions").rglob("*.parquet")) == previous_files
    )


def test_shorter_refresh_does_not_certify_the_previous_longer_range(
    tmp_path, monkeypatch
):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    research.update(tmp_path, ["513100.SS"], end="2026-11-26")
    research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)
    assert not research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    assert research.pending(tmp_path, "2013-01-01", "2026-11-26", ["513100.SS"])
    manifest = research._manifest(tmp_path / "etf_research")
    assert manifest["datasets"]["nav/513100.SS"]["end"] == "2026-11-26"


def test_parser_upgrade_cannot_certify_an_untouched_etf(tmp_path, monkeypatch):
    calls = fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    monkeypatch.setattr(research, "_parser_hash", lambda: "parser-v1")
    research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-20")
    monkeypatch.setattr(research, "_parser_hash", lambda: "parser-v2")
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert not research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513500.SS"])
    before = len(calls)
    research.update(tmp_path, ["513500.SS"], end="2026-11-20")
    assert len(calls) == before + 1


def test_empty_provider_result_is_failed_and_remains_pending(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    monkeypatch.setattr(research, "_fund", lambda *args: [])
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert result["failed_units"][0]["unit"] == "513100.SS"
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])


@pytest.mark.parametrize("lifecycle", ["holiday", "delisted", "halted"])
def test_local_unadjusted_prices_use_the_existing_calendar_contract(
    tmp_path, monkeypatch, lifecycle
):
    date = pd.Timestamp({"holiday": "2026-11-25", "delisted": "2026-11-20", "halted": "2026-11-18"}[lifecycle])
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_market_data(
            "513100.SS",
            pd.DataFrame(
                {
                    "open": [1.0],
                    "high": [1.1],
                    "low": [0.9],
                    "close": [1.0],
                    "volume": [1000.0],
                    "money": [1000.0],
                },
                index=[date],
            ),
        )
        writer.conn.execute(
            "CREATE TABLE exchange_calendar(date DATE PRIMARY KEY, is_trading_day BOOLEAN NOT NULL)"
        )
        if lifecycle == "holiday":
            writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-11-25', true), ('2026-11-26', false)")
        else:
            from simtradedata.web.etf_listing import store_delisting
            for day in pd.date_range("2026-11-18", "2026-11-23"):
                writer.conn.execute("INSERT INTO exchange_calendar VALUES (?,?)", [day.date(), day.weekday() < 5])
            store_delisting(writer, {"symbol": "513100.SS", "name": "Test ETF", "de_listed_date": "2026-11-23",
                                     "halt_start": "2026-11-19" if lifecycle == "halted" else None})
    raw = tmp_path / "source.txt"
    raw.write_text("stub")

    def fetch(url, *args, **kwargs):
        assert "push2his" not in url, (
            "Complete local prices must avoid the fallback provider"
        )
        return raw

    monkeypatch.setattr(
        research.parsers,
        "nav_frame",
        lambda *args: pd.DataFrame({"date": [date], "unit_nav": [1.0]}),
    )
    monkeypatch.setattr(
        research.parsers, "profile_fields", lambda *args: {"基金代码": "513100"}
    )
    monkeypatch.setattr(
        research.parsers, "share_history", lambda *args: pd.DataFrame({"date": [date]})
    )
    monkeypatch.setattr(research.parsers, "js_value", lambda *args: "Test ETF")
    monkeypatch.setattr(
        research, "_reports", lambda *args: pd.DataFrame({"publication_date": [date]})
    )
    datasets = research._fund(
        SimpleNamespace(fetch=fetch), "513100.SS", pd.Timestamp("2026-11-26"), tmp_path
    )
    key, prices, identity, _ = datasets[-1]
    assert key == "unadjusted/513100.SS"
    assert prices.date.tolist() == [date]
    assert identity["source"] == "SimTradeData stocks 未复权日线"


def test_compact_start_date_requests_earlier_fx_archives(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"], start="2024-10-01", end="2026-11-20")
    starts = []
    fx = research._fx
    monkeypatch.setattr(research, "_fx", lambda client, cutoff, start, emit: starts.append(start) or fx(client, cutoff, start, emit))
    assert research.pending(tmp_path, "20240201", "20261120", ["513100.SS"])
    research.update(tmp_path, ["513100.SS"], start="20240201", end="20261120")
    assert starts == ["2024-02-01"]
    assert not research.pending(tmp_path, "2024-02-01", "2026-11-20", ["513100.SS"])


def test_local_price_arrival_and_revision_invalidate_receipts(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])

    def fund(client, symbol, cutoff, directory):
        market, _, client.local_input_sha256 = research._local_market(directory, symbol, cutoff)
        source = "local" if not market.empty else "fallback"
        if market.empty:
            market = pd.DataFrame({"date": [cutoff], "close": [1.0]})
        market["source"] = source
        return [("unadjusted/" + symbol, market, {"source": source}, "test")]

    monkeypatch.setattr(research, "_fund", fund)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert research.update(tmp_path, ["513100.SS"], end="2026-11-20")["skipped"] == 1
    for value in [2.0, 3.0]:
        with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
            writer.conn.execute("INSERT OR REPLACE INTO stocks(symbol,date,close) VALUES ('513100.SS','2026-11-20',?)", [value])
        assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
        assert research.update(tmp_path, ["513100.SS"], end="2026-11-20")["skipped"] == 0
        assert not research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    research.export(tmp_path, tmp_path / "export")
    frame = pd.read_parquet(tmp_path / "export/etf_research/unadjusted/513100.SS.parquet")
    assert frame.close.tolist() == [3.0]
    assert frame.source.tolist() == ["local"]


def test_merged_price_history_keeps_legacy_and_current_sources(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    origin = "EastMoney fqt=0"

    def fund(client, symbol, cutoff, directory):
        return [("unadjusted/" + symbol, pd.DataFrame({"date": [cutoff], "close": [1.0]}), {"source": origin}, "test")]

    monkeypatch.setattr(research, "_fund", fund)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    origin = "SimTradeData stocks 未复权日线"
    research.update(tmp_path, ["513100.SS"], end="2026-11-26", force=True)
    research.export(tmp_path, tmp_path / "export")
    frame = pd.read_parquet(tmp_path / "export/etf_research/unadjusted/513100.SS.parquet")
    assert frame.source.tolist() == ["EastMoney fqt=0", "SimTradeData stocks 未复权日线"]
    record = research._manifest(tmp_path / "export/etf_research")["datasets"]["unadjusted/513100.SS"]
    assert record["identity"]["source"] == "mixed"


def test_failed_manifest_publication_cleans_only_uncommitted_files(tmp_path, monkeypatch):
    from pathlib import Path

    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    root = tmp_path / "etf_research"
    previous = research._manifest(root)["datasets"]
    files = set(root.rglob("*.parquet"))
    replace = Path.replace
    failures = []

    def fail_once(path, target):
        if path.name == "manifest.json.tmp" and not failures:
            failures.append(True)
            raise OSError("publication failed")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_once)
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-26", force=True)
    assert result["written"] == 0
    assert result["failed_units"][0]["detail"] == "publication failed"
    assert research._manifest(root)["datasets"] == previous
    assert set(root.rglob("*.parquet")) == files
    assert not (root / "manifest.json.tmp").exists()
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-26")["failed_units"]


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_restore_exact_backup_recovers_update_and_export(tmp_path, monkeypatch, damage):
    fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    research.export(tmp_path, tmp_path / "backup")
    root = tmp_path / "etf_research"
    key = "nav/513100.SS"
    record = research._manifest(root)["datasets"][key]
    path = root / record["path"]
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"damaged")
    failed = research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)
    assert failed["failed_units"]
    research.restore_dataset(tmp_path, key, tmp_path / "backup/etf_research/nav/513100.SS.parquet")
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-20")["failed_units"]
    assert research.export(tmp_path, tmp_path / "export") == 8


def test_restore_rejects_partial_history_without_changing_manifest(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    root = tmp_path / "etf_research"
    manifest = (root / "manifest.json").read_bytes()
    record = research._manifest(root)["datasets"]["nav/513100.SS"]
    path = root / record["path"]
    path.unlink()
    partial = tmp_path / "partial.parquet"
    pd.DataFrame({"date": [pd.Timestamp("2026-11-19")], "close": [1.0]}).to_parquet(partial)
    with pytest.raises(ValueError, match="哈希"):
        research.restore_dataset(tmp_path, "nav/513100.SS", partial)
    assert not path.exists()
    assert (root / "manifest.json").read_bytes() == manifest


def test_fx_archive_boundary_does_not_drift_to_earliest_observation(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", ["usd_cny"])
    starts = []

    def fx(client, cutoff, start, emit):
        starts.append(start)
        date = pd.Timestamp(start) - pd.Timedelta(days=20)
        return [("fx/usd_cny", pd.DataFrame({"date": [date], "publication_date": [date + pd.Timedelta(days=7)], "usd_cny": [7.0]}), {}, "test")]

    monkeypatch.setattr(research, "_fx", fx)
    for _ in range(3):
        result = research.update(tmp_path, ["513100.SS"], start="2024-06-01", end="2026-11-20", force=True)
        assert not result["failed_units"]
        record = research._manifest(tmp_path / "etf_research")["datasets"]["fx/usd_cny"]
        frame = pd.read_parquet(tmp_path / "etf_research" / record["path"])
        assert frame.date.min() < pd.Timestamp("2024-06-01")
    assert starts == ["2024-06-01"] * 3


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_immutable_refetch_does_not_overwrite_previous_evidence(tmp_path, monkeypatch, damage):
    response = SimpleNamespace(content=b"original release", status_code=200, raise_for_status=lambda: None)
    monkeypatch.setattr(research.requests, "request", lambda *args, **kwargs: response)
    original = research.SourceClient(tmp_path, "old").fetch("https://example.test/history", "release.html", immutable=True)
    metadata = original.with_suffix(".html.meta.json")
    record = json.loads(metadata.read_text())
    record["validated"] = True
    metadata.write_text(json.dumps(record))
    if damage == "missing":
        metadata.unlink()
    else:
        metadata.write_text("invalid metadata")
    response.content = b"rejected replacement"
    replacement = research.SourceClient(tmp_path, "new").fetch("https://example.test/history", "release.html", immutable=True)
    assert replacement != original
    assert original.read_bytes() == b"original release"
    assert replacement.read_bytes() == b"rejected replacement"
    assert not json.loads(replacement.with_suffix(".html.meta.json").read_text()).get("validated")
    if damage == "missing":
        assert not metadata.exists()
    else:
        assert metadata.read_text() == "invalid metadata"


def test_fallback_fills_latest_bar_without_overwriting_local_revision(tmp_path, monkeypatch):
    date = pd.Timestamp("2026-11-19")
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_market_data("513100.SS", pd.DataFrame({"open": [2.0], "high": [2.1], "low": [1.9], "close": [2.0], "volume": [1000.0], "money": [2000.0]}, index=[date]))
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"data": {"code": "513100", "name": "ETF", "klines": ["2026-11-19,1,1,1.1,0.9,10,1000", "2026-11-20,3,3,3.1,2.9,10,3000"]}}))
    monkeypatch.setattr(research.parsers, "nav_frame", lambda *args: pd.DataFrame({"date": [date], "unit_nav": [1.0]}))
    monkeypatch.setattr(research.parsers, "profile_fields", lambda *args: {"基金代码": "513100"})
    monkeypatch.setattr(research.parsers, "share_history", lambda *args: pd.DataFrame({"date": [date]}))
    monkeypatch.setattr(research.parsers, "js_value", lambda *args: "Test ETF")
    monkeypatch.setattr(research, "_reports", lambda *args: pd.DataFrame({"publication_date": [date], "notice_id": ["report1"]}))
    client = SimpleNamespace(fetch=lambda *args, **kwargs: source)
    _, frame, identity, _ = research._fund(client, "513100.SS", pd.Timestamp("2026-11-20"), tmp_path)[-1]
    assert frame.close.tolist() == [2.0, 3.0]
    assert frame.source.tolist() == ["SimTradeData stocks 未复权日线", "EastMoney fqt=0"]
    assert frame.volume.tolist() == [1000.0, 1000.0]
    assert identity["source"] == "mixed"
    assert client.local_input_sha256 == research._local_market(tmp_path, "513100.SS", pd.Timestamp("2026-11-20"))[2]
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("CREATE TABLE exchange_calendar(date DATE PRIMARY KEY, is_trading_day BOOLEAN NOT NULL)")
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-11-19', true), ('2026-11-20', true)")
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    monkeypatch.setattr(research.SourceClient, "fetch", lambda *args, **kwargs: source)
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-20")["failed_units"]
    old_record = research._manifest(tmp_path / "etf_research")["datasets"]["unadjusted/513100.SS"]
    old_path = tmp_path / "etf_research" / old_record["path"]
    payload = json.loads(source.read_text())
    payload["data"]["klines"] = payload["data"]["klines"][:1]
    source.write_text(json.dumps(payload))
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)["failed_units"]
    record = research._manifest(tmp_path / "etf_research")["datasets"]["unadjusted/513100.SS"]
    assert pd.read_parquet(tmp_path / "etf_research" / record["path"]).close.tolist() == [2.0, 3.0]
    fresh = tmp_path / "without_history"
    fresh.mkdir()
    research.shutil.copyfile(tmp_path / "cn.duckdb", fresh / "cn.duckdb")
    failed = research.update(fresh, ["513100.SS"], end="2026-11-20")
    assert "尚未覆盖" in failed["failed_units"][0]["detail"]
    from simtradedata.web.etf_listing import store_delisting
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        store_delisting(writer, {"symbol": "513100.SS", "name": "Test ETF", "de_listed_date": "2026-11-20", "halt_start": None})
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-20")["failed_units"]
    record = research._manifest(tmp_path / "etf_research")["datasets"]["unadjusted/513100.SS"]
    assert pd.read_parquet(tmp_path / "etf_research" / record["path"]).date.tolist() == [date]
    assert pd.Timestamp("2026-11-20") in pd.read_parquet(old_path).date.tolist()


@pytest.mark.parametrize("failure", ["transport", "read"])
def test_h10_retrieval_failure_stays_pending_and_reuses_valid_releases(tmp_path, monkeypatch, failure):
    from pathlib import Path

    fx = research._fx
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "_fx", fx)
    monkeypatch.setattr(research, "REFERENCE_UNITS", ["usd_cny"])
    calls, unavailable = [], [True]

    def response(url, post, headers):
        calls.append(url)
        if url.endswith("releaseDates.json"):
            content = json.dumps([{"Months": [{"Dates": ["20261116", "20261123"]}]}])
        else:
            older = url.endswith("20261116/")
            if older and unavailable[0] and failure == "transport":
                raise research.requests.HTTPError("503 Service Unavailable")
            release, observation = ("November 16, 2026", "Nov. 13") if older else ("November 23, 2026", "Nov. 20")
            content = f"Release Date: {release}<table><tr><th>COUNTRY</th><th>CURRENCY</th><th>{observation}</th></tr><tr><td>CHINA, P.R.</td><td>YUAN</td><td>7.0</td></tr></table>"
        return SimpleNamespace(content=content.encode(), status_code=200, raise_for_status=lambda: None)

    monkeypatch.setattr(research, "_response", response)
    read_text = Path.read_text

    def fail_read(path, *args, **kwargs):
        if failure == "read" and unavailable[0] and path.name == "20261116.html":
            raise OSError("temporary local read failure")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read)
    first = research.update(tmp_path, ["513100.SS"], start="2026-11-01", end="2026-11-23")
    assert first["failed_units"][0]["unit"] == "usd_cny"
    assert research.pending(tmp_path, "2026-11-01", "2026-11-23", ["513100.SS"])
    unavailable[0] = False
    assert not research.update(tmp_path, ["513100.SS"], start="2026-11-01", end="2026-11-23")["failed_units"]
    assert calls.count("https://www.federalreserve.gov/releases/h10/20261123/") == 1
    assert calls.count("https://www.federalreserve.gov/releases/h10/20261116/") == 2
    metadata = [path for path in (tmp_path / "etf_research/raw/h10").rglob("*.meta.json") if json.loads(path.read_text()).get("validated")]
    stats = {path: path.stat().st_mtime_ns for path in metadata}
    write_text = Path.write_text

    def reject_existing_sidecar_write(path, *args, **kwargs):
        if path.name.endswith(".html.meta.json") and path.exists():
            raise AssertionError("validated sidecars must not be rewritten")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", reject_existing_sidecar_write)
    assert not research.update(tmp_path, ["513100.SS"], start="2026-11-01", end="2026-11-23", force=True)["failed_units"]
    assert {path: path.stat().st_mtime_ns for path in metadata} == stats
    assert calls.count("https://www.federalreserve.gov/releases/h10/20261123/") == 1
    assert calls.count("https://www.federalreserve.gov/releases/h10/20261116/") == 2


def test_failed_unit_removes_only_its_new_mutable_evidence(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    monkeypatch.setattr(research, "_response", lambda *args: SimpleNamespace(content=b"response"))

    def fund(client, symbol, cutoff, directory):
        client.fetch("https://example.test/shared", "shared.json")
        if symbol == "513500.SS":
            client.fetch("https://example.test/failed", "failed.json")
            raise ValueError("profile invalid")
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "close": [1.0]}), {}, "test")]

    monkeypatch.setattr(research, "_fund", fund)
    result = research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-20")
    assert len(result["failed_units"]) == 1
    raw = tmp_path / "etf_research/raw"
    assert sorted(path.name for path in raw.rglob("*") if path.is_file()) == ["shared.json", "shared.json.meta.json"]
    assert research.export(tmp_path, tmp_path / "export") == 1


def test_identical_response_evidence_is_reused_and_exported_once(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    content, requests = [b"original"], []

    def response(*args):
        requests.append(True)
        return SimpleNamespace(content=content[0])

    monkeypatch.setattr(research, "_response", response)

    def fund(client, symbol, cutoff, directory):
        client.fetch("https://example.test/source", "source.json")
        return [(key + "/" + symbol, pd.DataFrame({"date": [cutoff], "close": [1.0]}), {}, "test") for key in ["nav", "shares"]]

    monkeypatch.setattr(research, "_fund", fund)
    for _ in range(3):
        assert not research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)["failed_units"]
    root = tmp_path / "etf_research"
    record = research._manifest(root)["datasets"]["nav/513100.SS"]
    assert len(record["sources"]) == 1
    assert len(list((root / "versions").rglob("*.parquet"))) == 2
    assert len(requests) == 3
    content[0] = b"revised"
    research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)
    assert len(research._manifest(root)["datasets"]["nav/513100.SS"]["sources"]) == 2
    assert len(list((root / "versions").rglob("*.parquet"))) == 2
    copies = []
    copyfile = research.shutil.copyfile
    monkeypatch.setattr(research.shutil, "copyfile", lambda source, target: copies.append(source) or copyfile(source, target))
    research.export(tmp_path, tmp_path / "export")
    evidence = [path for path in copies if path.suffix != ".parquet"]
    assert len(evidence) == 4
    assert len(set(evidence)) == 4


@pytest.mark.parametrize("damage", ["raw", "metadata", "non_object"])
@pytest.mark.parametrize("identical", [True, False])
def test_missing_source_requires_equivalent_evidence_for_recovery(tmp_path, monkeypatch, damage, identical):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    content = [b"original"]
    monkeypatch.setattr(research, "_response", lambda *args: SimpleNamespace(content=content[0]))

    def fund(client, symbol, cutoff, directory):
        client.fetch("https://example.test/source", "source.json")
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "close": [1.0]}), {}, "test")]

    monkeypatch.setattr(research, "_fund", fund)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    root = tmp_path / "etf_research"
    previous = research._manifest(root)["datasets"]["nav/513100.SS"]
    metadata = root / previous["sources"][0]
    raw = root / previous["sources"][0][:-len(".meta.json")]
    if damage == "non_object":
        metadata.write_text("null")
    else:
        (raw if damage == "raw" else metadata).unlink()
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    if not identical:
        content[0] = b"changed"
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    if identical:
        assert not result["failed_units"]
        assert research.export(tmp_path, tmp_path / "export") == 1
        current = research._manifest(root)["datasets"]["nav/513100.SS"]
        assert current["sources"] != previous["sources"]
    else:
        assert result["failed_units"]
        assert research._manifest(root)["datasets"]["nav/513100.SS"] == previous
        if raw.exists():
            assert raw.read_bytes() == b"original"


@pytest.mark.parametrize("edit", ["body", "timestamp"])
def test_export_rejects_changed_source_even_when_sidecar_hash_matches(tmp_path, monkeypatch, edit):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    monkeypatch.setattr(research, "_response", lambda *args: SimpleNamespace(content=b"original"))

    def fund(client, symbol, cutoff, directory):
        client.fetch("https://example.test/source", "source.json")
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "close": [1.0]}), {}, "test")]

    monkeypatch.setattr(research, "_fund", fund)
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    root = tmp_path / "etf_research"
    record = research._manifest(root)["datasets"]["nav/513100.SS"]
    metadata = root / record["sources"][0]
    raw = root / record["sources"][0][:-len(".meta.json")]
    payload = json.loads(metadata.read_text())
    if edit == "body":
        raw.write_bytes(b"changed")
        payload["sha256"] = research.hashlib.sha256(raw.read_bytes()).hexdigest()
    else:
        payload["retrieved_at_utc"] = "1999-01-01T00:00:00+00:00"
    metadata.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="清单证据"):
        research.export(tmp_path, tmp_path / "export")
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-20")["failed_units"]
    current = research._manifest(root)["datasets"]["nav/513100.SS"]
    assert current["sources"] != record["sources"]
    assert research.export(tmp_path, tmp_path / "repaired") == 1
    assert current["source_receipts"][current["sources"][0]]["retrieved_at_utc"] != "1999-01-01T00:00:00+00:00"


@pytest.mark.parametrize("status", [200, 206, 302, 304, 100])
def test_source_client_accepts_only_successful_http_status(tmp_path, monkeypatch, status):
    response = research.requests.Response()
    response.status_code = status
    response._content = b'{"ok":true}'
    response.url = "https://example.test/source"
    monkeypatch.setattr(research.requests, "request", lambda *args, **kwargs: response)
    client = research.SourceClient(tmp_path, "run")
    if status == 200:
        assert client.fetch(response.url, "source.json").read_bytes() == response.content
    else:
        with pytest.raises(research.requests.HTTPError):
            client.fetch(response.url, "source.json")
        assert not (tmp_path / "raw").exists()


@pytest.mark.parametrize("invalid_archive", ["Release Date: November 17, 2026", "Release Date: November 16, 2026"])
def test_repeated_rejected_h10_response_has_one_preserved_copy(tmp_path, monkeypatch, invalid_archive):
    fx = research._fx
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "_fx", fx)
    monkeypatch.setattr(research, "REFERENCE_UNITS", ["usd_cny"])
    older_calls = []

    def response(url, post, headers):
        if url.endswith("releaseDates.json"):
            content = json.dumps([{"Months": [{"Dates": ["20261116", "20261123"]}]}])
        else:
            if url.endswith("20261116/"):
                older_calls.append(True)
                content = invalid_archive
            else:
                content = "Release Date: November 23, 2026<table><tr><th>COUNTRY</th><th>CURRENCY</th><th>Nov. 20</th></tr><tr><td>CHINA, P.R.</td><td>YUAN</td><td>7.0</td></tr></table>"
        return SimpleNamespace(content=content.encode())

    monkeypatch.setattr(research, "_response", response)
    for _ in range(3):
        assert not research.update(tmp_path, ["513100.SS"], start="2026-11-01", end="2026-11-23", force=True)["failed_units"]
    assert len(older_calls) == 3
    rejected = research._manifest(tmp_path / "etf_research")["datasets"]["fx/usd_cny"]["identity"]["quarantined"]
    assert rejected[0]["date"] == "20261116"
    assert rejected[0]["detail"]
    assert research._manifest(tmp_path / "etf_research")["datasets"]["fx/usd_cny"]["identity"]["successful_releases"] == 1
    assert len(list((tmp_path / "etf_research/raw").rglob("20261116.html"))) == 1
    assert research.export(tmp_path, tmp_path / "export") == 2


@pytest.mark.parametrize("force", [False, True])
def test_rejected_h10_cache_allows_correction_and_preserves_old_evidence(tmp_path, monkeypatch, force):
    url = "https://www.federalreserve.gov/releases/h10/20261123/"
    old_content = b"Release Date: November 24, 2026"
    calls = []
    monkeypatch.setattr(research, "_response", lambda *args: SimpleNamespace(content=old_content))
    original = research.SourceClient(tmp_path, "old").fetch(url, "20261123.html", immutable=True)
    metadata = original.with_suffix(".html.meta.json")
    record = json.loads(metadata.read_text())
    record["validated"] = True
    metadata.write_text(json.dumps(record))
    original_metadata = metadata.read_bytes()
    receipts = {str(metadata.relative_to(tmp_path)): record}

    def response(request_url, *args):
        calls.append(request_url)
        content = (json.dumps([{"Months": [{"Dates": ["20261123"]}]}]) if request_url.endswith("releaseDates.json")
                   else "Release Date: November 23, 2026<table><tr><th>COUNTRY</th><th>CURRENCY</th><th>Nov. 20</th></tr><tr><td>CHINA, P.R.</td><td>YUAN</td><td>7.0</td></tr></table>")
        return SimpleNamespace(content=content.encode())

    monkeypatch.setattr(research, "_response", response)
    for run in ["old", "next"]:
        client = research.SourceClient(tmp_path, run, force, receipts)
        result = research._fx(client, pd.Timestamp("2026-11-23"), "2026-11-01", lambda **event: None)
        assert result[0][1].publication_date.tolist() == [pd.Timestamp("2026-11-23")]
        for name in client.sources:
            receipts[name] = json.loads((tmp_path / name).read_text())
    assert calls.count(url) == 1
    assert original.read_bytes() == old_content
    assert metadata.read_bytes() == original_metadata


def test_h10_quarantine_does_not_remove_another_workers_run_directory(tmp_path, monkeypatch):
    import threading

    pool = research.ThreadPoolExecutor
    started, older_done = threading.Event(), threading.Event()

    class RecordingPool(pool):
        def submit(self, function, *args, **kwargs):
            future = super().submit(function, *args, **kwargs)
            if args[0] == "20261116":
                future.add_done_callback(lambda result: older_done.set())
            return future

    def response(url, *args):
        if url.endswith("releaseDates.json"):
            content = json.dumps([{"Months": [{"Dates": ["20261116", "20261123"]}]}])
        elif url.endswith("20261116/"):
            assert started.wait(5)
            content = "Release Date: November 17, 2026"
        else:
            started.set()
            assert older_done.wait(5)
            content = "Release Date: November 23, 2026<table><tr><th>COUNTRY</th><th>CURRENCY</th><th>Nov. 20</th></tr><tr><td>CHINA, P.R.</td><td>YUAN</td><td>7.0</td></tr></table>"
        return SimpleNamespace(content=content.encode())

    monkeypatch.setattr(research, "ThreadPoolExecutor", RecordingPool)
    monkeypatch.setattr(research, "_response", response)
    client = research.SourceClient(tmp_path, "run")
    result = research._fx(client, pd.Timestamp("2026-11-23"), "2026-11-01", lambda **event: None)
    assert len(result[0][1]) == 1
    assert (tmp_path / "raw/h10/run/20261123.html").is_file()


def test_immutable_sidecar_write_failure_removes_only_new_snapshot(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(research, "_response", lambda *args: SimpleNamespace(content=b"original"))
    client = research.SourceClient(tmp_path, "run")
    original = client.fetch("https://example.test/old", "old.html", immutable=True)
    metadata = original.with_suffix(".html.meta.json")
    record = json.loads(metadata.read_text())
    record["validated"] = True
    metadata.write_text(json.dumps(record))
    before = metadata.read_bytes()
    write_text = Path.write_text

    def fail_sidecar(path, *args, **kwargs):
        if path.name == "new.html.meta.json":
            raise OSError("sidecar write failed")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_sidecar)
    with pytest.raises(OSError, match="sidecar write"):
        client.fetch("https://example.test/new", "new.html", immutable=True)
    assert not list(tmp_path.rglob("new.html*"))
    assert original.read_bytes() == b"original"
    assert metadata.read_bytes() == before


def test_calendar_hole_does_not_verify_an_earlier_required_session(tmp_path):
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)")
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-11-24',true),('2026-11-26',true)")
        writer.conn.execute("INSERT INTO stocks(symbol,date,close) VALUES ('513100.SS','2026-11-24',1)")
    frame, expected, _ = research._local_market(tmp_path, "513100.SS", pd.Timestamp("2026-11-25"))
    assert str(expected) == "2026-11-25"
    assert not frame.attrs["expected_day_verified"]


def test_verified_h10_publication_values_are_not_replaced_by_refetch(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", ["usd_cny"])
    monkeypatch.setattr(research, "default_end_date", lambda through=None: pd.Timestamp("2026-11-30"))
    revised = [False]

    def fx(*args):
        rows = [("2026-11-20", "2026-11-23", 8.0 if revised[0] else 7.0)]
        if revised[0]:
            rows.append(("2026-11-27", "2026-11-30", 7.5))
        frame = pd.DataFrame(rows, columns=["date", "publication_date", "usd_cny"])
        frame["date"] = pd.to_datetime(frame.date)
        frame["publication_date"] = pd.to_datetime(frame.publication_date)
        return [("fx/usd_cny", frame, {}, "test FX")]

    monkeypatch.setattr(research, "_fx", fx)
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-23")["failed_units"]
    revised[0] = True
    assert not research.update(tmp_path, ["513100.SS"], end="2026-11-30", force=True)["failed_units"]
    record = research._manifest(tmp_path / "etf_research")["datasets"]["fx/usd_cny"]
    frame = pd.read_parquet(tmp_path / "etf_research" / record["path"])
    assert frame.usd_cny.tolist() == [7.0, 7.5]


def test_empty_frame_does_not_certify_refresh_or_replace_valid_history(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    previous = research._manifest(tmp_path / "etf_research")["datasets"]
    monkeypatch.setattr(research, "_fund", lambda *args: [("nav/513100.SS", pd.DataFrame(columns=["date", "close"]), {}, "test")])
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20", force=True)
    assert result["failed_units"]
    assert research._manifest(tmp_path / "etf_research")["datasets"] == previous
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])


@pytest.mark.parametrize("symbols", ["", " ", "513100.SS,", "600000.SS"])
def test_independent_cli_rejects_empty_or_invalid_selection(tmp_path, monkeypatch, symbols):
    from scripts import download_etf_research

    monkeypatch.setattr(download_etf_research, "update", lambda *args: pytest.fail("invalid selection must not update"))
    with pytest.raises(SystemExit) as error:
        download_etf_research.main(["--data-dir", str(tmp_path), "--symbols", symbols])
    assert error.value.code == 2
    assert not (tmp_path / "etf_research").exists()


def test_ingest_implementation_changes_invalidate_current_receipts(tmp_path, monkeypatch):
    from pathlib import Path

    fake_sources(monkeypatch)
    read = Path.read_bytes
    version = [b"ingest-v1"]
    monkeypatch.setattr(Path, "read_bytes", lambda path: version[0] if path == Path(research.__file__) else read(path))
    research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert not research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    version[0] = b"ingest-v2"
    assert research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert not result["failed_units"] and result["skipped"] == 0
    assert not research.pending(tmp_path, "2013-01-01", "2026-11-20", ["513100.SS"])


def test_cleanup_failure_is_reported_without_aborting_other_units(tmp_path, monkeypatch):
    from pathlib import Path

    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-20")
    previous = research._manifest(tmp_path / "etf_research")["datasets"]["nav/513100.SS"]
    monkeypatch.setattr(research, "_response", lambda *args: SimpleNamespace(content=b"response"))

    def fund(client, symbol, cutoff, directory):
        if symbol == "513100.SS":
            client.fetch("https://example.test/failed", "failed.json")
            raise ValueError("profile failed")
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "close": [1.0]}), {}, "test")]

    monkeypatch.setattr(research, "_fund", fund)
    unlink = Path.unlink

    def fail_cleanup(path, *args, **kwargs):
        if path.name == "failed.json":
            raise PermissionError("cannot remove failed response")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_cleanup)
    result = research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-26", force=True)
    assert len(result["failed_units"]) == 1
    assert "profile failed" in result["failed_units"][0]["detail"]
    assert "cleanup failed" in result["failed_units"][0]["detail"]
    manifest = research._manifest(tmp_path / "etf_research")
    assert manifest["datasets"]["nav/513100.SS"] == previous
    assert manifest["units"]["513500.SS"]["status"] == "ok"
    second = manifest["datasets"]["nav/513500.SS"]
    assert "2026-11-26" in pd.read_parquet(tmp_path / "etf_research" / second["path"]).date.dt.strftime("%Y-%m-%d").tolist()


@pytest.mark.parametrize("name,with_file", [("", False), (" ", False), ("", True), (" ", True)])
def test_blank_restore_selection_does_not_start_an_update(tmp_path, monkeypatch, name, with_file):
    from scripts import download_etf_research

    monkeypatch.setattr(download_etf_research, "update", lambda *args: pytest.fail("restore must not update"))
    monkeypatch.setattr(download_etf_research, "restore_dataset", lambda *args: pytest.fail("blank restore must not run"))
    args = ["--data-dir", str(tmp_path), "--restore-dataset", name]
    if with_file:
        args += ["--restore-file", str(tmp_path / "backup.parquet")]
    with pytest.raises(SystemExit) as error:
        download_etf_research.main(args)
    assert error.value.code == 2


def test_failure_receipt_write_error_does_not_stop_later_units(tmp_path, monkeypatch):
    from pathlib import Path

    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-20")
    root = tmp_path / "etf_research"
    previous = research._manifest(root)["datasets"]["nav/513100.SS"]

    def fund(client, symbol, cutoff, directory):
        if symbol == "513100.SS":
            raise ValueError("provider failed")
        return [("nav/" + symbol, pd.DataFrame({"date": [cutoff], "close": [1.0]}), {}, "test")]

    monkeypatch.setattr(research, "_fund", fund)
    write_text = Path.write_text
    fail = [True]

    def fail_once(path, text, *args, **kwargs):
        if path.name == "manifest.json.tmp" and fail[0]:
            fail[0] = False
            raise OSError("failure receipt write failed")
        return write_text(path, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_once)
    result = research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-26", force=True)
    assert len(result["failed_units"]) == 1
    assert "provider failed" in result["failed_units"][0]["detail"]
    assert "failure receipt write failed" in result["failed_units"][0]["detail"]
    manifest = research._manifest(root)
    assert manifest["datasets"]["nav/513100.SS"] == previous
    row = manifest["datasets"]["nav/513500.SS"]
    assert pd.Timestamp("2026-11-26") in pd.read_parquet(root / row["path"]).date.tolist()


def test_disappearing_file_is_stale_and_does_not_abort_later_units(tmp_path, monkeypatch):
    from pathlib import Path

    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-20")
    root = tmp_path / "etf_research"
    record = research._manifest(root)["datasets"]["nav/513100.SS"]
    target = root / record["path"]
    is_file = Path.is_file

    def disappear(path):
        found = is_file(path)
        if path == target and found:
            path.unlink()
        return found

    monkeypatch.setattr(Path, "is_file", disappear)
    result = research.update(tmp_path, ["513100.SS", "513500.SS"], end="2026-11-20")
    assert len(result["failed_units"]) == 1
    assert result["failed_units"][0]["unit"] == "513100.SS"
    assert result["skipped"] == 1


@pytest.mark.parametrize("args", [["--end-date", ""], ["--end-date", " "], ["--start-date", "2020-01-01", "--end-date", "2019-12-31"]])
def test_independent_cli_reports_invalid_dates_without_updating(tmp_path, monkeypatch, args):
    from scripts import download_etf_research

    monkeypatch.setattr(download_etf_research, "update", lambda *args: pytest.fail("invalid dates must not update"))
    with pytest.raises(SystemExit) as error:
        download_etf_research.main(["--data-dir", str(tmp_path), *args])
    assert error.value.code == 2


def test_lifecycle_filter_cannot_publish_an_empty_price_series(tmp_path, monkeypatch):
    fake_sources(monkeypatch)
    monkeypatch.setattr(research, "REFERENCE_UNITS", [])
    monkeypatch.setattr(research, "_fund", lambda *args: [("unadjusted/513100.SS",
        pd.DataFrame({"date": [pd.Timestamp("2026-11-20")], "close": [1.0]}),
        {"de_listed_date": "2026-11-20", "calendar_verified": False}, "test")])
    result = research.update(tmp_path, ["513100.SS"], end="2026-11-20")
    assert result["failed_units"]
    assert not research._manifest(tmp_path / "etf_research")["datasets"]
def test_browser_transport_uses_consistent_impersonation_headers(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from simtradedata import etf_research
    response = SimpleNamespace(status_code=200, content=b"{}", raise_for_status=lambda: None)
    request = Mock(return_value=response)
    monkeypatch.setattr(etf_research.browser_requests, "request", request)
    assert etf_research._response.__wrapped__("https://push2his.eastmoney.com/api/qt/stock/kline/get", None,
        {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com"}) is response
    assert "User-Agent" not in request.call_args.kwargs["headers"]
    assert request.call_args.kwargs["impersonate"] == "chrome"
