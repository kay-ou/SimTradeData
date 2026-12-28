from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest


def _load_cos_upload():
    module_path = Path(__file__).resolve().parents[1] / "scripts" / "cos_upload.py"
    spec = importlib.util.spec_from_file_location("cos_upload", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upload_file_keeps_cos_object_private_by_default(monkeypatch, tmp_path):
    cos_upload = _load_cos_upload()
    archive = tmp_path / "data-cn-2026-06-26.tar.gz"
    archive.write_bytes(b"archive")
    calls = []

    def fake_cos_request(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return 200, b""

    monkeypatch.setattr(cos_upload, "_upload_file_with_sdk", lambda *args: None)
    monkeypatch.setattr(cos_upload, "_cos_request", fake_cos_request)

    assert cos_upload.upload_file("bucket", "region", "key.tar.gz", archive, "sid", "skey") is True
    assert calls[0]["kwargs"]["public_read"] is False


def test_upload_file_uses_sdk_without_public_acl(monkeypatch, tmp_path):
    cos_upload = _load_cos_upload()
    archive = tmp_path / "data-cn-2026-06-26.tar.gz"
    archive.write_bytes(b"archive")
    calls = []
    configs = []

    class FakeClient:
        def __init__(self, config):
            self.config = config
            configs.append(config)

        def upload_file(self, **kwargs):
            calls.append(kwargs)

    fake_module = types.SimpleNamespace(
        CosConfig=lambda **kwargs: kwargs,
        CosS3Client=FakeClient,
    )
    monkeypatch.setitem(sys.modules, "qcloud_cos", fake_module)
    for env_name in (
        "COS_UPLOAD_PART_SIZE_MB",
        "COS_UPLOAD_THREADS",
        "COS_UPLOAD_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(env_name, raising=False)

    assert cos_upload.upload_file("bucket", "region", "key.tar.gz", archive, "sid", "skey") is True
    assert calls[0]["Bucket"] == "bucket"
    assert calls[0]["Key"] == "key.tar.gz"
    assert calls[0]["PartSize"] == 64
    assert calls[0]["MAXThread"] == 1
    assert configs[0]["Timeout"] == 600
    assert "ACL" not in calls[0]
    assert "x-cos-acl" not in calls[0]


def test_releases_json_keeps_cos_object_private_by_default(monkeypatch):
    cos_upload = _load_cos_upload()
    calls = []

    def fake_cos_request(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return 200, b""

    monkeypatch.setattr(cos_upload, "_cos_request", fake_cos_request)

    assert cos_upload._put_releases_json("bucket", "region", [], "sid", "skey") is True
    assert calls[0]["kwargs"]["public_read"] is False


@pytest.mark.parametrize(
    "fetch_error",
    [
        RuntimeError("failed to fetch releases.json (HTTP 500)"),
        json.JSONDecodeError("invalid releases index", "{", 1),
    ],
)
def test_update_releases_index_does_not_put_when_strict_fetch_fails(
    monkeypatch, capsys, fetch_error
):
    cos_upload = _load_cos_upload()
    put_calls = []

    def fail_fetch(*args, **kwargs):
        assert kwargs["strict"] is True
        raise fetch_error

    monkeypatch.setattr(cos_upload, "_fetch_releases_json", fail_fetch)
    monkeypatch.setattr(
        cos_upload,
        "_put_releases_json",
        lambda *args: put_calls.append(args) or True,
    )

    assert cos_upload._update_releases_index(
        "bucket",
        "region",
        "sid",
        "skey",
        "tag",
        {"tag_name": "tag"},
        max_baselines=3,
        max_deltas=30,
    ) is False
    assert put_calls == []
    assert capsys.readouterr().err.startswith("ERROR:")


def test_release_data_prefers_sdk_capable_python_for_cos_upload():
    release_script = Path(__file__).resolve().parents[1] / "scripts" / "release_data.sh"
    source = release_script.read_text(encoding="utf-8")

    assert "COS_UPLOAD_PYTHON" in source
    assert "sys.version_info >= (3, 10)" in source
    assert 'python3 -c "import sys; import qcloud_cos;' in source
    assert 'python3 "$@"' in source
    assert 'run_cos_python "$SCRIPT_DIR/cos_upload.py" "$@"' in source
    assert 'archive_dir=$(mktemp -d "/tmp/${tag}.XXXXXX")' in source
    assert 'local archive="$archive_dir/$archive_name"' in source
    assert 'local archive="/tmp/${archive_name}"' not in source
    assert '[[ "$PUBLISH_TARGETS" == "local" || "$PUBLISH_TARGETS" == "cos" || "$PUBLISH_TARGETS" == "all" ]]' in source


def test_empty_key_prefix_does_not_create_leading_slash(monkeypatch, tmp_path):
    cos_upload = _load_cos_upload()
    archive = tmp_path / "data-cn-2026-06-26.tar.gz"
    archive.write_bytes(b"archive")
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"market":"CN","version":"2026-06-26"}')
    uploaded_keys = []

    monkeypatch.setenv("COS_SECRET_ID", "sid")
    monkeypatch.setenv("COS_SECRET_KEY", "skey")
    monkeypatch.setattr(
        cos_upload,
        "upload_file",
        lambda bucket, region, key, file_path, secret_id, secret_key: uploaded_keys.append(key) or True,
    )
    monkeypatch.setattr(cos_upload, "_update_releases_index", lambda *args: True)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cos_upload.py",
            "--file", str(archive),
            "--data-manifest", str(manifest),
            "--bucket", "bucket",
            "--region", "region",
        ],
    )

    cos_upload.main()

    assert uploaded_keys == ["data-cn-2026-06-26.tar.gz"]


def test_baseline_manifest_preserves_tag_and_asset_and_adds_release_metadata(
    monkeypatch, tmp_path
):
    cos_upload = _load_cos_upload()
    archive = tmp_path / "data-cn-2026-06-26.tar.gz"
    archive.write_bytes(b"archive")
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"market":"cn","version":"2026-06-26"}')
    uploaded_keys = []
    releases = []

    monkeypatch.setenv("COS_SECRET_ID", "sid")
    monkeypatch.setenv("COS_SECRET_KEY", "skey")
    monkeypatch.setattr(
        cos_upload,
        "upload_file",
        lambda bucket, region, key, file_path, secret_id, secret_key: uploaded_keys.append(key) or True,
    )
    monkeypatch.setattr(
        cos_upload,
        "_update_releases_index",
        lambda bucket, region, secret_id, secret_key, tag, entry, max_baselines, max_deltas: releases.append(
            {"tag": tag, "entry": entry}
        )
        or True,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cos_upload.py",
            "--file", str(archive),
            "--data-manifest", str(manifest),
            "--bucket", "bucket",
            "--region", "region",
        ],
    )

    cos_upload.main()

    assert uploaded_keys == ["data-cn-2026-06-26.tar.gz"]
    assert releases[0]["tag"] == "data-cn-2026-06-26"
    assert releases[0]["entry"]["release_type"] == "baseline"
    assert releases[0]["entry"]["market"] == "CN"
    assert releases[0]["entry"]["target_version"] == "2026-06-26"
    assert releases[0]["entry"]["assets"][0]["name"] == archive.name
    assert releases[0]["entry"]["assets"][0]["sha256"] == hashlib.sha256(
        archive.read_bytes()
    ).hexdigest()
    assert releases[0]["entry"]["assets"][0]["browser_download_url"].endswith(
        f"/{archive.name}"
    )


