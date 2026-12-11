"""Customer COS daily publishing must preserve the monthly baseline rule."""

import os
from pathlib import Path
import subprocess

import pytest

from tests.test_cos_upload import _run_release_script


ROOT = Path(__file__).resolve().parents[1]


def run_shell(script, **environment):
    bash = r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else "bash"
    result = subprocess.run(
        [bash, "-c", script],
        env={**os.environ, **environment}, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout.strip()


def test_daily_delta_does_not_export_or_publish_baseline(tmp_path):
    result, uploads, _, temporary = _run_release_script(
        tmp_path, base_version="2026-07-09", delta_mode="success", delta_only=True,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert len(uploads) == 2
    assert uploads[0].startswith("skip-index|")
    assert uploads[1].startswith("index-only|")
    assert all("|delta|" in upload for upload in uploads)
    assert not (tmp_path / "project/data/export/cn/stocks").exists()
    assert not (tmp_path / "project/data/export/cn/manifest.json").exists()
    assert (tmp_path / "project/data/export/cn/metadata/benchmark.parquet").exists()
    assert (tmp_path / "local/data-cn-2026-07-09-to-2026-07-10-delta.tar.gz").exists()
    assert not temporary.exists()
    calls = (tmp_path / 'project/validation-calls.log').read_text().splitlines()
    assert len(calls) == 1
    assert '--last-sync 2026-07-09' in calls[0]


@pytest.mark.parametrize("mode", ["fallback", "busy", "invalid-date", "equal-date", "reversed-date", "invalid-json"])
def test_unusable_delta_never_falls_back_to_baseline(tmp_path, mode):
    result, uploads, _, temporary = _run_release_script(
        tmp_path, base_version="2026-07-09", delta_mode=mode, delta_only=True,
    )
    assert result.returncode != 0
    assert uploads == []
    assert not (tmp_path / "project/data/export").exists()
    assert not temporary.exists()


@pytest.mark.parametrize("base, target", [("", "2026-07-10"), ("2026-07-08", "2026-07-10"), ("2026-07-09", "2026-07-11")])
def test_delta_requires_existing_baseline_and_verified_range(tmp_path, base, target):
    result, uploads, _, _ = _run_release_script(
        tmp_path, base_version=base, local_version=target, delta_mode="success", delta_only=True,
    )
    assert result.returncode != 0
    assert uploads == []


def test_failed_delta_index_does_not_record_local_success(tmp_path):
    result, uploads, _, _ = _run_release_script(
        tmp_path, base_version="2026-07-09", delta_mode="success",
        delta_only=True, delta_index_mode="fail",
    )
    assert result.returncode != 0
    assert len(uploads) == 2
    assert not (tmp_path / "local").exists()


def test_failed_baseline_does_not_suppress_monthly_retry(tmp_path):
    result, _, _, _ = _run_release_script(
        tmp_path, base_version="2026-07-09", delta_mode="success", baseline_mode="fail",
    )
    assert result.returncode != 0
    assert "=== Exporting cn data ===" in result.stdout
    assert not (tmp_path / "local/data-cn-2026-07-10.tar.gz").exists()


def test_latest_release_uses_delta_target_and_ignores_floor(tmp_path):
    for name in ["data-cn-2026-07-01.tar.gz", "data-cn-2026-07-01-to-2026-07-10-delta.tar.gz", "data-cn-2099-01-01-floor-history.tar.gz"]:
        (tmp_path / name).touch()
    source = (ROOT / "scripts/run_daily.sh").read_text(encoding="utf-8")
    function = source[source.index("get_released_version() {"):source.index("# ── Main pipeline")]
    assert run_shell(function + '\nget_released_version cn', LOCAL_RELEASE_DIR=tmp_path.as_posix()) == "2026-07-10"


@pytest.mark.parametrize("baseline, target, expected", [
    ("2026-07-01", "2026-07-10", "1"),
    ("2026-06-01", "2026-07-02", "0"),
    (None, "2026-07-10", "0"),
])
def test_first_verified_session_of_month_publishes_baseline(tmp_path, baseline, target, expected):
    if baseline:
        (tmp_path / f"data-cn-{baseline}.tar.gz").touch()
    source = (ROOT / "scripts/run_daily.sh").read_text(encoding="utf-8")
    start = source.index("DELTA_ONLY=0\n")
    end = source.index('log "--- Running release_data.sh ---"', start)
    output = run_shell('log() { :; }\n' + source[start:end] + '\nprintf "%s" "$DELTA_ONLY"',
        PUBLISH_TARGETS="cos", MARKET="cn", NEW_VERSION=target, LOCAL_RELEASE_DIR=tmp_path.as_posix())
    assert output == expected


def test_cleanup_preserves_monthly_baseline_and_delta_chain(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    for name in ["data-cn-2026-06-01.tar.gz", "data-cn-2026-07-01.tar.gz", "data-cn-2026-01-01-floor-history.tar.gz"]:
        (releases / name).touch()
    for day in range(2, 30):
        (releases / f"data-cn-2026-07-01-to-2026-07-{day:02d}-delta.tar.gz").touch()
    source = (ROOT / "scripts/run_daily.sh").read_text(encoding="utf-8")
    function = source[source.index("cleanup() {"):source.index("tracks_local_release_version() {")]
    run_shell(function + '\ncleanup', MARKET="cn", LOCAL_RELEASE_DIR=releases.as_posix(),
        SIMTRADE_DATA_DIR=tmp_path.as_posix(), LOG_DIR=tmp_path.as_posix(),
        LOG_RETENTION_DAYS="30", LOCAL_RELEASE_KEEP="1")
    assert (releases / "data-cn-2026-07-01.tar.gz").exists()
    assert not (releases / "data-cn-2026-06-01.tar.gz").exists()
    assert (releases / "data-cn-2026-01-01-floor-history.tar.gz").exists()
    assert len(list(releases.glob("*-delta.tar.gz"))) == 28
