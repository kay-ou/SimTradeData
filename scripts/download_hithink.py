"""Download Hithink A-share dumps into an isolated inspection directory."""

import argparse
import json
from pathlib import Path

from simtradedata.hithink import prepare


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="New inspection directory"
    )
    parser.add_argument(
        "--daily-file", type=Path, help="Existing source dump for offline inspection"
    )
    parser.add_argument(
        "--actions-file", type=Path, help="Existing corporate action dump"
    )
    parser.add_argument(
        "--incremental", action="store_true", help="Download the recent 10-session dump"
    )
    parser.add_argument(
        "--database", type=Path, help="Existing CN DuckDB to compare read-only"
    )
    parser.add_argument("--symbols", default="600519.SS,000001.SZ,600000.SS")
    args = parser.parse_args(argv)
    try:
        report = prepare(
            args.output,
            args.daily_file,
            args.actions_file,
            args.incremental,
            args.database,
            args.symbols.split(","),
        )
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
