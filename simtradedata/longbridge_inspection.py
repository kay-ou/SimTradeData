"""Read-only Longbridge samples for comparison with the existing central database."""

import json
import re
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd


def read_credentials(path):
    if path is None:
        from simtradedata.config.local_settings import source_credentials

        values = source_credentials("longbridge")
        if not all(values.values()):
            raise ValueError("Configure Longbridge credentials in the admin settings")
        return values
    from simtradedata.utils.paths import PROJECT_ROOT

    if Path(path).resolve().is_relative_to(PROJECT_ROOT):
        raise ValueError("Keep credentials outside the repository")
    text = Path(path).read_text(encoding="utf-8-sig").strip()
    if text.startswith("{"):
        values = json.loads(text)
    else:
        values = {}
        for line in text.splitlines():
            match = re.match(r"\s*(\w+)\s*[:=]\s*(.+?)\s*$", line)
            if match:
                values[match[1]] = match[2].strip("\"'")
    values = {
        key.lower().removeprefix("longbridge_"): value for key, value in values.items()
    }
    names = ("app_key", "app_secret", "access_token")
    if not all(
        isinstance(values.get(name), str) and values[name].strip() for name in names
    ):
        raise ValueError(
            "Credential file must contain app_key, app_secret and access_token"
        )
    return {name: values[name].strip() for name in names}


def normalize(records, symbol, period):
    if not re.fullmatch(r"[A-Z0-9.-]+\.(US|HK)", symbol):
        raise ValueError("Expected a US or HK Longbridge symbol")
    frame = pd.DataFrame(records)
    columns = ["open", "high", "low", "close", "volume", "turnover"]
    if frame.empty or not {"timestamp", *columns}.issubset(frame.columns):
        raise ValueError("Empty or incomplete candlesticks")
    timezone = "America/New_York" if symbol.endswith(".US") else "Asia/Hong_Kong"
    timestamps = pd.to_datetime(frame["timestamp"], utc=True, errors="raise")
    if timestamps.isna().any():
        raise ValueError("Missing timestamps")
    frame["timestamp"] = timestamps
    frame["date"] = (
        timestamps.dt.tz_convert(timezone).dt.tz_localize(None).dt.normalize()
    )
    frame["symbol"] = symbol
    for column in columns:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    if not np.isfinite(frame[columns]).all().all():
        raise ValueError("Missing or nonfinite source values")
    if (
        frame[["open", "high", "low", "close"]].le(0).any().any()
        or frame[["volume", "turnover"]].lt(0).any().any()
        or frame["volume"].mod(1).ne(0).any()
        or frame["high"].lt(frame[["open", "low", "close"]].max(axis=1)).any()
        or frame["low"].gt(frame[["open", "high", "close"]].min(axis=1)).any()
    ):
        raise ValueError("Invalid OHLC, volume or turnover")
    key = "date" if period == "day" else "timestamp"
    if frame.duplicated(["symbol", key]).any():
        raise ValueError("Duplicate bars")
    return frame.rename(columns={"turnover": "money"}).sort_values(key)


def compare(source, local):
    local = local.copy()
    local["date"] = pd.to_datetime(local["date"])
    joined = source.merge(
        local,
        on=["symbol", "date"],
        suffixes=("_source", "_central"),
        how="outer",
        indicator=True,
    )
    matched = joined[joined["_merge"].eq("both")]
    differences = {}
    for field in ("open", "high", "low", "close", "volume", "money"):
        tolerance = (
            0.005
            if field in {"open", "high", "low", "close"}
            else (1 if field == "money" else 0)
        )
        known = matched[field + "_central"].notna()
        differences[field] = {
            "compared_rows": int(known.sum()),
            "central_null_rows": int((~known).sum()),
            "different_rows": int(
                (
                    ~np.isclose(
                        matched.loc[known, field + "_source"],
                        matched.loc[known, field + "_central"].to_numpy(dtype=float),
                        rtol=0,
                        atol=tolerance,
                    )
                ).sum()
            ),
        }
    return {
        "matched_rows": len(matched),
        "source_only_rows": int(joined["_merge"].eq("left_only").sum()),
        "central_only_rows": int(joined["_merge"].eq("right_only").sum()),
        "fields": differences,
    }


