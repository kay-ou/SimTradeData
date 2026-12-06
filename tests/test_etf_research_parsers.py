# -*- coding: utf-8 -*-
"""验证补采数据的代码、日期、价格口径和历史公布时序。"""
import json

import numpy as np
import pandas as pd
import pytest

from functools import partial
from simtradedata.fetchers import etf_research_parsers as parsers

CUTOFF = pd.Timestamp("2026-11-26")
nav_frame = partial(parsers.nav_frame, cutoff=CUTOFF)
yahoo_frame = partial(parsers.yahoo_frame, cutoff=CUTOFF)
reports_frame = partial(parsers.reports_frame, cutoff=CUTOFF)
share_history = partial(parsers.share_history, cutoff=CUTOFF)
nasdaq_total_return = partial(parsers.nasdaq_total_return, cutoff=CUTOFF)
market_frame = partial(parsers.market_frame, cutoff=CUTOFF)
h10_frame = parsers.h10_frame
profile_fields = parsers.profile_fields


def nav_source():
    timestamp = int(pd.Timestamp("2020-01-02", tz="Asia/Shanghai").timestamp() * 1000)
    return (
        'var fS_code="513100"; var Data_netWorthTrend='
        + json.dumps([dict(x=timestamp, y=1.5, equityReturn=1, unitMoney="")])
        + "; var Data_ACWorthTrend="
        + json.dumps([[timestamp, 2.0]])
        + ";"
    )


def test_nav_uses_china_date_and_does_not_invent_publication_time():
    frame = nav_frame(nav_source(), "513100")
    assert frame.date.iloc[0] == pd.Timestamp("2020-01-02")
    assert frame.published_at.isna().all() and not frame.signal_eligible.any()
    assert frame.unit_nav.iloc[0] != frame.cumulative_nav.iloc[0]
    with pytest.raises(ValueError):
        nav_frame(nav_source(), "513500")


def money_market_source():
    stamp = int(pd.Timestamp("2020-01-02", tz="Asia/Shanghai").timestamp() * 1000)
    return ('var fS_code="159001"; var ishb=true; '
            'var Data_millionCopiesIncome=' + json.dumps([[stamp, 0.25]]) + '; '
            'var Data_sevenDaysYearIncome=' + json.dumps([[stamp, 0.95]]) + ';')


def test_money_market_preserves_yield_units_without_inventing_nav():
    frame = parsers.money_market_frame(money_market_source(), "159001", CUTOFF)
    assert frame.date.tolist() == [pd.Timestamp("2020-01-02")]
    assert frame.income_per_10000.iloc[0] == 0.25
    assert frame.seven_day_annualized_pct.iloc[0] == 0.95
    assert "unit_nav" not in frame and "cumulative_nav" not in frame
    assert frame.published_at.isna().all() and not frame.signal_eligible.any()


@pytest.mark.parametrize("replacement", ["false", '"true"'])
def test_money_market_requires_explicit_source_type(replacement):
    with pytest.raises(ValueError):
        parsers.money_market_frame(money_market_source().replace("ishb=true", "ishb=" + replacement), "159001", CUTOFF)


def test_money_market_rejects_wrong_identity_and_invalid_income():
    with pytest.raises(ValueError):
        parsers.money_market_frame(money_market_source(), "159003", CUTOFF)
    with pytest.raises(ValueError):
        parsers.money_market_frame(money_market_source().replace("0.25", '"Infinity"'), "159001", CUTOFF)


def test_missing_fund_page_and_empty_market_are_distinct_from_identity_mismatch():
    with pytest.raises(parsers.SourceUnavailable, match="页面"):
        nav_frame('<html><title>页面未找到 - 东方财富网</title></html>', "159917")
    with pytest.raises(parsers.SourceUnavailable, match="无行情"):
        market_frame({"data": None}, "159522")
    with pytest.raises(ValueError, match="标识不一致") as error:
        market_frame({"data": {"code": "159001"}}, "159522")
    assert not isinstance(error.value, parsers.SourceUnavailable)


def test_daily_validation_rejects_null_dates_before_cutoff_filtering():
    frame = pd.DataFrame({"date": ["2020-01-02", None], "close": [1.0, 2.0]})
    with pytest.raises(ValueError, match="日期"):
        parsers.clean_daily(frame, ["close"], CUTOFF)
    frame.loc[1, "date"] = "2026-11-27"
    assert len(parsers.clean_daily(frame, ["close"], CUTOFF)) == 1


