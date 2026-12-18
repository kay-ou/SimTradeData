import json

import duckdb
import pandas as pd
import pytest

from simtradedata.daily_import import import_daily
from simtradedata.source_policy import github_sources, open_database
from simtradedata.writers.duckdb_writer import DuckDBWriter


def fixture(tmp_path, source="hithink", market="cn"):
    symbol = "600519.SS" if market == "cn" else "AAPL.US"
    frame = pd.DataFrame(
        {
            "symbol": [symbol, symbol],
            "date": pd.to_datetime(["2026-11-02", "2026-11-03"]),
            "open": [10.0, 10.0],
            "high": [11.0, 11.0],
            "low": [9.0, 9.0],
            "close": [10.5, 10.5],
            "volume": [100, 100],
            "money": [1050.0, 1050.0],
        }
    )
    database = tmp_path / "central.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.register("baseline", frame.iloc[:1])
        connection.execute("CREATE TABLE stocks AS SELECT * FROM baseline")
    path = tmp_path / (symbol + ".parquet")
    frame.to_parquet(path, index=False)
    report = {
        "source": source,
        "observed_at": "2026-12-17T12:00:00+00:00",
        "datasets": {"daily": {"status": "validated"}},
        "period": "day",
        "samples": [{"symbol": symbol, "status": "validated"}],
    }
    (tmp_path / "report.json").write_text(json.dumps(report))
    return database, path, report


