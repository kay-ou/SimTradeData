"""Regression coverage for issue #20's cumulative report and PTrade bases."""

import pandas as pd
import pytest

from simtradedata.utils.ttm_calculator import calculate_ttm_indicators
from simtradedata.validators.data_validator import DataQualityError
from simtradedata.writers.duckdb_writer import DuckDBWriter


@pytest.fixture
def statements():
    return pd.DataFrame(
        {
            "date": ["2021-09-30", "2021-12-31", "2022-09-30"],
            "net_profit": [30.0, 50.0, 45.0],
            "np_parent_company_owners": [25.0, 40.0, 38.0],
            "total_assets": [200.0, 220.0, 250.0],
            "se_without_mi": [100.0, 110.0, 120.0],
            "operating_revenue": [100.0, 160.0, 150.0],
            "total_operating_revenue": [120.0, 180.0, 180.0],
            "operating_cost": [60.0, 90.0, 80.0],
            "total_current_assets": [60.0, 80.0, 100.0],
            "total_current_liability": [30.0, 40.0, 50.0],
            "inventories": [10.0, 20.0, 30.0],
            "roe": [25.0, 40.0 / 110 * 100, 38.0 / 120 * 100],
            "roa": [999.0, 999.0, 999.0],
            "gross_income_ratio": [40.0, 43.75, 46.6666666667],
            "net_profit_ratio": [30.0, 31.25, 30.0],
            "net_profit_grow_rate": [999.0, 999.0, 999.0],
            "total_asset_grow_rate": [999.0, 999.0, 999.0],
            "total_asset_turnover_rate": [999.0, 999.0, 999.0],
            "current_assets_turnover_rate": [999.0, 999.0, 999.0],
        }
    )


def test_statement_bases_replace_finvalue_ratios_and_legacy_ttm(statements):
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600519.SS", statements)
        writer.conn.execute(
            "UPDATE fundamentals SET roe_ttm=16.61,roa_ttm=17,roe_ttm_derived=NULL,roa_ttm_derived=NULL"
        )
        writer.compute_derived_fundamentals()
        values = writer.conn.execute(
            """SELECT roe_ttm,roa_ttm,roa,net_profit_grow_rate,
            total_asset_grow_rate,total_asset_turnover_rate,current_assets_turnover_rate,
            net_profit_ratio_ttm,gross_income_ratio_ttm FROM fundamentals
            WHERE date='2022-09-30'"""
        ).fetchone()
        assert values == pytest.approx(
            [
                53 / 120 * 100,
                65 / 250 * 100,
                45 / 235 * 100,
                50,
                25,
                180 / 235,
                2,
                65 / 210 * 100,
                100 / 210 * 100,
            ]
        )
        before = writer.conn.execute(
            "SELECT * FROM fundamentals ORDER BY date"
        ).fetchall()
        changes = writer.conn.execute(
            "SELECT * FROM data_change_log ORDER BY date"
        ).fetchall()
        writer.compute_derived_fundamentals()
        assert (
            writer.conn.execute("SELECT * FROM fundamentals ORDER BY date").fetchall()
            == before
        )
        assert (
            writer.conn.execute(
                "SELECT * FROM data_change_log ORDER BY date"
            ).fetchall()
            == changes
        )


@pytest.mark.parametrize("date_format", ["column", "datetime_index", "named_index"])
def test_python_and_duckdb_ttm_agree_without_consecutive_rows(statements, date_format):
    frame = statements.rename(columns={"date": "end_date"}).iloc[[2, 0, 1]]
    if date_format != "column":
        frame = frame.set_index("end_date")
        if date_format == "datetime_index":
            frame.index = pd.DatetimeIndex(frame.index, name=None)
    before = frame.copy(deep=True)
    result = calculate_ttm_indicators(frame)
    assert result.iloc[-1]["roe_ttm"] == pytest.approx(53 / 120 * 100)
    assert result.iloc[-1]["roa_ttm"] == pytest.approx(26)
    assert result.iloc[-1]["net_profit_ratio_ttm"] == pytest.approx(65 / 210 * 100)
    assert result.iloc[-1]["gross_income_ratio_ttm"] == pytest.approx(100 / 210 * 100)
    pd.testing.assert_frame_equal(frame, before)


