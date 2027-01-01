# -*- coding: utf-8 -*-
"""
Unified data download entry point for SimTradeData

This script orchestrates downloads from multiple data sources:
- Phase 0 (default): TDX bulk import - fast OHLCV from local TDX .day files
- Phase 1: Mootdx - XDXR and batch financials; BaoStock calendar and benchmark
- Phase 2: BaoStock - Valuation (PE/PB/PS/PCF/turnover), ST/HALT status, index constituents

Each source only downloads data it's best suited for, avoiding redundancy.
"""

import argparse
import sys
from pathlib import Path

from simtradedata.writers.duckdb_writer import DEFAULT_DB_PATH, DuckDBWriter
from simtradedata.update_validation import require_updates, UpdateValidationError

# Add scripts directory to path for importing sibling scripts
_scripts_dir = str(Path(__file__).parent)
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)


def print_data_status(db_path: str = DEFAULT_DB_PATH) -> None:
    """Print data completeness status for all tables."""
    db_file = Path(db_path)
    if not db_file.exists():
        print(f"Database not found: {db_path}")
        return

    writer = DuckDBWriter(db_path=db_path)
    try:
        status = writer.get_data_status()

        print("=" * 70)
        print("SimTradeData Status Report")
        print("=" * 70)

        # Per-symbol tables
        print("\n[Per-Symbol Tables]")
        for table in ["stocks", "valuation", "fundamentals", "exrights"]:
            info = status.get(table, {})
            rows = info.get("rows", 0)
            stocks = info.get("stocks", 0)
            min_date = info.get("min_date", "N/A")
            max_date = info.get("max_date", "N/A")
            print(f"  {table:18s}: {rows:>10,} rows, {stocks:>5} stocks, {min_date} ~ {max_date}")

        # Fundamentals quarters
        quarters = status.get("fundamentals_quarters", 0)
        print(f"\n  Completed fundamentals quarters: {quarters}")

        # Metadata tables
        print("\n[Metadata Tables]")
        for table in ["benchmark", "trade_days", "index_constituents", "stock_status"]:
            info = status.get(table, {})
            rows = info.get("rows", 0)
            print(f"  {table:18s}: {rows:>10,} rows")

        # Database size
        print("\n[Database]")
        db_size = db_file.stat().st_size / (1024 * 1024)
        print(f"  Path: {db_path}")
        print(f"  Size: {db_size:.1f} MB")

        print("=" * 70)
    finally:
        writer.close()


