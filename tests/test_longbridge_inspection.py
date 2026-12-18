import json

import pandas as pd
import pytest

from simtradedata.longbridge_inspection import (
    compare,
    inspect_samples,
    normalize,
    read_credentials,
)


def records():
    return [
        {
            "timestamp": "2026-11-02T14:30:00+00:00",
            "open": "10",
            "high": "11",
            "low": "9",
            "close": "10.5",
            "volume": "100",
            "turnover": "1050",
        }
    ]


def test_market_dates_and_codes():
    source = normalize(records(), "AAPL.US", "day")
    assert source.iloc[0]["symbol"] == "AAPL.US"
    assert source.iloc[0]["date"] == pd.Timestamp("2026-11-02")
    assert source.iloc[0]["money"] == 1050
    hk = normalize(records(), "700.HK", "day")
    assert hk.iloc[0]["symbol"] == "700.HK"


@pytest.mark.parametrize(
    "field,value", [("high", "8"), ("volume", "1.5"), ("turnover", None)]
)
def test_invalid_source_rejected(field, value):
    values = records()
    values[0][field] = value
    with pytest.raises(ValueError):
        normalize(values, "AAPL.US", "day")


def test_duplicates_rejected():
    with pytest.raises(ValueError, match="Duplicate"):
        normalize(records() * 2, "AAPL.US", "day")


def test_unknown_turnover_is_not_reported_as_difference():
    source = normalize(records(), "AAPL.US", "day")
    local = source[
        ["symbol", "date", "open", "high", "low", "close", "volume", "money"]
    ].copy()
    local["money"] = None
    report = compare(source, local)
    assert report["matched_rows"] == 1
    assert report["fields"]["money"] == {
        "compared_rows": 0,
        "central_null_rows": 1,
        "different_rows": 0,
    }


def test_numeric_object_columns_and_empty_overlap():
    source = normalize(records(), "AAPL.US", "day")
    local = source[
        ["symbol", "date", "open", "high", "low", "close", "volume", "money"]
    ].astype(object)
    assert compare(source, local)["fields"]["close"]["different_rows"] == 0
    local["symbol"] = "NVDA.US"
    report = compare(source, local)
    assert report["matched_rows"] == 0
    assert report["source_only_rows"] == 1
    assert report["central_only_rows"] == 1


def test_credentials_file_formats(tmp_path):
    path = tmp_path / "credentials.txt"
    values = {"app_key": "key", "app_secret": "secret", "access_token": "token"}
    path.write_text(json.dumps(values))
    assert read_credentials(path) == values
    path.write_text("LONGBRIDGE_APP_KEY=key\napp_secret: secret\naccess_token=token")
    assert read_credentials(path) == values


def test_private_samples_cannot_be_written_into_repository():
    from simtradedata.utils.paths import PROJECT_ROOT

    with pytest.raises(ValueError, match="outside the repository"):
        inspect_samples(
            PROJECT_ROOT / "data" / "private-sample",
            None,
            ["AAPL.US"],
            "2026-11-01",
            "2026-11-30",
        )
