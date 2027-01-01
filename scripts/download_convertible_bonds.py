"""Download and verify current convertible-bond information for PTrade consumers."""

import argparse
from pathlib import Path

from simtradedata.router import SmartRouter
from simtradedata.update_validation import require_updates
from simtradedata.writers.duckdb_writer import DEFAULT_DB_PATH, DuckDBWriter


def download(db_path=DEFAULT_DB_PATH):
    with SmartRouter() as router:
        frame = router.get_convertible_bonds()
    if frame.empty:
        raise ValueError('可转债来源为空或处于冷却状态，未更新已有快照')
    expected = frame.attrs['expected_rows']
    observed = frame.observed_at.iloc[0]
    writer = DuckDBWriter(str(db_path))
    try:
        written = writer.write_convertible_bonds(frame)
    finally:
        writer.close()
    validation = require_updates(Path(db_path).parent, [{
        'dataset': 'convertible_bonds', 'start_date': observed.date().isoformat(),
        'end_date': observed.date().isoformat(), 'observed_at': observed.isoformat(),
        'expected_rows': expected,
    }], db_path=db_path)
    return {'written': written, 'observed_at': observed.isoformat(), 'validation': validation}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db-path', default=DEFAULT_DB_PATH)
    args = parser.parse_args(argv)
    result = download(args.db_path)
    print(f"可转债快照已保存：{result['written']} 条；观察时间：{result['observed_at']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
