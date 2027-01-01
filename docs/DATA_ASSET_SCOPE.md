# 默认股票数据与按需扩展标的

分类依据是回测的数据需求和接口能力。ETF即使另有净值、PCF等资料，也作为K线扩展标的按需获取；这些辅助资料不使ETF自动进入默认股票数据包。

| 类别 | 下载和交付 | 数据接口 |
| --- | --- | --- |
| 默认PTrade股票数据 | 仅境内股票；现有股票更新、完整包和增量包 | 按项目已经确认的行情、财务、估值、除权和状态能力使用；分类不代表所有字段或历史均已验收 |
| 扩展回测标的 | 明确选定标的后单独下载；支持沪深ETF、美股、港股、台股和德国标的，使用独立扩展目录 | 当前扩展包只允许`get_price`、`get_history`数据接口；其余数据接口不应由Desk用空数据冒充支持 |

VIX、收益率、净值和PCF等研究输入单独保存，不自动混入默认股票包。BTC等标的可沿用扩展包及能力白名单的方式接入；本次没有新增加密货币下载器。

## 获取ETF扩展数据

```bash
uv run python scripts/download_extension.py --symbol 159919.SZ --start-date 2020-01-01
uv run python scripts/download_extension.py --symbol 510300.SS --start-date 2020-01-01 --end-date 2026-12-30 --output-root data/extensions/etf
```

每个标的保存到 `<output-root>/<symbol>/1d/`：

- `bars.parquet`：不复权日线，价格为人民币元、成交量为基金份数、成交额为人民币元；不填造缺失交易日。
- `manifest.json`：扩展类别、市场、标的、频率、请求和实际日期范围、来源、抓取时间、文件哈希及数据接口白名单。

刷新按日期合并，缩短请求范围不会删除已有历史；失败保留旧包。旧包哈希或身份不符时拒绝用部分新记录覆盖。来源返回有效记录不证明所请求范围、上市以来历史或交易规则完整。

当前能力声明为 `data_interfaces.mode="allowlist"`，`available=["get_price","get_history"]`。Desk应拒绝未列入的数据接口，包括股票财务、行业/板块、股票状态、除权和ETF申赎接口；交易下单、持仓等模拟接口由回测引擎提供，不由行情文件声明。包中 `requires_trading_rules=true`、`trading_rules_verified=false`，Desk必须提供对应ETF的交易日历、最小单位、结算和价格限制，不能统一假设所有ETF都是T+0或T+1。本仓库只生成能力声明，尚未修改Desk端的执行代码。

## 获取海外扩展数据

```bash
uv run python scripts/download_extension.py --market us --symbol AAPL.US --start-date 2020-01-01
uv run python scripts/download_extension.py --market us --symbol SPY.US --asset-type etf --start-date 2020-01-01
uv run python scripts/download_extension.py --market hk --symbol 0700.HK --start-date 2020-01-01
uv run python scripts/download_extension.py --market tw --symbol 2330.TW --start-date 2020-01-01
uv run python scripts/download_extension.py --market de --symbol SAP.DE --start-date 2020-01-01
```

海外扩展保存到 `data/extensions/<market>/<symbol>/1d/`。复用现有yfinance未复权日线处理，结束日期包含在请求内；成交额未知时保持空值，不以收盘价乘成交量估算。未指定类型时标记为`security`，不从代码猜测股票或ETF；已确认时可传入`--asset-type stock`或`--asset-type etf`。清单记录各市场币种、时区和参考交易日历；参考日历不证明每个交易所或标的的交易规则已核验。当前不携带财务、估值、分红或拆股文件，也不宣称完整复权或含分红收益回测。

网页选择海外市场后必须输入证券代码，任务直接写入独立扩展目录，不更新海外DuckDB。下载成功只说明取得可用记录，清单仍保留 `coverage_verified=false`。批量命令 `python -m simtradedata.market_update` 默认仅更新境内股票；海外调用必须指定一个市场和 `--symbols`，输出同样的扩展包。

## 默认包和已有数据

默认完整包及增量包排除ETF行情、估值和除权文件；股票元数据及状态清单也排除ETF成员。默认完整包不复制ETF研究目录或PCF。沪深按已确认代码分类；海外按已知证券类型排除ETF，更新时记录完整目录的类型以识别已有ETF记录。海外旧记录没有类型时，应先更新目录和元数据，不能仅凭代码判断它是股票还是ETF。

通达信供应商的原始ZIP可能同时含股票与ETF；默认导入只选股票，ETF按需入口直接查询所选标的，不下载全市场ZIP。已有本地ETF记录不删除，旧的指定ETF和独立研究下载入口仍可用于资料核验，但它们不会进入默认Desk股票包。

默认网页导出、下载链接及导出CLI仅提供境内股票包；海外旧下载包不再展示或交付，原文件和数据库保留。底层旧海外更新、完整/增量导出实现保留供研究核验，生成的清单标记为扩展类别，不作为默认Desk交付入口。

DeskX的五种语言另有明确请求的五地区独立市场发布入口，海外包仍标记扩展能力，股票包与ETF/虚拟币独立资产分开。它不改变默认网页交付范围，详见[DeskX五地区发布](DESKX_DATA_RELEASES.md)。

新默认清单标记 `data_category="ptrade"`、`asset_scope="stocks"`、`extensions_included=false`；独立扩展包标记 `data_category="extension"`及标的类型。旧的已安装Desk数据需要Desk在更新时按新范围处理，不能靠本仓库改动自动删除。