def test_delta_manifest_uses_version_range_for_tag_and_release_metadata(
    monkeypatch, tmp_path
):
    cos_upload = _load_cos_upload()
    archive = tmp_path / "data-cn-2026-06-25-to-2026-06-26-delta.tar.gz"
    archive.write_bytes(b"delta")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        '{"package_format":"simtradedata_api_delta_v1","market":"cn",'
        '"from_version":"2026-06-25","to_version":"2026-06-26"}'
    )
    uploaded_keys = []
    releases = []

    monkeypatch.setenv("COS_SECRET_ID", "sid")
    monkeypatch.setenv("COS_SECRET_KEY", "skey")
    monkeypatch.setattr(
        cos_upload,
        "upload_file",
        lambda bucket, region, key, file_path, secret_id, secret_key: uploaded_keys.append(key) or True,
    )
    monkeypatch.setattr(
        cos_upload,
        "_update_releases_index",
        lambda bucket, region, secret_id, secret_key, tag, entry, max_baselines, max_deltas: releases.append(
            {"tag": tag, "entry": entry}
        )
        or True,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cos_upload.py",
            "--file", str(archive),
            "--data-manifest", str(manifest),
            "--bucket", "bucket",
            "--region", "region",
        ],
    )

    cos_upload.main()

    assert uploaded_keys == [archive.name]
    assert releases[0]["tag"] == "data-cn-2026-06-25-to-2026-06-26-delta"
    assert releases[0]["entry"]["release_type"] == "delta"
    assert releases[0]["entry"]["market"] == "CN"
    assert releases[0]["entry"]["base_version"] == "2026-06-25"
    assert releases[0]["entry"]["target_version"] == "2026-06-26"
    assert releases[0]["entry"]["assets"][0]["name"] == archive.name
    assert releases[0]["entry"]["assets"][0]["browser_download_url"].endswith(
        f"/{archive.name}"
    )


