English | [简体中文](README_zh.md) | [繁體中文（台灣）](README_zh-TW.md) | [繁體中文（香港）](README_zh-HK.md) | [Deutsch](README_de.md)

# SimTradeData

[![Python 3.10+](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-red.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-1.2.0-brightgreen.svg)](CHANGELOG.md)
[![DuckDB](https://img.shields.io/badge/Storage-DuckDB-FFF000?logo=duckdb&logoColor=black)](https://duckdb.org/)
[![Parquet](https://img.shields.io/badge/Export-Parquet-50ABF1)](https://parquet.apache.org/)
[![Code Style: Ruff](https://img.shields.io/badge/Code%20Style-Ruff-D7FF64.svg)](https://docs.astral.sh/ruff/)
[![uv](https://img.shields.io/badge/Packaging-uv-261230)](https://docs.astral.sh/uv/)

Prepare local backtesting data for [SimTradeLab](https://github.com/kay-ou/SimTradeLab) and SimTradeDesk. China stocks use the default DuckDB and Parquet packages; ETFs and overseas assets in the US, Germany, Taiwan and Hong Kong use separate on-demand K-line extension packages.

## Start the web UI (recommended)

Install Python 3.10+, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Node.js 20+ with npm. From the project root:

```bash
npm run ui
```

Open the URL printed in the terminal (starting from **http://127.0.0.1:8765**, automatically skipping occupied ports). Optionally choose a fixed port:

```bash
npm run ui -- --port 8767
```

Select **Data market** to update China stock data. For overseas markets, enter the desired symbols to download separate K-line extension packages. Existing history is retained; the UI shows live progress, cancellation and retries. China-specific quarterly financials and ETF PCF appear under **Other data**. Minute data is not downloaded.

ETF NAV, historical share totals, reference indexes, Cboe VIX, US Treasury yields and publication-dated FX data remain available through the separate ETF research downloader in `data/etf_research/`. Default Desk bundles contain stock data and exclude ETF prices, PCF and research supplements. The scope is the local ETF universe after price updates; four core ETFs are used only if that pool is still empty. Unavailable publication times are kept unknown.

Use Settings to select the directory containing your market databases and enter your own API credentials, or pass `--data-dir /path/to/data`. Completion is checked against stored data; download task history is not persisted. Startup installs frontend dependencies and builds only when needed; uv synchronizes Python dependencies. The first available port from 8765 is selected automatically; use the URL printed in the terminal. The header supports Simplified Chinese, Traditional Chinese (Taiwan), Traditional Chinese (Hong Kong), English and German; the browser language is used initially and your manual choice is remembered.

After updating, use **Export backtest data** to generate and download the default CN stock package. ETFs and overseas assets are excluded. Recent China sessions can use small official daily packages instead of the historical ZIP. See the [UI guide](docs/WEB_DATA_ADMIN.md) (Chinese).

## On-demand asset extensions

ETFs and overseas securities are separate K-line assets for SimTradeDesk, downloaded only when selected:

```bash
uv run python scripts/download_extension.py --symbol 159919.SZ --start-date 2020-01-01
uv run python scripts/download_extension.py --market us --symbol AAPL.US --start-date 2020-01-01
```

The package is stored under `data/extensions/etf/159919.SZ/1d/`, with raw daily bars, source, units, hash and a manifest allowing `get_price` and `get_history` data interfaces. It does not claim stock financial, industry or ETF basket interfaces. Desk must enforce the allowlist and supply verified instrument trading rules; this repository declares the capabilities. Existing local ETF history is retained outside default exports. See [asset scope](docs/DATA_ASSET_SCOPE.md).

## Use prebuilt data

Download existing `data-cn-v*` packages from [Releases](https://github.com/kay-ou/SimTradeData/releases) into SimTradeLab’s `data/cn/`. Historical US releases follow the older delivery scheme; use on-demand extensions for new overseas downloads. Release artifacts have not been changed by this migration. These packages are not editable DuckDB source databases.

## CLI download and export

For CLI-only use, install Python and uv, run `uv sync`, then:

```bash
uv run python scripts/download.py
uv run python scripts/export_parquet.py
```

Exports default to `data/export/cn/`. See the [CLI guide](docs/CLI_GUIDE.md) for US stocks, individual sources and export options. Avoid concurrent UI and CLI writes to the same database.

Update commands and web jobs require acceptance of their declared datasets, securities and date ranges. Unresolved failures return a nonzero exit code and save a JSON report under `data/validation_runs/`. Publication requires checks before export and again against the exported snapshot. Acceptance covers the stated scope and available evidence; it does not certify complete provider history.

## Coverage and documentation

TDX supplies bulk daily history; Mootdx supports stock/ETF history queries, Tencent supplies unadjusted Shanghai/Shenzhen stock and ETF fallback bars, BaoStock supplies valuation/status/calendars, EastMoney supports selected fallback endpoints, and yfinance supplies US data. There are 223 mapped public financial fields; historical universes, publication-time semantics, L2 and some PCF data remain incomplete. Full PTrade equivalence is not guaranteed. Ordinary ETF price backtests do not require PCF.

| Need | Guide |
| --- | --- |
| Update, inspect and repair local data | [Web UI](docs/WEB_DATA_ADMIN.md) |
| US downloads, CLI and exports | [CLI guide](docs/CLI_GUIDE.md) |
| Available data and limitations | [Data coverage](docs/PTRADE_DATA_COVERAGE.md) |
| CI, monitoring, publishing and recovery | [Operations](docs/OPERATIONS.md) |
| Schemas, financials and PCF | [Documentation index](docs/README.md) |

Detailed user and coverage guides are maintained in Chinese; operations documentation includes English. Provider health samples do not certify complete historical coverage.

See [CHANGELOG](CHANGELOG.md) for version history and [LICENSE](LICENSE) for AGPL-3.0 terms.

## Sponsor


If this project helps you, consider sponsoring!

| WeChat Pay | Alipay |
|:---:|:---:|
| <img src="docs/sponsor/WechatPay.png?raw=true" alt="WeChat Pay" width="200"> | <img src="docs/sponsor/AliPay.png?raw=true" alt="Alipay" width="200"> |

