"""US reverse splits must survive conversion and database storage."""

from types import SimpleNamespace

import pandas as pd
import pytest

from simtradedata.fetchers.yfinance_fetcher import YFinanceFetcher
from simtradedata.writers.duckdb_writer import DuckDBWriter


def test_failed_split_lookup_preserves_fundamentals(monkeypatch):
    class Ticker:
        quarterly_income_stmt = pd.DataFrame({"income": [1]})
        quarterly_balance_sheet = pd.DataFrame({"equity": [1]})

        @property
        def splits(self):
            raise RuntimeError("rate limited")

    monkeypatch.setattr("simtradedata.fetchers.yfinance_fetcher.yf.Ticker", lambda *a: Ticker())
    fetcher = YFinanceFetcher(rate_limit=0)
    expected = pd.DataFrame({"roe": [10.]})
    monkeypatch.setattr(fetcher, "_compute_fundamentals", lambda *a: expected)
    monkeypatch.setattr(fetcher, "_safe_get_info", lambda *a: {"sharesOutstanding": 100})
    monkeypatch.setattr(fetcher, "_compute_valuation", lambda *a: pytest.fail("unverified splits must not produce valuations"))
    fundamentals, valuation = fetcher.fetch_stock_detail("TEST.US", pd.DataFrame({"close": [100.]}))
    pd.testing.assert_frame_equal(fundamentals, expected)
    assert valuation.empty


def test_split_and_reverse_split_events_survive_storage(monkeypatch):
    actions = pd.DataFrame(
        {"Stock Splits": [4.0, 0.1, 0.0, 0.0], "Dividends": [0.0, 0.0, 0.5, 0.0]},
        index=pd.date_range("2026-01-05", periods=4, tz="America/New_York"),
    )
    monkeypatch.setattr(
        "simtradedata.fetchers.yfinance_fetcher.yf.Ticker",
        lambda symbol: SimpleNamespace(actions=actions),
    )
    frame = YFinanceFetcher(rate_limit=0).fetch_exrights("TEST.US")
    assert len(frame) == 3
    assert frame.allotted_ps.tolist() == pytest.approx([3.0, -0.9, 0.0])
    assert frame.dividend.tolist() == [0.0, 0.0, 0.5]
    with DuckDBWriter(":memory:") as writer:
        writer.write_exrights("TEST.US", frame)
        multipliers = writer.conn.execute(
            "SELECT 1+allotted_ps FROM exrights ORDER BY date"
        ).fetchall()
    assert [r[0] for r in multipliers] == pytest.approx([4.0, 0.1, 1.0])


def test_prices_volume_and_dividends_use_event_date_share_units():
    raw = pd.DataFrame(
        {"Open": [25.0, 26.0, 26.0], "High": [27.0, 28.0, 28.0],
         "Low": [24.0, 25.0, 25.0], "Close": [26.0, 27.0, 27.0],
         "Volume": [400.0, 400.0, 40.0], "Dividends": [0.5, 0.0, 0.0],
         "Stock Splits": [0.0, 4.0, 0.1]},
        index=pd.date_range("2026-01-05", periods=3),
    )
    restored = YFinanceFetcher._unadjust_splits(raw)
    assert restored.Close.tolist() == pytest.approx([10.4, 2.7, 27.0])
    assert restored.Volume.tolist() == pytest.approx([1000.0, 4000.0, 40.0])
    assert restored.Dividends.tolist() == pytest.approx([0.2, 0.0, 0.0])
    assert raw.Close.tolist() == [26.0, 27.0, 27.0]


def test_later_split_is_undone_before_requested_end_filter(monkeypatch):
    requested = {}
    raw = pd.DataFrame(
        {"Open": [25.0, 26.0], "High": [27.0, 28.0], "Low": [24.0, 25.0],
         "Close": [26.0, 27.0], "Adj Close": [25.0, 27.0],
         "Volume": [400.0, 400.0], "Stock Splits": [0.0, 4.0]},
        index=pd.date_range("2026-01-05", periods=2),
    )
    def download(**kwargs):
        requested.update(kwargs)
        return raw
    monkeypatch.setattr("simtradedata.fetchers.yfinance_fetcher.yf.download",download)
    frames,_ = YFinanceFetcher(rate_limit=0).fetch_batch_ohlcv(
        ["TEST.US"],"2026-01-05","2026-01-06")
    frame = frames["TEST.US"]
    assert requested["actions"] is True
    assert requested["end"] > "2026-01-06"
    assert len(frame)==1
    assert frame.close.iloc[0]==pytest.approx(104.0)
    assert frame.volume.iloc[0]==100.0


