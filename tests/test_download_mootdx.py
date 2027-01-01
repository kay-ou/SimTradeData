from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

import scripts.download_mootdx as download_mootdx
from scripts.download_mootdx import MootdxDownloader, _latest_stock_coverage
from simtradedata.writers.duckdb_writer import DuckDBWriter


@pytest.fixture(autouse=True)
def global_data_sources(monkeypatch):
    class Router:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get_trade_calendar(self, *_args):
            return pd.DataFrame({"calendar_date": ["2026-06-25"], "is_trading_day": ["1"]})

        def get_index_data(self, *_args):
            return pd.DataFrame({"close": [1.0]})

    monkeypatch.setattr(download_mootdx, "SmartRouter", Router)


class FakeWriter:
    def __init__(self):
        self.exrights_written = None
        self.conn = Mock()
        self.conn.execute.return_value.fetchone.return_value = (0,)

    def get_max_date(self, table, _symbol):
        if table == "stocks":
            return "2026-06-23"
        if table == "exrights":
            return None
        return None

    def write_market_data(self, *_args):
        raise AssertionError("market data should not be written")

    def write_exrights(self, symbol, exrights):
        self.exrights_written = (symbol, exrights)


class FakeUnifiedFetcher:
    def __init__(self):
        self.xdxr_called = False

    def fetch_daily_data(self, *_args):
        raise KeyError("datetime")

    def fetch_xdxr(self, _symbol):
        self.xdxr_called = True
        return pd.DataFrame(
            {
                "category": [1],
                "year": [2026],
                "month": [6],
                "day": [18],
                "songzhuangu": [0.0],
                "peigu": [0.0],
                "peigujia": [0.0],
                "fenhong": [1.0],
            }
        )


def test_download_stock_data_still_fetches_xdxr_when_ohlcv_fails():
    downloader = object.__new__(MootdxDownloader)
    downloader.writer = FakeWriter()
    downloader.unified_fetcher = FakeUnifiedFetcher()
    downloader.failed_stocks = []
    downloader._reconnect = lambda: None

    downloaded = downloader.download_stock_data(
        "600000.SS", "2026-01-01", "2026-06-25"
    )

    assert downloaded is True
    assert downloader.unified_fetcher.xdxr_called is True
    assert downloader.writer.exrights_written is not None


def test_download_stock_data_can_skip_ohlcv_and_fetch_xdxr():
    downloader = object.__new__(MootdxDownloader)
    downloader.writer = FakeWriter()
    downloader.unified_fetcher = FakeUnifiedFetcher()
    downloader.failed_stocks = []
    downloader._reconnect = lambda: None

    downloaded = downloader.download_stock_data(
        "600000.SS",
        "2026-01-01",
        "2026-06-25",
        include_ohlcv=False,
    )

    assert downloaded is True
    assert downloader.unified_fetcher.xdxr_called is True
    assert downloader.writer.exrights_written is not None


