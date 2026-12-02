"""US valuations from SEC filings, available after the filing date ends.

Shares are the latest disclosed common shares, adjusted for subsequent splits.
No current share counts, future amendments, partial TTM windows or FX estimates
are used. Unsupported currencies and ambiguous share classes remain unknown.
"""

from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import time

import numpy as np
import pandas as pd
import requests
import yfinance as yf


_TAGS = {
    "income": ("NetIncomeLoss",),
    "revenue": ("RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "Revenues",
                "SalesRevenueNet"),
    "equity": ("StockholdersEquity",),
    "assets": ("Assets",),
    "gross_profit": ("GrossProfit",),
    "current_assets": ("AssetsCurrent",),
    "current_liabilities": ("LiabilitiesCurrent",),
    "liabilities": ("Liabilities",),
}
_FORMS = {"10-K", "10-Q", "10-K/A", "10-Q/A"}
SEC_USER_AGENT = "SimTradeData/1.2 kayou@duck.com"


def _write_json(path, payload):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload))
    temporary.replace(path)


def _cached_payload(path, receipt, url=None):
    try:
        meta = json.loads(receipt.read_text())
        timestamp = pd.Timestamp(meta["retrieved_at_utc"])
        if pd.isna(timestamp) or timestamp.tzinfo is None:
            return None
        age = time.time() - timestamp.timestamp()
        if not 0 <= age < 21600 or (url is not None and meta["url"] != url):
            return None
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            return None
        return json.loads(raw)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _valid_quote(quote, symbol):
    return (isinstance(quote, dict) and quote.get("symbol") == symbol.removesuffix(".US")
            and quote.get("quoteType") == "EQUITY" and quote.get("currency") == "USD")


