"""Tests for DuckDB writer extra metadata tables."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pyarrow.parquet as pq
import pytest

from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
from simtradedata.writers.duckdb_writer import DuckDBWriter


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("resource", ["database_parent", "etf_research", "us_facts", "mootdx_financial", "tmp_duckdb"])
def test_market_export_rejects_source_directories_without_changing_them(tmp_path, mode, resource):
    data = tmp_path / "source"
    with DuckDBWriter(str(data / "custom.duckdb")) as writer:
        for name in ("etf_research", "us_facts", "mootdx_financial", "tmp_duckdb"):
            folder = data / name
            folder.mkdir()
            (folder / "source.bin").write_bytes(b"preserve this source")
        writer.conn.execute("CHECKPOINT")
        before = {str(path.relative_to(data)): path.read_bytes() for path in data.rglob("*") if path.is_file()}
        target = data if resource == "database_parent" else data / resource
        with pytest.raises(ValueError, match="source"):
            if mode == "full":
                writer.export_to_parquet(str(target), market="cn")
            else:
                writer.export_delta(str(target), "2026-01-05", "2026-01-06", market="cn")
        assert {str(path.relative_to(data)): path.read_bytes() for path in data.rglob("*") if path.is_file()} == before


def _seed_benchmark(conn):
    conn.execute(
        "INSERT INTO benchmark VALUES ('2015-01-01', 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)"
    )


@pytest.mark.unit
class TestWriteMoneyFlow:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def test_write_and_read(self):
        df = pd.DataFrame({
            "date": pd.to_datetime(["2025-01-02"]),
            "net_main": [1000.0], "net_super": [-500.0],
            "net_large": [1500.0], "net_medium": [-800.0], "net_small": [-200.0],
        })
        self.writer.write_money_flow("000001.SZ", df)
        result = self.writer.conn.execute(
            "SELECT * FROM money_flow WHERE symbol = '000001.SZ'"
        ).fetchdf()
        assert len(result) == 1
        assert result.iloc[0]["net_main"] == pytest.approx(1000.0)

    def test_upsert_replaces(self):
        df1 = pd.DataFrame({
            "date": pd.to_datetime(["2025-01-02"]),
            "net_main": [1000.0], "net_super": [0.0],
            "net_large": [0.0], "net_medium": [0.0], "net_small": [0.0],
        })
        df2 = pd.DataFrame({
            "date": pd.to_datetime(["2025-01-02"]),
            "net_main": [2000.0], "net_super": [0.0],
            "net_large": [0.0], "net_medium": [0.0], "net_small": [0.0],
        })
        self.writer.write_money_flow("000001.SZ", df1)
        self.writer.write_money_flow("000001.SZ", df2)
        result = self.writer.conn.execute(
            "SELECT net_main FROM money_flow WHERE symbol = '000001.SZ'"
        ).fetchone()
        assert result[0] == pytest.approx(2000.0)


@pytest.mark.unit
class TestValuationDailyFields:
    """Daily valuation fields must survive other writes and win exports."""

    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def test_write_valuation_preserves_daily_columns(self):
        # Simulate a daily-fields writer populating valuation columns.
        self.writer.conn.execute(
            "INSERT INTO valuation (symbol, date, pe_ttm, pb, roe, naps, "
            "a_shares, float_value) VALUES ('000001.SZ', DATE '2026-06-22', "
            "10.0, 2.0, 15.0, 8.0, 900.0, 5000.0)"
        )
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "pe_ttm": [12.0],
            "pb": [2.5],
        })
        self.writer.write_valuation("000001.SZ", df)
        row = self.writer.conn.execute(
            "SELECT pe_ttm, pb, roe, naps, a_shares, float_value "
            "FROM valuation WHERE symbol = '000001.SZ'"
        ).fetchone()
        assert row[0] == pytest.approx(12.0)  # overwritten by this source
        assert row[1] == pytest.approx(2.5)
        assert row[2] == pytest.approx(15.0)  # daily columns survive
        assert row[3] == pytest.approx(8.0)
        assert row[4] == pytest.approx(900.0)
        assert row[5] == pytest.approx(5000.0)

    def test_export_prefers_daily_valuation_fields(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "open": [10.0],
            "close": [10.0],
            "high": [10.8],
            "low": [9.9],
            "preclose": [9.8],
            "volume": [1000],
            "money": [10500.0],
        })
        self.writer.write_market_data("000001.SZ", market_df)
        self.writer.write_market_data("000002.SZ", market_df)
        # 000001.SZ carries daily values for every enriched field.
        self.writer.write_valuation("000001.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "pe_ttm": [12.0],
            "pb": [2.0],
            "roe": [15.0],
            "roa": [3.0],
            "naps": [8.0],
            "total_shares": [1000.0],
            "a_shares": [900.0],
            "float_value": [5000.0],
        }))
        # 000002.SZ only has pe/pb: enrichment falls back to quarterly
        # fundamentals and computed values.
        self.writer.write_valuation("000002.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "pe_ttm": [11.0],
            "pb": [2.2],
        }))
        self.writer.write_fundamentals("000002.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-03-31"]),
            "publ_date": pd.to_datetime(["2026-04-20"]),
            "roe": [9.5],
            "total_shares": [800.0],
            "a_floats": [400.0],
        }))
        _seed_benchmark(self.writer.conn)

        # The metadata population step fetches the stock list from an external
        # service; the export under test must not depend on it.
        with patch.object(
            DuckDBWriter, "_ensure_stock_metadata_from_pool", lambda self: None
        ):
            self.writer.export_to_parquet(str(tmp_path), market="cn")

        row1 = pd.read_parquet(tmp_path / "valuation" / "000001.SZ.parquet").iloc[0]
        assert row1["roe"] == pytest.approx(15.0)  # daily wins over quarterly
        assert row1["naps"] == pytest.approx(8.0)  # real naps over close/pb
        assert row1["total_shares"] == pytest.approx(1000.0)
        # a_shares 客户侧已停供：导出置 NULL 对齐平台，旧口径冻结值会误导策略
        assert pd.isna(row1["a_shares"])
        assert row1["float_value"] == pytest.approx(5000.0)  # daily value over computed
        assert row1["total_value"] == pytest.approx(10000.0)

        row2 = pd.read_parquet(tmp_path / "valuation" / "000002.SZ.parquet").iloc[0]
        assert row2["roe"] == pytest.approx(9.5)  # quarterly fallback
        assert row2["naps"] == pytest.approx(round(10.0 / 2.2, 4))
        assert row2["total_shares"] == pytest.approx(800.0)
        assert row2["float_value"] == pytest.approx(4000.0)  # a_floats * close

    def test_export_prefers_direct_a_floats_over_derived(self, tmp_path):
        """redis 直供 a_floats（平台流通股本）优先于 float_value/close 派生。"""
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "open": [10.0], "close": [10.0], "high": [10.2], "low": [9.9],
            "preclose": [9.0], "volume": [1000], "money": [10000.0],
        })
        self.writer.write_market_data("000001.SZ", market_df)
        # 直供 55.0，派生值是 9000/10 = 900：直供必须赢
        self.writer.write_valuation("000001.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "a_floats": [55.0],
            "float_value": [9000.0],
            "total_shares": [1000.0],
        }))
        _seed_benchmark(self.writer.conn)

        with patch.object(
            DuckDBWriter, "_ensure_stock_metadata_from_pool", lambda self: None
        ):
            self.writer.export_to_parquet(str(tmp_path), market="cn")

        row = pd.read_parquet(tmp_path / "valuation" / "000001.SZ.parquet").iloc[0]
        assert row["a_floats"] == pytest.approx(55.0)
        assert row["float_value"] == pytest.approx(9000.0)

    def test_export_derives_a_floats_from_snapshot(self, tmp_path):
        """a_floats = 快照 float_value / 当日收盘，使引擎现算的流通市值等于快照原值。"""
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "open": [10.0], "close": [10.0], "high": [10.2], "low": [9.9],
            "preclose": [9.0], "volume": [1000], "money": [10000.0],
        })
        for symbol in ("000001.SZ", "000002.SZ"):
            self.writer.write_market_data(symbol, market_df)
            # 季度股本刻意写 400，用来证明它不再被使用
            self.writer.write_fundamentals(symbol, pd.DataFrame({
                "date": pd.to_datetime(["2026-03-31"]),
                "publ_date": pd.to_datetime(["2026-04-20"]),
                "a_floats": [400.0],
            }))
        # 有快照：9000 / close(10.0) = 900
        self.writer.write_valuation("000001.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "float_value": [9000.0], "total_shares": [1000.0],
        }))
        # 无快照：不兜底，该列留空
        self.writer.write_valuation("000002.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "total_shares": [1000.0],
        }))
        _seed_benchmark(self.writer.conn)

        with patch.object(
            DuckDBWriter, "_ensure_stock_metadata_from_pool", lambda self: None
        ):
            self.writer.export_to_parquet(str(tmp_path), market="cn")

        row_a = pd.read_parquet(tmp_path / "valuation" / "000001.SZ.parquet").iloc[0]
        assert row_a["a_floats"] == pytest.approx(900.0)  # 9000 / 10.0
        assert row_a["a_floats"] != pytest.approx(400.0)  # 不再是季度股本
        # 引擎用 close × a_floats 现算流通市值，结果必须等于快照原值
        assert 10.0 * row_a["a_floats"] == pytest.approx(row_a["float_value"])

        row_b = pd.read_parquet(tmp_path / "valuation" / "000002.SZ.parquet").iloc[0]
        assert pd.isna(row_b["a_floats"])  # 无快照 -> NULL，不用季度股本编造
        assert row_b["float_value"] == pytest.approx(4000.0)  # float_value 列仍走原有兜底


@pytest.mark.unit
class TestExpandedFundamentals:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def test_mootdx_affair_default_keeps_statement_fields(self):
        raw = pd.DataFrame([[0.0] * 315], index=["000001"])
        raw.iloc[0, 0] = 260331
        raw.iloc[0, 40] = 123.0
        raw.iloc[0, 74] = 456.0
        raw.iloc[0, 107] = 789.0
        raw.iloc[0, 314] = 260430

        result = MootdxAffairFetcher()._convert_to_ptrade_format(raw)

        assert result.loc[0, "end_date"] == pd.Timestamp("2026-03-31")
        assert result.loc[0, "publ_date"] == pd.Timestamp("2026-04-30")
        assert result.loc[0, "total_assets"] == pytest.approx(123.0)
        assert result.loc[0, "operating_revenue"] == pytest.approx(456.0)
        assert result.loc[0, "net_operate_cash_flow"] == pytest.approx(789.0)

    def test_write_and_export_expanded_fundamentals(self, tmp_path):
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-03-31"]),
            "publ_date": pd.to_datetime(["2026-04-30"]),
            "roe": [10.5],
            "total_assets": [123.0],
            "total_liability": [45.0],
            "operating_revenue": [456.0],
            "net_profit": [67.0],
            "net_operate_cash_flow": [789.0],
            "total_shares": [1000.0],
            "a_floats": [800.0],
        })

        self.writer.write_fundamentals("000001.SZ", df)

        stored = self.writer.conn.execute("""
            SELECT total_assets, operating_revenue, net_operate_cash_flow
            FROM fundamentals
            WHERE symbol = '000001.SZ'
        """).fetchone()
        assert stored == pytest.approx((123.0, 456.0, 789.0))

        self.writer.write_stock_metadata(pd.DataFrame({
            "symbol": ["000001.SZ"],
            "stock_name": ["Ping An Bank"],
            "listed_date": ["1991-04-03"],
            "de_listed_date": ["2900-01-01"],
            "security_type": ["1"],
            "listing_status": ["1"],
            "blocks": ["{}"],
        }))
        _seed_benchmark(self.writer.conn)
        self.writer.export_to_parquet(str(tmp_path), market="cn")

        exported = pq.read_table(
            tmp_path / "fundamentals" / "000001.SZ.parquet"
        ).to_pandas()
        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["package_format"] == "simtrade-data-market-v1"
        assert manifest["mode"] == "full"
        assert "total_assets" in exported.columns
        assert "operating_revenue" in exported.columns
        assert "net_operate_cash_flow" in exported.columns
        assert exported.loc[0, "total_assets"] == pytest.approx(123.0)


@pytest.mark.unit
class TestWriteLhb:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def test_write_and_read(self):
        df = pd.DataFrame({
            "symbol": ["000001.SZ"],
            "date": pd.to_datetime(["2025-01-02"]),
            "reason": ["daily_limit"],
            "net_buy": [5e7], "buy_amount": [8e7], "sell_amount": [3e7],
        })
        self.writer.write_lhb(df)
        result = self.writer.conn.execute("SELECT * FROM lhb").fetchdf()
        assert len(result) == 1


@pytest.mark.unit
class TestWriteMarginTrading:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def test_write_and_read(self):
        df = pd.DataFrame({
            "date": pd.to_datetime(["2025-01-02"]),
            "rzye": [1e9], "rqyl": [5e7], "rzrqye": [1.05e9],
        })
        self.writer.write_margin_trading("000001.SZ", df)
        result = self.writer.conn.execute(
            "SELECT * FROM margin_trading WHERE symbol = '000001.SZ'"
        ).fetchdf()
        assert len(result) == 1


@pytest.mark.unit
class TestWriteIndexConstituents:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def test_write_and_replace(self):
        self.writer.write_index_constituents(
            "20260519", "000300.SS", ["600000.SS", "000001.SZ"]
        )
        self.writer.write_index_constituents(
            "20260519", "000300.SS", ["600000.SS", "600519.SS"]
        )

        result = self.writer.conn.execute(
            """
            SELECT date, index_code, symbols
            FROM index_constituents
            WHERE date = '20260519' AND index_code = '000300.SS'
            """
        ).fetchone()

        assert result[0] == "20260519"
        assert result[1] == "000300.SS"
        assert json.loads(result[2]) == ["600000.SS", "600519.SS"]


@pytest.mark.unit
class TestExportDelta:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def _seed_delta_data(self):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-19", "2026-06-22"]),
            "open": [10.0, 10.5],
            "close": [10.2, 10.8],
            "high": [10.3, 10.9],
            "low": [9.9, 10.4],
            "preclose": [9.8, 10.2],
            "volume": [1000, 1200],
            "money": [10000.0, 12960.0],
        })
        valuation_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "pe_ttm": [12.3],
            "pb": [1.4],
        })
        fundamentals_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-03-31", "2026-06-22"]),
            "publ_date": pd.to_datetime(["2026-04-20", "2026-06-22"]),
            "roe": [9.1, 9.8],
            "total_shares": [100.0, 100.0],
            "a_floats": [80.0, 80.0],
        })
        exrights_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "allotted_ps": [0.0],
            "rationed_ps": [0.0],
            "rationed_px": [0.0],
            "bonus_ps": [0.1],
            "dividend": [0.2],
        })
        benchmark_df = pd.DataFrame({
            "date": pd.to_datetime(["2015-01-01", "2026-06-22"]),
            "open": [3000.0, 4000.0],
            "high": [3010.0, 4010.0],
            "low": [2990.0, 3990.0],
            "close": [3005.0, 4005.0],
            "volume": [50000.0, 100000.0],
            "money": [1e9, 2e9],
        })

        self.writer.write_market_data("000001.SZ", market_df)
        self.writer.write_market_data("430001.BJ", market_df)
        self.writer.write_valuation("000001.SZ", valuation_df)
        self.writer.write_fundamentals("000001.SZ", fundamentals_df)
        self.writer.write_exrights("000001.SZ", exrights_df)
        self.writer.write_benchmark(benchmark_df)
        self.writer.write_trade_days(pd.DataFrame({"date": pd.to_datetime(["2026-06-22"])}))
        self.writer.write_index_constituents("20260622", "000300.SS", ["000001.SZ"])
        self.writer.write_stock_status("20260622", "HALT", ["000001.SZ"])
        self.writer.write_stock_metadata(pd.DataFrame({
            "symbol": ["000001.SZ", "430001.BJ"],
            "stock_name": ["Ping An Bank", "Filtered BJ"],
            "listed_date": ["1991-04-03", "2022-01-01"],
            "de_listed_date": ["2900-01-01", "2900-01-01"],
            "security_type": ["1", "1"],
            "listing_status": ["1", "1"],
            "blocks": ["{}", "{}"],
        }))

    def test_export_delta_writes_changed_rows_and_manifest(self, tmp_path):
        self._seed_delta_data()
        self.writer.conn.execute("DELETE FROM data_change_log")

        self.writer.export_delta(
            str(tmp_path),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )

        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["package_format"] == "simtradedata_delta_v1"
        assert manifest["base_version"] == "2026-06-20"
        assert manifest["target_version"] == "2026-06-22"
        assert manifest["changed_symbols"] == ["000001.SZ"]
        assert {item["table"] for item in manifest["changed_tables"]} == {
            "stocks",
            "valuation",
            "fundamentals",
            "exrights",
            "trade_days",
            "benchmark",
            "index_constituents",
            "stock_status",
            "stock_metadata",
        }
        paths = {item["path"] for item in manifest["files"]}
        assert paths == {
            "stocks/000001.SZ.parquet",
            "valuation/000001.SZ.parquet",
            "fundamentals/000001.SZ.parquet",
            "exrights/000001.SZ.parquet",
            "metadata/trade_days.parquet",
            "metadata/benchmark.parquet",
            "metadata/index_constituents.parquet",
            "metadata/stock_status.parquet",
            "metadata/stock_metadata.parquet",
            "metadata/version.parquet",
        }
        for item in manifest["files"]:
            file_path = tmp_path / item["path"]
            assert item["sha256"] == hashlib.sha256(file_path.read_bytes()).hexdigest()
            assert item["size"] == file_path.stat().st_size

        stocks = pd.read_parquet(tmp_path / "stocks" / "000001.SZ.parquet")
        assert stocks["date"].dt.strftime("%Y-%m-%d").tolist() == ["2026-06-22"]
        assert stocks.iloc[0]["close"] == pytest.approx(10.8)
        assert "stocks/430001.BJ.parquet" not in paths

    def test_export_delta_uses_latest_stock_date_as_default_target(self, tmp_path):
        self._seed_delta_data()

        self.writer.export_delta(str(tmp_path), base_version="2026-06-20", market="cn")

        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["target_version"] == "2026-06-22"

    @pytest.mark.parametrize("event_date,target_version", [
        ("2026-06-22", "2026-06-23"),
        ("2026-06-23", "2026-06-23"),
        ("2026-06-22", "2026-06-21"),
    ])
    @pytest.mark.parametrize("existing_output", [False, True])
    def test_us_delta_requires_full_baseline_when_history_cutoff_advances(
        self, tmp_path, event_date, target_version, existing_output,
    ):
        dates = pd.to_datetime(["2026-06-19", "2026-06-22", "2026-06-23"])
        self.writer.write_market_data("TEST.US", pd.DataFrame({
            "open": [100.], "close": [100.], "high": [100.], "low": [100.], "volume": [100],
        }, index=dates[:1]))
        self.writer.write_market_data("B.US", pd.DataFrame({"close": [10.], "volume": [100]}, index=pd.to_datetime(["2026-06-20"])))
        self.writer.export_to_parquet(str(tmp_path / "baseline"), market="us")
        self.writer.write_market_data("TEST.US", pd.DataFrame({
            "open": [25., 26.], "close": [25., 26.], "high": [25., 26.], "low": [25., 26.], "volume": [100] * 2,
        }, index=dates[1:]))
        self.writer.write_exrights("TEST.US", pd.DataFrame({
            "allotted_ps": [3.], "bonus_ps": [1.],
        }, index=pd.to_datetime([event_date])))
        output = tmp_path / "delta"
        if existing_output:
            output.mkdir()
            (output / "existing.txt").write_text("keep this package")
            (output / "manifest.json").write_text('{"mode":"previous"}')
            (output / "stocks").mkdir()
            (output / "stocks/TEST.US.parquet").write_bytes(b"previous parquet")
            before = {str(path.relative_to(output)): path.read_bytes() for path in output.rglob("*") if path.is_file()}
        with pytest.raises(ValueError, match="full baseline"):
            self.writer.export_delta(str(output), base_version="2026-06-20",
                                     target_version=target_version, market="us")
        if existing_output:
            assert (output / "existing.txt").read_text() == "keep this package"
            assert {str(path.relative_to(output)): path.read_bytes() for path in output.rglob("*") if path.is_file()} == before
        else:
            assert not output.exists()

    @pytest.mark.parametrize("event_date,split,cash", [
        ("2026-06-22", 3., 1.),  # already present in the new baseline
        ("2026-06-23", 3., 0.),  # ordinary split does not truncate history
        ("2026-06-23", 0., 1.),  # ordinary cash dividend does not truncate history
        ("2026-06-24", 3., 1.),  # not yet applied to any source quote
    ])
    def test_us_delta_allows_unchanged_history_cutoff(self, tmp_path, event_date, split, cash):
        dates = pd.to_datetime(["2026-06-19", "2026-06-22", "2026-06-23"])
        self.writer.write_market_data("TEST.US", pd.DataFrame({
            "open": [100., 25., 26.], "close": [100., 25., 26.],
            "high": [100., 25., 26.], "low": [100., 25., 26.], "volume": [100] * 3,
        }, index=dates))
        self.writer.write_exrights("TEST.US", pd.DataFrame({
            "allotted_ps": [split], "bonus_ps": [cash],
        }, index=pd.to_datetime([event_date])))
        self.writer._record_us_export_history("2026-06-22")
        self.writer.export_delta(str(tmp_path / "delta"), base_version="2026-06-22",
                                 target_version="2026-06-23", market="us")
        exported = pd.read_parquet(tmp_path / "delta/stocks/TEST.US.parquet")
        assert exported.date.tolist()[-1] == pd.Timestamp("2026-06-23")

    def test_us_delta_rejects_cutoff_activated_after_baseline(self, tmp_path):
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [100.], "volume": [100]}, index=pd.to_datetime(["2026-06-19"])))
        self.writer.write_market_data("B.US", pd.DataFrame({"close": [10.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        self.writer.write_exrights("A.US", pd.DataFrame({"allotted_ps": [3.], "bonus_ps": [1.]}, index=pd.to_datetime(["2026-06-22"])))
        self.writer.export_to_parquet(str(tmp_path / "baseline"), market="us")
        assert pd.read_parquet(tmp_path / "baseline/stocks/A.US.parquet").close.tolist() == [100.]
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-24"])))
        with pytest.raises(ValueError, match="full baseline"):
            self.writer.export_delta(str(tmp_path / "delta"), "2026-06-23", "2026-06-24", market="us")
        assert not (tmp_path / "delta").exists()

    def test_us_delta_rejects_cutoff_for_previously_exported_exrights_only_symbol(self, tmp_path):
        self.writer.write_market_data("B.US", pd.DataFrame({"close": [10.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        self.writer.write_exrights("A.US", pd.DataFrame({"allotted_ps": [3.], "bonus_ps": [1.]}, index=pd.to_datetime(["2026-06-22"])))
        self.writer.export_to_parquet(str(tmp_path / "baseline"), market="us")
        assert (tmp_path / "baseline/exrights/A.US.parquet").is_file()
        assert json.loads((tmp_path / "baseline/metadata/us_history_cutoffs.json").read_text()) == {"A.US": None, "B.US": None}
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-24"])))
        with pytest.raises(ValueError, match="full baseline"):
            self.writer.export_delta(str(tmp_path / "delta"), "2026-06-23", "2026-06-24", market="us")
        assert not (tmp_path / "delta").exists()

    def test_us_delta_tracks_scope_across_successive_packages(self, tmp_path):
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [100., 25.], "volume": [100, 100]}, index=pd.to_datetime(["2026-06-19", "2026-06-23"])))
        self.writer.write_exrights("A.US", pd.DataFrame({"allotted_ps": [3.], "bonus_ps": [1.]}, index=pd.to_datetime(["2026-06-22"])))
        self.writer.export_to_parquet(str(tmp_path / "baseline"), market="us")
        manifest = json.loads((tmp_path / "baseline/manifest.json").read_text())
        assert manifest["date_range"]["start"] == "2026-06-23"
        version = pd.read_parquet(tmp_path / "baseline/metadata/version.parquet").iloc[0]
        assert version.start_date == "2026-06-23"
        assert json.loads((tmp_path / "baseline/metadata/us_history_cutoffs.json").read_text()) == {"A.US": "2026-06-22"}
        for date, base in [("2026-06-24", "2026-06-23"), ("2026-06-25", "2026-06-24")]:
            self.writer.write_market_data("A.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime([date])))
            self.writer.export_delta(str(tmp_path / date), base, date, market="us")
            assert json.loads(self.writer.conn.execute("SELECT history FROM _us_export_baselines WHERE version=?::DATE", [date]).fetchone()[0]) == {"A.US": "2026-06-22"}
            assert json.loads((tmp_path / date / "metadata/us_history_cutoffs.json").read_text()) == {"A.US": "2026-06-22"}

    def test_us_same_version_with_different_scope_requires_fresh_baseline(self, tmp_path):
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [100.], "volume": [100]}, index=pd.to_datetime(["2026-06-19"])))
        self.writer.write_market_data("B.US", pd.DataFrame({"close": [10.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        self.writer.export_to_parquet(str(tmp_path / "first"), market="us")
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        self.writer.write_exrights("A.US", pd.DataFrame({"allotted_ps": [3.], "bonus_ps": [1.]}, index=pd.to_datetime(["2026-06-22"])))
        self.writer.export_to_parquet(str(tmp_path / "second"), market="us")
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-24"])))
        with pytest.raises(ValueError, match="full baseline"):
            self.writer.export_delta(str(tmp_path / "delta"), "2026-06-23", "2026-06-24", market="us")
        old_id = json.loads((tmp_path / "first/manifest.json").read_text())["history_id"]
        new_id = json.loads((tmp_path / "second/manifest.json").read_text())["history_id"]
        assert old_id != new_id
        with pytest.raises(ValueError, match="full baseline"):
            self.writer.export_delta(str(tmp_path / "delta"), "2026-06-23", "2026-06-24", market="us", base_history_id=old_id)
        self.writer.export_delta(str(tmp_path / "delta"), "2026-06-23", "2026-06-24", market="us", base_history_id=new_id)
        corrected = pd.read_parquet(tmp_path / "delta/stocks/A.US.parquet")
        assert corrected.date.tolist() == list(pd.to_datetime(["2026-06-23", "2026-06-24"]))
        assert corrected.close.tolist() == [25., 25.]
        next_id = json.loads((tmp_path / "delta/manifest.json").read_text())["history_id"]
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-25"])))
        self.writer.export_delta(str(tmp_path / "next"), "2026-06-24", "2026-06-25", market="us", base_history_id=next_id)

    def test_us_delta_updates_valuations_after_fundamental_publication_correction(self, tmp_path):
        dates = pd.to_datetime(["2026-06-05", "2026-06-30"])
        self.writer.write_market_data("A.US", pd.DataFrame({"close": [100., 100.], "volume": [100, 100]}, index=dates))
        self.writer.write_valuation("A.US", pd.DataFrame({"pe_ttm": [100., 100.]}, index=dates))
        quarter = pd.to_datetime(["2026-03-31"])
        self.writer.write_fundamentals("A.US", pd.DataFrame({"roe": [20.], "publ_date": ["2026-05-01"]}, index=quarter))
        self.writer.export_to_parquet(str(tmp_path / "baseline"), market="us")
        assert pd.read_parquet(tmp_path / "baseline/valuation/A.US.parquet").roe.tolist() == [20., 20.]
        self.writer.conn.execute("DELETE FROM data_change_log")
        self.writer.write_fundamentals("A.US", pd.DataFrame({"roe": [20.], "publ_date": ["2026-07-01"]}, index=quarter))
        self.writer.conn.execute("UPDATE data_change_log SET changed_at='2026-07-02' WHERE table_name='fundamentals'")
        self.writer.export_delta(str(tmp_path / "delta"), "2026-06-30", "2026-07-02", market="us")
        corrected = pd.read_parquet(tmp_path / "delta/valuation/A.US.parquet")
        assert corrected.date.tolist() == list(dates)
        assert corrected.roe.isna().all()

    def test_us_metadata_does_not_copy_another_database_report(self, tmp_path):
        with DuckDBWriter(str(tmp_path / "first.duckdb")) as writer:
            source = tmp_path / "us_financial_sources.json"
            source.write_text(json.dumps({"database": str(tmp_path / "second.duckdb")}))
            metadata = tmp_path / "wrong"
            metadata.mkdir()
            writer._export_metadata(metadata, market="us")
            assert not (metadata / "us_financial_sources.json").exists()
            source.write_text(json.dumps({"database": str(tmp_path / "first.duckdb")}))
            matching = tmp_path / "matching"
            matching.mkdir()
            writer._export_metadata(matching, market="us")
            assert (matching / "us_financial_sources.json").read_bytes() == source.read_bytes()

    def test_export_delta_rejects_empty_delta(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-19"]),
            "open": [10.0],
            "close": [10.2],
            "high": [10.3],
            "low": [9.9],
            "preclose": [9.8],
            "volume": [1000],
            "money": [10000.0],
        })
        self.writer.write_market_data("000001.SZ", market_df)
        self.writer.conn.execute("DELETE FROM data_change_log")

        sentinel = tmp_path / "installed-package"
        sentinel.write_bytes(b"preserve on empty delta")

        with pytest.raises(ValueError, match="no changed rows"):
            self.writer.export_delta(
                str(tmp_path),
                base_version="2026-06-20",
                target_version="2026-06-22",
                market="cn",
            )
        assert sentinel.read_bytes() == b"preserve on empty delta"

    @pytest.mark.parametrize("status_date", ["2026-06-22", "20260622"])
    def test_export_delta_symbol_tables_match_full_export_rows(self, tmp_path, status_date):
        self._seed_delta_data()
        self.writer.write_stock_status(status_date, "HALT", ["000002.SZ"])
        self.writer.conn.execute("DELETE FROM data_change_log")
        full_dir = tmp_path / "full"
        delta_dir = tmp_path / "delta"

        self.writer.export_delta(
            str(delta_dir),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )
        self.writer.export_to_parquet(str(full_dir), market="cn")

        for directory in [full_dir, delta_dir]:
            status = pd.read_parquet(directory / "metadata" / "stock_status.parquet")
            assert "20260622" in status["date"].tolist()
            assert "2026-06-22" not in status["date"].tolist()

        for table in ["stocks", "valuation", "fundamentals", "exrights"]:
            delta_rows = pd.read_parquet(delta_dir / table / "000001.SZ.parquet")
            full_rows = pd.read_parquet(full_dir / table / "000001.SZ.parquet")
            expected_rows = full_rows[
                (full_rows["date"] > pd.Timestamp("2026-06-20"))
                & (full_rows["date"] <= pd.Timestamp("2026-06-22"))
            ]

            pd.testing.assert_frame_equal(
                delta_rows.reset_index(drop=True),
                expected_rows.reset_index(drop=True),
                check_dtype=False,
            )

    def test_full_export_includes_us_symbol_tables(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "open": [200.0],
            "close": [202.0],
            "high": [203.0],
            "low": [199.0],
            "preclose": [198.0],
            "volume": [1000000],
            "money": [202000000.0],
        })
        self.writer.write_market_data("AAPL.US", market_df)
        self.writer.write_valuation(
            "AAPL.US",
            pd.DataFrame({
                "date": pd.to_datetime(["2026-06-22"]),
                "pe_ttm": [25.0],
                "pb": [8.0],
            }),
        )
        self.writer.write_fundamentals(
            "AAPL.US",
            pd.DataFrame({
                "date": pd.to_datetime(["2026-03-31"]),
                "publ_date": ["2026-05-01"],
                "roe": [20.0],
                "net_profit_ratio": [20.0],
                "gross_income_ratio": [30.0],
                "total_shares": [100.0],
                "a_floats": [90.0],
            }),
        )
        self.writer.write_exrights(
            "AAPL.US",
            pd.DataFrame({
                "date": pd.to_datetime(["2026-06-22"]),
                "allotted_ps": [0.0],
                "rationed_ps": [0.0],
                "rationed_px": [0.0],
                "bonus_ps": [0.0],
                "dividend": [0.25],
            }),
        )

        self.writer.export_to_parquet(str(tmp_path), market="us")

        assert (tmp_path / "stocks" / "AAPL.US.parquet").exists()
        assert (tmp_path / "valuation" / "AAPL.US.parquet").exists()
        assert (tmp_path / "fundamentals" / "AAPL.US.parquet").exists()
        assert (tmp_path / "exrights" / "AAPL.US.parquet").exists()
        fundamentals = pd.read_parquet(tmp_path / "fundamentals" / "AAPL.US.parquet")
        assert fundamentals.net_profit_ratio_ttm.isna().all()
        assert fundamentals.gross_income_ratio_ttm.isna().all()
        assert fundamentals.roe_ttm.isna().all()

    def test_full_export_skips_valuation_symbol_without_stock_match(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "open": [10.0],
            "close": [10.5],
            "high": [10.8],
            "low": [9.9],
            "preclose": [9.8],
            "volume": [1000],
            "money": [10500.0],
        })
        valuation_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "pe_ttm": [12.0],
            "pb": [1.5],
        })

        self.writer.write_market_data("000001.SZ", market_df)
        self.writer.write_valuation("000001.SZ", valuation_df)
        self.writer.write_valuation("000002.SZ", valuation_df)
        _seed_benchmark(self.writer.conn)

        self.writer.export_to_parquet(str(tmp_path), market="cn")

        assert (tmp_path / "valuation" / "000001.SZ.parquet").exists()
        assert not (tmp_path / "valuation" / "000002.SZ.parquet").exists()

    def test_export_delta_exrights_can_rebuild_changed_factors(self, tmp_path):
        base_dir = tmp_path / "base" / "exrights"
        target_dir = tmp_path / "target" / "exrights"
        base_dir.mkdir(parents=True)
        target_dir.mkdir(parents=True)

        self.writer.write_exrights("000001.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-06-19"]),
            "allotted_ps": [0.0],
            "rationed_ps": [0.0],
            "rationed_px": [0.0],
            "bonus_ps": [0.1],
            "dividend": [0.2],
        }))
        self.writer._export_exrights_batch(base_dir)

        self.writer.write_exrights("000001.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "allotted_ps": [0.1],
            "rationed_ps": [0.0],
            "rationed_px": [0.0],
            "bonus_ps": [0.2],
            "dividend": [0.3],
        }))
        self.writer.export_delta(
            str(tmp_path / "delta"),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )
        self.writer._export_exrights_batch(target_dir)

        base_rows = pd.read_parquet(base_dir / "000001.SZ.parquet")
        delta_rows = pd.read_parquet(tmp_path / "delta" / "exrights" / "000001.SZ.parquet")
        expected = pd.read_parquet(target_dir / "000001.SZ.parquet")

        assert delta_rows["date"].dt.strftime("%Y-%m-%d").tolist() == [
            "2026-06-19",
            "2026-06-22",
        ]
        rebuilt = pd.concat([base_rows, delta_rows], ignore_index=True)
        rebuilt = rebuilt.drop_duplicates(["date"], keep="last").sort_values("date")
        pd.testing.assert_frame_equal(
            rebuilt.reset_index(drop=True),
            expected.reset_index(drop=True),
            check_dtype=False,
        )

    def test_export_delta_requires_explicit_halt_evidence(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-19", "2026-06-22"]),
            "open": [10.0, 10.0],
            "close": [10.2, 10.2],
            "high": [10.3, 10.2],
            "low": [9.9, 10.2],
            "preclose": [9.8, 10.2],
            "volume": [1000, 0],
            "money": [10000.0, 0.0],
        })
        self.writer.write_market_data("000001.SZ", market_df)

        self.writer.export_delta(
            str(tmp_path),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )
        assert not (tmp_path / 'metadata' / 'stock_status.parquet').exists()
        self.writer.conn.execute("INSERT INTO stock_status(date,status_type,symbols) VALUES ('20260622','HALT','[\"000001.SZ\"]')")
        self.writer.export_delta(str(tmp_path), base_version='2026-06-20', target_version='2026-06-22', market='cn')
        status = pd.read_parquet(tmp_path / "metadata" / "stock_status.parquet")
        assert status["date"].tolist() == ["20260622"]
        assert status.iloc[0]["status_type"] == "HALT"
        assert list(status.iloc[0]["symbols"]) == ["000001.SZ"]

    def test_delta_rows_can_rebuild_symbol_file(self, tmp_path):
        self._seed_delta_data()
        full_dir = tmp_path / "full"
        delta_dir = tmp_path / "delta"

        self.writer.export_to_parquet(str(full_dir), market="cn")
        full_rows = pd.read_parquet(full_dir / "stocks" / "000001.SZ.parquet")
        base_rows = full_rows[full_rows["date"] <= pd.Timestamp("2026-06-20")]

        self.writer.export_delta(
            str(delta_dir),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )

        delta_rows = pd.read_parquet(delta_dir / "stocks" / "000001.SZ.parquet")
        rebuilt = pd.concat([base_rows, delta_rows], ignore_index=True)
        rebuilt = rebuilt.drop_duplicates(["date"], keep="last").sort_values("date")
        expected = full_rows[full_rows["date"] <= pd.Timestamp("2026-06-22")]

        pd.testing.assert_frame_equal(
            rebuilt.reset_index(drop=True),
            expected.reset_index(drop=True),
            check_dtype=False,
        )

    def test_export_delta_includes_historical_correction(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-19", "2026-06-22"]),
            "open": [10.0, 10.5],
            "close": [10.2, 10.8],
            "high": [10.3, 10.9],
            "low": [9.9, 10.4],
            "preclose": [9.8, 10.2],
            "volume": [1000, 1200],
            "money": [10000.0, 12960.0],
        })
        self.writer.write_market_data("000001.SZ", market_df)
        self.writer.conn.execute("DELETE FROM data_change_log")

        corrected = market_df.copy()
        corrected.loc[0, "close"] = 10.4
        self.writer.write_market_data("000001.SZ", corrected.iloc[[0]])

        self.writer.export_delta(
            str(tmp_path),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )

        delta_rows = pd.read_parquet(tmp_path / "stocks" / "000001.SZ.parquet")
        assert delta_rows["date"].dt.strftime("%Y-%m-%d").tolist() == [
            "2026-06-19",
            "2026-06-22",
        ]
        assert delta_rows.iloc[0]["close"] == pytest.approx(10.4)

    def test_export_delta_includes_metadata_only_change(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-19"]),
            "open": [10.0],
            "close": [10.2],
            "high": [10.3],
            "low": [9.9],
            "preclose": [9.8],
            "volume": [1000],
            "money": [10000.0],
        })
        self.writer.write_market_data("000001.SZ", market_df)
        self.writer.conn.execute("DELETE FROM data_change_log")
        self.writer.write_stock_metadata(pd.DataFrame({
            "symbol": ["000001.SZ"],
            "stock_name": ["Updated Name"],
            "listed_date": ["1991-04-03"],
            "de_listed_date": ["2900-01-01"],
            "blocks": ['{"ZJHHY": ["Bank"]}'],
        }))

        self.writer.export_delta(
            str(tmp_path),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )

        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["changed_symbols"] == ["000001.SZ"]
        assert {item["table"] for item in manifest["changed_tables"]} == {"stock_metadata"}
        metadata = pd.read_parquet(tmp_path / "metadata" / "stock_metadata.parquet")
        assert metadata.iloc[0]["stock_name"] == "Updated Name"

    def test_export_delta_official_security_type_overrides_prefix_fallback(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "open": [10.0],
            "close": [10.2],
            "high": [10.3],
            "low": [9.9],
            "preclose": [9.8],
            "volume": [1000],
            "money": [10000.0],
        })
        self.writer.write_market_data("002999.SZ", market_df)
        self.writer.write_stock_metadata(pd.DataFrame({
            "symbol": ["002999.SZ"],
            "stock_name": ["ETF-like security"],
            "listed_date": ["2026-01-01"],
            "de_listed_date": ["2900-01-01"],
            "security_type": ["5"],
            "listing_status": ["1"],
            "blocks": ["{}"],
        }))

        with pytest.raises(ValueError, match="no changed rows"):
            self.writer.export_delta(
                str(tmp_path),
                base_version="2026-06-20",
                target_version="2026-06-22",
                market="cn",
            )

    def test_export_delta_unknown_security_type_does_not_drop_downloaded_stock(self, tmp_path):
        market_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-06-22"]),
            "open": [10.0],
            "close": [10.2],
            "high": [10.3],
            "low": [9.9],
            "preclose": [9.8],
            "volume": [1000],
            "money": [10000.0],
        })
        self.writer.write_market_data("000001.SZ", market_df)
        self.writer.write_market_data("002999.SZ", market_df)
        self.writer.write_stock_metadata(pd.DataFrame({
            "symbol": ["000001.SZ"],
            "stock_name": ["Ping An Bank"],
            "listed_date": ["1991-04-03"],
            "de_listed_date": ["2900-01-01"],
            "security_type": ["1"],
            "listing_status": ["1"],
            "blocks": ["{}"],
        }))

        self.writer.export_delta(
            str(tmp_path),
            base_version="2026-06-20",
            target_version="2026-06-22",
            market="cn",
        )

        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["changed_symbols"] == ["000001.SZ", "002999.SZ"]
        assert (tmp_path / "stocks" / "000001.SZ.parquet").exists()
        assert (tmp_path / "stocks" / "002999.SZ.parquet").exists()

    def test_cli_missing_db_exits_nonzero(self, tmp_path):
        result = subprocess.run(
            [
                sys.executable,
                "scripts/export_parquet.py",
                "--db",
                str(tmp_path / "missing.duckdb"),
                "--delta",
                "--base-version",
                "2026-06-20",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode != 0
        assert "Database not found" in result.stderr


def _seed_metadata_db(conn):
    conn.executemany(
        "INSERT INTO stocks (symbol, date) VALUES (?, ?)",
        [
            ("000001.SZ", "2026-09-30"),
            ("000002.SZ", "2026-09-30"),
            ("000003.SZ", "2024-06-27"),
        ],
    )
    conn.executemany(
        "INSERT INTO stock_pool VALUES (?, ?, ?)",
        [
            ("000001.SZ", "2020-01-01", "2026-09-30"),
            ("000002.SZ", "2020-01-01", "2026-09-30"),
            ("000003.SZ", "2020-01-01", "2024-06-27"),
        ],
    )
    # 000001 已有 redis 同步的名字；000002 库内无行（新股场景）
    conn.execute(
        "INSERT INTO stock_metadata (symbol, stock_name) VALUES ('000001.SZ', '平安银行')"
    )


@pytest.mark.unit
class TestEnsureStockMetadataNames:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")
        _seed_metadata_db(self.writer.conn)

    def teardown_method(self):
        self.writer.close()

    def test_export_metadata_preserves_names_and_verified_dates_without_network(self):
        self.writer.conn.execute("UPDATE stock_metadata SET listed_date='1991-04-03',de_listed_date='2027-01-01' WHERE symbol='000001.SZ'")
        with patch("mootdx.quotes.Quotes.factory", side_effect=AssertionError('Export must not fetch metadata')):
            self.writer._ensure_stock_metadata_from_pool()
        assert self.writer.conn.execute("SELECT stock_name,listed_date,de_listed_date FROM stock_metadata WHERE symbol='000001.SZ'").fetchone() == ('平安银行','1991-04-03','2027-01-01')
        assert self.writer.conn.execute("SELECT listed_date,de_listed_date FROM stock_metadata WHERE symbol='000003.SZ'").fetchone() == (None,None)

    def test_zero_history_symbol_remains_unverified(self):
        self.writer.conn.execute("INSERT INTO stock_pool VALUES ('000004.SZ','2020-01-01','2026-09-30')")
        self.writer._ensure_stock_metadata_from_pool()
        assert self.writer.conn.execute("SELECT listed_date,de_listed_date FROM stock_metadata WHERE symbol='000004.SZ'").fetchone() == (None,None)


@pytest.mark.unit
class TestWriteMarketDataInsertOnly:
    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    @staticmethod
    def _rows(date: str, close: float) -> pd.DataFrame:
        return pd.DataFrame({
            "date": pd.to_datetime([date]),
            "open": [close],
            "close": [close],
            "high": [close],
            "low": [close],
            "high_limit": [close * 1.1],
            "low_limit": [close * 0.9],
            "preclose": [close],
            "volume": [1000],
            "money": [close * 1000],
        })

    def test_insert_only_skips_existing_rows(self):
        assert self.writer.write_market_data(
            "000001.SZ", self._rows("2025-01-02", 10.0), insert_only=True
        ) == 1
        combined = pd.concat(
            [self._rows("2025-01-02", 99.0), self._rows("2025-01-03", 11.0)],
            ignore_index=True,
        )
        assert self.writer.write_market_data(
            "000001.SZ", combined, insert_only=True
        ) == 1
        rows = self.writer.conn.execute(
            "SELECT date, close FROM stocks WHERE symbol='000001.SZ' ORDER BY date"
        ).fetchall()
        assert [str(row[0]) for row in rows] == ["2025-01-02", "2025-01-03"]
        assert rows[0][1] == pytest.approx(10.0)

    def test_insert_only_logs_inserted_rows_only(self):
        self.writer.write_market_data(
            "000001.SZ", self._rows("2025-01-02", 10.0), insert_only=True
        )
        combined = pd.concat(
            [self._rows("2025-01-02", 10.0), self._rows("2025-01-03", 11.0)],
            ignore_index=True,
        )
        self.writer.write_market_data("000001.SZ", combined, insert_only=True)
        logged = self.writer.conn.execute(
            "SELECT date FROM data_change_log "
            "WHERE table_name='stocks' AND symbol='000001.SZ' ORDER BY date"
        ).fetchall()
        assert len(logged) == 2


@pytest.mark.unit
class TestExrightsDividendExport:
    """部分权威数据源只提供 bonus_ps；导出时必须回填 dividend。"""

    def setup_method(self):
        self.writer = DuckDBWriter(db_path=":memory:")

    def teardown_method(self):
        self.writer.close()

    def _write(self, symbol, dates, bonus, dividend):
        self.writer.write_exrights(symbol, pd.DataFrame({
            "date": pd.to_datetime(dates),
            "allotted_ps": [0.0] * len(dates),
            "rationed_ps": [0.0] * len(dates),
            "rationed_px": [0.0] * len(dates),
            "bonus_ps": bonus,
            "dividend": dividend,
        }))

    def test_batch_export_backfills_null_dividend(self, tmp_path):
        self._write("000001.SZ", ["2025-06-12", "2025-10-15"], [0.362, 0.236], [None, None])
        self._write("000002.SZ", ["2025-06-12"], [0.2], [0.3])
        self.writer._export_exrights_batch(tmp_path)

        filled = pd.read_parquet(tmp_path / "000001.SZ.parquet")
        assert filled["dividend"].tolist() == pytest.approx([0.362, 0.236])
        kept = pd.read_parquet(tmp_path / "000002.SZ.parquet")
        assert kept["dividend"].tolist() == pytest.approx([0.3])

    def test_non_us_export_preserves_combined_action_history(self, tmp_path):
        self.writer.write_market_data("TEST.HK", pd.DataFrame({
            "date": pd.to_datetime(["2025-06-13"]), "close": [10.], "volume": [100],
        }))
        self.writer.write_exrights("TEST.HK", pd.DataFrame({
            "date": pd.to_datetime(["2025-06-11", "2025-06-12"]),
            "allotted_ps": [0., 1.], "bonus_ps": [0.2, 0.3],
        }))
        self.writer._export_exrights_batch(tmp_path, market="hk")
        exported = pd.read_parquet(tmp_path / "TEST.HK.parquet")
        assert exported.date.tolist() == list(pd.to_datetime(["2025-06-11", "2025-06-12"]))

    def test_write_exrights_fills_contract_columns(self):
        # 来源只给 bonus_ps 时，其余事件局部字段必须补齐
        self.writer.write_exrights("000001.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2025-06-12"]),
            "bonus_ps": [0.362],
        }))
        row = self.writer.conn.execute(
            "SELECT allotted_ps, rationed_ps, rationed_px, bonus_ps, dividend "
            "FROM exrights WHERE symbol = '000001.SZ'"
        ).fetchone()
        assert row == pytest.approx((0.0, 0.0, 0.0, 0.362, 0.362))

    def test_write_exrights_preserves_official_factors(self):
        # 权威数据源先写入官方复权列，第二来源只更新事件局部列
        self.writer.conn.execute(
            "INSERT INTO exrights (symbol, date, allotted_ps, rationed_ps, "
            "rationed_px, bonus_ps, exer_forward_a, exer_forward_b, "
            "exer_backward_a, exer_backward_b) "
            "VALUES ('000001.SZ', DATE '2025-06-12', 0, 0, 0, 0.362, "
            "0.9, -0.05, 1.1, 0.15)"
        )
        self.writer.write_exrights("000001.SZ", pd.DataFrame({
            "date": pd.to_datetime(["2025-06-12"]),
            "allotted_ps": [0.0],
            "rationed_ps": [0.0],
            "rationed_px": [0.0],
            "bonus_ps": [0.362],
            "dividend": [None],
        }))
        row = self.writer.conn.execute(
            "SELECT exer_forward_a, exer_forward_b, exer_backward_a, "
            "exer_backward_b, dividend FROM exrights "
            "WHERE symbol = '000001.SZ' AND date = DATE '2025-06-12'"
        ).fetchone()
        assert row[0] == pytest.approx(0.9)
        assert row[1] == pytest.approx(-0.05)
        assert row[2] == pytest.approx(1.1)
        assert row[3] == pytest.approx(0.15)
        assert row[4] == pytest.approx(0.362)