@pytest.mark.parametrize("skip_ohlcv", [True, False])
def test_default_download_repairs_missing_and_sparse_exrights_without_ohlcv(
    monkeypatch, tmp_path, skip_ohlcv
):
    symbols = [f"00000{i}.SZ" for i in range(1, 6)]
    fetched = []
    batches = []
    db_path = tmp_path / "cn.duckdb"

    class Fetcher:
        def login(self):
            pass

        def logout(self):
            pass

        def fetch_stock_list(self):
            return symbols

        def fetch_daily_data(self, *args):
            return pd.DataFrame()

        def fetch_xdxr(self, symbol):
            fetched.append(symbol)
            return pd.DataFrame({
                "category": [1, 1, 1],
                "year": [2026, 2026, 2026],
                "month": [1, 1, 1],
                "day": [1, 2, 3],
                "songzhuangu": [0.0, 0.0, 0.0],
                "peigu": [0.0, 0.0, 0.0],
                "peigujia": [0.0, 0.0, 0.0],
                "fenhong": [1.0, 1.0, 1.0],
            })

    class Downloader(MootdxDownloader):
        def __init__(self, db_path, **kwargs):
            existing = Path(db_path).exists()
            self.writer = DuckDBWriter(db_path)
            self.unified_fetcher = Fetcher()
            self.failed_stocks = []
            # The global-data fixture has no benchmark date; this test covers XDXR.
            self.writer.write_benchmark = lambda df: None
            if not existing:
                for count, symbol in enumerate(symbols):
                    self.writer.conn.executemany(
                        "INSERT INTO stocks (symbol, date) VALUES (?, ?)",
                        [(symbol, "2026-01-05"), (symbol, "2026-01-06")],
                    )
                    if count:
                        self.writer.write_exrights(symbol, pd.DataFrame({
                            "date": pd.date_range("2026-01-01", periods=count),
                            "bonus_ps": [0.1] * count,
                        }))
                self.writer.write_exrights("999999.SZ", pd.DataFrame({
                    "date": ["2026-01-01"], "bonus_ps": [0.1],
                }))

        def download_batch(self, batch, start, end, pbar, include_ohlcv=True):
            batches.append((list(batch), include_ohlcv))
            successes = 0
            for symbol in batch:
                successes += self.download_stock_data(
                    symbol, start, end, include_ohlcv=include_ohlcv
                )
                pbar.update(1)
            return successes

    monkeypatch.setattr(download_mootdx, "ProcessLock", lambda path: nullcontext())
    monkeypatch.setattr(download_mootdx, "MootdxDownloader", Downloader)
    monkeypatch.setattr(download_mootdx, "DEFAULT_DB_PATH", str(db_path))

    download_mootdx.download_all_data(skip_fundamentals=True, skip_bonus_fix=True, skip_ohlcv=skip_ohlcv)
    assert fetched == symbols
    assert batches == [(symbols, False)]

    download_mootdx.download_all_data(skip_fundamentals=True, skip_bonus_fix=True, skip_ohlcv=skip_ohlcv)
    assert fetched == symbols * 2
    assert batches == [(symbols, False)] * 2
    with DuckDBWriter(str(db_path)) as stored:
        assert stored.conn.execute(
            "SELECT symbol, COUNT(*) FROM exrights GROUP BY symbol ORDER BY symbol"
        ).fetchall() == [
            (symbols[0], 3), (symbols[1], 3), (symbols[2], 3),
            (symbols[3], 3), (symbols[4], 4), ("999999.SZ", 1),
        ]
        assert stored.conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0] == 10


def test_latest_stock_coverage_counts_only_current_stock_pool_symbols():
    latest_count, total_count, ratio = _latest_stock_coverage(
        {"000001.SZ", "600000.SS", "510300.SS"},
        ["000001.SZ", "000002.SZ", "600000.SS"],
    )

    assert latest_count == 2
    assert total_count == 3
    assert ratio == 2 / 3


