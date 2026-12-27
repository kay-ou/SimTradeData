from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from simtradedata.utils import sampling
from simtradedata.utils.ttm_calculator import (
    calculate_ttm_indicators,
    get_quarters_in_range,
)


@pytest.mark.parametrize(
    "start,end,expected",
    [
        ("2024-01-15", "2024-03-15", ["2024-02-01", "2024-03-01", "2024-03-15"]),
        ("2024-01-15", "2024-03-01", ["2024-02-01", "2024-03-01"]),
        ("2024-02-01", "2024-02-29", ["2024-02-01", "2024-02-29"]),
        ("2024-03-01", "2024-02-29", ["2024-02-29"]),
    ],
)
def test_monthly_starts_preserve_endpoint_and_return_datetimes(start, end, expected):
    dates = sampling.generate_monthly_start_dates(start, end)
    assert dates == [datetime.fromisoformat(value) for value in expected]
    assert all(type(value) is datetime for value in dates)


def test_monthly_starts_default_to_today(monkeypatch):
    monkeypatch.setattr(
        sampling, "datetime", SimpleNamespace(now=lambda: datetime(2024, 2, 29))
    )
    assert sampling.generate_monthly_start_dates("2024-01-15") == [
        datetime(2024, 2, 1),
        datetime(2024, 2, 29),
    ]


@pytest.mark.parametrize(
    "start,end,expected",
    [
        ("2024-02-15", "2024-03-31", [(2024, 1)]),
        ("2024-04-01", "2024-06-29", []),
        ("2024-06-30", "2024-06-30", [(2024, 2)]),
        ("2024-12-01", "2025-03-31", [(2024, 4), (2025, 1)]),
        ("2024-01-01", "2024-12-31", [(2024, 1), (2024, 2), (2024, 3), (2024, 4)]),
        ("2024-07-01", "2024-06-30", []),
    ],
)
def test_quarters_include_only_completed_quarters(start, end, expected):
    assert get_quarters_in_range(start, end) == expected


@pytest.mark.parametrize("date_format", ["column", "datetime_index", "named_index"])
def test_ratio_only_ttm_preserves_sorting_and_requires_statements(date_format):
    fields = ["roe", "roa", "net_profit_ratio", "gross_income_ratio"]
    frame = pd.DataFrame(
        {
            "end_date": [
                "2024-03-31",
                "2024-06-30",
                "2024-09-30",
                "2024-12-31",
                "2025-03-31",
            ],
            **{
                field: [value + offset * 10 for value in range(1, 6)]
                for offset, field in enumerate(fields)
            },
        }
    ).iloc[[3, 0, 4, 2, 1]]
    if date_format != "column":
        frame = frame.set_index("end_date")
        if date_format == "datetime_index":
            frame.index = pd.DatetimeIndex(frame.index, name=None)
    original = frame.copy(deep=True)

    result = calculate_ttm_indicators(frame)

    for field in fields:
        assert result[f"{field}_ttm"].isna().all()
    pd.testing.assert_frame_equal(frame, original)


def test_ttm_missing_base_fields_preserve_existing_indicators():
    frame = pd.DataFrame({"net_profit_ratio": [1.0, 2.0], "roe_ttm": [50.0, 60.0]})
    result = calculate_ttm_indicators(frame)
    assert result["roe_ttm"].tolist() == [50.0, 60.0]
    assert result["net_profit_ratio_ttm"].isna().all()
    assert "roa_ttm" not in result.columns


@pytest.mark.parametrize(
    "target,inputs",
    [
        ("roe_ttm", {"net_profit": 10.0}),
        ("roe_ttm", {"np_parent_company_owners": 10.0}),
        ("roe_ttm", {"se_without_mi": 100.0, "net_profit": 10.0}),
        ("roa_ttm", {"np_parent_company_owners": 10.0}),
        ("roa_ttm", {"net_profit": 10.0}),
        ("net_profit_ratio_ttm", {"np_parent_company_owners": 10.0}),
        ("net_profit_ratio_ttm", {"net_profit": 10.0}),
        ("gross_income_ratio_ttm", {"net_profit": 10.0}),
        ("gross_income_ratio_ttm", {"operating_revenue": 10.0}),
    ],
)
def test_supplied_ttm_survives_missing_own_inputs(target, inputs):
    frame = pd.DataFrame({"end_date": ["2022-12-31"], target: [7.0], **inputs})
    assert calculate_ttm_indicators(frame).loc[0, target] == 7.0


def test_ttm_input_availability_is_checked_per_indicator_and_row():
    frame = pd.DataFrame(
        {
            "end_date": ["2021-12-31", "2022-12-31"],
            "net_profit": [10.0, 20.0],
            "np_parent_company_owners": [None, 30.0],
            "total_assets": [100.0, 100.0],
            "se_without_mi": [100.0, 100.0],
            "roe_ttm": [7.0, 8.0],
            "roa_ttm": [9.0, 10.0],
        }
    )
    original = frame.copy(deep=True)
    result = calculate_ttm_indicators(frame)
    assert result["roe_ttm"].tolist() == [7.0, 30.0]
    assert result["roa_ttm"].tolist() == [10.0, 20.0]
    pd.testing.assert_frame_equal(frame, original)


@pytest.mark.parametrize(
    "target,inputs",
    [
        ("roe_ttm", {"np_parent_company_owners": 10.0, "se_without_mi": 0.0}),
        ("roa_ttm", {"net_profit": 10.0, "total_assets": 0.0}),
        ("net_profit_ratio_ttm", {"net_profit": 10.0, "operating_revenue": 0.0}),
        ("gross_income_ratio_ttm", {"operating_revenue": 0.0, "operating_cost": 1.0}),
    ],
)
def test_supplied_ttm_does_not_override_known_zero_denominator(target, inputs):
    frame = pd.DataFrame({"end_date": ["2022-12-31"], target: [7.0], **inputs})
    assert pd.isna(calculate_ttm_indicators(frame).loc[0, target])


def test_bank_gross_ttm_stays_unavailable_with_supplied_value():
    frame = pd.DataFrame(
        {
            "end_date": ["2022-12-31"],
            "net_profit": [10.0],
            "total_assets": [100.0],
            "total_current_assets": [0.0],
            "total_current_liability": [0.0],
            "gross_income_ratio_ttm": [7.0],
        }
    )
    assert pd.isna(calculate_ttm_indicators(frame).loc[0, "gross_income_ratio_ttm"])


def test_ttm_empty_input_preserves_identity():
    frame = pd.DataFrame()
    assert calculate_ttm_indicators(frame) is frame


def test_ttm_rejects_nonannual_windows():
    with pytest.raises(ValueError, match="four quarters"):
        calculate_ttm_indicators(pd.DataFrame({"roe": [1, 2]}), periods=2)
