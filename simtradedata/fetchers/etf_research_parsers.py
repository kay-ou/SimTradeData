# -*- coding: utf-8 -*-
"""补充数据解析与日期、公布时点、价格口径校验。"""
import json
import re
from html.parser import HTMLParser
from io import StringIO

import numpy as np
import pandas as pd


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ["td", "th"] and self.row is not None:
            if self.cell is not None:
                self.row.append(" ".join("".join(self.cell).split()))
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ["td", "th"] and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.cell is not None:
                self.row.append(" ".join("".join(self.cell).split()))
                self.cell = None
            self.rows.append(self.row)
            self.row = None


class SourceUnavailable(ValueError):
    """A source explicitly has no page or records for this instrument."""


def js_value(text, name):
    match = re.search(r"\bvar\s+" + re.escape(name) + r"\s*=\s*", text)
    if match is None:
        raise ValueError("源文件缺少变量: " + name)
    return json.JSONDecoder().raw_decode(text[match.end() :])[0]


def clean_daily(frame, positive, cutoff):
    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["date"]).dt.normalize()
    if frame.date.isna().any():
        raise ValueError("日期为空或无效")
    frame = frame[frame.date <= cutoff].sort_values("date").reset_index(drop=True)
    if frame.empty or frame.date.duplicated().any() or frame.date.isna().any():
        raise ValueError("日期为空、重复或无效")
    if (
        not np.isfinite(frame[positive]).all().all()
        or not (frame[positive] > 0).all().all()
    ):
        raise ValueError("有效价格/净值缺失或非正")
    return frame


def vix_frame(text, start, cutoff):
    """Cboe VIX daily index points; no traded volume or inferred publication."""
    frame = pd.read_csv(StringIO(text), dtype=str)
    fields = ['DATE', 'OPEN', 'HIGH', 'LOW', 'CLOSE']
    if not set(fields) <= set(frame):
        raise ValueError('Cboe VIX CSV缺少日期或OHLC字段')
    frame = frame[fields].rename(columns=str.lower)
    frame['date'] = pd.to_datetime(frame['date'], format='%m/%d/%Y', errors='raise')
    frame = frame[frame.date.between(start, cutoff)].copy()
    prices = ['open', 'high', 'low', 'close']
    for field in prices:
        frame[field] = pd.to_numeric(frame[field], errors='raise')
    frame = clean_daily(frame, prices, cutoff)
    if (frame.high < frame[['open', 'close', 'low']].max(axis=1)).any() or (
        frame.low > frame[['open', 'close', 'high']].min(axis=1)
    ).any():
        raise ValueError('Cboe VIX OHLC边界无效')
    frame['published_at'] = pd.Series(pd.NaT, index=frame.index, dtype='datetime64[ns, UTC]')
    frame['available_at'] = pd.Series(pd.NaT, index=frame.index, dtype='datetime64[ns, UTC]')
    frame['signal_eligible'] = False
    return frame


def treasury_yield_frame(text, start, cutoff):
    """FRED H.15 constant-maturity yields in percent, without filling gaps."""
    frame = pd.read_csv(StringIO(text), dtype=str, keep_default_na=False)
    fields = {'observation_date': 'date', 'DGS3MO': 'yield_3m_pct',
              'DGS2': 'yield_2y_pct', 'DGS10': 'yield_10y_pct'}
    if not set(fields) <= set(frame):
        raise ValueError('FRED收益率CSV缺少日期或预期序列')
    frame = frame[list(fields)].rename(columns=fields)
    frame['date'] = pd.to_datetime(frame['date'], format='%Y-%m-%d', errors='raise')
    frame = frame[frame.date.between(start, cutoff)].copy()
    rates = ['yield_3m_pct', 'yield_2y_pct', 'yield_10y_pct']
    for field in rates:
        frame[field] = pd.to_numeric(frame[field].mask(frame[field].isin(['', '.'])), errors='raise')
        if not np.isfinite(frame[field].dropna()).all():
            raise ValueError('FRED收益率包含非有限值')
    frame = clean_daily(frame, [], cutoff)
    frame = frame.dropna(subset=rates, how='all').reset_index(drop=True)
    if frame.empty:
        raise ValueError('FRED收益率缺少可用观测')
    frame['spread_10y_2y_pp'] = frame['yield_10y_pct'] - frame['yield_2y_pct']
    frame['published_at'] = pd.Series(pd.NaT, index=frame.index, dtype='datetime64[ns, UTC]')
    frame['available_at'] = pd.Series(pd.NaT, index=frame.index, dtype='datetime64[ns, UTC]')
    frame['signal_eligible'] = False
    return frame


