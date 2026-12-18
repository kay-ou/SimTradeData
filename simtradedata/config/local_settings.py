"""User configuration stored outside the repository; public responses omit secrets."""

import json
import os
import tempfile
import threading
from pathlib import Path

SOURCE_FIELDS = {
    "hithink": ("api_key",),
    "longbridge": ("app_key", "app_secret", "access_token"),
}
_lock = threading.RLock()


def settings_path():
    base = Path(
        os.environ.get("APPDATA")
        or os.environ.get("XDG_CONFIG_HOME")
        or Path.home() / ".config"
    )
    path = (
        Path(
            os.environ.get(
                "SIMTRADE_CONFIG_FILE", base / "SimTradeData" / "settings.json"
            )
        )
        .expanduser()
        .resolve()
    )
    root = Path(__file__).resolve().parents[2]
    if path.is_relative_to(root):
        raise ValueError("用户配置必须保存在项目目录之外")
    return path


def load_settings():
    path = settings_path()
    if not path.exists():
        return {"sources": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(
            value.get("sources", {}), dict
        ):
            raise TypeError
        return value
    except (ValueError, TypeError, OSError):
        raise ValueError("无法读取用户配置文件") from None


def source_credentials(source):
    fields = SOURCE_FIELDS[source]
    stored = load_settings().get("sources", {}).get(source, {})
    prefixes = {"hithink": "HITHINK_FINANCE", "longbridge": "LONGBRIDGE"}
    return {
        field: os.environ.get(f"{prefixes[source]}_{field.upper()}", "")
        or stored.get(field, "")
        for field in fields
    }


def public_settings(active_data_dir=None):
    value = load_settings()
    from simtradedata.utils.paths import get_data_path

    return {
        "data_dir": str(value.get("data_dir") or get_data_path()),
        "active_data_dir": (
            str(active_data_dir) if active_data_dir is not None else None
        ),
        "sources": {
            name: {field: bool(source_credentials(name)[field]) for field in fields}
            for name, fields in SOURCE_FIELDS.items()
        },
    }


def save_settings(body):
    if not isinstance(body, dict) or set(body) - {"data_dir", "sources"}:
        raise ValueError("配置字段无效")
    with _lock:
        value = load_settings()
        if "data_dir" in body:
            if not isinstance(body["data_dir"], str) or not body["data_dir"].strip():
                raise ValueError("请填写已有的数据目录")
            directory = Path(body["data_dir"]).expanduser().resolve()
            if not directory.is_dir():
                raise ValueError(
                    "数据目录不存在或当前服务无法访问，请在数据库所在环境启动管理台"
                )
            value["data_dir"] = str(directory)
        sources = body.get("sources", {})
        if not isinstance(sources, dict) or set(sources) - set(SOURCE_FIELDS):
            raise ValueError("未知数据源配置")
        value.setdefault("sources", {})
        for source, fields in sources.items():
            if not isinstance(fields, dict) or set(fields) - set(SOURCE_FIELDS[source]):
                raise ValueError("数据源凭据字段无效")
            stored = dict(value["sources"].get(source, {}))
            for field, secret in fields.items():
                if not isinstance(secret, str) or len(secret) > 4096:
                    raise ValueError("凭据格式无效")
                if secret.strip():
                    stored[field] = secret.strip()
            if stored and not all(
                stored.get(field) or source_credentials(source)[field]
                for field in SOURCE_FIELDS[source]
            ):
                raise ValueError("请完整填写该数据源所需凭据")
            value["sources"][source] = stored
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump(value, stream, ensure_ascii=False, indent=2)
            temporary.chmod(0o600)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return public_settings()