class SecFactsFetcher:
    """Fetch and preserve the SEC responses used by the US downloader."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.mapping = None

    def _get(self, url, filename):
        path = self.root / filename
        receipt = path.with_suffix(".receipt.json")
        cached = _cached_payload(path, receipt, url)
        if cached is not None:
            return cached
        time.sleep(0.2)  # Stay below SEC's ten requests/second fair-access limit.
        response = requests.get(url, headers={"User-Agent": SEC_USER_AGENT}, timeout=(10, 60))
        response.raise_for_status()
        payload = response.json()
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(response.content)
        temporary.replace(path)
        _write_json(receipt, {"url": url, "sha256": hashlib.sha256(response.content).hexdigest(),
                              "retrieved_at_utc": pd.Timestamp.now(tz="UTC").isoformat()})
        return payload

    def cik_for_symbol(self, symbol):
        quote_path = self.root / (symbol + ".quote.json")
        quote_receipt = quote_path.with_suffix(".receipt.json")
        quote = _cached_payload(quote_path, quote_receipt)
        if not _valid_quote(quote, symbol):
            quote = yf.Ticker(symbol.removesuffix(".US")).info
            if not _valid_quote(quote, symbol):
                raise ValueError(f"{symbol}: USD common-equity identity not verified")
            _write_json(quote_path, quote)
            _write_json(quote_receipt, {"sha256": hashlib.sha256(quote_path.read_bytes()).hexdigest(),
                                       "source": "Yahoo Finance info", "retrieved_at_utc": pd.Timestamp.now(tz="UTC").isoformat()})
        if self.mapping is None:
            self.mapping = self._get("https://www.sec.gov/files/company_tickers_exchange.json", "tickers.json")
        rows = [dict(zip(self.mapping["fields"], row)) for row in self.mapping["data"]]
        ticker = symbol.removesuffix(".US")
        matches = [row for row in rows if row["ticker"] == ticker]
        if len(matches) != 1:
            raise ValueError(f"{symbol}: SEC issuer mapping unavailable or ambiguous")
        cik = matches[0]["cik"]
        # A consolidated common-share count cannot price several common classes.
        classes = {row["ticker"] for row in rows if row["cik"] == cik
                   and re.fullmatch(r"[A-Z]{1,5}(?:[.-][A-Z])?", row["ticker"])}
        if classes != {ticker}:
            raise ValueError(f"{symbol}: multiple SEC share classes require a class-specific share count")
        return cik

    def fetch_stock_detail(self, symbol, prices, splits):
        cik = self.cik_for_symbol(symbol)
        payload = self._get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json", f"CIK{cik:010d}.json")
        valuation, fundamentals = valuation_from_facts(payload, prices, splits)
        return fundamentals, valuation

    def fetch_fundamentals(self, symbol):
        cik = self.cik_for_symbol(symbol)
        payload = self._get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json", f"CIK{cik:010d}.json")
        return filing_snapshots(payload)[1]


def _facts(payload):
    """Select USD, non-dimensional, dated facts and retain their filing history."""
    filings = defaultdict(list)
    namespaces = payload.get("facts", {})
    for metric, tags in {**_TAGS, "shares": ("EntityCommonStockSharesOutstanding",)}.items():
        namespace = "dei" if metric == "shares" else "us-gaap"
        unit = "shares" if metric == "shares" else "USD"
        for priority, tag in enumerate(tags):
            values = namespaces.get(namespace, {}).get(tag, {}).get("units", {}).get(unit, [])
            for raw in values:
                if raw.get("form") not in _FORMS or not raw.get("accn"):
                    continue
                end = pd.Timestamp(raw["end"])
                filed = pd.Timestamp(raw["filed"])
                start = pd.Timestamp(raw["start"]) if raw.get("start") else None
                value = float(raw["val"])
                if not np.isfinite(value) or end > filed or (start is not None and start > end):
                    continue
                if metric == "shares" and value <= 0:
                    continue
                filings[(filed, raw["accn"])].append(
                    (metric, start, end, value, priority)
                )
    return filings


def _ttm(periods):
    """Use a reported year or four consecutive quarters, never a partial year."""
    if not periods:
        return np.nan, None
    end = max(end for _, end in periods)
    annual = [(start, value) for (start, stop), value in periods.items()
              if stop == end and 350 <= (stop - start).days + 1 <= 380]
    if annual:
        return max(annual)[1], end
    stop, total = end, 0.0
    for _ in range(4):
        quarter = [(start, value) for (start, finish), value in periods.items()
                   if finish == stop and 70 <= (finish - start).days + 1 <= 110]
        if not quarter:
            return np.nan, end
        start, value = max(quarter)
        total += value
        stop = start - pd.Timedelta(days=1)
    if not 350 <= (end - stop).days <= 380:
        return np.nan, end
    return total, end


def _derive_quarters(periods):
    # Annual/YTD disclosures can supply Q4 or another quarter by subtraction.
    # Both operands are already public at the snapshot being computed.
    derived = dict(periods)
    by_start = defaultdict(list)
    for (start, end), value in periods.items():
        by_start[start].append((end, value))
    for start, observations in by_start.items():
        for end, value in observations:
            for prior_end, prior in observations:
                if not 70 <= (end - prior_end).days <= 110:
                    continue
                derived.setdefault((prior_end + pd.Timedelta(days=1), end), value - prior)
    return derived


def filing_snapshots(payload):
    """Build immutable as-of snapshots and first-published quarterly ratios."""
    periods = defaultdict(dict)
    instants = defaultdict(dict)
    snapshots, fundamentals = [], {}
    for (filed, accession), rows in sorted(_facts(payload).items()):
        # Preferred equivalent tags win only within this filing/period.
        selected = {}
        for metric, start, end, value, priority in rows:
            key = metric, start, end
            if key not in selected or priority < selected[key][1]:
                selected[key] = value, priority
        for (metric, start, end), (value, _) in selected.items():
            if start is None:
                instants[metric][end] = value
            else:
                periods[metric][start, end] = value
        available = filed + pd.Timedelta(days=1)
        snapshot = {"date": available, "accession": accession}
        for metric in ("income", "revenue"):
            snapshot[metric], snapshot[metric + "_end"] = _ttm(_derive_quarters(periods[metric]))
        for metric in ("shares", "equity", "assets"):
            end = max(instants[metric]) if instants[metric] else None
            snapshot[metric] = instants[metric].get(end, np.nan)
            snapshot[metric + "_end"] = end
        snapshots.append(snapshot)
        quarters = _derive_quarters(periods["income"])
        revenues = _derive_quarters(periods["revenue"])
        gross_profits = _derive_quarters(periods["gross_profit"])
        for (start, end), income in sorted(quarters.items()):
            if end in fundamentals or not 70 <= (end - start).days + 1 <= 110:
                continue
            row = {"date": end, "publ_date": available.strftime("%Y-%m-%d")}
            revenue = revenues.get((start, end))
            equity = instants["equity"].get(end)
            assets = instants["assets"].get(end)
            if revenue:
                row["net_profit_ratio"] = income / revenue * 100
                gross = gross_profits.get((start, end))
                if gross is not None:
                    row["gross_income_ratio"] = gross / revenue * 100
            if equity:
                row["roe"] = income / equity * 100
            if assets:
                row["roa"] = income / assets * 100
                if revenue is not None:
                    row["total_asset_turnover_rate"] = revenue * 4 / assets
            current_assets = instants["current_assets"].get(end)
            current_liabilities = instants["current_liabilities"].get(end)
            if current_assets is not None and current_liabilities:
                row["current_ratio"] = current_assets / current_liabilities
            liabilities = instants["liabilities"].get(end)
            if liabilities is not None and equity:
                row["debt_equity_ratio"] = liabilities / equity * 100
            if len(row) > 2:
                fundamentals[end] = row
    snapshot_frame = pd.DataFrame(snapshots)
    if not snapshot_frame.empty:
        snapshot_frame = snapshot_frame.drop_duplicates("date", keep="last").set_index("date")
    fund_frame = pd.DataFrame(fundamentals.values())
    if not fund_frame.empty:
        fund_frame = fund_frame.sort_values("date").set_index("date")
    fund_frame.attrs["publication_times_verified"] = True
    return snapshot_frame, fund_frame


def valuation_from_facts(payload, prices, splits):
    """Calculate filing-aware daily valuations on event-date price/share units."""
    snapshots, fundamentals = filing_snapshots(payload)
    if snapshots.empty or prices.empty or "shares" not in snapshots:
        return pd.DataFrame(), fundamentals
    daily = snapshots.reindex(prices.index, method="ffill")
    dates = pd.DatetimeIndex(prices.index).normalize()
    unverified = pd.DatetimeIndex(splits.attrs.get("unverified_dates", [])) if splits is not None else pd.DatetimeIndex([])
    def age(field):
        return (pd.Series(dates, index=prices.index) - pd.to_datetime(daily[field])).dt.days
    ratios = pd.Series(dtype=float)
    if splits is not None and not splits.empty:
        ratios = pd.to_numeric(splits, errors="raise")
        ratios.index = pd.DatetimeIndex(ratios.index).tz_localize(None).normalize()
        if not np.isfinite(ratios).all() or (ratios < 0).any():
            raise ValueError("Invalid split ratios")
        ratios = ratios[ratios > 0].groupby(level=0).prod()
    # Split dates <= the disclosure's share observation are already reflected
    # in that observation. Adjust only events between the observation and bar.
    shares = daily.shares.copy()
    for event, ratio in ratios.items():
        mask = daily.shares_end.lt(event).to_numpy() & (dates >= event)
        if event in unverified:
            shares.loc[mask] = np.nan
        else:
            shares.loc[mask] *= ratio
    # Do not carry stale financials indefinitely through missing filings.
    fresh_shares = age("shares_end") <= 190
    shares = shares.where(fresh_shares & shares.gt(0))
    result = pd.DataFrame(index=prices.index)
    result["total_shares"] = shares
    market_cap = prices.close * shares
    for metric, field in (("income", "pe_ttm"), ("revenue", "ps_ttm"), ("equity", "pb")):
        fresh = age(metric + "_end") <= 190
        result[field] = (market_cap / daily[metric]).where(fresh & daily[metric].ne(0))
    result["turnover_rate"] = prices.volume / shares * 100
    result["naps"] = (daily.equity / shares).where(age("equity_end") <= 190)
    income_fresh = (age("income_end") <= 190) & daily.income.notna()
    result["roe_ttm"] = (daily.income / daily.equity * 100).where(
        income_fresh & (age("equity_end") <= 190) & daily.equity.ne(0))
    result["roa_ttm"] = (daily.income / daily.assets * 100).where(
        income_fresh & (age("assets_end") <= 190) & daily.assets.ne(0))
    result["a_floats"] = np.nan  # SEC common shares do not establish the public float.
    result.attrs["publication_times_verified"] = True
    result.index.name = "date"
    known_events = unverified[unverified <= dates.max()]
    if len(known_events):
        result = result.loc[result.index > known_events.max()]
    return result.dropna(subset=["total_shares"]), fundamentals