def nav_frame(text, code, cutoff):
    if "页面未找到" in text:
        raise SourceUnavailable("基金资料页面不存在")
    if js_value(text, "fS_code") != code:
        raise ValueError("基金代码不一致")
    raw = pd.DataFrame(js_value(text, "Data_netWorthTrend"))
    frame = pd.DataFrame(
        dict(
            date=pd.to_datetime(raw.x, unit="ms", utc=True)
            .dt.tz_convert("Asia/Shanghai")
            .dt.tz_localize(None)
            .dt.normalize(),
            unit_nav=raw.y.astype(float),
            net_return_pct=raw.equityReturn.astype(float),
            distribution_note=raw.unitMoney.astype(str),
        )
    )
    cumulative = pd.DataFrame(
        js_value(text, "Data_ACWorthTrend"), columns=["x", "cumulative_nav"]
    )
    cumulative["date"] = (
        pd.to_datetime(cumulative.x, unit="ms", utc=True)
        .dt.tz_convert("Asia/Shanghai")
        .dt.tz_localize(None)
        .dt.normalize()
    )
    frame = frame.merge(
        cumulative[["date", "cumulative_nav"]],
        on="date",
        how="left",
        validate="one_to_one",
    )
    frame = clean_daily(frame, ["unit_nav"], cutoff)
    frame["fund_code"] = code
    frame["published_at"] = pd.Series(
        pd.NaT, index=frame.index, dtype="datetime64[ns, UTC]"
    )
    frame["signal_eligible"] = False
    return frame


def money_market_frame(text, code, cutoff):
    if js_value(text, "fS_code") != code or js_value(text, "ishb") is not True:
        raise ValueError("货币基金代码或类型不一致")
    frames = []
    for variable, column in [("Data_millionCopiesIncome", "income_per_10000"),
                             ("Data_sevenDaysYearIncome", "seven_day_annualized_pct")]:
        frame = pd.DataFrame(js_value(text, variable), columns=["timestamp", column])
        frame["date"] = (pd.to_datetime(frame.timestamp, unit="ms", utc=True)
                         .dt.tz_convert("Asia/Shanghai").dt.tz_localize(None).dt.normalize())
        frame[column] = pd.to_numeric(frame[column], errors="raise")
        if not np.isfinite(frame[column]).all():
            raise ValueError("货币基金收益缺失或非有限")
        frames.append(clean_daily(frame[["date", column]], [], cutoff))
    frame = frames[0].merge(frames[1], on="date", how="outer", validate="one_to_one")
    frame = frame.sort_values("date").reset_index(drop=True)
    frame["fund_code"] = code
    frame["published_at"] = pd.Series(pd.NaT, index=frame.index, dtype="datetime64[ns, UTC]")
    frame["signal_eligible"] = False
    return frame


def profile_fields(text):
    parser = TableRows()
    parser.feed(text)
    fields = {}
    for row in parser.rows:
        for index in range(0, len(row) - 1, 2):
            fields[row[index]] = row[index + 1]
    if "基金代码" not in fields:
        raise ValueError("基金资料缺少基金代码")
    return fields


