"""ETF研究补充数据：可重复更新、保留来源及公布时序、随回测包导出。"""

import hashlib
import json
import re
import shutil
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

import duckdb
import numpy as np
import pandas as pd
import requests
from curl_cffi import requests as browser_requests

from simtradedata.fetchers import etf_research_parsers as parsers
from simtradedata.resilience.retry import RetryConfig, retry
from simtradedata.utils.directory_publication import directory_publication, recover_directory
from simtradedata.utils.process_lock import ProcessLock
from simtradedata.web.daily_categories import is_exchange_etf

CORE_ETFS = ["513100.SS", "513500.SS", "518880.SS", "510300.SS"]
REFERENCE_UNITS = ["nasdaq100", "sp500", "csi300", "au9999", "usd_cny", "vix", "us_treasury"]


def _parser_hash():
    digest = hashlib.sha256(Path(parsers.__file__).read_bytes())
    digest.update(Path(__file__).read_bytes())
    return digest.hexdigest()


def _receipt_covers(receipt, start, end):
    if (
        receipt.get("status") not in {"ok", "partial"}
        or not receipt.get("datasets")
        or receipt.get("parser_sha256") != _parser_hash()
        or not receipt.get("checked_start")
        or not receipt.get("checked_end")
    ):
        return False
    if pd.Timestamp(receipt["checked_start"]) > pd.Timestamp(start) or pd.Timestamp(receipt["checked_end"]) < pd.Timestamp(end):
        return False
    if not receipt.get("checked_at_utc"):
        return False
    age = pd.Timestamp.now(tz="UTC") - pd.Timestamp(receipt["checked_at_utc"])
    return pd.Timedelta(0) <= age < pd.Timedelta(hours=6)


def _browser_response(url, post, headers):
    try:
        return browser_requests.request(
            "POST" if post else "GET", url, data=post,
            headers={key: value for key, value in headers.items() if key.lower() != "user-agent"},
            timeout=(10, 30), impersonate="chrome",
        )
    except browser_requests.exceptions.RequestException as error:
        message = "EastMoney 行情连接失败" if url.startswith("https://push2his.eastmoney.com/") else "ETF来源连接失败"
        raise ConnectionError(message) from error


@retry(config=RetryConfig(max_retries=2, base_delay=1))
def _response(url, post, headers):
    if url.startswith("https://push2his.eastmoney.com/"):
        response = _browser_response(url, post, headers)
    else:
        try:
            response = requests.request(
                "POST" if post else "GET", url, data=post, headers=headers, timeout=(10, 30)
            )
        except (requests.ConnectionError, requests.Timeout):
            response = _browser_response(url, post, headers)
    status = response.status_code
    if status in {429, 500, 502, 503, 504}:
        raise ConnectionError("temporary ETF provider response")
    response.raise_for_status()
    if not 200 <= status < 300 or status == 206:
        raise requests.HTTPError("ETF provider returned a non-success HTTP status", response=response)
    if not response.content:
        raise ConnectionError("empty ETF provider response")
    return response


def default_end_date(through=None):
    current = pd.Timestamp.now(tz="Asia/Shanghai")
    if through is not None:
        requested = pd.Timestamp(through).normalize().tz_localize("Asia/Shanghai") + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1)
        current = min(current, requested)
    import exchange_calendars as xc
    calendar = xc.get_calendar("XSHG")
    day = current.date()
    if not calendar.first_session.date() <= day <= calendar.last_session.date():
        raise ValueError("Shanghai exchange calendar does not cover the requested cutoff")
    schedule = calendar.schedule.loc[str(day - pd.Timedelta(days=35)):str(day)]
    completed = schedule[schedule["close"] + pd.Timedelta(minutes=30) <= current]
    if completed.empty:
        raise ValueError("No completed Shanghai session in the calendar")
    return completed.index[-1].tz_localize(None)


def date_range(start, end=None):
    start_date = pd.Timestamp(start)
    if end is not None and not str(end).strip():
        raise ValueError("ETF补充数据结束日期不能为空")
    end_date = pd.Timestamp(end) if end is not None else default_end_date()
    if pd.isna(start_date) or pd.isna(end_date):
        raise ValueError("ETF补充数据日期无效")
    if end_date.date() > pd.Timestamp.now(tz="Asia/Shanghai").date():
        raise ValueError("结束日期不能在未来")
    cutoff = min(pd.Timestamp(end_date.date()), default_end_date(end_date.date()) if end is not None else default_end_date())
    if start_date.date() > cutoff.date():
        raise ValueError("ETF补充数据日期范围无效")
    return start_date.strftime("%Y-%m-%d"), cutoff


def local_etfs(data_dir, symbols=None, cutoff=None):
    if symbols is not None:
        return list(
            dict.fromkeys(symbol for symbol in symbols if is_exchange_etf(symbol))
        )
    path = Path(data_dir) / "cn.duckdb"
    if not path.exists():
        return list(CORE_ETFS)
    with duckdb.connect(str(path), read_only=True) as conn:
        if "stocks" not in {row[0] for row in conn.execute("SHOW TABLES").fetchall()}:
            return list(CORE_ETFS)
        rows = conn.execute(
            "SELECT DISTINCT symbol FROM stocks ORDER BY symbol"
        ).fetchall()
        delisted = set()
        if "stock_metadata" in {row[0] for row in conn.execute("SHOW TABLES").fetchall()}:
            columns = {row[0] for row in conn.execute("DESCRIBE stock_metadata").fetchall()}
            if "de_listed_date" in columns:
                end = pd.Timestamp(cutoff).date() if cutoff is not None else pd.Timestamp.now(tz="Asia/Shanghai").date()
                delisted = {row[0] for row in conn.execute(
                    "SELECT symbol FROM stock_metadata WHERE TRY_CAST(de_listed_date AS DATE)<=?", [end]
                ).fetchall()}
    etfs = [symbol for (symbol,) in rows if is_exchange_etf(symbol)]
    return [symbol for symbol in etfs if symbol not in delisted] if etfs else list(CORE_ETFS)