@pytest.mark.parametrize(
    ("manifest_data", "expected_error"),
    [
        (
            {"market": "cn", "version": "1.3.0"},
            "baseline manifest version must be an ISO date",
        ),
        (
            {"market": "cn", "version": "20260710"},
            "baseline manifest version must be an ISO date",
        ),
        (
            {"market": "cn", "version": "2026-W28-5"},
            "baseline manifest version must be an ISO date",
        ),
        (
            {
                "package_format": "simtradedata_api_delta_v1",
                "market": "cn",
                "from_version": "invalid-date",
                "to_version": "2026-07-10",
            },
            "delta manifest from_version must be an ISO date",
        ),
        (
            {
                "package_format": "simtradedata_api_delta_v1",
                "market": "cn",
                "from_version": "2026-07-09",
                "to_version": "2026-02-30",
            },
            "delta manifest to_version must be an ISO date",
        ),
        (
            {
                "package_format": "simtradedata_api_delta_v1",
                "market": "cn",
                "from_version": "2026-07-10",
                "to_version": "2026-07-10",
            },
            "delta manifest from_version must be earlier than to_version",
        ),
        (
            {
                "package_format": "simtradedata_api_delta_v1",
                "market": "cn",
                "from_version": "2026-07-11",
                "to_version": "2026-07-10",
            },
            "delta manifest from_version must be earlier than to_version",
        ),
    ],
)
def test_invalid_manifest_versions_block_archive_and_index_mutations(
    monkeypatch, tmp_path, capsys, manifest_data, expected_error
):
    cos_upload = _load_cos_upload()
    archive = tmp_path / "data.tar.gz"
    archive.write_bytes(b"archive")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(manifest_data))
    uploads = []
    indexes = []

    monkeypatch.setenv("COS_SECRET_ID", "sid")
    monkeypatch.setenv("COS_SECRET_KEY", "skey")
    monkeypatch.setattr(
        cos_upload,
        "upload_file",
        lambda *args: uploads.append(args) or True,
    )
    monkeypatch.setattr(
        cos_upload,
        "_update_releases_index",
        lambda *args: indexes.append(args) or True,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cos_upload.py",
            "--file",
            str(archive),
            "--data-manifest",
            str(manifest),
            "--bucket",
            "bucket",
            "--region",
            "region",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cos_upload.main()

    assert exc_info.value.code == 1
    assert uploads == []
    assert indexes == []
    # Python 3.10 rejects compact/week dates before the exact-format check.
    output = capsys.readouterr().out.replace("an exact ISO date", "an ISO date")
    assert expected_error in output


def test_latest_published_version_supports_new_and_legacy_entries():
    cos_upload = _load_cos_upload()
    releases = [
        {
            "tag_name": "data-cn-2026-07-02-to-2026-07-03-delta",
            "market": "CN",
            "base_version": "2026-07-02",
            "target_version": "2026-07-03",
            "release_type": "delta",
        },
        {
            "tag_name": "data-cn-2026-07-02",
            "market": "cn",
            "target_version": "2026-07-02",
            "release_type": "baseline",
        },
        {"tag_name": "data-cn-2026-07-04"},
        {"tag_name": "data-us-2026-07-05"},
    ]

    assert cos_upload._latest_published_version(releases, "cn") == "2026-07-04"
    assert cos_upload._latest_published_version(releases, "us") == "2026-07-05"


def test_latest_published_version_ignores_delta_tags_in_legacy_parser():
    cos_upload = _load_cos_upload()
    releases = [
        {"tag_name": "data-cn-2026-07-09-to-2026-07-10-delta"},
        {"tag_name": "data-cn-2026-07-08"},
        {
            "tag_name": "unrelated",
            "market": "CN",
            "target_version": "not-a-date",
            "release_type": "baseline",
        },
    ]

    assert cos_upload._latest_published_version(releases, "CN") == "2026-07-08"


def test_print_latest_version_mode_does_not_require_upload_files(
    monkeypatch, capsys
):
    cos_upload = _load_cos_upload()
    releases = [
        {
            "market": "CN",
            "target_version": "2026-07-08",
            "release_type": "baseline",
        }
    ]
    monkeypatch.setenv("COS_SECRET_ID", "sid")
    monkeypatch.setenv("COS_SECRET_KEY", "skey")
    monkeypatch.setattr(
        cos_upload, "_fetch_releases_json", lambda *args, **kwargs: releases
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cos_upload.py",
            "--print-latest-version",
            "--market",
            "cn",
            "--bucket",
            "bucket",
            "--region",
            "region",
        ],
    )

    cos_upload.main()

    assert capsys.readouterr().out == "2026-07-08\n"


def test_print_latest_version_reports_malformed_releases_json_without_traceback(
    monkeypatch, capsys
):
    cos_upload = _load_cos_upload()
    error = json.JSONDecodeError("invalid releases index", "{", 1)
    monkeypatch.setenv("COS_SECRET_ID", "sid")
    monkeypatch.setenv("COS_SECRET_KEY", "skey")
    monkeypatch.setattr(
        cos_upload,
        "_fetch_releases_json",
        lambda *args, **kwargs: (_ for _ in ()).throw(error),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cos_upload.py",
            "--print-latest-version",
            "--market",
            "cn",
            "--bucket",
            "bucket",
            "--region",
            "region",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cos_upload.main()

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("ERROR: invalid releases index")


@pytest.mark.parametrize(
    ("flag", "expected_uploads", "expected_indexes"),
    [
        ("--skip-index", ["data-cn-2026-06-26.tar.gz"], []),
        ("--index-only", [], ["data-cn-2026-06-26"]),
    ],
)
def test_upload_phase_flags_separate_archive_and_index_updates(
    monkeypatch, tmp_path, flag, expected_uploads, expected_indexes
):
    cos_upload = _load_cos_upload()
    archive = tmp_path / "data-cn-2026-06-26.tar.gz"
    archive.write_bytes(b"archive")
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"market":"cn","version":"2026-06-26"}')
    uploads = []
    indexes = []

    monkeypatch.setenv("COS_SECRET_ID", "sid")
    monkeypatch.setenv("COS_SECRET_KEY", "skey")
    monkeypatch.setattr(
        cos_upload,
        "upload_file",
        lambda bucket, region, key, file_path, secret_id, secret_key: uploads.append(key)
        or True,
    )
    monkeypatch.setattr(
        cos_upload,
        "_update_releases_index",
        lambda bucket, region, secret_id, secret_key, tag, entry, max_baselines, max_deltas: indexes.append(
            tag
        )
        or True,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cos_upload.py",
            flag,
            "--file",
            str(archive),
            "--data-manifest",
            str(manifest),
            "--bucket",
            "bucket",
            "--region",
            "region",
        ],
    )

    cos_upload.main()

    assert uploads == expected_uploads
    assert indexes == expected_indexes


