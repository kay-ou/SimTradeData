"""Market-only packages must not depend on legacy quarterly financial data."""

import json

import pandas as pd
import pytest

from simtradedata.config.export_scope import include_fundamentals
from simtradedata.writers.duckdb_writer import DuckDBWriter
from tests.test_api_export_delta import _seed_delta_db
from tests.test_check_integrity import create_db
from scripts.check_integrity import check_integrity
from scripts.check_integrity import _stock_universe
from scripts.download import run_lifecycle_sync
from scripts.export_parquet import export_metadata


def seed_legacy_financial(writer):
    writer.conn.execute("""INSERT INTO fundamentals (symbol,date,roa,roe,debt_equity_ratio)
        VALUES ('000001.SZ','2015-03-31',10.0/51,10,50)""")


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_market_export_preserves_redis_fields_without_financial_sources(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS", "0")
    database = tmp_path / "cn.duckdb"
    _seed_delta_db(database)
    writer = DuckDBWriter(str(database))
    try:
        seed_legacy_financial(writer)
        writer.conn.execute("""INSERT INTO benchmark (date,open,high,low,close,volume,money)
            VALUES ('2005-05-09',10,11,9,10,1000,10000)""")
        before = writer.conn.execute("SELECT roa,roa_derived FROM fundamentals").fetchall()
        writer.conn.execute("UPDATE valuation SET roa=3.5,roe=9.0,pb=1.3")
        output = tmp_path / "package"
        if mode == "full":
            writer.export_to_parquet(str(output))
        else:
            writer.export_delta(str(output), "2026-06-25", "2026-06-26")
        assert not (output / "fundamentals").exists()
        assert (output / "stocks").is_dir()
        assert (output / "valuation").is_dir()
        valuation = pd.read_parquet(next((output / "valuation").glob("*.parquet")))
        assert set(valuation.roa.dropna()) == {3.5}
        assert set(valuation.roe.dropna()) == {9.0}
        assert writer.conn.execute("SELECT roa,roa_derived FROM fundamentals").fetchall() == before
        manifest = json.loads((output / "manifest.json").read_text())
        if mode == "full":
            assert "fundamentals" not in manifest["datasets"]
    finally:
        writer.close()


def test_default_export_still_rejects_unverified_legacy_financials(tmp_path, monkeypatch):
    monkeypatch.delenv("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS", raising=False)
    database = tmp_path / "cn.duckdb"
    _seed_delta_db(database)
    writer = DuckDBWriter(str(database))
    try:
        seed_legacy_financial(writer)
        with pytest.raises(ValueError, match="gpcw20150331.zip"):
            writer.export_to_parquet(str(tmp_path / "package"))
    finally:
        writer.close()


def test_market_integrity_keeps_redis_valuation_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS", "0")
    database = tmp_path / "cn.duckdb"
    create_db(database, include_active_valuation=False)
    report = check_integrity(str(database), target_date="2026-06-24")
    assert report["status"] == "fail"
    assert any(check["name"] == "active_valuation_latest" and check["status"] == "fail" for check in report["checks"])
    assert not any("fundamentals" in check["name"] for check in report["checks"])


def test_invalid_export_scope_is_rejected(monkeypatch):
    monkeypatch.setenv("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS", "invalid")
    with pytest.raises(ValueError, match="must be 0 or 1"):
        include_fundamentals()


@pytest.mark.parametrize("memory_limit", [None, "128MB"])
def test_metadata_refresh_preserves_market_snapshot_and_skips_financials(tmp_path, monkeypatch, memory_limit):
    monkeypatch.setenv("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS", "0")
    if memory_limit is None:
        monkeypatch.delenv("SIMTRADE_DUCKDB_MEMORY_LIMIT", raising=False)
    else:
        monkeypatch.setenv("SIMTRADE_DUCKDB_MEMORY_LIMIT", memory_limit)
    original_export = DuckDBWriter._export_metadata

    def bounded_export(writer, stage, market):
        limit, threads = writer.conn.execute("SELECT current_setting('memory_limit'), current_setting('threads')").fetchone()
        assert limit == ("953.6 MiB" if memory_limit is None else "122.0 MiB")
        assert threads == 2
        original_export(writer, stage, market)

    monkeypatch.setattr(DuckDBWriter, "_export_metadata", bounded_export)
    database = tmp_path / "cn.duckdb"
    _seed_delta_db(database)
    writer = DuckDBWriter(str(database))
    try:
        seed_legacy_financial(writer)
        writer.conn.execute("INSERT INTO benchmark (date,close) VALUES ('2005-05-09',10)")
    finally:
        writer.close()
    output = tmp_path / "snapshot"
    (output / "stocks").mkdir(parents=True)
    (output / "stocks/existing.parquet").write_bytes(b"existing price snapshot")
    (output / "manifest.json").write_text('{"version":"old-baseline"}')
    export_metadata(str(database), str(output), "cn")
    assert (output / "stocks/existing.parquet").read_bytes() == b"existing price snapshot"
    assert json.loads((output / "manifest.json").read_text())["version"] == "old-baseline"
    assert not (output / "fundamentals").exists()
    benchmark = pd.read_parquet(output / "metadata/benchmark.parquet")
    assert str(benchmark.date.min())[:10] == "2005-05-09"
    assert (output / "metadata/stock_metadata.parquet").exists()
    assert (output / "metadata/trade_days.parquet").exists()


def test_export_stubs_do_not_create_active_equities(tmp_path):
    database = tmp_path / "cn.duckdb"
    _seed_delta_db(database)
    writer = DuckDBWriter(str(database))
    try:
        writer.conn.execute("""INSERT INTO stock_metadata (symbol)
            VALUES ('000002.SS'), ('000022.SZ')""")
        writer.conn.execute("""INSERT INTO stock_metadata (symbol,stock_name,listed_date,security_type)
            VALUES ('000010.SZ','Confirmed missing stock','2020-01-01','1')""")
        symbols, _ = _stock_universe(writer.conn, "cn", "2026-06-26")
        assert '000002.SS' not in symbols
        assert '000022.SZ' not in symbols
        assert {'000001.SZ','600000.SS','000010.SZ'} <= set(symbols)
    finally:
        writer.close()


def test_redis_delisting_refresh_preserves_customer_names(tmp_path, monkeypatch):
    database = tmp_path / "cn.duckdb"
    _seed_delta_db(database)
    writer = DuckDBWriter(str(database))
    writer.write_stock_status("20260626", "DELISTING", ["000001.SZ"])
    writer.close()
    class Fetcher:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def fetch_stock_basic(self, symbol):
            assert symbol == "000001.SZ"
            return pd.DataFrame([{"status":"0", "outDate":"2026-06-25", "type":"1"}])
    monkeypatch.setattr("simtradedata.fetchers.baostock_fetcher.BaoStockFetcher", Fetcher)
    assert run_lifecycle_sync(str(database))
    writer = DuckDBWriter(str(database))
    try:
        row = writer.conn.execute("SELECT de_listed_date,stock_name FROM stock_metadata WHERE symbol='000001.SZ'").fetchone()
        assert str(row[0])[:10] == "2026-06-25"
        assert row[1] == "Ping An Bank"
    finally:
        writer.close()