def test_skip_ohlcv_empty_stock_list_still_runs_remaining_phase(monkeypatch, tmp_path):
    class DummyLock:
        def __init__(self, _path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeResult:
        def fetchall(self):
            return []

    class FakeConn:
        def execute(self, *_args, **_kwargs):
            return FakeResult()

        def register(self, *_args):
            pass

        def unregister(self, *_args):
            pass

    class FakeWriter:
        def __init__(self):
            self.conn = FakeConn()
            self.trade_days_written = False
            self.benchmark_written = False

        def get_max_date(self, _table):
            return "2026-06-24"

        def write_trade_days(self, _df):
            self.trade_days_written = True

        def write_benchmark(self, _df):
            self.benchmark_written = True

        def close(self):
            pass

    class EmptyStockListFetcher:
        def __init__(self):
            self.logged_out = False

        def login(self):
            pass

        def logout(self):
            self.logged_out = True

        def fetch_stock_list(self):
            return []

        def fetch_trade_calendar(self, *_args):
            return pd.DataFrame(
                {
                    "calendar_date": ["2026-06-25"],
                    "is_trading_day": ["1"],
                }
            )

        def fetch_index_data(self, *_args):
            return pd.DataFrame({"close": [1.0]})

    class FakeDownloader:
        last = None

        def __init__(self, **_kwargs):
            FakeDownloader.last = self
            self.writer = FakeWriter()
            self.unified_fetcher = EmptyStockListFetcher()
            self.failed_stocks = []
            self.fixed_exrights = False
            self.downloaded_fundamentals = False

        def fix_exrights_precision(self):
            self.fixed_exrights = True

        def download_fundamentals_batch(self, *_args, **_kwargs):
            self.downloaded_fundamentals = True

    monkeypatch.setattr(download_mootdx, "ProcessLock", DummyLock)
    monkeypatch.setattr(download_mootdx, "MootdxDownloader", FakeDownloader)
    monkeypatch.setattr(download_mootdx, "DEFAULT_DB_PATH", str(tmp_path / "cn.duckdb"))

    download_mootdx.download_all_data(skip_ohlcv=True)

    downloader = FakeDownloader.last
    assert downloader is not None
    assert downloader.fixed_exrights is True
    assert downloader.downloaded_fundamentals is True
    assert downloader.writer.trade_days_written is True
    assert downloader.writer.benchmark_written is True


def test_skip_bonus_fix_does_not_call_baostock_correction(monkeypatch, tmp_path):
    class DummyLock:
        def __init__(self, _path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeResult:
        def fetchall(self):
            return []

        def fetchone(self):
            return [0]

    class FakeConn:
        def execute(self, *_args, **_kwargs):
            return FakeResult()

    class FakeWriter:
        def __init__(self):
            self.conn = FakeConn()

        def get_max_date(self, _table):
            return "2026-06-24"

        def write_trade_days(self, _df):
            pass

        def write_benchmark(self, _df):
            pass

        def close(self):
            pass

    class EmptyStockListFetcher:
        def login(self):
            pass

        def logout(self):
            pass

        def fetch_stock_list(self):
            return []

        def fetch_trade_calendar(self, *_args):
            return pd.DataFrame()

        def fetch_index_data(self, *_args):
            return pd.DataFrame()

    class FakeDownloader:
        last = None

        def __init__(self, **_kwargs):
            FakeDownloader.last = self
            self.writer = FakeWriter()
            self.unified_fetcher = EmptyStockListFetcher()
            self.failed_stocks = []
            self.fixed_exrights = False

        def fix_exrights_precision(self):
            self.fixed_exrights = True

        def download_fundamentals_batch(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(download_mootdx, "ProcessLock", DummyLock)
    monkeypatch.setattr(download_mootdx, "MootdxDownloader", FakeDownloader)
    monkeypatch.setattr(download_mootdx, "DEFAULT_DB_PATH", str(tmp_path / "cn.duckdb"))

    download_mootdx.download_all_data(skip_ohlcv=True, skip_bonus_fix=True)

    assert FakeDownloader.last.fixed_exrights is False


@pytest.mark.parametrize("mode_args", [["--reparse-fundamentals"], []])
def test_financial_only_cli_reparses_cache_in_selected_database(monkeypatch, tmp_path, mode_args):
    import numpy as np
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher

    database = tmp_path / "selected.duckdb"
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "gpcw20260930.zip").write_bytes(b"financial fixture")
    with DuckDBWriter(str(database)) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,close) VALUES ('600519.SS','2026-09-30',10)")
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,total_assets) VALUES ('600519.SS','2026-09-30',1)")
        writer.mark_fundamental_quarter_completed(2026, 3, 1)
        if not mode_args:
            import hashlib
            from datetime import datetime, timezone
            writer.conn.execute("INSERT INTO fundamentals_source_checks VALUES (2026,3,?,?)",
                                [datetime.now(timezone.utc), hashlib.sha256((cache / "gpcw20260930.zip").read_bytes()).hexdigest()])
    raw = pd.DataFrame(np.zeros((1, 659)), index=["600519"])
    raw.iloc[0, 0] = 260930
    raw.iloc[0, 40] = 100
    raw.iloc[0, 239] = 123456
    raw.iloc[0, 501] = 1.25
    monkeypatch.setattr(MootdxAffairFetcher, "parse_local", lambda *args: raw)
    monkeypatch.setattr(MootdxAffairFetcher, "list_available_reports", lambda *args: pytest.fail("Reparse must be offline"))
    monkeypatch.setattr(download_mootdx, "MootdxDownloader", lambda **kwargs: pytest.fail("Financial-only must not initialize quote sources"))
    assert download_mootdx.main([
        "--db-path", str(database), "--download-dir", str(cache),
        "--fundamentals-only", *mode_args,
        "--start-date", "2026-07-01", "--end-date", "2026-09-30",
    ]) == 0
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT total_assets,diluted_eps,a_floats FROM fundamentals").fetchone() == (100, 1.25, 123456)
        assert writer.conn.execute("SELECT close FROM stocks").fetchone() == (10,)
    assert not (tmp_path / "cn.duckdb").exists()


