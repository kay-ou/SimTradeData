"""SEC financials must respect disclosure dates, amendments and split units."""

import copy

import pandas as pd
import pytest

from simtradedata.fetchers.sec_facts import valuation_from_facts
from simtradedata.writers.duckdb_writer import DuckDBWriter


def facts():
    units = {}
    quarters = [("2025-01-01", "2025-03-31", "2025-05-01"),
                ("2025-04-01", "2025-06-30", "2025-08-01"),
                ("2025-07-01", "2025-09-30", "2025-11-01"),
                ("2025-10-01", "2025-12-31", "2026-01-05")]
    for tag, value in [("NetIncomeLoss", 25), ("Revenues", 250), ("StockholdersEquity", 1000)]:
        rows = []
        for i, (start, end, filed) in enumerate(quarters):
            row = dict(end=end, filed=filed, val=value, form="10-Q", accn=str(i))
            if tag != "StockholdersEquity":
                row["start"] = start
            rows.append(row)
        units[tag] = {"units": {"USD": rows}}
    shares = {"units": {"shares": [dict(end="2025-12-31", filed="2026-01-05",
                                        val=100, form="10-Q", accn="3")]}}
    return {"facts": {"us-gaap": units, "dei": {"EntityCommonStockSharesOutstanding": shares}}}


@pytest.mark.parametrize("ratio", [4., .25])
def test_disclosures_and_splits_use_matching_share_basis(ratio):
    prices = pd.DataFrame({"close": [100., 100., 100./ratio], "volume": [10., 10., 10.*ratio]},
                          index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]))
    valuation, fundamentals = valuation_from_facts(facts(), prices, pd.Series([ratio], index=prices.index[-1:]))
    assert prices.index[0] not in valuation.index  # filing day is still unavailable
    assert valuation.pe_ttm.tolist() == pytest.approx([100., 100.])
    assert valuation.pb.tolist() == pytest.approx([10., 10.])
    assert valuation.ps_ttm.tolist() == pytest.approx([10., 10.])
    assert valuation.turnover_rate.tolist() == pytest.approx([10., 10.])
    assert valuation.total_shares.tolist() == pytest.approx([100., 100.*ratio])
    assert valuation.a_floats.isna().all()
    assert fundamentals.loc["2025-12-31", "publ_date"] == "2026-01-06"


def test_future_amendment_cannot_change_earlier_valuations():
    payload = facts()
    amendment = copy.copy(payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"][-1])
    amendment.update(filed="2026-02-01", val=125, form="10-Q/A", accn="amendment")
    payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].append(amendment)
    prices = pd.DataFrame({"close": 100., "volume": 10.}, index=pd.to_datetime(["2026-01-06", "2026-02-02"]))
    valuation, _ = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.tolist() == pytest.approx([100., 50.])


def test_missing_quarter_and_stale_disclosures_stay_unknown():
    payload = facts()
    payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].pop(1)
    prices = pd.DataFrame({"close": 100., "volume": 10.}, index=pd.to_datetime(["2026-01-06", "2026-10-01"]))
    valuation, _ = valuation_from_facts(payload, prices, None)
    assert prices.index[0] in valuation.index
    assert pd.isna(valuation.loc[prices.index[0], "pe_ttm"])
    assert valuation.loc[prices.index[0], "pb"] == pytest.approx(10.)
    assert valuation.pe_ttm.isna().all()
    assert prices.index[1] not in valuation.index


@pytest.mark.parametrize("repeat_ytd", [False, True])
def test_ytd_subtraction_supplies_the_fourth_quarter(repeat_ytd):
    payload = facts()
    rows = payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
    rows[-1].update(start="2025-01-01", val=100, form="10-K")
    rows.append(dict(start="2025-01-01", end="2025-09-30", filed="2025-11-01", val=75, form="10-Q", accn="2"))
    if repeat_ytd:
        rows.append(dict(start="2025-01-01", end="2025-09-30", filed="2026-01-05", val=75, form="10-K", accn="3"))
    rows.append(dict(start="2026-01-01", end="2026-03-31", filed="2026-05-01", val=35, form="10-Q", accn="next-q1"))
    prices = pd.DataFrame({"close": [100., 100.], "volume": [10., 10.]}, index=pd.to_datetime(["2026-01-06", "2026-05-02"]))
    valuation, fundamentals = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.iloc[0] == pytest.approx(100.)
    assert valuation.pe_ttm.iloc[1] == pytest.approx(10000. / 110.)
    assert fundamentals.loc["2025-12-31", "net_profit_ratio"] == pytest.approx(10.)
    assert fundamentals.loc["2025-12-31", "publ_date"] == "2026-01-06"


@pytest.mark.parametrize("form", ["10-K", "10-K/A"])
@pytest.mark.parametrize("repeat_revised_ytd", [False, True])
def test_restatement_requires_compatible_ytd_before_restoring_q4(form, repeat_revised_ytd):
    payload = facts()
    rows = payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
    rows[-1].update(start="2025-01-01", val=100, form="10-K")
    rows.append(dict(start="2025-01-01", end="2025-09-30", filed="2025-11-01", val=75, form="10-Q", accn="2"))
    rows.append(dict(start="2025-01-01", end="2025-12-31", filed="2026-02-01", val=85, form=form, accn="restatement"))
    if repeat_revised_ytd:
        rows.append(dict(start="2025-01-01", end="2025-09-30", filed="2026-02-01", val=60, form=form, accn="restatement"))
    rows.append(dict(start="2026-01-01", end="2026-03-31", filed="2026-05-01", val=35, form="10-Q", accn="next-q1"))
    dates = pd.to_datetime(["2026-01-06", "2026-02-01", "2026-02-02", "2026-05-02"])
    prices = pd.DataFrame({"close": 100., "volume": 10.}, index=dates)
    valuation, fundamentals = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.iloc[:2].tolist() == pytest.approx([100., 100.])
    assert valuation.pe_ttm.iloc[2] == pytest.approx(10000. / 85.)
    if repeat_revised_ytd:
        assert valuation.pe_ttm.iloc[3] == pytest.approx(10000. / 110.)
    else:
        assert pd.isna(valuation.pe_ttm.iloc[3])
    # A future restatement must not erase or change the first published Q4.
    assert fundamentals.loc["2025-12-31", "publ_date"] == "2026-01-06"
    assert fundamentals.loc["2025-12-31", "net_profit_ratio"] == pytest.approx(10.)


def test_original_filing_with_changed_comparatives_does_not_reuse_old_ytd():
    from simtradedata.fetchers.sec_facts import filing_snapshots
    payload = facts()
    rows = payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
    rows[-1].update(start="2025-01-01", val=100, form="10-K")
    rows.extend([
        dict(start="2024-01-01", end="2024-12-31", filed="2025-05-01", val=80, form="10-Q", accn="0"),
        dict(start="2025-01-01", end="2025-09-30", filed="2025-11-01", val=75, form="10-Q", accn="2"),
        # A restatement can appear in an original 10-K, not only a /A form.
        dict(start="2024-01-01", end="2024-12-31", filed="2026-01-05", val=70, form="10-K", accn="3"),
    ])
    _, fundamentals = filing_snapshots(payload)
    assert pd.Timestamp("2025-12-31") not in fundamentals.index