def test_baseline_age_retention_preserves_latest_and_unlimited_deltas(monkeypatch):
    cos_upload = _load_cos_upload()
    now = cos_upload.dt.datetime(2026, 7, 10, 12, tzinfo=cos_upload.dt.timezone.utc)

    class FixedDatetime(cos_upload.dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(cos_upload.dt, "datetime", FixedDatetime)
    releases = [
        {
            "tag_name": f"data-cn-2026-07-{day:02}",
            "release_type": "baseline",
            "market": "CN",
            "target_version": f"2026-07-{day:02}",
            "published_at": (now - cos_upload.dt.timedelta(hours=hours)).isoformat(),
        }
        for day, hours in [(9, 24), (8, 72), (7, 73)]
    ]
    releases.append({
        "tag_name": "data-us-2026-06-01", "release_type": "baseline",
        "market": "US", "target_version": "2026-06-01",
    })
    deltas = [
        {"tag_name": f"delta-{index}", "release_type": "delta", "market": "CN"}
        for index in range(100)
    ]
    releases.extend(deltas)
    captured = []
    monkeypatch.setattr(cos_upload, "_fetch_releases_json", lambda *a, **k: releases)
    monkeypatch.setattr(
        cos_upload, "_put_releases_json",
        lambda bucket, region, rows, *args: captured.extend(rows) or True,
    )
    entry = {
        "tag_name": "data-cn-2026-07-10", "release_type": "baseline",
        "market": "CN", "target_version": "2026-07-10",
        "published_at": now.isoformat(),
    }
    assert cos_upload._update_releases_index(
        "bucket", "region", "sid", "skey", entry["tag_name"], entry, 3, 0,
    )
    assert [row["tag_name"] for row in captured if row["release_type"] == "baseline"] == [
        "data-cn-2026-07-10", "data-cn-2026-07-09",
        "data-cn-2026-07-08", "data-us-2026-06-01",
    ]
    assert [row for row in captured if row["release_type"] == "delta"] == deltas


def test_release_data_limits_cos_retention_by_release_type():
    release_script = Path(__file__).resolve().parents[1] / "scripts" / "release_data.sh"
    source = release_script.read_text(encoding="utf-8")

    assert 'MAX_BASELINES="${MAX_BASELINES:-3}"' in source
    assert 'MAX_DELTAS="${MAX_DELTAS:-0}"' in source
    assert (
        'COS_RETENTION_ARGS=(--max-baselines "$MAX_BASELINES" --max-deltas "$MAX_DELTAS")'
        in source
    )
    assert '"${COS_RETENTION_ARGS[@]}"' in source
    assert '! -name "data-${market}-*-to-*-delta.tar.gz"' in source


def test_releases_index_trims_per_market_and_release_type(monkeypatch):
    cos_upload = _load_cos_upload()
    releases = (
        [
            {"tag_name": f"cn-delta-{index}", "release_type": "delta", "market": "cn"}
            for index in range(4)
        ]
        + [
            {"tag_name": f"us-delta-{index}", "release_type": "delta", "market": "us"}
            for index in range(4)
        ]
        + [
            {
                "tag_name": f"cn-baseline-{index}",
                "release_type": "baseline",
                "market": "cn",
            }
            for index in range(3)
        ]
    )
    captured = {}

    monkeypatch.setattr(
        cos_upload, "_fetch_releases_json", lambda *args, **kwargs: list(releases)
    )
    monkeypatch.setattr(
        cos_upload,
        "_put_releases_json",
        lambda bucket, region, rows, secret_id, secret_key: captured.setdefault(
            "releases", rows
        )
        or True,
    )

    assert cos_upload._update_releases_index(
        "bucket",
        "region",
        "sid",
        "skey",
        "new-cn-delta",
        {"tag_name": "new-cn-delta", "release_type": "delta", "market": "cn"},
        max_baselines=2,
        max_deltas=3,
    )
    kept = captured["releases"]
    assert [row["tag_name"] for row in kept] == [
        "new-cn-delta",
        "cn-delta-0",
        "cn-delta-1",
        "us-delta-0",
        "us-delta-1",
        "us-delta-2",
        "cn-baseline-0",
        "cn-baseline-1",
    ]


def test_release_data_publishes_cos_delta_before_baseline():
    release_script = Path(__file__).resolve().parents[1] / "scripts" / "release_data.sh"
    source = release_script.read_text(encoding="utf-8")
    market_source = source[source.index("release_market() {"):]

    lookup = '--print-latest-version --market "$market"'
    export = 'scripts/api_export_delta.py --market "$market" --last-sync "$cos_base_version"'
    delta_name = 'data-${market}-${cos_base_version}-to-${version}-delta.tar.gz'
    delta_upload = '--file "$delta_archive"'
    baseline_upload = '--file "$archive"'

    assert lookup in source
    assert market_source.index(lookup) < market_source.index('"$PYTHON" scripts/export_parquet.py')
    assert export in source
    assert 'tar -xOf "$delta_archive" manifest.json' in source
    assert delta_name in source
    assert "up_to_date" in source
    assert "fallback_to_baseline" in source
    assert "pipeline_busy" in source
    assert 'manifest.get("tables")' in source
    assert market_source.index(delta_upload) < market_source.index(baseline_upload)
    assert 'local checksum="$archive_dir/${tag}.sha256"' in source
    assert "digest = hashlib.sha256()" in source
    assert 'gh release upload "$tag" "$archive" "$checksum" --clobber' in source
    assert '"$archive" "$checksum" || github_ok=false' in source


def _write_executable(path: Path, source: str) -> None:
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8", newline="\n")
    path.chmod(0o755)


def test_write_executable_places_shebang_on_first_line(tmp_path):
    script = tmp_path / "stub"

    _write_executable(script, """
        #!/usr/bin/env bash
        exit 0
    """)

    assert script.read_bytes().startswith(b"#!/usr/bin/env bash\n")


def _run_release_script(
    tmp_path: Path,
    *,
    base_version: str,
    delta_mode: str,
    local_version: str = "2026-07-10",
    baseline_mode: str = "success",
    lookup_mode: str = "success",
    delta_index_mode: str = "success",
    prune_mode: str = "success",
    delta_only: bool = False,
):
    project = tmp_path / "project"
    scripts = project / "scripts"
    bin_dir = tmp_path / "bin"
    scripts.mkdir(parents=True)
    bin_dir.mkdir()
    source_script = Path(__file__).resolve().parents[1] / "scripts" / "release_data.sh"
    release_script = scripts / "release_data.sh"
    release_source = source_script.read_text(encoding="utf-8")
    if os.name == "nt":
        # Git Bash resolves mktemp.exe before an extensionless PATH stub.
        release_source = release_source.replace("set -euo pipefail", 'set -euo pipefail\nmktemp() { bash "$HARNESS_MKTEMP" "$@"; }', 1)
    release_script.write_text(release_source, encoding="utf-8", newline="\n")

    _write_executable(
        bin_dir / "fake-python",
        """
        #!/usr/bin/env bash
        set -euo pipefail
        if [[ "$1" == */cos_upload.py ]]; then
          shift
          args=("$@")
          for arg in "$@"; do
            if [[ "$arg" == "--print-latest-version" ]]; then
              if [[ "$LOOKUP_MODE" == "fail" ]]; then exit 1; fi
              printf '%s\n' "$FAKE_BASE_VERSION"
              exit 0
            fi
            if [[ "$arg" == "--prune-orphans" ]]; then
              if [[ "$PRUNE_MODE" == "fail" ]]; then exit 1; fi
              printf 'prune\n' >> "$PRUNE_LOG"
              exit 0
            fi
          done
          file=""
          phase="normal"
          while [[ $# -gt 0 ]]; do
            if [[ "$1" == "--file" ]]; then file=$(basename "$2"); shift 2; continue; fi
            if [[ "$1" == "--skip-index" ]]; then phase="skip-index"; fi
            if [[ "$1" == "--index-only" ]]; then phase="index-only"; fi
            shift
          done
          if [[ -n "$file" ]]; then
            manifest=""
            set -- "${args[@]}"
            while [[ $# -gt 0 ]]; do
              if [[ "$1" == "--data-manifest" ]]; then manifest="$2"; break; fi
              shift
            done
            metadata=$("$REAL_PYTHON" -c 'import json,sys
m=json.load(open(sys.argv[1])); delta=m.get("package_format")=="simtradedata_api_delta_v1"
tag=("data-{}-{}-to-{}-delta".format(m["market"].lower(),m["from_version"],m["to_version"]) if delta else "data-{}-{}".format(m["market"].lower(),m["version"]))
print("|".join((tag, "delta" if delta else "baseline", m.get("from_version", ""), m.get("to_version", m.get("version", "")))))' "$manifest")
            printf '%s|%s|%s\n' "$phase" "$metadata" "$file" >> "$UPLOAD_LOG"
            if [[ "$file" == "data-cn-2026-07-10.tar.gz" && "$BASELINE_MODE" == "fail" ]]; then
              exit 1
            fi
            if [[ "$phase" == "index-only" && "$DELTA_INDEX_MODE" == "fail" ]]; then
              exit 1
            fi
            exit 0
          fi
          exit 2
        fi
        if [[ "${SIMTRADE_TEST_WINDOWS:-}" == "1" && "$1" == "-c" ]]; then
          code=$(printf '%s' "$2" | sed 's|/c/|C:/|g')
          set -- -c "$code" "${@:3}"
        fi
        exec "$REAL_PYTHON" "$@"
        """,
    )
    _write_executable(
        bin_dir / "python-stub",
        """
        #!/usr/bin/env bash
        set -euo pipefail
        script="$1"
        shift
        if [[ "$script" == "-m" && "${1:-}" == "simtradedata.update_validation" ]]; then
          printf '%s\n' "$*" >> "$PWD/validation-calls.log"
          exit 0
        fi
        if [[ "$script" == "scripts/export_parquet.py" ]]; then
          market=""
          metadata_only=false
          while [[ $# -gt 0 ]]; do
            if [[ "$1" == "--market" ]]; then market="$2"; shift 2; elif [[ "$1" == "--metadata-only" ]]; then metadata_only=true; shift; else shift; fi
          done
          if $metadata_only; then
            mkdir -p "$PWD/data/export/$market/metadata"
            printf 'benchmark' > "$PWD/data/export/$market/metadata/benchmark.parquet"
            exit 0
          fi
          mkdir -p "$PWD/data/export/$market"
          printf '{"market":"%s","version":"%s"}\n' "$market" "$LOCAL_VERSION" > "$PWD/data/export/$market/manifest.json"
          exit 0
        fi
        if [[ "$script" == "scripts/check_integrity.py" ]]; then
          output=""
          while [[ $# -gt 0 ]]; do
            if [[ "$1" == "--json-output" ]]; then output="$2"; shift 2; else shift; fi
          done
          printf '{"status":"pass","target_date":"%s"}\n' "$LOCAL_VERSION" > "$output"
          exit 0
        fi
        if [[ "$script" == "scripts/api_export_delta.py" ]]; then
          output=""
          while [[ $# -gt 0 ]]; do
            if [[ "$1" == "--output" ]]; then output="$2"; shift 2; else shift; fi
          done
          package="${output}.contents"
          mkdir -p "$package"
          if [[ "$DELTA_MODE" == "success" ]]; then
            printf '%s\n' '{"package_format":"simtradedata_api_delta_v1","market":"cn","from_version":"2026-07-09","to_version":"2026-07-10","up_to_date":false,"fallback_to_baseline":false,"pipeline_busy":false,"tables":[{"table":"stocks"}]}' > "$package/manifest.json"
          elif [[ "$DELTA_MODE" == "invalid-date" ]]; then
            printf '%s\n' '{"package_format":"simtradedata_api_delta_v1","market":"cn","from_version":"invalid-date","to_version":"2026-07-10","up_to_date":false,"fallback_to_baseline":false,"pipeline_busy":false,"tables":[{"table":"stocks"}]}' > "$package/manifest.json"
          elif [[ "$DELTA_MODE" == "equal-date" ]]; then
            printf '%s\n' '{"package_format":"simtradedata_api_delta_v1","market":"cn","from_version":"2026-07-10","to_version":"2026-07-10","up_to_date":false,"fallback_to_baseline":false,"pipeline_busy":false,"tables":[{"table":"stocks"}]}' > "$package/manifest.json"
          elif [[ "$DELTA_MODE" == "reversed-date" ]]; then
            printf '%s\n' '{"package_format":"simtradedata_api_delta_v1","market":"cn","from_version":"2026-07-11","to_version":"2026-07-10","up_to_date":false,"fallback_to_baseline":false,"pipeline_busy":false,"tables":[{"table":"stocks"}]}' > "$package/manifest.json"
          elif [[ "$DELTA_MODE" == "fallback" ]]; then
            printf '%s\n' '{"market":"cn","from_version":"2026-07-09","to_version":"2026-07-10","up_to_date":false,"fallback_to_baseline":true,"pipeline_busy":false,"tables":[]}' > "$package/manifest.json"
          elif [[ "$DELTA_MODE" == "busy" ]]; then
            printf '%s\n' '{"market":"cn","from_version":"2026-07-09","to_version":null,"pipeline_busy":true,"tables":[]}' > "$package/manifest.json"
          else
            printf '%s\n' 'not-json' > "$package/manifest.json"
          fi
          /usr/bin/tar -czf "$output" -C "$package" manifest.json
          rm -rf "$package"
          exit 0
        fi
        exec "$REAL_PYTHON" "$script" "$@"
        """,
    )
    _write_executable(
        bin_dir / "mktemp",
        """
        #!/usr/bin/env bash
        set -euo pipefail
        printf '%s\n' "$*" >> "$MKTEMP_LOG"
        if [[ "$1" == "-d" ]]; then
          path="$HARNESS_TMP/archive-dir"
          mkdir -p "$path"
        else
          path="$HARNESS_TMP/archive-dir/delta-manifest.tmp.json"
          : > "$path"
        fi
        printf '%s\n' "$path"
        """,
    )

    upload_log = tmp_path / "uploads.log"
    mktemp_log = tmp_path / "mktemp.log"
    def shell_path(path):
        value = str(path).replace("\\", "/")
        return "/" + value[0].lower() + value[2:] if os.name == "nt" else value

    bash = r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else "bash"
    env = {
        **os.environ,
        "PATH": f"{shell_path(bin_dir)}:/usr/bin:/bin",
        "PYTHON": shell_path(bin_dir / "python-stub"),
        "COS_UPLOAD_PYTHON": shell_path(bin_dir / "fake-python"),
        "COS_SECRET_ID": "sid",
        "COS_SECRET_KEY": "skey",
        "FAKE_BASE_VERSION": base_version,
        "LOCAL_VERSION": local_version,
        "DELTA_MODE": delta_mode,
        "BASELINE_MODE": baseline_mode,
        "LOOKUP_MODE": lookup_mode,
        "DELTA_INDEX_MODE": delta_index_mode,
        "UPLOAD_LOG": shell_path(upload_log),
        "MKTEMP_LOG": shell_path(mktemp_log),
        "PRUNE_LOG": shell_path(tmp_path / "prune.log"),
        "PRUNE_MODE": prune_mode,
        "HARNESS_TMP": shell_path(tmp_path),
        "HARNESS_MKTEMP": shell_path(bin_dir / "mktemp"),
        "REAL_PYTHON": shell_path(sys.executable),
        "SIMTRADE_TEST_WINDOWS": "1" if os.name == "nt" else "0",
    }
    result = subprocess.run(
        [
            bash,
            shell_path(release_script),
            "--market",
            "cn",
            "--publish-targets",
            "cos",
            "--cos-bucket",
            "bucket",
            "--cos-region",
            "region",
            "--local-release-dir",
            shell_path(tmp_path / "local"),
            *(["--delta-only"] if delta_only else []),
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    uploads = upload_log.read_text().splitlines() if upload_log.exists() else []
    mktemp_calls = mktemp_log.read_text().splitlines() if mktemp_log.exists() else []
    return result, uploads, mktemp_calls, tmp_path / "archive-dir"


def test_release_script_uploads_delta_before_baseline_and_cleans_temp_files(tmp_path):
    result, uploads, mktemp_calls, archive_dir = _run_release_script(
        tmp_path, base_version="2026-07-09", delta_mode="success"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert uploads == [
        "skip-index|data-cn-2026-07-09-to-2026-07-10-delta|delta|2026-07-09|2026-07-10|data-cn-2026-07-09-to-2026-07-10-delta.tar.gz",
        "normal|data-cn-2026-07-10|baseline||2026-07-10|data-cn-2026-07-10.tar.gz",
        "index-only|data-cn-2026-07-09-to-2026-07-10-delta|delta|2026-07-09|2026-07-10|data-cn-2026-07-09-to-2026-07-10-delta.tar.gz",
    ]
    assert len(mktemp_calls) == 2
    assert not archive_dir.exists()


def test_release_script_fallback_still_uploads_baseline_and_cleans_temp_files(
    tmp_path,
):
    result, uploads, mktemp_calls, archive_dir = _run_release_script(
        tmp_path, base_version="2026-07-09", delta_mode="fallback"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert uploads == [
        "normal|data-cn-2026-07-10|baseline||2026-07-10|data-cn-2026-07-10.tar.gz"
    ]
    assert len(mktemp_calls) == 2
    assert not archive_dir.exists()


def test_release_script_date_error_fails_cos_publish_but_uploads_baseline(tmp_path):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path, base_version="invalid-date", delta_mode="success"
    )

    assert result.returncode != 0
    assert uploads == []
    assert "date comparison failed" in result.stdout
    assert not archive_dir.exists()


def test_release_script_invalid_local_version_on_empty_bucket_blocks_all_cos_mutation(
    tmp_path,
):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="",
        local_version="invalid-date",
        delta_mode="success",
    )

    assert result.returncode != 0
    assert uploads == []
    assert "local manifest version is not an ISO date" in result.stdout
    assert not archive_dir.exists()


def test_release_script_invalid_delta_version_blocks_all_cos_mutation(tmp_path):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="2026-07-09",
        delta_mode="invalid-date",
    )

    assert result.returncode != 0
    assert uploads == []
    assert "delta manifest versions are not ISO dates" in result.stdout
    assert not archive_dir.exists()


@pytest.mark.parametrize(
    ("base_version", "local_version", "delta_mode"),
    [
        ("", "20260710", "success"),
        ("", "2026-W28-5", "success"),
        ("2026-07-09", "2026-07-10", "equal-date"),
        ("2026-07-09", "2026-07-10", "reversed-date"),
    ],
)
def test_release_script_rejects_noncanonical_or_nonincreasing_versions_before_cos_mutation(
    tmp_path, base_version, local_version, delta_mode
):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version=base_version,
        local_version=local_version,
        delta_mode=delta_mode,
    )

    assert result.returncode != 0
    assert uploads == []
    assert not archive_dir.exists()


def test_release_script_does_not_advertise_delta_when_baseline_upload_fails(tmp_path):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="2026-07-09",
        delta_mode="success",
        baseline_mode="fail",
    )

    assert result.returncode != 0
    assert uploads == [
        "skip-index|data-cn-2026-07-09-to-2026-07-10-delta|delta|2026-07-09|2026-07-10|data-cn-2026-07-09-to-2026-07-10-delta.tar.gz",
        "normal|data-cn-2026-07-10|baseline||2026-07-10|data-cn-2026-07-10.tar.gz",
    ]
    assert not archive_dir.exists()


