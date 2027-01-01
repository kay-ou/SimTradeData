import copy
import json

import pandas as pd
import pytest

from simtradedata.tw_government import supplement_government_balances, verified_balance_snapshot


def snapshot():
    balance = pd.DataFrame({'公司代號': ['2330'], '年度': ['115'], '季別': ['3'], '出表日期': ['1151201'],
        '資產總計': ['2000'], '負債總計': ['1000'], '歸屬於母公司業主之權益合計': ['1000'],
        '流動資產': ['500'], '流動負債': ['100'], '每股參考淨值': ['10']})
    basic = pd.DataFrame({'公司代號': ['2330'], '公司簡稱': ['台積電'], '出表日期': ['1151130'],
                          '已發行普通股數或TDR原股發行股數': ['100000']})
    meta = {'nid': 94831, 'license_name': '政府資料開放授權條款-第1版',
            'quality_check_time': {'date': '2026-12-01 22:59:00'},
            'data_fields': [{'name': '資產總計', 'uri': 'schema/DollarfloatTWD'}]}
    return balance, basic, meta


def test_balance_archive_uses_witness_day_and_verified_twd_thousand_units():
    balance, basic, meta = snapshot()
    frame, proof = verified_balance_snapshot(balance, basic, meta, meta, '.TW', '2026-12-16')
    assert frame.total_assets.iloc[0] == 2000000
    assert frame.total_shareholder_equity.iloc[0] == 1000000
    assert frame.publ_date.iloc[0] == '2026-12-02' and frame.date.iloc[0] == pd.Timestamp('2026-09-30')
    assert proof['share_counts_used_only_for_unit_check'] is True
    assert 'total_shares' not in frame and 'net_profit' not in frame


def test_current_file_cannot_be_backdated_to_an_older_quality_record():
    balance, basic, meta = snapshot()
    balance['出表日期'] = '1151202'
    with pytest.raises(ValueError, match='newer'):
        verified_balance_snapshot(balance, basic, meta, meta, '.TW', '2026-12-16')
    balance['出表日期'] = '1151201'
    with pytest.raises(ValueError, match='after the price cutoff'):
        verified_balance_snapshot(balance, basic, meta, meta, '.TW', '2026-12-01')


def test_wrong_currency_or_uncalibrated_amounts_never_enter_balances():
    balance, basic, meta = snapshot()
    wrong = copy.deepcopy(meta)
    wrong['data_fields'][0]['uri'] = 'schema/DollarfloatUSD'
    with pytest.raises(ValueError, match='TWD'):
        verified_balance_snapshot(balance, basic, wrong, meta, '.TW', '2026-12-16')
    balance['歸屬於母公司業主之權益合計'] = '1000000'
    frame, _ = verified_balance_snapshot(balance, basic, meta, meta, '.TW', '2026-12-16')
    assert frame.empty


def test_insurance_missing_current_fields_and_parent_equity_remain_unknown():
    balance, basic, meta = snapshot()
    balance = balance.drop(columns=['流動資產', '流動負債'])
    balance['權益總計'] = balance['歸屬於母公司業主之權益合計']
    balance['歸屬於母公司業主之權益合計'] = ''
    frame, proof = verified_balance_snapshot(balance, basic, meta, meta, '.TW', '2026-12-16')
    assert frame.total_assets.iloc[0] == 2000000
    assert pd.isna(frame.total_shareholder_equity.iloc[0])
    assert 'total_current_assets' not in frame and 'total_current_liability' not in frame
    assert proof['total_equity_fallback_for_unit_check_only'] is True


def test_securities_industry_parent_equity_column_keeps_the_same_basis():
    balance, basic, meta = snapshot()
    balance = balance.rename(columns={'歸屬於母公司業主之權益合計': '歸屬於母公司業主權益合計'})
    frame, _ = verified_balance_snapshot(balance, basic, meta, meta, '.TW', '2026-12-16')
    assert frame.total_shareholder_equity.iloc[0] == 1000000


def test_government_equity_schema_can_establish_the_statements_twd_currency():
    balance, basic, meta = snapshot()
    meta['data_fields'] = [{'name': '權益總計', 'uri': 'schema/DollarfloatTWD'}]
    frame, _ = verified_balance_snapshot(balance, basic, meta, meta, '.TW', '2026-12-16')
    assert frame.total_assets.iloc[0] == 2000000


def test_resume_restores_evidence_for_already_saved_dates_and_records_unverified_sources(tmp_path):
    balance, basic, meta = snapshot()
    data, output = tmp_path / 'data', tmp_path / 'supplements'
    release = data / 'deskx-releases/tw'
    release.mkdir(parents=True)
    (release / 'data-tw-test.json').write_text(json.dumps({'date_range': {'end': '2026-12-16'}}))
    raw = output / 'raw/government-vintage'
    raw.mkdir(parents=True)
    target = output / 'tw'
    target.mkdir()
    (target / 'fundamentals').mkdir()
    original = {'market': 'tw', 'datasets': {}, 'evidence': {}, 'unresolved': []}
    (target / 'manifest.json').write_text(json.dumps(original))
    for nid in [94831, 91967, 94833]:
        balance.to_csv(raw / f'{nid}.csv', index=False)
        metadata = copy.deepcopy(meta)
        metadata['nid'] = nid
        if nid == 94833:
            metadata['data_fields'][0]['uri'] = 'schema/Dollarstatistics'
        (raw / f'{nid}.metadata.json').write_text(json.dumps({'payload': metadata}))
    for nid in [18419, 25036]:
        basic.to_csv(raw / f'{nid}.csv', index=False)
        (raw / f'{nid}.metadata.json').write_text(json.dumps({'payload': meta}))
    supplement_government_balances(data, output)
    saved = (target / 'fundamentals/2330.TW.parquet').read_bytes()
    (target / 'manifest.json').write_text(json.dumps(original))
    result = supplement_government_balances(data, output)
    assert result['datasets']['fundamentals'] == 2
    assert result['evidence']['2330.TW']['financials']['currency'] == 'TWD'
    assert len(result['evidence']['2330.TW']['financials']['supplementary_sources']) == 1
    assert '94833' in result['government_balance_unresolved']
    assert (target / 'fundamentals/2330.TW.parquet').read_bytes() == saved
