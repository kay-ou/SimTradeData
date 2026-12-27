"""
TTM (Trailing Twelve Months) indicator calculator

This module provides utilities to calculate TTM indicators from quarterly data.
"""

import pandas as pd

from simtradedata.utils.sampling import quarter_end_date

def calculate_ttm_indicators(df: pd.DataFrame, periods: int = 4) -> pd.DataFrame:
    """Calculate TTM from cumulative statements and exact prior-year reports.

    Missing statements yield NaN. Ratios alone cannot reconstruct a TTM value.
    """
    if periods != 4:
        raise ValueError("TTM requires twelve months (four quarters)")
    if df.empty:
        return df
    result = df.copy()
    date_column = next((name for name in ("end_date", "date") if name in result), None)
    result = result.sort_values(date_column) if date_column else result.sort_index()
    dates = pd.DatetimeIndex(
        pd.to_datetime(result[date_column] if date_column else result.index)
    )
    group_column = next((name for name in ("symbol", "code") if name in result), None)
    groups = result[group_column].to_numpy() if group_column else [""] * len(result)
    keys = pd.MultiIndex.from_arrays([groups, dates])
    if keys.has_duplicates:
        raise ValueError("Duplicate reporting periods for the same security")
    previous = pd.MultiIndex.from_arrays([groups, dates - pd.DateOffset(years=1)])
    annual = pd.MultiIndex.from_arrays(
        [groups, pd.to_datetime(dates.year - 1, format="%Y") + pd.offsets.YearEnd()]
    )

    def values(field):
        if field not in result:
            return pd.Series(float("nan"), index=result.index)
        return pd.to_numeric(result[field], errors="coerce").replace(
            [float("inf"), -float("inf")], float("nan")
        )

    def ttm(field):
        current = values(field)
        lookup = pd.Series(current.to_numpy(), index=keys)
        prior_year = pd.Series(lookup.reindex(annual).to_numpy(), index=result.index)
        prior_period = pd.Series(
            lookup.reindex(previous).to_numpy(), index=result.index
        )
        return current.where(dates.month == 12, current + prior_year - prior_period)

    profit, revenue, cost = (
        ttm("net_profit"),
        ttm("operating_revenue"),
        ttm("operating_cost"),
    )
    equity = values("se_without_mi").fillna(
        values("total_shareholder_equity") - values("minority_interests")
    )
    parent_profit = ttm("np_parent_company_owners")
    assets = values("total_assets")
    ratios = {
        "roe": parent_profit / equity.replace(0, float("nan")) * 100,
        "roa": profit / assets.replace(0, float("nan")) * 100,
        "net_profit_ratio": profit / revenue.replace(0, float("nan")) * 100,
        "gross_income_ratio": (revenue - cost) / revenue.replace(0, float("nan")) * 100,
    }
    financial_balance = (
        (values("total_assets") > 0)
        & (values("total_current_assets") == 0)
        & (values("total_current_liability") == 0)
    )
    ratios["gross_income_ratio"] = ratios["gross_income_ratio"].mask(financial_balance)
    inputs_available = {
        "roe": parent_profit.notna() & equity.notna(),
        "roa": profit.notna() & assets.notna(),
        "net_profit_ratio": profit.notna() & revenue.notna(),
        "gross_income_ratio": (revenue.notna() & cost.notna()) | financial_balance,
    }
    for field, value in ratios.items():
        target = field + "_ttm"
        if field in result or value.notna().any() or target in result:
            # Retain supplied values only where this indicator's inputs are absent.
            result[target] = value.replace(
                [float("inf"), -float("inf")], float("nan")
            ).where(inputs_available[field], values(target))
    return result


def get_quarters_in_range(start_date: str, end_date: str) -> list:
    """
    Get list of (year, quarter) tuples in date range
    
    Args:
        start_date: Start date (YYYY-MM-DD)
        end_date: End date (YYYY-MM-DD)
    
    Returns:
        List of (year, quarter) tuples
    """
    start = pd.to_datetime(start_date)
    end = pd.to_datetime(end_date)
    
    quarters = []
    
    # Start from the quarter of start_date
    year = start.year
    quarter = (start.month - 1) // 3 + 1
    
    while True:
        # Quarter end date
        q_end = pd.Timestamp(quarter_end_date(year, quarter))
        
        if q_end > end:
            break
        
        quarters.append((year, quarter))
        
        # Next quarter
        quarter += 1
        if quarter > 4:
            quarter = 1
            year += 1
    
    return quarters