def test_sequential_ytd_preserves_revenue_and_gross_profit_quarters():
    payload = facts()
    gaap = payload["facts"]["us-gaap"]
    gaap["GrossProfit"] = copy.deepcopy(gaap["Revenues"])
    for tag, annual, ytd in [("Revenues", 1000., 750.), ("GrossProfit", 400., 300.)]:
        rows = gaap[tag]["units"]["USD"]
        rows[-1].update(start="2025-01-01", val=annual, form="10-K")
        rows.append(dict(start="2025-01-01", end="2025-09-30", filed="2025-11-01", val=ytd, form="10-Q", accn="2"))
    prices = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    _, fundamentals = valuation_from_facts(payload, prices, None)
    assert fundamentals.loc["2025-12-31", "net_profit_ratio"] == pytest.approx(10.)
    assert fundamentals.loc["2025-12-31", "gross_income_ratio"] == pytest.approx(40.)


def test_goods_only_revenue_is_not_used_as_total_company_revenue():
    payload = facts()
    us_gaap = payload["facts"]["us-gaap"]
    us_gaap["SalesRevenueGoodsNet"] = us_gaap.pop("Revenues")
    prices = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    valuation, fundamentals = valuation_from_facts(payload, prices, None)
    assert valuation.ps_ttm.isna().all()
    assert "net_profit_ratio" not in fundamentals


@pytest.mark.parametrize("denominator", [1000., 0.])
def test_zero_income_keeps_valid_zero_returns(denominator):
    payload = facts()
    gaap = payload["facts"]["us-gaap"]
    for row in gaap["NetIncomeLoss"]["units"]["USD"]:
        row["val"] = 0.
    for row in gaap["StockholdersEquity"]["units"]["USD"]:
        row["val"] = denominator
    gaap["Assets"] = copy.deepcopy(gaap["StockholdersEquity"])
    prices = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    valuation, _ = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.isna().all()
    if denominator:
        assert valuation.roe_ttm.tolist() == [0.]
        assert valuation.roa_ttm.tolist() == [0.]
    else:
        assert valuation.roe_ttm.isna().all()
        assert valuation.roa_ttm.isna().all()


@pytest.mark.parametrize("ambiguous_issuer", [False, True])
def test_rebuild_replaces_unsafe_values_and_keeps_backup(tmp_path, monkeypatch, ambiguous_issuer):
    import json
    import zipfile
    from concurrent.futures import ThreadPoolExecutor
    from scripts import repair_us_valuation

    # Threads make this small integration test independent of OS process IPC.
    monkeypatch.setattr(repair_us_valuation, "ProcessPoolExecutor", ThreadPoolExecutor)
    database = tmp_path / "us.duckdb"
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [100.], "volume": [10.]},
            index=pd.DatetimeIndex(["2026-01-06"], name="date")))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": [999.]},
            index=pd.DatetimeIndex(["2026-01-06"], name="date")))
    payload = facts()
    payload["cik"] = 123
    archive = tmp_path / "facts.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("CIK0000000123.json", json.dumps(payload))
    mapping = tmp_path / "tickers.json"
    issuer_rows = [[123, "Test", "TEST", "Nasdaq"]]
    if ambiguous_issuer:
        issuer_rows.insert(0, [456, "Other issuer", "TEST", "Nasdaq"])
    mapping.write_text(json.dumps({"fields": ["cik", "name", "ticker", "exchange"],
                                   "data": issuer_rows}))
    quotes = tmp_path / "quotes"
    quotes.mkdir()
    (quotes / "batch-0000.json").write_text(json.dumps({"quoteResponse": {
        "result": [{"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY", "longName": "Test Common Stock"}]}}))
    output = tmp_path / "audit"
    if ambiguous_issuer:
        with pytest.raises(ValueError, match="Empty financial rebuild"):
            repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
        with DuckDBWriter(str(database)) as writer:
            assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.
        output = tmp_path / "confirmed-audit"
    repair_us_valuation.rebuild(database, archive, mapping, quotes, output, allow_empty=ambiguous_issuer)
    with DuckDBWriter(str(database)) as writer:
        if ambiguous_issuer:
            assert writer.conn.execute("SELECT COUNT(*) FROM valuation").fetchone()[0] == 0
            assert json.loads((output / "result.json").read_text())["unresolved"] == [
                {"symbol": "TEST.US", "reason": "ambiguous SEC issuer mapping"}]
        else:
            assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == pytest.approx(100.)
            assert writer.conn.execute("SELECT date,publ_date FROM fundamentals ORDER BY date").fetchall() == [
                (pd.Timestamp("2025-09-30").date(), "20251102"),
                (pd.Timestamp("2025-12-31").date(), "20260106")]
    import duckdb
    with duckdb.connect(str(output / "us.before.duckdb"), read_only=True) as reader:
        assert reader.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.