def test_metadata_accepts_actual_millisecond_first_trade_field(monkeypatch):
    monkeypatch.setattr(
        "simtradedata.fetchers.yfinance_fetcher.yf.Ticker",
        lambda symbol: SimpleNamespace(info={"shortName": "Test company", "firstTradeDateMilliseconds": 1619616600000}),
    )
    metadata = YFinanceFetcher(rate_limit=0).fetch_metadata("TEST.US")
    assert metadata["listed_date"] == "2021-04-28"


def test_unusable_quotes_are_reported_and_do_not_become_execution_bars(monkeypatch):
    dates = pd.date_range("2026-01-05", periods=3)
    raw = pd.DataFrame({"Open": [100., 105., 0.], "High": [101., 101., 100.],
                        "Low": [99., 99., 0.], "Close": [100., 100., 100.],
                        "Volume": [10., 10., 0.], "Stock Splits": 0.}, index=dates)
    monkeypatch.setattr("yfinance.download", lambda **kwargs: raw)
    frames, _ = YFinanceFetcher(rate_limit=0).fetch_batch_ohlcv(["TEST.US"], "2026-01-05", "2026-01-08")
    assert frames["TEST.US"].index.tolist() == [dates[0]]
    assert frames["TEST.US"].attrs["source_invalid_dates"] == ["2026-01-06", "2026-01-07"]


def test_split_on_rejected_quote_still_clears_next_preclose(monkeypatch):
    dates = pd.date_range("2026-01-05", periods=3)
    raw = pd.DataFrame({"Open": [25., 26., 25.], "High": 25., "Low": 25., "Close": 25.,
                        "Volume": 40., "Stock Splits": [0., 4., 0.]}, index=dates)
    monkeypatch.setattr("yfinance.download", lambda **kwargs: raw)
    frames, _ = YFinanceFetcher(rate_limit=0).fetch_batch_ohlcv(["TEST.US"], "2026-01-05", "2026-01-08")
    frame = frames["TEST.US"]
    assert frame.index.tolist() == [dates[0], dates[2]]
    assert pd.isna(frame.preclose.iloc[1])


def test_event_only_row_still_rebases_earlier_prices(monkeypatch):
    dates = pd.date_range("2026-01-05", periods=3)
    raw = pd.DataFrame({"Open": [25., None, 25.], "High": [25., None, 25.],
                        "Low": [25., None, 25.], "Close": [25., None, 25.],
                        "Volume": [40., 0., 40.], "Stock Splits": [0., 4., 0.]}, index=dates)
    monkeypatch.setattr("yfinance.download", lambda **kwargs: raw)
    frames, _ = YFinanceFetcher(rate_limit=0).fetch_batch_ohlcv(["TEST.US"], "2026-01-05", "2026-01-08")
    frame = frames["TEST.US"]
    assert frame.close.tolist() == [100., 25.]
    assert frame.volume.tolist() == [10., 40.]
    assert pd.isna(frame.preclose.iloc[1])
    assert frame.attrs["source_actions"] == [{"date": "2026-01-06", "split": 4., "dividend": 0.}]
    assert frame.attrs["source_invalid_dates"] == []


@pytest.mark.parametrize("export_method", ["full", "delta"])
def test_cash_after_split_during_gap_uses_the_correct_share_unit(tmp_path, export_method):
    dates = pd.to_datetime(["2026-01-05", "2026-01-08"])
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"open": [100., 24.], "close": [100., 24.],
            "high": [100., 24.], "low": [100., 24.], "volume": [10., 40.]}, index=dates))
        writer.write_exrights("TEST.US", pd.DataFrame({"date": pd.to_datetime(["2026-01-06", "2026-01-07"]),
            "allotted_ps": [3., 0.], "bonus_ps": [0., 1.]}))
        writer.write_trade_days(pd.DataFrame({"date": pd.date_range(dates[0], dates[1])}))
        if export_method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-05", "2026-01-08", market="us")
    result = pd.read_parquet(output / "TEST.US.parquet")
    assert result.preclose.iloc[-1] == pytest.approx(24.)


