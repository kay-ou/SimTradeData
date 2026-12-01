"""A current price cursor must not conceal stale or incomplete calendars."""
import duckdb
import pandas as pd
import pytest

from scripts.download import run_calendar_sync
from simtradedata.web.completeness import calendar_covers
from simtradedata.writers.duckdb_writer import DuckDBWriter


@pytest.mark.parametrize("internal_gap", [False, True])
@pytest.mark.parametrize("filename", ["cn.duckdb", "custom.duckdb"])
def test_calendar_sync_ignores_current_price_cursor(tmp_path, monkeypatch, internal_gap, filename):
    end = "2026-12-01"
    last = end if internal_gap else "2026-11-23"
    dates = pd.date_range("2013-01-01", last)
    frame = pd.DataFrame({"date": dates, "is_trading_day": dates.dayofweek < 5})
    if internal_gap:
        frame = frame[frame.date != pd.Timestamp("2026-11-20")]
    path = tmp_path / filename
    with DuckDBWriter(str(path)) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date) VALUES ('000001.SZ','2026-12-01')")
        writer.conn.execute("CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)")
        writer.conn.register("initial_calendar", frame)
        writer.conn.execute("INSERT INTO exchange_calendar SELECT * FROM initial_calendar")
    calls = []
    class Router:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def get_trade_calendar(self, start, finish):
            calls.append((start, finish))
            days = pd.date_range(start, finish)
            return pd.DataFrame({"calendar_date": days, "is_trading_day": (days.dayofweek < 5).astype(int).astype(str)})
    monkeypatch.setattr("simtradedata.router.SmartRouter", Router)
    monkeypatch.setattr("simtradedata.etf_research.default_end_date", lambda: pd.Timestamp(end))
    assert run_calendar_sync(str(path))
    assert calls == [("2013-01-01" if internal_gap else "2026-11-24", end)]
    assert calendar_covers(tmp_path, "2013-01-01", end, db_path=path)
    if filename != "cn.duckdb":
        assert not (tmp_path / "cn.duckdb").exists()
    calls.clear()
    assert run_calendar_sync(str(path))
    assert not calls
    with duckdb.connect(str(path), read_only=True) as conn:
        assert conn.execute("SELECT MAX(date) FROM stocks").fetchone()[0].isoformat() == end