def test_financial_only_cli_failure_rolls_back_and_returns_nonzero(monkeypatch, tmp_path):
    from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher

    cache = tmp_path / "mootdx_financial"
    cache.mkdir()
    (cache / "gpcw20260930.zip").write_bytes(b"fixture")
    frame = pd.DataFrame({"code": ["600519", "invalid"], "end_date": pd.to_datetime(["2026-09-30"] * 2), "total_assets": [100, 200]})
    monkeypatch.setattr(MootdxAffairFetcher, "parse_local", lambda *args: frame)
    monkeypatch.setattr(MootdxAffairFetcher, "_convert_to_ptrade_format", lambda self, raw: raw)
    database = tmp_path / "cn.duckdb"
    with DuckDBWriter(str(database)) as writer:
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,total_assets) VALUES ('600519.SS','2026-09-30',1)")
    assert download_mootdx.main([
        "--db-path", str(database), "--fundamentals-only", "--reparse-fundamentals",
        "--start-date", "2026-07-01", "--end-date", "2026-09-30",
    ]) == 1
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT total_assets FROM fundamentals").fetchall() == [(1,)]
        assert writer.conn.execute("SELECT COUNT(*) FROM fundamentals_progress").fetchone() == (0,)


@pytest.mark.parametrize("args", [
    ["--fundamentals-only", "--skip-fundamentals"],
    ["--reparse-fundamentals"],
    ["--fundamentals-only", "--reparse-fundamentals", "--refresh-fundamentals"],
    ["--start-date", "2026-10-01", "--end-date", "2026-09-30"],
    ["--start-date", "bad"],
])
def test_cli_rejects_invalid_intents_before_opening_database(monkeypatch, args):
    monkeypatch.setattr(download_mootdx, "download_all_data", lambda **kwargs: pytest.fail("Invalid CLI must not write"))
    with pytest.raises(SystemExit) as error:
        download_mootdx.main(args)
    assert error.value.code == 2


