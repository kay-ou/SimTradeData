"""Download and inspect Hithink market dumps without changing production data."""

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import duckdb
import numpy as np
import pandas as pd

BASE_URL = "https://fuyao.aicubes.cn/api/dump/market-dumps"
DAILY_FIELDS = {
    "open_price": "open",
    "high_price": "high",
    "low_price": "low",
    "close_price": "close",
    "volume": "volume",
    "turnover": "money",
}
ACTION_FIELDS = {
    "dividend_per_share": "bonus_ps",
    "per_share_bonus": "allotted_ps",
    "allotment_ratio": "rationed_ps",
    "allotment_price": "rationed_px",
}


def download_dump(kind, target):
    """Keep API keys and temporary signed URLs out of files and exceptions."""
    if kind not in {"daily-k", "daily-k-10d", "adjustment-factors"}:
        raise ValueError("Unsupported Hithink dump")
    from simtradedata.config.local_settings import source_credentials
    key = source_credentials("hithink")["api_key"].strip()
    if not key:
        raise ValueError("Configure HITHINK_FINANCE_API_KEY first")
    request = Request(f"{BASE_URL}/{kind}/download-url", headers={"X-api-key": key})
    try:
        with urlopen(request, timeout=60) as response:
            payload = json.load(response)
        if payload.get("code") != 0:
            raise ValueError("Hithink signing request failed")
        url = payload["data"]["presigned_url"]
        if urlsplit(url).scheme != "https":
            raise ValueError("Expected an HTTPS download URL")
        # The API key is sent only to the signing endpoint, never to object storage.
        with urlopen(url, timeout=120) as response, Path(target).open("wb") as output:
            shutil.copyfileobj(response, output)
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError(
            "Hithink download failed; check credentials, permissions and connectivity"
        ) from None


def normalize_dump(frame, actions=False):
    """Map documented source units and Shanghai dates; never invent missing values."""
    fields = ACTION_FIELDS if actions else DAILY_FIELDS
    timestamp = "ex_date_ms" if actions else "date_ms"
    required = {"thscode", "currency", timestamp, *fields}
    if not actions:
        required.update({"interval", "adjusted"})
    if not required.issubset(frame.columns) or frame.empty:
        raise ValueError("Empty dump or missing required columns")
    if not frame["thscode"].str.fullmatch(r"\d{6}\.(SH|SZ|BJ)", na=False).all():
        raise ValueError("Invalid security codes")
    if not frame["currency"].eq("CNY").all():
        raise ValueError("Expected CNY")
    if (
        not actions
        and not (frame["interval"].eq("1d") & frame["adjusted"].eq("none")).all()
    ):
        raise ValueError("Expected unadjusted daily prices")
    result = frame[list(fields)].rename(columns=fields).copy()
    result.insert(
        0, "symbol", frame["thscode"].str.replace(r"\.SH$", ".SS", regex=True)
    )
    dates = pd.to_datetime(
        frame[timestamp], unit="ms", utc=True, errors="raise"
    ).dt.tz_convert("Asia/Shanghai")
    if dates.isna().any() or not dates.eq(dates.dt.normalize()).all():
        raise ValueError("Expected Shanghai midnight dates")
    result.insert(1, "date", dates.dt.tz_localize(None))
    for field in fields.values():
        result[field] = pd.to_numeric(result[field], errors="raise")
    if not np.isfinite(result[list(fields.values())]).all().all():
        raise ValueError("Missing or nonfinite source values")
    if result.duplicated(["symbol", "date"]).any():
        raise ValueError("Duplicate security/date records")
    if actions:
        if result[list(fields.values())].lt(0).any().any():
            raise ValueError("Negative corporate action values")
    else:
        if (
            result[["open", "high", "low", "close"]].le(0).any().any()
            or result[["volume", "money"]].lt(0).any().any()
            or result["volume"].mod(1).ne(0).any()
            or result["high"].lt(result[["open", "low", "close"]].max(axis=1)).any()
            or result["low"].gt(result[["open", "high", "close"]].min(axis=1)).any()
        ):
            raise ValueError("Invalid OHLC, volume or turnover")
    return result