def parse_symbols(value):
    if value is None:
        return None
    symbols = [symbol.strip() for symbol in value.split(",")]
    if any(not is_exchange_etf(symbol) for symbol in symbols):
        raise ValueError("ETF代码不能为空，且必须是沪深交易所ETF代码")
    return symbols


def _manifest(root):
    path = root / "manifest.json"
    if not path.exists():
        return {"format": "simtrade-etf-research-v1", "datasets": {}, "units": {}}
    result = json.loads(path.read_text(encoding="utf-8"))
    if result.get("format") != "simtrade-etf-research-v1":
        raise ValueError("ETF补充数据目录格式不兼容")
    return result


def _merge_history(root, key, frame, previous):
    if not previous:
        return frame, False
    path = root / previous["path"]
    if (
        not path.exists()
        or hashlib.sha256(path.read_bytes()).hexdigest() != previous["sha256"]
    ):
        raise ValueError("此前ETF数据损坏，请使用 --restore-dataset 和 --restore-file 从同版本备份恢复：" + key)
    old = pd.read_parquet(path)
    original = old
    if key.startswith("unadjusted/") and "source" not in old:
        old = old.assign(source=previous.get("identity", {}).get("source", "unknown"))
    keys = ["date"]
    if key.startswith("fx/"):
        keys.append("publication_date")
    elif key.startswith("reports/"):
        keys.append("notice_id")
    combined = pd.concat([old, frame], ignore_index=True)
    if key.startswith("unadjusted/"):
        combined["_local_priority"] = combined.source.isin(["SimTradeData stocks 未复权日线", "local"])
        combined = combined.sort_values("_local_priority", kind="stable")
    result = combined.drop_duplicates(keys, keep="first" if key.startswith("fx/") else "last")
    if "_local_priority" in result:
        result = result.drop(columns="_local_priority")
    result = result.sort_values(keys).reset_index(drop=True)
    return result, result.equals(original)


def _merge_sources(root, previous, current):
    def signature(meta):
        return meta["url"], meta.get("post"), meta["sha256"]

    sources, receipts, replacements = [], {}, {}
    for name in current:
        metadata = json.loads((root / name).read_text())
        raw = root / name[:-len(".meta.json")]
        if hashlib.sha256(raw.read_bytes()).hexdigest() != metadata["sha256"]:
            raise ValueError("ETF新来源证据损坏：" + name)
        replacements[signature(metadata)] = (name, metadata)
    old_receipts = previous.get("source_receipts", {})
    seen = set()
    for name in previous.get("sources", []) + current:
        expected = old_receipts.get(name)
        try:
            metadata = json.loads((root / name).read_text())
            if not isinstance(metadata, dict):
                raise ValueError("来源旁证必须是JSON对象")
            expected = expected or metadata
            raw = root / name[:-len(".meta.json")]
            if (signature(metadata) != signature(expected)
                    or metadata.get("retrieved_at_utc") != expected.get("retrieved_at_utc")
                    or hashlib.sha256(raw.read_bytes()).hexdigest() != expected["sha256"]):
                raise ValueError("来源证据哈希不符")
        except (OSError, ValueError, KeyError):
            replacement = replacements.get(signature(expected)) if expected else None
            if replacement is None:
                raise ValueError("此前ETF来源证据损坏，需同内容重抓或同版本导出备份恢复：" + name)
            name, metadata = replacement
        identity = signature(metadata)
        if identity not in seen:
            sources.append(name)
            raw_stat = (root / name[:-len(".meta.json")]).stat()
            meta_stat = (root / name).stat()
            receipts[name] = {**metadata, "raw_bytes": raw_stat.st_size, "raw_mtime_ns": raw_stat.st_mtime_ns,
                              "meta_bytes": meta_stat.st_size, "meta_mtime_ns": meta_stat.st_mtime_ns}
            seen.add(identity)
    return sources, receipts


def _evidence_current(root, record):
    for name in record.get("sources", []):
        receipt = record.get("source_receipts", {}).get(name, {})
        try:
            raw_stat = (root / name[:-len(".meta.json")]).stat()
            meta_stat = (root / name).stat()
        except OSError:
            return False
        if (raw_stat.st_size != receipt.get("raw_bytes") or raw_stat.st_mtime_ns != receipt.get("raw_mtime_ns")
                or meta_stat.st_size != receipt.get("meta_bytes") or meta_stat.st_mtime_ns != receipt.get("meta_mtime_ns")):
            return False
    return True


def _local_market(data_dir, symbol, cutoff):
    from simtradedata.web.completeness import calendar_covers

    database = Path(data_dir) / "cn.duckdb"
    market = pd.DataFrame()
    expected_day = cutoff.date()
    exited = None
    verified = False
    if database.exists():
        with duckdb.connect(str(database), read_only=True) as conn:
            tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
            if "stocks" in tables:
                market = conn.execute(
                    "SELECT date,open,close,high,low,volume,money FROM stocks WHERE symbol=? AND date<=? ORDER BY date",
                    [symbol, cutoff.date()],
                ).fetchdf()
            if "stock_metadata" in tables:
                columns = {row[0] for row in conn.execute("DESCRIBE stock_metadata").fetchall()}
                if "de_listed_date" in columns:
                    row = conn.execute("SELECT TRY_CAST(de_listed_date AS DATE) FROM stock_metadata WHERE symbol=?", [symbol]).fetchone()
                    exited = row[0] if row else None
                    if exited:
                        expected_day = min(expected_day, exited - pd.Timedelta(days=1))
                        market = market[market.date < pd.Timestamp(exited)].copy() if not market.empty else market
            while expected_day.weekday() >= 5:
                expected_day -= pd.Timedelta(days=1)
            if "exchange_calendar" in tables:
                halt_filter = """AND NOT EXISTS (SELECT 1 FROM stock_status h
                    WHERE h.status_type='HALT' AND coalesce(TRY_CAST(h.date AS DATE),try_strptime(h.date,'%Y%m%d')::DATE)=c.date
                    AND json_contains(TRY_CAST(h.symbols AS JSON),to_json(?::VARCHAR)))""" if "stock_status" in tables else ""
                session = conn.execute("SELECT MAX(c.date) FROM exchange_calendar c WHERE c.is_trading_day AND c.date<=? " + halt_filter,
                                       [expected_day, symbol] if halt_filter else [expected_day]).fetchone()[0]
                if session and calendar_covers(Path(data_dir), str(session), str(expected_day)):
                    expected_day, verified = session, True
    market.attrs["expected_day_verified"] = verified
    market.attrs["de_listed_date"] = str(exited) if exited else None
    digest = hashlib.sha256(str((expected_day, verified, exited)).encode())
    if not market.empty:
        digest.update(pd.util.hash_pandas_object(market, index=False).values.tobytes())
    return market, expected_day, digest.hexdigest()