@pytest.mark.parametrize('skip_ohlcv', [False, True])
@pytest.mark.parametrize('invalid_bar', [False, True])
def test_cli_cannot_accept_xdxr_success_when_requested_ohlcv_is_missing_or_invalid(monkeypatch, tmp_path, skip_ohlcv, invalid_bar):
    import argparse
    from types import SimpleNamespace
    from simtradedata import update_validation

    database = tmp_path / 'cn.duckdb'
    with DuckDBWriter(str(database)) as writer:
        writer.conn.execute('CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)')
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-12-04',true)")
        writer.conn.execute("INSERT INTO stock_metadata(symbol,listed_date) VALUES ('600000.SS','2026-12-01')")
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES ('600000.SS','2026-12-03',1,1.1,.9,1,100,100)")
        if invalid_bar:
            writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES ('600000.SS','2026-12-04',1,.5,.9,1,100,100)")
        writer.conn.execute("INSERT INTO benchmark(date,open,high,low,close,volume,money) VALUES ('2026-12-04',1,1.1,.9,1,100,100)")
        writer.conn.execute("INSERT INTO exrights(symbol,date,bonus_ps) VALUES ('600000.SS','2026-12-04',1)")
    # Exercise both request modes; the current CLI defaults to skipping OHLCV.
    args = SimpleNamespace(db_path=str(database),start_date='2026-12-04',end_date='2026-12-04',
        download_dir=None,skip_fundamentals=True,fundamentals_only=False,reparse_fundamentals=False,
        refresh_fundamentals=False,skip_ohlcv=skip_ohlcv,skip_bonus_fix=True)
    monkeypatch.setattr(argparse.ArgumentParser,'parse_args',lambda self,argv:args)
    monkeypatch.setattr(download_mootdx,'download_all_data',lambda **kwargs:{'failed_units':[]})
    monkeypatch.setattr(update_validation,'completed_session',lambda market, through=None:'2026-12-04')
    assert download_mootdx.main([]) == (0 if skip_ohlcv else 1)


def test_existing_dense_xdxr_history_does_not_hide_new_events(tmp_path):
    with DuckDBWriter(str(tmp_path/'cn.duckdb')) as writer:
        writer.write_exrights('600000.SS', pd.DataFrame({'date':pd.date_range('2026-01-01',periods=4),'bonus_ps':[.123456]*4,'dividend':[.123456]*4}))
        downloader=object.__new__(MootdxDownloader)
        downloader.writer=writer
        downloader.unified_fetcher=FakeUnifiedFetcher()
        downloader.failed_stocks=[]
        downloader._reconnect=lambda:None
        assert downloader.download_stock_data('600000.SS','2026-01-01','2026-06-25',include_ohlcv=False)
        assert writer.conn.execute("SELECT COUNT(*) FROM exrights").fetchone()[0]==5
        assert writer.conn.execute("SELECT bonus_ps FROM exrights WHERE date='2026-01-01'").fetchone()[0]==.123456


def test_xdxr_outage_is_recorded_as_failure_instead_of_empty_history():
    class Unavailable(FakeUnifiedFetcher):
        def fetch_xdxr(self,symbol):
            raise ConnectionError('source unavailable')
    downloader=object.__new__(MootdxDownloader)
    downloader.writer=FakeWriter()
    downloader.unified_fetcher=Unavailable()
    downloader.failed_stocks=[]
    downloader._reconnect=lambda:None
    assert downloader.download_stock_data('600000.SS','2026-01-01','2026-06-25',include_ohlcv=False) is False
    assert downloader.failed_stocks==['600000.SS']


@pytest.mark.parametrize("existing_bonus, expected_bonus, changed", [(0.123456, 0.123456, False), (0.0, 0.1, True)])
def test_xdxr_refresh_preserves_precision_and_replaces_placeholders(tmp_path, existing_bonus, expected_bonus, changed):
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_exrights("600000.SS", pd.DataFrame({"date": ["2026-06-18"], "bonus_ps": [existing_bonus], "dividend": [existing_bonus]}))
        downloader = object.__new__(MootdxDownloader)
        downloader.writer = writer
        downloader.unified_fetcher = FakeUnifiedFetcher()
        downloader.failed_stocks = []
        downloader._reconnect = lambda: None
        assert downloader.download_stock_data("600000.SS", "2026-01-01", "2026-06-25", include_ohlcv=False) is changed
        assert writer.conn.execute("SELECT bonus_ps FROM exrights").fetchone()[0] == expected_bonus


