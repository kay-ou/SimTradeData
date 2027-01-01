"""On-demand K-line packages kept outside the default Desk stock bundle."""

import hashlib
import json
import re
import tempfile
from datetime import date
from pathlib import Path

import pandas as pd

from simtradedata.etf_research import date_range
from simtradedata.fetchers.tencent_fetcher import TencentFetcher
from simtradedata.fetchers.yfinance_fetcher import YFinanceFetcher
from simtradedata.config.markets import MARKETS
from simtradedata.market_update import completed_session, session_on_or_before
from simtradedata.utils.directory_publication import directory_publication, recover_directory
from simtradedata.web.daily_categories import is_exchange_etf

KLINE_DATA_INTERFACES = ['get_price', 'get_history']


def download_etf(symbol, start, end=None, output_root='data/extensions/etf'):
    """Fetch one ETF's raw daily bars; do not modify the central stock database."""
    if not is_exchange_etf(symbol):
        raise ValueError('ETF扩展下载需要明确的沪深ETF交易代码')
    start, cutoff = date_range(start, end)
    with TencentFetcher() as fetcher:
        frame = fetcher.fetch_daily_bars(symbol, start, cutoff.date().isoformat())
    if frame.empty:
        raise ValueError('ETF扩展来源没有可用K线，保留已有数据')
    source = frame.attrs['source']
    frame = frame.rename(columns={'amount': 'money'})
    return _publish_kline(frame, symbol, start, cutoff, output_root, 'cn', 'etf', source, 'fund_units')


def download_foreign(symbol, market, start, end=None, output_root=None, asset_type='security'):
    """Download a selected overseas stock or ETF, without changing a market database."""
    patterns = {'us': r'[A-Z0-9][A-Z0-9.-]*\.US', 'hk': r'\d{4,5}\.HK',
                'tw': r'[A-Z0-9]+\.(TW|TWO)', 'de': r'[A-Z0-9][A-Z0-9.-]*\.DE'}
    if market not in patterns or not re.fullmatch(patterns[market], symbol) or asset_type not in {'stock', 'etf', 'security'}:
        raise ValueError('扩展标的代码、类型与所选海外市场不匹配')
    completed = completed_session(market)
    if end is None:
        end = completed.isoformat()
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError):
        raise ValueError('海外日期需要 YYYY-MM-DD 格式') from None
    cutoff = pd.Timestamp(session_on_or_before(market, min(last, completed)))
    if first.isoformat() != start or last.isoformat() != end or first > cutoff.date():
        raise ValueError('海外日期范围不合法')
    with YFinanceFetcher() as fetcher:
        frames, _ = fetcher.fetch_batch_ohlcv([symbol], start, (cutoff + pd.Timedelta(days=1)).date().isoformat())
    frame = frames.get(symbol, pd.DataFrame())
    if frame.empty:
        raise ValueError('海外扩展来源没有可用K线，保留已有数据')
    frame = frame.reset_index(names='date')
    frame = frame.loc[(frame.date >= pd.Timestamp(start)) & (frame.date <= cutoff),
                      ['date', 'open', 'high', 'low', 'close', 'volume', 'money']].copy()
    if frame.empty:
        raise ValueError('请求范围内没有可用K线，保留已有数据')
    return _publish_kline(frame, symbol, start, cutoff, output_root or f'data/extensions/{market}',
                          market, asset_type, 'yfinance', 'fund_units' if asset_type == 'etf' else 'shares')