def test_profile_handles_source_omitted_cell_end_tags():
    text = """<table><tr><th>基金代码</th><td>513100<th>份额规模</th><td>96.8461亿份</td></tr>
    <tr><th>业绩比较基准</th><td>总收益指数</td><th>跟踪标的</th><td>纳指</td></tr></table>"""
    fields = profile_fields(text)
    assert fields["基金代码"] == "513100"
    assert fields["份额规模"] == "96.8461亿份"


def test_yahoo_uses_session_close_not_bar_open_timestamp_and_excludes_future():
    stamps = [
        int(pd.Timestamp(day + " 14:30", tz="UTC").timestamp())
        for day in ["2026-11-24", "2026-11-25", "2026-11-27"]
    ]
    payload = dict(
        chart=dict(
            result=[
                dict(
                    meta=dict(
                        symbol="^NDX",
                        longName="NASDAQ 100",
                        currency="USD",
                        exchangeTimezoneName="America/New_York",
                        exchangeName="NASDAQ",
                        instrumentType="INDEX",
                    ),
                    timestamp=stamps,
                    indicators=dict(quote=[dict(close=[100, 101, 102])]),
                )
            ]
        )
    )
    frame, _ = yahoo_frame(payload, "^NDX", "NASDAQ 100", "index")
    assert len(frame) == 2
    assert frame.date.tolist() == [pd.Timestamp("2026-11-24"), pd.Timestamp("2026-11-25")]
    assert frame.available_at.iloc[0] == pd.Timestamp("2026-11-24 21:00", tz="UTC")
    assert frame.available_at.iloc[0] > frame.bar_timestamp_utc.iloc[0]
    with pytest.raises(ValueError):
        yahoo_frame(payload, "^GSPC", "S&P 500", "index")


def test_h10_year_boundary_uses_real_release_date_and_delays_availability():
    text = """Release Date: January 5, 2026
    <table><tr><th>COUNTRY</th><th>CURRENCY</th><th>Dec. 31</th><th>Jan. 1</th><th>Jan. 2</th></tr>
    <tr><th>CHINA, P.R.</th><td>YUAN</td><td>7.0</td><td>ND</td><td>7.1</td></tr></table>"""
    frame = h10_frame(text, "20260105")
    assert frame.date.tolist() == [
        pd.Timestamp("2025-12-31"),
        pd.Timestamp("2026-01-02"),
    ]
    assert frame.available_at.iloc[0] == pd.Timestamp("2026-01-06 05:00", tz="UTC")
    assert (
        frame.available_at > frame.publication_date.dt.tz_localize("America/New_York")
    ).all()
    with pytest.raises(ValueError):
        h10_frame(text, "20260106")


@pytest.mark.parametrize("rate", ["Infinity", "-Infinity", "NaN"])
def test_h10_rejects_nonfinite_rates(rate):
    text = f"""Release Date: January 5, 2026
        <table><tr><th>COUNTRY</th><th>CURRENCY</th><th>Jan. 2</th></tr>
        <tr><td>CHINA, P.R.</td><td>YUAN</td><td>{rate}</td></tr></table>"""
    with pytest.raises(ValueError, match="H10"):
        h10_frame(text, "20260105")


@pytest.mark.parametrize("notice_ids", [["same", "same"], ["valid", None], ["valid", " "]])
def test_report_pagination_requires_distinct_nonmissing_notice_ids(notice_ids):
    payload = {"TotalCount": 2, "Data": [{"FUNDCODE": "513100", "ID": identifier,
        "TITLE": "季度报告", "PUBLISHDATE": "2026-11-01"} for identifier in notice_ids]}
    with pytest.raises(ValueError):
        reports_frame(payload, "513100")


def test_reports_reject_missing_dates_before_cutoff_filtering():
    payload = {"TotalCount": 2, "Data": [{"FUNDCODE": "513100", "ID": str(index),
        "TITLE": "季度报告", "PUBLISHDATE": day} for index, day in enumerate(["2026-11-01", None])]}
    with pytest.raises(ValueError, match="日期"):
        reports_frame(payload, "513100")


