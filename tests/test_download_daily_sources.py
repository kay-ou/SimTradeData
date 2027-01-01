"""Default daily ingestion must not fall back to Mootdx OHLCV."""

import sys

import pandas as pd
import pytest

from scripts import download


def setup_download(monkeypatch, args, tdx_ok=True):
    calls = []
    monkeypatch.setattr('simtradedata.etf_research.default_end_date', lambda through=None: pd.Timestamp('2026-11-27'))
    monkeypatch.setattr(sys, "argv", ["download.py", *args])
    monkeypatch.setattr(download, "print_data_status", lambda: None)
    def accept(data_dir, scopes, failures=(), **kwargs):
        if failures:
            raise download.UpdateValidationError('reported stage failure')
        return {'status':'pass'}
    monkeypatch.setattr(download, 'require_updates', accept)
    monkeypatch.setattr(download, "run_calendar_sync", lambda: True)
    monkeypatch.setattr(download, "run_lifecycle_sync", lambda: True)
    monkeypatch.setattr(
        download, "run_tdx_download_and_import", lambda: calls.append("tdx") or tdx_ok
    )
    monkeypatch.setattr(
        download,
        "run_mootdx_download",
        lambda **kwargs: calls.append(("mootdx", kwargs)) or True,
    )
    monkeypatch.setattr(
        download,
        "run_baostock_download",
        lambda **kwargs: calls.append("baostock") or True,
    )
    monkeypatch.setattr(download, "run_etf_research", lambda args: calls.append("etf") or True)
    return calls


def test_default_download_uses_tdx_and_mootdx_only_for_extras(monkeypatch):
    calls = setup_download(monkeypatch, [])
    download.main()
    assert calls[0] == "tdx"
    assert calls[1][0] == "mootdx"
    assert calls[1][1]["skip_ohlcv"] is True
    assert calls[2] == "baostock"
    assert "etf" not in calls


def test_tdx_source_only_downloads_prices_and_calendar(monkeypatch):
    calls = setup_download(monkeypatch, ["--source", "tdx"])
    scopes = []
    monkeypatch.setattr(download, 'require_updates', lambda root, requested, *args: scopes.extend(requested))
    download.main()
    assert calls == ["tdx"]
    assert {scope["dataset"] for scope in scopes} == {"daily", "calendar"}


def test_tdx_source_failure_is_not_success(monkeypatch):
    setup_download(monkeypatch, ["--source", "tdx"], tdx_ok=False)
    with pytest.raises(SystemExit) as error:
        download.main()
    assert error.value.code == 1


def test_failed_primary_does_not_enable_mootdx_daily_fallback(monkeypatch):
    calls = setup_download(monkeypatch, [], tdx_ok=False)
    with pytest.raises(SystemExit) as error:
        download.main()
    assert error.value.code == 1
    assert calls[1][1]["skip_ohlcv"] is True


def test_explicit_mootdx_source_is_extras_only(monkeypatch):
    calls = setup_download(monkeypatch, ["--source", "mootdx"])
    download.main()
    assert len(calls) == 1
    assert calls[0][1]["skip_ohlcv"] is True


def test_acceptance_uses_requested_financial_cache(monkeypatch):
    setup_download(monkeypatch, ['--source','mootdx','--download-dir','custom-financials'])
    scopes = []
    monkeypatch.setattr(download, 'require_updates', lambda root, requested, *args: scopes.extend(requested))
    download.main()
    financial = next(row for row in scopes if row['dataset'] == 'fundamentals')
    assert financial['financial_dir'] == 'custom-financials'


def test_etf_only_acceptance_does_not_require_unrelated_calendar_history(monkeypatch):
    setup_download(monkeypatch, ['--source','etf'])
    scopes = []
    monkeypatch.setattr(download, 'require_updates', lambda root, requested, *args: scopes.extend(requested))
    download.main()
    assert [row['dataset'] for row in scopes] == ['etf_research']


def test_local_tdx_source_does_not_trigger_network_package_download(monkeypatch):
    calls = setup_download(monkeypatch, ["--tdx-source", "snapshot.zip"])
    monkeypatch.setattr(
        download, "run_tdx_import", lambda path: calls.append(("import", path)) or True
    )
    download.main()
    assert calls[0] == ("import", "snapshot.zip")
    assert "tdx" not in calls
    assert calls[1][1]["skip_ohlcv"] is True