def download_crypto(symbol, start, end=None, output_root='data/extensions/crypto'):
    """Download BTC/ETH USD reference bars, without implying exchange-specific volume."""
    if symbol not in {'BTC-USD', 'ETH-USD'}:
        raise ValueError('当前虚拟币扩展支持 BTC-USD 和 ETH-USD')
    if end is None:
        end = (pd.Timestamp.now(tz='UTC') - pd.Timedelta(days=1)).date().isoformat()
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError):
        raise ValueError('虚拟币日期需要 YYYY-MM-DD 格式') from None
    completed = (pd.Timestamp.now(tz='UTC') - pd.Timedelta(days=1)).date()
    cutoff = pd.Timestamp(min(last, completed))
    if first.isoformat() != start or last.isoformat() != end or first > cutoff.date():
        raise ValueError('虚拟币日期范围不合法')
    with YFinanceFetcher() as fetcher:
        frames, _ = fetcher.fetch_batch_ohlcv([symbol], start, (cutoff + pd.Timedelta(days=1)).date().isoformat())
    frame = frames.get(symbol, pd.DataFrame())
    if frame.empty:
        raise ValueError('虚拟币扩展来源没有可用K线，保留已有数据')
    frame = frame.reset_index(names='date')
    frame = frame.loc[(frame.date >= pd.Timestamp(start)) & (frame.date <= cutoff),
                      ['date', 'open', 'high', 'low', 'close', 'volume', 'money']].copy()
    if frame.empty:
        raise ValueError('请求范围内没有可用K线，保留已有数据')
    profile = {'currency': 'USD', 'timezone': 'UTC', 'calendar': '24/7',
               'volume_semantics_verified': False,
               'volume_note': 'Yahoo aggregate reference volume; not exchange base-asset traded volume.'}
    return _publish_kline(frame, symbol, start, cutoff, output_root, 'crypto', 'crypto',
                          'yfinance', 'source_reported', profile)


def _publish_kline(frame, symbol, start, cutoff, output_root, market, asset_type, source, volume_unit, profile=None):
    profile = MARKETS[market] if profile is None else profile
    root = Path(output_root)
    target = root / symbol / '1d'
    if root.is_symlink() or target.parent.is_symlink() or target.is_symlink():
        raise ValueError('扩展数据目录不能是符号链接')
    recover_directory(target)
    if target.exists():
        previous = json.loads((target / 'manifest.json').read_text())
        old_bars = target / 'bars.parquet'
        if (previous.get('package_format') != 'simtrade-extension-v1' or previous.get('symbol') != symbol
                or previous.get('frequency') != '1d'
                or previous.get('market') != market.upper() or previous.get('asset_type') != asset_type
                or hashlib.sha256(old_bars.read_bytes()).hexdigest() != previous['files'][0]['sha256']):
            raise ValueError('已有扩展包身份或哈希不符，保留原文件待核验')
        frame = (pd.concat([pd.read_parquet(old_bars), frame], ignore_index=True)
                 .drop_duplicates('date', keep='last').sort_values('date').reset_index(drop=True))
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.extension-', dir=target.parent) as temporary:
        prepared = Path(temporary) / '1d'
        prepared.mkdir()
        bars = prepared / 'bars.parquet'
        frame.to_parquet(bars, index=False)
        manifest = {
            'package_format': 'simtrade-extension-v1', 'data_category': 'extension',
            'asset_type': asset_type, 'market': market.upper(), 'symbol': symbol, 'frequency': '1d',
            'source': source, 'adjustment': 'none', 'price_currency': profile['currency'],
            'timezone': profile['timezone'], 'calendar': profile['calendar'],
            'volume_unit': volume_unit, 'money_unit': profile['currency'],
            'requested_range': {'start': start, 'end': cutoff.date().isoformat()},
            'date_range': {'start': frame.date.min().date().isoformat(),
                           'end': frame.date.max().date().isoformat()},
            'rows': len(frame), 'coverage_verified': False,
            'observed_at': pd.Timestamp.now(tz='UTC').isoformat(),
            'data_interfaces': {'mode': 'allowlist', 'available': KLINE_DATA_INTERFACES},
            'requires_trading_rules': True, 'trading_rules_verified': False,
            'files': [{'path': 'bars.parquet', 'sha256': hashlib.sha256(bars.read_bytes()).hexdigest()}],
        }
        for key in ('volume_semantics_verified', 'volume_note'):
            if key in profile:
                manifest[key] = profile[key]
        (prepared / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        with directory_publication(prepared, target):
            pass
    return {'path': str(target), 'manifest': manifest}
