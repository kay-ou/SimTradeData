import json

import duckdb
import pandas as pd
import pytest

from simtradedata.hithink import compare_daily, download_dump, normalize_dump, prepare


def daily():
    return pd.DataFrame(
        {
            "thscode": ["600519.SH"],
            "currency": ["CNY"],
            "date_ms": [pd.Timestamp("2026-11-20", tz="Asia/Shanghai").value // 10**6],
            "interval": ["1d"],
            "adjusted": ["none"],
            "open_price": [10.0],
            "high_price": [11.0],
            "low_price": [9.0],
            "close_price": [10.5],
            "volume": [100],
            "turnover": [1050.0],
        }
    )


def actions():
    return pd.DataFrame(
        {
            "thscode": ["600519.SH"],
            "currency": ["CNY"],
            "ex_date_ms": daily()["date_ms"],
            "dividend_per_share": [0.2],
            "per_share_bonus": [0.1],
            "allotment_ratio": [0.05],
            "allotment_price": [8.0],
        }
    )


def test_dates_units_and_action_mapping():
    row = normalize_dump(daily()).iloc[0]
    assert row["symbol"] == "600519.SS"
    assert row["date"] == pd.Timestamp("2026-11-20")
    assert row["volume"] == 100
    action = normalize_dump(actions(), actions=True).iloc[0]
    assert action["bonus_ps"] == 0.2
    assert action["allotted_ps"] == 0.1
    assert action["rationed_ps"] == 0.05
    assert action["rationed_px"] == 8.0


@pytest.mark.parametrize(
    "field,value",
    [
        ("adjusted", "forward"),
        ("currency", "USD"),
        ("high_price", 9),
        ("turnover", None),
        ("volume", 1.5),
        ("thscode", "600519"),
        ("date_ms", 0),
    ],
)
def test_invalid_daily(field, value):
    frame = daily()
    frame[field] = value
    with pytest.raises(ValueError):
        normalize_dump(frame)


def test_duplicates_rejected():
    with pytest.raises(ValueError, match="Duplicate"):
        normalize_dump(pd.concat([daily(), daily()], ignore_index=True))


def test_comparison_is_read_only_and_reports_missing_and_conflicts(tmp_path):
    database = tmp_path / "cn.duckdb"
    original = normalize_dump(daily())
    with duckdb.connect(str(database)) as connection:
        connection.register("original", original)
        connection.execute("CREATE TABLE stocks AS SELECT * FROM original")
    source = original.copy()
    source["close"] = 10.6
    extra = original.copy()
    extra["date"] += pd.Timedelta(days=3)
    report = compare_daily(
        pd.concat([source, extra]), database, ["600519.SS", "000001.SZ"]
    )
    assert report[0]["differences"]["close"] == 1
    assert report[0]["missing_local_rows"] == 1
    assert report[1]["source_rows"] == 0
    with duckdb.connect(str(database), read_only=True) as connection:
        assert connection.execute("SELECT close FROM stocks").fetchone()[0] == 10.5


def test_offline_preparation_and_failure_cleanup(tmp_path):
    daily_path, actions_path = tmp_path / "d.parquet", tmp_path / "a.parquet"
    daily().to_parquet(daily_path)
    actions().to_parquet(actions_path)
    output = tmp_path / "inspection"
    report = prepare(output, daily_path, actions_path)
    assert report["datasets"]["daily"]["rows"] == 1
    assert not json.loads((output / "report.json").read_text())["production_imported"]
    with pytest.raises(ValueError, match="already exists"):
        prepare(output, daily_path, actions_path)
    invalid = actions().drop(columns="dividend_per_share")
    invalid.to_parquet(actions_path)
    rejected = prepare(tmp_path / "failed", daily_path, actions_path)
    assert rejected["status"] == "fail"
    assert rejected["datasets"]["actions"]["status"] == "rejected"
    assert (tmp_path / "failed" / "actions.raw.parquet").exists()
    assert not (tmp_path / "failed" / "actions.parquet").exists()


def test_duplicate_actions_preserve_rejection_evidence(tmp_path):
    daily_path, actions_path = tmp_path / "d.parquet", tmp_path / "a.parquet"
    daily().to_parquet(daily_path)
    conflicting = actions().copy()
    conflicting["dividend_per_share"] = 0.5
    pd.concat([actions(), conflicting]).to_parquet(actions_path)
    report = prepare(tmp_path / "inspection", daily_path, actions_path)
    assert report["status"] == "fail"
    assert report["datasets"]["daily"]["status"] == "validated"
    assert (
        len(pd.read_parquet(tmp_path / "inspection" / "actions.duplicates.parquet"))
        == 2
    )


def test_missing_database_checked_before_download(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("No downloads should start with a missing comparison database")

    monkeypatch.setattr("simtradedata.hithink.download_dump", unexpected)
    with pytest.raises(ValueError, match="database does not exist"):
        prepare(tmp_path / "inspection", database=tmp_path / "missing.duckdb")


def test_signed_url_not_exposed(monkeypatch, tmp_path):
    monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "private-key")

    def failed(*args, **kwargs):
        raise OSError("secret signed URL and private-key")

    monkeypatch.setattr("simtradedata.hithink.urlopen", failed)
    with pytest.raises(ValueError) as error:
        download_dump("daily-k", tmp_path / "file")
    assert "private-key" not in str(error.value)
    assert "signed URL" not in str(error.value)
