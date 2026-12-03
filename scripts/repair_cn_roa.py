"""Repair legacy ROA from local quarterly evidence, retaining unknowns explicitly.

Run with --allow-unknown to clear unverifiable old-formula values. The original
database is backed up and source hashes and old values are retained in the DB.
Missing or malformed source archives still abort without changing financials.
"""

import argparse
import os
from pathlib import Path
import shutil
import tempfile

from simtradedata.utils.process_lock import ProcessLock
from simtradedata.writers.duckdb_writer import DuckDBWriter


def repair(database: str, backup: str, *, allow_unknown: bool = False) -> dict:
    path, saved = Path(database).resolve(), Path(backup).resolve()
    if not path.is_file():
        raise ValueError("Database does not exist")
    if saved.exists() or path == saved:
        raise ValueError("Backup must be a new file")
    with ProcessLock(str(path.parent / ".download.lock"), exit_on_contention=False):
        with DuckDBWriter(str(path)) as writer:
            writer.conn.execute("CHECKPOINT")
            with tempfile.TemporaryDirectory(prefix=".roa-backup-", dir=saved.parent) as staging:
                completed = Path(staging) / "database.duckdb"
                shutil.copy2(path, completed)
                os.link(completed, saved)
            writer.begin()
            try:
                writer._restore_legacy_roa("", allow_unknown=allow_unknown)
                writer.commit()
            except BaseException:
                writer.rollback()
                raise
            if not allow_unknown:
                return {"backup": str(saved), "unknowns_allowed": False}
            exists = writer.conn.execute("""SELECT COUNT(*) FROM information_schema.tables
                WHERE table_name='_cn_roa_repair_audit'""").fetchone()[0]
            outcomes = writer.conn.execute("""SELECT outcome,COUNT(*) FROM _cn_roa_repair_audit
                GROUP BY outcome""").fetchall() if exists else []
            return {"backup": str(saved), "cumulative_audit": dict(outcomes)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--backup", required=True)
    parser.add_argument("--allow-unknown", action="store_true")
    args = parser.parse_args()
    print(repair(args.db, args.backup, allow_unknown=args.allow_unknown))


if __name__ == "__main__":
    main()