def market_frame(payload, code, cutoff):
    data = payload["data"]
    if data is None:
        raise SourceUnavailable("来源无行情记录")
    if data["code"] != code:
        raise ValueError("行情标识不一致")
    frame = pd.DataFrame(
        [row.split(",") for row in data["klines"]],
        columns=["date", "open", "close", "high", "low", "volume", "money"],
    )
    for column in frame.columns[1:]:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    frame = clean_daily(frame, ["open", "close", "high", "low"], cutoff)
    if not np.isfinite(frame[["volume", "money"]]).all().all() or (frame.volume < 0).any() or (frame.money < 0).any():
        raise ValueError("无效成交量或成交额")
    if (frame.high < frame[["open", "close", "low"]].max(axis=1)).any() or (
        frame.low > frame[["open", "close", "high"]].min(axis=1)
    ).any():
        raise ValueError("OHLC边界无效")
    return frame, data["name"]


def yahoo_frame(payload, symbol, expected_name, kind, cutoff):
    results = payload["chart"]["result"]
    if not results:
        raise ValueError("Yahoo未返回行情")
    result = results[0]
    meta = result["meta"]

    def canonical(name):
        return re.sub(r"[^a-z0-9]", "", str(name).lower())

    if meta["symbol"] != symbol or canonical(meta.get("longName")) != canonical(
        expected_name
    ):
        raise ValueError("指数/汇率身份与预期不一致: " + str(meta.get("longName")))
    stamps = pd.to_datetime(result["timestamp"], unit="s", utc=True)
    frame = pd.DataFrame(result["indicators"]["quote"][0])
    frame["bar_timestamp_utc"] = stamps
    frame["date"] = (
        stamps.tz_convert(meta["exchangeTimezoneName"]).tz_localize(None).normalize()
    )
    missing = frame["close"].isna()
    missing_dates = frame.loc[missing, "date"].dt.strftime("%Y-%m-%d").tolist()
    frame = clean_daily(frame.loc[~missing], ["close"], cutoff)
    if kind == "index":
        frame["available_at"] = (
            (pd.DatetimeIndex(frame.date) + pd.Timedelta(hours=16))
            .tz_localize("America/New_York")
            .tz_convert("UTC")
        )
        rule = (
            "美国指数常规16:00收盘，半日市按16:00保守延迟；不把日线开盘时间戳当收盘时间"
        )
    else:
        frame["available_at"] = (
            pd.DatetimeIndex(frame.date) + pd.Timedelta(days=1)
        ).tz_localize("UTC")
        rule = "外汇日线日期结束后UTC次日00:00，仅为保守日线边界，未核实成交收盘时点"
    return frame, dict(
        symbol=symbol,
        name=meta["longName"],
        currency=meta["currency"],
        exchange=meta["exchangeName"],
        timezone=meta["exchangeTimezoneName"],
        missing_close_dates=missing_dates,
        availability_rule=rule,
        instrument_type=meta["instrumentType"],
    )


def reports_frame(payload, code, cutoff):
    raw = pd.DataFrame(payload["Data"])
    if (
        raw.empty
        or not {"FUNDCODE", "ID"}.issubset(raw.columns)
        or not raw.FUNDCODE.eq(code).all()
        or len(raw) != payload["TotalCount"]
        or raw.ID.isna().any()
        or raw.ID.astype(str).str.strip().eq("").any()
        or raw.ID.duplicated().any()
    ):
        raise ValueError("报告公告缺失、代码不符或未获取全部分页")
    frame = raw.rename(
        columns={"TITLE": "title", "PUBLISHDATE": "publication_date", "ID": "notice_id"}
    )
    frame["publication_date"] = pd.to_datetime(frame.publication_date).dt.normalize()
    if frame.publication_date.isna().any():
        raise ValueError("报告公告日期为空或无效")
    frame = frame[frame.publication_date <= cutoff].copy()
    # 源只有公告日期，保守地在该日期结束后才允许使用。
    frame["available_at"] = (
        (pd.DatetimeIndex(frame.publication_date) + pd.Timedelta(days=1))
        .tz_localize("Asia/Shanghai")
        .tz_convert("UTC")
    )
    frame["fund_code"] = code
    return frame[
        ["fund_code", "title", "publication_date", "notice_id", "available_at"]
    ].sort_values("publication_date")


