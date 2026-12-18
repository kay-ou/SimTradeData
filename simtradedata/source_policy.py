"""Track data origins and select sources for GitHub release packages."""

import os
from contextlib import contextmanager

import duckdb

GITHUB_SOURCES = {"existing", "tdx", "mootdx", "baostock", "yfinance"}


def ensure_daily_sources(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS daily_sources (
        symbol VARCHAR NOT NULL,date DATE NOT NULL,source VARCHAR NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,github_allowed BOOLEAN NOT NULL,
        PRIMARY KEY(symbol,date))""")


def record_public_daily_sources(connection, rows):
    """Replace restricted provenance only for quotes the public writer actually wrote."""
    if rows.empty or not connection.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name='daily_sources'"
    ).fetchone()[0]:
        return
    connection.register("public_daily_rows", rows[["symbol", "date"]].drop_duplicates())
    try:
        connection.execute("""UPDATE daily_sources d SET source='existing',
            observed_at=CURRENT_TIMESTAMP,github_allowed=TRUE FROM public_daily_rows p
            WHERE d.symbol=p.symbol AND d.date=CAST(p.date AS DATE)""")
    finally:
        connection.unregister("public_daily_rows")


@contextmanager
def github_sources(connection, enabled=True):
    """Filter release queries on this connection; local reads remain complete."""
    exists = connection.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name='daily_sources'"
    ).fetchone()[0]
    if not enabled or not exists:
        yield
        return
    catalog = (
        connection.execute("SELECT current_database()").fetchone()[0].replace('"', '""')
    )
    connection.execute(f"""CREATE TEMP VIEW stocks AS
        SELECT s.* FROM "{catalog}".main.stocks s
        WHERE NOT EXISTS (SELECT 1 FROM "{catalog}".main.daily_sources d
            WHERE d.symbol=s.symbol AND d.date=s.date AND NOT d.github_allowed)""")
    try:
        yield
    finally:
        connection.execute("DROP VIEW temp.main.stocks")


def open_database(path, read_only=True):
    """Use the same source scope for publication validation as for export."""
    connection = duckdb.connect(str(path), read_only=read_only)
    if os.environ.get("SIMTRADE_GITHUB_EXPORT") == "1":
        exists = connection.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name='daily_sources'"
        ).fetchone()[0]
        if exists:
            catalog = (
                connection.execute("SELECT current_database()")
                .fetchone()[0]
                .replace('"', '""')
            )
            connection.execute(f"""CREATE TEMP VIEW stocks AS
                SELECT s.* FROM "{catalog}".main.stocks s WHERE NOT EXISTS
                (SELECT 1 FROM "{catalog}".main.daily_sources d WHERE d.symbol=s.symbol
                AND d.date=s.date AND NOT d.github_allowed)""")
    return connection


def release_writer(*args, **kwargs):
    """Keep existing release commands in the same source scope as their checks."""
    from simtradedata.writers.duckdb_writer import DuckDBWriter

    writer = DuckDBWriter(*args, **kwargs)
    if os.environ.get("SIMTRADE_GITHUB_EXPORT") == "1":
        exists = writer.conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name='daily_sources'"
        ).fetchone()[0]
        if exists:
            catalog = (
                writer.conn.execute("SELECT current_database()")
                .fetchone()[0]
                .replace('"', '""')
            )
            writer.conn.execute(f"""CREATE TEMP VIEW stocks AS
                SELECT s.* FROM "{catalog}".main.stocks s WHERE NOT EXISTS
                (SELECT 1 FROM "{catalog}".main.daily_sources d WHERE d.symbol=s.symbol
                AND d.date=s.date AND NOT d.github_allowed)""")
    return writer