def test_h10_rejects_duplicate_observations_within_one_release():
    text = """Release Date: January 5, 2026
        <table><tr><th>COUNTRY</th><th>CURRENCY</th><th>Jan. 2</th><th>Jan. 2</th></tr>
        <tr><td>CHINA, P.R.</td><td>YUAN</td><td>7.0</td><td>7.1</td></tr></table>"""
    with pytest.raises(ValueError, match="重复"):
        h10_frame(text, "20260105")


@pytest.mark.parametrize("shares,assets", [("Infinity", "1"), ("1", "Infinity")])
def test_share_signals_reject_nonfinite_scale(shares, assets):
    html = f"""<table><tr><th>日期</th><th>期间申购（亿份）</th><th>期间赎回（亿份）</th>
        <th>期末总份额（亿份）</th><th>期末净资产（亿元）</th><th>净资产变动率</th></tr>
        <tr><td>2020-03-31</td><td>---</td><td>---</td><td>{shares}</td><td>{assets}</td><td>---</td></tr></table>"""
    reports = pd.DataFrame({"title": ["2020年第一季度报告"], "available_at": [pd.Timestamp("2020-04-29", tz="UTC")], "notice_id": ["one"]})
    with pytest.raises(ValueError, match="非有限"):
        share_history("var gmbd_apidata={content:" + json.dumps(html) + "};", reports, "513100")


@pytest.mark.parametrize("day", ["2026-12-31", "invalid"])
def test_share_history_outside_cutoff_is_empty_but_invalid_dates_fail(day):
    html = f"""<table><tr><th>日期</th><th>期间申购（亿份）</th><th>期间赎回（亿份）</th>
        <th>期末总份额（亿份）</th><th>期末净资产（亿元）</th><th>净资产变动率</th></tr>
        <tr><td>{day}</td><td>---</td><td>---</td><td>1</td><td>1</td><td>---</td></tr></table>"""
    text = "var gmbd_apidata={content:" + json.dumps(html) + "};"
    if day == "invalid":
        with pytest.raises(ValueError):
            share_history(text, pd.DataFrame(), "513100")
    else:
        frame = share_history(text, pd.DataFrame(), "513100")
        assert frame.empty
        assert str(frame.date.dtype) == "datetime64[ns]"
        assert str(frame.available_at.dtype) == "datetime64[ns, UTC]"


def test_unadjusted_market_rejects_duplicate_or_impossible_prices():
    source = dict(
        data=dict(
            code="513100", name="纳指ETF", klines=["2020-01-02,1,1.1,1.2,0.9,100,1000"]
        )
    )
    frame, _ = market_frame(source, "513100")
    np.testing.assert_allclose(frame.close, [1.1])
    source["data"]["klines"] *= 2
    with pytest.raises(ValueError):
        market_frame(source, "513100")
    source["data"]["klines"] = ["2020-01-02,1,1.1,1.0,0.9,100,1000"]
    with pytest.raises(ValueError, match="OHLC"):
        market_frame(source, "513100")


@pytest.mark.parametrize("shares,assets", [("0", "0.00"), ("---", "0.00")])
def test_explicit_zero_scale_is_retained_without_share_signals(shares, assets):
    html = """<table><tr><th>日期</th><th>期间申购（亿份）</th><th>期间赎回（亿份）</th>
    <th>期末总份额（亿份）</th><th>期末净资产（亿元）</th><th>净资产变动率</th></tr>
    <tr><td>2020-03-31</td><td>---</td><td>---</td><td>""" + shares + "</td><td>" + assets + "</td><td>---</td></tr></table>"
    reports = pd.DataFrame({
        "title": ["2020年第一季度报告"],
        "available_at": [pd.Timestamp("2020-04-29", tz="UTC")],
        "notice_id": ["notice"],
    })
    frame = share_history("var gmbd_apidata={content:" + json.dumps(html) + "};", reports, "513100")
    assert frame.net_assets_100m_cny.iloc[0] == 0
    if shares == "0":
        assert frame.total_shares_100m.iloc[0] == 0
    else:
        assert pd.isna(frame.total_shares_100m.iloc[0])
    assert not frame.signal_eligible.any()
    with pytest.raises(ValueError, match="负"):
        share_history("var gmbd_apidata={content:" + json.dumps(html.replace("<td>0.00</td>", "<td>-1</td>")) + "};", reports, "513100")


