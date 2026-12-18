import json
from io import BytesIO
from threading import RLock
from types import SimpleNamespace

import pytest

from simtradedata.config.local_settings import (
    public_settings,
    save_settings,
    source_credentials,
)
from simtradedata.web.server import handler_for


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setenv("SIMTRADE_CONFIG_FILE", str(path))
    for name in (
        "SIMTRADE_DATA_DIR",
        "SIMTRADE_DATABASE_DIR",
        "HITHINK_FINANCE_API_KEY",
        "LONGBRIDGE_APP_KEY",
        "LONGBRIDGE_APP_SECRET",
        "LONGBRIDGE_ACCESS_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    return path


def test_save_keeps_secrets_private_and_blank_fields_preserve(config, tmp_path):
    result = save_settings(
        {
            "data_dir": str(tmp_path),
            "sources": {
                "hithink": {"api_key": "private-key"},
                "longbridge": {
                    "app_key": "private-app",
                    "app_secret": "private-secret",
                    "access_token": "private-token",
                },
            },
        }
    )
    assert "private" not in json.dumps(result)
    assert result["sources"]["hithink"]["api_key"] is True
    save_settings({"sources": {"hithink": {"api_key": ""}}})
    assert source_credentials("hithink")["api_key"] == "private-key"
    assert json.loads(config.read_text())["data_dir"] == str(tmp_path.resolve())


def test_missing_directory_does_not_create_database(config, tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="数据目录不存在"):
        save_settings({"data_dir": str(missing)})
    assert not missing.exists()
    assert not config.exists()


def test_partial_credentials_rejected_without_echoing_value(config):
    with pytest.raises(ValueError) as error:
        save_settings({"sources": {"longbridge": {"app_key": "private-value"}}})
    assert "private-value" not in str(error.value)
    assert not config.exists()


def test_data_directory_precedence(config, tmp_path, monkeypatch):
    from simtradedata.utils.paths import get_data_path

    saved = tmp_path / "saved"
    saved.mkdir()
    save_settings({"data_dir": str(saved)})
    assert get_data_path() == saved
    override = tmp_path / "override"
    monkeypatch.setenv("SIMTRADE_DATABASE_DIR", str(override))
    assert get_data_path() == override


def test_repository_environment_keeps_legacy_data_subdirectory(config, tmp_path, monkeypatch):
    from simtradedata.utils.paths import get_data_path

    repository = tmp_path / "SimTradeData"
    monkeypatch.setenv("SIMTRADE_DATA_DIR", str(repository))
    assert get_data_path() == repository / "data"
    central = tmp_path / "central"
    monkeypatch.setenv("SIMTRADE_DATABASE_DIR", str(central))
    assert get_data_path() == central


def test_configuration_inside_repository_rejected(monkeypatch):
    from simtradedata.utils.paths import PROJECT_ROOT

    monkeypatch.setenv(
        "SIMTRADE_CONFIG_FILE", str(PROJECT_ROOT / "private-settings.json")
    )
    with pytest.raises(ValueError, match="项目目录之外"):
        public_settings()
    assert not (PROJECT_ROOT / "private-settings.json").exists()


def test_http_settings_get_never_returns_saved_secrets(config, tmp_path):
    save_settings({"sources": {"hithink": {"api_key": "private-sentinel"}}})
    request = b"GET /api/settings HTTP/1.1\r\nHost: localhost:8765\r\n\r\n"
    output = BytesIO()
    connection = SimpleNamespace(
        makefile=lambda *_: BytesIO(request), sendall=output.write
    )
    manager = SimpleNamespace(
        data_dir=tmp_path, lock=RLock(), active=None, restarting=False
    )
    handler_for(manager)(
        connection,
        ("127.0.0.1", 12345),
        SimpleNamespace(server_address=("127.0.0.1", 8765)),
    )
    assert int(output.getvalue().split()[1]) == 200
    assert b"private-sentinel" not in output.getvalue()


def test_active_job_blocks_settings_write(config, tmp_path):
    body = b'{"sources":{"hithink":{"api_key":"private-sentinel"}}}'
    request = (
        "POST /api/settings HTTP/1.1\r\nHost: localhost:8765\r\nX-SimTrade-UI: 1\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode() + body
    output = BytesIO()
    connection = SimpleNamespace(
        makefile=lambda *_: BytesIO(request), sendall=output.write
    )
    manager = SimpleNamespace(
        data_dir=tmp_path, lock=RLock(), active="job", restarting=False
    )
    handler_for(manager)(
        connection,
        ("127.0.0.1", 12345),
        SimpleNamespace(server_address=("127.0.0.1", 8765)),
    )
    assert int(output.getvalue().split()[1]) == 409
    assert not config.exists()