@pytest.mark.parametrize("missing", ["2021-09-30", "2021-12-31"])
def test_missing_required_report_is_null_instead_of_row_average(statements, missing):
    statements = statements[statements.date != missing]
    python_result = calculate_ttm_indicators(statements)
    assert pd.isna(python_result.iloc[-1].roe_ttm)
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600519.SS", statements)
        writer.compute_derived_fundamentals()
        assert writer.conn.execute(
            "SELECT roe_ttm,roa_ttm,net_profit_ratio_ttm FROM fundamentals WHERE date='2022-09-30'"
        ).fetchone() == (None, None, None)


def test_annual_ttm_needs_only_the_current_annual_report(statements):
    annual = statements[statements.date == "2021-12-31"]
    assert calculate_ttm_indicators(annual).iloc[0].roe_ttm == pytest.approx(
        40 / 110 * 100
    )
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600519.SS", annual)
        writer.compute_derived_fundamentals()
        assert writer.conn.execute(
            "SELECT roe_ttm,roa_ttm FROM fundamentals"
        ).fetchone() == pytest.approx([40 / 110 * 100, 50 / 220 * 100])


def test_bank_inapplicable_ratios_are_null(statements):
    statements["total_current_assets"] = 0.0
    statements["total_current_liability"] = 0.0
    statements["gross_income_ratio"] = 0.0
    statements["current_ratio"] = 0.0
    statements["quick_ratio"] = 0.0
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("000001.SZ", statements)
        writer.compute_derived_fundamentals()
        assert (
            writer.conn.execute(
                "SELECT current_ratio,quick_ratio,gross_income_ratio,gross_income_ratio_ttm,current_assets_turnover_rate FROM fundamentals WHERE date='2022-09-30'"
            ).fetchone()
            == (None,) * 5
        )
        assert writer.conn.execute(
            "SELECT roa_ttm FROM fundamentals WHERE date='2022-09-30'"
        ).fetchone() == (26.0,)


def test_symbol_scope_and_zero_denominators(statements):
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600519.SS", statements)
        writer.write_fundamentals("000001.SZ", statements)
        writer.conn.execute(
            "UPDATE fundamentals SET total_assets=0,se_without_mi=0 WHERE symbol='600519.SS' AND date='2022-09-30'"
        )
        writer.compute_derived_fundamentals(["600519.SS"])
        assert writer.conn.execute(
            "SELECT roe_ttm,roa_ttm FROM fundamentals WHERE symbol='600519.SS' AND date='2022-09-30'"
        ).fetchone() == (None, None)
        assert writer.conn.execute(
            "SELECT roa FROM fundamentals WHERE symbol='000001.SZ' AND date='2022-09-30'"
        ).fetchone() == (999.0,)


def test_full_and_delta_export_read_computed_ttm_without_averaging(
    statements, tmp_path
):
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600519.SS", statements)
        writer.compute_derived_fundamentals()
        full = tmp_path / "full"
        delta = tmp_path / "delta"
        full.mkdir()
        delta.mkdir()
        writer._export_fundamentals_batch(full)
        writer._export_delta_fundamentals_table(
            delta, "2022-01-01", "2022-12-31", changed_symbols=["600519.SS"]
        )
        for directory in (full, delta):
            frame = pd.read_parquet(directory / "600519.SS.parquet")
            row = frame[frame.date == pd.Timestamp("2022-09-30")].iloc[0]
            assert row.roe_ttm == pytest.approx(53 / 120 * 100)
            assert row.net_profit_ratio_ttm == pytest.approx(65 / 210 * 100)


@pytest.mark.parametrize("source", ["internal_gap", "cached", "receipt"])
def test_publication_rejects_missing_report_periods(tmp_path, source):
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_fundamentals("600519.SS", pd.DataFrame({"date": ["2022-09-30"]}))
        if source == "internal_gap":
            writer.write_fundamentals(
                "600519.SS", pd.DataFrame({"date": ["2022-03-31"]})
            )
        elif source == "cached":
            directory = tmp_path / "mootdx_financial"
            directory.mkdir()
            (directory / "gpcw20220630.zip").touch()
        else:
            writer.mark_fundamental_quarter_completed(2022, 2, 1)
        with pytest.raises(DataQualityError, match="2022-06-30"):
            writer._check_cn_fundamental_periods()