def quarter_end(title):
    match = re.search(r"(20\d{2})年.*?第([1234一二三四])季度报告", title)
    if match:
        quarter = {"一": 1, "二": 2, "三": 3, "四": 4}.get(
            match[2], int(match[2]) if match[2].isdigit() else 0
        )
        return pd.Period("{}Q{}".format(match[1], quarter)).end_time.normalize()
    return None


def share_history(text, reports, code, cutoff):
    match = re.search(r"\bcontent\s*:\s*", text)
    if match is None:
        raise ValueError("历史规模接口缺内容字段")
    content = json.JSONDecoder().raw_decode(text[match.end() :])[0]
    parser = TableRows()
    parser.feed(content)
    expected = [
        "日期",
        "期间申购（亿份）",
        "期间赎回（亿份）",
        "期末总份额（亿份）",
        "期末净资产（亿元）",
        "净资产变动率",
    ]
    if not parser.rows or parser.rows[0] != expected:
        raise ValueError("历史份额字段/单位改变")
    notes = [row[0] for row in parser.rows[1:]
             if len(row) == 1 and row[0].startswith(("说明：", "* 表示"))]
    frame = pd.DataFrame(
        [row for row in parser.rows[1:] if not (len(row) == 1 and row[0] in notes)],
        columns=[
            "date",
            "subscriptions_100m",
            "redemptions_100m",
            "total_shares_100m",
            "net_assets_100m_cny",
            "asset_change_pct",
        ],
    )
    frame["source_aggregate"] = frame.iloc[:, 1:5].apply(
        lambda column: column.str.contains("*", regex=False, na=False)
    ).any(axis=1)
    frame["date"] = pd.to_datetime(frame["date"]).dt.normalize()
    if frame.date.isna().any():
        raise ValueError("日期为空或无效")
    frame = frame[frame.date <= cutoff].copy()
    if frame.empty:
        frame["available_at"] = pd.Series(dtype="datetime64[ns, UTC]")
        frame["notice_id"] = pd.Series(dtype=str)
        frame["fund_code"] = pd.Series(dtype=str)
        frame["precision_note"] = pd.Series(dtype=str)
        frame["signal_eligible"] = pd.Series(dtype=bool)
        return frame
    for field in [
        "subscriptions_100m",
        "redemptions_100m",
        "total_shares_100m",
        "net_assets_100m_cny",
    ]:
        frame[field] = pd.to_numeric(frame[field].str.replace(",", ""), errors="coerce")
    frame = clean_daily(frame, [], cutoff)
    for field in ["total_shares_100m", "net_assets_100m_cny"]:
        if not np.isfinite(frame[field].dropna()).all() or not (frame[field].dropna() >= 0).all():
            raise ValueError("历史份额或资产为负或非有限")
    announcements = reports.copy()
    announcements["date"] = announcements.title.map(quarter_end)
    announcements = (
        announcements.dropna(subset=["date"])
        .sort_values("available_at")
        .drop_duplicates("date")
    )
    frame = frame.merge(
        announcements[["date", "available_at", "notice_id"]],
        on="date",
        how="left",
        validate="one_to_one",
    )
    frame["fund_code"] = code
    frame["precision_note"] = "源表单位亿份/亿元；---保留为缺失，不假设申赎为零" + (
        "；" + "；".join(notes) if notes else ""
    )
    frame["signal_eligible"] = (
        frame.available_at.notna() & frame.total_shares_100m.gt(0) & ~frame.source_aggregate
    )
    return frame


