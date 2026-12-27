import pandas as pd
import pytest
from baostock.data.resultset import ResultData

import scripts.download_efficient as download_efficient
from scripts.download_efficient import EfficientBaoStockDownloader


class FakeWriter:
    def __init__(self):
        self.valuation_writes = []
        self.status_writes = []

    def get_max_date(self, table, symbol=None):
        return None

    def begin(self):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass

    def write_valuation(self, symbol, df):
        self.valuation_writes.append((symbol, df.copy()))

    def write_stock_status(self, date, status_type, symbols):
        self.status_writes.append((date, status_type, symbols))


class FakeFetcher:
    def fetch_unified_daily_data(self, symbol, start_date, end_date):
        return pd.DataFrame(
            {
                "date": ["2026-06-24"],
                "peTTM": [10.0],
                "isST": [0],
                "tradestatus": [1],
            }
        )


class FakeSplitter:
    def __init__(self, split_data):
        self._split_data = split_data

    def split_data(self, df):
        return self._split_data


def make_valuation_only_downloader(split_data):
    downloader = EfficientBaoStockDownloader.__new__(EfficientBaoStockDownloader)
    downloader.valuation_only = True
    downloader.skip_metadata = True
    downloader.status_cache = {}
    downloader.failed_stocks = []
    downloader.writer = FakeWriter()
    downloader.unified_fetcher = FakeFetcher()
    downloader.data_splitter = FakeSplitter(split_data)
    downloader._metadata_blocks_missing = lambda symbol: False
    return downloader


def test_valuation_only_batch_counts_written_valuation_as_updated():
    valuation = pd.DataFrame(
        {"pe_ttm": [10.0]},
        index=pd.to_datetime(["2026-06-24"]),
    )
    status = pd.DataFrame(
        {"date": ["2026-06-24"], "isST": [0], "tradestatus": [1]}
    )
    downloader = make_valuation_only_downloader(
        {"valuation": valuation, "status": status}
    )

    result = downloader.download_batch(
        ["000001.SZ"],
        "2015-01-01",
        "2026-06-24",
    )

    assert result == [{"stock_code": "000001.SZ"}]
    assert len(downloader.writer.valuation_writes) == 1
    assert downloader.status_cache["000001.SZ"].equals(status)


def test_valuation_only_downloads_single_missing_target_day():
    valuation = pd.DataFrame(
        {"pe_ttm": [10.0]},
        index=pd.to_datetime(["2026-06-24"]),
    )
    downloader = make_valuation_only_downloader(
        {"valuation": valuation, "status": pd.DataFrame()}
    )
    downloader.writer.get_max_date = lambda table, symbol=None: "2026-06-23"

    result = downloader.download_stock_data(
        "000001.SZ",
        "2015-01-01",
        "2026-06-24",
    )

    assert result == {"stock_code": "000001.SZ"}
    assert len(downloader.writer.valuation_writes) == 1


def test_valuation_only_batch_does_not_count_empty_split_as_updated():
    downloader = make_valuation_only_downloader(
        {
            "valuation": pd.DataFrame(),
            "status": pd.DataFrame(),
        }
    )

    result = downloader.download_batch(
        ["000001.SZ"],
        "2015-01-01",
        "2026-06-24",
    )

    assert result == []
    assert downloader.writer.valuation_writes == []
    assert downloader.status_cache == {}


def test_status_aggregation_groups_symbols_by_date_once():
    downloader = make_valuation_only_downloader({})
    downloader.status_cache = {
        "000001.SZ": pd.DataFrame(
            {
                "date": ["2026-06-23", "2026-06-24"],
                "isST": ["1", "0"],
                "tradestatus": ["1", "0"],
            }
        ),
        "600000.SS": pd.DataFrame(
            {
                "date": ["2026-06-23", "2026-06-24"],
                "isST": ["1", "0"],
                "tradestatus": ["0", "1"],
            }
        ),
    }

    downloader.aggregate_and_write_status()

    assert downloader.writer.status_writes == [
        ("20260623", "ST", ["000001.SZ", "600000.SS"]),
        ("20260624", "HALT", ["000001.SZ"]),
        ("20260623", "HALT", ["600000.SS"]),
    ]


def test_refresh_daily_stock_status_writes_target_day_halt_and_st(monkeypatch):
    class FakeResult(ResultData):
        def __init__(self):
            super().__init__()
            self.error_code = "0"
            self.fields = ["code", "tradeStatus", "code_name"]
            self.data = [
                ["sz.000524", "0", "岭南控股"],
                ["sz.000638", "1", "*ST万方"],
                ["sh.600000", "1", "浦发银行"],
            ]

    monkeypatch.setattr(
        download_efficient.bs,
        "query_all_stock",
        lambda day: FakeResult(),
    )
    downloader = make_valuation_only_downloader({})

    downloader.refresh_daily_stock_status("2026-06-25")

    assert downloader.writer.status_writes == [
        ("20260625", "HALT", ["000524.SZ"]),
        ("20260625", "ST", ["000638.SZ"]),
    ]


