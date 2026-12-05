"""Run real UI update operations with deterministic, offline market sources."""

from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import numpy as np

from tests.ui_server import etfs
from simtradedata.fetchers.mootdx_fetcher import MootdxFetcher
from simtradedata.fetchers.mootdx_affair_fetcher import MootdxAffairFetcher
from simtradedata.web import etf_catalogue, operations, etf_listing
from simtradedata.writers.duckdb_writer import DuckDBWriter
from simtradedata import etf_research as research

etf_catalogue.load_etfs = etfs
etf_listing.fetch_etf_listing_info = lambda *args: None
MootdxFetcher.__enter__ = lambda self: self
MootdxFetcher.__exit__ = lambda *args: None


def bars(self, symbol, start, end):
    dates = pd.date_range(start, end, freq='B')
    return pd.DataFrame({'date': dates, 'open': 1., 'high': 1.1, 'low': .9,
                         'close': 1., 'volume': 100., 'amount': 100.})


def calendar(data_dir, plan):
    with DuckDBWriter(str(Path(data_dir) / 'cn.duckdb')) as writer:
        for day in pd.date_range(plan['request']['start_date'], plan['request']['end_date']):
            writer.conn.execute('INSERT OR REPLACE INTO exchange_calendar VALUES (?,?)', [day.date(), day.weekday() < 5])
            if day.weekday() < 5:
                writer.conn.execute('INSERT OR IGNORE INTO trade_days VALUES (?)', [day.date()])
    return {'written': 0, 'failed_units': []}


MootdxFetcher.fetch_daily_bars = bars
operations.update_calendar = calendar


def financial_source(fetcher, filename, total_hint=None, timings=None):
    (fetcher._download_dir / filename).write_bytes(b'revised UI financial fixture')
    return pd.DataFrame({'code': ['600000'], 'end_date': pd.to_datetime(['2026-09-30']),
                         'total_assets': [200.]})


def financial_cache(fetcher, filename):
    frame = pd.DataFrame(np.zeros((1, 659)), index=['600000'])
    frame.iloc[0, 0] = 260930
    frame.iloc[0, 40] = 200.
    return frame


MootdxAffairFetcher.list_available_reports = lambda self: []
MootdxAffairFetcher.parse_local = financial_cache
operations.fetch_financial_with_progress = financial_source


def fixture_dataset(client, key, cutoff, **columns):
    client.fetch('https://example.test/ui/' + key, key.replace('/', '_') + '.json')
    return (key, pd.DataFrame({'date': [cutoff], **columns}),
            {'source': 'offline UI fixture'}, 'Synthetic browser-test data')


def fixture_fund(client, symbol, cutoff, directory):
    market, _, client.local_input_sha256 = research._local_market(directory, symbol, cutoff)
    records = [
        fixture_dataset(client, 'nav/' + symbol, cutoff, unit_nav=[1.]),
        fixture_dataset(client, 'shares/' + symbol, cutoff, total_shares=[1000.]),
        fixture_dataset(client, 'reports/' + symbol, cutoff, notice_id=['ui-fixture'], publication_date=[cutoff]),
    ]
    if not market.empty:
        client.fetch('https://example.test/ui/prices/' + symbol, symbol + '_prices.json')
        records.append(('unadjusted/' + symbol, market.assign(source='SimTradeData stocks 未复权日线'),
                        {'source': 'SimTradeData stocks 未复权日线'}, 'Synthetic browser-test data'))
    return records


# Keep the real update, receipt validation and export paths. Only the public
# source responses are replaced with deterministic offline fixtures.
research._response = lambda *args: SimpleNamespace(content=b'{"fixture":"offline UI test data"}')
research._fund = fixture_fund
research._index = lambda client, unit, cutoff: [fixture_dataset(client, 'indexes/' + unit, cutoff, close=[1.])]
research._csi300 = lambda client, cutoff: [fixture_dataset(client, 'indexes/csi300', cutoff, close=[1.])]
research._gold = lambda client, cutoff: [fixture_dataset(client, 'indexes/au9999', cutoff, close=[1.])]
research._fx = lambda client, cutoff, start, emit: [fixture_dataset(client, 'fx/usd_cny', cutoff,
                                                                 usd_cny=[7.], publication_date=[cutoff])]

if __name__ == '__main__':
    raise SystemExit(operations.main())