def test_release_script_lookup_failure_blocks_all_cos_mutation(tmp_path):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="2026-07-09",
        delta_mode="success",
        lookup_mode="fail",
    )

    assert result.returncode != 0
    assert uploads == []
    assert "failed to determine latest COS version" in result.stdout
    assert not archive_dir.exists()


def test_release_script_future_cos_version_blocks_all_cos_mutation(tmp_path):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="2026-07-11",
        delta_mode="success",
    )

    assert result.returncode != 0
    assert uploads == []
    assert "newer than local version" in result.stdout
    assert not archive_dir.exists()


def test_release_script_equal_cos_version_allows_idempotent_baseline_publish(tmp_path):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="2026-07-10",
        delta_mode="success",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert uploads == [
        "normal|data-cn-2026-07-10|baseline||2026-07-10|data-cn-2026-07-10.tar.gz"
    ]
    assert not archive_dir.exists()


def test_release_script_delta_index_failure_keeps_baseline_published_but_fails(
    tmp_path,
):
    result, uploads, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="2026-07-09",
        delta_mode="success",
        delta_index_mode="fail",
    )

    assert result.returncode != 0
    assert uploads == [
        "skip-index|data-cn-2026-07-09-to-2026-07-10-delta|delta|2026-07-09|2026-07-10|data-cn-2026-07-09-to-2026-07-10-delta.tar.gz",
        "normal|data-cn-2026-07-10|baseline||2026-07-10|data-cn-2026-07-10.tar.gz",
        "index-only|data-cn-2026-07-09-to-2026-07-10-delta|delta|2026-07-09|2026-07-10|data-cn-2026-07-09-to-2026-07-10-delta.tar.gz",
    ]
    assert not archive_dir.exists()


