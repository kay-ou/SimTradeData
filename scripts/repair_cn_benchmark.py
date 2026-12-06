# -*- coding: utf-8 -*-
"""
Backfill CN benchmark index history from the TDX hsjday.zip package.

The daily mootdx fetch is depth-limited (offset=800), so the benchmark table
can silently lose its pre-2023 history. This one-time repair job imports the
full index day files (sh000300.day etc.) from the TDX vipdoc package into the
benchmark table and the stocks-table index rows.

Usage:
    uv run python scripts/repair_cn_benchmark.py
    uv run python scripts/repair_cn_benchmark.py --file data/downloads/hsjday.zip
    uv run python scripts/repair_cn_benchmark.py --skip-download
"""

import argparse
import logging
from pathlib import Path

from scripts.download_tdx_day import (
    DOWNLOAD_DIR,
    DOWNLOAD_URL,
    download_file,
    needs_update,
    get_remote_file_info,
)
from scripts.import_tdx_day import TdxDayImporter, import_benchmark_indices
from simtradedata.config.field_mappings import (
    BENCHMARK_HISTORY_FLOOR,
    benchmark_history_ok,
)
from simtradedata.utils.process_lock import ProcessLock
from simtradedata.writers.duckdb_writer import DEFAULT_DB_PATH

LOCK_FILE = "data/.repair_cn_benchmark.lock"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill CN benchmark index history")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="DuckDB database path")
    parser.add_argument("--file", default=None, help="Use existing hsjday.zip file")
    parser.add_argument(
        "--skip-download",
        action="store_true",
        help="Do not download; fail if the zip is missing",
    )
    args = parser.parse_args()

    zip_path = Path(args.file) if args.file else DOWNLOAD_DIR / "hsjday.zip"

    with ProcessLock(LOCK_FILE):
        # needs_update returns True when the file is missing or stale
        if not args.skip_download and needs_update(
            zip_path, get_remote_file_info(DOWNLOAD_URL)
        ):
            print(f"Downloading {DOWNLOAD_URL} (~500MB)...")
            if not download_file(DOWNLOAD_URL, zip_path):
                logger.error("Download failed")
                return 1

        if not zip_path.exists():
            logger.error("Zip not found: %s (use --file or drop --skip-download)", zip_path)
            return 1

        importer = TdxDayImporter(db_path=args.db)
        try:
            try:
                import_benchmark_indices(zip_path, importer)
            except ValueError as e:
                logger.error("%s", e)
                return 1

            # Verify the benchmark table now covers the required history floor
            min_date, max_date, rows = importer.writer.conn.execute(
                "SELECT MIN(date)::VARCHAR, MAX(date)::VARCHAR, COUNT(*) FROM benchmark"
            ).fetchone()
        finally:
            importer.close()
        print(f"benchmark table: {min_date} -> {max_date} ({rows} rows)")
        if not benchmark_history_ok(min_date):
            logger.error(
                "benchmark still truncated: %s (required <= %s)",
                min_date,
                BENCHMARK_HISTORY_FLOOR,
            )
            return 1

        print("Benchmark history backfill complete.")
        from simtradedata.update_validation import require_updates, UpdateValidationError
        try:
            require_updates(Path(args.db).parent, [{'dataset':'benchmark','start_date':min_date,
                            'end_date':max_date,'source_path':str(zip_path)}], db_path=args.db)
        except UpdateValidationError:
            return 1
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
