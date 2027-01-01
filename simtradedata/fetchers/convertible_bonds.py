"""Confirmed PTrade convertible-bond fields from EastMoney's current catalogue."""

import hashlib
import json
import re

import numpy as np
import pandas as pd

CB_INFO_FIELDS = ['bond_code', 'bond_name', 'stock_code', 'stock_name', 'list_date',
                  'premium_rate', 'convert_date', 'maturity_date', 'convert_price', 'convert_value']
CB_COLUMNS = [*CB_INFO_FIELDS, 'de_listed_date', 'observed_at', 'source', 'source_params',
              'raw_record', 'raw_sha256']
CB_URL = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
CB_QUOTE_COLUMNS = ('f235~10~SECURITY_CODE~TRANSFER_PRICE,'
                    'f236~10~SECURITY_CODE~TRANSFER_VALUE,'
                    'f237~10~SECURITY_CODE~TRANSFER_PREMIUM_RATIO')


def parse_convertible_bonds(records, observed_at, params):
    """Preserve nulls and raw records; quotes are observations, not historical terms."""
    observed = pd.Timestamp(observed_at)
    if pd.isna(observed) or observed.tzinfo is None:
        raise ValueError('Convertible bond observation time must include a timezone')
    rows = []
    for record in records:
        security = record.get('SECUCODE', '')
        if not re.fullmatch(r'\d{6}\.(SH|SZ)', security):
            raise ValueError('Invalid convertible bond security code')
        code, market = security.split('.')
        if record.get('SECURITY_CODE') != code or record.get('TRADE_MARKET') != {'SH': 'CNSESH', 'SZ': 'CNSESZ'}[market]:
            raise ValueError('Convertible bond code or market mismatch')
        stock = record.get('CONVERT_STOCK_CODE', '')
        if re.fullmatch(r'6\d{5}', stock):
            stock += '.SS'
        elif re.fullmatch(r'(00|30)\d{4}', stock):
            stock += '.SZ'
        elif re.fullmatch(r'(43|83|87|92)\d{4}', stock):
            stock += '.BJ'
        else:
            raise ValueError('Invalid convertible bond underlying stock code')
        raw = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False)
        rows.append({
            'bond_code': code + ('.SS' if market == 'SH' else '.SZ'),
            'bond_name': record.get('SECURITY_NAME_ABBR'), 'stock_code': stock,
            'stock_name': record.get('SECURITY_SHORT_NAME'), 'list_date': record.get('LISTING_DATE'),
            'de_listed_date': record.get('DELIST_DATE'), 'convert_date': record.get('TRANSFER_START_DATE'),
            'maturity_date': record.get('EXPIRE_DATE'),
            'premium_rate': record.get('TRANSFER_PREMIUM_RATIO'),
            'convert_price': record.get('TRANSFER_PRICE'), 'convert_value': record.get('TRANSFER_VALUE'),
            'observed_at': observed.tz_convert('UTC').floor('us'), 'source': CB_URL,
            'source_params': json.dumps(params, sort_keys=True), 'raw_record': raw,
            'raw_sha256': hashlib.sha256(raw.encode()).hexdigest(),
        })
    frame = pd.DataFrame(rows, columns=CB_COLUMNS)
    if frame.empty or frame.bond_code.duplicated().any():
        raise ValueError('Convertible bond catalogue is empty or contains duplicate securities')
    if frame[['bond_name', 'stock_name']].isna().any().any() or (frame[['bond_name', 'stock_name']] == '').any().any():
        raise ValueError('Convertible bond catalogue lacks security names')
    for column in ['list_date', 'de_listed_date', 'convert_date', 'maturity_date']:
        frame[column] = pd.to_datetime(frame[column], format='ISO8601', errors='raise').dt.strftime('%Y%m%d')
    for column in ['premium_rate', 'convert_price', 'convert_value']:
        frame[column] = pd.to_numeric(frame[column].mask(frame[column].isin(['', '-'])), errors='raise')
        if not np.isfinite(frame[column].dropna()).all():
            raise ValueError('Convertible bond catalogue contains non-finite values')
    if (frame[['convert_price', 'convert_value']] <= 0).any().any():
        raise ValueError('Convertible bond conversion price or value must be positive when known')
    if (frame['convert_date'] > frame['maturity_date']).any():
        raise ValueError('Convertible bond conversion starts after maturity')
    return frame.sort_values('bond_code').reset_index(drop=True)
