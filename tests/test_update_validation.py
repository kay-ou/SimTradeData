import json
import os
from pathlib import Path
import struct
import subprocess
from types import SimpleNamespace
import zipfile

import pytest

from simtradedata import update_validation as validation
from simtradedata.writers.duckdb_writer import DuckDBWriter


@pytest.fixture(autouse=True)
def completed(monkeypatch):
    monkeypatch.setattr(validation, 'completed_session', lambda market: '2026-12-04')


def database(root, missing=None):
    with DuckDBWriter(str(root / 'cn.duckdb')) as writer:
        writer.conn.execute('CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)')
        for day in ['2026-12-01','2026-12-02','2026-12-03','2026-12-04']:
            writer.conn.execute('INSERT INTO exchange_calendar VALUES (?,true)', [day])
            for symbol in ['000001.SZ','600000.SS']:
                if missing == (symbol, day):
                    continue
                writer.conn.execute('INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES (?,?,1,1.1,.9,1,100,100)', [symbol, day])
        for symbol in ['000001.SZ','600000.SS']:
            writer.conn.execute("INSERT INTO stock_metadata(symbol,listed_date) VALUES (?,'2026-12-01')", [symbol])


def scope(**extra):
    return {'dataset':'daily','start_date':'2026-12-01','end_date':'2026-12-04',**extra}


def test_current_max_date_cannot_hide_one_security_historical_gap(tmp_path):
    database(tmp_path, missing=('000001.SZ','2026-12-02'))
    report = validation.validate_updates(tmp_path, [scope()])
    assert report['status'] == 'fail'
    assert any(row['unit'] == '000001.SZ' and '2026-12-02' in row['detail'] for row in report['failed_units'])
    assert json.loads(open(report['report_path']).read())['status'] == 'fail'
    with pytest.raises(validation.UpdateValidationError):
        validation.require_updates(tmp_path, [scope()])


def test_stored_snapshot_accepts_calendar_gaps_but_rejects_invalid_quotes(tmp_path):
    database(tmp_path, missing=('000001.SZ', '2026-12-02'))
    assert validation.require_updates(tmp_path, [scope(coverage='stored')])['status'] == 'pass'
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("UPDATE stocks SET close=0 WHERE symbol='000001.SZ'")
    report = validation.validate_updates(tmp_path, [scope(coverage='stored')])
    assert report['status'] == 'fail'
    assert any(row['unit'] == 'daily_quality' for row in report['failed_units'])


@pytest.mark.parametrize('source,fundamentals,stored', [('tdx', '0', True), ('tdx', '1', False), ('all', '0', False)])
def test_full_publication_selects_host_snapshot_scope(tmp_path, monkeypatch, source, fundamentals, stored):
    database(tmp_path, missing=('000001.SZ', '2026-12-02'))
    monkeypatch.setenv('SIMTRADE_DATA_DOWNLOAD_SOURCE', source)
    monkeypatch.setenv('SIMTRADE_DATA_INCLUDE_FUNDAMENTALS', fundamentals)
    original = validation.require_updates
    def require(root, scopes):
        daily = next(item for item in scopes if item['dataset'] == 'daily')
        return original(root, [scope(**{key: value for key, value in daily.items()
                                      if key not in {'dataset', 'start_date'}})])
    monkeypatch.setattr(validation, 'require_updates', require)
    monkeypatch.setattr('sys.argv', ['validation', '--data-dir', str(tmp_path), '--market', 'cn'])
    assert validation.main() == (0 if stored else 1)


def test_partial_daily_scope_does_not_require_unrelated_stock_or_valuation(tmp_path):
    database(tmp_path, missing=('600000.SS','2026-12-02'))
    assert validation.require_updates(tmp_path, [scope(symbols=['000001.SZ'])])['status'] == 'pass'