def run_tdx_import(source_path: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    """Run Phase 0: TDX bulk OHLCV import from local .day files.

    Args:
        source_path: Path to ZIP file or extracted directory.
        db_path: Path to DuckDB database.

    Returns:
        True if import succeeded.
    """
    print("\n" + "=" * 70)
    print("Phase 0: TDX Bulk OHLCV Import")
    print("  - Import daily OHLCV from TDX .day files (fast, local)")
    print(f"  - Source: {source_path}")
    print("=" * 70)

    try:
        from import_tdx_day import TdxDayImporter

        path = Path(source_path)
        if not path.exists():
            print(f"Error: TDX source not found: {source_path}")
            return False

        importer = TdxDayImporter(db_path=db_path, stocks_only=True)
        try:
            stats = importer.import_from_source(path)

            print()
            print(f"  Files processed: {stats['files_processed']}")
            print(f"  Files skipped:   {stats['files_skipped']}")
            print(f"  Records imported: {stats['records_imported']}")
            if stats["records_backfilled"] > 0:
                print(f"    Backfilled (historical): {stats['records_backfilled']}")
            return True
        finally:
            importer.close()

    except Exception as e:
        print(f"Error in TDX import: {e}")
        return False


def run_tdx_download_and_import(db_path: str = DEFAULT_DB_PATH) -> bool:
    """Download hsjday.zip from TDX website and import.

    Returns:
        True if download and import succeeded.
    """
    print("\n" + "=" * 70)
    print("Phase 0: TDX Download & Import")
    print("  - Download hsjday.zip from data.tdx.com.cn")
    print("  - Import daily OHLCV from TDX .day files")
    print("=" * 70)

    try:
        from download_tdx_day import (
            DOWNLOAD_DIR,
            DOWNLOAD_URL,
            download_file,
            get_remote_file_info,
            needs_update,
        )
        from import_tdx_day import TdxDayImporter

        zip_path = DOWNLOAD_DIR / "hsjday.zip"

        print("\nChecking remote file...")
        remote_info = get_remote_file_info(DOWNLOAD_URL)
        if remote_info.get("size"):
            print(f"  Remote size: {remote_info['size'] / 1024 / 1024:.1f} MB")

        if needs_update(zip_path, remote_info):
            print("\nDownloading hsjday.zip...")
            if not download_file(DOWNLOAD_URL, zip_path):
                return False
            print(f"Downloaded to: {zip_path}")
        else:
            print("Local file is up to date, skipping download.")

        # Import
        print("\nImporting data...")
        importer = TdxDayImporter(db_path=db_path, stocks_only=True)
        try:
            stats = importer.import_from_source(zip_path)
            print(f"  Files processed: {stats['files_processed']}")
            print(f"  Records imported: {stats['records_imported']}")

            # Benchmark indices (skipped by the stock importer). Missing
            # index files only warn: stock data is already imported and the
            # benchmark history floor has its own integrity gate.
            from import_tdx_day import import_benchmark_indices
            try:
                imported = import_benchmark_indices(zip_path, importer)
                print(f"  Benchmark indices imported: {sorted(imported)}")
            except ValueError as e:
                print(f"  WARNING: benchmark index import skipped: {e}")
            return True
        finally:
            importer.close()

    except Exception as e:
        print(f"Error in TDX download & import: {e}")
        return False


def run_calendar_sync(db_path: str = DEFAULT_DB_PATH) -> bool:
    """Refresh the complete calendar independently of the OHLCV cursor."""
    import duckdb
    import pandas as pd
    from simtradedata.config.field_mappings import CN_HISTORY_START
    from simtradedata.etf_research import default_end_date
    from simtradedata.web.completeness import calendar_covers
    from simtradedata.web.operations import update_calendar

    database = Path(db_path)
    start, last = CN_HISTORY_START or "2013-01-01", None
    end = default_end_date().strftime("%Y-%m-%d")
    try:
        if database.exists():
            with duckdb.connect(str(database), read_only=True) as conn:
                tables = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
                if "stocks" in tables:
                    first = conn.execute("SELECT MIN(date) FROM stocks").fetchone()[0]
                    if first:
                        start = min(start, str(first))
                if "exchange_calendar" in tables:
                    first, last = conn.execute("SELECT MIN(date),MAX(date) FROM exchange_calendar").fetchone()
                    if first:
                        start = min(start, str(first))
        if calendar_covers(database.parent, start, end, db_path=database):
            return True
        if last and str(last) < end and calendar_covers(database.parent, start, str(last), db_path=database):
            start = (pd.Timestamp(last) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        update_calendar(database.parent, {"request": {"start_date": start, "end_date": end}}, db_path=database)
        return True
    except Exception as error:
        print(f"Error in trading calendar sync: {error}")
        return False


def run_lifecycle_sync(db_path: str = DEFAULT_DB_PATH) -> bool:
    """Confirm retirement dates missing from recent local status records."""
    import json
    from datetime import date, timedelta
    import pandas as pd
    from simtradedata.fetchers.baostock_fetcher import BaoStockFetcher
    from scripts.check_integrity import _is_cn_symbol

    writer = DuckDBWriter(db_path=db_path)
    try:
        target = writer.get_max_date("stocks")
        if not target:
            raise ValueError("No stock date available for lifecycle refresh")
        cutoff = (date.fromisoformat(target) - timedelta(days=14)).strftime("%Y%m%d")
        rows = writer.conn.execute("SELECT symbols FROM stock_status WHERE status_type='DELISTING' AND date>=?", [cutoff]).fetchall()
        symbols = {symbol for row in rows for symbol in json.loads(row[0])}
        # Renamed/retired codes may never appear in local DELISTING records.
        # Old or missing bars only select candidates; BaoStock must confirm exit.
        rows = writer.conn.execute("""
            SELECT m.symbol FROM stock_metadata m
            LEFT JOIN (SELECT symbol, MAX(date) AS last_date FROM stocks GROUP BY symbol) s
                ON s.symbol=m.symbol
            WHERE (m.de_listed_date IS NULL OR CAST(m.de_listed_date AS DATE) > ?::DATE)
                AND (s.last_date IS NULL OR s.last_date < ?::DATE)
        """, [target, (date.fromisoformat(target) - timedelta(days=14)).isoformat()]).fetchall()
        symbols.update(row[0] for row in rows if _is_cn_symbol(row[0]))
        for symbol in sorted(symbols):
            previous = writer.conn.execute("SELECT de_listed_date FROM stock_metadata WHERE symbol=?", [symbol]).fetchone()
            if previous and previous[0] and str(previous[0])[:10] <= target:
                continue
            with BaoStockFetcher() as fetcher:
                basic = fetcher.fetch_stock_basic(symbol)
            if len(basic) != 1:
                raise ValueError(f"Cannot confirm retirement status: {symbol}")
            record = basic.iloc[0]
            if str(record["status"]) == "0":
                retired = date.fromisoformat(str(record["outDate"]))
                if retired.isoformat() > target:
                    raise ValueError(f"Future retirement date: {symbol}")
                writer.write_stock_metadata(pd.DataFrame([{
                    "symbol": symbol, "de_listed_date": retired.isoformat(),
                    "listing_status": "0", "security_type": str(record["type"]),
                }]))
        return True
    except Exception as error:
        print(f"Error in security lifecycle sync: {error}")
        return False
    finally:
        writer.close()


def run_mootdx_download(
    skip_fundamentals: bool = False,
    download_dir: str | None = None,
    refresh_fundamentals: bool = False,
    skip_ohlcv: bool = True,
    skip_bonus_fix: bool = False,
) -> bool:
    """Run Mootdx download phase."""
    print("\n" + "=" * 70)
    print("Phase 1: Mootdx Data Download")
    if skip_ohlcv:
        print("  - OHLCV skipped (handled by TDX bulk import)")
    else:
        print("  - OHLCV market data")
    print("  - Adjust factors (backward)")
    print("  - XDXR (ex-rights/ex-dividend)")
    if not skip_fundamentals:
        print("  - Batch financial data (from Affair ZIP)")
    print("  - Trading calendar")
    print("  - Benchmark index")
    print("=" * 70)

    try:
        from download_mootdx import download_all_data as mootdx_download
        result = mootdx_download(
            skip_fundamentals=skip_fundamentals,
            download_dir=download_dir,
            refresh_fundamentals=refresh_fundamentals,
            skip_ohlcv=skip_ohlcv,
            skip_bonus_fix=skip_bonus_fix,
        )
        return isinstance(result, dict) and not result.get('failed_units')
    except Exception as e:
        print(f"Error in Mootdx download: {e}")
        return False


def run_baostock_download(valuation_only: bool = True) -> bool:
    """Run BaoStock download phase.

    Args:
        valuation_only: If True, only download valuation + status + index constituents.
                       If False, run full BaoStock download.
    """
    print("\n" + "=" * 70)
    print("Phase 2: BaoStock Data Download")
    if valuation_only:
        print("  - Valuation indicators (PE/PB/PS/PCF/turnover)")
        print("  - ST/HALT status")
        print("  - Index constituents (000016, 000300, 000905)")
    else:
        print("  - Full data download (market + valuation + fundamentals)")
    print("=" * 70)

    try:
        from download_efficient import download_all_data as baostock_download
        baostock_download(
            skip_fundamentals=True,  # Mootdx handles fundamentals
            skip_metadata=False,  # BaoStock owns index constituent metadata
            valuation_only=valuation_only,
        )
        return True
    except Exception as e:
        print(f"Error in BaoStock download: {e}")
        return False


def run_etf_research(args):
    from simtradedata.etf_research import parse_symbols, update
    print("\nPhase 3: ETF NAV, shares, reference indexes and publication-time FX")
    symbols = parse_symbols(args.etf_symbols)
    try:
        result = update(Path(DEFAULT_DB_PATH).parent, symbols, args.etf_start_date, args.etf_end_date, args.refresh_etf_research)
        for failure in result["failed_units"]:
            state = "资料不完整，已保存可用数据" if failure.get("status") == "partial" else "更新失败，保留此前数据"
            print(f"ETF supplement [{state}, {failure.get('category', 'unknown')}]: {failure['unit']}: {failure['detail']}")
        return not result["failed_units"]
    except Exception as error:
        print(f"Error in ETF supplementary update: {error}")
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Unified data download for SimTradeData",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  uv run python scripts/download.py                # TDX OHLCV + extras
  uv run python scripts/download.py --status       # Show data status only
  uv run python scripts/download.py --source mootdx    # Mootdx extras only
  uv run python scripts/download.py --source baostock  # BaoStock only
  uv run python scripts/download.py --skip-fundamentals
  uv run python scripts/download.py --tdx-source data/downloads/hsjday.zip --source mootdx
  uv run python scripts/download.py --tdx-download --source mootdx
"""
    )

    parser.add_argument(
        "--status",
        action="store_true",
        help="Show data status and exit (no download)",
    )
    parser.add_argument(
        "--source",
        type=str,
        choices=["tdx", "mootdx", "baostock", "etf", "all"],
        default="all",
        help="Data source to download from (default: all)",
    )
    parser.add_argument(
        "--skip-fundamentals",
        action="store_true",
        help="Skip batch financial data download (Mootdx Affair)",
    )
    parser.add_argument("--skip-etf-research", action="store_true", help="Skip ETF NAV/shares/index/FX supplementary update")
    parser.add_argument("--etf-symbols", help="Comma-separated ETFs; default existing local ETF universe")
    parser.add_argument("--etf-start-date", default="2013-01-01", help="H10 archives, VIX and US Treasury yields start; other supplements retain source history")
    parser.add_argument("--etf-end-date", help="Default most recent completed China session")
    parser.add_argument("--refresh-etf-research", action="store_true", help="Refresh variable ETF supplementary sources")
    parser.add_argument(
        "--download-dir",
        type=str,
        default=None,
        help="Directory for downloading financial data ZIP files",
    )
    parser.add_argument(
        "--baostock-full",
        action="store_true",
        help="Run BaoStock in full mode instead of valuation-only mode",
    )
    parser.add_argument(
        "--refresh-fundamentals",
        action="store_true",
        help="Force re-download all financial data quarters",
    )
    parser.add_argument(
        "--skip-mootdx-ohlcv",
        action="store_true",
        help="Compatibility flag; Mootdx OHLCV is always skipped by this entry point",
    )
    parser.add_argument(
        "--skip-bonus-fix",
        action="store_true",
        help="Skip slow baostock preclose bonus_ps correction",
    )

    # TDX import options (mutually exclusive)
    tdx_group = parser.add_mutually_exclusive_group()
    tdx_group.add_argument(
        "--tdx-source",
        type=str,
        default=None,
        help="Import TDX .day files from ZIP or directory before mootdx download",
    )
    tdx_group.add_argument(
        "--tdx-download",
        action="store_true",
        help="Auto-download hsjday.zip from TDX website and import before mootdx download",
    )

    args = parser.parse_args()
    if args.source == "etf" and args.skip_etf_research:
        parser.error("--source etf cannot be combined with --skip-etf-research")

    # Status only mode
    if args.status:
        print_data_status()
        return

    if ((args.source == "etf" or (args.source == "all" and args.etf_symbols is not None)) and not args.skip_etf_research) or args.etf_start_date != "2013-01-01" or args.etf_end_date is not None:
        from simtradedata.etf_research import date_range, parse_symbols
        try:
            args.etf_start_date, _ = date_range(args.etf_start_date, args.etf_end_date)
            parse_symbols(args.etf_symbols)
        except (ValueError, TypeError) as error:
            parser.error(str(error))

    print("=" * 70)
    print("SimTradeData Unified Download")
    print("=" * 70)
    print("\nData source responsibilities:")
    tdx_enabled = bool(args.tdx_source or args.tdx_download or args.source in {"tdx", "all"})
    if tdx_enabled:
        print("  TDX:      OHLCV bulk import (fast, from .day files)")
    print("  Mootdx:   XDXR and batch financials (OHLCV disabled)")
    print("  BaoStock: Valuation (PE/PB/PS/PCF/turnover), ST/HALT status, index constituents")
    print("=" * 70)

    success = True
    degraded: list[str] = []

    # Phase 0: TDX import (optional, but the primary OHLCV source when enabled)
    tdx_failed = False
    if args.tdx_source:
        if not run_tdx_import(args.tdx_source):
            tdx_failed = True
    elif tdx_enabled:
        if not run_tdx_download_and_import():
            tdx_failed = True

    if not run_calendar_sync():
        degraded.append("trading calendar")
    if args.source == "tdx" and not run_lifecycle_sync():
        degraded.append("security lifecycle")

    # Phase 1: Mootdx
    mootdx_failed = False
    if args.source in ["mootdx", "all"]:
        if not run_mootdx_download(
            skip_fundamentals=args.skip_fundamentals,
            download_dir=args.download_dir,
            refresh_fundamentals=args.refresh_fundamentals,
            skip_ohlcv=True,
            skip_bonus_fix=args.skip_bonus_fix,
        ):
            mootdx_failed = True

    # Phase 2: BaoStock
    baostock_failed = False
    if args.source in ["baostock", "all"]:
        if not run_baostock_download(valuation_only=not args.baostock_full):
            baostock_failed = True

    if (args.source == "etf" or (args.source == "all" and args.etf_symbols is not None)) and not args.skip_etf_research:
        if not run_etf_research(args):
            if args.source == "etf":
                success = False
            else:
                degraded.append("etf research")

    # Every requested phase must report success before final acceptance.
    if tdx_enabled:
        if tdx_failed:
            success = False
        if mootdx_failed:
            degraded.append("mootdx extras")
        if baostock_failed:
            degraded.append("baostock")
    else:
        if args.source in ("mootdx", "all") and mootdx_failed:
            success = False
        if args.source == "baostock" and baostock_failed:
            success = False
        if args.source == "all" and baostock_failed:
            degraded.append("baostock")

    # Final status
    print("\n")
    print_data_status()

    if degraded:
        print(
            "\nWARNING: degraded data sources: "
            + ", ".join(degraded)
            + "; update is incomplete."
        )
    scopes = []
    if tdx_enabled:
        scopes.append({'dataset':'daily','start_date':'1990-01-01',
                       'source_path':args.tdx_source or 'data/downloads/hsjday.zip', 'require_fresh':not bool(args.tdx_source)})
    if args.source in {'all','baostock'}:
        scopes.append({'dataset':'valuation','start_date':'2015-01-01'})
        scopes.extend([{'dataset':'stock_status'}, {'dataset':'index_constituents','start_date':'2015-01-01'}])
        if args.source == 'all':
            scopes.append({'dataset':'integrity'})
        elif args.baostock_full:
            scopes.append({'dataset':'daily','start_date':'2015-01-01'})
    if args.source in {'all','mootdx'} and not args.skip_fundamentals:
        scopes.append({'dataset':'fundamentals','start_date':'2015-01-01','financial_dir':args.download_dir})
    if args.source in {'all','mootdx'}:
        scopes.extend([{'dataset':'exrights','start_date':'2015-01-01'}, {'dataset':'benchmark','start_date':'2015-01-01'}])
    if (args.source == "etf" or (args.source == "all" and args.etf_symbols is not None)) and not args.skip_etf_research:
        scopes.append({'dataset':'etf_research','start_date':args.etf_start_date,
                       'end_date':args.etf_end_date, 'symbols':parse_symbols(args.etf_symbols)})
    if args.source in {'tdx','all','mootdx','baostock'}:
        scopes.append({'dataset':'calendar','start_date':'2015-01-01'})
    failures = [{'unit':name,'detail':'请求的数据源阶段未完成'} for name in degraded]
    if not success:
        failures.append({'unit':'download','detail':'主要下载阶段失败'})
    try:
        require_updates(Path(DEFAULT_DB_PATH).parent, scopes, failures)
    except UpdateValidationError:
        sys.exit(1)


if __name__ == "__main__":
    main()