def test_refresh_daily_stock_status_clears_empty_target_day_status(monkeypatch):
    class FakeResult(ResultData):
        def __init__(self):
            super().__init__()
            self.error_code = "0"
            self.fields = ["code", "tradeStatus", "code_name"]
            self.data = [
                ["sz.000524", "1", "岭南控股"],
                ["sh.600000", "1", "浦发银行"],
            ]

    monkeypatch.setattr(
        download_efficient.bs,
        "query_all_stock",
        lambda day: FakeResult(),
    )
    downloader = make_valuation_only_downloader({})

    downloader.refresh_daily_stock_status("2026-06-25")

    assert downloader.writer.status_writes == [
        ("20260625", "HALT", []),
        ("20260625", "ST", []),
    ]


@pytest.mark.parametrize('status_error', [False, True])
@pytest.mark.parametrize('skip_metadata', [False, True])
def test_entrypoint_preserves_calendar_flags_and_reports_stage_errors(tmp_path, monkeypatch, status_error, skip_metadata):
    import duckdb
    from types import SimpleNamespace
    from simtradedata import update_validation
    from simtradedata.utils import sampling

    closed = []
    with duckdb.connect() as conn:
        conn.execute('CREATE TABLE index_constituents(index_code VARCHAR,date VARCHAR)')
        conn.execute('CREATE TABLE stock_metadata(blocks VARCHAR)')
        writer = SimpleNamespace(conn=conn, get_sampled_dates=lambda:[],
            get_stock_pool=lambda:['000001.SZ'], get_existing_stocks=lambda table:['000001.SZ'],
            get_max_date=lambda table:'2026-12-05', write_trade_days=lambda frame:None,
            write_benchmark=lambda frame:None, close=lambda:closed.append(True))
        calendar = pd.DataFrame({'calendar_date':['2026-12-04','2026-12-05'],'is_trading_day':['1','0']})
        fetcher = SimpleNamespace(login=lambda:None, logout=lambda:None,
            fetch_trade_calendar=lambda *args:calendar, fetch_index_data=lambda *args:pd.DataFrame({'close':[1]}))
        status_calls = []
        def status(day):
            status_calls.append(day)
            if status_error:
                raise RuntimeError('status provider failed')
        def lifecycle(pool):
            assert status_calls == ['2026-12-05']
            return {'updated':0,'failed_units':[]}
        downloader = SimpleNamespace(writer=writer, unified_fetcher=fetcher, standard_fetcher=fetcher,
            skip_metadata=skip_metadata, status_cache={}, failed_stocks=[], refresh_daily_stock_status=status,
            refresh_stale_lifecycle=lifecycle)
        monkeypatch.setattr(download_efficient,'EfficientBaoStockDownloader',lambda **kwargs:downloader)
        monkeypatch.setattr(download_efficient,'DEFAULT_DB_PATH',str(tmp_path/'cn.duckdb'))
        monkeypatch.setattr(download_efficient,'LOCK_FILE',str(tmp_path/'lock'))
        monkeypatch.setattr(download_efficient,'END_DATE','2026-12-05')
        monkeypatch.setattr(sampling,'generate_monthly_start_dates',lambda *args:[])
        monkeypatch.setattr(sampling,'generate_monthly_end_dates',lambda *args:[])
        def accept(root, scopes, failures, **kwargs):
            assert closed
            assert any(row['dataset']=='calendar' for row in scopes)
            assert conn.execute('SELECT is_trading_day FROM exchange_calendar ORDER BY date').fetchall()==[(True,),(False,)]
            if status_error:
                assert failures==[{'unit':'stock_status','detail':'status provider failed'}]
                raise update_validation.UpdateValidationError('stage failed')
            assert not failures
        monkeypatch.setattr(update_validation,'require_updates',accept)
        if status_error:
            with pytest.raises(update_validation.UpdateValidationError):
                download_efficient.download_all_data(skip_fundamentals=True,skip_metadata=skip_metadata,start_date='2026-12-04')
        else:
            download_efficient.download_all_data(skip_fundamentals=True,skip_metadata=skip_metadata,start_date='2026-12-04')


def test_stale_stock_lifecycle_is_refreshed_even_in_valuation_only_mode(tmp_path):
    from types import SimpleNamespace
    from simtradedata.writers.duckdb_writer import DuckDBWriter
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,close) VALUES ('000004.SZ','2026-07-13',1), ('000001.SZ','2026-12-04',1)")
        writer.conn.execute("INSERT INTO stock_metadata(symbol,de_listed_date,blocks) VALUES ('000004.SZ','2900-01-01','industry'), ('000001.SZ','2900-01-01','industry')")
        basic = pd.DataFrame([{'code':'sz.000004', 'code_name':'国华退', 'ipoDate':'1991-01-14', 'outDate':'2026-07-14', 'type':'1', 'status':'0'}])
        calls = []
        downloader = EfficientBaoStockDownloader.__new__(EfficientBaoStockDownloader)
        downloader.writer = writer
        downloader.valuation_only = True
        downloader.standard_fetcher = SimpleNamespace(fetch_stock_basic=lambda symbol: calls.append(symbol) or basic)
        result = downloader.refresh_stale_lifecycle(['000004.SZ', '000001.SZ'])
        assert calls == ['000004.SZ']
        assert result['updated'] == 1 and not result['failed_units']
        assert writer.conn.execute("SELECT de_listed_date,blocks,listing_status FROM stock_metadata WHERE symbol='000004.SZ'").fetchone() == ('2026-07-14','industry','0')
        assert writer.conn.execute('SELECT COUNT(*) FROM stocks').fetchone()[0] == 2
        downloader.refresh_stale_lifecycle(['000004.SZ', '000001.SZ'])
        assert calls == ['000004.SZ']


