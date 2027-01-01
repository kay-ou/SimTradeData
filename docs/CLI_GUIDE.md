# 命令行下载与导出

[返回文档导航](README.md)。日常股票与ETF更新推荐使用[网页管理台](WEB_DATA_ADMIN.md)；本页用于独立数据源、美股与Parquet导出。

先在项目根目录运行 `uv sync`。命令行下载和网页更新不要同时写入同一个数据库。

## 标的数据边界

默认Desk数据包和默认股票更新排除ETF自动采集。ETF作为K线扩展标的按需下载，不要求财务、板块或PCF：

```bash
uv run python scripts/download_extension.py --symbol 159919.SZ --start-date 2020-01-01
```

结果保存在`data/extensions/etf/<symbol>/1d/`，包含K线和接口白名单清单；Desk需消费清单来限制不支持的数据接口，并提供相应交易规则。现有ETF研究与指定ETF核验入口保留，但不混入默认股票包。详见[标的数据范围](DATA_ASSET_SCOPE.md)。

## 更新验收

所有更新入口在写入结束、关闭数据库连接后验收本次请求的数据集、证券和日期范围。阶段报错、历史缺口、未入库的源包记录、失效回执或必要字段异常会使命令返回非零退出码；已保存的有效记录保留，未解决项写入 `data/validation_runs/*.json`。写入数量或全库最大日期不能替代验收。网页任务同样需要验收通过才能显示完成。

行情以已结束的交易日为截止日，报告同时记录请求范围与实际验收范围。日历无法核实、上市日期不明等情况保留为未解决项，不虚构缺失行情或生命周期。独立来源命令只要求自身声明的范围；`--status`、帮助和 `--download-only` 不执行入库验收。显式跳过的数据集不在本次验收范围。

财务缓存重解析只核对本地源包、解析指纹和实际入库记录，不证明远端没有新修订。报告中的 `source_completeness_verified=false` 表示尚未证明数据源全历史完整；稀疏事件数据也不能仅凭有记录就证明来源无遗漏。

可单独运行发布前验收；它只读数据库并保存报告，不下载、导出或发布：

```bash
uv run python -m simtradedata.update_validation --data-dir data --market cn
```

`scripts/release_data.sh` 在任何导出前强制验收全部待发布市场，导出后再核对快照；失败即停止打包与发布。`scripts/run_daily.sh` 要求 `INTEGRITY_STRICT=1`，不支持关闭验收。

## 下载数据

**推荐方式：统一下载命令**

统一命令运行主要A股下载阶段，使用 TDX 日线包作为快速 OHLCV 路径，再自动编排 Mootdx 和 BaoStock 各自擅长的数据：

```bash
# 每日/生产 CN 刷新（推荐）
# TDX: OHLCV 全历史和日线包导入
# Mootdx: 除权除息、批量财务
# BaoStock: 估值指标、ST/停牌状态、指数成分股、日历和指数查询
uv run python scripts/download.py

# 旧参数仍兼容；TDX 包失败不会启用 Mootdx 日线兜底
uv run python scripts/download.py --tdx-download --skip-mootdx-ohlcv

# 使用已下载的 TDX ZIP 文件
uv run python scripts/download.py --tdx-source data/downloads/hsjday.zip --skip-mootdx-ohlcv

# 查看数据状态
uv run python scripts/download.py --status

# 跳过财务数据（更快）
uv run python scripts/download.py --tdx-download --skip-mootdx-ohlcv --skip-fundamentals

# 仅运行 Mootdx 补充数据阶段（不下载 OHLCV）
uv run python scripts/download.py --source mootdx

# 仅运行 BaoStock 阶段
uv run python scripts/download.py --source baostock
```

**数据源分工说明**

默认统一命令不运行ETF研究补充更新；明确使用`--source etf`或在`--source all`中指定`--etf-symbols`才会运行。研究入口使用补采阶段开始时的本地ETF池。研究入口可以选择已有本地ETF池；只有该阶段开始时池仍为空，才回退到纳指、标普500、黄金、沪深300四只核心ETF。数据单独保存在`data/etf_research/`，与PCF类似，不改变股票行情表的口径。

默认ETF池排除本地已核实、截至更新截止日期已退市的证券，保留其历史文件；显式指定代码仍可检查历史来源。货币ETF按来源类型保存万份收益和七日年化百分比至`money_market/`，不生成普通基金净值，也不虚构公布时间。命令行分别报告更新失败和资料不完整：来源没有公告时可保存其他可用资料，但仍保留待重试状态；来源无记录、页面失效与校验错误分别记录原因。

份额表的说明行保留在精度注记中，不当作日期记录；带星号的合并份额或资产不当作单只ETF的数值，并标记`source_aggregate=True`、禁止信号使用。

