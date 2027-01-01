# -*- coding: utf-8 -*-
"""
DuckDB writer for SimTradeData

This module provides incremental data storage using DuckDB,
with automatic upsert (INSERT OR REPLACE) for deduplication.
"""

import hashlib
import json
import logging
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import duckdb
import pandas as pd

from simtradedata.config.export_scope import include_fundamentals
from simtradedata.config.markets import MARKETS, REGIONAL_MARKETS
from simtradedata.config.field_mappings import (
    BENCHMARK_CONFIG,
    BENCHMARK_HISTORY_FLOOR,
    benchmark_history_ok,
)
from simtradedata.config.mootdx_finvalue_map import FULL_FUNDAMENTAL_FIELDS
from simtradedata.source_policy import record_public_daily_sources
from simtradedata.utils.directory_publication import directory_publication, recover_directory
from simtradedata.utils.process_lock import ProcessLock
from simtradedata.utils.paths import DUCKDB_PATH, safe_rmtree
from simtradedata.validators.data_validator import DataQualityError, validate_before_write
from simtradedata.web.daily_categories import ETF_SYMBOL_PATTERN, is_exchange_etf

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = str(DUCKDB_PATH)

_FUNDAMENTAL_EXTRA_COLUMNS = [
    "basic_eps",
    "undivided_profit",
    "naps",
    "capital_surplus_fund_ps",
    "net_operate_cash_flow_ps",
    "cash_equivalents",
    "account_receivable",
    "inventories",
    "total_current_assets",
    "fixed_assets",
    "intangible_assets",
    "total_non_current_assets",
    "total_assets",
    "shortterm_loan",
    "accounts_payable",
    "total_current_liability",
    "longterm_loan",
    "total_non_current_liability",
    "total_liability",
    "paidin_capital",
    "retained_profit",
    "total_shareholder_equity",
    "operating_revenue",
    "operating_cost",
    "financial_expense",
    "operating_profit",
    "total_profit",
    "net_profit",
    "np_parent_company_owners",
    "net_operate_cash_flow",
    "net_invest_cash_flow",
    "net_finance_cash_flow",
    "net_asset_grow_rate",
    "roe_weighted",
]

_FUNDAMENTAL_WRITE_COLUMNS = [
    "symbol",
    "date",
    "publ_date",
    "operating_revenue_grow_rate",
    "net_profit_grow_rate",
    "basic_eps_yoy",
    "np_parent_company_yoy",
    "net_profit_ratio",
    "net_profit_ratio_ttm",
    "gross_income_ratio",
    "gross_income_ratio_ttm",
    "roa",
    "roa_ttm",
    "roe",
    "roe_ttm",
    "total_asset_grow_rate",
    "total_asset_turnover_rate",
    "current_assets_turnover_rate",
    "inventory_turnover_rate",
    "accounts_receivables_turnover_rate",
    "current_ratio",
    "quick_ratio",
    "debt_equity_ratio",
    "interest_cover",
    "roic",
    "roa_ebit_ttm",
    "total_shares",
    "a_floats",
    *_FUNDAMENTAL_EXTRA_COLUMNS,
]

# Keep parser, schema migration, writes and exports aligned for newly mapped fields.
_ADDITIONAL_MAPPED_COLUMNS = [
    field for field in FULL_FUNDAMENTAL_FIELDS
    if field not in _FUNDAMENTAL_WRITE_COLUMNS
]
_FUNDAMENTAL_EXTRA_COLUMNS.extend(_ADDITIONAL_MAPPED_COLUMNS)
_FUNDAMENTAL_WRITE_COLUMNS.extend(_ADDITIONAL_MAPPED_COLUMNS)

_FUNDAMENTAL_EXPORT_EXTRA_SQL = ",\n                ".join(_FUNDAMENTAL_EXTRA_COLUMNS)

# Valuation export column list. Daily values (v.*) win over quarterly
# fundamentals enrichment (f.*) when present; fall back to the computed
# value otherwise.
#
# a_floats 优先使用日常估值字段；缺失时按 float_value ÷ 当日收盘派生。
# a_shares 导出为 NULL，避免保留冻结的历史口径值。
#
# SIMTRADE_CN_VALUATION_REDIS_ONLY=1 时只使用外部直供估值字段，缺口置 NULL。
# 默认关闭，保持季度财务数据兜底。
_TOTAL_SHARES_SQL = "COALESCE(v.total_shares, f.total_shares)"


def _fundamental_ttm_sql(field: str, market: str) -> str:
    return f"{field}_ttm"


def _cn_ttm_sql(field: str) -> str:
    """Gpcw income statements are cumulative within each reporting year."""
    return f"CASE WHEN month(c.date)=12 THEN c.{field} ELSE c.{field}+a.{field}-p.{field} END"


def _us_history_filter(symbol: str, date: str) -> str:
    """Keep backtest exports after unverified combined cash/share adjustments."""
    return f"""AND {date} > COALESCE((SELECT MAX(a.date) FROM exrights a
        WHERE a.symbol={symbol} AND a.allotted_ps!=0 AND a.bonus_ps!=0
        AND a.date<=(SELECT MAX(q.date) FROM stocks q WHERE q.symbol={symbol})), DATE '1900-01-01')"""


def _us_publication_date(alias: str) -> str:
    return f"coalesce(TRY_CAST({alias}.publ_date AS DATE),try_strptime({alias}.publ_date,'%Y%m%d')::DATE)"


def _stock_adjustment_ctes() -> str:
    # Cash deductions after an earlier split are in the new share unit.
    # Convert each deduction to the last traded share unit before aggregating.
    return """adj_events AS (
        SELECT wl.symbol,wl.date,
            COALESCE(ex.bonus_ps,0)-COALESCE(ex.rationed_px,0)*COALESCE(ex.rationed_ps,0) deduction,
            1+COALESCE(ex.allotted_ps,0)+COALESCE(ex.rationed_ps,0) divisor,
            EXP(COALESCE(SUM(LN(1+COALESCE(ex.allotted_ps,0)+COALESCE(ex.rationed_ps,0))) OVER (
                PARTITION BY wl.symbol,wl.date ORDER BY ex.date
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0)) prior_divisor
        FROM with_lag wl JOIN exrights ex ON ex.symbol=wl.symbol
            AND ex.date>wl.last_active_date AND ex.date<=wl.date
    ), adj AS (
        SELECT symbol,date,SUM(deduction*prior_divisor) total_deduction,
            EXP(SUM(LN(divisor))) total_divisor,COUNT(*) event_count
        FROM adj_events GROUP BY symbol,date
    )"""


def _valuation_enrich_select(market: str = "cn") -> str:
    """估值导出列清单。

    redis_only 开关独立控制导出口径：开启时只使用外部直供字段，缺口置 NULL。
    默认关闭，保留季度财务数据兜底。
    """
    redis_only = os.environ.get("SIMTRADE_CN_VALUATION_REDIS_ONLY", "0") == "1"

    def pick(value: str, fallback: str) -> str:
        return value if redis_only else f"COALESCE({value}, {fallback})"

    roe_ttm = "v.roe_ttm" if market == "us" else pick("v.roe_ttm", "f.roe_ttm")
    roa_ttm = "v.roa_ttm" if market == "us" else pick("v.roa_ttm", "f.roa_ttm")

    return f"""
    v.pe_ttm, v.pb, v.ps_ttm, v.pcf,
    {pick("v.roe", "f.roe")} AS roe, {roe_ttm} AS roe_ttm,
    {pick("v.roa", "f.roa")} AS roa, {roa_ttm} AS roa_ttm,
    {pick("v.naps", "CASE WHEN v.pb > 0 THEN ROUND(s.close / v.pb, 4) ELSE NULL END")} AS naps,
    {_TOTAL_SHARES_SQL} AS total_shares,
    {pick("v.a_floats", "v.float_value / s.close")} AS a_floats,
    NULL::DOUBLE AS a_shares,
    CASE WHEN {_TOTAL_SHARES_SQL} > 0 AND s.close IS NOT NULL
         THEN ROUND({_TOTAL_SHARES_SQL} * s.close, 2) END AS total_value,
    {pick("v.float_value", "CASE WHEN f.a_floats > 0 AND s.close IS NOT NULL "
                            "THEN ROUND(f.a_floats * s.close, 2) END")} AS float_value,
    v.turnover_rate
"""


def _fill_exer_factors(df) -> None:
    """Fill exer_forward_a/b columns on an exrights frame.

    外部提供的官方因子优先，全行非空即透传；缺列或任一行为
    NULL 时按 ps 字段自算兜底。因子是累积序列，不能按行混源，所以
    整只股票要么全官方、要么全自算。
    """
    if (
        "exer_forward_a" in df.columns
        and "exer_forward_b" in df.columns
        and df["exer_forward_a"].notna().all()
        and df["exer_forward_b"].notna().all()
    ):
        return
    import numpy as np

    n = len(df)
    allotted = df["allotted_ps"].values
    bonus = df["bonus_ps"].values
    rationed = df["rationed_ps"].values
    rationed_px = df["rationed_px"].values

    fa = np.ones(n + 1, dtype="float64")
    fb = np.zeros(n + 1, dtype="float64")
    for i in range(n - 1, -1, -1):
        m = 1.0 + allotted[i] + rationed[i]
        fa[i] = fa[i + 1] / m
        fb[i] = fa[i + 1] * (-bonus[i] + rationed[i] * rationed_px[i]) / m + fb[i + 1]

    df["exer_forward_a"] = fa[:n]
    df["exer_forward_b"] = fb[:n]


def _fill_dividend_from_bonus_ps(df) -> None:
    """Backfill cash dividend from bonus_ps when the source omits it.

    部分权威数据源只提供 bonus_ps（税前每股现金分红），不含 dividend；
    SimTradeLab 的分红缓存读 dividend，导出前用 bonus_ps 补齐。
    已有 dividend 的行保持原值（现有数据上两列完全一致）。
    """
    if "dividend" in df.columns and "bonus_ps" in df.columns:
        df["dividend"] = df["dividend"].fillna(df["bonus_ps"])


# Legacy code-pattern fallback for databases created before
# stock_metadata.security_type was populated from BaoStock query_stock_basic().
# New exports should use cn_stock_filter_sql(), which prefers BaoStock's
# official security type classification.
_CN_STOCK_FILTER = (
    "(symbol LIKE '000___.SZ' OR symbol LIKE '001___.SZ' "
    "OR symbol LIKE '002___.SZ' OR symbol LIKE '003___.SZ' "
    "OR symbol LIKE '300___.SZ' OR symbol LIKE '301___.SZ' "
    "OR symbol LIKE '302___.SZ' "
    "OR symbol LIKE '600___.SS' OR symbol LIKE '601___.SS' "
    "OR symbol LIKE '603___.SS' OR symbol LIKE '605___.SS' "
    "OR symbol LIKE '688___.SS' OR symbol LIKE '689___.SS')"
)


def cn_stock_filter_sql(symbol_expr: str = "symbol") -> str:
    """Prefer each symbol's official classification; fall back only if unknown."""
    fallback = _CN_STOCK_FILTER.replace("symbol", symbol_expr)
    return f"""(
        EXISTS (SELECT 1 FROM stock_metadata sm WHERE sm.symbol={symbol_expr}
                AND sm.security_type IN ('1','stock') AND ({symbol_expr} LIKE '%.SZ' OR {symbol_expr} LIKE '%.SS'))
        OR (NOT EXISTS (SELECT 1 FROM stock_metadata sm WHERE sm.symbol={symbol_expr}
                        AND sm.security_type IS NOT NULL AND sm.security_type!='')
            AND {fallback})
    )"""