def _local_input_matches(data_dir, unit, receipt):
    if unit == 'csi300':
        if not receipt.get('checked_end'):
            return False
        return _local_csi300(data_dir, pd.Timestamp(receipt['checked_end']))[-1] == receipt.get('local_input_sha256')
    if f"unadjusted/{unit}" not in receipt.get("datasets", []):
        return True
    _, _, digest = _local_market(data_dir, unit, pd.Timestamp(receipt["checked_end"]))
    return receipt.get("local_input_sha256") == digest


def pending(data_dir, start, end, symbols=None):
    """检查刷新回执和文件状态，不将刷新成功冒充历史覆盖完整。"""
    root = Path(data_dir) / "etf_research"
    try:
        manifest = _manifest(root)
        units = local_etfs(data_dir, symbols, end)
        if not units:
            return False
        if manifest.get("parser_sha256") != _parser_hash():
            return True
        for unit in units + REFERENCE_UNITS:
            receipt = manifest["units"].get(unit, {})
            if receipt.get("status") != "ok":
                return True
            if not _receipt_covers(receipt, start, end):
                return True
            if not _local_input_matches(data_dir, unit, receipt):
                return True
            for key in receipt.get("datasets", []):
                row = manifest["datasets"][key]
                path = root / row["path"]
                if (
                    not path.is_file()
                    or path.stat().st_size != row["bytes"]
                    or path.stat().st_mtime_ns != row["mtime_ns"]
                    or not _evidence_current(root, row)
                ):
                    return True
        return False
    except (ValueError, KeyError, OSError):
        return True


