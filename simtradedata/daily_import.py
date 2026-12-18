"""Import validated daily bars into the central database with their source."""

import argparse
import json
from pathlib import Path

import duckdb

from simtradedata.source_policy import GITHUB_SOURCES, ensure_daily_sources

FIELDS = "symbol,date,open,high,low,close,volume,money"


def import_daily(database, parquet, source, market):
    database, parquet = Path(database), Path(parquet)
    if not database.is_file():
        raise ValueError("An existing central database is required")
    if source not in {"hithink", "longbridge", "yfinance"} or market not in {
        "cn",
        "us",
        "hk",
        "tw",
        "de",
    }:
        raise ValueError("Unsupported source or market")
    evidence = json.loads((parquet.parent / "report.json").read_text(encoding="utf-8"))
    if evidence.get("source") != source:
        raise ValueError("Source evidence does not match")
    if evidence.get("period", "day") != "day":
        raise ValueError("Only daily data may be imported")
    if source == "longbridge":
        sample = next(
            (
                row
                for row in evidence.get("samples", [])
                if row.get("symbol") == parquet.stem
            ),
            {},
        )
        if evidence.get("period") != "day" or sample.get("status") != "validated":
            raise ValueError("Only validated daily samples may be imported")
    elif evidence.get("datasets", {}).get("daily", {}).get("status") != "validated":
        raise ValueError("Daily dump has not passed inspection")
    observed = evidence.get("observed_at")
    if not isinstance(observed, str):
        raise TypeError("Source observation time is required")
    pattern = {
        "cn": r"\d{6}\.(SS|SZ|BJ)",
        "us": r"[A-Z0-9.-]+\.US",
        "hk": r"\d{4,5}\.HK",
        "tw": r"[A-Z0-9]+\.(TW|TWO)",
        "de": r"[A-Z0-9.-]+\.DE",
    }[market]
    with duckdb.connect(str(database)) as connection:
        connection.execute("SET memory_limit='512MB'")
        connection.read_parquet(str(parquet)).create_view("incoming_raw")
        columns = {
            row[0] for row in connection.execute("DESCRIBE incoming_raw").fetchall()
        }
        if not set(FIELDS.split(",")).issubset(columns):
            raise ValueError("Required daily columns are missing")
        if source == "longbridge" and market == "hk":
            connection.execute(r"""CREATE TEMP VIEW incoming_daily AS
                SELECT * REPLACE (CASE WHEN regexp_full_match(symbol, '\d{1,5}\.HK')
                    THEN printf('%04d', CAST(split_part(symbol,'.',1) AS INTEGER)) || '.HK'
                    ELSE symbol END AS symbol) FROM incoming_raw""")
        else:
            connection.execute("CREATE TEMP VIEW incoming_daily AS SELECT * FROM incoming_raw")
        rows = connection.execute("SELECT count(*) FROM incoming_daily").fetchone()[0]
        invalid = connection.execute(
            """
            SELECT count(*) FROM incoming_daily WHERE
            symbol IS NULL OR NOT regexp_full_match(symbol, ?) OR date IS NULL
            OR date != date_trunc('day',date) OR CAST(date AS DATE)>current_date
            OR open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL
            OR volume IS NULL
            OR NOT isfinite(open) OR NOT isfinite(high) OR NOT isfinite(low)
            OR NOT isfinite(close) OR NOT isfinite(volume)
            OR (money IS NOT NULL AND (NOT isfinite(money) OR money<0))
            OR least(open,high,low,close)<=0 OR volume<0
            OR volume!=floor(volume) OR high<greatest(open,low,close)
            OR low>least(open,high,close)
        """,
            [pattern],
        ).fetchone()[0]
        duplicate = connection.execute("""
            SELECT count(*) FROM (SELECT symbol,date FROM incoming_daily
                GROUP BY symbol,date HAVING count(*)>1)
        """).fetchone()[0]
        if not rows or invalid or duplicate:
            raise ValueError("Invalid or duplicate daily bars; nothing imported")
        connection.execute("BEGIN TRANSACTION")
        try:
            public_before = connection.execute(
                "SELECT count(*) FROM stocks"
            ).fetchone()[0]
            ensure_daily_sources(connection)
            connection.execute("""CREATE TABLE IF NOT EXISTS data_change_log (
                table_name VARCHAR NOT NULL, symbol VARCHAR, date DATE,
                changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(table_name,symbol,date))""")
            public_overlap = connection.execute("""
                SELECT count(*) FROM incoming_daily i JOIN stocks s USING(symbol,date)
            """).fetchone()[0]
            connection.execute("""CREATE TEMP TABLE new_daily AS
                SELECT i.* FROM incoming_daily i WHERE NOT EXISTS
                (SELECT 1 FROM stocks s WHERE s.symbol=i.symbol AND s.date=i.date)""")
            connection.execute("""INSERT INTO data_change_log
                SELECT 'stocks',symbol,CAST(date AS DATE),CURRENT_TIMESTAMP FROM new_daily
                ON CONFLICT(table_name,symbol,date) DO UPDATE
                SET changed_at=EXCLUDED.changed_at""")
            connection.execute(
                """
                INSERT INTO daily_sources
                SELECT i.symbol,CAST(i.date AS DATE),?,CAST(? AS TIMESTAMPTZ),?
                FROM new_daily i
                ON CONFLICT DO NOTHING
            """,
                [source, observed, source in GITHUB_SOURCES],
            )
            connection.execute(
                """
                INSERT INTO stocks(symbol,date,open,high,low,close,volume,money)
                SELECT i.symbol,CAST(i.date AS DATE),i.open,i.high,i.low,i.close,
                       CAST(i.volume AS BIGINT),i.money
                FROM new_daily i
            """,
            )
            public_after = connection.execute("SELECT count(*) FROM stocks").fetchone()[
                0
            ]
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        return {
            "source": source,
            "market": market,
            "source_rows": rows,
            "inserted_rows": public_after - public_before,
            "existing_rows_skipped": public_overlap,
            "total_rows": public_after,
            "github_allowed": source in GITHUB_SOURCES,
            "minutes_imported": False,
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--parquet", type=Path, required=True)
    parser.add_argument(
        "--source", choices=["hithink", "longbridge", "yfinance"], required=True
    )
    parser.add_argument(
        "--market", choices=["cn", "us", "hk", "tw", "de"], required=True
    )
    args = parser.parse_args(argv)
    result = import_daily(args.database, args.parquet, args.source, args.market)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