def compare_daily(frame, database, symbols):
    """Compare raw prices in a read-only connection; gaps are distinct from conflicts."""
    sample = frame[frame["symbol"].isin(symbols)]
    with duckdb.connect(str(database), read_only=True) as connection:
        connection.register("hithink_sample", sample)
        local = connection.execute("""
            SELECT s.symbol, s.date, s.open, s.high, s.low, s.close, s.volume, s.money
            FROM stocks s JOIN hithink_sample h USING (symbol, date)
        """).fetchdf()
    joined = sample.merge(local, on=["symbol", "date"], suffixes=("_source", "_local"))
    report = []
    for symbol in symbols:
        source = sample[sample["symbol"].eq(symbol)]
        matched = joined[joined["symbol"].eq(symbol)]
        differences = {}
        for field in DAILY_FIELDS.values():
            # Prices allow sub-cent float noise; volume is exact and turnover allows 1 yuan.
            tolerance = (
                0.005
                if field in {"open", "high", "low", "close"}
                else (1 if field == "money" else 0)
            )
            differences[field] = int(
                (
                    ~np.isclose(
                        matched[field + "_source"],
                        matched[field + "_local"],
                        rtol=0,
                        atol=tolerance,
                    )
                ).sum()
            )
        report.append(
            {
                "symbol": symbol,
                "source_rows": len(source),
                "matched_rows": len(matched),
                "missing_local_rows": len(source) - len(matched),
                "differences": differences,
            }
        )
    return report


def prepare(
    output,
    daily_file=None,
    actions_file=None,
    incremental=False,
    database=None,
    symbols=("600519.SS", "000001.SZ", "600000.SS"),
):
    """Save inspected files and rejection evidence without changing production data."""
    output = Path(output).resolve()
    from simtradedata.utils.paths import PROJECT_ROOT
    if output.is_relative_to(PROJECT_ROOT):
        raise ValueError("Keep private market samples outside the repository")
    if output.exists():
        raise ValueError("Output already exists; choose a new inspection directory")
    if database is not None and not Path(database).is_file():
        raise ValueError("Comparison database does not exist")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".hithink-", dir=output.parent) as work:
        prepared = Path(work) / "prepared"
        prepared.mkdir()
        datasets = {}
        failures = []
        daily = None
        for name, supplied, kind, actions in (
            ("daily", daily_file, "daily-k-10d" if incremental else "daily-k", False),
            ("actions", actions_file, "adjustment-factors", True),
        ):
            raw = prepared / f"{name}.raw.parquet"
            if supplied is None:
                download_dump(kind, raw)
            else:
                shutil.copyfile(supplied, raw)
            source = pd.read_parquet(raw)
            try:
                frame = normalize_dump(source, actions=actions)
            except ValueError as error:
                timestamp = "ex_date_ms" if actions else "date_ms"
                keys = ["thscode", timestamp]
                if set(keys).issubset(source.columns):
                    duplicates = source[source.duplicated(keys, keep=False)]
                    if not duplicates.empty:
                        duplicates.to_parquet(
                            prepared / f"{name}.duplicates.parquet", index=False
                        )
                datasets[name] = {"status": "rejected", "source_rows": len(source)}
                failures.append({"dataset": name, "reason": str(error)})
                continue
            frame.to_parquet(prepared / f"{name}.parquet", index=False)
            datasets[name] = {
                "status": "validated",
                "rows": len(frame),
                "symbols": int(frame["symbol"].nunique()),
                "start": str(frame["date"].min().date()),
                "end": str(frame["date"].max().date()),
            }
            if not actions:
                daily = frame
        report = {
            "status": "fail" if failures else "pass",
            "source": "hithink",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "datasets": datasets,
            "failures": failures,
            "production_imported": False,
            "historical_completeness_verified": False,
            "comparison": (
                compare_daily(daily, database, symbols)
                if database and daily is not None
                else None
            ),
        }
        (prepared / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        prepared.rename(output)
    return report