def nasdaq_total_return(chart, history, cutoff):
    raw = pd.DataFrame(chart)
    if raw.empty or not raw.FPSymbol.eq("XNDX").all():
        raise ValueError("Nasdaq官方总收益指数代码不符")
    # 官方JS声明x是UTC钉住的交易日期标签，不是市场收盘时点。
    frame = pd.DataFrame(
        dict(
            date=pd.to_datetime(raw.x, unit="ms", utc=True)
            .dt.tz_localize(None)
            .dt.normalize(),
            close=raw.y.astype(float),
        )
    )
    invalid_dates = (
        frame.loc[~(frame.close > 0), "date"].dt.strftime("%Y-%m-%d").tolist()
    )
    frame = frame[frame.close > 0]
    frame = clean_daily(frame, ["close"], cutoff)
    rows = pd.DataFrame(history["aaData"])
    if (
        len(rows) != history["iTotalRecords"]
        or not rows.Currency.fillna("").isin(["USD", ""]).all()
    ):
        raise ValueError("Nasdaq历史记录不完整或币种不符")
    rows["date"] = pd.to_datetime(rows.TradeDate).dt.normalize()
    rows = rows[rows.date <= cutoff]
    unknown_currency_dates = (
        rows.loc[~rows.Currency.eq("USD"), "date"].dt.strftime("%Y-%m-%d").tolist()
    )
    rows = rows[rows.Currency.eq("USD")]
    unmatched_dates = frame.loc[~frame.date.isin(rows.date), "date"].dt.strftime("%Y-%m-%d").tolist()
    frame = frame[frame.date.isin(rows.date)].reset_index(drop=True)
    if frame.empty:
        raise ValueError("Nasdaq没有通过币种及日期核验的记录")
    checked = frame.merge(
        rows[["date", "Value"]], on="date", how="left", validate="one_to_one"
    )
    if checked.Value.isna().any():
        raise ValueError("Nasdaq图表与历史表日期不符")
    np.testing.assert_allclose(checked.close, checked.Value, rtol=0, atol=0.011)
    frame["available_at"] = (
        (pd.DatetimeIndex(frame.date) + pd.Timedelta(hours=16))
        .tz_localize("America/New_York")
        .tz_convert("UTC")
    )
    frame.attrs["excluded_nonpositive_dates"] = invalid_dates
    frame.attrs["excluded_unverified_currency_dates"] = unknown_currency_dates
    frame.attrs["excluded_unmatched_history_dates"] = unmatched_dates
    return frame


def h10_frame(text, release_date):
    release = pd.Timestamp(release_date)
    match = re.search(r"Release Date:\s*([A-Za-z]+ \d{1,2}, \d{4})", text)
    if match is None or pd.Timestamp(match[1]) != release:
        raise ValueError("H10归档发布日期不符")
    parser = TableRows()
    parser.feed(text)
    headers = next(
        row
        for row in parser.rows
        if len(row) >= 3
        and row[0].upper() == "COUNTRY"
        and row[1].upper() == "CURRENCY"
    )
    china = next(
        row
        for row in parser.rows
        if len(row) == len(headers) and row[0].upper().startswith("CHINA")
    )
    if china[1].upper() != "YUAN":
        raise ValueError("H10人民币单位不符")
    records = []
    for label, value in zip(headers[2:], china[2:]):
        if value.upper() in ["ND", "N.D.", "N.A.", "N/A", "NA", ""]:
            continue
        date = pd.to_datetime(
            label.replace(".", "") + " " + str(release.year), format="%b %d %Y"
        )
        if date > release:
            date = date.replace(year=date.year - 1)
        if not (0 < (release - date).days <= 14):
            raise ValueError("汇率观测日与公布日相隔异常")
        records.append(
            dict(
                date=date,
                usd_cny=float(value),
                publication_date=release,
                available_at=(release + pd.Timedelta(days=1))
                .tz_localize("America/New_York")
                .tz_convert("UTC"),
            )
        )
    frame = pd.DataFrame(records)
    if frame.empty or not np.isfinite(frame.usd_cny).all() or not (frame.usd_cny > 0).all():
        raise ValueError("H10人民币数据为空、非有限或非正")
    if frame.date.duplicated().any():
        raise ValueError("H10同一公布版本包含重复观测日期")
    return frame