@pytest.mark.parametrize("source,market", [("hithink", "cn"), ("longbridge", "us")])
def test_normal_import_and_github_filter(tmp_path, source, market):
    database, path, _ = fixture(tmp_path, source, market)
    result = import_daily(database, path, source, market)
    assert result["inserted_rows"] == 1
    assert not result["github_allowed"]
    with duckdb.connect(str(database), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM stocks").fetchone()[0] == 2
        assert (
            connection.execute("SELECT source FROM daily_sources").fetchone()[0]
            == source
        )
        with github_sources(connection):
            assert connection.execute("SELECT count(*) FROM stocks").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM stocks").fetchone()[0] == 2
    assert import_daily(database, path, source, market)["inserted_rows"] == 0


def test_minute_report_is_rejected(tmp_path):
    database, path, report = fixture(tmp_path, "longbridge", "us")
    report["period"] = "minute"
    (tmp_path / "report.json").write_text(json.dumps(report))
    with pytest.raises(ValueError, match="daily data"):
        import_daily(database, path, "longbridge", "us")


def test_existing_central_database_required(tmp_path):
    database = tmp_path / "absent.duckdb"
    with pytest.raises(ValueError, match="existing central"):
        import_daily(database, tmp_path / "daily.parquet", "hithink", "cn")
    assert not database.exists()


def test_invalid_rows_do_not_write_sources(tmp_path):
    database, path, _ = fixture(tmp_path)
    frame = pd.read_parquet(path)
    frame.loc[1, "high"] = 1
    frame.to_parquet(path)
    with pytest.raises(ValueError, match="Invalid"):
        import_daily(database, path, "hithink", "cn")
    with duckdb.connect(str(database), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM stocks").fetchone()[0] == 1
        assert "daily_sources" not in {
            row[0] for row in connection.execute("SHOW TABLES").fetchall()
        }


def test_public_values_win_and_are_not_overwritten(tmp_path):
    database, path, _ = fixture(tmp_path)
    frame = pd.read_parquet(path)
    frame.loc[0, "close"] = 10.8
    frame.to_parquet(path)
    import_daily(database, path, "hithink", "cn")
    with duckdb.connect(str(database), read_only=True) as connection:
        assert connection.execute("SELECT close FROM stocks").fetchone()[0] == 10.5


def test_release_validation_uses_same_source_filter(tmp_path, monkeypatch):
    database, path, _ = fixture(tmp_path)
    import_daily(database, path, 'hithink', 'cn')
    monkeypatch.setenv('SIMTRADE_GITHUB_EXPORT', '1')
    with open_database(database) as connection:
        assert connection.execute('SELECT count(*) FROM stocks').fetchone()[0] == 1
    monkeypatch.delenv('SIMTRADE_GITHUB_EXPORT')
    with open_database(database) as connection:
        assert connection.execute('SELECT count(*) FROM stocks').fetchone()[0] == 2


def test_public_replacement_updates_imported_provenance(tmp_path):
    database, path, _ = fixture(tmp_path)
    with duckdb.connect(str(database)) as connection:
        connection.execute("ALTER TABLE stocks ADD PRIMARY KEY(symbol,date)")
    import_daily(database, path, "hithink", "cn")
    with DuckDBWriter(str(database)) as writer:
        replacement = pd.DataFrame({"open": [12.], "high": [13.], "low": [11.],
            "close": [12.5], "volume": [100], "money": [1250.]}, index=pd.to_datetime(["2026-11-03"]))
        writer.write_market_data("600519.SS", replacement)
        assert writer.conn.execute("SELECT source,github_allowed FROM daily_sources").fetchone() == ("existing", True)
        with github_sources(writer.conn):
            assert writer.conn.execute("SELECT close FROM stocks WHERE date='2026-11-03'").fetchone()[0] == 12.5


def test_insert_only_does_not_relabel_skipped_restricted_rows(tmp_path):
    database, path, _ = fixture(tmp_path)
    with duckdb.connect(str(database)) as connection:
        connection.execute("ALTER TABLE stocks ADD PRIMARY KEY(symbol,date)")
    import_daily(database, path, "hithink", "cn")
    with DuckDBWriter(str(database)) as writer:
        replacement = pd.DataFrame({"open": [12.], "high": [13.], "low": [11.],
            "close": [12.5], "volume": [100], "money": [1250.]}, index=pd.to_datetime(["2026-11-03"]))
        assert writer.write_market_data("600519.SS", replacement, insert_only=True) == 0
        assert writer.conn.execute("SELECT source,github_allowed FROM daily_sources").fetchone() == ("hithink", False)
        with github_sources(writer.conn):
            assert writer.conn.execute("SELECT count(*) FROM stocks WHERE date='2026-11-03'").fetchone()[0] == 0


def test_provenance_changes_follow_outer_transaction_rollback(tmp_path):
    database, path, _ = fixture(tmp_path)
    with duckdb.connect(str(database)) as connection:
        connection.execute("ALTER TABLE stocks ADD PRIMARY KEY(symbol,date)")
    import_daily(database, path, "hithink", "cn")
    with DuckDBWriter(str(database)) as writer:
        writer.begin()
        writer.write_market_data("600519.SS", pd.DataFrame({"open": [12.], "high": [13.], "low": [11.],
            "close": [12.5], "volume": [100], "money": [1250.]}, index=pd.to_datetime(["2026-11-03"])))
        writer.rollback()
        assert writer.conn.execute("SELECT github_allowed FROM daily_sources").fetchone()[0] is False
        assert writer.conn.execute("SELECT close FROM stocks WHERE date='2026-11-03'").fetchone()[0] == 10.5


def test_historical_import_reaches_delta_package(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMTRADE_DATA_INCLUDE_FUNDAMENTALS", "0")
    database, path, _ = fixture(tmp_path, "yfinance")
    frame = pd.read_parquet(path)
    database.unlink()
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("600519.SS", frame.iloc[1:])
        writer.conn.execute("DELETE FROM data_change_log")
    frame.iloc[:1].to_parquet(path, index=False)
    assert import_daily(database, path, "yfinance", "cn")["inserted_rows"] == 1
    with DuckDBWriter(str(database)) as writer:
        changes = writer.conn.execute("SELECT symbol,date,changed_at FROM data_change_log WHERE table_name='stocks'").fetchall()
        assert len(changes) == 1
        assert str(changes[0][1]) == "2026-11-02"
        assert import_daily(database, path, "yfinance", "cn")["inserted_rows"] == 0
        assert writer.conn.execute("SELECT symbol,date,changed_at FROM data_change_log WHERE table_name='stocks'").fetchall() == changes
        output = tmp_path / "delta"
        writer.export_delta(str(output), "2026-11-02", "2026-11-03")
    exported = pd.read_parquet(output / "stocks" / "600519.SS.parquet")
    assert "2026-11-02" in set(exported.date.astype(str))


def test_import_change_log_rolls_back_with_failed_stock_insert(tmp_path):
    database, path, _ = fixture(tmp_path)
    with duckdb.connect(str(database)) as connection:
        connection.execute("ALTER TABLE stocks ADD COLUMN required_value INTEGER DEFAULT NULL")
        connection.execute("UPDATE stocks SET required_value=1")
        connection.execute("ALTER TABLE stocks ALTER COLUMN required_value SET NOT NULL")
    with pytest.raises(duckdb.ConstraintException):
        import_daily(database, path, "hithink", "cn")
    with duckdb.connect(str(database)) as connection:
        assert connection.execute("SELECT count(*) FROM stocks").fetchone()[0] == 1
        assert "data_change_log" not in {row[0] for row in connection.execute("SHOW TABLES").fetchall()}


def test_longbridge_hk_import_uses_canonical_symbol(tmp_path):
    database, path, report = fixture(tmp_path, "longbridge", "us")
    frame = pd.read_parquet(path)
    frame["symbol"] = "700.HK"
    path = tmp_path / "700.HK.parquet"
    frame.to_parquet(path, index=False)
    report["samples"] = [{"symbol": "700.HK", "status": "validated"}]
    (tmp_path / "report.json").write_text(json.dumps(report))
    with duckdb.connect(str(database)) as connection:
        connection.execute("UPDATE stocks SET symbol='0700.HK'")
    assert import_daily(database, path, "longbridge", "hk")["inserted_rows"] == 1
    with duckdb.connect(str(database)) as connection:
        assert connection.execute("SELECT DISTINCT symbol FROM stocks").fetchall() == [("0700.HK",)]
        assert connection.execute("SELECT symbol FROM daily_sources").fetchall() == [("0700.HK",)]
    assert import_daily(database, path, "longbridge", "hk")["inserted_rows"] == 0


def test_longbridge_hk_alias_duplicates_are_rejected(tmp_path):
    database, path, report = fixture(tmp_path, "longbridge", "us")
    frame = pd.read_parquet(path)
    frame["symbol"] = ["700.HK", "0700.HK"]
    frame["date"] = pd.Timestamp("2026-11-02")
    path = tmp_path / "700.HK.parquet"
    frame.to_parquet(path, index=False)
    report["samples"] = [{"symbol": "700.HK", "status": "validated"}]
    (tmp_path / "report.json").write_text(json.dumps(report))
    with pytest.raises(ValueError, match="duplicate"):
        import_daily(database, path, "longbridge", "hk")
