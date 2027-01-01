#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Export DuckDB data to Parquet format

Usage:
    uv run python scripts/export_parquet.py                  # export CN
    uv run python scripts/export_parquet.py --market us      # export US
    uv run python scripts/export_parquet.py --market us --output /custom/path
    uv run python scripts/export_parquet.py --delta --base-version 2026-06-20
"""

import argparse
import logging
import os
import tempfile
from pathlib import Path

from simtradedata.market_export import export_market
from simtradedata.source_policy import github_sources
from simtradedata.utils.paths import DUCKDB_PATH, US_DUCKDB_PATH
from simtradedata.writers.duckdb_writer import DuckDBWriter

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

# market → DuckDB path
DB_PATHS = {
    "cn": str(DUCKDB_PATH),
    "us": str(US_DUCKDB_PATH),
}
DB_PATHS.update({market: str(Path(DUCKDB_PATH).parent / f"{market}.duckdb") for market in ("hk", "tw", "de")})

# Legacy DB names → canonical names (for auto-migration)
_LEGACY_DB = {
    "data/simtradedata.duckdb": str(DUCKDB_PATH),
    "data/us_stocks.duckdb": str(US_DUCKDB_PATH),
}


def _resolve_db(market: str) -> str:
    """Resolve DB path, preferring the one with actual data."""
    canonical = DB_PATHS[market]
    if Path(canonical).exists():
        return canonical
    # Check legacy names as fallback
    for legacy, target in _LEGACY_DB.items():
        if target == canonical and Path(legacy).exists():
            return legacy
    return canonical


def export_to_parquet(db_path: str, output_dir: str, market: str = "cn", github: bool = False) -> None:
    print("=" * 70)
    print(f"SimTradeData Export  [{market.upper()}]")
    print("=" * 70)
    print(f"  DB:     {db_path}")
    print(f"  Output: {output_dir}")
    print("=" * 70)

    if not Path(db_path).exists():
        raise SystemExit(f"Error: Database not found: {db_path}")

    writer = DuckDBWriter(db_path=db_path)
    try:
        with github_sources(writer.conn, github):
            export_market(writer, output_dir, market)

        output_path = Path(output_dir)

        def count_files(subdir: str) -> int:
            path = output_path / subdir
            return len(list(path.glob("*.parquet"))) if path.exists() else 0

        def get_dir_size(subdir: str) -> float:
            path = output_path / subdir
            if not path.exists():
                return 0
            return sum(f.stat().st_size for f in path.glob("*.parquet")) / (1024 * 1024)

        print("\nExport Statistics:")
        print(f"  stocks/:       {count_files('stocks'):>5} files, {get_dir_size('stocks'):>8.1f} MB")
        print(f"  exrights/:     {count_files('exrights'):>5} files, {get_dir_size('exrights'):>8.1f} MB")
        print(f"  fundamentals/: {count_files('fundamentals'):>5} files, {get_dir_size('fundamentals'):>8.1f} MB")
        print(f"  valuation/:    {count_files('valuation'):>5} files, {get_dir_size('valuation'):>8.1f} MB")
        print(f"  metadata/:     {count_files('metadata'):>5} files, {get_dir_size('metadata'):>8.1f} MB")

        print(f"\nDone! → {output_dir}")

    finally:
        writer.close()


def export_metadata(db_path: str, output_dir: str, market: str, github: bool = False) -> None:
    destination = Path(output_dir) / "metadata"
    destination.mkdir(parents=True, exist_ok=True)
    writer = DuckDBWriter(db_path=db_path)
    try:
        with tempfile.TemporaryDirectory(prefix="metadata-", dir=destination.parent) as temporary:
            stage = Path(temporary)
            # The daily service has a 2500MB cgroup limit; leave room for Python
            # and DuckDB allocations outside its buffer manager.
            writer.conn.execute("SET memory_limit = ?", [os.environ.get("SIMTRADE_DUCKDB_MEMORY_LIMIT", "1GB")])
            writer.conn.execute("SET threads = 2")
            with github_sources(writer.conn, github):
                writer._export_metadata(stage, market=market)
            for path in stage.iterdir():
                path.replace(destination / path.name)
    finally:
        writer.close()


def export_delta(
    db_path: str,
    output_dir: str,
    base_version: str,
    target_version: str | None = None,
    market: str = "cn",
    base_history_id: str | None = None,
    github: bool = False,
) -> None:
    print("=" * 70)
    print(f"SimTradeData Delta Export  [{market.upper()}]")
    print("=" * 70)
    print(f"  DB:      {db_path}")
    print(f"  Output:  {output_dir}")
    print(f"  Base:    {base_version}")
    print(f"  Target:  {target_version or 'latest'}")
    print("=" * 70)

    if not Path(db_path).exists():
        raise SystemExit(f"Error: Database not found: {db_path}")

    writer = DuckDBWriter(db_path=db_path)
    try:
        with github_sources(writer.conn, github):
            writer.export_delta(
                output_dir,
                base_version=base_version,
                target_version=target_version,
                market=market,
                base_history_id=base_history_id,
            )
        print(f"\nDone! -> {output_dir}")
    finally:
        writer.close()


def main():
    parser = argparse.ArgumentParser(description="Export DuckDB to Parquet")
    parser.add_argument(
        "--market", choices=["cn", "us", "hk", "tw", "de"], default="cn",
        help="Market to export (default: cn)",
    )
    parser.add_argument(
        "--output", type=str, default=None,
        help="Output directory (default: data/export/{market})",
    )
    parser.add_argument(
        "--db", type=str, default=None,
        help="Override DuckDB path (default: auto by market)",
    )
    parser.add_argument(
        "--delta", action="store_true",
        help="Export a delta package instead of a full PTrade parquet tree",
    )
    parser.add_argument("--metadata-only", action="store_true", help="Refresh only the server metadata snapshot")
    parser.add_argument(
        "--base-version", type=str, default=None,
        help="Base version for delta export, exclusive (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--target-version", type=str, default=None,
        help="Target version for delta export, inclusive (default: latest stock date)",
    )
    parser.add_argument(
        "--base-history-id", help="US history_id from the installed package manifest; required after a same-date scope repair",
    )
    parser.add_argument("--github", action="store_true", help="Export only sources allowed in GitHub data releases")
    args = parser.parse_args()
    if args.market != 'cn':
        parser.error('默认Desk完整包及增量包仅支持境内股票；海外标的使用 scripts/download_extension.py 按需下载')
    if args.metadata_only and (args.delta or args.base_version or args.target_version or args.base_history_id):
        parser.error("--metadata-only cannot be combined with delta options")

    if args.delta and not args.base_version:
        parser.error("--base-version is required when --delta is used")
    if args.base_history_id and (not args.delta or args.market != "us"):
        parser.error("--base-history-id requires --delta --market us")
    if not args.delta and args.target_version:
        parser.error("--target-version can only be used with --delta")

    db_path = args.db or _resolve_db(args.market)
    output_dir = args.output or f"data/export/{args.market}"

    if args.metadata_only:
        export_metadata(db_path, output_dir, args.market, github=args.github)
    elif args.delta:
        output_dir = args.output or f"data/export/{args.market}-delta"
        export_delta(
            db_path,
            output_dir,
            base_version=args.base_version,
            target_version=args.target_version,
            market=args.market,
            base_history_id=args.base_history_id,
            github=args.github,
        )
    else:
        export_to_parquet(db_path, output_dir, market=args.market, github=args.github)


if __name__ == "__main__":
    main()