def test_etf_only_and_skip_flags(monkeypatch):
    calls = setup_download(monkeypatch, ["--source", "etf"])
    download.main()
    assert calls == ["etf"]
    calls = setup_download(monkeypatch, ["--skip-etf-research"])
    download.main()
    assert "etf" not in calls
    assert calls[0] == "tdx"
    assert calls[1][0] == "mootdx"
    assert calls[2] == "baostock"


def test_etf_only_failure_is_reported(monkeypatch):
    setup_download(monkeypatch, ["--source", "etf"])
    monkeypatch.setattr(download, "run_etf_research", lambda args: False)
    with pytest.raises(SystemExit) as error:
        download.main()
    assert error.value.code == 1


@pytest.mark.parametrize('phase',['run_mootdx_download','run_baostock_download','run_etf_research','run_calendar_sync'])
def test_requested_enrichment_failure_is_not_a_successful_daily_update(monkeypatch, phase):
    setup_download(monkeypatch, ['--etf-symbols','513100.SS'] if phase == 'run_etf_research' else [])
    monkeypatch.setattr(download,phase,lambda *args,**kwargs:False)
    with pytest.raises(SystemExit) as error:
        download.main()
    assert error.value.code==1


def test_etf_only_skip_conflict_is_rejected_before_download(monkeypatch):
    calls = setup_download(monkeypatch, ["--source", "etf", "--skip-etf-research"])
    with pytest.raises(SystemExit) as error:
        download.main()
    assert error.value.code == 2
    assert calls == []


@pytest.mark.parametrize("dates", [["--etf-start-date", "2020-01-01", "--etf-end-date", "2019-12-31"], ["--etf-start-date", "invalid"], ["--etf-end-date", "2999-01-01"], ["--etf-start-date", "NaT"], ["--etf-end-date", ""], ["--etf-end-date", " "]])
def test_invalid_etf_dates_are_rejected_before_primary_downloads(monkeypatch, dates):
    calls = setup_download(monkeypatch, dates)
    with pytest.raises(SystemExit) as error:
        download.main()
    assert error.value.code == 2
    assert calls == []


@pytest.mark.parametrize("end", [None, "2026-11-27"])
def test_etf_default_cutoff_is_resolved_when_its_stage_starts(tmp_path, monkeypatch, end):
    import pandas as pd
    from simtradedata import etf_research as research

    runner = download.run_etf_research
    calls = setup_download(monkeypatch, ["--etf-symbols", "513100.SS", *([] if end is None else ["--etf-end-date", end])])
    monkeypatch.setattr(download, "run_etf_research", runner)
    monkeypatch.setattr(download, "DEFAULT_DB_PATH", str(tmp_path / "cn.duckdb"))
    cutoff = [pd.Timestamp("2026-11-27")]
    monkeypatch.setattr(research, "default_end_date", lambda through=None: cutoff[0])

    def primary():
        cutoff[0] = pd.Timestamp("2026-11-30")
        calls.append("tdx")
        return True

    monkeypatch.setattr(download, "run_tdx_download_and_import", primary)
    observed = []

    def update(directory, symbols, start, requested_end, force):
        observed.append((requested_end, str(research.date_range(start, requested_end)[1].date())))
        return {"failed_units": []}

    monkeypatch.setattr(research, "update", update)
    download.main()
    assert observed == [(end, end or "2026-11-30")]


@pytest.mark.parametrize("symbols", ["", " ", "513100.SS,", "600000.SS", "../../invalid"])
def test_invalid_etf_symbols_fail_before_primary_downloads(monkeypatch, symbols):
    calls = setup_download(monkeypatch, ["--etf-symbols", symbols])
    with pytest.raises(SystemExit) as error:
        download.main()
    assert error.value.code == 2
    assert calls == []


@pytest.mark.parametrize("source", ["all", "etf"])
def test_research_lock_contention_preserves_download_dispatch(tmp_path, monkeypatch, source, capsys):
    from simtradedata.utils.process_lock import ProcessLock

    real_runner = download.run_etf_research
    calls = setup_download(monkeypatch, ["--source", source, *(["--etf-symbols", "513100.SS"] if source == "all" else [])])
    monkeypatch.setattr(download, "run_etf_research", real_runner)
    monkeypatch.setattr(download, "DEFAULT_DB_PATH", str(tmp_path / "cn.duckdb"))
    with ProcessLock(str(tmp_path / ".etf-research.lock")):
        with pytest.raises(SystemExit) as error:
            download.main()
        assert error.value.code == 1
        if source == "all":
            assert "degraded data sources: etf research" in capsys.readouterr().out
            assert calls[0] == "tdx"
            assert calls[1][0] == "mootdx"
            assert calls[2] == "baostock"