class SourceClient:
    def __init__(self, root, run_id, force=False, source_receipts=None):
        self.root, self.run_id, self.force = root, run_id, force
        self.sources = []
        self.local_input_sha256 = None
        self.created_files = []
        self.source_receipts = source_receipts or {}

    def _cached(self, candidates, url, post, sha256=None, validate=None):
        for cached in candidates:
            metadata = cached.with_suffix(cached.suffix + ".meta.json")
            if not cached.is_file() or not metadata.is_file():
                continue
            try:
                meta = json.loads(metadata.read_text())
                if not isinstance(meta, dict):
                    continue
                expected = self.source_receipts.get(str(metadata.relative_to(self.root)))
                if expected and any(meta.get(field) != expected.get(field) for field in ("url", "post", "sha256", "retrieved_at_utc")):
                    continue
                valid = (meta.get("validated", False) if sha256 is None else meta.get("sha256") == sha256)
                valid = (valid and meta.get("url") == url and meta.get("post") == post
                         and meta.get("sha256") == hashlib.sha256(cached.read_bytes()).hexdigest())
            except (ValueError, OSError):
                continue
            if valid:
                if validate is not None:
                    try:
                        validate(cached)
                    except (ValueError, KeyError, TypeError, IndexError, StopIteration):
                        continue
                self.sources.append(str(metadata.relative_to(self.root)))
                return cached
        return None

    def fetch(self, url, name, post=None, referer=None, immutable=False, validate=None):
        if not isinstance(name, str) or not name or name in {".", ".."} or Path(name).name != name or "\\" in name:
            raise ValueError("Source cache filename must be a single path component")
        # 当次可变响应独立保存。只有已验证的历史H10归档复用永久缓存。
        folder = self.root / "raw" / ("h10" if immutable else self.run_id)
        path = folder / name
        meta_path = path.with_suffix(path.suffix + ".meta.json")
        if immutable:
            candidates = [path] + sorted(folder.glob("*/" + name), reverse=True)
            cached = self._cached(candidates, url, post, validate=validate)
            if cached is not None:
                return cached
            # 永不覆盖旧归档；新快照只有通过解析核验后才可复用。
            path = folder / self.run_id / name
            path.parent.mkdir(parents=True, exist_ok=True)
            meta_path = path.with_suffix(path.suffix + ".meta.json")
        headers = {"User-Agent": "Mozilla/5.0"}
        if post:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if referer:
            headers["Referer"] = referer
        response = _response(url, post, headers)
        if not immutable:
            sha256 = hashlib.sha256(response.content).hexdigest()
            evidence = hashlib.sha256(json.dumps([url, post, sha256]).encode()).hexdigest()
            folder = self.root / "raw" / "responses" / evidence
            cached = self._cached(sorted(folder.glob("*/" + name)), url, post, sha256)
            if cached is not None:
                return cached
            path = folder / self.run_id / name
            path.parent.mkdir(parents=True, exist_ok=True)
            meta_path = path.with_suffix(path.suffix + ".meta.json")
        if path.exists() or meta_path.exists():
            path = path.parent.parent / (self.run_id + "-" + uuid.uuid4().hex[:8]) / path.name
            path.parent.mkdir(parents=True, exist_ok=True)
            meta_path = path.with_suffix(path.suffix + ".meta.json")
        temporary = path.with_suffix(path.suffix + ".tmp")
        if not immutable:
            self.created_files.extend([path, meta_path, temporary])
        try:
            temporary.write_bytes(response.content)
            temporary.replace(path)
            meta = dict(
                url=url,
                post=post,
                retrieved_at_utc=datetime.now(timezone.utc).isoformat(),
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        except Exception:
            temporary.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise
        self.sources.append(str(meta_path.relative_to(self.root)))
        return path


def _reports(client, code, cutoff):
    page, rows, total = 1, [], None
    while True:
        url = "https://api.fund.eastmoney.com/f10/JJGG?" + urlencode(
            dict(fundcode=code, pageIndex=page, pageSize=1000, type=3)
        )
        path = client.fetch(
            url, f"{code}_reports_{page}.json", referer="https://fundf10.eastmoney.com/"
        )
        payload = json.loads(path.read_text())
        if total is not None and payload["TotalCount"] != total:
            raise ValueError("公告翻页期间清单改变")
        total = payload["TotalCount"]
        if not payload["Data"]:
            if page == 1 and total == 0 and payload.get("ErrCode") == 0:
                return pd.DataFrame({
                    "fund_code": pd.Series(dtype=str), "title": pd.Series(dtype=str),
                    "publication_date": pd.Series(dtype="datetime64[ns]"),
                    "notice_id": pd.Series(dtype=str),
                    "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
                })
            raise ValueError("公告为空或分页缺失")
        rows.extend(payload["Data"])
        if len(rows) >= total:
            payload["Data"] = rows
            return parsers.reports_frame(payload, code, cutoff)
        page += 1


def _fund(client, symbol, cutoff, data_dir):
    code, exchange = symbol.split(".")
    text = client.fetch(
        f"https://fund.eastmoney.com/pingzhongdata/{code}.js", f"{code}.js"
    ).read_text(encoding="utf-8-sig")
    money_market = bool(re.search(r"\bvar\s+ishb\s*=", text)) and parsers.js_value(text, "ishb") is True
    nav = (parsers.money_market_frame(text, code, cutoff) if money_market
           else parsers.nav_frame(text, code, cutoff))
    nav["symbol"] = symbol
    nav["currency"] = "CNY"
    profile_text = client.fetch(
        f"https://fundf10.eastmoney.com/jbgk_{code}.html", f"{code}_profile.html"
    ).read_text(encoding="utf-8-sig")
    profile = parsers.profile_fields(profile_text)
    if not profile.get("基金代码", "").startswith(code):
        raise ValueError("基金资料代码与净值代码不一致")
    reports = _reports(client, code, cutoff)
    scale = client.fetch(
        "https://fundf10.eastmoney.com/FundArchivesDatas.aspx?"
        + urlencode(dict(type="gmbd", mode=0, code=code)),
        f"{code}_shares.js",
        referer=f"https://fundf10.eastmoney.com/gmbd_{code}.html",
    )
    shares = parsers.share_history(
        scale.read_text(encoding="utf-8-sig"), reports, code, cutoff
    )
    shares["symbol"] = symbol
    market, expected_day, client.local_input_sha256 = _local_market(data_dir, symbol, cutoff)
    verified = market.attrs["expected_day_verified"]
    exited = market.attrs["de_listed_date"]
    origin = "SimTradeData stocks 未复权日线"
    if not market.empty:
        market = parsers.clean_daily(market, ["open", "close", "high", "low"], cutoff)
    market["source"] = origin
    if market.empty or not market.date.eq(pd.Timestamp(expected_day)).any():
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get?" + urlencode(
            dict(
                secid=("1." if exchange == "SS" else "0.") + code,
                klt=101,
                fqt=0,
                beg="19900101",
                end=cutoff.strftime("%Y%m%d"),
                fields1="f1,f2,f3,f4,f5,f6",
                fields2="f51,f52,f53,f54,f55,f56,f57",
            )
        )
        path = client.fetch(url, f"{code}_unadjusted.json")
        fallback, _ = parsers.market_frame(json.loads(path.read_text()), code, cutoff)
        fallback["volume"] *= 100
        fallback["source"] = "EastMoney fqt=0"
        market = (pd.concat([fallback, market], ignore_index=True)
                  .drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True))
        origins = market.source.unique().tolist()
        origin = origins[0] if len(origins) == 1 else "mixed"
    identity = dict(
        symbol=symbol,
        fund_name=parsers.js_value(text, "fS_name"),
        fund_type="money_market" if money_market else "etf",
        profile=profile,
        historical_tracking_changes_verified=False,
    )
    datasets = [
        (f"money_market/{symbol}" if money_market else f"nav/{symbol}", nav, identity,
         "万份收益与七日年化百分比，不是净值；公布时点未知，禁止当日信号" if money_market
         else "公布时点未知；禁止当日净值信号"),
        (
            f"shares/{symbol}",
            shares,
            {"symbol": symbol, "units": "亿份/亿元", "daily_flow": False},
            "按报告公布日期结束后使用，非逐日申赎",
        ),
        (
            f"reports/{symbol}",
            reports.rename(columns={"publication_date": "date"}),
            identity,
            "公告日期结束后可用",
        ),
        (
            f"unadjusted/{symbol}",
            market,
            {"symbol": symbol, "source": origin, "required_date": str(expected_day),
             "calendar_verified": verified, "de_listed_date": exited},
            "同口径估值/执行；不与前复权直接求溢价",
        ),
    ]
    missing = [key for key, frame, _, _ in datasets if frame.empty]
    return [(key, frame, {**identity, "missing_datasets": missing}, limitation)
            for key, frame, identity, limitation in datasets if not frame.empty]


