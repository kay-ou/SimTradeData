"""Convertible bond source contracts, partial-response rejection and observations."""

import json
from unittest.mock import Mock

import pandas as pd
import pytest

from simtradedata.fetchers.convertible_bonds import CB_QUOTE_COLUMNS, parse_convertible_bonds
from simtradedata.fetchers.eastmoney_fetcher import EastMoneyFetcher
from simtradedata.resilience.cooldown import SmartCooldown
from simtradedata.router import SmartRouter
from simtradedata.update_validation import validate_updates
from simtradedata.writers.duckdb_writer import DuckDBWriter


OBSERVED = '2026-12-31T10:00:00.123456789Z'


def record(code='110081', market='SH'):
    return {'SECURITY_CODE': code, 'SECUCODE': code + '.' + market,
            'TRADE_MARKET': 'CNSESH' if market == 'SH' else 'CNSESZ',
            'SECURITY_NAME_ABBR': '测试转债', 'CONVERT_STOCK_CODE': '600745',
            'SECURITY_SHORT_NAME': '测试股票', 'LISTING_DATE': '2021-08-20 00:00:00',
            'DELIST_DATE': None, 'TRANSFER_START_DATE': '2022-02-07 00:00:00',
            'EXPIRE_DATE': '2027-07-28 00:00:00', 'INITIAL_TRANSFER_PRICE': 96.67,
            'TRANSFER_PRICE': 18., 'TRANSFER_VALUE': 42.8333, 'TRANSFER_PREMIUM_RATIO': -3.1}


@pytest.fixture(autouse=True)
def isolated_cooldown(monkeypatch):
    monkeypatch.setattr('simtradedata.fetchers.base_fetcher.cooldown_manager', SmartCooldown())


def test_confirmed_fields_and_raw_quotes_do_not_use_initial_price():
    raw = record()
    frame = parse_convertible_bonds([raw], OBSERVED, {'quoteColumns': CB_QUOTE_COLUMNS})
    row = frame.iloc[0]
    assert row.bond_code == '110081.SS' and row.stock_code == '600745.SS'
    assert row.convert_price == 18 and row.premium_rate == -3.1
    assert row.list_date == '20210820' and row.convert_date == '20220207'
    assert pd.isna(row.de_listed_date)
    assert row.observed_at == pd.Timestamp(OBSERVED).floor('us')
    assert json.loads(row.raw_record) == raw
    assert 'convert_rate' not in frame


@pytest.mark.parametrize('market,stock,expected', [('SZ','000063','000063.SZ'), ('SH','920001','920001.BJ')])
def test_market_and_underlying_are_resolved_independently(market, stock, expected):
    raw = record('115003' if market == 'SZ' else '126006', market)
    raw['CONVERT_STOCK_CODE'] = stock
    frame = parse_convertible_bonds([raw], OBSERVED, {})
    assert frame.iloc[0].stock_code == expected
    assert frame.iloc[0].bond_code.endswith('.SZ' if market == 'SZ' else '.SS')


def test_unknown_terms_and_upcoming_listing_are_not_filled():
    raw = record()
    raw.update(LISTING_DATE=None, TRANSFER_PRICE=None, TRANSFER_VALUE=None,
               TRANSFER_PREMIUM_RATIO=None)
    row = parse_convertible_bonds([raw], OBSERVED, {}).iloc[0]
    assert pd.isna(row.list_date) and pd.isna(row.convert_price)
    assert pd.isna(row.convert_value) and pd.isna(row.premium_rate)


@pytest.mark.parametrize('field,value', [('SECUCODE','404001.NQ'), ('SECURITY_CODE','110082'),
    ('TRADE_MARKET','CNSESZ'), ('CONVERT_STOCK_CODE','bad'), ('LISTING_DATE','invalid'),
    ('TRANSFER_PRICE',0), ('TRANSFER_VALUE',float('inf')), ('SECURITY_NAME_ABBR',None),
    ('TRANSFER_START_DATE','2030-01-01')])
def test_invalid_codes_dates_or_values_are_rejected(field, value):
    raw = record()
    raw[field] = value
    with pytest.raises(ValueError):
        parse_convertible_bonds([raw], OBSERVED, {})


def test_duplicate_securities_and_naive_observation_are_rejected():
    with pytest.raises(ValueError):
        parse_convertible_bonds([record(), record()], OBSERVED, {})
    with pytest.raises(ValueError, match='timezone'):
        parse_convertible_bonds([record()], '2026-12-31', {})


def page(data, count=None, pages=1):
    return {'success': True, 'code': 0, 'result': {'data': data, 'count': len(data) if count is None else count, 'pages': pages}}


def test_fetcher_requests_current_conversion_quotes_and_source_markets(monkeypatch):
    get = Mock(return_value=page([record()]))
    monkeypatch.setattr(EastMoneyFetcher, '_get', get)
    with EastMoneyFetcher() as fetcher:
        frame = fetcher.fetch_convertible_bonds()
    params = get.call_args.args[1]
    assert 'TRANSFER_PRICE' in params['quoteColumns']
    assert params['filter'] == '(TRADE_MARKET in ("CNSESH","CNSESZ"))'
    assert frame.attrs['expected_rows'] == 1
    assert not frame.attrs['historical_universe_verified']