def inspect_samples(
    output, credentials_file, symbols, start, end, period="day", database=None
):
    if period not in {"day", "minute"}:
        raise ValueError("Expected day or minute period")
    if not symbols or len(symbols) > 5 or len(set(symbols)) != len(symbols):
        raise ValueError("Use one to five unique sample symbols")
    if not all(re.fullmatch(r"[A-Z0-9.-]+\.(US|HK)", symbol) for symbol in symbols):
        raise ValueError("Expected US or HK sample symbols")
    start, end = pd.Timestamp(start).date(), pd.Timestamp(end).date()
    if start > end or (end - start).days > (31 if period == "day" else 0):
        raise ValueError("Limit daily samples to 32 days and minute samples to one day")
    if end >= pd.Timestamp.now(tz="UTC").date():
        raise ValueError("Only past sessions may be inspected")
    output = Path(output)
    from simtradedata.utils.paths import PROJECT_ROOT

    if output.resolve().is_relative_to(PROJECT_ROOT):
        raise ValueError("Keep private market samples outside the repository")
    if output.exists():
        raise ValueError("Inspection directory already exists; reuse its files")
    if database is not None and not Path(database).is_file():
        raise ValueError("Central database does not exist")
    credentials = read_credentials(credentials_file)
    from longbridge.openapi import (
        AdjustType,
        Config,
        Period,
        QuoteContext,
        TradeSessions,
    )

    try:
        context = QuoteContext(Config.from_apikey(**credentials))
    except Exception:  # noqa: BLE001 - SDK exception text may contain credentials.
        raise ValueError(
            "Longbridge connection failed; check account activation and credentials"
        ) from None
    output.mkdir(parents=True)
    report = {
        "source": "longbridge",
        "observed_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "period": period,
        "adjustment": "none",
        "trade_sessions": "intraday",
        "requested_start": str(start),
        "requested_end": str(end),
        "production_imported": False,
        "historical_completeness_verified": False,
        "database": str(database) if database else None,
        "samples": [],
    }
    for symbol in symbols:
        sample = {"symbol": symbol, "status": "failed"}
        try:
            bars = context.history_candlesticks_by_date(
                symbol,
                Period.Day if period == "day" else Period.Min_1,
                AdjustType.NoAdjust,
                start,
                end,
                TradeSessions.Intraday,
            )
            records = [
                {
                    "timestamp": bar.timestamp.isoformat(),
                    "open": str(bar.open),
                    "high": str(bar.high),
                    "low": str(bar.low),
                    "close": str(bar.close),
                    "volume": str(bar.volume),
                    "turnover": str(bar.turnover),
                    "trade_session": str(bar.trade_session),
                }
                for bar in bars
            ]
        except Exception:  # noqa: BLE001 - Do not expose SDK authentication details.
            sample["reason"] = (
                "Quote request failed; check permissions, quota and connectivity"
            )
            report["samples"].append(sample)
            continue
        (output / f"{symbol}.raw.json").write_text(
            json.dumps(records, indent=2), encoding="utf-8"
        )
        try:
            frame = normalize(records, symbol, period)
            if not frame["date"].between(pd.Timestamp(start), pd.Timestamp(end)).all():
                raise ValueError("Bars outside requested local-market dates")
            frame.to_parquet(output / f"{symbol}.parquet", index=False)
            sample.update(
                status="validated",
                rows=len(frame),
                start=str(frame["date"].min().date()),
                end=str(frame["date"].max().date()),
            )
            if database and period == "day" and symbol.endswith(".US"):
                with duckdb.connect(str(database), read_only=True) as connection:
                    local = connection.execute(
                        "SELECT symbol,date,open,high,low,close,volume,money FROM stocks "
                        "WHERE symbol=? AND date BETWEEN ? AND ?",
                        [symbol, start, end],
                    ).fetchdf()
                sample["comparison"] = compare(frame, local)
        except (ValueError, duckdb.Error) as error:
            sample.update(status="failed", reason=str(error))
        report["samples"].append(sample)
    report["status"] = (
        "pass" if all(s["status"] == "validated" for s in report["samples"]) else "fail"
    )
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report