@pytest.mark.parametrize("market", ["cn", "us", "hk", "tw", "de"])
@pytest.mark.parametrize("max_age_hours", [24, 72])
@pytest.mark.parametrize("delete_error", [False, True])
def test_prune_orphans_deletes_only_unreferenced_old_archives(monkeypatch, max_age_hours, delete_error, market):
    cos_upload = _load_cos_upload()
    now = cos_upload.dt.datetime.now(cos_upload.dt.timezone.utc)
    old_ts = (now - cos_upload.dt.timedelta(hours=96)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    recent_ts = (now - cos_upload.dt.timedelta(hours=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )

    releases = [
        {
            "release_type": "baseline",
            "target_version": "2026-09-11",
            "assets": [{"name": f"data-{market}-2026-09-11.tar.gz"}],
        }
    ]
    monkeypatch.setattr(cos_upload, "_fetch_releases_json", lambda *a, **k: releases)

    deletes = []

    class FakeClient:
        def __init__(self, config):
            self.config = config

        def list_objects(self, **kwargs):
            return {
                "IsTruncated": "false",
                "Contents": [
                    {
                        "Key": f"data-{market}-2026-09-11.tar.gz",
                        "Size": "1000",
                        "LastModified": old_ts,
                    },
                    {
                        "Key": f"data-{market}-2026-06-26.tar.gz",
                        "Size": "1000",
                        "LastModified": old_ts,
                    },
                    {
                        "Key": f"data-{market}-2026-06-25-to-2026-06-26-delta.tar.gz",
                        "Size": "10",
                        "LastModified": old_ts,
                    },
                    {
                        "Key": f"data-{market}-2026-09-02-floor-20050509.tar.gz",
                        "Size": "1000",
                        "LastModified": old_ts,
                    },
                    {
                        "Key": f"data-{market}-2026-09-12.tar.gz",
                        "Size": "1000",
                        "LastModified": recent_ts,
                    },
                    {"Key": "releases.json", "Size": "1", "LastModified": old_ts},
                    {
                        "Key": "installer/latest/windows.exe",
                        "Size": "1000",
                        "LastModified": old_ts,
                    },
                    {
                        "Key": "strategy-packages/abc/pkg.stpkg",
                        "Size": "1",
                        "LastModified": old_ts,
                    },
                ],
            }

        def delete_objects(self, **kwargs):
            deletes.append(kwargs)
            return {"Error": [{"Code": "AccessDenied"}]} if delete_error else {}

    fake_module = types.SimpleNamespace(
        CosConfig=lambda **kwargs: kwargs,
        CosS3Client=FakeClient,
    )
    monkeypatch.setitem(sys.modules, "qcloud_cos", fake_module)

    if delete_error:
        with pytest.raises(RuntimeError, match="failed to delete"):
            cos_upload._prune_orphans("bucket", "region", "sid", "skey", "", max_age_hours)
    else:
        cos_upload._prune_orphans("bucket", "region", "sid", "skey", "", max_age_hours)

    deleted_keys = [
        obj["Key"] for batch in deletes for obj in batch["Delete"]["Object"]
    ]
    assert deleted_keys == [
        f"data-{market}-2026-06-26.tar.gz",
        f"data-{market}-2026-09-02-floor-20050509.tar.gz",
    ]


def test_release_script_prunes_orphans_after_publish(tmp_path):
    result, _, _, archive_dir = _run_release_script(
        tmp_path, base_version="2026-07-09", delta_mode="success"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "prune.log").read_text().splitlines() == ["prune"]
    assert not archive_dir.exists()


@pytest.mark.parametrize("delta_only", [False, True])
def test_release_script_prune_failure_fails_retention_gate(tmp_path, delta_only):
    result, _, _, archive_dir = _run_release_script(
        tmp_path,
        base_version="2026-07-09",
        delta_mode="success",
        prune_mode="fail",
        delta_only=delta_only,
    )

    assert result.returncode != 0
    assert not archive_dir.exists()
    assert not (tmp_path / "local/data-cn-2026-07-10.tar.gz").exists()
    assert not (tmp_path / "local/data-cn-2026-07-09-to-2026-07-10-delta.tar.gz").exists()