def _index(client, unit, cutoff):
    result = []
    if unit == "nasdaq100":
        # Match the official History.js toISONonUtcString request contract.
        dates = f"startDate=2010-01-01T00:00:00.000&endDate={cutoff.date()}T00:00:00.000"
        chart = client.fetch(
            "https://indexes.nasdaqomx.com/Index/HistoryChartData",
            "xndx_chart.json",
            post=f"id=XNDX&{dates}",
            referer="https://indexes.nasdaqomx.com/Index/History/XNDX",
        )
        history = client.fetch(
            "https://indexes.nasdaqomx.com/Index/HistoryData",
            "xndx_history.json",
            post=f"id=XNDX&{dates}&timeOfDay=EOD",
            referer="https://indexes.nasdaqomx.com/Index/History/XNDX",
        )
        frame = parsers.nasdaq_total_return(
            json.loads(chart.read_text()), json.loads(history.read_text()), cutoff
        )
        result.append(
            (
                "indexes/nasdaq100_total_return",
                frame,
                {
                    "code": "XNDX",
                    "currency": "USD",
                    "source": "Nasdaq官方",
                    **frame.attrs,
                },
                "纽约16:00收盘后可用",
            )
        )
        symbols = [("^NDX", "NASDAQ-100", "nasdaq100_price")]
    else:
        symbols = [
            ("^GSPC", "S&P 500", "sp500_price"),
            ("^SP500TR", "S&P 500 (TR)", "sp500_total_return"),
        ]
    for symbol, name, key in symbols:
        url = (
            "https://query2.finance.yahoo.com/v8/finance/chart/"
            + quote(symbol, safe="")
            + "?"
            + urlencode(
                dict(
                    period1=1262304000,
                    period2=int(
                        (cutoff.tz_localize("UTC") + pd.Timedelta(days=2)).timestamp()
                    ),
                    interval="1d",
                )
            )
        )
        raw = client.fetch(url, key + ".json")
        frame, identity = parsers.yahoo_frame(
            json.loads(raw.read_text()), symbol, name, "index", cutoff
        )
        result.append(
            ("indexes/" + key, frame, identity, "纽约收盘后可用；保留交易所时区")
        )
    return result


def _local_csi300(data_dir, cutoff):
    from simtradedata.config.field_mappings import BENCHMARK_CONFIG
    frame = pd.DataFrame()
    calendar, expected, digest = _local_market(data_dir, '000300.SS', cutoff)
    database = Path(data_dir) / 'cn.duckdb'
    if database.exists() and BENCHMARK_CONFIG['default_index'] == '000300.SS':
        with duckdb.connect(str(database), read_only=True) as conn:
            if 'benchmark' in {row[0] for row in conn.execute('SHOW TABLES').fetchall()}:
                frame = conn.execute('SELECT date,open,close,high,low,volume,money FROM benchmark WHERE date<=? ORDER BY date', [cutoff.date()]).fetchdf()
    digest = hashlib.sha256(digest.encode())
    if not frame.empty:
        digest.update(pd.util.hash_pandas_object(frame, index=False).values.tobytes())
    return frame, expected, calendar.attrs['expected_day_verified'], digest.hexdigest() if not frame.empty else None


def _csi300(client, cutoff):
    frame, expected, verified, client.local_input_sha256 = _local_csi300(client.root.parent, cutoff)
    if verified and not frame.empty and frame.date.eq(pd.Timestamp(expected)).any():
        frame = parsers.clean_daily(frame, ['open', 'close', 'high', 'low'], cutoff)
        quantities = frame[['volume', 'money']]
        if not np.isfinite(quantities).all().all() or (quantities < 0).any().any():
            raise ValueError('本地沪深300成交量或成交额无效')
        if (frame.high < frame[['open', 'close', 'low']].max(axis=1)).any() or (frame.low > frame[['open', 'close', 'high']].min(axis=1)).any():
            raise ValueError('本地沪深300 OHLC边界无效')
        frame['available_at'] = ((pd.DatetimeIndex(frame.date) + pd.Timedelta(hours=15))
                                .tz_localize('Asia/Shanghai').tz_convert('UTC'))
        return [('indexes/csi300', frame, {'code': '000300', 'currency': 'CNY'}, '境内15:00收盘后可用')]
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get?" + urlencode(
        dict(
            secid="1.000300",
            klt=101,
            fqt=0,
            beg="19900101",
            end=cutoff.strftime("%Y%m%d"),
            fields1="f1,f2,f3,f4,f5,f6",
            fields2="f51,f52,f53,f54,f55,f56,f57",
        )
    )
    path = client.fetch(url, "csi300.json")
    frame, name = parsers.market_frame(json.loads(path.read_text()), "000300", cutoff)
    if name != "沪深300":
        raise ValueError("沪深300身份不符")
    frame["available_at"] = (
        (pd.DatetimeIndex(frame.date) + pd.Timedelta(hours=15))
        .tz_localize("Asia/Shanghai")
        .tz_convert("UTC")
    )
    return [
        (
            "indexes/csi300",
            frame,
            {"code": "000300", "currency": "CNY"},
            "境内15:00收盘后可用",
        )
    ]


def _gold(client, cutoff):
    path = client.fetch(
        "https://www.sge.com.cn/graph/Dailyhq",
        "au9999.json",
        post="instid=Au99.99",
        referer="https://www.sge.com.cn/sjzx/mrhq",
    )
    frame = pd.DataFrame(
        json.loads(path.read_text())["time"],
        columns=["date", "open", "close", "low", "high"],
    )
    frame = parsers.clean_daily(frame, ["open", "close", "low", "high"], cutoff)
    return [
        (
            "indexes/au9999",
            frame,
            {"code": "Au99.99", "currency": "CNY", "price_unit": "元/克"},
            "历史收盘公布时点未核实，限估值/滞后研究",
        )
    ]


def _vix(client, cutoff, start):
    path = client.fetch(
        'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv',
        'vix.csv',
    )
    frame = parsers.vix_frame(path.read_text(), start, cutoff)
    return [('indexes/vix', frame, {'code': 'VIX', 'source': 'Cboe', 'unit': 'index_points',
             'timezone': 'America/New_York', 'historical_vintages_verified': False},
             '官方历史日线；逐日公布时间和历史版本未核实，限参考研究，不自动用于交易信号')]