@pytest.mark.parametrize("ratio,price", [(4.0,25.0),(.25,100.0)])
@pytest.mark.parametrize("export_method", ["full","delta"])
def test_event_preclose_is_derived_in_both_exports(tmp_path, monkeypatch, ratio, price, export_method):
    dates=pd.date_range("2026-01-05",periods=2)
    raw=pd.DataFrame({"Open":price,"High":price,"Low":price,"Close":price,
                      "Volume":40.,"Stock Splits":[0.,ratio]},index=dates)
    monkeypatch.setattr("yfinance.download",lambda **kwargs:raw)
    data,_=YFinanceFetcher(rate_limit=0).fetch_batch_ohlcv(["TEST.US"],"2026-01-05","2026-01-07")
    assert pd.isna(data["TEST.US"].loc[dates[1],"preclose"])
    output=tmp_path/"stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path/"us.duckdb")) as writer:
        writer.write_market_data("TEST.US",data["TEST.US"])
        writer.write_exrights("TEST.US",pd.DataFrame({"date":[dates[1]],"allotted_ps":[ratio-1]}))
        writer.write_trade_days(pd.DataFrame({"date":dates}))
        if export_method=="full":
            writer._export_stocks_batch(output,market="us")
        else:
            writer._export_delta_stocks_table(output,"2026-01-05","2026-01-06",market="us")
    exported=pd.read_parquet(output/"TEST.US.parquet")
    event=exported[exported.date==dates[1]].iloc[0]
    assert event.preclose==pytest.approx(price)


@pytest.mark.parametrize("method",["fetch_stock_detail","fetch_valuation_data"])
@pytest.mark.parametrize("ratio,current_shares,current_float",[(4.,400.,240.),(.25,100.,60.)])
def test_valuation_share_basis_is_consistent_across_splits(monkeypatch,method,ratio,current_shares,current_float):
    quarters=pd.to_datetime(["2025-03-31","2025-06-30","2025-09-30","2025-12-31"])
    income=pd.DataFrame([[25.]*4,[250.]*4],index=["Net Income","Total Revenue"],columns=quarters)
    balance=pd.DataFrame([[1000.]*4],index=["Stockholders Equity"],columns=quarters)
    ticker=SimpleNamespace(quarterly_income_stmt=income,quarterly_balance_sheet=balance,
        info={"sharesOutstanding":current_shares,"floatShares":current_float},
        splits=pd.Series([ratio],index=pd.DatetimeIndex(["2026-01-06"],tz="America/New_York")))
    monkeypatch.setattr("yfinance.Ticker",lambda symbol:ticker)
    price=25. if ratio==4. else 100.
    volume=40. if ratio==4. else 10.
    raw=pd.DataFrame({"close":[price*ratio,price],"volume":[volume/ratio,volume]},
                     index=pd.date_range("2026-01-05",periods=2))
    fetcher=YFinanceFetcher(rate_limit=0)
    for history in [raw,raw.iloc[:1]]:
        result=getattr(fetcher,method)("TEST.US",history)
        valuation=result[1] if method=="fetch_stock_detail" else result
        assert valuation.pe_ttm.tolist()==pytest.approx([100.]*len(history))
        assert valuation.pb.tolist()==pytest.approx([10.]*len(history))
        assert valuation.ps_ttm.tolist()==pytest.approx([10.]*len(history))
        assert valuation.turnover_rate.tolist()==pytest.approx([10.]*len(history))
        assert valuation.total_shares.iloc[0]==pytest.approx(current_shares/ratio)
        assert valuation.a_floats.iloc[0]==pytest.approx(current_float/ratio)
def test_common_share_classes_are_not_dropped_from_download_universe(monkeypatch):
    from simtradedata.fetchers.yfinance_fetcher import YFinanceFetcher
    rows = pd.DataFrame({
        "Symbol": ["AAPL", "BRK.A", "BRK.B", "BF.B", "BAC.P", "FOO.WT", "CCZ", "AAP", "File Creation Time: 20261202"],
        "ETF": ["N"] * 9, "Test Issue": ["N"] * 9,
        "Security Name": ["Apple Common Stock", "Berkshire Class A Common Stock", "Berkshire Class B Common Stock",
                          "Brown Forman Class B Common Stock", "Depositary Shares Representing Preferred Stock",
                          "Foo Warrants", "Comcast Corporation ZONES", "Advance Auto Parts Inc.", ""],
    })
    monkeypatch.setattr(pd, "read_csv", lambda *args, **kwargs: rows)
    assert YFinanceFetcher().fetch_stock_list() == ["AAPL.US", "BRK-A.US", "BRK-B.US", "BF-B.US", "AAP.US"]