@pytest.mark.parametrize('halt_day', ['20261204','2026-12-04','20261203',None])
def test_stale_listed_stock_accepts_only_verified_target_day_halt(tmp_path, halt_day):
    from types import SimpleNamespace
    from simtradedata.writers.duckdb_writer import DuckDBWriter
    with DuckDBWriter(str(tmp_path/'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,close) VALUES ('000004.SZ','2026-12-03',1),('000001.SZ','2026-12-04',1)")
        writer.conn.execute("INSERT INTO stock_metadata(symbol,listing_status) VALUES ('000004.SZ','1')")
        if halt_day:
            writer.write_stock_status(halt_day,'HALT',['000004.SZ'])
        downloader = EfficientBaoStockDownloader.__new__(EfficientBaoStockDownloader)
        downloader.writer = writer
        basic = pd.DataFrame([{'code':'sz.000004','code_name':'国华','ipoDate':'1991-01-14','outDate':'','type':'1','status':'1'}])
        downloader.standard_fetcher = SimpleNamespace(fetch_stock_basic=lambda symbol:basic)
        result = downloader.refresh_stale_lifecycle(['000004.SZ','000001.SZ'])
        assert bool(result['failed_units']) == (halt_day not in {'20261204','2026-12-04'})
        assert result['updated'] == 0
        assert writer.conn.execute("SELECT de_listed_date,listing_status FROM stock_metadata WHERE symbol='000004.SZ'").fetchone() == (None,'1')
        assert writer.conn.execute('SELECT COUNT(*) FROM stocks').fetchone()[0] == 2


@pytest.mark.parametrize('code,out', [('sz.000999','2026-07-14'), ('sz.000004','2026-07-13')])
def test_stale_lifecycle_rejects_wrong_identity_or_conflicting_market_bars(tmp_path, code, out):
    from types import SimpleNamespace
    from simtradedata.writers.duckdb_writer import DuckDBWriter
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,close) VALUES ('000004.SZ','2026-07-13',1), ('000001.SZ','2026-12-04',1)")
        writer.conn.execute("INSERT INTO stock_metadata(symbol,de_listed_date) VALUES ('000004.SZ','2900-01-01')")
        downloader = EfficientBaoStockDownloader.__new__(EfficientBaoStockDownloader)
        downloader.writer = writer
        downloader.standard_fetcher = SimpleNamespace(fetch_stock_basic=lambda symbol: pd.DataFrame([{
            'code':code,'code_name':'退市','ipoDate':'1991-01-14','outDate':out,'type':'1','status':'0'}]))
        result = downloader.refresh_stale_lifecycle(['000004.SZ'])
        assert result['updated'] == 0 and result['failed_units']
        assert writer.conn.execute("SELECT de_listed_date FROM stock_metadata WHERE symbol='000004.SZ'").fetchone()[0] == '2900-01-01'


def test_valuation_only_repairs_new_listing_metadata_and_preserves_blocks(tmp_path):
    from types import SimpleNamespace
    from simtradedata.writers.duckdb_writer import DuckDBWriter
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stock_metadata(symbol,blocks) VALUES ('301661.SZ','{\"zjhhy\":\"制造业\"}')")
        downloader = make_valuation_only_downloader({
            'valuation': pd.DataFrame({'pe_ttm':[10.]}, index=pd.to_datetime(['2026-12-25'])),
            'status': pd.DataFrame(),
        })
        downloader.writer = writer
        downloader.skip_metadata = False
        basic = pd.DataFrame([{'code':'sz.301661','code_name':'猎奇智能','ipoDate':'2026-12-08','outDate':'','type':'1','status':'1'}])
        downloader.standard_fetcher = SimpleNamespace(fetch_stock_basic=lambda symbol: basic)
        result = downloader.download_stock_data('301661.SZ','2015-01-01','2026-12-25')
        assert result == {'stock_code':'301661.SZ'}
        row = writer.conn.execute("SELECT stock_name,listed_date,de_listed_date,security_type,listing_status,blocks FROM stock_metadata WHERE symbol='301661.SZ'").fetchone()
        assert row == ('猎奇智能','2026-12-08',None,'1','1','{"zjhhy":"制造业"}')