```bash
# 只更新ETF补充资料；正常更新命令已默认包含该阶段
uv run python scripts/download.py --source etf

# 明确指定ETF；未指定时使用已有ETF池
uv run python scripts/download.py --source etf --etf-symbols 513100.SS,513500.SS,518880.SS,510300.SS

# 独立入口支持自定义数据目录、H10汇率归档起始范围和截止日期
uv run python scripts/download_etf_research.py --data-dir data --end-date 2026-11-26
uv run python scripts/download_etf_research.py --symbols 513100.SS --refresh

# 需要时跳过补充阶段
uv run python scripts/download.py --skip-etf-research

# 数据文件丢失或损坏时，从已解压的同版本导出备份恢复；此命令不下载
uv run python scripts/download_etf_research.py --data-dir data --restore-dataset nav/513100.SS --restore-file /path/to/backup/etf_research/nav/513100.SS.parquet
```

`--start-date`（统一入口的`--etf-start-date`）限制H10汇率公布归档、VIX和美国国债收益率的起始范围，并参与刷新回执判断，不改变其他参照指数请求范围：Nasdaq和Yahoo指数固定从2010-01-01请求，沪深300备用行情请求从1990-01-01开始，黄金接口使用来源默认范围。ETF净值、份额和公告获取来源提供的历史，ETF备用行情从1990-01-01请求；各资料按截止日期过滤。恢复操作要求备份SHA256与当前清单完全一致，不接受部分历史或其他版本；恢复后重新运行更新或导出。没有同版本备份时应先找回原文件，不能通过`--refresh`绕过历史保护。`--source etf`不能与`--skip-etf-research`同时使用。

包括单位/累计净值、历史份额与期间申赎、定期报告日期、纳指及标普价格/总收益指数、沪深300、Au99.99、美联储H10人民币汇率公布归档、Cboe VIX及美国国债收益率。ETF未复权行情优先复用已更新的本地行情；缺失或落后时才查询备用来源。默认截止日期随中国时区当前日期推进，开市日15:30之前使用已结束的前一工作日，节假日的实际最后行情日期以来源为准。

六小时内，同一ETF或参照单元在相同解析版本、实际检查范围内会跳过；日期推进、解析代码变化或六小时后再次更新会重查可变源，避免周末或同日稍后公布的净值一直漏采。`--refresh`可强制重新请求。缩短刷新范围不会把此前较长范围标成已刷新，更新一只ETF也不会替其他ETF确认解析器已升级。

新增参考数据在明确执行ETF研究补充更新时采集，可用独立研究导出获取；默认Desk股票包不包含它们，无需账号或API Key：

| 数据集 | 来源与字段 | 单位 |
| --- | --- | --- |
| `indexes/vix` | Cboe官方历史CSV；`open/high/low/close` | 波动率指数点数，无成交量 |
| `rates/us_treasury` | FRED转发美联储H.15；`yield_3m_pct/yield_2y_pct/yield_10y_pct` | 国债恒定期限年化收益率，百分数，例如4.5表示4.5% |
| 同一收益率文件的 `spread_10y_2y_pp` | 10年减2年收益率；任一期缺失则保持空值 | 百分点，可为负 |

收益率不会换算为每日回报或债券价格，节假日及缺失观测不前向填充。两类来源提供当前历史快照，未提供逐日原始公布版本；`published_at`和`available_at`保持未知，`signal_eligible=False`，不能直接按观测日期生成历史交易信号。原始响应、抓取时间及哈希随数据保存。最新观测日期以来源为准，刷新成功不等于历史完整或已公布至请求截止日。VIX请求范围内的OHLC异常会拒绝保存，范围外的早期异常不影响正常区间更新；失败保留已有版本。

本地ETF行情新增或修订、影响截止行情日的日历变化，也会使该ETF刷新回执失效；备用行情补齐缺失日期时保留重叠日期的本地修订。合并后的未复权行情逐条保留`source`，混合来源不会统一标成最新来源。H10清单单独记录请求的归档起始范围，刷新时不会以更早的观测日期反复扩大回溯；重抓归档写入独立快照，核验通过后才可复用，不覆盖此前的来源证据。

新旧记录按日期合并；一个单元的全部资料保存成功后才更新清单，途中失败时保留此前整组记录、清理当次未提交文件并记录失败单元。空数据集不记为成功。已验证的H10历史公布版本保持不变，日期异常归档隔离；当前归档抓取失败不会冒充最新覆盖。

日历已核实的最新行情日尚未取得时，ETF单元保持失败待重试。H10清单中任一公布归档抓取失败也不确认整段刷新成功；已核验归档缓存仍可供下一次重试复用。失败单元新建的可变原始响应会清理；相同请求与相同内容的响应复用已有来源证据，最新检查时间保留在刷新回执中。完整导出对重复引用的来源文件只复制一次。

