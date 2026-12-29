[简体中文](README_zh.md) | 繁體中文（台灣） | [繁體中文（香港）](README_zh-HK.md) | [English](README.md) | [Deutsch](README_de.md)

# SimTradeData

[![Python 3.10+](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-red.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-1.2.0-brightgreen.svg)](CHANGELOG.md)
[![DuckDB](https://img.shields.io/badge/Storage-DuckDB-FFF000?logo=duckdb&logoColor=black)](https://duckdb.org/)
[![Parquet](https://img.shields.io/badge/Export-Parquet-50ABF1)](https://parquet.apache.org/)
[![Code Style: Ruff](https://img.shields.io/badge/Code%20Style-Ruff-D7FF64.svg)](https://docs.astral.sh/ruff/)
[![uv](https://img.shields.io/badge/Packaging-uv-261230)](https://docs.astral.sh/uv/)

為[SimTradeLab](https://github.com/kay-ou/SimTradeLab)和SimTradeDesk準備本地回測數據：支持A股及ETF、美股、德國、臺灣和香港五個市場，多源下載到DuckDB，再導出為Parquet數據包。

提供網頁管理介面，可下載、補齊與匯出回測資料。

![SimTradeData 網頁管理介面（首次啟動）](docs/images/web-ui-zh-TW.png)

## 用網頁管理數據（推薦）

需要Python 3.10+、[uv](https://docs.astral.sh/uv/getting-started/installation/)和Node.js 20+（含npm）。在項目根目錄執行：

```bash
npm run ui
```

默認從 **http://127.0.0.1:8765** 啟動，端口占用時自動選擇下一個；以終端顯示的地址為準。需要固定端口時可選：

```bash
npm run ui -- --port 8767
```

1. 在“數據市場”選擇A股及ETF、美股、德國、臺灣或香港，再點擊“更新回測數據”，下載並補齊所選市場日線，無需逐只選擇；不下載分鐘數據。
2. 已有有效數據自動跳過；下載時顯示實時進度，可取消，失敗後可繼續補齊。
3. 股票和ETF分別顯示已保存數量及日期範圍；季度財務和ETF申贖清單位於“其他數據”。
4. 在“導出回測數據包”生成並下載CN、US、DE、TW或HK包，解壓到對應應用的數據目錄；不需要在頁面輸入導出命令或路徑。

更新還會刷新ETF歷史淨值、份額/申贖彙總、標的指數和帶公佈日期的匯率資料，保存於`data/etf_research/`；完整導出包攜帶這些資料和來源證據。默認在行情更新後選擇本地ETF池，僅該階段池仍為空時回退到四隻核心ETF。尚未核實的淨值公佈時點保持缺失，不能作為當日交易信號。

在設置中選擇已有市場數據庫的中央目錄並填寫自己的API憑據，也可通過 `--data-dir /path/to/data` 指定目錄。更新判斷來自實際數據，不保存下載任務歷史。啟動時自動安裝前端依賴、按需構建，並由uv同步Python依賴。端口從8765開始自動選擇可用值，無需手填；以終端顯示的地址為準。界面右上角支持簡體中文、繁體中文（臺灣）、繁體中文（香港）、English和Deutsch，首次跟隨瀏覽器語言，之後記住手動選擇。

完整操作、日期範圍、質量修補、數據包導出與數據源健康檢查見[網頁使用指南](docs/WEB_DATA_ADMIN.md)。網頁可下載、更新和導出五個市場的日線；季度財務、深市歷史PCF和單獨交易日曆同步仍用於A股。

## 直接使用現成數據

在[Releases](https://github.com/kay-ou/SimTradeData/releases)下載 `data-cn-v*` 或 `data-us-v*`，將Parquet數據分別解壓到SimTradeLab的 `data/cn/` 或 `data/us/`。發佈包不是可直接更新的DuckDB數據庫。

## 命令行下載與導出

僅使用命令行時安裝Python和uv，執行 `uv sync` 後：

```bash
uv run python scripts/download.py
uv run python scripts/export_parquet.py
```

默認導出到 `data/export/cn/`。美股、獨立來源和導出參數見[命令行指南](docs/CLI_GUIDE.md)。不要同時通過網頁和命令行更新同一個數據庫。

更新命令和網頁任務必須通過所聲明數據集、證券與日期範圍的驗收；存在未解決項時返回失敗，並在 `data/validation_runs/` 保存JSON報告。發佈前必須先驗收數據庫，導出後再核對快照。驗收只證明所聲明範圍及可用證據，不代表數據源全歷史完整。

## 數據覆蓋與文檔

日線批量來源為通達信官方歷史包；Mootdx支持股票與ETF按需歷史查詢，BaoStock提供估值、狀態和日曆等補充，東方財富為部分接口備用，美股使用yfinance。財務已有223個公開字段映射，但歷史證券池、公告時點、L2和部分PCF仍有邊界，不能視為完整PTrade等價。

| 想做什麼 | 去哪裡 |
| --- | --- |
| 下載、查看和修補本地數據 | [網頁指南](docs/WEB_DATA_ADMIN.md) |
| 美股、命令行和Parquet導出 | [命令行指南](docs/CLI_GUIDE.md) |
| 確認可回測範圍和缺失能力 | [數據覆蓋](docs/PTRADE_DATA_COVERAGE.md) |
| CI、自動檢查、發佈和故障恢復 | [運維說明](docs/OPERATIONS.md) |
| 字段規範、財務和PCF詳情 | [完整文檔導航](docs/README.md) |

第三方接口會延遲、修訂或不可用；健康樣本通過不等於全市場歷史完整。ETF普通價格回測不需要申贖清單。

版本變更見[CHANGELOG](CHANGELOG.md)。項目採用[AGPL-3.0](LICENSE)。

## 支持項目


如果項目對你有幫助，歡迎支持。

| WeChat Pay | Alipay |
|:---:|:---:|
| <img src="docs/sponsor/WechatPay.png?raw=true" alt="WeChat Pay" width="200"> | <img src="docs/sponsor/AliPay.png?raw=true" alt="Alipay" width="200"> |
