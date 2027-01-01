简体中文 | [繁體中文（台灣）](README_zh-TW.md) | [繁體中文（香港）](README_zh-HK.md) | [English](README.md) | [Deutsch](README_de.md)

# SimTradeData

[![Python 3.10+](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-red.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-1.2.0-brightgreen.svg)](CHANGELOG.md)
[![DuckDB](https://img.shields.io/badge/Storage-DuckDB-FFF000?logo=duckdb&logoColor=black)](https://duckdb.org/)
[![Parquet](https://img.shields.io/badge/Export-Parquet-50ABF1)](https://parquet.apache.org/)
[![Code Style: Ruff](https://img.shields.io/badge/Code%20Style-Ruff-D7FF64.svg)](https://docs.astral.sh/ruff/)
[![uv](https://img.shields.io/badge/Packaging-uv-261230)](https://docs.astral.sh/uv/)

为[SimTradeLab](https://github.com/kay-ou/SimTradeLab)和SimTradeDesk准备本地回测数据：境内股票使用默认DuckDB及Parquet包；ETF、美股、德国、台湾和香港标的单独按需下载为K线扩展包。

## 用网页管理数据（推荐）

需要Python 3.10+、[uv](https://docs.astral.sh/uv/getting-started/installation/)和Node.js 20+（含npm）。在项目根目录执行：

```bash
npm run ui
```

默认从 **http://127.0.0.1:8765** 启动，端口占用时自动选择下一个；以终端显示的地址为准。需要固定端口时可选：

```bash
npm run ui -- --port 8767
```

1. 在“数据市场”选择境内市场可更新默认股票数据；选择美股、德国、台湾或香港后，必须明确输入证券代码，单独下载K线扩展包；不下载分钟数据。
2. 已有有效数据自动跳过；下载时显示实时进度，可取消，失败后可继续补齐。
3. 股票和ETF分别显示已保存数量及日期范围；季度财务和ETF申赎清单位于“其他数据”。
4. 在“导出回测数据包”生成并下载默认CN股票包；ETF和海外标的不进入该包，扩展数据保存在中央目录的`extensions/`中。

ETF历史净值、份额/申赎汇总、标的指数和带公布日期的汇率资料仍可通过独立研究入口更新，保存于`data/etf_research/`；默认Desk股票导出不携带这些资料。研究入口使用本地ETF池，池为空时回退到四只核心ETF。尚未核实的净值公布时点保持缺失，不能作为当日交易信号。

在设置中选择已有市场数据库的中央目录并填写自己的API凭据，也可通过 `--data-dir /path/to/data` 指定目录。更新判断来自实际数据，不保存下载任务历史。启动时自动安装前端依赖、按需构建，并由uv同步Python依赖。端口从8765开始自动选择可用值，无需手填；以终端显示的地址为准。界面右上角支持简体中文、繁体中文（台湾）、繁体中文（香港）、English和Deutsch，首次跟随浏览器语言，之后记住手动选择。

完整操作、日期范围、质量修补、数据包导出与数据源健康检查见[网页使用指南](docs/WEB_DATA_ADMIN.md)。网页仅导出境内股票默认包，海外标的使用独立扩展下载；季度财务、深市历史PCF和单独交易日历同步仍用于A股。ETF研究补充数据同时包含Cboe VIX、美国国债3个月/2年/10年收益率及10年减2年利差，通过独立研究入口获取，不进入默认股票包。

## 直接使用现成数据

在[Releases](https://github.com/kay-ou/SimTradeData/releases)下载现有 `data-cn-v*`，将Parquet数据解压到SimTradeLab的 `data/cn/`。历史美股发布包属于旧交付方式，新下载使用按需扩展入口；本次没有修改线上发布物。发布包不是可直接更新的DuckDB数据库。

## 命令行下载与导出

仅使用命令行时安装Python和uv，执行 `uv sync` 后：

```bash
uv run python scripts/download.py
uv run python scripts/export_parquet.py
```

默认导出到 `data/export/cn/`。美股、独立来源和导出参数见[命令行指南](docs/CLI_GUIDE.md)。不要同时通过网页和命令行更新同一个数据库。

更新命令和网页任务必须通过所声明数据集、证券与日期范围的验收；存在未解决项时返回失败，并在 `data/validation_runs/` 保存JSON报告。发布前必须先验收数据库，导出后再核对快照。验收只证明所声明范围及可用证据，不代表数据源全历史完整。

## 数据覆盖与文档

日线批量来源为通达信官方历史包；Mootdx支持股票与ETF按需历史查询，腾讯提供沪深股票与ETF未复权备用行情，BaoStock提供估值、状态和日历等补充，东方财富为部分接口备用，美股使用yfinance。财务已有223个公开字段映射，但历史证券池、公告时点、L2和部分PCF仍有边界，不能视为完整PTrade等价。

| 想做什么 | 去哪里 |
| --- | --- |
| 下载、查看和修补本地数据 | [网页指南](docs/WEB_DATA_ADMIN.md) |
| 美股、命令行和Parquet导出 | [命令行指南](docs/CLI_GUIDE.md) |
| 确认可回测范围和缺失能力 | [数据覆盖](docs/PTRADE_DATA_COVERAGE.md) |
| CI、自动检查、发布和故障恢复 | [运维说明](docs/OPERATIONS.md) |
| 字段规范、财务和PCF详情 | [完整文档导航](docs/README.md) |

第三方接口会延迟、修订或不可用；健康样本通过不等于全市场历史完整。ETF普通价格回测不需要申赎清单。

版本变更见[CHANGELOG](CHANGELOG.md)。项目采用[AGPL-3.0](LICENSE)。

## 支持项目


如果项目对你有帮助，欢迎支持。

| WeChat Pay | Alipay |
|:---:|:---:|
| <img src="docs/sponsor/WechatPay.png?raw=true" alt="WeChat Pay" width="200"> | <img src="docs/sponsor/AliPay.png?raw=true" alt="Alipay" width="200"> |



ETF现在作为按需K线扩展标的：默认Desk股票数据包不含ETF行情、PCF和研究资料；使用 `uv run python scripts/download_extension.py --symbol 159919.SZ --start-date 2020-01-01` 单独获取。包中声明数据接口白名单，Desk需据此限制接口并补充标的交易规则。详见[数据与标的边界](docs/DATA_ASSET_SCOPE.md)。