@pytest.mark.parametrize(
    "field,position",
    [
        ("current_ratio", 159),
        ("quick_ratio", 160),
        ("gross_income_ratio", 202),
        ("current_assets_turnover_rate", 179),
    ],
)
def test_financial_parser_masks_inapplicable_values_in_partial_requests(
    field, position
):
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher

    raw = pd.DataFrame(0.0, index=["000001", "600519"], columns=range(315))
    raw.iloc[:, 0] = 220930
    raw.iloc[:, 40] = 500.0
    raw.iloc[1, 21] = 100.0
    raw.iloc[1, 54] = 50.0
    raw.iloc[:, position] = 0.0
    result = MootdxAffairFetcher()._convert_to_ptrade_format(raw, fields=[field])
    assert pd.isna(result.iloc[0][field])
    assert result.iloc[1][field] == 0.0


def test_python_ttm_never_mixes_securities(statements):
    other = statements.copy()
    other["np_parent_company_owners"] *= 2
    mixed = pd.concat(
        [statements.assign(symbol="600519.SS"), other.assign(symbol="000001.SZ")]
    )
    result = calculate_ttm_indicators(mixed)
    last = result[result.date == "2022-09-30"].set_index("symbol")
    assert last.loc["600519.SS", "roe_ttm"] == pytest.approx(53 / 120 * 100)
    assert last.loc["000001.SZ", "roe_ttm"] == pytest.approx(106 / 120 * 100)


def test_reimport_recomputes_matching_future_reports_and_records_delta_changes(
    statements,
):
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600519.SS", statements)
        writer.compute_derived_fundamentals()
        writer.conn.execute("DELETE FROM data_change_log")
        writer.write_fundamentals(
            "600519.SS",
            pd.DataFrame({"date": ["2021-09-30"], "np_parent_company_owners": [30.0]}),
        )
        writer.compute_derived_fundamentals(["600519.SS"])
        assert writer.conn.execute(
            "SELECT roe_ttm FROM fundamentals WHERE date='2022-09-30'"
        ).fetchone()[0] == pytest.approx(48 / 120 * 100)
        assert (
            writer.conn.execute(
                "SELECT COUNT(*) FROM data_change_log WHERE date='2022-09-30'"
            ).fetchone()[0]
            == 1
        )


def test_gap_rejection_keeps_existing_export_and_database(tmp_path):
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_fundamentals(
            "600519.SS", pd.DataFrame({"date": ["2022-03-31", "2022-09-30"]})
        )
        previous = tmp_path / "export"
        previous.mkdir()
        (previous / "previous.txt").write_text("previous package")
        before = writer.conn.execute(
            "SELECT * FROM fundamentals ORDER BY date"
        ).fetchall()
        with pytest.raises(DataQualityError, match="2022-06-30"):
            writer.export_to_parquet(str(previous))
        assert (previous / "previous.txt").read_text() == "previous package"
        assert (
            writer.conn.execute("SELECT * FROM fundamentals ORDER BY date").fetchall()
            == before
        )


def test_empty_supplied_ttm_fields_are_recomputed_from_statements(statements):
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals(
            "600519.SS", statements.assign(roe_ttm=None, roa_ttm=None)
        )
        writer.compute_derived_fundamentals()
        assert writer.conn.execute(
            "SELECT roe_ttm,roa_ttm,roe_ttm_derived,roa_ttm_derived FROM fundamentals WHERE date='2022-09-30'"
        ).fetchone() == (pytest.approx(53 / 120 * 100), 26.0, True, True)


def test_quarter_import_computes_only_affected_securities(tmp_path, monkeypatch):
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
    from simtradedata.web.operations import update_fundamentals

    directory = tmp_path / "mootdx_financial"
    directory.mkdir()
    (directory / "gpcw20220930.zip").write_bytes(b"cached")
    raw = pd.DataFrame(0.0, index=["600000"], columns=range(315))
    raw.iloc[0, 0] = 220930
    raw.iloc[0, 40] = 200.0
    monkeypatch.setattr(MootdxAffairFetcher, "parse_local", lambda *args: raw)
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute(
            "INSERT INTO fundamentals(symbol,date,roe,debt_equity_ratio,roa) VALUES ('600001.SS','2022-09-30',10,100,10.0/101)"
        )
        result = update_fundamentals(
            tmp_path,
            {"request": {"mode": "reparse"}, "units": ["2022-09-30"], "unit_count": 1},
            writer=writer,
        )
        assert result["failed_units"] == []
        assert result["written"] == 1
        assert writer.conn.execute(
            "SELECT roa,roa_derived FROM fundamentals WHERE symbol='600001.SS'"
        ).fetchone() == (10 / 101, None)