@pytest.fixture
def repair_inputs(tmp_path, monkeypatch):
    import json
    import zipfile
    from concurrent.futures import ThreadPoolExecutor
    from scripts import repair_us_valuation
    monkeypatch.setattr(repair_us_valuation, "ProcessPoolExecutor", ThreadPoolExecutor)
    database = tmp_path / "us.duckdb"
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [100.], "volume": [10.]},
            index=pd.to_datetime(["2026-01-06"])))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": [999.]}, index=pd.to_datetime(["2026-01-06"])))
    archive = tmp_path / "facts.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("CIK0000000123.json", json.dumps({**facts(), "cik": 123}))
    mapping = tmp_path / "tickers.json"
    mapping.write_text(json.dumps({"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}))
    quotes = tmp_path / "quotes"
    quotes.mkdir()
    (quotes / "batch-0000.json").write_text(json.dumps({"quoteResponse": {
        "result": [{"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY", "longName": "Test Common Stock"}]}}))
    return database, archive, mapping, quotes, tmp_path / "audit"


@pytest.mark.parametrize("invalid_input", ["missing", "empty", "malformed", "no_quotes"])
def test_bad_quote_inputs_preserve_existing_financials(repair_inputs, invalid_input):
    from scripts.repair_us_valuation import rebuild
    database, archive, mapping, quotes, output = repair_inputs
    if invalid_input == "missing":
        quotes = quotes / "does-not-exist"
    else:
        quote_file = quotes / "batch-0000.json"
        if invalid_input == "empty":
            quote_file.unlink()
        elif invalid_input == "malformed":
            quote_file.write_text("{")
        else:
            quote_file.write_text('{"quoteResponse":{"result":[]}}')
    with pytest.raises(ValueError):
        rebuild(database, archive, mapping, quotes, output)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.
    assert not output.exists()


@pytest.mark.parametrize("mapping_text", ["{", "[]", "{}",
    '{"fields":["ticker"],"data":[]}',
    '{"fields":["ticker","cik"],"data":[["TEST"]]}',
    '{"fields":["ticker","cik"],"data":[["TEST",true]]}',
    '{"fields":["ticker","cik"],"data":[["TEST",0]]}'])
def test_invalid_ticker_maps_do_not_create_staging(repair_inputs, mapping_text):
    from scripts.repair_us_valuation import rebuild
    database, archive, mapping, quotes, output = repair_inputs
    mapping.write_text(mapping_text)
    with pytest.raises(ValueError, match="Invalid SEC ticker map"):
        rebuild(database, archive, mapping, quotes, output)
    assert not output.exists()
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.


@pytest.mark.parametrize("failure", ["archive_copy", "backup_copy", "wal"])
def test_uncommitted_staging_failure_can_retry_same_directory(repair_inputs, monkeypatch, failure):
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_run = repair_us_valuation.subprocess.run
    original_exists = repair_us_valuation.Path.exists

    def copy(command, **kwargs):
        destination = str(command[-1])
        if ((failure == "archive_copy" and destination.endswith("companyfacts.zip"))
                or (failure == "backup_copy" and destination.endswith("us.before.duckdb"))):
            raise OSError("injected copy failure")
        return original_run(command, **kwargs)

    def exists(path):
        return True if failure == "wal" and str(path) == str(database) + ".wal" else original_exists(path)

    monkeypatch.setattr(repair_us_valuation.subprocess, "run", copy)
    monkeypatch.setattr(repair_us_valuation.Path, "exists", exists)
    with pytest.raises((OSError, RuntimeError)):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    assert not output.exists()
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.
    monkeypatch.setattr(repair_us_valuation.subprocess, "run", original_run)
    monkeypatch.setattr(repair_us_valuation.Path, "exists", original_exists)
    repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 100.


def test_commit_acknowledgement_failure_keeps_publication_evidence(repair_inputs, monkeypatch):
    import duckdb
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_commit = DuckDBWriter.commit

    def commit(writer):
        original_commit(writer)
        raise OSError("commit acknowledgement interrupted")

    monkeypatch.setattr(DuckDBWriter, "commit", commit)
    with pytest.raises((OSError, duckdb.Error)):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    assert (output / "staged/tickers.json").is_file()
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 100.
    monkeypatch.setattr(DuckDBWriter, "commit", original_commit)
    repair_us_valuation.publish_repair(database, output)


def test_archive_replacement_cannot_change_staged_source(repair_inputs, monkeypatch):
    import hashlib
    import json
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    original_sha = repair_us_valuation._sha
    def replace_original(path):
        digest = original_sha(path)
        if str(path).endswith("companyfacts.zip"):
            archive.write_bytes(b"replaced original archive")
        return digest
    monkeypatch.setattr(repair_us_valuation, "_sha", replace_original)
    repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    assert json.loads((output / "result.json").read_text())["archive_sha256"] == original_hash
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 100.


def test_committed_repair_publication_can_resume_without_rebuilding(repair_inputs, monkeypatch):
    import json
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_run = repair_us_valuation.subprocess.run
    interrupted = []
    def fail_publication(command, **kwargs):
        if command[0] == "cp" and "us_facts" in command[-1] and not interrupted:
            interrupted.append(True)
            raise OSError("injected publication failure")
        return original_run(command, **kwargs)
    monkeypatch.setattr(repair_us_valuation.subprocess, "run", fail_publication)
    with pytest.raises(OSError, match="publication failure"):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 100.
        stored = json.loads(writer.conn.execute("SELECT report FROM _us_repair_runs").fetchone()[0])
        assert stored["publication_status"] == "pending"
        metadata = output / "metadata"
        metadata.mkdir()
        writer._export_metadata(metadata, market="us")
        assert json.loads((metadata / "us_financial_sources.json").read_text())["after"]["valuation"] == 1
    def no_staging(task):
        raise AssertionError("a committed repair must not be staged again")
    monkeypatch.setattr(repair_us_valuation, "_stage", no_staging)
    repair_us_valuation.publish_repair(database, output)
    report = json.loads((output / "result.json").read_text())
    assert report["publication_status"] == "complete"
    assert report["after"]["valuation"] == 1
    receipt = json.loads((database.parent / "us_facts/CIK0000000123.receipt.json").read_text())
    assert receipt["retrieved_at_utc"] is None
    assert receipt["imported_at_utc"]


def test_superseded_repair_cannot_overwrite_newer_sources(repair_inputs, monkeypatch):
    import json
    import zipfile
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_publish = repair_us_valuation._publish_repair
    def fail_old_publication(*args):
        raise OSError("old publication interrupted")
    monkeypatch.setattr(repair_us_valuation, "_publish_repair", fail_old_publication)
    with pytest.raises(OSError):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    monkeypatch.setattr(repair_us_valuation, "_publish_repair", original_publish)
    payload = {**facts(), "cik": 123}
    for row in payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]:
        row["val"] = 75.
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("CIK0000000123.json", json.dumps(payload))
    newer = output.with_name("newer-audit")
    repair_us_valuation.rebuild(database, archive, mapping, quotes, newer)
    source_file = database.parent / "us_facts/CIK0000000123.json"
    sidecar = database.parent / "us_financial_sources.json"
    before = (source_file.read_bytes(), sidecar.read_bytes())
    with pytest.raises(ValueError, match="superseded"):
        repair_us_valuation.publish_repair(database, output)
    assert (source_file.read_bytes(), sidecar.read_bytes()) == before
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == pytest.approx(100./3.)


def test_uncommitted_repair_retry_requires_new_output(repair_inputs):
    from scripts.repair_us_valuation import rebuild
    database, archive, mapping, quotes, output = repair_inputs
    output.mkdir()
    with pytest.raises(ValueError, match="new output directory"):
        rebuild(database, archive, mapping, quotes, output, allow_empty=True)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.


def test_new_rebuild_cannot_silently_republish_old_inputs(repair_inputs):
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    old_report = (output / "result.json").read_bytes()
    new_archive = archive.with_name("new-companyfacts.zip")
    new_archive.write_bytes(b"different snapshot")
    with pytest.raises(ValueError, match="--resume-publication"):
        repair_us_valuation.rebuild(database, new_archive, mapping, quotes, output)
    assert (output / "result.json").read_bytes() == old_report
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 100.


def test_mismatched_replacement_counts_rollback_under_optimization(repair_inputs, monkeypatch):
    if __debug__:
        import subprocess
        import sys
        result = subprocess.run([sys.executable, "-O", "-B", "-m", "pytest", "-q",
            __file__ + "::test_mismatched_replacement_counts_rollback_under_optimization"],
            capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        return
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_stage = repair_us_valuation._stage

    def incorrect_count(task):
        result = original_stage(task)
        result["valuation_rows"] += 1
        return result

    monkeypatch.setattr(repair_us_valuation, "_stage", incorrect_count)
    with pytest.raises(ValueError, match="row counts"):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 999.
    assert not output.exists()


@pytest.mark.parametrize("receipt_state", ["missing", "incomplete"])
def test_missing_eligible_issuer_quote_does_not_clear_other_history(repair_inputs, receipt_state):
    import json
    import zipfile
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    payload = {**facts(), "cik": 456}
    with zipfile.ZipFile(archive, "a") as file:
        file.writestr("CIK0000000456.json", json.dumps(payload))
    mapping.write_text(json.dumps({"fields": ["cik", "ticker"], "data": [[123, "TEST"], [456, "OTHER"]]}))
    if receipt_state == "incomplete":
        (quotes / "batch-0001.json").write_text(json.dumps({"quoteResponse": {"result": [{"symbol": "OTHER", "quoteType": "EQUITY", "longName": "Test Common Stock"}]}}))
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("OTHER.US", pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"])))
        writer.write_valuation("OTHER.US", pd.DataFrame({"pe_ttm": [888.]}, index=pd.to_datetime(["2026-01-06"])))
    with pytest.raises(ValueError, match="OTHER.US"):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output, allow_empty=True)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation ORDER BY symbol").fetchall() == [(888.,), (999.,)]
    assert not output.exists()


@pytest.mark.parametrize("invalid_facts", [None, []])
def test_malformed_issuer_facts_cannot_partially_replace_history(repair_inputs, invalid_facts):
    import json
    import zipfile
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    malformed = {"cik": 456}
    if invalid_facts is not None:
        malformed["facts"] = invalid_facts
    with zipfile.ZipFile(archive, "a") as file:
        file.writestr("CIK0000000456.json", json.dumps(malformed))
    mapping.write_text(json.dumps({"fields": ["cik", "ticker"], "data": [[123, "TEST"], [456, "OTHER"]]}))
    (quotes / "batch-0001.json").write_text(json.dumps({"quoteResponse": {"result": [{"symbol": "OTHER", "quoteType": "EQUITY", "longName": "Test Common Stock", "currency": "USD"}]}}))
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("OTHER.US", pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"])))
        writer.write_valuation("OTHER.US", pd.DataFrame({"pe_ttm": [888.]}, index=pd.to_datetime(["2026-01-06"])))
    with pytest.raises(ValueError, match="Malformed SEC"):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT pe_ttm FROM valuation ORDER BY symbol").fetchall() == [(888.,), (999.,)]
    assert not output.exists()


def test_failed_journal_completion_does_not_publish_complete_reports(repair_inputs, monkeypatch):
    import json
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_publish = repair_us_valuation._publish_repair

    def fail_journal(*args):
        with monkeypatch.context() as scoped:
            scoped.setattr(repair_us_valuation.duckdb, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("journal unavailable")))
            return original_publish(*args)

    monkeypatch.setattr(repair_us_valuation, "_publish_repair", fail_journal)
    with pytest.raises(OSError, match="journal unavailable"):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    assert not (output / "result.json").exists()
    assert not (database.parent / "us_financial_sources.json").exists()
    with DuckDBWriter(str(database)) as writer:
        assert json.loads(writer.conn.execute("SELECT report FROM _us_repair_runs").fetchone()[0])["publication_status"] == "pending"
    monkeypatch.setattr(repair_us_valuation, "_publish_repair", original_publish)
    assert repair_us_valuation.publish_repair(database, output)["publication_status"] == "complete"


def test_later_disclosed_ratio_gets_conservative_quarter_publication():
    from simtradedata.fetchers.sec_facts import filing_snapshots
    payload = facts()
    gaap = payload["facts"]["us-gaap"]
    gaap["Assets"] = {"units": {"USD": [{**row, "val": 2000} for row in gaap["StockholdersEquity"]["units"]["USD"]]}}
    revenue = gaap["Revenues"]["units"]["USD"].pop()
    _, early = filing_snapshots(payload)
    assert early.loc["2025-12-31", "roa"] == 1.25
    assert early.loc["2025-12-31", "publ_date"] == "2026-01-06"
    revenue.update(filed="2026-02-01", accn="late revenue", form="10-Q/A")
    gaap["Revenues"]["units"]["USD"].append(revenue)
    _, later = filing_snapshots(payload)
    assert later.loc["2025-12-31", "net_profit_ratio"] == 10.
    assert later.loc["2025-12-31", "publ_date"] == "2026-02-02"
    assert later.loc["2025-12-31", "roa"] == 1.25


def test_unverified_split_keeps_earlier_valuation_and_allows_new_share_disclosure():
    payload = facts()
    shares = payload["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    shares.append({"end": "2026-02-03", "filed": "2026-02-04", "val": 400, "form": "10-Q", "accn": "new shares"})
    prices = pd.DataFrame({"close": [100., 25., 25.], "volume": [10., 40., 40.]}, index=pd.to_datetime(["2026-02-01", "2026-02-03", "2026-02-05"]))
    splits = pd.Series([4.], index=pd.to_datetime(["2026-02-03"]))
    splits.attrs["unverified_dates"] = ["2026-02-03"]
    valuation, _ = valuation_from_facts(payload, prices, splits)
    assert valuation.index.tolist() == list(prices.index[[0, 2]])
    assert valuation.pe_ttm.tolist() == pytest.approx([100., 100.])


def test_issuer_fundamentals_allow_classes_while_valuations_require_class_shares(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    monkeypatch.setattr("yfinance.Ticker", lambda symbol: SimpleNamespace(info={"symbol": symbol, "currency": "USD", "quoteType": "EQUITY", "longName": "Test Common Stock"}))
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "GOOG"], [123, "GOOGL"]]}
    monkeypatch.setattr(fetcher, "_get", lambda *a: facts())
    assert not fetcher.fetch_fundamentals("GOOGL.US").empty
    with pytest.raises(ValueError, match="share classes"):
        fetcher.cik_for_symbol("GOOGL.US")


def test_concurrent_json_writes_use_independent_temporaries(tmp_path, monkeypatch):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Barrier
    from simtradedata.fetchers.sec_facts import _write_json
    barrier = Barrier(2)
    write = Path.write_text

    def synchronize(path, *args, **kwargs):
        result = write(path, *args, **kwargs)
        if path.suffix == ".tmp":
            barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(Path, "write_text", synchronize)
    target = tmp_path / "shared.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda value: _write_json(target, {"value": value}), [1, 2]))
    assert json.loads(target.read_text())["value"] in (1, 2)
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("kind", ["facts", "quote"])
def test_concurrent_fetchers_publish_consistent_cache_pairs(tmp_path, monkeypatch, kind):
    import json
    import time
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from simtradedata.fetchers import sec_facts
    calls = []
    fetchers = [sec_facts.SecFactsFetcher(tmp_path) for _ in range(2)]

    def provider(*args, **kwargs):
        calls.append(True)
        time.sleep(0.05)
        payload = {"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY", "longName": "Test Common Stock"} if kind == "quote" else {"value": 1}
        return SimpleNamespace(info=payload, content=json.dumps(payload).encode(), json=lambda: payload, raise_for_status=lambda: None)

    if kind == "quote":
        monkeypatch.setattr(sec_facts.yf, "Ticker", provider)
        for fetcher in fetchers:
            fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
        def operation(fetcher):
            return fetcher.cik_for_symbol("TEST.US")
        path = tmp_path / "TEST.US.quote.json"
    else:
        monkeypatch.setattr(sec_facts.requests, "get", provider)
        def operation(fetcher):
            return fetcher._get("https://example.test/facts", "facts.json")
        path = tmp_path / "facts.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(operation, fetchers))
    assert results[0] == results[1]
    assert len(calls) == 1
    assert sec_facts._cached_payload(path, path.with_suffix(".receipt.json")) is not None


@pytest.mark.parametrize("kind", ["facts", "quote"])
def test_cache_rejects_paths_outside_its_store_before_network_or_writes(tmp_path, monkeypatch, kind):
    from simtradedata.fetchers import sec_facts
    fetcher = sec_facts.SecFactsFetcher(tmp_path / "cache")
    monkeypatch.setattr(sec_facts.requests, "get", lambda *a, **k: pytest.fail("invalid cache path reached provider"))
    monkeypatch.setattr(sec_facts.yf, "Ticker", lambda *a, **k: pytest.fail("invalid symbol reached provider"))
    with pytest.raises(ValueError, match="cache directory"):
        if kind == "facts":
            fetcher._get("https://example.test/facts", "../outside.json")
        else:
            fetcher.cik_for_symbol("../OUTSIDE.US")
    assert list((tmp_path / "cache").iterdir()) == []
    assert [path.name for path in tmp_path.iterdir()] == ["cache"]


def test_durable_provenance_survives_unreadable_sidecar(repair_inputs, monkeypatch):
    import json
    from pathlib import Path
    from scripts.repair_us_valuation import rebuild
    database, archive, mapping, quotes, output = repair_inputs
    rebuild(database, archive, mapping, quotes, output)
    original_read = Path.read_bytes
    sidecar = database.parent / "us_financial_sources.json"
    def unreadable(path):
        if path == sidecar:
            raise OSError("sidecar unreadable")
        return original_read(path)
    monkeypatch.setattr(Path, "read_bytes", unreadable)
    with DuckDBWriter(str(database)) as writer:
        metadata = output / "metadata"
        metadata.mkdir()
        writer._export_metadata(metadata, market="us")
    assert json.loads((metadata / "us_financial_sources.json").read_text())["publication_status"] == "complete"


@pytest.mark.parametrize("missing", ["directory", "source_and_receipt"])
def test_publication_requires_all_expected_artifacts(repair_inputs, monkeypatch, missing):
    import json
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    original_publish = repair_us_valuation._publish_repair
    def stop_publication(*args):
        raise OSError("publication delayed")
    monkeypatch.setattr(repair_us_valuation, "_publish_repair", stop_publication)
    with pytest.raises(OSError):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    monkeypatch.setattr(repair_us_valuation, "_publish_repair", original_publish)
    stage = output / "staged"
    stash = output / "stash"
    if missing == "directory":
        stage.rename(stash)
    else:
        stash.mkdir()
        for name in ("CIK0000000123.json", "CIK0000000123.receipt.json"):
            (stage / name).rename(stash / name)
    with pytest.raises(ValueError, match="artifact missing"):
        repair_us_valuation.publish_repair(database, output)
    with DuckDBWriter(str(database)) as writer:
        stored = json.loads(writer.conn.execute("SELECT report FROM _us_repair_runs").fetchone()[0])
        assert stored["publication_status"] == "pending"
        assert writer.conn.execute("SELECT pe_ttm FROM valuation").fetchone()[0] == 100.
    if missing == "directory":
        stash.rename(stage)
    else:
        for path in stash.iterdir():
            path.rename(stage / path.name)
    repair_us_valuation.publish_repair(database, output)
    assert json.loads((output / "result.json").read_text())["publication_status"] == "complete"


@pytest.mark.parametrize("export_method", ["full", "delta"])
@pytest.mark.parametrize("daily_ttm", [5., None])
def test_us_export_enrichment_waits_for_publication(tmp_path, export_method, daily_ttm):
    dates = pd.to_datetime(["2026-01-05", "2026-01-06"])
    output = tmp_path / "valuation"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": 100., "volume": 10.}, index=dates))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": 100., "roe_ttm": daily_ttm}, index=dates))
        # Simulate an existing legacy row whose disclosure date was unknown.
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,roe,roe_ttm) VALUES ('TEST.US','2025-09-30',999,999)")
        writer.write_fundamentals("TEST.US", pd.DataFrame({"roe": [20.], "roe_ttm": [999.],
            "publ_date": ["2026-01-06"]}, index=pd.to_datetime(["2025-12-31"])))
        if export_method == "full":
            writer._export_valuation_batch(output, market="us")
        else:
            writer._export_delta_valuation_table(output, "2026-01-01", "2026-01-06", market="us")
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert pd.isna(exported.roe.iloc[0])
    assert exported.roe.iloc[1] == 20.
    if daily_ttm is None:
        assert exported.roe_ttm.isna().all()
    else:
        assert exported.roe_ttm.tolist() == [5., 5.]


