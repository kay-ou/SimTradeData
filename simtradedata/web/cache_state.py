"""Source import fingerprints kept in the existing DuckDB quarter table."""

import hashlib
import inspect
import json
import shutil
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

from simtradedata.config.mootdx_finvalue_map import FINVALUE_TO_PTRADE
from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher


def file_signature(path):
    stat = path.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def financial_signature():
    return hashlib.sha256((repr(FINVALUE_TO_PTRADE) + inspect.getsource(MootdxAffairFetcher._convert_to_ptrade_format)).encode()).hexdigest()


def financial_source_due(day, checked_at, now=None):
    """Recent reports are checked every six hours; older reports weekly."""
    now = now or datetime.now(timezone.utc)
    if checked_at is None:
        return True
    current_quarter = now.year * 4 + (now.month - 1) // 3
    report_quarter = int(day[:4]) * 4 + int(day[5:7]) // 3 - 1
    interval = timedelta(hours=6) if report_quarter >= current_quarter - 4 else timedelta(days=7)
    age = now - checked_at
    return age < timedelta(0) or age >= interval


def archive_financial_source(path, day):
    """Keep each observed ZIP revision; observation is not a disclosure time."""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    directory = path.parent / "history" / day
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{digest}.zip"
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise ValueError("Archived financial source checksum mismatch")
    else:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
            staged = Path(temporary.name)
        try:
            shutil.copyfile(path, staged)
            if hashlib.sha256(staged.read_bytes()).hexdigest() != digest:
                raise ValueError("Financial source changed while archiving")
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)
    receipt = target.with_suffix(".json")
    if not receipt.exists():
        data = {"source": "tdx_gpcw", "filename": path.name, "requested_report_period": day,
                "sha256": digest, "retrieved_at_utc": None,
                "first_observed_at_utc": datetime.now(timezone.utc).isoformat(),
                "point_in_time_verified": False}
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as temporary:
            staged = Path(temporary.name)
            json.dump(data, temporary)
        try:
            staged.replace(receipt)
        finally:
            staged.unlink(missing_ok=True)


def migrate_financial_markers(data_dir):
    """Move legacy markers into the existing quarter table once, then remove JSON."""
    import duckdb
    path = data_dir / "mootdx_financial" / "imports.json"
    database = data_dir / "cn.duckdb"
    if not path.exists() or not database.exists():
        return
    try:
        with duckdb.connect(str(database)) as conn:
            if "fundamentals_progress" not in {row[0] for row in conn.execute("SHOW TABLES").fetchall()}:
                return
            for day, signature in json.loads(path.read_text()).items():
                conn.execute("UPDATE fundamentals_progress SET file_hash=? WHERE year=? AND quarter=? AND stock_count>0",
                             ["local:" + signature, int(day[:4]), int(day[5:7]) // 3])
        path.unlink()
    except duckdb.Error:
        return  # Leave the small legacy marker intact while another writer holds the DB.
