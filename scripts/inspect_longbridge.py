"""Download a few Longbridge samples without changing the central database."""

import argparse
import json
from pathlib import Path

from simtradedata.longbridge_inspection import inspect_samples


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--credentials-file",
        type=Path,
        help="Optional private file; defaults to admin settings",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--symbols", default="AAPL.US,NVDA.US,SPY.US")
    parser.add_argument("--start-date", default="2026-11-01")
    parser.add_argument("--end-date", default="2026-11-30")
    parser.add_argument("--period", choices=["day", "minute"], default="day")
    parser.add_argument(
        "--database", type=Path, help="Existing central US DuckDB, opened read-only"
    )
    args = parser.parse_args(argv)
    try:
        report = inspect_samples(
            args.output,
            args.credentials_file,
            args.symbols.split(","),
            args.start_date,
            args.end_date,
            args.period,
            args.database,
        )
    except (ValueError, ImportError, OSError):
        parser.exit(
            1,
            "Inspection could not start; check SDK, credential format, paths and account activation\n",
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