def test_statement_ratios_retain_precision_and_fill_available_fields(statements):
    statements["basic_eps"] = [2., 3., 2.5]
    statements["ebit"] = [40., 60., 50.]
    statements["current_ratio"] = 999.
    statements["quick_ratio"] = 999.
    statements["basic_eps_yoy"] = 999.
    statements["np_parent_company_yoy"] = 999.
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600519.SS", statements)
        writer.compute_derived_fundamentals()
        row = writer.conn.execute("""
            SELECT roe,net_profit_ratio,gross_income_ratio,current_ratio,quick_ratio,
                   operating_revenue_grow_rate,basic_eps_yoy,np_parent_company_yoy,
                   inventory_turnover_rate,roa_ebit_ttm FROM fundamentals
            WHERE date='2022-09-30'
        """).fetchone()
        assert row == pytest.approx([
            38/120*100, 45/150*100, (150-80)/150*100, 2., 1.4,
            50., 25., (38-25)/25*100, 80/25, 70/250*100,
        ])


def test_financial_statements_without_current_buckets_do_not_supply_ebit_ttm(statements):
    statements["total_current_assets"] = 0.
    statements["total_current_liability"] = 0.
    statements["ebit"] = 0.
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("000001.SZ", statements)
        writer.compute_derived_fundamentals()
        assert writer.conn.execute("SELECT roa_ebit_ttm,inventory_turnover_rate FROM fundamentals WHERE date='2022-09-30'").fetchone() == (None, None)


@pytest.mark.parametrize("inputs", [{}, {"net_profit": 10.0, "total_assets": 100.0,
                                       "basic_eps": 1.0, "np_parent_company_owners": 10.0,
                                       "total_operating_revenue": 50.0, "total_current_assets": 20.0}])
def test_supplied_growth_and_turnover_survive_missing_statement_inputs(inputs, tmp_path):
    fields = ["net_profit_grow_rate", "basic_eps_yoy", "np_parent_company_yoy",
              "total_asset_grow_rate", "total_asset_turnover_rate", "current_assets_turnover_rate"]
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600000.SS", pd.DataFrame({
            "date": ["2022-09-30"], **{field: [20.0] for field in fields},
            **{field: [value] for field, value in inputs.items()},
        }))
        writer.compute_derived_fundamentals()
        assert writer.conn.execute(f"SELECT {','.join(fields)} FROM fundamentals").fetchone() == (20.0,) * len(fields)
        writer._export_fundamentals_batch(tmp_path)
        exported = pd.read_parquet(tmp_path / "600000.SS.parquet")
        assert exported[fields].iloc[0].tolist() == [20.0] * len(fields)


def test_known_zero_growth_and_turnover_denominators_clear_supplied_values():
    fields = ["net_profit_grow_rate", "basic_eps_yoy", "np_parent_company_yoy",
              "total_asset_grow_rate", "total_asset_turnover_rate", "current_assets_turnover_rate"]
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600000.SS", pd.DataFrame({
            "date": ["2021-09-30", "2021-12-31", "2022-09-30"],
            "net_profit": [0.0, 0.0, 10.0], "basic_eps": [0.0, 0.0, 1.0],
            "np_parent_company_owners": [0.0, 0.0, 10.0],
            "total_assets": [0.0, 0.0, 0.0], "total_current_assets": [0.0, 0.0, 0.0],
            "total_operating_revenue": [0.0, 0.0, 10.0],
            **{field: [20.0] * 3 for field in fields},
        }))
        writer.compute_derived_fundamentals()
        assert writer.conn.execute(f"SELECT {','.join(fields)} FROM fundamentals WHERE date='2022-09-30'").fetchone() == (None,) * len(fields)


def test_recomputation_checks_each_indicator_and_reporting_row():
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("600000.SS", pd.DataFrame({
            "date": ["2021-09-30", "2022-09-30"], "net_profit": [10.0, 15.0],
            "net_profit_grow_rate": [20.0, 20.0], "total_asset_grow_rate": [30.0, 30.0],
            "total_asset_turnover_rate": [2.5, 2.5],
        }))
        writer.compute_derived_fundamentals()
        assert writer.conn.execute("SELECT net_profit_grow_rate,total_asset_grow_rate,total_asset_turnover_rate FROM fundamentals ORDER BY date").fetchall() == [(20.0, 30.0, 2.5), (50.0, 30.0, 2.5)]