@pytest.mark.parametrize("export_method", ["full", "delta"])
@pytest.mark.parametrize("split_on_zero_volume", [False, True])
def test_us_export_preserves_zero_volume_source_quotes(tmp_path, export_method, split_on_zero_volume):
    dates = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"])
    source = pd.DataFrame({"open": [10., 11., 12.], "close": [10., 11., 12.],
                          "high": [10., 11., 12.], "low": [10., 11., 12.],
                          "volume": [0, 100, 0]}, index=dates)
    if split_on_zero_volume:
        source[["open", "close", "high", "low"]] = [[100.] * 4, [25.] * 4, [26.] * 4]
        source["volume"] = [100, 0, 100]
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", source)
        if split_on_zero_volume:
            writer.write_exrights("TEST.US", pd.DataFrame({"allotted_ps": [3.]}, index=dates[1:2]))
        if export_method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-01", "2026-01-07", market="us")
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert exported.close.tolist() == source.close.tolist()
    assert exported.volume.tolist() == source.volume.tolist()
    if split_on_zero_volume:
        assert exported.preclose.iloc[1:].tolist() == [25., 25.]


@pytest.mark.parametrize("export_method", ["full", "delta"])
def test_us_generated_halt_row_does_not_hide_split_reference(tmp_path, export_method):
    dates = pd.to_datetime(["2026-01-05", "2026-01-07"])
    source = pd.DataFrame({"open": [100., 25.], "close": [100., 25.],
                          "high": [100., 25.], "low": [100., 25.],
                          "volume": [100, 100]}, index=dates)
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", source)
        writer.write_exrights("TEST.US", pd.DataFrame({"allotted_ps": [3.]},
                              index=pd.to_datetime(["2026-01-06"])))
        writer.conn.execute("INSERT INTO stock_status(date,status_type,symbols) VALUES ('20260106','HALT','[\"TEST.US\"]')")
        if export_method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-01", "2026-01-07", market="us")
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert exported.preclose.iloc[-1] == 25.