@pytest.mark.parametrize('missing, expected', [('2026-12-01', 0), ('2026-12-02', 1)])
def test_delta_acceptance_checks_new_days_without_rechecking_baseline(tmp_path, monkeypatch, missing, expected):
    database(tmp_path, missing=('000001.SZ',missing))
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stock_metadata(symbol,security_type) VALUES ('159503.SZ','2')")
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES ('159503.SZ','2026-12-01',1,1,1,1,100,100)")
    observed = []
    original = validation.require_updates
    def require(root, scopes):
        observed.extend(scopes)
        return original(root, [item for item in scopes if item['dataset']=='daily'])
    monkeypatch.setattr(validation, 'require_updates', require)
    monkeypatch.setattr('sys.argv', ['validation', '--data-dir', str(tmp_path), '--market', 'cn', '--last-sync', '2026-12-01'])
    assert validation.main() == expected
    assert [item['dataset'] for item in observed] == ['integrity', 'daily', 'valuation', 'benchmark', 'stock_status']
    assert all(item['start_date']=='2026-12-02' and item['end_date']=='2026-12-04' for item in observed[1:])
    assert observed[1]['symbols'] == ['000001.SZ', '600000.SS']
    assert observed[2]['symbols'] == observed[1]['symbols']


@pytest.mark.parametrize('base', ['bad-date', '2026-12-04', '2026-12-05'])
def test_delta_acceptance_rejects_invalid_or_nonadvancing_base(tmp_path, monkeypatch, base):
    monkeypatch.setattr('sys.argv', ['validation', '--data-dir', str(tmp_path), '--market', 'cn', '--last-sync', base])
    with pytest.raises(SystemExit) as error:
        validation.main()
    assert error.value.code == 2