def _treasury(client, cutoff, start):
    path = client.fetch(
        'https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS3MO,DGS2,DGS10',
        'us_treasury.csv',
    )
    frame = parsers.treasury_yield_frame(path.read_text(), start, cutoff)
    return [('rates/us_treasury', frame, {'source': 'FRED / Federal Reserve H.15',
             'series': ['DGS3MO', 'DGS2', 'DGS10'], 'rate_unit': 'percent',
             'spread_unit': 'percentage_points', 'frequency': 'daily',
             'historical_vintages_verified': False},
             '国债恒定期限年化收益率，不是债券价格或短期持有收益；缺失值不填补，公布时间和历史版本未核实')]


def _fx(client, cutoff, start, emit):
    path = client.fetch(
        "https://www.federalreserve.gov/releases/h10/releaseDates.json",
        "h10_release_dates.json",
    )
    calendar_dates = [date for year in json.loads(path.read_text())
                      for month in year["Months"] for date in month["Dates"]]
    if any(not isinstance(day, str) or not re.fullmatch(r"\d{8}", day) for day in calendar_dates):
        raise ValueError("H10 release calendar dates must use YYYYMMDD")
    pd.to_datetime(calendar_dates, format="%Y%m%d", errors="raise")
    dates = sorted(
        {
            date
            for date in calendar_dates
            if (pd.Timestamp(start) - pd.Timedelta(days=14)).strftime("%Y%m%d")
            <= date
            <= cutoff.strftime("%Y%m%d")
        }
    )
    frames, quarantined, retrieval_failures = [], [], []

    def fetch_date(day):
        worker = SourceClient(client.root, client.run_id, client.force, client.source_receipts)
        phase = "retrieval"
        try:
            source = worker.fetch(
                f"https://www.federalreserve.gov/releases/h10/{day}/",
                day + ".html",
                immutable=True,
                validate=lambda path: parsers.h10_frame(path.read_text(), day),
            )
            text = source.read_text()
            phase = "validation"
            frame = parsers.h10_frame(text, day)
            phase = "retrieval"
            metadata = source.with_suffix(source.suffix + ".meta.json")
            record = json.loads(metadata.read_text())
            if not record.get("validated"):
                record["validated"] = True
                temporary = metadata.with_suffix(metadata.suffix + ".tmp")
                try:
                    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2))
                    temporary.replace(metadata)
                finally:
                    temporary.unlink(missing_ok=True)
            return frame, worker.sources, None, None
        except Exception as error:
            if phase != "validation" or isinstance(error, OSError):
                return None, [], str(error) or type(error).__name__, "retrieval"
            preserved = []
            for name in list(worker.sources):
                metadata = client.root / name
                raw = Path(str(metadata)[: -len(".meta.json")])
                if name in worker.source_receipts:
                    preserved.append(name)
                    continue
                record = json.loads(metadata.read_text())
                identity = hashlib.sha256(json.dumps([record["url"], record.get("post"), record["sha256"]]).encode()).hexdigest()
                folder = client.root / "raw" / "quarantined" / identity
                cached = worker._cached(sorted(folder.glob("*/" + raw.name)), record["url"], record.get("post"), record["sha256"])
                if cached is None:
                    target = folder / client.run_id / raw.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    saved_meta = target.with_suffix(target.suffix + ".meta.json")
                    raw.replace(target)
                    metadata.replace(saved_meta)
                else:
                    saved_meta = cached.with_suffix(cached.suffix + ".meta.json")
                    raw.unlink()
                    metadata.unlink()
                preserved.append(str(saved_meta.relative_to(client.root)))
            return None, preserved, str(error) or type(error).__name__, "validation"

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(fetch_date, day): day for day in dates}
        for index, future in enumerate(as_completed(futures), 1):
            try:
                frame, sources, error, phase = future.result()
                client.sources.extend(sources)
                if phase is not None:
                    (retrieval_failures if phase == "retrieval" else quarantined).append({"date": futures[future], "detail": error})
                else:
                    frames.append(frame)
            except Exception as error:
                retrieval_failures.append({"date": futures[future], "detail": str(error) or type(error).__name__})
            if index % 50 == 0:
                emit(
                    message=f"汇率公布归档 {index}/{len(dates)}",
                    completed=index,
                    total=len(dates),
                )
    run_folder = client.root / "raw" / "h10" / client.run_id
    if run_folder.is_dir() and not any(run_folder.iterdir()):
        run_folder.rmdir()
    if retrieval_failures:
        raise ValueError("汇率归档抓取未完成，需重试：" + ", ".join(row["date"] for row in retrieval_failures))
    if not frames:
        raise ValueError("未取得有效汇率公布归档")
    frame = (
        pd.concat(frames, ignore_index=True)
        .sort_values(["available_at", "date"])
        .reset_index(drop=True)
    )
    if str(frame.publication_date.max().date()).replace("-", "") < dates[-1]:
        raise ValueError("最新汇率公布归档未通过核验；保留此前有效版本")
    return [
        (
            "fx/usd_cny",
            frame,
            {
                "source": "美联储H10历史公布版本",
                "quarantined": quarantined,
                "successful_releases": len(frames),
            },
            "按实际公布日期结束后可用；不是当日即期汇率",
        )
    ]