@pytest.mark.parametrize("existing_bonus", [None, 0.0, 0.123456])
def test_xdxr_refresh_invalidates_receipt_only_when_events_are_written(tmp_path, monkeypatch, existing_bonus):
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.conn.execute("CREATE TABLE _bonus_ps_corrections (symbol TEXT PRIMARY KEY, corrected_at TIMESTAMP, fix_count INTEGER)")
        writer.conn.execute("INSERT INTO _bonus_ps_corrections VALUES ('600000.SS',CURRENT_TIMESTAMP,1),('000001.SZ',CURRENT_TIMESTAMP,1)")
        dates = ["2026-01-01"] if existing_bonus is None else ["2026-01-01", "2026-06-18"]
        bonuses = [0.123456] if existing_bonus is None else [0.123456, existing_bonus]
        writer.write_exrights("600000.SS", pd.DataFrame({"date": dates, "bonus_ps": bonuses}))
        downloader = object.__new__(MootdxDownloader)
        downloader.writer = writer
        downloader.unified_fetcher = FakeUnifiedFetcher()
        downloader.failed_stocks = []
        downloader._reconnect = lambda: None
        changed = downloader.download_stock_data("600000.SS", "2026-01-01", "2026-06-25", include_ohlcv=False)
        assert changed is (existing_bonus != 0.123456)
        receipt = writer.conn.execute("SELECT COUNT(*) FROM _bonus_ps_corrections WHERE symbol='600000.SS'").fetchone()[0]
        assert receipt == (0 if changed else 1)
        assert writer.conn.execute("SELECT COUNT(*) FROM _bonus_ps_corrections WHERE symbol='000001.SZ'").fetchone()[0] == 1
        if not changed:
            return

        import baostock as bs
        class Result:
            def __init__(self):
                self.rows = iter([["2026-06-17", "10", "10"], ["2026-06-18", "9.875", "9.875"]])
            def next(self):
                self.row = next(self.rows, None)
                return self.row is not None
            def get_row_data(self):
                return self.row
        monkeypatch.setattr(bs, "login", lambda: None)
        monkeypatch.setattr(bs, "logout", lambda: None)
        monkeypatch.setattr(bs, "query_history_k_data_plus", lambda *args, **kwargs: Result())
        assert downloader.fix_exrights_precision() == 1
        assert writer.conn.execute("SELECT fix_count FROM _bonus_ps_corrections WHERE symbol='600000.SS'").fetchone()[0] == 1
        assert writer.conn.execute("SELECT bonus_ps FROM exrights WHERE date='2026-06-18'").fetchone()[0] == 0.125
        assert writer.conn.execute("SELECT bonus_ps FROM exrights WHERE date='2026-01-01'").fetchone()[0] == 0.123456


@pytest.mark.parametrize("bonus,previous_close,preclose", [(0.055, 10.0, 9.95), (0.005, 10.0, 10.0), (1.2, 61.46, 60.27)])
def test_precision_correction_preserves_dividends_within_quote_rounding(tmp_path, monkeypatch, bonus, previous_close, preclose):
    import baostock as bs
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.write_exrights('600000.SS', pd.DataFrame({'date': ['2026-06-18'], 'bonus_ps': [bonus]}))
        downloader = object.__new__(MootdxDownloader)
        downloader.writer = writer
        class Result:
            def __init__(self):
                self.rows = iter([['2026-06-17', str(previous_close), str(previous_close)], ['2026-06-18', str(preclose), str(preclose)]])
            def next(self):
                self.row = next(self.rows, None)
                return self.row is not None
            def get_row_data(self):
                return self.row
        monkeypatch.setattr(bs, 'login', lambda: None)
        monkeypatch.setattr(bs, 'logout', lambda: None)
        monkeypatch.setattr(bs, 'query_history_k_data_plus', lambda *args, **kwargs: Result())
        assert downloader.fix_exrights_precision() == 0
        assert writer.conn.execute('SELECT bonus_ps FROM exrights').fetchone()[0] == bonus
