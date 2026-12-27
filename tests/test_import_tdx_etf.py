"""Tests for ETF support in TDX binary importer."""

import importlib
import struct

import pytest
import pandas as pd

import scripts.import_tdx_day as import_tdx_day

from scripts.import_tdx_day import (
    RECORD_FORMAT,
    is_stock_code,
    parse_tdx_day_file,
)


@pytest.mark.parametrize('symbol',['000001.SZ','159919.SZ'])
@pytest.mark.parametrize('full_import',[False,True])
def test_import_does_not_restore_pre_listing_or_post_exit_records(tmp_path,symbol,full_import):
    importer = import_tdx_day.TdxDayImporter(str(tmp_path/'cn.duckdb'),full_import=full_import)
    try:
        importer.writer.conn.execute("INSERT INTO stock_metadata(symbol,listed_date,de_listed_date) VALUES (?,'2026-12-01','2026-12-03')",[symbol])
        frame = pd.DataFrame({'date':pd.to_datetime(['2026-11-30','2026-12-01','2026-12-02','2026-12-03']),
                              'open':1.,'high':1.1,'low':.9,'close':1.,'volume':100,'money':100.})
        assert importer.import_stock(symbol,frame)==2
        assert [str(row[0]) for row in importer.writer.conn.execute('SELECT date FROM stocks ORDER BY date').fetchall()]==['2026-12-01','2026-12-02']
    finally:
        importer.writer.close()


def _make_record(date_int, open_p, high, low, close, amount, volume):
    """Build a single TDX binary record for testing."""
    return struct.pack(RECORD_FORMAT, date_int, open_p, high, low, close, amount, volume, 0)


@pytest.mark.unit
class TestIsStockCodeEtf:
    """is_stock_code should accept ETF filenames."""

    def test_sh_etf(self):
        assert is_stock_code("sh510050.day") is True

    def test_sz_etf(self):
        assert is_stock_code("sz159919.day") is True

    def test_sh_lof(self):
        assert is_stock_code("sh500018.day") is True

    def test_sz_lof(self):
        assert is_stock_code("sz161039.day") is True

    def test_sh_stock(self):
        assert is_stock_code("sh600000.day") is True

    def test_sz_stock(self):
        assert is_stock_code("sz000001.day") is True

    def test_sh_index_rejected(self):
        assert is_stock_code("sh000001.day") is False

    def test_sz_index_rejected(self):
        assert is_stock_code("sz399001.day") is False


@pytest.mark.unit
class TestParseTdxDayFileEtf:
    """parse_tdx_day_file should apply correct divisor for ETFs."""

    def test_stock_default_divisor(self):
        data = _make_record(20250101, 1050, 1100, 1000, 1080, 1e8, 500000)
        df = parse_tdx_day_file(data)
        assert len(df) == 1
        assert df.iloc[0]["close"] == pytest.approx(10.80)
        assert df.iloc[0]["open"] == pytest.approx(10.50)

    def test_etf_divisor_1000(self):
        data = _make_record(20250101, 1050, 1100, 1000, 1080, 1e8, 500000)
        df = parse_tdx_day_file(data, price_divisor=1000.0)
        assert len(df) == 1
        assert df.iloc[0]["close"] == pytest.approx(1.080)
        assert df.iloc[0]["open"] == pytest.approx(1.050)

@pytest.mark.unit
class TestParseTdxDayFileHistoryStart:
    """parse_tdx_day_file honors the optional SIMTRADE_CN_HISTORY_START trim."""

    @pytest.fixture(autouse=True)
    def _cleanup_env(self, monkeypatch):
        yield
        monkeypatch.delenv("SIMTRADE_CN_HISTORY_START", raising=False)
        importlib.reload(import_tdx_day)

    def test_full_history_without_env(self, monkeypatch):
        monkeypatch.delenv("SIMTRADE_CN_HISTORY_START", raising=False)
        importlib.reload(import_tdx_day)
        data = _make_record(19901219, 100, 110, 90, 105, 1e7, 100000)
        df = import_tdx_day.parse_tdx_day_file(data)
        assert len(df) == 1
        assert df.iloc[0]["date"] == pd.Timestamp("1990-12-19")

    def test_pre_history_rows_skipped(self, monkeypatch):
        monkeypatch.setenv("SIMTRADE_CN_HISTORY_START", "2005-04-08")
        importlib.reload(import_tdx_day)
        data = (
            _make_record(19901219, 100, 110, 90, 105, 1e7, 100000)
            + _make_record(20050407, 100, 110, 90, 105, 1e7, 100000)
            + _make_record(20050408, 100, 110, 90, 105, 1e7, 100000)
        )
        df = import_tdx_day.parse_tdx_day_file(data)
        assert len(df) == 1
        assert df.iloc[0]["date"] == pd.Timestamp("2005-04-08")

    def test_post_history_rows_kept(self, monkeypatch):
        monkeypatch.setenv("SIMTRADE_CN_HISTORY_START", "2005-04-08")
        importlib.reload(import_tdx_day)
        data = _make_record(20260101, 100, 110, 90, 105, 1e7, 100000)
        df = import_tdx_day.parse_tdx_day_file(data)
        assert len(df) == 1
        assert df.iloc[0]["date"] == pd.Timestamp("2026-01-01")


def test_incremental_public_import_refreshes_restricted_rows_only(tmp_path):
    from simtradedata.source_policy import ensure_daily_sources, github_sources
    importer = import_tdx_day.TdxDayImporter(str(tmp_path / 'cn.duckdb'))
    try:
        frame = pd.DataFrame({'date': pd.to_datetime(['2026-12-08', '2026-12-09']),
                              'open': 1., 'high': 1., 'low': 1., 'close': 1., 'volume': 100, 'money': 100.})
        importer.import_stock('301661.SZ', frame)
        ensure_daily_sources(importer.writer.conn)
        importer.writer.conn.execute("INSERT INTO daily_sources VALUES ('301661.SZ','2026-12-08','hithink',CURRENT_TIMESTAMP,FALSE)")
        frame['close'] = 2.
        frame['high'] = 2.
        assert importer.import_stock('301661.SZ', frame) == 1
        assert importer.writer.conn.execute('SELECT close FROM stocks ORDER BY date').fetchall() == [(2.,), (1.,)]
        with github_sources(importer.writer.conn):
            assert importer.writer.conn.execute('SELECT COUNT(*) FROM stocks').fetchone()[0] == 2
        assert importer.import_stock('301661.SZ', frame) == 0
    finally:
        importer.writer.close()