@pytest.mark.parametrize("quote_type", ["EQUITY", "ETF"])
def test_sec_identity_rejects_non_common_equity(tmp_path, monkeypatch, quote_type):
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    monkeypatch.setattr("yfinance.Ticker", lambda ticker: SimpleNamespace(
        info={"symbol": ticker, "currency": "USD", "quoteType": quote_type}))
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    if quote_type == "EQUITY":
        assert fetcher.cik_for_symbol("TEST.US") == 123
    else:
        with pytest.raises(ValueError, match="common-equity identity"):
            fetcher.cik_for_symbol("TEST.US")


def test_sec_cached_quote_identity_is_hash_verified(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    info = {"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY", "longName": "Test Common Stock"}
    requests = []
    def ticker(symbol):
        requests.append(symbol)
        return SimpleNamespace(info=info)
    monkeypatch.setattr("yfinance.Ticker", ticker)
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    assert fetcher.cik_for_symbol("TEST.US") == 123
    path = tmp_path / "TEST.US.quote.json"
    original = path.read_bytes()
    path.write_text(json.dumps(info, indent=2) + "\n")
    assert path.read_bytes() != original
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert requests == ["TEST", "TEST"]


def test_invalid_identity_is_not_cached_and_can_recover(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    replies = [{"symbol": "TEST", "currency": "USD"},
               {"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY", "longName": "Test Common Stock"}]
    calls = []
    def ticker(symbol):
        calls.append(symbol)
        return SimpleNamespace(info=replies[len(calls)-1])
    monkeypatch.setattr("yfinance.Ticker", ticker)
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    with pytest.raises(ValueError, match="common-equity identity"):
        fetcher.cik_for_symbol("TEST.US")
    assert not (tmp_path / "TEST.US.quote.json").exists()
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert len(calls) == 2


@pytest.mark.parametrize("receipt", ["{", "{}", "null"])
def test_malformed_quote_receipts_are_cache_misses(tmp_path, monkeypatch, receipt):
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    calls = []
    def ticker(symbol):
        calls.append(symbol)
        return SimpleNamespace(info={"symbol": symbol, "currency": "USD", "quoteType": "EQUITY", "longName": "Test Common Stock"})
    monkeypatch.setattr("yfinance.Ticker", ticker)
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert calls == ["TEST"]
    (tmp_path / "TEST.US.quote.receipt.json").write_text(receipt)
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert calls == ["TEST", "TEST"]


@pytest.mark.parametrize("retrieved", [None, "2000-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"])
def test_import_time_does_not_refresh_source_cache(tmp_path, monkeypatch, retrieved):
    import hashlib
    import json
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    path = tmp_path / "tickers.json"
    path.write_text('{"old":true}')
    path.with_suffix(".receipt.json").write_text(json.dumps({
        "url": "https://example.test/tickers", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "retrieved_at_utc": retrieved, "imported_at_utc": pd.Timestamp.now(tz="UTC").isoformat(),
    }))
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(content=b'{"fresh":true}', json=lambda: {"fresh": True}, raise_for_status=lambda: None)
    monkeypatch.setattr("simtradedata.fetchers.sec_facts.requests.get", get)
    monkeypatch.setattr("simtradedata.fetchers.sec_facts.time.sleep", lambda _: None)
    assert SecFactsFetcher(tmp_path)._get("https://example.test/tickers", "tickers.json") == {"fresh": True}
    assert calls == ["https://example.test/tickers"]


@pytest.mark.parametrize("name,verified", [
    ("Test Common Stock", True), ("Test Ordinary Shares", True),
    ("Amarin Corporation plc", False),
    ("Amarin - American Depositary Shares representing 20 Ordinary Shares", False),
    ("Test ADR Common Stock", False), ("Test Preferred Stock", False),
    ("Preferred Bank - Common Stock", True), ("Unit Corporation - Common Stock", True),
])
def test_ordinary_unit_requires_explicit_non_depositary_evidence(name, verified):
    from simtradedata.fetchers.sec_facts import ordinary_share_unit
    assert ordinary_share_unit({"longName": name}) is verified


def test_official_directory_preserves_na_ticker_and_skips_footer():
    from simtradedata.fetchers.sec_facts import security_names
    raw = b"Nasdaq Traded|Symbol|Security Name\nY|NA|Nano Labs - Ordinary Shares\nFile Creation Time: 12032026||\n"
    assert security_names(raw) == {"NA": "Nano Labs - Ordinary Shares"}


@pytest.mark.parametrize("directory_name", [None, "Test Ordinary Shares", "Test ADS representing 20 Ordinary Shares"])
def test_bulk_unknown_units_keep_fundamentals_without_valuations(repair_inputs, directory_name):
    import json
    from scripts.repair_us_valuation import rebuild
    database, archive, mapping, quotes, output = repair_inputs
    path = quotes / "batch-0000.json"
    payload = json.loads(path.read_text())
    payload["quoteResponse"]["result"][0]["longName"] = "Amarin Corporation plc"
    path.write_text(json.dumps(payload))
    directory = None
    if directory_name is not None:
        directory = output.parent / "nasdaq.txt"
        directory.write_text("Symbol|Security Name\nTEST|" + directory_name + "\n")
    rebuild(database, archive, mapping, quotes, output, security_directory=directory)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT count(*) FROM fundamentals").fetchone()[0] > 0
        assert writer.conn.execute("SELECT count(*) FROM valuation").fetchone()[0] == (1 if directory_name == "Test Ordinary Shares" else 0)
    report = json.loads((output / "result.json").read_text())
    if directory_name != "Test Ordinary Shares":
        assert any("quote unit not verified" in row["reason"] for row in report["unresolved"])


@pytest.mark.parametrize("name", ["Test Common Stock", "Test ADS representing 20 Ordinary Shares"])
def test_live_units_use_the_same_evidence_and_preserve_ratios(tmp_path, monkeypatch, name):
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    quote = {"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY", "longName": "Amarin Corporation plc"}
    monkeypatch.setattr("yfinance.Ticker", lambda _: SimpleNamespace(info=quote))
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    monkeypatch.setattr(fetcher, "_get", lambda url, filename, **kwargs: {"TEST": name} if filename == "securities.txt" else facts())
    prices = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    fundamentals, valuation = fetcher.fetch_stock_detail("TEST.US", prices, None)
    assert not fundamentals.empty
    assert valuation.empty is ("ADS" in name)


def test_in_memory_ticker_map_refreshes_after_disk_receipt_expires(tmp_path, monkeypatch):
    import hashlib
    import json
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher, SEC_TICKERS_URL
    first = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    next_map = {"fields": ["cik", "ticker"], "data": [[456, "TEST"]]}
    path = tmp_path / "tickers.json"
    path.write_text(json.dumps(first))
    receipt = path.with_suffix(".receipt.json")
    receipt.write_text(json.dumps({"url": SEC_TICKERS_URL, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                   "retrieved_at_utc": pd.Timestamp.now(tz="UTC").isoformat()}))
    monkeypatch.setattr("yfinance.Ticker", lambda _: SimpleNamespace(info={"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY"}))
    monkeypatch.setattr("simtradedata.fetchers.sec_facts.time.sleep", lambda _: None)
    requests = []
    def get(url, **kwargs):
        requests.append(url)
        return SimpleNamespace(content=json.dumps(next_map).encode(), json=lambda: next_map, raise_for_status=lambda: None)
    monkeypatch.setattr("simtradedata.fetchers.sec_facts.requests.get", get)
    fetcher = SecFactsFetcher(tmp_path)
    assert fetcher.cik_for_symbol("TEST.US") == 123
    meta = json.loads(receipt.read_text())
    meta["retrieved_at_utc"] = "2000-01-01T00:00:00+00:00"
    receipt.write_text(json.dumps(meta))
    assert fetcher.cik_for_symbol("TEST.US") == 456
    assert requests == [SEC_TICKERS_URL]


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("age_hours", [0, 24])
def test_publication_resume_preserves_only_newer_valid_identity_pairs(repair_inputs, monkeypatch, valid, age_hours):
    import hashlib
    import json
    from scripts import repair_us_valuation
    database, archive, mapping, quotes, output = repair_inputs
    publish = repair_us_valuation._publish_repair
    monkeypatch.setattr(repair_us_valuation, "_publish_repair", lambda *args: (_ for _ in ()).throw(OSError("delayed")))
    with pytest.raises(OSError):
        repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
    monkeypatch.setattr(repair_us_valuation, "_publish_repair", publish)
    cache = database.parent / "us_facts"
    cache.mkdir(exist_ok=True)
    path = cache / "CIK0000000123.json"
    new = dict(facts(), cik=123, fresh=True)
    path.write_text(json.dumps(new))
    receipt = path.with_suffix(".receipt.json")
    receipt.write_text(json.dumps({"url": "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000123.json",
                                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest() if valid else "invalid",
                                  "retrieved_at_utc": (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=age_hours)).isoformat()}))
    before = path.read_bytes(), receipt.read_bytes()
    repair_us_valuation.publish_repair(database, output)
    if valid:
        assert (path.read_bytes(), receipt.read_bytes()) == before
    else:
        assert path.read_bytes() == (output / "staged" / path.name).read_bytes()


@pytest.mark.parametrize("method", ["full", "delta"])
@pytest.mark.parametrize("middle_close,middle_volume,expected", [(0., 100, 25.), (25., 0, 25.)])
def test_split_reference_close_and_date_advance_together(tmp_path, method, middle_close, middle_volume, expected):
    dates = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"])
    output = tmp_path / "quotes"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [100., middle_close, 25.], "volume": [100, middle_volume, 100]}, index=dates))
        writer.write_exrights("TEST.US", pd.DataFrame({"allotted_ps": [3.]}, index=dates[1:2]))
        if method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-01", "2026-01-07", market="us")
    assert pd.read_parquet(output / "TEST.US.parquet").preclose.iloc[-1] == expected


