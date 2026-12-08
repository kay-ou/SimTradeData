"""Optional quarterly fundamentals in market data packages."""

import os


def include_fundamentals() -> bool:
    value = os.environ.get("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS", "1")
    if value not in {"0", "1"}:
        raise ValueError("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS must be 0 or 1")
    return value == "1"
