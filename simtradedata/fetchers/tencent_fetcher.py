"""Unadjusted Tencent A-share and ETF daily bars with actual traded amount.

Uses newfqkline, as the existing ETF adapter does: ordinary fqkline can
omit traded amount. OpenBar's source routing informed the integration;
its default forward-adjusted chart prices are not used for backtests.
"""

import re

import numpy as np
import pandas as pd
import requests

from simtradedata.fetchers.base_fetcher import BaseFetcher


def fetch_tencent_daily(symbol, start, end):
    """Return date/OHLCV/money in raw prices, shares or ETF units, and yuan.

    Two-calendar-year chunks remain below Tencent's 640-bar page limit.
    Empty or incomplete history is not evidence of suspension or delisting.
    """
    if not re.fullmatch(r"(?:6\d{5}\.SS|(?:00|30)\d{4}\.SZ|15[89]\d{3}\.SZ|5\d{5}\.SS)", symbol):
        raise ValueError("Tencent daily history requires a Shanghai/Shenzhen stock or ETF code")
    if pd.Timestamp(start) > pd.Timestamp(end):
        raise ValueError("start_date must not be after end_date")
    code, market = symbol.split('.')
    ticker = ('sz' if market == 'SZ' else 'sh') + code
    begin, finish = pd.Timestamp(start), pd.Timestamp(end)
    rows = []
    for year in range(begin.year, finish.year + 1, 2):
        chunk_start = max(begin, pd.Timestamp(year=year, month=1, day=1))
        stop = min(finish, pd.Timestamp(year=year + 1, month=12, day=31))
        response = requests.get('https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get',
                                params={'param': f'{ticker},day,{year}-01-01,{stop:%Y-%m-%d},640,'},
                                timeout=(10, 20))
        response.raise_for_status()
        payload = response.json()
        if payload.get('code') != 0 or not isinstance(payload.get('data'), dict):
            raise ValueError('Invalid Tencent daily history response')
        data = payload['data']
        if data and ticker not in data:
            raise ValueError('Tencent daily history returned a different security')
        security = data.get(ticker, {})
        if security and 'day' not in security:
            raise ValueError('Tencent daily history lacks unadjusted day bars')
        bars = security.get('day', [])
        for bar in bars:
            if len(bar) < 9:
                raise ValueError('Tencent daily history lacks traded amount')
            if chunk_start <= pd.Timestamp(bar[0]) <= stop:
                rows.append([bar[i] for i in [0, 1, 3, 4, 2, 5, 8]])
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(rows, columns=['date','open','high','low','close','volume','money'])
    frame['date'] = pd.to_datetime(frame['date'], errors='raise').dt.normalize()
    frame = frame[frame['date'].between(begin, finish)].copy()
    if frame['date'].duplicated().any():
        raise ValueError('Tencent daily history contains duplicate dates')
    for field in ['open','high','low','close','volume','money']:
        frame[field] = pd.to_numeric(frame[field], errors='raise')
    frame['volume'] *= 100  # A-share and ETF volume is in 100-unit lots.
    frame['money'] *= 10000  # Tencent amount is in ten-thousand yuan.
    values = frame[['open','high','low','close','volume','money']]
    if (not np.isfinite(values.to_numpy()).all()
            or (values[['open','high','low','close']] <= 0).any().any()
            or (values[['volume','money']] < 0).any().any()
            or (values['volume'] % 1 != 0).any()
            or (values['high'] < values[['open','close','low']].max(axis=1)).any()
            or (values['low'] > values[['open','close','high']].min(axis=1)).any()
            or ((values['volume'] == 0) & (values['money'] > 0)).any()):
        raise ValueError('Tencent daily history contains invalid OHLCV or traded amount')
    active = values['volume'] > 0
    average = values.loc[active, 'money'] / values.loc[active, 'volume']
    if not average.between(values.loc[active, 'low'] * .99, values.loc[active, 'high'] * 1.01).all():
        raise ValueError('Tencent daily history price/volume/amount units disagree')
    result = frame.sort_values('date').reset_index(drop=True)
    result.attrs['source'] = 'tencent'
    result.attrs['adjustment'] = 'none'
    return result


class TencentFetcher(BaseFetcher):
    """Tencent daily fallback using the shared cooldown, circuit and monitor."""

    source_name = "tencent"

    def _do_login(self):
        pass  # Public HTTP endpoint requires no account.

    def _do_logout(self):
        pass

    def fetch_daily_bars(self, symbol, start_date, end_date):
        frame = self._make_request(fetch_tencent_daily, symbol, start_date, end_date)
        if frame is None:
            return pd.DataFrame()
        return frame.rename(columns={'money': 'amount'})