清单保留各来源的请求及内容哈希：原始响应或旁证丢失后，只有相同请求、相同内容且通过哈希核验的重抓证据可以替换缺失引用；不同内容不能冒充历史来源。H10本地文件读取失败同样保持待重试，不作为日期异常归档隔离。统一入口在开始任何下载阶段前校验ETF日期参数。

刷新判断同时检查来源响应和旁证的文件状态，缺失或变化会触发核验与修复。已核验的H10旁证不重复改写，新旁证的核验标记原子发布。合并后行内容未变化时复用当前Parquet；实际变化的旧版本保留作恢复备份，不自动删除历史归档。

来源旁证的抓取时间也与清单核对，不接受对旧旁证时间戳的修改；同内容重抓修复使用新快照及其实际抓取时间。仅保存成功的2xx响应。异常H10归档继续重查以接受来源修正，相同请求、相同内容的隔离证据只保留一份。

客户端不请求分段下载，意外的206部分响应会被拒绝。旧H10缓存若不再通过当前解析器，将保留旧证据并获取新快照；后续优先复用能通过当前核验的缓存。并发下载结束后才清理共享的临时归档目录。

ETF最后应有行情日沿用本地已核实的退市日期和停牌记录；已退市ETF不要求退市后的行情。只有候选交易日至截止日的日历记录完整时才确认该交易日，日历缺口不会被最大日期掩盖。H10合并只增加新的公布/观测键，已有公布值保持不变；需要修订历史值时须明确迁移。

两种入口都会拒绝显式空ETF列表和无效代码；省略选择参数才使用默认池。解析指纹覆盖解析器及入库转换实现，转换修正后旧回执失效。清理失败会与原始单元错误一起记录，不阻止其他单元继续更新；已有已提交数据指针保留。

历史研究输入、结果及旧脚本位于 `data/etf_research/archive/` 和 `research_runs/`，与正式 `manifest.json`、`versions/`、`raw/` 分开管理。完整导出只带清单引用的数据及来源证据，不打包整份研究目录。归档快照不会自动登记为正式补采数据，覆盖以生产清单及实际记录为准。

ETF研究资料保留`etf_research/`及原始来源、请求参数、抓取时间和哈希，独立研究导出可携带这些证据；默认股票完整包及网页下载包不附带该目录。现有股票增量包协议没有增加这些辅助目录，补充资料使用独立研究导出或本地更新目录。免费接口的覆盖不能保证完整：净值公布时间缺失时`signal_eligible=False`，份额为期间汇总，Au99.99历史日线时点尚未核实，H10按公布日期结束后才能使用，不能当作中国同日即期汇率。

| 数据类型 | 负责数据源 | 原因 |
|---------|-----------|------|
| 行情 OHLCV（每日/全历史） | TDX 日线包 | 最快，批量导入源包所含历史与最新日线，大小随来源变化 |
| 行情 OHLCV（逐证券查询） | Mootdx，失败后依次使用 EastMoney、腾讯、BaoStock | 已恢复匿名初始化，支持股票与ETF历史分页 |
| 除权除息 (XDXR) | Mootdx | 数据更完整 |
| 批量财务数据 | Mootdx | 一个ZIP=所有股票，远优于逐股查询 |
| 估值 PE/PB/PS/换手率 | BaoStock | 独有数据 |
| ST/停牌状态 | BaoStock | 独有数据 |
| 指数成分股 | BaoStock | 独有数据 |
| 交易日历 | BaoStock | 独立交易所日历 |
| 基准指数 | TDX 日线包 / BaoStock | 批量导入 / 逐指数查询 |
| ETF研究补充资料 | 天天基金（基金资料）、东方财富（沪深300及备用行情）、Nasdaq、Yahoo、上海黄金交易所、美联储H10、Cboe、FRED | 保留不同价格口径、原始来源和实际公布日期 |