@pytest.mark.parametrize('fault', ['short', 'duplicate', 'changed_count', 'changed_pages', 'invalid_response'])
def test_incomplete_or_changing_pagination_never_returns_partial_catalogue(monkeypatch, fault):
    first = [record(str(110000 + i)) for i in range(500)]
    second = [record('113000')]
    payloads = [page(first, 501, 2), page(second, 501, 2)]
    if fault == 'short':
        payloads[1]['result']['data'] = []
    if fault == 'duplicate':
        payloads[1]['result']['data'] = [first[0]]
    if fault == 'changed_count':
        payloads[1]['result']['count'] = 502
    if fault == 'changed_pages':
        payloads[1]['result']['pages'] = 3
    if fault == 'invalid_response':
        payloads[1]['success'] = False
    monkeypatch.setattr(EastMoneyFetcher, '_get', Mock(side_effect=payloads))
    with EastMoneyFetcher() as fetcher, pytest.raises(ValueError):
        fetcher.fetch_convertible_bonds()


def test_complete_pagination_and_router_confirmed_subset(monkeypatch):
    first = [record(str(110000 + i)) for i in range(500)]
    get = Mock(side_effect=[page(first, 501, 2), page([record('113000')], 501, 2)])
    monkeypatch.setattr(EastMoneyFetcher, '_get', get)
    with SmartRouter() as router:
        info = router.get_cb_info()
    assert len(info) == 501 and get.call_count == 2
    assert 'raw_record' not in info and 'convert_rate' not in info
    assert info.attrs['historical_universe_verified'] is False


def scope(frame):
    observed = frame.observed_at.iloc[0]
    return {'dataset': 'convertible_bonds', 'start_date': observed.date().isoformat(),
            'end_date': observed.date().isoformat(), 'observed_at': observed.isoformat(),
            'expected_rows': len(frame)}


def test_snapshots_preserve_previous_terms_and_full_export(tmp_path):
    db = tmp_path / 'cn.duckdb'
    first = parse_convertible_bonds([record()], OBSERVED, {})
    changed = record()
    changed['TRANSFER_PRICE'] = 17.
    second = parse_convertible_bonds([changed], '2027-01-01T10:00:00Z', {})
    with_writer = DuckDBWriter(str(db))
    try:
        with_writer.write_convertible_bonds(first)
        with_writer.write_convertible_bonds(first)
        with_writer.write_convertible_bonds(second)
        rows = with_writer.conn.execute('SELECT convert_price,observed_at FROM convertible_bonds ORDER BY observed_at').fetchall()
        assert [row[0] for row in rows] == [18, 17]
        assert rows[0][1] > pd.Timestamp('2021-08-20', tz='UTC')
        with_writer.conn.execute("INSERT INTO benchmark VALUES ('2015-01-01',1,1,1,1,1,1)")
        output = tmp_path / 'metadata'
        output.mkdir()
        with_writer._export_metadata(output, market='cn')
        exported = pd.read_parquet(output / 'convertible_bonds.parquet')
        assert exported.convert_price.tolist() == [18, 17]
        assert exported.raw_sha256.str.len().eq(64).all()
    finally:
        with_writer.close()
    assert validate_updates(tmp_path, [scope(second)], db_path=db)['status'] == 'pass'


@pytest.mark.parametrize('damage', ['missing', 'hash', 'price', 'count'])
def test_acceptance_rejects_missing_or_corrupt_snapshots(tmp_path, damage):
    db = tmp_path / 'cn.duckdb'
    frame = parse_convertible_bonds([record()], OBSERVED, {})
    target = scope(frame)
    writer = DuckDBWriter(str(db))
    try:
        writer.write_convertible_bonds(frame)
        if damage == 'missing':
            writer.conn.execute('DELETE FROM convertible_bonds')
        if damage == 'hash':
            writer.conn.execute("UPDATE convertible_bonds SET raw_sha256='bad'")
        if damage == 'price':
            writer.conn.execute('UPDATE convertible_bonds SET convert_price=96.67')
        if damage == 'count':
            target['expected_rows'] = 2
    finally:
        writer.close()
    assert validate_updates(tmp_path, [target], db_path=db)['status'] == 'fail'


def test_cli_preserves_old_snapshot_on_source_failure(tmp_path, monkeypatch):
    from scripts import download_convertible_bonds as cli
    db = tmp_path / 'cn.duckdb'
    frame = parse_convertible_bonds([record()], OBSERVED, {})
    writer = DuckDBWriter(str(db))
    writer.write_convertible_bonds(frame)
    writer.close()
    monkeypatch.setattr(SmartRouter, 'get_convertible_bonds', lambda self: pd.DataFrame())
    with pytest.raises(ValueError, match='未更新'):
        cli.download(db)
    writer = DuckDBWriter(str(db))
    try:
        assert writer.conn.execute('SELECT COUNT(*) FROM convertible_bonds').fetchone()[0] == 1
    finally:
        writer.close()


def test_cb_info_filters_known_lifecycle_without_using_quote_presence(monkeypatch):
    active = record('110001')
    active.update(TRANSFER_PRICE=None, TRANSFER_VALUE=None, TRANSFER_PREMIUM_RATIO=None)
    future = record('110002')
    future['LISTING_DATE'] = '2027-01-05'
    retired = record('110003')
    retired['DELIST_DATE'] = '2026-12-30'
    matured = record('110004')
    matured.update(TRANSFER_START_DATE='2022-01-01', EXPIRE_DATE='2026-12-01')
    frame = parse_convertible_bonds([active, future, retired, matured], OBSERVED, {})
    monkeypatch.setattr(SmartRouter, 'get_convertible_bonds', lambda self: frame)
    with SmartRouter() as router:
        result = router.get_cb_info()
    assert result.bond_code.tolist() == ['110001.SS']
    assert result.convert_price.isna().all()