def test_stock_etf_daily_scope_does_not_validate_unrequested_index_rows(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES ('000013.SS','2026-12-04',100,100,99,100.001,100,100)")
    assert validation.require_updates(tmp_path, [scope()])['status'] == 'pass'
    report = validation.validate_updates(tmp_path, [scope(symbols=['000013.SS'])])
    assert report['status'] == 'fail'
    assert any(row['unit']=='daily_quality' for row in report['failed_units'])


def test_large_daily_scope_checks_every_batch_and_preserves_tail_failures(tmp_path):
    database(tmp_path)
    symbols = [f'600{i:03d}.SS' for i in range(1, 131)]
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        for symbol in symbols:
            writer.conn.execute("INSERT INTO stock_metadata(symbol,listed_date) VALUES (?,'2026-12-01')", [symbol])
            for day in ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04']:
                writer.conn.execute('INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES (?,?,1,1.1,.9,1,100,100)', [symbol, day])
    assert validation.require_updates(tmp_path, [scope(symbols=symbols)])['status'] == 'pass'
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("DELETE FROM stocks WHERE symbol=? AND date='2026-12-03'", [symbols[-1]])
    report = validation.validate_updates(tmp_path, [scope(symbols=symbols)])
    assert report['status'] == 'fail'
    failures = [row for row in report['failed_units'] if row['unit'] == symbols[-1]]
    assert len(failures) == 1 and '2026-12-03' in failures[0]['detail']


def test_confirmed_exit_and_halt_are_excluded_without_inventing_prices(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("UPDATE stock_metadata SET de_listed_date='2026-12-02' WHERE symbol='000001.SZ'")
        writer.conn.execute("DELETE FROM stocks WHERE symbol='000001.SZ' AND date>='2026-12-02'")
        writer.conn.execute("DELETE FROM stocks WHERE symbol='600000.SS' AND date='2026-12-03'")
        writer.conn.execute("INSERT INTO stock_status VALUES ('20261203','HALT','[\"600000.SS\"]')")
    assert validation.require_updates(tmp_path, [scope()])['status'] == 'pass'


def test_delisted_stock_history_is_still_checked_before_exit(tmp_path):
    database(tmp_path, missing=('000001.SZ','2026-12-02'))
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("UPDATE stock_metadata SET de_listed_date='2026-12-03' WHERE symbol='000001.SZ'")
        writer.conn.execute("DELETE FROM stocks WHERE symbol='000001.SZ' AND date>='2026-12-03'")
    report = validation.validate_updates(tmp_path, [scope()])
    assert report['status'] == 'fail'
    assert any(row['unit']=='000001.SZ' and '2026-12-02' in row['detail'] for row in report['failed_units'])


@pytest.mark.parametrize('missing', [None, ('000001.SZ', '2026-12-02')])
def test_confirmed_retirement_without_exact_date_cannot_pass_or_claim_trading_days(tmp_path, missing):
    database(tmp_path, missing=missing)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("UPDATE stock_metadata SET listing_status='0',de_listed_date=NULL WHERE symbol='000001.SZ'")
    report = validation.validate_updates(tmp_path, [scope()])
    assert report['status'] == 'fail'
    failures = [row for row in report['failed_units'] if row['unit']=='000001.SZ']
    assert len(failures) == 1
    assert '终止上市日期未核实' in failures[0]['detail']
    assert '应有交易日' not in failures[0]['detail']
    assert validation.require_updates(tmp_path, [scope(symbols=['600000.SS'])])['status'] == 'pass'


def test_stage_failure_blocks_success_even_when_database_coverage_passes(tmp_path):
    database(tmp_path)
    report = validation.validate_updates(tmp_path, [scope()], [{'unit':'provider','detail':'connection failed'}])
    assert report['status'] == 'fail' and report['failed_units'][0]['unit'] == 'provider'


def test_missing_calendar_is_not_treated_as_zero_missing_days(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("DELETE FROM exchange_calendar WHERE date='2026-12-02'")
    assert validation.validate_updates(tmp_path, [scope()])['status'] == 'fail'


def test_reported_write_count_does_not_prove_calendar_or_financial_success(tmp_path):
    database(tmp_path)
    for dataset in ['calendar','fundamentals']:
        report = validation.validate_updates(tmp_path, [{'dataset':dataset,'start_date':'2026-09-01','end_date':'2026-12-04'}])
        assert report['status'] == 'fail'


def test_empty_or_unknown_scope_never_passes(tmp_path):
    assert validation.validate_updates(tmp_path, [])['status'] == 'fail'
    assert validation.validate_updates(tmp_path, [{'dataset':'unknown'}])['status'] == 'fail'


def test_uncompleted_trading_day_cannot_pass_as_empty_scope(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-12-07',true)")
    report = validation.validate_updates(tmp_path, [scope(start_date='2026-12-07',end_date='2026-12-07')])
    assert report['status'] == 'fail'
    assert '尚无已结束的交易日' in report['failed_units'][0]['detail']


@pytest.mark.parametrize('market', ['cn', 'us'])
def test_confirmed_weekend_scope_has_no_required_bars(tmp_path, market):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO exchange_calendar VALUES ('2026-12-05',false),('2026-12-06',false)")
    report = validation.validate_updates(tmp_path, [scope(market=market,start_date='2026-12-05',end_date='2026-12-06')])
    assert report['status'] == 'pass'


def test_effective_scope_reports_completed_cutoff(tmp_path):
    database(tmp_path)
    report = validation.validate_updates(tmp_path, [scope(end_date='2026-12-06')])
    assert report['status'] == 'pass'
    assert report['effective_scopes'][0]['end_date'] == '2026-12-04'
    assert report['source_completeness_verified'] is False


def test_unknown_listing_bound_is_reported_as_uncertainty(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path / 'cn.duckdb')) as writer:
        writer.conn.execute("UPDATE stock_metadata SET listed_date=NULL WHERE symbol='000001.SZ'")
        writer.conn.execute("DELETE FROM stocks WHERE symbol='000001.SZ' AND date='2026-12-01'")
    report = validation.validate_updates(tmp_path, [scope(symbols=['000001.SZ'])])
    assert report['status'] == 'fail'
    assert '上市日期未核实' in report['failed_units'][0]['detail']


def test_fresh_source_cannot_certify_uncompleted_bars(tmp_path):
    database(tmp_path)
    source = tmp_path / 'day.zip'
    bars = b''.join(struct.pack('<IIIIIfII', day,100,110,90,100,100.,100,0)
                    for day in [20261204,20261207])
    with zipfile.ZipFile(source,'w') as archive:
        archive.writestr('vipdoc/sz/lday/sz000001.day',bars)
    report = validation.validate_updates(tmp_path, [scope(source_path=str(source),require_fresh=True,symbols=['000001.SZ'])])
    assert report['status'] == 'fail'
    assert any('未完成交易日' in row['detail'] for row in report['failed_units'])


def test_source_archive_detects_partial_import_without_requiring_other_datasets(tmp_path):
    database(tmp_path, missing=('000001.SZ','2026-12-02'))
    source = tmp_path / 'day.zip'
    bars = b''.join(struct.pack('<IIIIIfII', day,100,110,90,100,100.,100,0)
                    for day in [20261201,20261202,20261203,20261204])
    with zipfile.ZipFile(source,'w') as archive:
        archive.writestr('vipdoc/sz/lday/sz000001.day',bars)
    report = validation.validate_updates(tmp_path, [scope(source_path=str(source),symbols=['000001.SZ'])])
    assert report['status'] == 'fail' and '源包' in report['failed_units'][0]['detail']


def test_source_acceptance_respects_confirmed_listing_and_exit_dates(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path/'cn.duckdb')) as writer:
        writer.conn.execute("UPDATE stock_metadata SET de_listed_date='2026-12-04' WHERE symbol='000001.SZ'")
        writer.conn.execute("DELETE FROM stocks WHERE symbol='000001.SZ' AND date='2026-12-04'")
    source = tmp_path/'day.zip'
    bars = b''.join(struct.pack('<IIIIIfII',day,100,110,90,100,100.,100,0)
                    for day in [20261130,20261201,20261202,20261203,20261204])
    with zipfile.ZipFile(source,'w') as archive:
        archive.writestr('vipdoc/sz/lday/sz000001.day',bars)
    requested = scope(start_date='2026-11-30',source_path=str(source),symbols=['000001.SZ'])
    assert validation.require_updates(tmp_path,[requested])['status']=='pass'
    with DuckDBWriter(str(tmp_path/'cn.duckdb')) as writer:
        writer.conn.execute("DELETE FROM stocks WHERE symbol='000001.SZ' AND date='2026-12-02'")
    assert validation.validate_updates(tmp_path,[requested])['status']=='fail'


@pytest.mark.parametrize('after_export', [False, True])
def test_direct_release_stops_before_packaging_or_publish_when_acceptance_fails(tmp_path, after_export):
    project = tmp_path / 'project'
    scripts = project / 'scripts'
    scripts.mkdir(parents=True)
    release = scripts / 'release_data.sh'
    release.write_text((Path(__file__).resolve().parents[1] / 'scripts/release_data.sh').read_text())
    fake = tmp_path / 'python-stub'
    fake.write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
a=sys.argv[1:]
if a[:2]==['-m','simtradedata.update_validation']:
    if os.environ['AFTER_EXPORT']=='1' and '--export-dir' not in a: sys.exit(0)
    sys.exit(1)
if a[0]=='scripts/export_parquet.py':
    p=Path('data/export/cn');p.mkdir(parents=True,exist_ok=True)
    (p/'manifest.json').write_text(json.dumps({'version':'2026-12-04'}))
    sys.exit(0)
sys.exit(99)
''')
    fake.chmod(0o755)
    env = {**os.environ,'PYTHON':str(fake),'AFTER_EXPORT':str(int(after_export)),'LOCAL_RELEASE_DIR':str(tmp_path/'releases')}
    result = subprocess.run(['bash',str(release),'--market','cn','--publish-targets','local'],env=env,capture_output=True,text=True,timeout=15)
    assert result.returncode != 0
    assert not (tmp_path/'releases').exists()
    assert (project/'data/export/cn/manifest.json').exists() == after_export


def test_daily_release_does_not_allow_disabling_integrity(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/run_daily.sh'
    env = {**os.environ,'INTEGRITY_STRICT':'0','LOCK_FILE':str(tmp_path/'lock'),'LOG_DIR':str(tmp_path/'logs')}
    result = subprocess.run(['bash',str(script)],env=env,capture_output=True,text=True,timeout=10)
    assert result.returncode == 1 and 'cannot be disabled' in result.stdout
    assert not (tmp_path/'logs').exists()


def test_us_download_includes_completed_target_day_and_validates_declared_scope(tmp_path, monkeypatch):
    from scripts import download_us
    calls = []
    class Downloader:
        def __init__(self, **kwargs):
            self.failed_stocks = []
            self.writer = SimpleNamespace(conn=SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchall=lambda: [])), close=lambda:None)
        def get_stock_list(self): return ['AAPL.US']
        def get_incremental_start_date(self,*args): return '2026-12-04'
        def download_ohlcv_batch(self,symbols,start,end,pbar):
            calls.append(('ohlcv',end))
            return 1
        def download_global_data(self,start,end): calls.append(('global',end))
    monkeypatch.setattr(download_us,'USDownloader',Downloader)
    monkeypatch.setattr(download_us,'US_DUCKDB_PATH',tmp_path/'us.duckdb')
    monkeypatch.setattr(download_us,'LOCK_FILE',str(tmp_path/'lock'))
    monkeypatch.setattr(download_us,'END_DATE',None)
    monkeypatch.setattr(validation,'require_updates',lambda root,scopes,*args,**kwargs: calls.append(('verify',scopes)))
    download_us.download_us_data(['AAPL'],skip_fundamentals=True,skip_metadata=True)
    assert ('ohlcv','2026-12-05') in calls and ('global','2026-12-05') in calls
    scopes = next(value for key,value in calls if key=='verify')
    assert all(row['end_date']=='2026-12-04' and row['symbols']==['AAPL.US'] for row in scopes)


def market_database(root, market='us', day='2026-12-04', money=None):
    symbol = 'AAPL.US' if market == 'us' else '000001.SZ'
    with DuckDBWriter(str(root / f'{market}.duckdb')) as writer:
        writer.conn.execute('INSERT INTO stocks(symbol,date,open,high,low,close,volume,money) VALUES (?,?,1,1.1,.9,1,100,?)', [symbol,day,money])
        writer.conn.execute('INSERT INTO benchmark(date,open,high,low,close,volume,money) VALUES (?,1,1.1,.9,1,100,?)', [day,money])
        writer.conn.execute('INSERT INTO valuation(symbol,date,pe_ttm) VALUES (?,?,10)', [symbol,day])
        writer.conn.execute('INSERT INTO stock_metadata(symbol,listed_date) VALUES (?,?)', [symbol,day])
        if market == 'cn':
            writer.conn.execute('CREATE TABLE exchange_calendar(date DATE PRIMARY KEY,is_trading_day BOOLEAN)')
            writer.conn.execute('INSERT INTO exchange_calendar VALUES (?,true)', [day])
    return symbol


@pytest.mark.parametrize('dataset', ['daily','benchmark'])
@pytest.mark.parametrize('money,valid', [(None,True),(100,True),(-1,False),(float('inf'),False),(float('nan'),False)])
def test_us_quality_preserves_unknown_amount_but_rejects_invalid_amount(tmp_path, dataset, money, valid):
    symbol = market_database(tmp_path, money=money)
    requested = {'dataset':dataset,'market':'us','start_date':'2026-12-04','end_date':'2026-12-04','symbols':[symbol]}
    report = validation.validate_updates(tmp_path, [requested])
    assert (report['status']=='pass') == valid
    if money is None:
        with DuckDBWriter(str(tmp_path/'us.duckdb')) as writer:
            assert writer.conn.execute('SELECT money FROM stocks').fetchone()[0] is None


@pytest.mark.parametrize('dataset', ['daily','benchmark'])
def test_cn_quality_still_requires_observed_amount(tmp_path, dataset):
    symbol = market_database(tmp_path, market='cn')
    report = validation.validate_updates(tmp_path, [scope(dataset=dataset,symbols=[symbol],start_date='2026-12-04')])
    assert report['status']=='fail'
    assert any(row['unit'] in {'daily_quality','benchmark_quality'} for row in report['failed_units'])


@pytest.mark.parametrize('dataset', ['daily','benchmark'])
@pytest.mark.parametrize('field,value', [('open',None),('close',0),('high',.5),('volume',None),('volume',-1)])
def test_us_unknown_amount_does_not_waive_ohlcv_quality(tmp_path, dataset, field, value):
    symbol = market_database(tmp_path)
    table = 'stocks' if dataset == 'daily' else 'benchmark'
    with DuckDBWriter(str(tmp_path/'us.duckdb')) as writer:
        writer.conn.execute(f'UPDATE {table} SET {field}=?', [value])
    report = validation.validate_updates(tmp_path, [{'dataset':dataset,'market':'us','start_date':'2026-12-04','end_date':'2026-12-04','symbols':[symbol]}])
    assert report['status']=='fail'
    assert any(row['unit'] in {'daily_quality','benchmark_quality'} for row in report['failed_units'])


@pytest.mark.parametrize('dataset', ['daily','valuation','benchmark'])
def test_single_day_us_scope_checks_the_requested_session(tmp_path, dataset):
    symbol = market_database(tmp_path, money=100)
    requested = {'dataset':dataset,'market':'us','start_date':'2026-12-04','end_date':'2026-12-04','symbols':[symbol]}
    assert validation.require_updates(tmp_path,[requested])['status']=='pass'
    table = {'daily':'stocks','valuation':'valuation','benchmark':'benchmark'}[dataset]
    with DuckDBWriter(str(tmp_path/'us.duckdb')) as writer:
        writer.conn.execute(f'DELETE FROM {table}')
    assert validation.validate_updates(tmp_path,[requested])['status']=='fail'


@pytest.mark.parametrize('market,first,last', [('cn','2026-11-20','2026-11-22'),('us','2026-11-20','2026-11-22'),('us','2026-11-25','2026-11-26')])
@pytest.mark.parametrize('dataset', ['benchmark','stock_status'])
def test_historical_closed_end_uses_last_session_and_detects_missing_record(tmp_path, market, first, last, dataset):
    market_database(tmp_path,market=market,day=first,money=100)
    with DuckDBWriter(str(tmp_path/f'{market}.duckdb')) as writer:
        if market == 'cn':
            for day in ['2026-11-21','2026-11-22']:
                writer.conn.execute('INSERT INTO exchange_calendar VALUES (?,false)',[day])
        for kind in ['ST','HALT']:
            writer.write_stock_status(first.replace('-',''),kind,[])
    requested = {'dataset':dataset,'market':market,'start_date':first,'end_date':last}
    assert validation.require_updates(tmp_path,[requested])['status']=='pass'
    with DuckDBWriter(str(tmp_path/f'{market}.duckdb')) as writer:
        writer.conn.execute(f"DELETE FROM {dataset}")
    report = validation.validate_updates(tmp_path,[requested])
    assert report['status']=='fail'
    assert any(first in row['detail'] for row in report['failed_units'])


def test_index_date_union_cannot_hide_one_missing_index_snapshot(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path/'cn.duckdb')) as writer:
        writer.write_index_constituents('20261130','000016.SS',['000001.SZ'])
        writer.write_index_constituents('20261130','000300.SS',['600000.SS'])
    report = validation.validate_updates(tmp_path,[{'dataset':'index_constituents','start_date':'2026-11-01','end_date':'2026-12-04'}])
    assert report['status']=='fail'
    assert any(row['unit']=='000905.SS/2026-11-30' for row in report['failed_units'])


def test_float_repair_validates_the_requested_stock_quarter_not_global_count(tmp_path):
    database(tmp_path)
    with DuckDBWriter(str(tmp_path/'cn.duckdb')) as writer:
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,a_floats) VALUES ('000001.SZ','2026-09-30',100)")
    report = validation.validate_updates(tmp_path,[{'dataset':'a_floats','expected_units':{'2026-09-30':['000001.SZ','600000.SS']}}])
    assert report['status']=='fail' and report['failed_units'][0]['unit']=='600000.SS/2026-09-30'


def test_worker_success_code_without_acceptance_cannot_complete_job(tmp_path):
    from simtradedata.web.jobs import JobManager
    manager = JobManager(tmp_path)
    job = {'status':'running','stage':'prepare','logs':[],
           'request':scope(mode='auto',symbols=['000001.SZ']), 'after':None}
    process = SimpleNamespace(stdout=[],wait=lambda:0)
    request_file = tmp_path/'request.json'
    request_file.write_text('{}')
    manager._watch(job,process,request_file)
    assert job['status']=='failed'
    assert any('验收报告' in row for row in job['logs'])