def update(
    data_dir, symbols=None, start="2013-01-01", end=None, force=False, emit=None
):
    data_dir = Path(data_dir)
    root = data_dir / "etf_research"
    if symbols is not None and any(not is_exchange_etf(symbol) for symbol in symbols):
        raise ValueError("ETF补充数据只接受交易所ETF代码")
    start, cutoff = date_range(start, end)
    selected = local_etfs(data_dir, symbols, cutoff)
    if not selected:
        return {"written": 0, "failed_units": [], "skipped": 0}
    root.mkdir(parents=True, exist_ok=True)
    emit = emit or (lambda **event: print(event.get("message", ""), flush=True))
    run_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    with ProcessLock(str(data_dir / ".etf-research.lock"), exit_on_contention=False):
        manifest = _manifest(root)
        expected_sources = {name: receipt for record in manifest["datasets"].values() for name, receipt in record.get("source_receipts", {}).items()}
        parser_sha256 = _parser_hash()
        force = force or manifest.get("parser_sha256") != parser_sha256
        failures, written, skipped = [], 0, 0
        units = selected + REFERENCE_UNITS
        for number, unit in enumerate(units, 1):
            receipt = manifest["units"].get(unit, {})
            try:
                if not force and receipt.get("status") == "ok" and _receipt_covers(receipt, start, str(cutoff.date())) and _local_input_matches(data_dir, unit, receipt):
                    if all(
                        (root / manifest["datasets"][key]["path"]).is_file()
                        and (root / manifest["datasets"][key]["path"]).stat().st_size
                        == manifest["datasets"][key]["bytes"]
                        and (root / manifest["datasets"][key]["path"]).stat().st_mtime_ns
                        == manifest["datasets"][key]["mtime_ns"]
                        and _evidence_current(root, manifest["datasets"][key])
                        for key in receipt.get("datasets", [])
                    ):
                        skipped += 1
                        if receipt.get("status") == "partial":
                            failures.append({"unit": unit, "detail": receipt["detail"]})
                        continue
            except (OSError, ValueError, KeyError):
                pass
            client = SourceClient(root, run_id, force, expected_sources)
            keys = []
            records, unit_written = {}, 0
            pending_paths = []
            candidate = {**manifest, "datasets": dict(manifest["datasets"]), "units": dict(manifest["units"])}
            temporary = root / "manifest.json.tmp"
            try:
                if unit in selected:
                    datasets = _fund(client, unit, cutoff, data_dir)
                elif unit in {"nasdaq100", "sp500"}:
                    datasets = _index(client, unit, cutoff)
                elif unit == "csi300":
                    datasets = _csi300(client, cutoff)
                elif unit == "au9999":
                    datasets = _gold(client, cutoff)
                elif unit == "vix":
                    datasets = _vix(client, cutoff, start)
                elif unit == "us_treasury":
                    datasets = _treasury(client, cutoff, start)
                else:
                    fx_start = min(
                        start,
                        pd.Timestamp(manifest["datasets"].get("fx/usd_cny", {}).get("archive_start", receipt.get("checked_start", start))).strftime("%Y-%m-%d"),
                    )
                    datasets = _fx(client, cutoff, fx_start, emit)
                if not datasets:
                    raise ValueError("未返回可保存的ETF补充资料")
                missing = sorted({key for _, _, identity, _ in datasets for key in identity.get("missing_datasets", [])})
                if any(key in manifest["datasets"] for key in missing):
                    raise ValueError("刷新缺少此前可用的必需数据，保留完整旧数据组：" + ", ".join(missing))
                for key, frame, identity, limitation in datasets:
                    if frame.empty:
                        raise ValueError("ETF补充资料为空：" + key)
                    if key.startswith("unadjusted/") and "source" not in frame:
                        frame = frame.assign(source=identity.get("source", "unknown"))
                    frame, unchanged = _merge_history(
                        root, key, frame, manifest["datasets"].get(key)
                    )
                    if key.startswith("unadjusted/"):
                        if identity.get("de_listed_date"):
                            before = len(frame)
                            frame = frame[frame.date < pd.Timestamp(identity["de_listed_date"])].reset_index(drop=True)
                            unchanged = unchanged and len(frame) == before
                        if identity.get("calendar_verified") and not frame.date.eq(pd.Timestamp(identity["required_date"])).any():
                            raise ValueError("ETF未复权行情尚未覆盖已核实交易日 " + identity["required_date"])
                    if frame.empty:
                        raise ValueError("ETF补充资料合并后为空：" + key)
                    sources, source_receipts = _merge_sources(root, manifest["datasets"].get(key, {}), client.sources)
                    if unchanged:
                        path = root / manifest["datasets"][key]["path"]
                    else:
                        path = root / "versions" / run_id / (key + ".parquet")
                        path.parent.mkdir(parents=True, exist_ok=True)
                        pending_paths.append(path)
                        frame.to_parquet(path, index=False)
                    if key.startswith("unadjusted/"):
                        origins = frame.source.unique().tolist()
                        identity = {**identity, "source": origins[0] if len(origins) == 1 else "mixed"}
                    records[key] = dict(
                        path=str(path.relative_to(root)),
                        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                        bytes=path.stat().st_size,
                        mtime_ns=path.stat().st_mtime_ns,
                        rows=len(frame),
                        start=str(frame.date.min().date()),
                        end=str(frame.date.max().date()),
                        identity=identity,
                        limitation=limitation,
                        sources=sources,
                        source_receipts=source_receipts,
                    )
                    if key == "fx/usd_cny":
                        records[key]["archive_start"] = fx_start
                    unit_written += len(frame)
                    keys.append(key)
                candidate["datasets"].update(records)
                candidate["units"][unit] = dict(
                    status="partial" if missing else "ok",
                    parser_sha256=parser_sha256,
                    checked_at_utc=datetime.now(timezone.utc).isoformat(),
                    checked_start=start,
                    checked_end=str(cutoff.date()),
                    datasets=keys,
                    local_input_sha256=client.local_input_sha256,
                )
                if missing:
                    detail = "来源尚无可用记录：" + ", ".join(missing)
                    candidate["units"][unit].update(detail=detail, missing_datasets=missing, category="source_empty")
                candidate["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
                candidate["parser_sha256"] = parser_sha256
                temporary.write_text(json.dumps(candidate, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                temporary.replace(root / "manifest.json")
                manifest = candidate
                for record in records.values():
                    expected_sources.update(record["source_receipts"])
                written += unit_written
                if missing:
                    failures.append({"unit": unit, "detail": detail, "status": "partial", "category": "source_empty"})
            except Exception as error:
                detail = str(error)
                category = ("source_unavailable" if isinstance(error, parsers.SourceUnavailable)
                            else "transport_error" if isinstance(error, (requests.RequestException, browser_requests.exceptions.RequestException, TimeoutError, ConnectionError))
                            else "validation_error" if isinstance(error, ValueError)
                            else "processing_error")
                try:
                    temporary.unlink(missing_ok=True)
                    protected = {source for record in manifest["datasets"].values() for source in record["sources"]}
                    protected |= {source[:-len(".meta.json")] for source in protected}
                    for path in client.created_files:
                        if str(path.relative_to(root)) not in protected:
                            path.unlink(missing_ok=True)
                    for path in client.created_files:
                        folder = path.parent
                        while folder != root / "raw" and folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                            folder = folder.parent
                    for path in pending_paths:
                        path.unlink(missing_ok=True)
                    for folder in {path.parent for path in pending_paths}:
                        if not any(folder.iterdir()):
                            folder.rmdir()
                    version = root / "versions" / run_id
                    if version.is_dir() and not any(version.iterdir()):
                        version.rmdir()
                except OSError as cleanup_error:
                    detail += f"; cleanup failed: {cleanup_error}"
                failures.append({"unit": unit, "detail": detail, "status": "failed", "category": category})
                manifest["units"][unit] = {
                    **receipt,
                    "status": "failed",
                    "detail": detail,
                    "category": category,
                }
                manifest["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
                manifest["parser_sha256"] = parser_sha256
                try:
                    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                    temporary.replace(root / "manifest.json")
                except OSError as manifest_error:
                    failures[-1]["detail"] += f"; failure receipt could not be saved: {manifest_error}"
                    manifest["units"][unit]["detail"] = failures[-1]["detail"]
                finally:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError as cleanup_error:
                        failures[-1]["detail"] += f"; cleanup failed: {cleanup_error}"
                        manifest["units"][unit]["detail"] = failures[-1]["detail"]
            emit(
                message=f"ETF补充数据 {number}/{len(units)}：{unit}",
                completed=number,
                total=len(units),
            )
        return {
            "written": written,
            "failed_units": failures,
            "skipped": skipped,
            "etfs": len(selected),
        }


def restore_dataset(data_dir, key, backup_file):
    """只恢复与当前清单哈希完全一致的备份，不用部分抓取替换历史。"""
    root = Path(data_dir) / "etf_research"
    with ProcessLock(str(Path(data_dir) / ".etf-research.lock"), exit_on_contention=False):
        manifest = _manifest(root)
        if key not in manifest["datasets"]:
            raise ValueError("清单没有该ETF补充数据集：" + key)
        record = manifest["datasets"][key]
        payload = Path(backup_file).read_bytes()
        if hashlib.sha256(payload).hexdigest() != record["sha256"]:
            raise ValueError("备份哈希与当前清单不符，不能用部分历史恢复")
        target = root / record["path"]
        if root.resolve() not in target.resolve().parents or target.is_symlink():
            raise ValueError("ETF补充数据恢复路径异常")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".restore.tmp")
        manifest_tmp = root / "manifest.json.tmp"
        try:
            temporary.write_bytes(payload)
            temporary.replace(target)
            record["bytes"] = target.stat().st_size
            record["mtime_ns"] = target.stat().st_mtime_ns
            manifest_tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            manifest_tmp.replace(root / "manifest.json")
        finally:
            temporary.unlink(missing_ok=True)
            manifest_tmp.unlink(missing_ok=True)


def export(data_dir, output_dir):
    root = Path(data_dir) / "etf_research"
    if not (root / "manifest.json").exists():
        return 0
    target = Path(output_dir) / "etf_research"
    resolved_target, resolved_root = target.resolve(), root.resolve()
    if (resolved_target == resolved_root or resolved_target in resolved_root.parents
            or resolved_root in resolved_target.parents):
        raise ValueError("导出目录不能覆盖或包含ETF补充数据源，也不能位于数据源内部")
    if target.exists() and not target.is_dir():
        raise ValueError("ETF导出目标必须为目录")
    target.parent.mkdir(parents=True, exist_ok=True)
    with ProcessLock(str(Path(data_dir) / ".etf-research.lock"), exit_on_contention=False), \
            ProcessLock(str(target.parent / ".etf-research-export.lock"), exit_on_contention=False), \
            tempfile.TemporaryDirectory(prefix=".etf-export-", dir=target.parent) as staging:
        recover_directory(target)
        manifest = _manifest(root)
        prepared = Path(staging) / "etf_research"
        prepared.mkdir()
        exported = json.loads(json.dumps(manifest))
        copied_sources = {}
        for key, record in exported["datasets"].items():
            path = root / record["path"]
            if (
                root.resolve() not in path.resolve().parents
                or path.is_symlink()
                or hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"]
            ):
                raise ValueError("ETF补充数据文件损坏或路径异常：" + key)
            if not re.fullmatch(r"[a-z_]+/[a-z0-9_.A-Z]+", key):
                raise ValueError("ETF补充数据键不合法")
            destination = prepared / (key + ".parquet")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
            record["path"] = key + ".parquet"
            for metadata in record["sources"]:
                if metadata in copied_sources:
                    payload = copied_sources[metadata]
                else:
                    source = root / metadata
                    if (
                        root.resolve() not in source.resolve().parents
                        or source.is_symlink()
                    ):
                        raise ValueError("ETF原始来源路径异常")
                    payload = json.loads(source.read_text())
                expected = record.get("source_receipts", {}).get(metadata)
                if expected and any(payload.get(field) != expected.get(field) for field in ("url", "post", "sha256", "retrieved_at_utc")):
                    raise ValueError("ETF原始来源与清单证据不符")
                if metadata in copied_sources:
                    continue
                raw = Path(str(source)[: -len(".meta.json")])
                if (
                    root.resolve() not in raw.resolve().parents
                    or hashlib.sha256(raw.read_bytes()).hexdigest() != payload["sha256"]
                ):
                    raise ValueError("ETF原始来源损坏")
                for file in [raw, source]:
                    copied = prepared / file.relative_to(root)
                    copied.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, copied)
                copied_sources[metadata] = payload
        (prepared / "manifest.json").write_text(
            json.dumps(exported, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        with directory_publication(prepared, target):
            pass
        return len(exported["datasets"])