def test_historical_shares_preserve_missing_values_without_fabricating_zero_flow():
    html = """<table><tr><th>日期</th><th>期间申购（亿份）</th><th>期间赎回（亿份）</th>
    <th>期末总份额（亿份）</th><th>期末净资产（亿元）</th><th>净资产变动率</th></tr>
    <tr><td>2013-04-25</td><td>---</td><td>---</td><td>2.68</td><td>---</td><td>---</td></tr></table>"""
    text = "var gmbd_apidata={content:" + json.dumps(html) + "};"
    reports = pd.DataFrame(
        dict(
            title=[],
            available_at=pd.Series([], dtype="datetime64[ns, UTC]"),
            notice_id=[],
        )
    )
    frame = share_history(text, reports, "513100")
    assert frame.total_shares_100m.iloc[0] == 2.68
    assert (
        frame.subscriptions_100m.isna().all() and frame.net_assets_100m_cny.isna().all()
    )
    assert not frame.signal_eligible.any()


def test_share_footnotes_are_preserved_without_treating_aggregate_as_etf_shares():
    html = """<table><tr><th>日期</th><th>期间申购（亿份）</th><th>期间赎回（亿份）</th>
    <th>期末总份额（亿份）</th><th>期末净资产（亿元）</th><th>净资产变动率</th></tr>
    <tr><td>2020-03-31</td><td>---</td><td>---</td><td>2.53*</td><td>---</td><td>---</td></tr>
    <tr><td colspan="6">说明：* 表示该日数据为货币ETF和货币B的份额之和。</td></tr>
    <tr><td colspan="6">* 表示该日数据为货币ETF和货币B的净资产之和。</td></tr></table>"""
    reports = pd.DataFrame({"title": ["2020年第一季度报告"], "available_at": [pd.Timestamp("2020-04-29", tz="UTC")], "notice_id": ["one"]})
    frame = share_history("var gmbd_apidata={content:" + json.dumps(html) + "};", reports, "159005")
    assert len(frame) == 1 and frame.date.iloc[0] == pd.Timestamp("2020-03-31")
    assert frame.source_aggregate.iloc[0]
    assert pd.isna(frame.total_shares_100m.iloc[0])
    assert not frame.signal_eligible.any()
    assert "份额之和" in frame.precision_note.iloc[0]


def test_nasdaq_trade_date_label_is_not_shifted_to_previous_us_date():
    stamp = int(pd.Timestamp("2020-01-02", tz="UTC").timestamp() * 1000)
    chart = [dict(x=stamp, y=100.0, FPSymbol="XNDX")]
    history = dict(
        iTotalRecords=1,
        aaData=[dict(TradeDate="2020-01-02", Value=100.004, Currency="USD")],
    )
    frame = nasdaq_total_return(chart, history)
    assert frame.date.iloc[0] == pd.Timestamp("2020-01-02")
    assert frame.available_at.iloc[0] == pd.Timestamp("2020-01-02 21:00", tz="UTC")


def test_nasdaq_records_chart_dates_without_matching_history():
    chart = [dict(x=int(pd.Timestamp(day, tz="UTC").timestamp() * 1000), y=100.0, FPSymbol="XNDX") for day in ["2020-01-02", "2020-01-03"]]
    history = dict(iTotalRecords=1, aaData=[dict(TradeDate="2020-01-02", Value=100.0, Currency="USD")])
    frame = nasdaq_total_return(chart, history)
    assert frame.attrs["excluded_unmatched_history_dates"] == ["2020-01-03"]


def test_nasdaq_rejects_a_series_without_verified_currency_rows():
    chart = [dict(x=int(pd.Timestamp("2020-01-02", tz="UTC").timestamp() * 1000), y=100.0, FPSymbol="XNDX")]
    history = dict(iTotalRecords=1, aaData=[dict(TradeDate="2020-01-02", Value=100.0, Currency="")])
    with pytest.raises(ValueError, match="没有通过"):
        nasdaq_total_return(chart, history)


@pytest.mark.parametrize("volume,money", [("inf", "10"), ("1", "inf"), ("NaN", "10"), ("1", "NaN")])
def test_market_quantities_must_be_finite(volume, money):
    payload = {"data": {"code": "513100", "name": "ETF", "klines": [f"2020-01-02,1,1,1,1,{volume},{money}"]}}
    with pytest.raises(ValueError):
        market_frame(payload, "513100")