@pytest.mark.parametrize("method", ["full", "delta"])
@pytest.mark.parametrize("retained_quote", [False, True])
def test_valuation_asof_never_uses_excluded_quotes(tmp_path, method, retained_quote):
    output = tmp_path / "valuation"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-22"])))
        writer.write_exrights("TEST.US", pd.DataFrame({"allotted_ps": [3.], "bonus_ps": [1.]}, index=pd.to_datetime(["2026-06-22"])))
        writer.write_valuation("TEST.US", pd.DataFrame({"total_shares": [100.]}, index=pd.to_datetime(["2026-06-23"])))
        if retained_quote:
            writer.write_market_data("TEST.US", pd.DataFrame({"close": [30.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        if method == "full":
            writer._export_valuation_batch(output, market="us")
        else:
            writer._export_delta_valuation_table(output, "2026-06-21", "2026-06-23", market="us")
    path = output / "TEST.US.parquet"
    if retained_quote:
        assert pd.read_parquet(path).total_value.iloc[0] == 3000.
    else:
        assert not path.exists()


def test_full_market_export_preserves_previous_package_on_supplement_failure(tmp_path, monkeypatch):
    from simtradedata import etf_research
    destination = tmp_path / "published"
    destination.mkdir()
    (destination / "manifest.json").write_text("old verified package")
    (destination / "stocks").mkdir()
    (destination / "stocks" / "old.parquet").write_bytes(b"old prices")
    before = {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()}
    def corrupt(*args):
        raise ValueError("ETF dataset corrupt")
    monkeypatch.setattr(etf_research, "export", corrupt)
    with DuckDBWriter(str(tmp_path / "cn.duckdb")) as writer:
        writer.write_market_data("600000.SS", pd.DataFrame({"close": [10.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        writer.write_benchmark(pd.DataFrame({"date": pd.to_datetime(["2015-01-01", "2026-06-23"]),
                                           "open": [3000., 4000.], "high": [3010., 4010.],
                                           "low": [2990., 3990.], "close": [3000., 4000.], "volume": [100, 100]}))
        with pytest.raises(ValueError, match="ETF dataset corrupt"):
            writer.export_to_parquet(str(destination))
    assert {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()} == before


def test_full_us_export_rejects_scope_mutated_by_progress_callback(tmp_path):
    destination = tmp_path / "published"
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [100., 25.], "volume": [100, 100]}, index=pd.to_datetime(["2026-06-19", "2026-06-23"])))
        writer.export_to_parquet(str(destination), market="us")
        before = {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()}
        baseline = writer.conn.execute("SELECT * FROM _us_export_baselines").fetchall()
        def mutate(stage, progress):
            if stage == "stocks" and progress == 1:
                writer.write_exrights("TEST.US", pd.DataFrame({"allotted_ps": [3.], "bonus_ps": [1.]}, index=pd.to_datetime(["2026-06-22"])))
        with pytest.raises(ValueError, match="scope changed during export"):
            writer.export_to_parquet(str(destination), market="us", progress_callback=mutate)
        assert writer.conn.execute("SELECT * FROM _us_export_baselines").fetchall() == baseline
    assert {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()} == before


def test_issuer_fundamentals_survive_ambiguous_common_classes(repair_inputs):
    import json
    from scripts.repair_us_valuation import rebuild
    database, archive, mapping, quotes, output = repair_inputs
    mapping.write_text(json.dumps({"fields": ["cik", "ticker"], "data": [[123, "TEST"], [123, "TESTA"]]}))
    rebuild(database, archive, mapping, quotes, output)
    with DuckDBWriter(str(database)) as writer:
        assert writer.conn.execute("SELECT count(*) FROM fundamentals").fetchone()[0] > 0
        assert writer.conn.execute("SELECT count(*) FROM valuation").fetchone()[0] == 0


def test_revised_annual_does_not_subtract_an_old_reporting_basis():
    from simtradedata.fetchers.sec_facts import _derive_quarters
    start, q3, year = pd.to_datetime(["2025-01-01", "2025-09-30", "2025-12-31"])
    periods = {(start, q3): 90., (start, year): 85.}
    result = _derive_quarters(periods, {(start, q3): "old", (start, year): "amendment"})
    assert (pd.Timestamp("2025-10-01"), year) not in result
    periods[start, q3] = 75.
    result = _derive_quarters(periods, {(start, q3): "amendment", (start, year): "amendment"})
    assert result[pd.Timestamp("2025-10-01"), year] == 10.


def test_full_export_rejects_new_bar_from_metadata_callback(tmp_path):
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        def mutate(stage, progress):
            if stage == "metadata":
                writer.write_market_data("TEST.US", pd.DataFrame({"close": [26.], "volume": [100]}, index=pd.to_datetime(["2026-06-24"])))
        with pytest.raises(ValueError, match="coverage changed"):
            writer.export_to_parquet(str(tmp_path / "package"), market="us", progress_callback=mutate)
        assert not (tmp_path / "package").exists()
        assert writer.conn.execute("SELECT count(*) FROM _us_export_baselines").fetchone()[0] == 0


def test_delta_uses_one_snapshot_when_another_connection_changes_scope(tmp_path, monkeypatch):
    import duckdb
    import json
    database = tmp_path / "us.duckdb"
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [100.], "volume": [100]}, index=pd.to_datetime(["2026-06-19"])))
        writer.export_to_parquet(str(tmp_path / "base"), market="us")
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        original = writer._export_delta_table
        with duckdb.connect(str(database)) as concurrent:
            def change_after_stocks(table, *args, **kwargs):
                result = original(table, *args, **kwargs)
                if table == "stocks":
                    concurrent.execute("INSERT INTO exrights(symbol,date,allotted_ps,bonus_ps) VALUES ('TEST.US','2026-06-22',3,1)")
                return result
            monkeypatch.setattr(writer, "_export_delta_table", change_after_stocks)
            writer.export_delta(str(tmp_path / "delta"), "2026-06-19", "2026-06-23", market="us")
        scope = json.loads((tmp_path / "delta/metadata/us_history_cutoffs.json").read_text())
        assert scope == {"TEST.US": None}
        stored = json.loads(writer.conn.execute("SELECT history FROM _us_export_baselines WHERE version='2026-06-23'").fetchone()[0])
        assert stored == scope
        with pytest.raises(ValueError, match="full baseline"):
            writer.export_delta(str(tmp_path / "next"), "2026-06-23", "2026-06-24", market="us")


def test_full_export_coverage_ignores_another_connections_new_bar(tmp_path):
    import duckdb
    import json
    database = tmp_path / "us.duckdb"
    with DuckDBWriter(str(database)) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [25.], "volume": [100]}, index=pd.to_datetime(["2026-06-23"])))
        with duckdb.connect(str(database)) as concurrent:
            def add_bar(stage, progress):
                if stage == "metadata":
                    concurrent.execute("INSERT INTO stocks(symbol,date,close,volume) VALUES ('TEST.US','2026-06-24',26,100)")
            writer.export_to_parquet(str(tmp_path / "package"), market="us", progress_callback=add_bar)
        manifest = json.loads((tmp_path / "package/manifest.json").read_text())
        version = pd.read_parquet(tmp_path / "package/metadata/version.parquet").iloc[0].version
        quotes = pd.read_parquet(tmp_path / "package/stocks/TEST.US.parquet")
        assert manifest["version"] == version == "2026-06-23"
        assert quotes.date.max() == pd.Timestamp("2026-06-23")
        assert writer.get_max_date("stocks") == "2026-06-24"
        assert writer.conn.execute("SELECT version::VARCHAR FROM _us_export_baselines").fetchall() == [("2026-06-23",)]


