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
    assert valuation.pe_ttm.isna().all()
    assert prices.index[1] not in valuation.index


def test_ytd_subtraction_supplies_the_fourth_quarter():
    payload = facts()
    rows = payload["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
    rows[-1].update(start="2025-01-01", val=100, form="10-K")
    rows.append(dict(start="2025-01-01", end="2025-09-30", filed="2025-11-01", val=75, form="10-Q", accn="2"))
    prices = pd.DataFrame({"close": [100.], "volume": [10.]}, index=pd.to_datetime(["2026-01-06"]))
    valuation, fundamentals = valuation_from_facts(payload, prices, None)
    assert valuation.pe_ttm.iloc[0] == pytest.approx(100.)
    assert fundamentals.loc["2025-12-31", "net_profit_ratio"] == pytest.approx(10.)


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
        "result": [{"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY"}]}}))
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
        "result": [{"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY"}]}}))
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
    repair_us_valuation.rebuild(database, archive, mapping, quotes, output)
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
    info = {"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY"}
    requests = []
    def ticker(symbol):
        requests.append(symbol)
        return SimpleNamespace(info=info)
    monkeypatch.setattr("yfinance.Ticker", ticker)
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    assert fetcher.cik_for_symbol("TEST.US") == 123
    (tmp_path / "TEST.US.quote.json").write_text(json.dumps({**info, "currency": "EUR"}))
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert requests == ["TEST", "TEST"]


def test_invalid_identity_is_not_cached_and_can_recover(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from simtradedata.fetchers.sec_facts import SecFactsFetcher
    replies = [{"symbol": "TEST", "currency": "USD"},
               {"symbol": "TEST", "currency": "USD", "quoteType": "EQUITY"}]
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
        return SimpleNamespace(info={"symbol": symbol, "currency": "USD", "quoteType": "EQUITY"})
    monkeypatch.setattr("yfinance.Ticker", ticker)
    fetcher = SecFactsFetcher(tmp_path)
    fetcher.mapping = {"fields": ["cik", "ticker"], "data": [[123, "TEST"]]}
    (tmp_path / "TEST.US.quote.receipt.json").write_text(receipt)
    assert fetcher.cik_for_symbol("TEST.US") == 123
    assert calls == ["TEST"]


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
    assert valuation.index.min() == pd.Timestamp("2026-01-10")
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