class DuckDBWriter:
    """
    Writer for DuckDB incremental storage

    Features:
    - Automatic upsert via INSERT OR REPLACE (uses PRIMARY KEY)
    - Incremental updates: query MAX(date) to determine start_date
    - Export to PTrade Parquet format
    """

    _ALLOWED_TABLES = frozenset({
        "stocks", "valuation", "fundamentals", "exrights",
        "stock_metadata", "stock_pool", "stock_status",
        "benchmark", "trade_days", "index_constituents",
        "money_flow", "lhb", "margin_trading",
        "data_change_log", "version_info", "fundamentals_progress",
        "sampled_dates",
        "convertible_bonds",
    })

    @staticmethod
    def _check_table(table: str) -> None:
        """Validate table name to prevent SQL injection via f-string interpolation."""
        if table not in DuckDBWriter._ALLOWED_TABLES:
            raise ValueError(
                f"Unknown table '{table}'. Allowed: "
                f"{sorted(DuckDBWriter._ALLOWED_TABLES)}"
            )

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.conn = duckdb.connect(str(self.db_path))
        self._init_schema()
        self._record_metadata_versions("stock_metadata", None)
        self._record_metadata_versions("index_constituents", None)

        logger.info(f"DuckDBWriter initialized: {self.db_path}")

    def _init_schema(self) -> None:
        """Initialize database schema"""
        self.conn.execute("""CREATE TABLE IF NOT EXISTS _us_export_baselines (
            version DATE PRIMARY KEY, history VARCHAR NOT NULL, ambiguous BOOLEAN NOT NULL DEFAULT FALSE
        )""")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS stocks (
                symbol VARCHAR NOT NULL,
                date DATE NOT NULL,
                open DOUBLE,
                close DOUBLE,
                high DOUBLE,
                low DOUBLE,
                high_limit DOUBLE,
                low_limit DOUBLE,
                preclose DOUBLE,
                volume BIGINT,
                money DOUBLE,
                PRIMARY KEY (symbol, date)
            )
        """)

        # Create index for faster MAX(date) queries
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_stocks_symbol_date
            ON stocks (symbol, date DESC)
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS exrights (
                symbol VARCHAR NOT NULL,
                date DATE NOT NULL,
                allotted_ps DOUBLE DEFAULT 0,
                rationed_ps DOUBLE DEFAULT 0,
                rationed_px DOUBLE DEFAULT 0,
                bonus_ps DOUBLE DEFAULT 0,
                dividend DOUBLE,
                exer_forward_a DOUBLE,
                exer_forward_b DOUBLE,
                exer_backward_a DOUBLE,
                exer_backward_b DOUBLE,
                PRIMARY KEY (symbol, date)
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS valuation (
                symbol VARCHAR NOT NULL,
                date DATE NOT NULL,
                pe_ttm DOUBLE,
                pb DOUBLE,
                ps_ttm DOUBLE,
                pcf DOUBLE,
                roe DOUBLE,
                roe_ttm DOUBLE,
                roa DOUBLE,
                roa_ttm DOUBLE,
                naps DOUBLE,
                total_shares DOUBLE,
                a_floats DOUBLE,
                a_shares DOUBLE,
                float_value DOUBLE,
                turnover_rate DOUBLE,
                PRIMARY KEY (symbol, date)
            )
        """)
        self._migrate_valuation_columns()
        self._migrate_exrights_columns()

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS fundamentals (
                symbol VARCHAR NOT NULL,
                date DATE NOT NULL,
                publ_date VARCHAR,
                operating_revenue_grow_rate DOUBLE,
                net_profit_grow_rate DOUBLE,
                basic_eps_yoy DOUBLE,
                np_parent_company_yoy DOUBLE,
                net_profit_ratio DOUBLE,
                net_profit_ratio_ttm DOUBLE,
                gross_income_ratio DOUBLE,
                gross_income_ratio_ttm DOUBLE,
                roa DOUBLE,
                roa_ttm DOUBLE,
                roe DOUBLE,
                roe_ttm DOUBLE,
                total_asset_grow_rate DOUBLE,
                total_asset_turnover_rate DOUBLE,
                current_assets_turnover_rate DOUBLE,
                inventory_turnover_rate DOUBLE,
                accounts_receivables_turnover_rate DOUBLE,
                current_ratio DOUBLE,
                quick_ratio DOUBLE,
                debt_equity_ratio DOUBLE,
                interest_cover DOUBLE,
                roic DOUBLE,
                roa_ebit_ttm DOUBLE,
                total_shares DOUBLE,
                a_floats DOUBLE,
                PRIMARY KEY (symbol, date)
            )
        """)
        self._migrate_fundamentals_columns()


        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS stock_metadata (
                symbol VARCHAR PRIMARY KEY,
                stock_name VARCHAR,
                listed_date VARCHAR,
                de_listed_date VARCHAR,
                security_type VARCHAR,
                listing_status VARCHAR,
                blocks VARCHAR
            )
        """)
        self._migrate_stock_metadata()

        self.conn.execute("""CREATE TABLE IF NOT EXISTS convertible_bonds (
            bond_code VARCHAR NOT NULL, observed_at TIMESTAMPTZ NOT NULL,
            bond_name VARCHAR, stock_code VARCHAR, stock_name VARCHAR,
            list_date VARCHAR, de_listed_date VARCHAR, convert_date VARCHAR, maturity_date VARCHAR,
            premium_rate DOUBLE, convert_price DOUBLE, convert_value DOUBLE,
            source VARCHAR NOT NULL, source_params VARCHAR NOT NULL,
            raw_record VARCHAR NOT NULL, raw_sha256 VARCHAR NOT NULL,
            PRIMARY KEY(bond_code, observed_at)
        )""")

        self.conn.execute("CREATE SEQUENCE IF NOT EXISTS metadata_version_seq")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS metadata_versions (
                version_id BIGINT PRIMARY KEY DEFAULT nextval('metadata_version_seq'),
                kind VARCHAR NOT NULL,
                record_key VARCHAR NOT NULL,
                payload_hash VARCHAR NOT NULL,
                payload VARCHAR NOT NULL,
                observed_at TIMESTAMPTZ NOT NULL
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS benchmark (
                date DATE PRIMARY KEY,
                open DOUBLE,
                high DOUBLE,
                low DOUBLE,
                close DOUBLE,
                volume DOUBLE,
                money DOUBLE
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS trade_days (
                date DATE PRIMARY KEY
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS index_constituents (
                date VARCHAR NOT NULL,
                index_code VARCHAR NOT NULL,
                symbols VARCHAR NOT NULL,
                PRIMARY KEY (date, index_code)
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS stock_status (
                date VARCHAR NOT NULL,
                status_type VARCHAR NOT NULL,
                symbols VARCHAR NOT NULL,
                PRIMARY KEY (date, status_type)
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS stock_pool (
                symbol VARCHAR PRIMARY KEY,
                first_seen_date DATE NOT NULL,
                last_seen_date DATE NOT NULL
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS sampling_progress (
                sample_date DATE PRIMARY KEY
            )
        """)

        # Fundamentals download progress tracking (by quarter)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS fundamentals_progress (
                year INTEGER NOT NULL,
                quarter INTEGER NOT NULL,
                completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                stock_count INTEGER DEFAULT 0,
                filename VARCHAR,
                file_hash VARCHAR,
                PRIMARY KEY (year, quarter)
            )
        """)

        # Migrate existing table: add filename and file_hash columns if missing
        self._migrate_fundamentals_progress()

        self.conn.execute("""CREATE TABLE IF NOT EXISTS fundamentals_source_checks (
            year INTEGER NOT NULL, quarter INTEGER NOT NULL,
            checked_at TIMESTAMPTZ NOT NULL, source_sha256 VARCHAR NOT NULL,
            PRIMARY KEY(year, quarter)
        )""")

        # Money flow data (from EastMoney)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS money_flow (
                symbol VARCHAR NOT NULL,
                date DATE NOT NULL,
                net_main DOUBLE,
                net_super DOUBLE,
                net_large DOUBLE,
                net_medium DOUBLE,
                net_small DOUBLE,
                PRIMARY KEY (symbol, date)
            )
        """)

        # LHB (Dragon Tiger Board) data
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS lhb (
                symbol VARCHAR NOT NULL,
                date DATE NOT NULL,
                reason VARCHAR DEFAULT '',
                net_buy DOUBLE,
                buy_amount DOUBLE,
                sell_amount DOUBLE,
                PRIMARY KEY (symbol, date, reason)
            )
        """)

        # Margin trading data
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS margin_trading (
                symbol VARCHAR NOT NULL,
                date DATE NOT NULL,
                rzye DOUBLE,
                rqyl DOUBLE,
                rzrqye DOUBLE,
                PRIMARY KEY (symbol, date)
            )
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS data_change_log (
                table_name VARCHAR NOT NULL,
                symbol VARCHAR,
                date DATE,
                changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (table_name, symbol, date)
            )
        """)

        change_index = self.conn.execute("SELECT expressions FROM duckdb_indexes() WHERE index_name='idx_data_change_log_table_date'").fetchone()
        if change_index and "changed_at" in change_index[0]:
            self.conn.execute("DROP INDEX idx_data_change_log_table_date")
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_data_change_log_table_date
            ON data_change_log (table_name, date)
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS version_info (
                key VARCHAR PRIMARY KEY,
                value VARCHAR
            )
        """)

        # Initialize format info
        self.conn.execute("""
            INSERT OR IGNORE INTO version_info VALUES ('format', 'duckdb')
        """)

    def _migrate_valuation_columns(self) -> None:
        """Add daily valuation columns (a_shares, float_value) when upgrading DBs."""
        columns = self.conn.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'valuation'
        """).fetchall()
        column_names = {row[0] for row in columns}

        for column in ("a_shares", "float_value"):
            if column not in column_names:
                self.conn.execute(f"""
                    ALTER TABLE valuation ADD COLUMN {column} DOUBLE
                """)
                logger.info("Added %s column to valuation", column)

    def _migrate_exrights_columns(self) -> None:
        """Add official ex-rights factor columns when upgrading DBs.

        External synchronization may populate these columns. Otherwise the
        export falls back to computing factors from the ps columns.
        """
        columns = self.conn.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'exrights'
        """).fetchall()
        column_names = {row[0] for row in columns}

        for column in ("exer_forward_a", "exer_forward_b",
                       "exer_backward_a", "exer_backward_b"):
            if column not in column_names:
                self.conn.execute(f"""
                    ALTER TABLE exrights ADD COLUMN {column} DOUBLE
                """)
                logger.info("Added %s column to exrights", column)

    def _migrate_fundamentals_progress(self) -> None:
        """Migrate fundamentals_progress table to add filename and file_hash columns."""
        columns = self.conn.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'fundamentals_progress'
        """).fetchall()
        column_names = {row[0] for row in columns}

        if "filename" not in column_names:
            self.conn.execute("""
                ALTER TABLE fundamentals_progress ADD COLUMN filename VARCHAR
            """)
            logger.info("Added filename column to fundamentals_progress")

        if "file_hash" not in column_names:
            self.conn.execute("""
                ALTER TABLE fundamentals_progress ADD COLUMN file_hash VARCHAR
            """)
            logger.info("Added file_hash column to fundamentals_progress")

    def _migrate_fundamentals_columns(self) -> None:
        """Add expanded PTrade financial statement columns when upgrading DBs."""
        columns = self.conn.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'fundamentals'
        """).fetchall()
        column_names = {row[0] for row in columns}

        for column in _FUNDAMENTAL_EXTRA_COLUMNS:
            if column not in column_names:
                self.conn.execute(f"""
                    ALTER TABLE fundamentals ADD COLUMN {column} DOUBLE
                """)
                logger.info("Added fundamentals column %s", column)

        for column in ("roa_derived", "roa_ttm_derived", "roa_unverified", "roe_ttm_derived"):
            if column not in column_names:
                self.conn.execute(f"ALTER TABLE fundamentals ADD COLUMN {column} BOOLEAN")

    def _migrate_stock_metadata(self) -> None:
        """Migrate stock_metadata to keep official BaoStock type/status fields."""
        columns = self.conn.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'stock_metadata'
        """).fetchall()
        column_names = {row[0] for row in columns}

        if "security_type" not in column_names:
            self.conn.execute("""
                ALTER TABLE stock_metadata ADD COLUMN security_type VARCHAR
            """)
            logger.info("Added security_type column to stock_metadata")

        if "listing_status" not in column_names:
            self.conn.execute("""
                ALTER TABLE stock_metadata ADD COLUMN listing_status VARCHAR
            """)
            logger.info("Added listing_status column to stock_metadata")

    def get_sampled_dates(self) -> list:
        """Get list of dates that have already been sampled"""
        result = self.conn.execute(
            "SELECT sample_date FROM sampling_progress ORDER BY sample_date"
        ).fetchall()
        return [row[0] for row in result]

    def add_sampled_date(self, sample_date) -> None:
        """Mark a date as sampled"""
        self.conn.execute(
            "INSERT OR IGNORE INTO sampling_progress VALUES (?)", [sample_date]
        )

    def get_stock_pool(self) -> list:
        """Get all symbols in stock pool"""
        result = self.conn.execute(
            "SELECT symbol FROM stock_pool ORDER BY symbol"
        ).fetchall()
        return [row[0] for row in result]

    def update_stock_pool(self, symbols: list, sample_date) -> None:
        """Update stock pool with new symbols from a sample date"""
        for symbol in symbols:
            self.conn.execute(
                """
                INSERT INTO stock_pool (symbol, first_seen_date, last_seen_date)
                VALUES (?, ?, ?)
                ON CONFLICT (symbol) DO UPDATE SET
                    last_seen_date = CASE
                        WHEN excluded.last_seen_date > stock_pool.last_seen_date
                        THEN excluded.last_seen_date
                        ELSE stock_pool.last_seen_date
                    END,
                    first_seen_date = CASE
                        WHEN excluded.first_seen_date < stock_pool.first_seen_date
                        THEN excluded.first_seen_date
                        ELSE stock_pool.first_seen_date
                    END
            """,
                [symbol, sample_date, sample_date],
            )

    # ========================================
    # Fundamentals progress tracking
    # ========================================

    def get_existing_fundamental_dates(self, symbol: str) -> set:
        """Get set of existing quarter end dates for a symbol in fundamentals table.

        Returns:
            Set of date strings like {'2024-03-31', '2024-06-30', ...}
        """
        result = self.conn.execute(
            """
            SELECT DISTINCT date FROM fundamentals WHERE symbol = ?
        """,
            [symbol],
        ).fetchall()
        return {str(row[0]) for row in result}

    def has_fundamental(self, symbol: str, date_str: str) -> bool:
        """Check if a specific symbol+date exists in fundamentals table."""
        result = self.conn.execute(
            """
            SELECT 1 FROM fundamentals WHERE symbol = ? AND date = ?
        """,
            [symbol, date_str],
        ).fetchone()
        return result is not None

    def get_completed_fundamental_quarters(self) -> set:
        """Get set of (year, quarter) tuples that are fully downloaded."""
        result = self.conn.execute(
            "SELECT year, quarter FROM fundamentals_progress ORDER BY year, quarter"
        ).fetchall()
        return {(row[0], row[1]) for row in result}

    def get_fundamental_quarter_hash(self, year: int, quarter: int) -> Optional[str]:
        """Get stored hash value for a quarter's financial data.

        Args:
            year: Year (e.g., 2024)
            quarter: Quarter (1-4)

        Returns:
            Hash string if exists, None otherwise
        """
        result = self.conn.execute(
            """
            SELECT file_hash FROM fundamentals_progress
            WHERE year = ? AND quarter = ?
        """,
            [year, quarter],
        ).fetchone()
        return result[0] if result else None

    def delete_fundamental_quarter_data(self, year: int, quarter: int) -> int:
        """Delete all fundamentals data for a specific quarter.

        Args:
            year: Year (e.g., 2024)
            quarter: Quarter (1-4)

        Returns:
            Number of rows deleted
        """
        quarter_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
        date_str = f"{year}-{quarter_end[quarter]}"

        # Get count before delete (DuckDB doesn't have changes() function)
        count_result = self.conn.execute(
            """
            SELECT COUNT(*) FROM fundamentals WHERE date = ?
        """,
            [date_str],
        ).fetchone()
        count = count_result[0] if count_result else 0

        self.conn.execute(
            """
            DELETE FROM fundamentals WHERE date = ?
        """,
            [date_str],
        )

        # Also delete the progress record
        self.conn.execute(
            """
            DELETE FROM fundamentals_progress WHERE year = ? AND quarter = ?
        """,
            [year, quarter],
        )

        logger.info(f"Deleted {count} fundamentals rows for {year}Q{quarter}")
        return count

    def mark_fundamental_quarter_completed(
        self,
        year: int,
        quarter: int,
        stock_count: int,
        filename: str | None = None,
        file_hash: str | None = None,
    ) -> None:
        """Mark a quarter's fundamentals as fully downloaded.

        Args:
            year: Year (e.g., 2024)
            quarter: Quarter (1-4)
            stock_count: Number of stocks with data
            filename: Source filename (e.g., 'gpcw20231231.zip')
            file_hash: Hash value from TDX server for change detection
        """
        self.conn.execute(
            """
            INSERT OR REPLACE INTO fundamentals_progress
                (year, quarter, stock_count, filename, file_hash)
            VALUES (?, ?, ?, ?, ?)
        """,
            [year, quarter, stock_count, filename, file_hash],
        )

    def close(self) -> None:
        """Close database connection"""
        if self.conn:
            self.conn.close()
            self.conn = None

    def begin(self) -> None:
        """Begin a transaction for batch writes"""
        self.conn.execute("BEGIN TRANSACTION")

    def commit(self) -> None:
        """Commit current transaction"""
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        """Rollback current transaction"""
        self.conn.execute("ROLLBACK")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    @staticmethod
    def _validate_or_warn(df: pd.DataFrame, data_type: str, symbol: str) -> None:
        """Validate data before write and log a warning on failure.

        Constructs a DatetimeIndex from the already-parsed date column
        to avoid re-parsing, then delegates to validate_before_write.
        """
        date_idx = pd.DatetimeIndex(df["date"])
        if not validate_before_write(df.set_index(date_idx), data_type, symbol,
                                     strict=False):
            logger.warning(
                "%s data validation failed for %s, writing anyway",
                data_type.capitalize(), symbol,
            )

    def _record_symbol_changes(self, table_name: str, df: pd.DataFrame) -> None:
        """Record symbol/date rows touched by an upsert for delta export."""
        if df.empty or "symbol" not in df.columns or "date" not in df.columns:
            return
        changes = df[["symbol", "date"]].dropna().drop_duplicates().copy()
        if changes.empty:
            return
        changes["table_name"] = table_name
        changes["date"] = pd.to_datetime(changes["date"]).dt.date
        self.conn.register("_data_change_rows", changes)
        try:
            self.conn.execute("""
                INSERT INTO data_change_log (table_name, symbol, date, changed_at)
                SELECT table_name, symbol, date, CURRENT_TIMESTAMP FROM _data_change_rows
                ON CONFLICT (table_name, symbol, date) DO UPDATE SET changed_at = EXCLUDED.changed_at
            """)
        finally:
            self.conn.unregister("_data_change_rows")

    def _record_stock_metadata_changes(self, symbols: list[str]) -> None:
        """Record metadata-only symbol changes for delta export."""
        if not symbols:
            return
        self._record_metadata_versions("stock_metadata", symbols)
        changes = pd.DataFrame({"table_name": "stock_metadata", "symbol": sorted(set(symbols))})
        changes["date"] = pd.to_datetime("1900-01-01").date()
        self.conn.register("_metadata_change_rows", changes)
        try:
            self.conn.execute("""
                INSERT INTO data_change_log (table_name, symbol, date, changed_at)
                SELECT table_name, symbol, date, CURRENT_TIMESTAMP FROM _metadata_change_rows
                ON CONFLICT (table_name, symbol, date) DO UPDATE SET changed_at = EXCLUDED.changed_at
            """)
        finally:
            self.conn.unregister("_metadata_change_rows")

    # ========================================
    # Core write methods (with upsert)
    # ========================================

    def _upsert_symbol_rows(self, table: str, df: pd.DataFrame) -> None:
        """Update only supplied columns, preserving fields owned by other sources."""
        self._check_table(table)
        cols_str = ", ".join(df.columns)
        update_cols = [c for c in df.columns if c not in ("symbol", "date")]
        if update_cols:
            set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
            conflict_clause = f"ON CONFLICT (symbol, date) DO UPDATE SET {set_clause}"
        else:
            conflict_clause = "ON CONFLICT (symbol, date) DO NOTHING"
        self.conn.execute(f"""
            INSERT INTO {table} ({cols_str})
            SELECT {cols_str} FROM df
            {conflict_clause}
        """)
        if table == "fundamentals" and "roa" in df.columns and "roa_ttm" not in df.columns:
            self.conn.execute("""UPDATE fundamentals SET roa_ttm=NULL, roa_ttm_derived=TRUE
                WHERE symbol IN (SELECT DISTINCT symbol FROM df)
                  AND roa_ttm_derived IS DISTINCT FROM FALSE""")
        if table == "fundamentals" and "roa" in df.columns:
            self.conn.execute("""UPDATE fundamentals f SET roa_unverified=FALSE FROM df
                WHERE f.symbol=df.symbol AND f.date=df.date AND df.roa IS NOT NULL""")
        self._record_symbol_changes(table, df)

    def write_market_data(
        self, symbol: str, df: pd.DataFrame, insert_only: bool = False
    ) -> int:
        """Write market data with automatic upsert.

        ``insert_only`` skips rows whose (symbol, date) already exists and
        returns the number of rows actually inserted. TDX bulk imports use
        this so a nightly full-history scan neither rewrites every existing
        row nor floods ``data_change_log`` with unchanged symbol/date pairs.
        """
        if df.empty:
            return 0

        df = df.copy()
        df["symbol"] = symbol

        if isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index()
            if "index" in df.columns:
                df = df.rename(columns={"index": "date"})

        df["date"] = pd.to_datetime(df["date"]).dt.date
        self._validate_or_warn(df, "market", symbol)

        columns = [
            "symbol",
            "date",
            "open",
            "close",
            "high",
            "low",
            "high_limit",
            "low_limit",
            "preclose",
            "volume",
            "money",
        ]
        available = [c for c in columns if c in df.columns]
        df = df[available]

        cols_str = ", ".join(available)
        if insert_only:
            inserted = self.conn.execute(f"""
                INSERT INTO stocks ({cols_str})
                SELECT {cols_str} FROM df
                ON CONFLICT DO NOTHING
                RETURNING symbol, date
            """).fetchdf()
            if not inserted.empty:
                self._record_symbol_changes("stocks", inserted)
                record_public_daily_sources(self.conn, inserted)
            written = len(inserted)
        else:
            self.conn.execute(f"""
                INSERT OR REPLACE INTO stocks ({cols_str})
                SELECT {cols_str} FROM df
            """)
            self._record_symbol_changes("stocks", df)
            record_public_daily_sources(self.conn, df)
            written = len(df)

        logger.debug(f"Wrote {written} market rows for {symbol}")
        return written

    def insert_market_batch(self, frame: pd.DataFrame) -> int:
        """Insert validated per-session rows once, preserving existing records."""
        if frame.empty:
            return 0
        columns = ['symbol','date','open','close','high','low','preclose','volume','money']
        frame = frame[columns].copy()
        frame['date'] = pd.to_datetime(frame['date']).dt.date
        if frame.duplicated(['symbol','date']).any():
            raise ValueError('Duplicate daily package rows')
        self.conn.register('_daily_batch', frame)
        try:
            fields = ','.join(columns)
            inserted = self.conn.execute(f'INSERT INTO stocks ({fields}) SELECT {fields} FROM _daily_batch ON CONFLICT DO NOTHING RETURNING symbol,date').fetchdf()
            self._record_symbol_changes('stocks', inserted)
            record_public_daily_sources(self.conn, inserted)
            return len(inserted)
        finally:
            self.conn.unregister('_daily_batch')

    def write_valuation(self, symbol: str, df: pd.DataFrame) -> int:
        """Write valuation data with upsert"""
        if df.empty:
            return 0
        if symbol.endswith(".US") and df.attrs.get("publication_times_verified") is False:
            raise DataQualityError(f"{symbol}: Historical valuation publication dates are unverified")

        df = df.copy()
        df["symbol"] = symbol

        if isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index()
            if "index" in df.columns:
                df = df.rename(columns={"index": "date"})

        df["date"] = pd.to_datetime(df["date"]).dt.date
        self._validate_or_warn(df, "valuation", symbol)

        columns = [
            "symbol",
            "date",
            "pe_ttm",
            "pb",
            "ps_ttm",
            "pcf",
            "roe",
            "roe_ttm",
            "roa",
            "roa_ttm",
            "naps",
            "total_shares",
            "a_floats",
            "a_shares",
            "float_value",
            "turnover_rate",
        ]
        available = [c for c in columns if c in df.columns]
        df = df[available]

        # Only overwrite the columns this source provides; daily columns
        # (roe, roa, naps, total_shares, float_value) must survive rows
        # written by sources that do not carry them.
        self._upsert_symbol_rows("valuation", df)

        logger.debug(f"Wrote {len(df)} valuation rows for {symbol}")
        return len(df)

    def write_fundamentals(self, symbol: str, df: pd.DataFrame) -> int:
        """Write quarterly fundamentals with upsert"""
        if df.empty:
            return 0
        df = self._prepare_fundamentals(symbol, df)
        self._upsert_symbol_rows("fundamentals", df)
        logger.debug(f"Wrote {len(df)} fundamental rows for {symbol}")
        return len(df)

    def write_fundamentals_batch(self, frames: dict) -> int:
        """Validate each company, then upsert together by supplied column set."""
        batches = {}
        for symbol, frame in frames.items():
            if frame.empty:
                continue
            prepared = self._prepare_fundamentals(symbol, frame)
            batches.setdefault(tuple(prepared.columns), []).append(prepared)
        written = 0
        for frames in batches.values():
            batch = pd.concat(frames, ignore_index=True)
            self._upsert_symbol_rows("fundamentals", batch)
            written += len(batch)
        return written

    def _prepare_fundamentals(self, symbol: str, df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        df["symbol"] = symbol

        if isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index()
            if "index" in df.columns:
                df = df.rename(columns={"index": "date"})

        if "end_date" in df.columns and "date" not in df.columns:
            df = df.rename(columns={"end_date": "date"})

        df["date"] = pd.to_datetime(df["date"]).dt.date

        if "publ_date" in df.columns:
            publ_dt = pd.to_datetime(df["publ_date"], errors="coerce")
            df["publ_date"] = publ_dt.dt.strftime("%Y%m%d").where(
                publ_dt.notna(), None
            )
        if symbol.endswith(".US"):
            if ("publ_date" not in df or df["publ_date"].isna().any()
                    or df.attrs.get("publication_times_verified") is False):
                raise DataQualityError(f"{symbol}: US fundamentals require verified publication dates")
            if (pd.to_datetime(df["publ_date"]).dt.date < df["date"]).any():
                raise DataQualityError(f"{symbol}: Financial publication precedes its reporting period")

        columns = _FUNDAMENTAL_WRITE_COLUMNS
        available = [c for c in columns if c in df.columns]
        df = df[available]
        for field in ("roa", "roa_ttm", "roe_ttm"):
            if field in df.columns:
                df[field + "_derived"] = False

        if len(df) > 1:
            df = df.drop_duplicates()
        if len(df) > 1 and df["date"].duplicated().any():
            duplicate_rows = df[df["date"].duplicated(keep=False)]
            if "publ_date" not in df.columns or duplicate_rows["publ_date"].isna().any():
                raise DataQualityError(f"{symbol}: Conflicting quarters without announcement dates")
            if duplicate_rows.duplicated(subset=["date", "publ_date"]).any():
                raise DataQualityError(f"{symbol}: Conflicting quarters with the same announcement date")
            df = df.sort_values("publ_date").drop_duplicates(subset=["date"], keep="last")
        self._validate_or_warn(df, "fundamental", symbol)
        return df

    def write_exrights(self, symbol: str, df: pd.DataFrame) -> int:
        """Write exrights data with upsert"""
        if df.empty:
            return 0

        df = df.copy()
        df["symbol"] = symbol

        if isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index()
            if "index" in df.columns:
                df = df.rename(columns={"index": "date"})

        df["date"] = pd.to_datetime(df["date"]).dt.date

        # PTrade exrights 契约：事件局部字段必须齐全且为每股口径。
        # 缺失列补 0；dividend 是 bonus_ps 的兼容别名，缺省时回填。
        for col in ("allotted_ps", "rationed_ps", "rationed_px", "bonus_ps"):
            if col not in df.columns:
                df[col] = 0.0
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        if "dividend" not in df.columns:
            df["dividend"] = df["bonus_ps"]
        df["dividend"] = pd.to_numeric(df["dividend"], errors="coerce").fillna(
            df["bonus_ps"]
        )

        columns = [
            "symbol",
            "date",
            "allotted_ps",
            "rationed_ps",
            "rationed_px",
            "bonus_ps",
            "dividend",
        ]
        df = df[columns]

        # 官方复权列由权威数据源维护：同日期只更新事件局部列，绝不能整行替换，
        # 否则会把 exer_forward/backward 官方列冲成 NULL。
        self._upsert_symbol_rows("exrights", df)

        logger.debug(f"Wrote {len(df)} exrights rows for {symbol}")
        return len(df)

    def write_adjust_factor(self, symbol: str, data) -> int:
        """Deprecated: adjust factors removed. SimTradeLab computes from exrights."""
        return 0

    def write_benchmark(self, df: pd.DataFrame) -> int:
        """Write benchmark index data"""
        if df.empty:
            return 0

        df = df.copy()

        if isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index()
            if "index" in df.columns:
                df = df.rename(columns={"index": "date"})

        df["date"] = pd.to_datetime(df["date"]).dt.date

        columns = ["date", "open", "high", "low", "close", "volume", "money"]
        available = [c for c in columns if c in df.columns]
        df = df[available]

        cols_str = ", ".join(available)
        self.conn.execute(f"""
            INSERT OR REPLACE INTO benchmark ({cols_str})
            SELECT {cols_str} FROM df
        """)

        logger.info(f"Wrote {len(df)} benchmark rows")
        return len(df)

    def write_trade_days(self, df: pd.DataFrame) -> int:
        """Write trading calendar"""
        if df.empty:
            return 0

        df = df.copy()

        if isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index()
            if "index" in df.columns:
                df = df.rename(columns={"index": "date"})

        if "trade_date" in df.columns:
            df = df.rename(columns={"trade_date": "date"})

        df["date"] = pd.to_datetime(df["date"]).dt.date
        df = df[["date"]]

        self.conn.execute("""
            INSERT OR IGNORE INTO trade_days
            SELECT * FROM df
        """)

        logger.info(f"Wrote {len(df)} trade days")
        return len(df)

    def write_stock_metadata(self, df: pd.DataFrame) -> int:
        """Write stock metadata"""
        if df.empty:
            return 0

        df = df.copy()

        if df.index.name == "stock_code" or "stock_code" in df.columns:
            df = df.reset_index()
            if "stock_code" in df.columns:
                df = df.rename(columns={"stock_code": "symbol"})

        if "index" in df.columns and "symbol" not in df.columns:
            df = df.rename(columns={"index": "symbol"})

        if "type" in df.columns and "security_type" not in df.columns:
            df = df.rename(columns={"type": "security_type"})
        if "status" in df.columns and "listing_status" not in df.columns:
            df = df.rename(columns={"status": "listing_status"})
        if "stock_name" in df.columns:
            df["stock_name"] = df["stock_name"].astype("string").str.replace("\x00", "", regex=False).str.strip()

        columns = [
            "symbol",
            "stock_name",
            "listed_date",
            "de_listed_date",
            "security_type",
            "listing_status",
            "blocks",
        ]
        available = [c for c in columns if c in df.columns]
        df = df[available]
        symbols = df["symbol"].dropna().astype(str).tolist()
        self._record_metadata_versions("stock_metadata", symbols)

        cols_str = ", ".join(available)
        updates = ", ".join(f"{column}=EXCLUDED.{column}" for column in available if column != "symbol")
        conflict = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
        self.conn.execute(f"""
            INSERT INTO stock_metadata ({cols_str}) SELECT {cols_str} FROM df
            ON CONFLICT(symbol) {conflict}
        """)
        if "symbol" in df.columns:
            self._record_stock_metadata_changes(df["symbol"].dropna().astype(str).tolist())

        logger.info(f"Wrote {len(df)} stock metadata records")
        return len(df)

    def write_convertible_bonds(self, df: pd.DataFrame) -> int:
        """Append actual observation snapshots; never replace earlier conversion terms."""
        from simtradedata.fetchers.convertible_bonds import CB_COLUMNS

        if df.empty:
            return 0
        if not set(CB_COLUMNS) <= set(df):
            raise ValueError("Convertible bond snapshot lacks required columns")
        rows = df[CB_COLUMNS].copy()
        observed = pd.to_datetime(rows['observed_at'], errors='raise')
        if observed.dt.tz is None or observed.isna().any() or observed.nunique() != 1:
            raise ValueError("Convertible bond snapshot must have one timezone-aware observation time")
        if rows.bond_code.duplicated().any():
            raise ValueError("Convertible bond snapshot contains duplicate securities")
        self.conn.register('convertible_bond_rows', rows)
        try:
            fields = ','.join(CB_COLUMNS)
            self.conn.execute(f"""INSERT INTO convertible_bonds ({fields})
                SELECT {fields} FROM convertible_bond_rows ON CONFLICT DO NOTHING""")
        finally:
            self.conn.unregister('convertible_bond_rows')
        return len(rows)

    def write_index_constituents(
        self, date: str, index_code: str, symbols: List[str]
    ) -> None:
        """Write index constituents for a specific date"""
        symbols_json = json.dumps(symbols, ensure_ascii=False)
        key = f"{index_code}:{date}"
        self._record_metadata_versions("index_constituents", [key])

        self.conn.execute(
            """
            INSERT OR REPLACE INTO index_constituents (date, index_code, symbols)
            VALUES (?, ?, ?)
        """,
            [date, index_code, symbols_json],
        )
        self._record_metadata_versions("index_constituents", [key])

    def _record_metadata_versions(self, table: str, keys: Optional[List[str]]) -> None:
        """Retain observed metadata changes, including a later reversion."""
        if table not in {"stock_metadata", "index_constituents"}:
            raise ValueError("Unsupported metadata kind")
        key = "t.symbol" if table == "stock_metadata" else "t.index_code || ':' || t.date"
        self.conn.execute(f"""
            INSERT INTO metadata_versions(kind, record_key, payload_hash, payload, observed_at)
            SELECT ?, {key}, sha256(to_json(t)::VARCHAR), to_json(t)::VARCHAR, ?
            FROM {table} t WHERE (?::VARCHAR[] IS NULL OR {key} IN (SELECT unnest(?::VARCHAR[])))
            AND sha256(to_json(t)::VARCHAR) IS DISTINCT FROM (
                SELECT v.payload_hash FROM metadata_versions v
                WHERE v.kind=? AND v.record_key={key}
                ORDER BY v.version_id DESC LIMIT 1)
        """, [table, datetime.now(timezone.utc), keys, keys, table])

    def metadata_as_of(self, kind: str, record_key: str, observed_at: datetime) -> Optional[dict]:
        """Return only a version observed by the requested time; no backfill."""
        if kind not in {"stock_metadata", "index_constituents"}:
            raise ValueError("Unsupported metadata kind")
        if observed_at.tzinfo is None:
            raise ValueError("Observation time must include a timezone")
        row = self.conn.execute("""
            SELECT payload FROM metadata_versions
            WHERE kind=? AND record_key=? AND observed_at<=?
            ORDER BY version_id DESC LIMIT 1
        """, [kind, record_key, observed_at]).fetchone()
        return json.loads(row[0]) if row else None

    def write_stock_status(
        self, date: str, status_type: str, symbols: List[str]
    ) -> None:
        """Write stock status for a specific date"""
        symbols_json = json.dumps(symbols, ensure_ascii=False)

        self.conn.execute(
            """
            INSERT OR REPLACE INTO stock_status (date, status_type, symbols)
            VALUES (?, ?, ?)
        """,
            [date, status_type, symbols_json],
        )

    def write_money_flow(self, symbol: str, df: pd.DataFrame) -> int:
        """Write money flow data with upsert."""
        if df.empty:
            return 0
        df = df.copy()
        df["symbol"] = symbol
        df["date"] = pd.to_datetime(df["date"]).dt.date
        columns = [
            "symbol",
            "date",
            "net_main",
            "net_super",
            "net_large",
            "net_medium",
            "net_small",
        ]
        available = [c for c in columns if c in df.columns]
        df = df[available]
        cols_str = ", ".join(available)
        self.conn.execute(
            f"INSERT OR REPLACE INTO money_flow ({cols_str}) SELECT {cols_str} FROM df"
        )
        return len(df)

    def write_lhb(self, df: pd.DataFrame) -> int:
        """Write LHB data with upsert. DataFrame must include symbol column."""
        if df.empty:
            return 0
        df = df.copy()
        df["date"] = pd.to_datetime(df["date"]).dt.date
        if "reason" in df.columns:
            df["reason"] = df["reason"].fillna("")
        columns = ["symbol", "date", "reason", "net_buy", "buy_amount", "sell_amount"]
        available = [c for c in columns if c in df.columns]
        df = df[available]
        cols_str = ", ".join(available)
        self.conn.execute(
            f"INSERT OR REPLACE INTO lhb ({cols_str}) SELECT {cols_str} FROM df"
        )
        return len(df)

    def write_margin_trading(self, symbol: str, df: pd.DataFrame) -> int:
        """Write margin trading data with upsert."""
        if df.empty:
            return 0
        df = df.copy()
        df["symbol"] = symbol
        df["date"] = pd.to_datetime(df["date"]).dt.date
        columns = ["symbol", "date", "rzye", "rqyl", "rzrqye"]
        available = [c for c in columns if c in df.columns]
        df = df[available]
        cols_str = ", ".join(available)
        self.conn.execute(
            f"INSERT OR REPLACE INTO margin_trading ({cols_str}) SELECT {cols_str} FROM df"
        )
        return len(df)

    def write_global_metadata(self, meta: pd.Series) -> None:
        """Write global metadata to version_info table"""
        for key, value in meta.items():
            self.conn.execute(
                """
                INSERT OR REPLACE INTO version_info (key, value)
                VALUES (?, ?)
            """,
                [str(key), str(value)],
            )

    # ========================================
    # Incremental update helpers
    # ========================================

    def get_max_date(self, table: str, symbol: str = None) -> Optional[str]:
        """Get maximum date for incremental update"""
        self._check_table(table)
        if symbol:
            result = self.conn.execute(
                f"""
                SELECT MAX(date) FROM {table} WHERE symbol = ?
            """,
                [symbol],
            ).fetchone()
        else:
            result = self.conn.execute(f"""
                SELECT MAX(date) FROM {table}
            """).fetchone()

        if result and result[0]:
            return str(result[0])
        return None

    def get_min_date(self, table: str, symbol: str = None) -> Optional[str]:
        """Get minimum date for backfill detection"""
        self._check_table(table)
        if symbol:
            result = self.conn.execute(
                f"""
                SELECT MIN(date) FROM {table} WHERE symbol = ?
            """,
                [symbol],
            ).fetchone()
        else:
            result = self.conn.execute(f"""
                SELECT MIN(date) FROM {table}
            """).fetchone()

        if result and result[0]:
            return str(result[0])
        return None

    def get_existing_stocks(self, table: str = "stocks") -> List[str]:
        """Get list of symbols in database"""
        self._check_table(table)
        result = self.conn.execute(f"""
            SELECT DISTINCT symbol FROM {table}
        """).fetchall()
        return [r[0] for r in result]

    def get_stock_count(self) -> int:
        """Get total number of unique stocks"""
        result = self.conn.execute("""
            SELECT COUNT(DISTINCT symbol) FROM stocks
        """).fetchone()
        return result[0] if result else 0

    def get_data_status(self) -> dict:
        """Get a summary of data completeness across all tables.

        Returns:
            Dict with table names as keys and summary dicts as values.
        """
        status = {}
        for table in [
            "stocks",
            "valuation",
            "fundamentals",
            "exrights",
        ]:
            status[table] = self._get_table_summary(table)

        # Add fundamentals quarter progress
        status["fundamentals_quarters"] = len(self.get_completed_fundamental_quarters())

        # Add metadata counts
        for table in ["benchmark", "trade_days", "index_constituents", "stock_status"]:
            status[table] = self._get_table_summary_simple(table)

        return status

    def _get_table_summary(self, table: str) -> dict:
        self._check_table(table)
        """Get row count, stock count, and date range for a symbol-based table."""
        try:
            result = self.conn.execute(f"""
                SELECT
                    COUNT(*) as row_count,
                    COUNT(DISTINCT symbol) as stock_count,
                    MIN(date) as min_date,
                    MAX(date) as max_date
                FROM {table}
            """).fetchone()
            return {
                "rows": result[0],
                "stocks": result[1],
                "min_date": str(result[2]) if result[2] else None,
                "max_date": str(result[3]) if result[3] else None,
            }
        except Exception:
            return {"rows": 0, "stocks": 0, "min_date": None, "max_date": None}

    def _get_table_summary_simple(self, table: str) -> dict:
        self._check_table(table)
        """Get row count for a non-symbol table."""
        try:
            result = self.conn.execute(f"""
                SELECT COUNT(*) FROM {table}
            """).fetchone()
            return {"rows": result[0]}
        except Exception:
            return {"rows": 0}

    # ========================================
    # Derived fields
    # ========================================

    def _check_cn_fundamental_periods(self) -> None:
        """Reject historical holes before publishing a CN fundamentals package."""
        actual = {
            pd.Timestamp(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT date FROM fundamentals WHERE "
                + self._cn_stock_filter_sql()
            ).fetchall()
        }
        known = set(actual)
        for path in (self.db_path.parent / "mootdx_financial").glob("gpcw????????.zip"):
            day = pd.to_datetime(path.stem[4:], format="%Y%m%d", errors="coerce")
            if pd.notna(day) and day.is_quarter_end:
                known.add(day)
        for year, quarter in self.get_completed_fundamental_quarters():
            known.add(pd.Period(year=year, quarter=quarter, freq="Q").end_time.normalize())
        if not known:
            return
        expected = set(pd.date_range(min(known), max(known), freq="QE"))
        missing = sorted(expected - actual)
        if missing:
            dates = ", ".join(day.date().isoformat() for day in missing)
            raise DataQualityError(
                f"财务报告期缺失：{dates}；请重新导入季度财务数据后再发布"
            )

    def _restore_legacy_roa(self, symbol_filter: str, *, allow_unknown: bool = False) -> None:
        """Resolve suspicious untracked old-formula values from local source files."""
        suspects = self.conn.execute(f"""
            SELECT symbol, date, roa FROM fundamentals
            WHERE roa_derived IS NULL AND roa IS NOT NULL
              AND (net_profit IS NULL OR total_assets IS NULL)
              AND roe IS NOT NULL AND debt_equity_ratio IS NOT NULL
              AND debt_equity_ratio NOT IN (-100, -1, 0)
              AND isfinite(roa) AND isfinite(roe) AND isfinite(debt_equity_ratio)
              AND abs(roa - roe / (1 + debt_equity_ratio)) <= 1e-10 * greatest(1, abs(roa))
              AND abs(roa - roe / (1 + debt_equity_ratio / 100)) > 1e-10
              {symbol_filter}
        """).fetchall()
        if not suspects:
            return
        from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
        directory = self.db_path.parent / "mootdx_financial"
        reports, source_hashes, restored, unknown, audit = {}, {}, [], [], []
        for symbol, day, previous in suspects:
            filename = f"gpcw{day.strftime('%Y%m%d')}.zip"
            if filename not in reports:
                if not (directory / filename).is_file():
                    raise ValueError(f"旧 ROA 来源无法确认，缺少 {filename}；请重新导入季度财务数据后再导出")
                fetcher = MootdxAffairFetcher(download_dir=str(directory))
                report = fetcher._convert_to_ptrade_format(fetcher.parse_local(filename), fields=["roa"])
                if not {"code", "end_date", "roa"}.issubset(report.columns):
                    raise ValueError(f"{filename} 缺少源 ROA；请重新导入季度财务数据后再导出")
                report = report[["code", "end_date", "roa"]].copy()
                report["code"] = report["code"].astype(str).str.zfill(6)
                report["end_date"] = pd.to_datetime(report["end_date"]).dt.date
                reports[filename] = report.set_index(["code", "end_date"])["roa"]
                if allow_unknown:
                    source_hashes[filename] = hashlib.sha256((directory / filename).read_bytes()).hexdigest()
            value = reports[filename].get((symbol[:6], day))
            if isinstance(value, pd.Series) or pd.isna(value) or not math.isfinite(float(value)):
                if not allow_unknown:
                    raise ValueError(f"{symbol} {day} 缺少唯一有效的源 ROA；请重新导入季度财务数据后再导出")
                value = None
                unknown.append({"symbol": symbol, "date": day})
            else:
                value = float(value)
            restored.append({"symbol": symbol, "date": day, "roa": value})
            if allow_unknown:
                audit.append({"symbol": symbol, "date": day, "previous_roa": previous,
                              "source_file": filename,
                              "sha256": source_hashes[filename],
                              "outcome": "unknown" if value is None else "restored"})
        # Validate all source evidence before changing any stored values.
        frame = pd.DataFrame(restored)
        self.conn.register("_restored_roa", frame)
        try:
            self.conn.execute("""UPDATE fundamentals f SET roa=r.roa, roa_derived=FALSE,
                roa_unverified=(r.roa IS NULL)
                FROM _restored_roa r WHERE f.symbol=r.symbol AND f.date=r.date""")
            self.conn.execute("""UPDATE fundamentals SET roa_ttm=NULL, roa_ttm_derived=TRUE
                WHERE symbol IN (SELECT symbol FROM _restored_roa)
                  AND roa_ttm_derived IS DISTINCT FROM FALSE""")
            for row in unknown:
                # An unavailable quarter also invalidates its three following
                # rolling averages; keep independently supplied TTM values.
                self.conn.execute("""UPDATE fundamentals SET roa_ttm=NULL, roa_ttm_derived=TRUE
                    WHERE symbol=? AND date IN (SELECT date FROM fundamentals
                        WHERE symbol=? AND date>=? ORDER BY date LIMIT 4)
                      AND roa_ttm_derived IS DISTINCT FROM FALSE""",
                    [row["symbol"], row["symbol"], row["date"]])
            if audit:
                self.conn.execute("""CREATE TABLE IF NOT EXISTS _cn_roa_repair_audit (
                    symbol VARCHAR, date DATE, previous_roa DOUBLE, source_file VARCHAR,
                    sha256 VARCHAR, outcome VARCHAR, repaired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
                self.conn.register("_roa_audit", pd.DataFrame(audit))
                try:
                    self.conn.execute("""INSERT INTO _cn_roa_repair_audit
                        (symbol,date,previous_roa,source_file,sha256,outcome)
                        SELECT * FROM _roa_audit""")
                finally:
                    self.conn.unregister("_roa_audit")
            self._record_symbol_changes("fundamentals", frame)
        finally:
            self.conn.unregister("_restored_roa")

    def compute_derived_fundamentals(self, symbols: list[str] | None = None) -> None:
        """Derive CN indicators from matching statement periods, never row windows."""
        symbol_filter = ""
        if symbols:
            symbol_filter = f"AND c.symbol IN ({self._symbols_in_clause(symbols)})"
        self._restore_legacy_roa(symbol_filter.replace("c.symbol", "symbol"))
        legacy = self.conn.execute(
            "SELECT symbol,date,roe_ttm FROM fundamentals WHERE roe_ttm_derived IS NULL AND roe_ttm IS NOT NULL "
            + symbol_filter.replace("c.symbol", "symbol")
        ).fetchdf()
        if not legacy.empty:
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS _legacy_roe_ttm_audit (
                symbol VARCHAR,date DATE,roe_ttm DOUBLE,
                reason VARCHAR DEFAULT 'unclassified legacy value',PRIMARY KEY(symbol,date))"""
            )
            self.conn.register("_legacy_roe_ttm", legacy)
            try:
                self.conn.execute(
                    "INSERT OR IGNORE INTO _legacy_roe_ttm_audit(symbol,date,roe_ttm) SELECT * FROM _legacy_roe_ttm"
                )
            finally:
                self.conn.unregister("_legacy_roe_ttm")
        parent_ttm = _cn_ttm_sql("np_parent_company_owners")
        profit_ttm = _cn_ttm_sql("net_profit")
        revenue_ttm = _cn_ttm_sql("operating_revenue")
        cost_ttm = _cn_ttm_sql("operating_cost")
        ebit_ttm = _cn_ttm_sql("ebit")
        financial_balance = "coalesce(c.total_assets>0 AND c.total_current_assets=0 AND c.total_current_liability=0,FALSE)"
        expressions = {
            "operating_revenue_grow_rate": "CASE WHEN c.operating_revenue IS NOT NULL AND p.operating_revenue IS NOT NULL THEN (c.operating_revenue-p.operating_revenue)/NULLIF(abs(p.operating_revenue),0)*100 ELSE c.operating_revenue_grow_rate END",
            "net_profit_grow_rate": "CASE WHEN c.net_profit IS NOT NULL AND p.net_profit IS NOT NULL THEN (c.net_profit-p.net_profit)/NULLIF(abs(p.net_profit),0)*100 ELSE c.net_profit_grow_rate END",
            "basic_eps_yoy": "CASE WHEN c.basic_eps IS NOT NULL AND p.basic_eps IS NOT NULL THEN (c.basic_eps-p.basic_eps)/NULLIF(abs(p.basic_eps),0)*100 ELSE c.basic_eps_yoy END",
            "np_parent_company_yoy": "CASE WHEN c.np_parent_company_owners IS NOT NULL AND p.np_parent_company_owners IS NOT NULL THEN (c.np_parent_company_owners-p.np_parent_company_owners)/NULLIF(abs(p.np_parent_company_owners),0)*100 ELSE c.np_parent_company_yoy END",
            "total_asset_grow_rate": "CASE WHEN c.total_assets IS NOT NULL AND p.total_assets IS NOT NULL THEN (c.total_assets-p.total_assets)/NULLIF(abs(p.total_assets),0)*100 ELSE c.total_asset_grow_rate END",
            "roe": "CASE WHEN c.np_parent_company_owners IS NOT NULL AND coalesce(c.se_without_mi,c.total_shareholder_equity-c.minority_interests) IS NOT NULL THEN c.np_parent_company_owners/NULLIF(coalesce(c.se_without_mi,c.total_shareholder_equity-c.minority_interests),0)*100 ELSE c.roe END",
            "roa": "CASE WHEN c.net_profit IS NOT NULL AND c.total_assets IS NOT NULL THEN c.net_profit/NULLIF((c.total_assets+a.total_assets)/2,0)*100 WHEN c.roa_derived IS DISTINCT FROM TRUE THEN c.roa END",
            "total_asset_turnover_rate": "CASE WHEN c.total_operating_revenue IS NOT NULL AND c.total_assets IS NOT NULL AND a.total_assets IS NOT NULL THEN c.total_operating_revenue/NULLIF((c.total_assets+a.total_assets)/2,0) ELSE c.total_asset_turnover_rate END",
            "current_assets_turnover_rate": f"CASE WHEN NOT ({financial_balance}) THEN CASE WHEN c.total_operating_revenue IS NOT NULL AND c.total_current_assets IS NOT NULL AND a.total_current_assets IS NOT NULL THEN c.total_operating_revenue/NULLIF((c.total_current_assets+a.total_current_assets)/2,0) ELSE c.current_assets_turnover_rate END END",
            "inventory_turnover_rate": f"CASE WHEN NOT ({financial_balance}) THEN CASE WHEN c.operating_cost IS NOT NULL AND c.inventories IS NOT NULL AND a.inventories IS NOT NULL THEN c.operating_cost/NULLIF((c.inventories+a.inventories)/2,0) ELSE c.inventory_turnover_rate END END",
            "roe_ttm": f"({parent_ttm})/NULLIF(coalesce(c.se_without_mi,c.total_shareholder_equity-c.minority_interests),0)*100",
            "roa_ttm": f"({profit_ttm})/NULLIF(c.total_assets,0)*100",
            "roa_ebit_ttm": f"CASE WHEN NOT ({financial_balance}) THEN ({ebit_ttm})/NULLIF(c.total_assets,0)*100 END",
            "net_profit_ratio": "CASE WHEN c.net_profit IS NOT NULL AND c.operating_revenue IS NOT NULL THEN c.net_profit/NULLIF(c.operating_revenue,0)*100 ELSE c.net_profit_ratio END",
            "net_profit_ratio_ttm": f"({profit_ttm})/NULLIF(({revenue_ttm}),0)*100",
            "gross_income_ratio_ttm": f"CASE WHEN NOT ({financial_balance}) THEN (({revenue_ttm})-({cost_ttm}))/NULLIF(({revenue_ttm}),0)*100 END",
            "gross_income_ratio": f"CASE WHEN NOT ({financial_balance}) THEN CASE WHEN c.operating_revenue IS NOT NULL AND c.operating_cost IS NOT NULL THEN (c.operating_revenue-c.operating_cost)/NULLIF(c.operating_revenue,0)*100 ELSE c.gross_income_ratio END END",
            "current_ratio": f"CASE WHEN NOT ({financial_balance}) THEN CASE WHEN c.total_current_assets IS NOT NULL AND c.total_current_liability IS NOT NULL THEN c.total_current_assets/NULLIF(c.total_current_liability,0) ELSE c.current_ratio END END",
            "quick_ratio": f"CASE WHEN NOT ({financial_balance}) THEN CASE WHEN c.total_current_assets IS NOT NULL AND c.total_current_liability IS NOT NULL AND c.inventories IS NOT NULL THEN (c.total_current_assets-c.inventories)/NULLIF(c.total_current_liability,0) ELSE c.quick_ratio END END",
        }
        for field in ("roe_ttm", "roa_ttm"):
            expressions[field] = (
                f"CASE WHEN c.{field}_derived=FALSE AND isfinite(c.{field}) THEN c.{field} ELSE {expressions[field]} END"
            )
        projection = ",\n".join(
            f"({expr}) AS {field}" for field, expr in expressions.items()
        )
        self.conn.execute(
            f"""CREATE OR REPLACE TEMP TABLE _cn_indicators AS
            SELECT c.symbol,c.date,{projection}
            FROM fundamentals c
            LEFT JOIN fundamentals p ON p.symbol=c.symbol AND p.date=c.date-INTERVAL '1 year'
            LEFT JOIN fundamentals a ON a.symbol=c.symbol AND a.date=make_date(year(c.date)-1,12,31)
            WHERE NOT ends_with(c.symbol,'.US') {symbol_filter}"""
        )
        try:
            fields = list(expressions)
            # Reject non-finite arithmetic results, including corrupt source values.
            for field in fields:
                self.conn.execute(
                    f"UPDATE _cn_indicators SET {field}=NULL WHERE NOT isfinite({field})"
                )
            changed = " OR ".join(
                f"f.{field} IS DISTINCT FROM d.{field}" for field in fields
            )
            rows = self.conn.execute(
                f"""SELECT d.symbol,d.date FROM _cn_indicators d
                JOIN fundamentals f USING(symbol,date) WHERE {changed}"""
            ).fetchdf()
            assignments = ",".join(f"{field}=d.{field}" for field in fields)
            self.conn.execute(
                f"""UPDATE fundamentals f SET {assignments},
                roa_derived=CASE WHEN f.net_profit IS NOT NULL AND f.total_assets IS NOT NULL THEN TRUE ELSE f.roa_derived END,
                roe_ttm_derived=CASE WHEN f.roe_ttm_derived=FALSE AND isfinite(f.roe_ttm) THEN FALSE ELSE TRUE END,
                roa_ttm_derived=CASE WHEN f.roa_ttm_derived=FALSE AND isfinite(f.roa_ttm) THEN FALSE ELSE TRUE END
                FROM _cn_indicators d WHERE f.symbol=d.symbol AND f.date=d.date"""
            )
            self._record_symbol_changes("fundamentals", rows)
        finally:
            self.conn.execute("DROP TABLE _cn_indicators")

    # ========================================
    # Export to Parquet
    # ========================================

    def _validate_export_directory(self, output_path: Path) -> None:
        """Reject destinations that could remove the live DB or its source stores."""
        target, database = output_path.resolve(), self.db_path.resolve()
        if target == database or target in database.parents:
            raise ValueError("Export directory overlaps the source database")
        for name in ("etf_research", "us_facts", "mootdx_financial", "tmp_duckdb"):
            source = (self.db_path.parent / name).resolve()
            if target == source or target in source.parents or source in target.parents:
                raise ValueError("Export directory overlaps a source or temporary data store")

    def export_to_parquet(self, output_dir: str, market: str = "cn", progress_callback=None) -> None:
        """Prepare a complete package before replacing the installed export."""
        if market not in MARKETS:
            raise ValueError("Unsupported market")
        target = Path(output_dir)
        self._validate_export_directory(target)
        if target.exists() and not target.is_dir():
            raise ValueError("Export target must be a directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        with ProcessLock(str(target.parent / ("." + target.name + ".export.lock")), exit_on_contention=False), \
                tempfile.TemporaryDirectory(prefix=".market-export-", dir=target.parent) as staging:
            recover_directory(target)
            prepared = Path(staging) / "package"
            self.begin()
            try:
                history = self._us_export_history() if market == "us" else None
                coverage = self._stock_coverage(market)
                self._prepare_full_export(str(prepared), market, progress_callback)
                if market == "us" and history != self._us_export_history():
                    raise ValueError("US history scope changed during export; retry the full export")
                if coverage != self._stock_coverage(market):
                    raise ValueError("Stock coverage changed during export; retry the full export")
                with directory_publication(prepared, target):
                    if market == "us":
                        self._record_us_export_history(coverage[1], history)
                    self.commit()
            except BaseException:
                self.rollback()
                raise

    def _prepare_full_export(self, output_dir: str, market: str = "cn", progress_callback=None) -> None:
        """Export all data to PTrade Parquet format"""
        output_path = Path(output_dir)
        self._validate_export_directory(output_path)

        # Guardrail: cap DuckDB memory so oversized queries spill to disk
        # instead of exhausting the host during gap-fill materialization.
        memory_limit = os.environ.get("SIMTRADE_DUCKDB_MEMORY_LIMIT", "2.5GB")
        self.conn.execute(f"SET memory_limit='{memory_limit}'")
        temp_dir = self.db_path.parent / "tmp_duckdb"
        temp_dir.mkdir(parents=True, exist_ok=True)
        self.conn.execute(f"SET temp_directory='{temp_dir}'")

        try:
            # Compute derived fields before export
            export_fundamentals = include_fundamentals() and market not in REGIONAL_MARKETS
            if market == "cn" and export_fundamentals:
                self._check_cn_fundamental_periods()
                self.compute_derived_fundamentals()

            for subdir in ["stocks", "exrights", "fundamentals", "valuation", "metadata"]:
                if subdir == "fundamentals" and not export_fundamentals:
                    continue
                (output_path / subdir).mkdir(parents=True, exist_ok=True)

            logger.info("Exporting stocks...")
            if progress_callback:
                self._export_stocks_batch(output_path / "stocks", market=market,
                    progress_callback=lambda done, total: progress_callback('stocks', done / max(total, 1)))
            else:
                self._export_stocks_batch(output_path / "stocks", market=market)
            if progress_callback:
                progress_callback('stocks', 1)

            logger.info("Exporting exrights...")
            self._export_exrights_batch(output_path / "exrights", market=market)
            if progress_callback:
                progress_callback('exrights', 2)

            if export_fundamentals:
                logger.info("Exporting fundamentals...")
                self._export_fundamentals_batch(output_path / "fundamentals", market=market)
                if progress_callback:
                    progress_callback('fundamentals', 3)

            logger.info("Exporting valuation...")
            self._export_valuation_batch(output_path / "valuation", market=market)
            if progress_callback:
                progress_callback('valuation', 4)

            logger.info("Exporting metadata...")
            self._export_metadata(output_path / "metadata", market=market)
            if progress_callback:
                progress_callback('metadata', 5)

            self._write_manifest(output_path, market=market)
            if market == "us":
                manifest_path = output_path / "manifest.json"
                manifest = json.loads(manifest_path.read_text())
                manifest["history_id"] = self._us_history_id(self._us_export_history())
                manifest_path.write_text(json.dumps(manifest, indent=2))

            logger.info(f"Export complete: {output_path}")
        finally:
            self.conn.execute("RESET memory_limit")
            # temp_directory cannot be reset once spill files exist
            # (DuckDB raises NotImplementedException); it dies with the
            # connection anyway, so leave it.

    def export_delta(
        self, output_dir: str, base_version: str, target_version: str | None = None,
        market: str = "cn", base_history_id: str | None = None,
    ) -> None:
        if market not in MARKETS:
            raise ValueError("Unsupported market")
        target = Path(output_dir)
        self._validate_export_directory(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with ProcessLock(str(target.parent / ("." + target.name + ".export.lock")), exit_on_contention=False), \
                tempfile.TemporaryDirectory(prefix=".market-export-", dir=target.parent) as staging:
            recover_directory(target)
            prepared = Path(staging) / "package"
            self.begin()
            try:
                history = self._us_export_history() if market == "us" else None
                self._prepare_delta_export(str(prepared), base_version, target_version, market, base_history_id)
                if market == "us" and history != self._us_export_history():
                    raise ValueError("US history scope changed during delta export; retry the export")
                manifest = json.loads((prepared / "manifest.json").read_text())
                with directory_publication(prepared, target):
                    if market == "us":
                        self._record_us_export_history(manifest["target_version"], history)
                    self.commit()
            except BaseException:
                self.rollback()
                raise

    def _prepare_delta_export(
        self,
        output_dir: str,
        base_version: str,
        target_version: str | None = None,
        market: str = "cn",
        base_history_id: str | None = None,
    ) -> None:
        """Export changed rows for client-side delta merge."""
        output_path = Path(output_dir)
        self._validate_export_directory(output_path)
        target_version = target_version or self.get_max_date("stocks")
        if not target_version:
            raise ValueError("target_version is required when stocks table is empty")
        if target_version <= base_version:
            raise ValueError(
                f"target_version ({target_version}) must be newer than "
                f"base_version ({base_version})"
            )

        if market == "us":
            self._check_us_export_history(base_version, base_history_id)

        export_fundamentals = include_fundamentals() and market not in REGIONAL_MARKETS
        if market == "cn" and export_fundamentals:
            self._check_cn_fundamental_periods()
        if export_fundamentals:
            self._restore_legacy_roa("")

        if output_path.exists():
            safe_rmtree(output_path)

        output_path.mkdir(parents=True, exist_ok=True)

        # Only recompute derived fundamentals for symbols that changed,
        # avoiding a full-table window function scan for every delta export.
        fund_symbols = [r[0] for r in self.conn.execute("""
            SELECT DISTINCT symbol FROM (
                SELECT symbol
                FROM data_change_log
                WHERE table_name = 'fundamentals'
                  AND symbol IS NOT NULL AND date IS NOT NULL
                  AND date <= ?::DATE
                  AND (date > ?::DATE OR changed_at::DATE > ?::DATE)
                UNION
                SELECT DISTINCT symbol
                FROM fundamentals
                WHERE date > ?::DATE AND date <= ?::DATE
            ) changed
            ORDER BY symbol
        """, [target_version, base_version, base_version, base_version, target_version]).fetchall()] if export_fundamentals else []
        if market == "cn" and export_fundamentals:
            self.compute_derived_fundamentals(symbols=fund_symbols or None)

        tables = ["stocks", "valuation", "exrights"]
        if export_fundamentals:
            tables.insert(2, "fundamentals")
        changed_tables = []
        changed_symbols = set()
        files = []

        for table in tables:
            table_dir = output_path / table
            table_dir.mkdir(parents=True, exist_ok=True)
            rows, symbols = self._export_delta_table(
                table, table_dir, base_version, target_version, market=market,
                changed_symbols=fund_symbols if table == "fundamentals" else None,
            )
            if rows == 0:
                table_dir.rmdir()
                continue
            changed_tables.append({"table": table, "rows": rows, "symbols": len(symbols)})
            changed_symbols.update(symbols)

        metadata_dir = output_path / "metadata"
        metadata_dir.mkdir(parents=True, exist_ok=True)
        changed_symbols.update(self._changed_stock_metadata_symbols(base_version))
        changed_symbols = set(self._filter_symbols_for_market(changed_symbols, market))
        metadata_tables = self._export_delta_metadata(
            metadata_dir,
            base_version=base_version,
            target_version=target_version,
            market=market,
            changed_symbols=sorted(changed_symbols),
        )
        changed_tables.extend(metadata_tables)

        if not changed_tables:
            # Clean up empty output directory before raising
            safe_rmtree(output_path)
            raise ValueError("no changed rows for delta export")

        self._write_delta_version_file(metadata_dir, target_version, market)
        if market == "us":
            (metadata_dir / "us_history_cutoffs.json").write_text(json.dumps(self._us_export_history(), sort_keys=True))
        export_paths = list(output_path.rglob("*.parquet"))
        if market == "us":
            export_paths.append(metadata_dir / "us_history_cutoffs.json")
        for path in sorted(export_paths):
            files.append({
                "path": path.relative_to(output_path).as_posix(),
                "sha256": self._sha256_file(path),
                "size": path.stat().st_size,
            })

        self._write_delta_manifest(
            output_path,
            base_version=base_version,
            target_version=target_version,
            market=market,
            changed_tables=changed_tables,
            changed_symbols=sorted(changed_symbols),
            files=files,
        )
        if market == "us":
            manifest_path = output_path / "manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["history_id"] = self._us_history_id(self._us_export_history())
            manifest_path.write_text(json.dumps(manifest, indent=2))

    @staticmethod
    def _us_history_id(history):
        return hashlib.sha256(json.dumps(history, sort_keys=True).encode()).hexdigest()

    def _us_export_history(self):
        rows = self.conn.execute("""WITH symbols AS (
                SELECT symbol FROM stocks UNION SELECT symbol FROM exrights
            ), quotes AS (SELECT symbol,MAX(date) last_quote FROM stocks GROUP BY symbol)
            SELECT s.symbol,MAX(a.date) FROM symbols s
            LEFT JOIN quotes q ON q.symbol=s.symbol
            LEFT JOIN exrights a ON a.symbol=s.symbol AND a.date<=q.last_quote
                AND a.allotted_ps!=0 AND a.bonus_ps!=0
            GROUP BY s.symbol ORDER BY s.symbol""").fetchall()
        return {symbol: str(cutoff) if cutoff else None for symbol, cutoff in rows}

    def _record_us_export_history(self, version, history=None):
        if not version:
            return
        history = json.dumps(history if history is not None else self._us_export_history(), sort_keys=True)
        self.conn.execute("""INSERT INTO _us_export_baselines(version,history) VALUES (?::DATE,?)
            ON CONFLICT(version) DO UPDATE SET ambiguous=_us_export_baselines.ambiguous
                OR _us_export_baselines.history!=EXCLUDED.history,
                history=EXCLUDED.history""", [version, history])

    def _check_us_export_history(self, base_version, base_history_id=None):
        installed = self.conn.execute("SELECT history,ambiguous FROM _us_export_baselines WHERE version=?::DATE",
                                      [base_version]).fetchone()
        current = self._us_export_history()
        if installed:
            previous = json.loads(installed[0])
            identity_mismatch = (base_history_id != self._us_history_id(previous)
                                 if base_history_id is not None else installed[1])
            changed = identity_mismatch or any(current.get(symbol) != cutoff for symbol, cutoff in previous.items())
        else:
            changed = base_history_id is not None or any(cutoff is not None for cutoff in current.values())
        if changed:
            raise ValueError("US history scope differs from the installed baseline; a new full baseline is required before delta export")

    def _changed_stock_metadata_symbols(self, base_version: str) -> list[str]:
        return [r[0] for r in self.conn.execute("""
            SELECT DISTINCT symbol
            FROM data_change_log
            WHERE table_name = 'stock_metadata'
              AND symbol IS NOT NULL
              AND changed_at::DATE > ?::DATE
            ORDER BY symbol
        """, [base_version]).fetchall()]

    def _cn_stock_filter_sql(self, symbol_expr: str = "symbol") -> str:
        """Default Desk packages contain stocks; ETFs are on-demand extensions."""
        return f"({cn_stock_filter_sql(symbol_expr)} AND NOT regexp_full_match({symbol_expr}, '(1[56][0-9]{{4}}\\.SZ|5[0-9]{{5}}\\.SS)'))"

    def _market_security_filter_sql(self, market: str, symbol_expr: str) -> str:
        if market == "cn":
            return self._cn_stock_filter_sql(symbol_expr)
        return f"NOT EXISTS (SELECT 1 FROM stock_metadata fund WHERE fund.symbol={symbol_expr} AND lower(fund.security_type)='etf')"

    def _stock_status_symbols_sql(self, market: str) -> str:
        condition = self._market_security_filter_sql(market, 'member.symbol')
        return f"coalesce((SELECT list(member.symbol) FROM unnest(stock_status.symbols::JSON::VARCHAR[]) member(symbol) WHERE {condition}), []::VARCHAR[])"

    def _filter_symbols_for_market(self, symbols, market: str) -> list[str]:
        symbols = sorted(symbol for symbol in symbols if isinstance(symbol, str))
        if not symbols:
            return []
        candidates = pd.DataFrame({"symbol": symbols})
        self.conn.register("_symbol_filter_candidates", candidates)
        try:
            return [r[0] for r in self.conn.execute(
                f"""
                SELECT c.symbol
                FROM _symbol_filter_candidates c
                LEFT JOIN stock_metadata sm ON sm.symbol = c.symbol
                WHERE {self._market_security_filter_sql(market, 'c.symbol')}
                ORDER BY c.symbol
                """
            ).fetchall()]
        finally:
            self.conn.unregister("_symbol_filter_candidates")

    @staticmethod
    def _symbols_in_clause(symbols: list[str]) -> str:
        """Return a SQL-safe comma-separated IN clause from a symbol list."""
        escaped = [s.replace("'", "''") for s in symbols]
        return ", ".join(f"'{s}'" for s in escaped)

    @staticmethod
    def _delta_changed_cte_inner(
        table_name: str, base_version: str, target_version: str
    ) -> tuple[str, list]:
        """Return (inner_sql, params) selecting symbols changed between versions.

        The returned SQL is a ``SELECT DISTINCT symbol FROM (...)`` subquery
        suitable for embedding inside a CTE definition.  Callers append the
        returned params to their own parameter list when executing.

        Uses ``?::DATE`` positional placeholders — params are
        ``[target_version, base_version, base_version, base_version, target_version]``.
        """
        sql = f"""
            SELECT DISTINCT symbol FROM (
                SELECT symbol
                FROM data_change_log
                WHERE table_name = '{table_name}'
                  AND symbol IS NOT NULL AND date IS NOT NULL
                  AND date <= ?::DATE
                  AND (date > ?::DATE OR changed_at::DATE > ?::DATE)
                UNION
                SELECT DISTINCT symbol
                FROM {table_name}
                WHERE date > ?::DATE AND date <= ?::DATE
            ) changed"""
        params = [target_version, base_version, base_version, base_version, target_version]
        return sql, params

    def _export_delta_table(
        self,
        table: str,
        output_dir: Path,
        base_version: str,
        target_version: str,
        market: str = "cn",
        changed_symbols: list[str] | None = None,
    ) -> tuple[int, list[str]]:
        """Export one symbol-keyed table as per-symbol delta parquet files."""
        if table == "stocks":
            return self._export_delta_stocks_table(
                output_dir, base_version, target_version, market=market
            )
        if table == "fundamentals":
            return self._export_delta_fundamentals_table(
                output_dir, base_version, target_version, market=market,
                changed_symbols=changed_symbols,
            )
        if table == "valuation":
            return self._export_delta_valuation_table(
                output_dir, base_version, target_version, market=market
            )
        if table == "exrights":
            return self._export_delta_exrights_table(
                output_dir, base_version, target_version, market=market
            )
        raise ValueError(f"unsupported delta table: {table}")

    def _copy_delta_symbol_temp_table(
        self,
        table_name: str,
        temp_table: str,
        output_dir: Path,
        base_version: str,
        target_version: str,
    ) -> tuple[int, list[str]]:
        ranges_table = f"_delta_{table_name}_ranges"
        self.conn.execute(f"""
            CREATE OR REPLACE TEMP TABLE {ranges_table} AS
            SELECT symbol, MIN(date) AS min_date
            FROM (
                SELECT symbol, date
                FROM data_change_log
                WHERE (table_name = ? OR (?='valuation' AND table_name='fundamentals'))
                  AND symbol IS NOT NULL
                  AND date IS NOT NULL
                  AND date <= ?::DATE
                  AND (date > ?::DATE OR changed_at::DATE > ?::DATE)
                UNION ALL
                SELECT DISTINCT symbol, date
                FROM {temp_table}
                WHERE date > ?::DATE AND date <= ?::DATE
            ) changed
            GROUP BY symbol
        """, [
            table_name,
            table_name,
            target_version,
            base_version,
            base_version,
            base_version,
            target_version,
        ])
        symbols = [r[0] for r in self.conn.execute(f"""
            SELECT DISTINCT t.symbol
            FROM {temp_table} t
            JOIN {ranges_table} r ON r.symbol = t.symbol
            WHERE t.date >= r.min_date AND t.date <= ?::DATE
            ORDER BY t.symbol
        """, [target_version]).fetchall()]

        if not symbols:
            return 0, []

        for symbol in symbols:
            symbol_escaped = symbol.replace("'", "''")
            output_file = output_dir / f"{symbol}.parquet"
            self.conn.execute(f"""
                COPY (
                    SELECT t.* EXCLUDE (symbol)
                    FROM {temp_table} t
                    JOIN {ranges_table} r ON r.symbol = t.symbol
                    WHERE t.symbol = '{symbol_escaped}'
                      AND t.date >= r.min_date AND t.date <= ?::DATE
                    ORDER BY t.date
                ) TO '{output_file}' (FORMAT PARQUET, CODEC 'ZSTD')
            """, [target_version])

        total_rows = self.conn.execute(f"""
            SELECT COUNT(*)
            FROM {temp_table} t
            JOIN {ranges_table} r ON r.symbol = t.symbol
            WHERE t.date >= r.min_date AND t.date <= ?::DATE
        """, [target_version]).fetchone()[0]

        return total_rows, symbols

    def _export_delta_stocks_table(
        self,
        output_dir: Path,
        base_version: str,
        target_version: str,
        market: str = "cn",
    ) -> tuple[int, list[str]]:
        # Determine changed stock symbols so we only gap-fill those,
        # not all ~5000 stocks. Two sources: change_log (modified) and
        # direct stocks query (new symbols without log entries).
        cn_cond = self._market_security_filter_sql(market, 'stocks.symbol')
        changed_cte, changed_params = self._delta_changed_cte_inner(
            "stocks", base_version, target_version
        )

        # Build lifespans WHERE clause: changed symbols + optional CN filter
        lifespan_filters = ["symbol IN (SELECT symbol FROM changed_symbols)"]
        if cn_cond:
            lifespan_filters.append(cn_cond)
        lifespan_where = "WHERE " + " AND ".join(lifespan_filters)

        if market != "cn":
            high_limit_sql = "CAST(NULL AS DOUBLE) AS high_limit"
            low_limit_sql = "CAST(NULL AS DOUBLE) AS low_limit"
        else:
            high_limit_sql = """
                CASE
                    WHEN LEFT(symbol, 3) IN ('300', '301', '688', '689')
                         AND date >= '2020-08-24' THEN ROUND(preclose * 1.20, 2)
                    ELSE ROUND(preclose * 1.10, 2)
                END AS high_limit
            """
            low_limit_sql = """
                CASE
                    WHEN LEFT(symbol, 3) IN ('300', '301', '688', '689')
                         AND date >= '2020-08-24' THEN ROUND(preclose * 0.80, 2)
                    ELSE ROUND(preclose * 0.90, 2)
                END AS low_limit
            """

        if market == 'cn':
            high_value = high_limit_sql.strip().removesuffix('AS high_limit')
            low_value = low_limit_sql.strip().removesuffix('AS low_limit')
            high_limit_sql = f"CASE WHEN regexp_full_match(symbol, '{ETF_SYMBOL_PATTERN}') THEN (SELECT s.high_limit FROM stocks s WHERE s.symbol=filled.symbol AND s.date=filled.date) ELSE COALESCE((SELECT s.high_limit FROM stocks s WHERE s.symbol=filled.symbol AND s.date=filled.date), {high_value}) END AS high_limit"
            low_limit_sql = f"CASE WHEN regexp_full_match(symbol, '{ETF_SYMBOL_PATTERN}') THEN (SELECT s.low_limit FROM stocks s WHERE s.symbol=filled.symbol AND s.date=filled.date) ELSE COALESCE((SELECT s.low_limit FROM stocks s WHERE s.symbol=filled.symbol AND s.date=filled.date), {low_value}) END AS low_limit"

        history_filter = _us_history_filter("ls.symbol", "tc.date") if market == "us" else ""
        price_available = "s.symbol IS NOT NULL" if market != "cn" else f"(s.volume > 0 OR regexp_full_match(s.symbol, '{ETF_SYMBOL_PATTERN}'))"
        active_quote = "source_quote" if market != "cn" else f"(volume > 0 OR regexp_full_match(symbol, '{ETF_SYMBOL_PATTERN}')) AND source_quote"
        reference_date = f"CASE WHEN {active_quote} THEN date END"
        lag_close = (f"last_value(CASE WHEN {active_quote} THEN close END IGNORE NULLS) OVER "
                     "(PARTITION BY symbol ORDER BY date ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)"
                     if market != "cn" else "LAG(close) OVER (PARTITION BY symbol ORDER BY date)")
        reference_quote = "wl.source_quote" if market != "cn" else f"(wl.volume > 0 OR regexp_full_match(wl.symbol, '{ETF_SYMBOL_PATTERN}')) AND wl.source_quote"
        self.conn.execute(f"""
            CREATE OR REPLACE TEMP TABLE _delta_stocks_export AS
            WITH trade_cal AS (
                SELECT DISTINCT date FROM stocks
                UNION
                SELECT date FROM trade_days
            ),
            changed_symbols AS (
                {changed_cte}
            ),
            lifespans AS (
                SELECT symbol, MIN(date) AS first_date, MAX(date) AS last_date
                FROM stocks
                {lifespan_where}
                GROUP BY symbol
            ),
            joined AS (
                SELECT
                    ls.symbol,
                    tc.date,
                    CASE WHEN {price_available} THEN s.open END AS open,
                    CASE WHEN {price_available} THEN s.close END AS close,
                    CASE WHEN {price_available} THEN s.high END AS high,
                    CASE WHEN {price_available} THEN s.low END AS low,
                    CASE WHEN {price_available} THEN s.preclose END AS preclose,
                    s.close > 0 AND isfinite(s.close) AS source_quote,
                    COALESCE(s.volume, 0) AS volume,
                    CASE WHEN s.symbol IS NULL THEN 0.0 ELSE s.money END AS money
                FROM lifespans ls
                CROSS JOIN trade_cal tc
                LEFT JOIN stocks s ON s.symbol = ls.symbol AND s.date = tc.date
                WHERE tc.date >= ls.first_date AND tc.date <= ls.last_date
                  {history_filter}
                  AND (s.symbol IS NOT NULL OR EXISTS (
                      SELECT 1 FROM stock_status h WHERE h.status_type='HALT'
                      AND coalesce(TRY_CAST(h.date AS DATE),try_strptime(h.date,'%Y%m%d')::DATE)=tc.date
                      AND json_contains(TRY_CAST(h.symbols AS JSON),to_json(ls.symbol))))
            ),
            gap_filled AS (
                SELECT
                    symbol, date,
                    COALESCE(open, last_value(close IGNORE NULLS) OVER w) AS open,
                    COALESCE(close, last_value(close IGNORE NULLS) OVER w) AS close,
                    COALESCE(high, last_value(close IGNORE NULLS) OVER w) AS high,
                    COALESCE(low, last_value(close IGNORE NULLS) OVER w) AS low,
                    preclose, volume, money, source_quote
                FROM joined
                WINDOW w AS (
                    PARTITION BY symbol ORDER BY date
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                )
            ),
            with_lag AS (
                SELECT
                    symbol, date,
                    open, close, high, low,
                    {lag_close} AS lag_close,
                    last_value({reference_date} IGNORE NULLS) OVER (
                        PARTITION BY symbol ORDER BY date
                        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                    ) AS last_active_date,
                    preclose AS stored_preclose,
                    volume, money, source_quote
                FROM gap_filled
            ),
            {_stock_adjustment_ctes()},
            filled AS (
                SELECT
                    wl.symbol,
                    wl.date::TIMESTAMP_NS AS date,
                    wl.open, wl.close, wl.high, wl.low,
                    CASE
                        WHEN wl.stored_preclose > 0 AND isfinite(wl.stored_preclose) THEN wl.stored_preclose
                        WHEN adj.event_count > 0 AND wl.lag_close IS NOT NULL
                             AND {reference_quote} THEN
                            ROUND(
                                (wl.lag_close - adj.total_deduction)
                                / adj.total_divisor,
                                CASE WHEN regexp_full_match(wl.symbol, '{ETF_SYMBOL_PATTERN}') THEN 3 ELSE 2 END)
                        ELSE COALESCE(wl.lag_close, wl.stored_preclose)
                    END AS preclose,
                    wl.volume, wl.money
                FROM with_lag wl
                LEFT JOIN adj ON adj.symbol = wl.symbol AND adj.date = wl.date
            )
            SELECT
                symbol, date, open, close, high, low,
                {high_limit_sql},
                {low_limit_sql},
                preclose, volume, money
            FROM filled
        """, changed_params)
        try:
            return self._copy_delta_symbol_temp_table(
                "stocks", "_delta_stocks_export", output_dir, base_version, target_version
            )
        finally:
            self.conn.execute("DROP TABLE IF EXISTS _delta_stocks_export")

    def _export_delta_fundamentals_table(
        self,
        output_dir: Path,
        base_version: str,
        target_version: str,
        market: str = "cn",
        changed_symbols: list[str] | None = None,
    ) -> tuple[int, list[str]]:
        # When changed_symbols is provided (pre-computed by export_delta),
        # skip the data_change_log query and use the list directly.
        if changed_symbols:
            cte_sql = "SELECT unnest(?::VARCHAR[]) AS symbol"
            cte_params = [changed_symbols]
        else:
            cte_sql, cte_params = self._delta_changed_cte_inner(
                "fundamentals", base_version, target_version
            )
        cn_filter = (
            f"AND {self._cn_stock_filter_sql('fundamentals.symbol')}"
            if market == "cn" else f"AND {_us_publication_date('fundamentals')} >= fundamentals.date AND {self._market_security_filter_sql(market, 'fundamentals.symbol')}"
        )
        self.conn.execute(f"""
            CREATE OR REPLACE TEMP TABLE _delta_fundamentals_export AS
            WITH changed_symbols AS (
                {cte_sql}
            )
            SELECT
                symbol,
                date::TIMESTAMP_NS AS date, publ_date,
                operating_revenue_grow_rate, net_profit_grow_rate,
                basic_eps_yoy, np_parent_company_yoy,
                net_profit_ratio,
                {_fundamental_ttm_sql('net_profit_ratio', market)} AS net_profit_ratio_ttm,
                gross_income_ratio,
                {_fundamental_ttm_sql('gross_income_ratio', market)} AS gross_income_ratio_ttm,
                roa, roa_ttm,
                roe, roe_ttm,
                total_asset_grow_rate, total_asset_turnover_rate,
                current_assets_turnover_rate, inventory_turnover_rate,
                accounts_receivables_turnover_rate,
                current_ratio, quick_ratio, debt_equity_ratio,
                interest_cover, roic, roa_ebit_ttm,
                total_shares, a_floats,
                {_FUNDAMENTAL_EXPORT_EXTRA_SQL}
            FROM fundamentals
            WHERE symbol IN (SELECT symbol FROM changed_symbols)
            {cn_filter}
        """, cte_params)
        try:
            return self._copy_delta_symbol_temp_table(
                "fundamentals", "_delta_fundamentals_export", output_dir, base_version, target_version
            )
        finally:
            self.conn.execute("DROP TABLE IF EXISTS _delta_fundamentals_export")

    def _export_delta_valuation_table(
        self,
        output_dir: Path,
        base_version: str,
        target_version: str,
        market: str = "cn",
    ) -> tuple[int, list[str]]:
        # Only process valuation rows for symbols that actually changed.
        changed_cte, changed_params = self._delta_changed_cte_inner(
            "valuation", base_version, target_version
        )
        fund_cte, fund_params = self._delta_changed_cte_inner("fundamentals", base_version, target_version)
        changed_cte += " UNION " + fund_cte
        changed_params += fund_params
        cn_filter = f"AND {self._market_security_filter_sql(market, 'v.symbol')}"
        publication_filter = f"AND {_us_publication_date('f2')} BETWEEN f2.date AND v.date" if market == "us" else ""
        history_filter = _us_history_filter("v.symbol", "v.date") if market == "us" else ""
        quote_filter = _us_history_filter("stocks.symbol", "stocks.date") if market == "us" else ""
        self.conn.execute(f"""
            CREATE OR REPLACE TEMP TABLE _delta_valuation_export AS
            WITH changed_val_symbols AS (
                {changed_cte}
            )
            SELECT
                v.symbol,
                v.date::TIMESTAMP_NS AS date,
                {_valuation_enrich_select(market)}
            FROM valuation v
            ASOF JOIN (SELECT symbol, date, close FROM stocks WHERE TRUE {quote_filter}) s
                ON v.symbol = s.symbol AND v.date >= s.date
            LEFT JOIN LATERAL (
                SELECT total_shares, a_floats, roe, roe_ttm, roa, roa_ttm
                FROM fundamentals f2
                WHERE f2.symbol = v.symbol AND f2.date <= v.date
                {publication_filter}
                ORDER BY f2.date DESC LIMIT 1
            ) f ON TRUE
            WHERE v.symbol IN (SELECT symbol FROM changed_val_symbols)
            {cn_filter}
            {history_filter}
        """, changed_params)
        try:
            return self._copy_delta_symbol_temp_table(
                "valuation", "_delta_valuation_export", output_dir, base_version, target_version
            )
        finally:
            self.conn.execute("DROP TABLE IF EXISTS _delta_valuation_export")

    def _export_delta_exrights_table(
        self,
        output_dir: Path,
        base_version: str,
        target_version: str,
        market: str = "cn",
    ) -> tuple[int, list[str]]:

        cn_filter = f"AND {self._market_security_filter_sql(market, 'exrights.symbol')}"
        history_filter = _us_history_filter("exrights.symbol", "exrights.date") if market == "us" else ""
        symbols = [r[0] for r in self.conn.execute(f"""
            SELECT DISTINCT symbol FROM (
                SELECT symbol
                FROM data_change_log
                WHERE table_name = 'exrights'
                  AND symbol IS NOT NULL
                  AND date IS NOT NULL
                  AND date <= ?::DATE
                  AND (date > ?::DATE OR changed_at::DATE > ?::DATE)
                UNION
                SELECT symbol
                FROM exrights
                WHERE date > ?::DATE AND date <= ?::DATE {cn_filter}
            ) changed
            ORDER BY symbol
        """, [
            target_version,
            base_version,
            base_version,
            base_version,
            target_version,
        ]).fetchall()]
        if not symbols:
            return 0, []

        symbols_sql = ", ".join("'" + symbol.replace("'", "''") + "'" for symbol in symbols)
        df_all = self.conn.execute(f"""
            SELECT symbol, date::TIMESTAMP_NS AS date,
                   allotted_ps, rationed_ps, rationed_px, bonus_ps, dividend,
                   exer_forward_a, exer_forward_b, exer_backward_a, exer_backward_b
            FROM exrights
            WHERE symbol IN ({symbols_sql}) {cn_filter}
            {history_filter}
            ORDER BY symbol, date
        """).fetchdf()

        base_ts = pd.Timestamp(base_version)
        target_ts = pd.Timestamp(target_version)
        rows = 0
        written_symbols = []
        for symbol, group in df_all.groupby("symbol", sort=True):
            group = group.reset_index(drop=True)
            _fill_exer_factors(group)
            _fill_dividend_from_bonus_ps(group)
            has_delta = (
                (group["date"] > base_ts) & (group["date"] <= target_ts)
            ).any()
            if not has_delta:
                continue
            group.drop(columns=["symbol"]).to_parquet(
                str(output_dir / f"{symbol}.parquet"),
                index=False,
                compression="zstd",
            )
            rows += len(group)
            written_symbols.append(symbol)

        return rows, written_symbols

    def _export_delta_metadata(
        self,
        output_dir: Path,
        base_version: str,
        target_version: str,
        market: str,
        changed_symbols: list[str],
    ) -> list[dict]:
        """Export metadata rows needed by a delta package."""
        changed_tables = []
        if changed_symbols:
            trade_days_rows = self._copy_delta_trade_days(output_dir, base_version, target_version)
            if trade_days_rows:
                changed_tables.append({"table": "trade_days", "rows": trade_days_rows})

            benchmark_rows = self._copy_delta_benchmark(output_dir, base_version, target_version)
            if benchmark_rows:
                changed_tables.append({"table": "benchmark", "rows": benchmark_rows})

            index_rows = self._copy_delta_json_date_table(
                "index_constituents",
                output_dir / "index_constituents.parquet",
                base_version,
                target_version,
                "date, index_code, symbols::JSON::VARCHAR[] AS symbols",
            )
            if index_rows:
                changed_tables.append({"table": "index_constituents", "rows": index_rows})

            status_rows = self._copy_delta_json_date_table(
                "stock_status",
                output_dir / "stock_status.parquet",
                base_version,
                target_version,
                "strftime(coalesce(TRY_CAST(date AS DATE),try_strptime(date,'%Y%m%d')::DATE),'%Y%m%d') AS date, "
                f"status_type, {self._stock_status_symbols_sql(market)} AS symbols",
                full=True,
            )
            if status_rows:
                changed_tables.append({"table": "stock_status", "rows": status_rows})

        metadata_rows = self._copy_delta_stock_metadata(
            output_dir, changed_symbols, base_version, market
        )
        if metadata_rows:
            changed_tables.append({"table": "stock_metadata", "rows": metadata_rows})

        return changed_tables

    def _copy_delta_trade_days(
        self, output_dir: Path, base_version: str, target_version: str
    ) -> int:
        rows = self.conn.execute("""
            SELECT COUNT(*) FROM (
                SELECT DISTINCT date FROM (
                    SELECT date FROM trade_days
                    UNION
                    SELECT DISTINCT date FROM stocks
                )
                WHERE date > ?::DATE AND date <= ?::DATE
            )
        """, [base_version, target_version]).fetchone()[0]
        if rows:
            self.conn.execute(f"""
                COPY (
                    SELECT DISTINCT date FROM (
                        SELECT date FROM trade_days
                        UNION
                        SELECT DISTINCT date FROM stocks
                    )
                    WHERE date > ?::DATE AND date <= ?::DATE
                    ORDER BY date
                ) TO '{output_dir / "trade_days.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
            """, [base_version, target_version])
        return rows

    def _benchmark_export_query(self) -> str:
        symbol = BENCHMARK_CONFIG["default_index"]
        return f"""
            SELECT date, open, high, low, close, volume, money
            FROM stocks WHERE symbol = '{symbol}'
            UNION ALL
            SELECT date, open, high, low, close, volume, money
            FROM benchmark b
            WHERE NOT EXISTS (
                SELECT 1 FROM stocks s WHERE s.symbol = '{symbol}' AND s.date = b.date
            )
        """

    def _copy_delta_benchmark(
        self, output_dir: Path, base_version: str, target_version: str
    ) -> int:
        query = f"SELECT * FROM ({self._benchmark_export_query()}) WHERE date > ?::DATE AND date <= ?::DATE"
        rows = self.conn.execute(
            f"SELECT COUNT(*) FROM ({query})", [base_version, target_version]
        ).fetchone()[0]
        if rows:
            self.conn.execute(f"""
                COPY ({query} ORDER BY date)
                TO '{output_dir / "benchmark.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
            """, [base_version, target_version])
        return rows

    def _copy_delta_json_date_table(
        self,
        table: str,
        output_file: Path,
        base_version: str,
        target_version: str,
        select_columns: str,
        full: bool = False,
    ) -> int:
        # full=True 用于导出完整状态快照，让历史状态修订也能到达客户端。
        if full:
            rows = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if rows:
                self.conn.execute(f"""
                    COPY (
                        SELECT {select_columns}
                        FROM {table}
                        ORDER BY date
                    ) TO '{output_file}' (FORMAT PARQUET, CODEC 'ZSTD')
                """)
            return rows
        date_expr = "STRPTIME(date, '%Y%m%d')::DATE"
        rows = self.conn.execute(f"""
            SELECT COUNT(*) FROM {table}
            WHERE {date_expr} > ?::DATE AND {date_expr} <= ?::DATE
        """, [base_version, target_version]).fetchone()[0]
        if rows:
            self.conn.execute(f"""
                COPY (
                    SELECT {select_columns}
                    FROM {table}
                    WHERE {date_expr} > ?::DATE AND {date_expr} <= ?::DATE
                    ORDER BY date
                ) TO '{output_file}' (FORMAT PARQUET, CODEC 'ZSTD')
            """, [base_version, target_version])
        return rows

    def _copy_delta_stock_metadata(
        self,
        output_dir: Path,
        changed_symbols: list[str],
        base_version: str,
        market: str,
    ) -> int:
        metadata_symbols = self._changed_stock_metadata_symbols(base_version)
        symbols = self._filter_symbols_for_market(set(changed_symbols) | set(metadata_symbols), market)
        if not symbols:
            return 0
        symbols_sql = ", ".join("'" + symbol.replace("'", "''") + "'" for symbol in symbols)
        cn_filter = f"AND {self._cn_stock_filter_sql('stock_metadata.symbol')}" if market == "cn" else ""
        rows = self.conn.execute(f"""
            SELECT COUNT(*) FROM stock_metadata
            WHERE symbol IN ({symbols_sql}) {cn_filter}
        """).fetchone()[0]
        if rows:
            self.conn.execute(f"""
                COPY (
                    SELECT * FROM stock_metadata
                    WHERE symbol IN ({symbols_sql}) {cn_filter}
                    ORDER BY symbol
                ) TO '{output_dir / "stock_metadata.parquet"}'
                (FORMAT PARQUET, CODEC 'ZSTD')
            """)
        return rows

    def _write_delta_version_file(self, output_dir: Path, target_version: str, market: str) -> None:
        first, _, count = self._stock_coverage(market)
        version_data = pd.DataFrame([
            {
                "version": target_version,
                "num_stocks": count or 0,
                "export_date": datetime.now().strftime("%Y-%m-%d"),
                "start_date": str(first) if first else "",
            }
        ])
        version_data.to_parquet(output_dir / "version.parquet", index=False)

    def _export_exrights_batch(self, output_dir: Path, market: str = "cn") -> None:
        """Export all exrights with pre-computed forward adj factors (batch)."""
        import time
        t0 = time.time()

        market_filter = f"WHERE {self._market_security_filter_sql(market, 'e.symbol')} " + (_us_history_filter("e.symbol", "e.date") if market == "us" else "")
        df_all = self.conn.execute(f"""
            SELECT e.symbol, e.date::TIMESTAMP_NS AS date,
                   allotted_ps, rationed_ps, rationed_px, bonus_ps, dividend,
                   exer_forward_a, exer_forward_b, exer_backward_a, exer_backward_b
            FROM exrights e
            {market_filter}
            ORDER BY e.symbol, e.date
        """).fetchdf()

        if df_all.empty:
            logger.info("No exrights data to export")
            return

        count = 0
        for symbol, group in df_all.groupby("symbol"):
            df = group.drop(columns=["symbol"]).reset_index(drop=True)
            _fill_exer_factors(df)
            _fill_dividend_from_bonus_ps(df)
            df.to_parquet(str(output_dir / f"{symbol}.parquet"), index=False, compression="zstd")
            count += 1

        logger.info(f"Exported {count} exrights files in {time.time() - t0:.1f}s")

    def _export_fundamentals_batch(self, output_dir: Path, market: str = "cn") -> None:
        """Export all fundamentals with TTM ratios (batch via temp table)."""
        import time
        t0 = time.time()

        market_filter = (
            f"WHERE {self._cn_stock_filter_sql('f.symbol')}"
            if market == "cn"
            else f"WHERE {_us_publication_date('f')} >= f.date AND {self._market_security_filter_sql(market, 'f.symbol')}"
        )
        self.conn.execute(f"""
            CREATE OR REPLACE TEMP TABLE _fundamentals_export AS
            SELECT
                symbol,
                date::TIMESTAMP_NS AS date, publ_date,
                operating_revenue_grow_rate, net_profit_grow_rate,
                basic_eps_yoy, np_parent_company_yoy,
                net_profit_ratio,
                {_fundamental_ttm_sql('net_profit_ratio', market)} AS net_profit_ratio_ttm,
                gross_income_ratio,
                {_fundamental_ttm_sql('gross_income_ratio', market)} AS gross_income_ratio_ttm,
                roa, roa_ttm,
                roe, roe_ttm,
                total_asset_grow_rate, total_asset_turnover_rate,
                current_assets_turnover_rate, inventory_turnover_rate,
                accounts_receivables_turnover_rate,
                current_ratio, quick_ratio, debt_equity_ratio,
                interest_cover, roic, roa_ebit_ttm,
                total_shares, a_floats,
                {_FUNDAMENTAL_EXPORT_EXTRA_SQL}
            FROM fundamentals f
            {market_filter}
        """)

        symbols = [r[0] for r in self.conn.execute(
            "SELECT DISTINCT symbol FROM _fundamentals_export ORDER BY symbol"
        ).fetchall()]

        for symbol in symbols:
            se = symbol.replace("'", "''")
            self.conn.execute(f"""
                COPY (
                    SELECT * EXCLUDE (symbol) FROM _fundamentals_export
                    WHERE symbol = '{se}' ORDER BY date
                ) TO '{output_dir / f"{symbol}.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
            """)

        self.conn.execute("DROP TABLE IF EXISTS _fundamentals_export")
        logger.info(f"Exported {len(symbols)} fundamentals files in {time.time() - t0:.1f}s")

    def _export_valuation_batch(self, output_dir: Path, market: str = "cn") -> None:
        """Export valuation data enriched with fundamentals."""
        import time
        t0 = time.time()

        market_filter = f"WHERE {self._market_security_filter_sql(market, 'v.symbol')}"

        symbols = [r[0] for r in self.conn.execute(
            f"SELECT DISTINCT v.symbol FROM valuation v {market_filter} ORDER BY v.symbol"
        ).fetchall()]

        chunk_size = 200
        publication_filter = f"AND {_us_publication_date('f2')} BETWEEN f2.date AND v.date" if market == "us" else ""
        history_filter = _us_history_filter("v.symbol", "v.date") if market == "us" else ""
        quote_filter = _us_history_filter("stocks.symbol", "stocks.date") if market == "us" else ""
        exported_count = 0
        for offset in range(0, len(symbols), chunk_size):
            chunk = symbols[offset:offset + chunk_size]
            escaped_symbols = [symbol.replace("'", "''") for symbol in chunk]
            symbol_list = ", ".join(f"'{symbol}'" for symbol in escaped_symbols)
            self.conn.execute(f"""
                CREATE OR REPLACE TEMP TABLE _valuation_export_chunk AS
                SELECT
                    v.symbol,
                    v.date::TIMESTAMP_NS AS date,
                    {_valuation_enrich_select(market)}
                FROM valuation v
                ASOF JOIN (SELECT symbol, date, close FROM stocks WHERE symbol IN ({symbol_list}) {quote_filter}) s
                    ON v.symbol = s.symbol AND v.date >= s.date
                LEFT JOIN LATERAL (
                    SELECT total_shares, a_floats, roe, roe_ttm, roa, roa_ttm
                    FROM fundamentals f2
                    WHERE f2.symbol = v.symbol AND f2.date <= v.date
                    {publication_filter}
                    ORDER BY f2.date DESC LIMIT 1
                ) f ON TRUE
                WHERE v.symbol IN ({symbol_list})
                {history_filter}
            """)

            export_symbols = [r[0] for r in self.conn.execute(
                "SELECT DISTINCT symbol FROM _valuation_export_chunk ORDER BY symbol"
            ).fetchall()]
            exported_count += len(export_symbols)

            for symbol in export_symbols:
                se = symbol.replace("'", "''")
                self.conn.execute(f"""
                    COPY (
                        SELECT * EXCLUDE (symbol) FROM _valuation_export_chunk
                        WHERE symbol = '{se}' ORDER BY date
                    ) TO '{output_dir / f"{symbol}.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
                """)

        self.conn.execute("DROP TABLE IF EXISTS _valuation_export_chunk")
        logger.info(f"Exported {exported_count} valuation files in {time.time() - t0:.1f}s")

    def _export_stocks_batch(self, output_dir: Path, market: str = "cn", progress_callback=None) -> None:
        """Export all stocks with gap-filling and price limits (batch optimized).

        Gap-fill is materialized in symbol batches to bound peak memory
        instead of materializing all symbols at once.
        """
        import time
        t0 = time.time()

        market_filter = f"WHERE {self._market_security_filter_sql(market, 's0.symbol')}"
        symbols = [r[0] for r in self.conn.execute(
            f"SELECT DISTINCT s0.symbol FROM stocks s0 "
            f"{market_filter} ORDER BY s0.symbol"
        ).fetchall()]

        # Shared trade calendar, materialized once (~5200 rows)
        self.conn.execute("""
            CREATE OR REPLACE TEMP TABLE _trade_cal AS
            SELECT date FROM stocks
            UNION
            SELECT date FROM trade_days
        """)

        batch_size = 250
        history_filter = _us_history_filter("ls.symbol", "tc.date") if market == "us" else ""
        price_available = "s.symbol IS NOT NULL" if market != "cn" else f"(s.volume > 0 OR regexp_full_match(s.symbol, '{ETF_SYMBOL_PATTERN}'))"
        active_quote = "source_quote" if market != "cn" else f"(volume > 0 OR regexp_full_match(symbol, '{ETF_SYMBOL_PATTERN}')) AND source_quote"
        reference_date = f"CASE WHEN {active_quote} THEN date END"
        lag_close = (f"last_value(CASE WHEN {active_quote} THEN close END IGNORE NULLS) OVER "
                     "(PARTITION BY symbol ORDER BY date ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)"
                     if market != "cn" else "LAG(close) OVER (PARTITION BY symbol ORDER BY date)")
        reference_quote = "wl.source_quote" if market != "cn" else f"(wl.volume > 0 OR regexp_full_match(wl.symbol, '{ETF_SYMBOL_PATTERN}')) AND wl.source_quote"
        total_batches = (len(symbols) + batch_size - 1) // batch_size
        for offset in range(0, len(symbols), batch_size):
            batch = symbols[offset:offset + batch_size]
            symbol_list = self._symbols_in_clause(batch)

            logger.info(
                f"  Gap-filling batch {offset // batch_size + 1}/{total_batches} "
                f"({len(batch)} symbols)..."
            )
            self.conn.execute(f"""
                CREATE OR REPLACE TEMP TABLE _stocks_filled AS
                WITH lifespans AS (
                    SELECT s0.symbol, MIN(s0.date) AS first_date, MAX(s0.date) AS last_date
                    FROM stocks s0
                    WHERE s0.symbol IN ({symbol_list})
                    GROUP BY s0.symbol
                ),
                joined AS (
                    SELECT
                        ls.symbol,
                        tc.date,
                        -- CN suspended quotes may contain mootdx adjusted prices.
                        -- US zero-volume source quotes still carry valid prices.
                        CASE WHEN {price_available} THEN s.open END AS open,
                        CASE WHEN {price_available} THEN s.close END AS close,
                        CASE WHEN {price_available} THEN s.high END AS high,
                        CASE WHEN {price_available} THEN s.low END AS low,
                        CASE WHEN {price_available} THEN s.preclose END AS preclose,
                        s.close > 0 AND isfinite(s.close) AS source_quote,
                        COALESCE(s.volume, 0) AS volume,
                        CASE WHEN s.symbol IS NULL THEN 0.0 ELSE s.money END AS money
                    FROM lifespans ls
                    CROSS JOIN _trade_cal tc
                    LEFT JOIN stocks s ON s.symbol = ls.symbol AND s.date = tc.date
                    WHERE tc.date >= ls.first_date AND tc.date <= ls.last_date
                      {history_filter}
                      AND (s.symbol IS NOT NULL OR EXISTS (
                          SELECT 1 FROM stock_status h WHERE h.status_type='HALT'
                          AND coalesce(TRY_CAST(h.date AS DATE),try_strptime(h.date,'%Y%m%d')::DATE)=tc.date
                          AND json_contains(TRY_CAST(h.symbols AS JSON),to_json(ls.symbol))))
                ),
                gap_filled AS (
                    SELECT
                        symbol, date,
                        COALESCE(open, last_value(close IGNORE NULLS) OVER w) AS open,
                        COALESCE(close, last_value(close IGNORE NULLS) OVER w) AS close,
                        COALESCE(high, last_value(close IGNORE NULLS) OVER w) AS high,
                        COALESCE(low, last_value(close IGNORE NULLS) OVER w) AS low,
                        preclose, volume, money, source_quote
                    FROM joined
                    WINDOW w AS (PARTITION BY symbol ORDER BY date ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
                ),
                with_lag AS (
                    SELECT
                        symbol, date,
                        open, close, high, low,
                        {lag_close} AS lag_close,
                        -- CN uses the last active date across suspensions;
                        -- US uses the last retained source quote, including zero volume.
                        last_value({reference_date} IGNORE NULLS) OVER (
                            PARTITION BY symbol ORDER BY date
                            ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                        ) AS last_active_date,
                        preclose AS stored_preclose,
                        volume, money, source_quote
                    FROM gap_filled
                ),
                {_stock_adjustment_ctes()}
                SELECT
                    wl.symbol,
                    wl.date::TIMESTAMP_NS AS date,
                    wl.open, wl.close, wl.high, wl.low,
                    CASE
                        WHEN wl.stored_preclose > 0 AND isfinite(wl.stored_preclose) THEN wl.stored_preclose
                        WHEN adj.event_count > 0 AND wl.lag_close IS NOT NULL
                             AND {reference_quote} THEN
                            ROUND(
                                (wl.lag_close - adj.total_deduction)
                                / adj.total_divisor,
                                CASE WHEN regexp_full_match(wl.symbol, '{ETF_SYMBOL_PATTERN}') THEN 3 ELSE 2 END)
                        ELSE COALESCE(wl.lag_close, wl.stored_preclose)
                    END AS preclose,
                    wl.volume, wl.money
                FROM with_lag wl
                LEFT JOIN adj ON adj.symbol = wl.symbol AND adj.date = wl.date
            """)
            # Write per-symbol parquet files with price limits
            if market != "cn":
                for symbol in batch:
                    se = symbol.replace("'", "''")
                    self.conn.execute(f"""
                        COPY (
                            SELECT date, open, close, high, low,
                                NULL AS high_limit, NULL AS low_limit,
                                preclose, volume, money
                            FROM _stocks_filled WHERE symbol = '{se}' ORDER BY date
                        ) TO '{output_dir / f"{symbol}.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
                    """)
            else:
                for symbol in batch:
                    se = symbol.replace("'", "''")
                    output_file = output_dir / f"{symbol}.parquet"
                    code_prefix = symbol[:3]
                    is_chinext_star = code_prefix in ("300", "301", "688", "689")

                    if is_exchange_etf(symbol):
                        limit_sql = "raw.high_limit, raw.low_limit,"
                    elif is_chinext_star:
                        limit_sql = """
                            COALESCE(raw.high_limit, CASE WHEN f.date >= '2020-08-24' THEN ROUND(f.preclose * 1.20, 2)
                                 ELSE ROUND(f.preclose * 1.10, 2) END) AS high_limit,
                            COALESCE(raw.low_limit, CASE WHEN f.date >= '2020-08-24' THEN ROUND(f.preclose * 0.80, 2)
                                 ELSE ROUND(f.preclose * 0.90, 2) END) AS low_limit,
                        """
                    else:
                        limit_sql = """
                            COALESCE(raw.high_limit, ROUND(f.preclose * 1.10, 2)) AS high_limit,
                            COALESCE(raw.low_limit, ROUND(f.preclose * 0.90, 2)) AS low_limit,
                        """

                    self.conn.execute(f"""
                        COPY (
                            SELECT f.date, f.open, f.close, f.high, f.low,
                                {limit_sql}
                                f.preclose, f.volume, f.money
                            FROM _stocks_filled f LEFT JOIN stocks raw USING(symbol,date)
                            WHERE f.symbol = '{se}' ORDER BY f.date
                        ) TO '{output_file}' (FORMAT PARQUET, CODEC 'ZSTD')
                    """)

            self.conn.execute("DROP TABLE IF EXISTS _stocks_filled")
            if progress_callback:
                progress_callback(offset + len(batch), len(symbols))

        self.conn.execute("DROP TABLE IF EXISTS _trade_cal")
        logger.info(f"Exported {len(symbols)} stocks files in {time.time() - t0:.1f}s")

    def _ensure_stock_metadata_from_pool(self) -> None:
        """Ensure local symbol rows exist without inventing lifecycle facts."""
        self.conn.execute("""
            INSERT INTO stock_metadata(symbol)
            SELECT symbol FROM stock_pool
            UNION SELECT DISTINCT symbol FROM stocks
            ON CONFLICT(symbol) DO NOTHING
        """)
        self._record_metadata_versions("stock_metadata", None)

    def _stock_coverage(self, market: str):
        if market == "cn":
            # Classification depends on the symbol, not each historical bar.
            return self.conn.execute(f"""SELECT MIN(first_date),MAX(last_date),COUNT(*)
                FROM (SELECT symbol,MIN(date) AS first_date,MAX(date) AS last_date
                      FROM stocks GROUP BY symbol) s0
                WHERE {self._cn_stock_filter_sql('s0.symbol')}""").fetchone()
        predicate = f"WHERE {self._market_security_filter_sql(market, 's0.symbol')}"
        if market == "us":
            predicate += " " + _us_history_filter("s0.symbol", "s0.date")
        return self.conn.execute(f"""SELECT MIN(s0.date),MAX(s0.date),COUNT(DISTINCT s0.symbol)
            FROM stocks s0 {predicate}""").fetchone()

    def _export_metadata(self, output_dir: Path, market: str = "cn") -> None:
        """Export metadata tables using DuckDB COPY"""

        financial_sources = self.db_path.parent / "us_financial_sources.json"
        if market == "us":
            try:
                raw = None
                durable = self.conn.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_name='_us_repair_runs'").fetchone()[0]
                if durable:
                    stored = self.conn.execute("SELECT report FROM _us_repair_runs ORDER BY committed_at DESC,rowid DESC LIMIT 1").fetchone()
                    if stored:
                        raw = stored[0].encode()
                if raw is None and financial_sources.exists():
                    raw = financial_sources.read_bytes()
                if raw is not None:
                    report = json.loads(raw)
                    if Path(report["database"]).resolve() == self.db_path.resolve():
                        (output_dir / "us_financial_sources.json").write_bytes(raw)
                    else:
                        logger.warning("Skipping US financial provenance for a different database")
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("Skipping invalid US financial provenance")
        if market == "us":
            (output_dir / "us_history_cutoffs.json").write_text(json.dumps(self._us_export_history(), sort_keys=True))

        # Before exporting stock_metadata, ensure it's populated from stock_pool
        # This ensures all A-shares are included, not just those with downloaded data
        self._ensure_stock_metadata_from_pool()

        # stock_metadata.parquet
        metadata_filter = self._market_security_filter_sql(market, 'm.symbol')
        count = self.conn.execute(f"SELECT COUNT(*) FROM stock_metadata m WHERE {metadata_filter}").fetchone()[0]
        if count > 0:
            self.conn.execute(f"""
                COPY (SELECT * FROM stock_metadata m WHERE {metadata_filter}) TO '{output_dir / "stock_metadata.parquet"}'
                (FORMAT PARQUET, CODEC 'ZSTD')
            """)

        if self.conn.execute("SELECT COUNT(*) FROM metadata_versions").fetchone()[0]:
            self.conn.execute(f"""
                COPY (SELECT * FROM metadata_versions WHERE kind!='stock_metadata' OR record_key IN
                    (SELECT m.symbol FROM stock_metadata m WHERE {metadata_filter}) ORDER BY version_id)
                TO '{output_dir / "metadata_versions.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
            """)

        if market == "cn" and self.conn.execute("SELECT COUNT(*) FROM convertible_bonds").fetchone()[0]:
            self.conn.execute(f"""COPY (SELECT * FROM convertible_bonds ORDER BY observed_at,bond_code)
                TO '{output_dir / "convertible_bonds.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')""")

        # Merge local histories, preferring stock-table bars for overlapping dates.
        benchmark_query = self._benchmark_export_query()
        count, min_date = self.conn.execute(
            f"SELECT COUNT(*), MIN(date)::VARCHAR FROM ({benchmark_query})"
        ).fetchone()
        if count:
            self.conn.execute(f"""
                COPY ({benchmark_query} ORDER BY date)
                TO '{output_dir / "benchmark.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
            """)
        if market == "cn":
            if not count:
                raise ValueError("benchmark export missing for CN market")
            if not benchmark_history_ok(min_date):
                raise ValueError(
                    f"benchmark export truncated: earliest date {min_date}, "
                    f"required <= {BENCHMARK_HISTORY_FLOOR}"
                )

        # trade_days.parquet — merge DB trade_days with dates from stocks table
        # The trade_days table may only have recent dates (from mootdx),
        # but stocks table has full history back to 1991.
        self.conn.execute(f"""
            COPY (
                SELECT DISTINCT date FROM (
                    SELECT date FROM trade_days
                    UNION
                    SELECT DISTINCT date FROM stocks
                ) ORDER BY date
            ) TO '{output_dir / "trade_days.parquet"}' (FORMAT PARQUET, CODEC 'ZSTD')
        """)

        # index_constituents.parquet
        count = self.conn.execute("SELECT COUNT(*) FROM index_constituents").fetchone()[
            0
        ]
        if count > 0:
            self.conn.execute(f"""
                COPY (
                    SELECT date, index_code, symbols::JSON::VARCHAR[] AS symbols
                    FROM index_constituents
                ) TO '{output_dir / "index_constituents.parquet"}'
                (FORMAT PARQUET, CODEC 'ZSTD')
            """)

        # Export only stored status facts; absent rows and zero volume do not prove HALT.
        count = self.conn.execute("SELECT COUNT(*) FROM stock_status").fetchone()[0]
        if count > 0:
            self.conn.execute(f"""
                COPY (
                    SELECT strftime(coalesce(TRY_CAST(date AS DATE),try_strptime(date,'%Y%m%d')::DATE),'%Y%m%d') AS date,
                           status_type, {self._stock_status_symbols_sql(market)} AS symbols
                    FROM stock_status
                ) TO '{output_dir / "stock_status.parquet"}'
                (FORMAT PARQUET, CODEC 'ZSTD')
            """)

        # version.parquet
        first, last, count = self._stock_coverage(market)

        version_data = pd.DataFrame(
            [
                {
                    "version": str(last) if last else "",
                    "num_stocks": count or 0,
                    "export_date": datetime.now().strftime("%Y-%m-%d"),
                    "start_date": str(first) if first else "",
                }
            ]
        )
        version_data.to_parquet(output_dir / "version.parquet", index=False)


    def _write_manifest(self, output_dir: Path, market: str = "cn") -> None:
        """Write manifest.json"""
        result = self._stock_coverage(market)

        start_date = str(result[0]) if result[0] else ""
        end_date = str(result[1]) if result[1] else ""
        stock_count = result[2] or 0

        manifest = {
            "package_format": "simtrade-data-market-v1",
            "mode": "full",
            "version": end_date,
            "market": market.upper(),
            "data_category": "ptrade" if market == "cn" else "extension",
            "asset_scope": "stocks",
            "extensions_included": False,
            "date_range": {
                "start": start_date,
                "end": end_date,
            },
            "description": f"SimTradeData export ({stock_count} stocks)",
            "export_date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if not include_fundamentals() or market in REGIONAL_MARKETS:
            manifest["datasets"] = ["stocks", "valuation", "exrights", "metadata"]
        if market == "cn":
            manifest["historical_evidence"] = {
                "fundamentals_point_in_time_verified": False,
                "complete_universe_verified": False,
                "metadata_version_time": "observed_at",
            }

        if market in REGIONAL_MARKETS:
            manifest.update({key: MARKETS[market][key] for key in ("currency", "timezone", "benchmark")})
        with open(output_dir / "manifest.json", "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _write_delta_manifest(
        self,
        output_dir: Path,
        base_version: str,
        target_version: str,
        market: str,
        changed_tables: list[dict],
        changed_symbols: list[str],
        files: list[dict],
    ) -> None:
        manifest = {
            "package_format": "simtradedata_delta_v1",
            "schema_version": 1,
            "market": market.upper(),
            "mode": "delta",
            "data_category": "ptrade" if market == "cn" else "extension",
            "asset_scope": "stocks",
            "extensions_included": False,
            "base_version": base_version,
            "target_version": target_version,
            "version": target_version,
            "date_range": {"start_exclusive": base_version, "end": target_version},
            "changed_tables": changed_tables,
            "changed_symbols": changed_symbols,
            "files": files,
            "export_date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if market in REGIONAL_MARKETS:
            manifest.update({key: MARKETS[market][key] for key in ("currency", "timezone", "benchmark")})
        with open(output_dir / "manifest.json", "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