def test_receipt_write_failure_preserves_valid_json(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from simtradedata.fetchers.sec_facts import _write_json
    path = tmp_path / "source.receipt.json"
    path.write_text('{"old":true}')
    def interrupted_replace(self, destination):
        raise OSError("injected interruption")
    monkeypatch.setattr(Path, "replace", interrupted_replace)
    with pytest.raises(OSError, match="interruption"):
        _write_json(path, {"new": True})
    assert json.loads(path.read_text()) == {"old": True}


@pytest.mark.parametrize("export_method", ["full", "delta"])
@pytest.mark.parametrize("market,symbol", [("us", "TEST.US"), ("cn", "000001.SZ")])
def test_null_close_does_not_advance_split_reference(tmp_path, export_method, market, symbol):
    dates = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"])
    data = pd.DataFrame({"open": [100., None, 25.], "close": [100., None, 25.],
                         "high": [100., None, 25.], "low": [100., None, 25.],
                         "volume": [100, 0, 100]}, index=dates)
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / f"{market}.duckdb")) as writer:
        writer.write_market_data(symbol, data)
        writer.write_exrights(symbol, pd.DataFrame({"allotted_ps": [3.]}, index=dates[1:2]))
        if export_method == "full":
            writer._export_stocks_batch(output, market=market)
        else:
            writer._export_delta_stocks_table(output, "2026-01-01", "2026-01-07", market=market)
    assert pd.read_parquet(output / f"{symbol}.parquet").preclose.iloc[-1] == 25.


