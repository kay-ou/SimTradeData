"""Historical code changes must not block current daily publications."""

import json

import duckdb
import pandas as pd
import pytest

from scripts.download import run_lifecycle_sync
from scripts.check_integrity import _active_cn_symbols
from simtradedata.writers.duckdb_writer import DuckDBWriter


def seed_database(path, *, old_bar=False, known_exit=False, snapshot=False):
    writer = DuckDBWriter(db_path=str(path))
    try:
        writer.write_stock_metadata(pd.DataFrame([
            {"symbol": "000043.SZ", "stock_name": "中航善达",
             "de_listed_date": "2019-12-16" if known_exit else "2900-01-01"},
            {"symbol": "001914.SZ", "stock_name": "招商积余", "de_listed_date": "2900-01-01"},
            {"symbol": "000300.SS", "stock_name": "沪深300", "de_listed_date": "2900-01-01"},
        ]))
        writer.conn.execute("INSERT INTO stocks (symbol,date) VALUES ('001914.SZ','2026-12-11')")
        if old_bar:
            writer.conn.execute("INSERT INTO stocks (symbol,date) VALUES ('000043.SZ','2019-12-16')")
        if snapshot:
            writer.conn.execute("INSERT INTO stock_status (date,status_type,symbols) VALUES (?,?,?)",
                                ["20261211", "DELISTING", json.dumps(["000043.SZ"])])
    finally:
        writer.close()


def mock_basic(monkeypatch, records):
    calls = []

    class Fetcher:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def fetch_stock_basic(self, symbol):
            calls.append(symbol)
            return pd.DataFrame(records)

    monkeypatch.setattr("simtradedata.fetchers.baostock_fetcher.BaoStockFetcher", Fetcher)
    return calls


@pytest.mark.parametrize("old_bar,snapshot", [(False, False), (True, False), (False, True)])
def test_confirm_historical_exit_without_recent_redis_snapshot(tmp_path, monkeypatch, old_bar, snapshot):
    path = tmp_path / "cn.duckdb"
    seed_database(path, old_bar=old_bar, snapshot=snapshot)
    calls = mock_basic(monkeypatch, [{"status": "0", "outDate": "2019-12-16", "type": "1"}])
    assert run_lifecycle_sync(str(path))
    assert calls == ["000043.SZ"]
    with duckdb.connect(str(path), read_only=True) as conn:
        row = conn.execute("SELECT stock_name,de_listed_date,listing_status FROM stock_metadata WHERE symbol='000043.SZ'").fetchone()
        assert row == ("中航善达", "2019-12-16", "0")


def test_verified_exit_is_not_queried_again(tmp_path, monkeypatch):
    path = tmp_path / "cn.duckdb"
    seed_database(path, known_exit=True)
    calls = mock_basic(monkeypatch, [])
    assert run_lifecycle_sync(str(path))
    assert calls == []


def test_metadata_reset_is_reverified_before_active_universe_checks(tmp_path, monkeypatch):
    path = tmp_path / "cn.duckdb"
    seed_database(path)
    calls = mock_basic(monkeypatch, [{"status": "0", "outDate": "2019-12-16", "type": "1"}])
    for _ in range(2):
        with duckdb.connect(str(path)) as conn:
            conn.execute("UPDATE stock_metadata SET de_listed_date='2900-01-01' WHERE symbol='000043.SZ'")
            assert "000043.SZ" in _active_cn_symbols(conn, "2026-12-11")[0]
        assert run_lifecycle_sync(str(path))
        with duckdb.connect(str(path), read_only=True) as conn:
            assert _active_cn_symbols(conn, "2026-12-11")[0] == ["001914.SZ"]
    assert calls == ["000043.SZ", "000043.SZ"]


@pytest.mark.parametrize("records,success", [
    ([{"status": "1", "outDate": "", "type": "1"}], True),
    ([], False),
    ([{"status": "0", "outDate": "", "type": "1"}], False),
    ([{"status": "0", "outDate": "2026-12-14", "type": "1"}], False),
])
def test_missing_prices_never_infer_exit(tmp_path, monkeypatch, records, success):
    path = tmp_path / "cn.duckdb"
    seed_database(path)
    mock_basic(monkeypatch, records)
    assert run_lifecycle_sync(str(path)) is success
    with duckdb.connect(str(path), read_only=True) as conn:
        assert conn.execute("SELECT de_listed_date FROM stock_metadata WHERE symbol='000043.SZ'").fetchone()[0] == "2900-01-01"