统一日线路由的顺序为 `mootdx → eastmoney → tencent → baostock`。腾讯无需账号或 API Key，仅接入沪深股票和ETF日线；价格不复权，成交量统一为股/份，成交额为元。腾讯的普通 `fqkline` 响应可能没有实际成交额，因此复用已有ETF的 `newfqkline` 接口；不以价格乘成交量估算成交额。来源切换思路参考 [OpenBar](https://github.com/margbug01/OpenBar/tree/main/work/market)，保留本项目的回测价格口径。

可单独检查腾讯来源，避免其他来源的成功掩盖故障：

```bash
uv run python -m scripts.check_data_sources --sources tencent --attempts 1
```

单源查询可使用 `SmartRouter(config={"daily_bars": {"cn": ["tencent"]}})` 的 `get_daily_bars(symbol, start_date, end_date)`；结果的 `attrs["source"]` 标记实际来源。腾讯响应缺少成交额、只返回复权数据或单位校验失败时拒绝使用；限流和连接失败进入共享冷却。公开接口可能变化，空结果不代表停牌，也不代表历史已经完整。

**单独使用某个数据源**

```bash
# BaoStock（包含估值数据，但速度较慢）
uv run python scripts/download_efficient.py
uv run python scripts/download_efficient.py --skip-fundamentals
uv run python scripts/download_efficient.py --valuation-only  # 仅估值+状态

# Mootdx 补充数据（除权除息和批量财务，不下载 OHLCV）
uv run python scripts/download_mootdx.py
uv run python scripts/download_mootdx.py --skip-fundamentals
```

**EastMoney 补充数据（资金流向、龙虎榜、融资融券）**

```bash
# 下载最近30天的补充数据（需先有行情数据）
uv run python scripts/download_daily_extras.py

# 指定天数（龙虎榜 API 仅保留~30天数据，建议定期运行）
uv run python scripts/download_daily_extras.py --days 7
```

**可转债基础资料（PTrade确认字段子集）**

```bash
uv run python scripts/download_convertible_bonds.py
uv run python scripts/download_convertible_bonds.py --db-path data/cn.duckdb
```

无需账号，下载沪深来源目录并验收完整分页、原始记录哈希及实际入库。保存当前转股价、转股价值、溢价率、正股和生命周期日期，按UTC观察时间保留快照；完整CN导出会附带`metadata/convertible_bonds.parquet`。来源包含历史及待上市记录，不代表券商可交易名单；未知转股比例不推算。详见[字段与版本边界](PTRADE_DATA_COVERAGE.md#可转债基础资料2026-12-31新增)。

**海外标的按需扩展下载（yfinance）**

使用yfinance免费获取选定标的K线，无需API Key：

```bash
uv run python scripts/download_extension.py --market us --symbol AAPL.US --start-date 2020-01-01
uv run python scripts/download_extension.py --market hk --symbol 0700.HK --start-date 2020-01-01
uv run python scripts/download_extension.py --market tw --symbol 2330.TW --start-date 2020-01-01
uv run python scripts/download_extension.py --market de --symbol SAP.DE --start-date 2020-01-01
```

美股代码格式为`AAPL.US`，独立扩展包保存到`data/extensions/us/AAPL.US/1d/`。海外ETF需传入`--asset-type etf`。旧`download_us.py`及海外DuckDB资料保留供研究核验，不作为默认Desk交付入口。扩展包当前仅声明K线接口，未知成交额保持空值；详见[数据分类说明](DATA_ASSET_SCOPE.md)。

**TDX 官方历史数据包**

```bash
# 下载并导入通达信官方日线包
uv run python scripts/download_tdx_day.py

# 强制重新下载
uv run python scripts/download_tdx_day.py --force-download

# 使用已下载的文件
uv run python scripts/download_tdx_day.py --file hsjday.zip
```

## 导出为 Parquet

```bash
# 导出 A股 → data/export/cn/
uv run python scripts/export_parquet.py

# 自定义输出目录
uv run python scripts/export_parquet.py --market cn --output /custom/path
```

## 在 SimTradeLab 中使用

```bash
# 复制导出数据到 SimTradeLab 数据目录
rsync -a data/export/cn/ /path/to/SimTradeLab/data/cn/
```

## 完整快照与增量包

普通导出从DuckDB重建目标目录，不在原Parquet文件上合并。维护者可生成独立增量包：

完整包和增量包在同一数据库事务快照中准备，验证成功后再替换目标目录。若进程在目录替换中断，下一次导出会从相邻的 `.<目录名>.previous` 恢复上一完整包；该目录不在临时清理范围内。

```bash
uv run python scripts/export_parquet.py --delta --base-version 2026-06-20 --target-version 2026-06-22
```

默认导出CLI的完整包、增量包仅支持境内股票。美股等海外标的通过扩展入口刷新，按日期合并已有历史；旧海外完整/增量实现保留供研究核验，清单标记扩展类别，不作为默认Desk下载包。

GitHub Releases和本地发布提供完整基线。发布、生产调度与失败恢复见[运维说明](OPERATIONS.md)。字段和目录结构见[Parquet格式](PTRADE_PARQUET_FORMAT.md)。

SEC 批量修复可通过 `scripts/repair_us_valuation.py --security-directory <nasdaqtraded.txt>` 使用 Nasdaq 官方证券目录快照核实普通股报价单位。目录文件和摘要保存在修复审计目录中。ADS、ADR 或没有明确普通股名称的报价不计算股数相关估值；可验证的发行人财务比率仍保留。当前证券名称不能证明全部历史单位转换，报告会保留这一限制。

旧库的 ROE TTM 若没有来源标记，程序无法确认它来自外部来源还是旧计算。重算前会把原值保存在 `_legacy_roe_ttm_audit`，然后按已存四个季度生成明确标记的派生值；重新导入的来源 TTM 值会保留并优先使用。