@pytest.mark.parametrize("export_method", ["full", "delta"])
@pytest.mark.parametrize("invalid_publication", ["2025-12-01", "20251201"])
def test_legacy_publication_before_period_end_is_not_exported(tmp_path, export_method, invalid_publication):
    dates = pd.to_datetime(["2026-01-06", "2026-01-07"])
    out = tmp_path / "out"
    (out / "fundamentals").mkdir(parents=True)
    (out / "valuation").mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"close": [100., 100.], "volume": [100, 100]}, index=dates))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": [100., 100.]}, index=dates))
        writer.write_fundamentals("TEST.US", pd.DataFrame({"roe": [20.], "publ_date": ["2025-11-01"]}, index=pd.to_datetime(["2025-09-30"])))
        writer.conn.execute("INSERT INTO fundamentals(symbol,date,publ_date,roe) VALUES ('TEST.US','2025-12-31',?,999)", [invalid_publication])
        if export_method == "full":
            writer._export_fundamentals_batch(out / "fundamentals", market="us")
            writer._export_valuation_batch(out / "valuation", market="us")
        else:
            writer._export_delta_fundamentals_table(out / "fundamentals", "2026-01-01", "2026-01-07", market="us")
            writer._export_delta_valuation_table(out / "valuation", "2026-01-01", "2026-01-07", market="us")
    assert pd.read_parquet(out / "fundamentals/TEST.US.parquet").date.tolist() == [pd.Timestamp("2025-09-30")]
    assert pd.read_parquet(out / "valuation/TEST.US.parquet").roe.tolist() == [20., 20.]


def test_rejected_quotes_remain_retryable_after_later_dates_are_stored(tmp_path, monkeypatch):
    from scripts.download_us import USDownloader
    downloader = USDownloader(str(tmp_path / "us.duckdb"))
    dates = pd.to_datetime(["2026-01-05", "2026-01-07"])
    partial = pd.DataFrame({"close": [100., 100.], "volume": [10., 10.]}, index=dates)
    partial.attrs["source_invalid_dates"] = ["2026-01-06"]
    partial.attrs["source_actions"] = [{"date": "2026-01-06", "split": 4., "dividend": 0.}]
    monkeypatch.setattr(downloader.fetcher, "fetch_batch_ohlcv", lambda *args: ({"TEST.US": partial}, {}))
    assert downloader.download_ohlcv_batch(["TEST.US"], "2026-01-05", "2026-01-08") == 0
    downloader.writer.close()
    resumed = USDownloader(str(tmp_path / "us.duckdb"))
    assert resumed.get_incremental_start_date("TEST.US", "2015-01-01") == "2026-01-06"
    assert resumed.writer.conn.execute("SELECT date,allotted_ps FROM exrights WHERE symbol='TEST.US'").fetchone() == (
        pd.Timestamp("2026-01-06").date(), 3.)
    fixed = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    monkeypatch.setattr(resumed.fetcher, "fetch_batch_ohlcv", lambda *args: ({"TEST.US": fixed}, {}))
    assert resumed.download_ohlcv_batch(["TEST.US"], "2026-01-05", "2026-01-08") == 1
    assert resumed.get_incremental_start_date("TEST.US", "2015-01-01") == "2026-01-08"
    resumed.writer.close()


def test_unverified_refresh_cannot_overwrite_verified_us_financials():
    from simtradedata.validators.data_validator import DataQualityError
    with DuckDBWriter(":memory:") as writer:
        writer.write_fundamentals("TEST.US", pd.DataFrame({"date": ["2025-12-31"],
            "publ_date": ["2026-01-06"], "roe": [20.]}))
        with pytest.raises(DataQualityError, match="verified publication"):
            writer.write_fundamentals("TEST.US", pd.DataFrame({"date": ["2025-12-31"], "roe": [99.]}))
        assert writer.conn.execute("SELECT roe FROM fundamentals").fetchone()[0] == 20.
        estimate = pd.DataFrame({"date": ["2026-01-06"], "pe_ttm": [100.]})
        estimate.attrs["publication_times_verified"] = False
        with pytest.raises(DataQualityError, match="publication dates are unverified"):
            writer.write_valuation("TEST.US", estimate)


def test_combined_cash_share_action_is_withheld_until_new_disclosed_shares():
    payload = facts()
    payload["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"].append(
        dict(end="2026-01-08", filed="2026-01-09", val=100, form="10-Q", accn="after_action"))
    prices = pd.DataFrame({"close": 100., "volume": 10.}, index=pd.date_range("2026-01-06", "2026-01-12"))
    splits = pd.Series([1.319], index=pd.to_datetime(["2026-01-07"]))
    splits.attrs["unverified_dates"] = [pd.Timestamp("2026-01-07")]
    valuation, _ = valuation_from_facts(payload, prices, splits)
    assert valuation.index.tolist() == list(prices.index[[0, 4, 5, 6]])
    assert valuation.total_shares.tolist() == [100.] * len(valuation)


@pytest.mark.parametrize("export_method", ["full", "delta"])
def test_exports_preserve_raw_history_but_limit_unverified_adjustment_intervals(tmp_path, export_method):
    dates = pd.date_range("2026-01-05", periods=3)
    output = tmp_path / "stocks"
    output.mkdir()
    with DuckDBWriter(str(tmp_path / "us.duckdb")) as writer:
        writer.write_market_data("TEST.US", pd.DataFrame({"open": 100., "close": 100.,
            "high": 100., "low": 100., "volume": 10.}, index=dates))
        writer.write_valuation("TEST.US", pd.DataFrame({"pe_ttm": 100.}, index=dates))
        writer.write_exrights("TEST.US", pd.DataFrame({"date": [dates[1]], "allotted_ps": [.319], "bonus_ps": [10.]}))
        writer.write_trade_days(pd.DataFrame({"date": dates}))
        if export_method == "full":
            writer._export_stocks_batch(output, market="us")
        else:
            writer._export_delta_stocks_table(output, "2026-01-05", "2026-01-07", market="us")
        assert writer.conn.execute("SELECT count(*) FROM stocks").fetchone()[0] == 3
    exported = pd.read_parquet(output / "TEST.US.parquet")
    assert exported.date.tolist() == [dates[2]]
