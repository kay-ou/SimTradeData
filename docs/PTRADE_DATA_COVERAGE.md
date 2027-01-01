# PTrade 数据接口对照与通达信补充能力

核查日期：2026-11-20。以本仓库的
[PTrade API 参考](reference/PTrade_API_mini_Reference.md)及
[财务字段定义](archive/requirements/Ptrade_Financial_API.md)为基线。
实际券商版本仍需用对应文档和真实返回样本验收。
本文的“可获取”不代表已实现完整 PTrade API 或历史数据同等覆盖。

## 已实测与待补范围

| PTrade 数据能力 | 当前通达信证据 | 兼容边界与下一步 |
| --- | --- | --- |
| `get_price` / `get_history` 日线 | 两只股票、三只 ETF 自 2015 年起历史已验证；匿名初始化有效 | 已恢复按需查询优先级；继续对齐频率、复权、停牌填充、包含结束日及返回形状 |
| 分钟 K 线 | 项目接口已有且健康检查通过 | 核对一分钟时间归属、手/股单位和各频率历史保留范围，不能假定拥有 PTrade 的完整多年分钟历史 |
| `get_snapshot` 基础行情 | 已接入 SmartRouter，实测两只股票和一只 ETF；提供最新价、昨收、开高低、成交额、总量、内外盘及五档，另计算涨跌幅与成交均价 | 数量由手换算为股/份；修正漏返、乱序和跨市场同代码的证券匹配。仅提供确认子集，时间戳、交易状态和涨跌停价等字段不伪造 |
| `get_gear_price` | 已接入 SmartRouter，支持字符串返回单证券档位、列表返回按证券索引的档位 | 数量换算为股/份，无 L2 委托笔数为 0；快照第一档队列为空。未将五档合计量冒充全盘口总量 |
| 历史分笔成交 | 已接入 `get_history_transactions`；最新交易日取得 20 条，保留 `time/price/vol/buyorsell` 原始字段 | 时间只有 `HH:MM`，缺毫秒、成交编号、买卖委托编号；方向值含 5，保留原值，不映射为 PTrade L2 方向 |
| 历史分时曲线 | 已接入 `get_history_minutes`；取得 240 条 | 保留源价格和量，未伪造分钟 OHLC 或时间戳；历史保留范围未承诺 |
| `get_stock_info` | 财务摘要有上市日、股本、地区、行业等字段，股票列表有名称 | 摘要为最新快照；需要验证股本单位并补真实退市日、证券类别及历史证券池，不能把当前存续股票池用于所有历史日期 |
| F10 公司资料 | 已接入 `get_f10_catalog` / `get_f10_detail`；取得 16 个目录，“最新提示”正文 8,142 字符 | 目录统一返回 DataFrame，正文保留原文；文本不等于结构化财务字段 |
| `get_stock_blocks` | 已修复 SDK 分块下载重叠导致的解析错位，新增 `get_blocks` 获取原始通达信分类 | 三个文件共 48,964 条成员记录，代码全部为有效六位数字，同文件同板块内无重复；仍需对齐 PTrade 的 XBHS 分类与代码，不能直接宣称 `get_stock_blocks` 等价 |
| `get_index_stocks(date)` | 当前板块文件不构成已验证的历史指数成分档案 | 保留现有来源，补充有生效日期的官方成分数据；不能将当前板块成员当作任意历史日期的指数成分 |
| `get_fundamentals` | 最新季度包有 5,576 家公司、659 列；已映射 230 个位置，提供 223 个公开字段（含一个派生字段） | 已贯通解析、DuckDB 与 Parquet；659 列包含未审定字段，不能全部等同于 PTrade 字段，完整查询语义仍需对齐 |
| `get_stock_exrights` | 已有除权数据与项目适配 | 对齐每股分红、配股、送转、股本变更及前后复权系数，不只对齐名称 |
| `get_etf_info` / `get_etf_stock_info` | 新增沪深交易所官方 PCF 源及已确认字段子集，不依赖通达信 | 深市已实测 2020、2026 年指定日期；沪市当前仅最新清单。保留日期、市场和申购/赎回不同现金金额，详见 [PCF 与历史覆盖](ETF_PCF_DATA.md) |

当日分笔接口本次返回空，核查时北京时间已是非交易日；这不能作为接口失效的证明。
上述快照、五档、F10、板块和历史接口已接入 SmartRouter，新增健康检查逐项验证。
它们是按需读取接口，没有自动归档全部实时行情或重建历史板块；获取及保存示例见
[通达信获取示例](#通达信获取示例)。

## 已补齐的财务字段

以下位置在 `gpcw20260930.zip` 中与文档中文字段相符，且实际存在非零记录。
以下示例已纳入本次新增的 173 个位置映射，并贯通存储和导出。
完整清单及源单位见 [新增 FINVALUE 映射](reference/tdx_finvalue_extended.md)。
实际季度包已验证源值换算，并对普通企业、银行样本完成临时数据库与 Parquet 回读。
这不代表所有公司每个字段都有值；源零值保持为零，不能据此判断是否缺报。

| FINVALUE 位置 | 通达信字段 | 已映射字段 |
| ---: | --- | --- |
| 9 | 交易性金融资产 | `trading_assets` |
| 10 | 应收票据 | `bill_receivable` |
| 35 | 商誉 | `good_will` |
| 65 | 资本公积 | `capital_reserve_fund` |
| 77 | 销售费用 | `operating_expense` |
| 78 | 管理费用 | `administration_expense` |
| 93 | 所得税 | `income_tax_cost` |
| 98 | 销售商品、提供劳务收到的现金 | `goods_sale_service_render_cash` |
| 101 | 经营活动现金流入小计 | `subtotal_operate_cash_inflow` |
| 102 | 购买商品、接受劳务支付的现金 | `goods_and_services_cash_paid` |
| 103 | 支付给职工及为职工支付的现金 | `staff_behalf_paid` |
| 104 | 支付的各项税费 | `all_taxes_paid` |
| 132 | 期初现金及现金等价物余额 | `begin_period_cash` |
| 133 | 期末现金及现金等价物余额 | `end_period_cash_equivalent` |

当前按逻辑表统计的字段覆盖见 [财务覆盖表](PTRADE_FINANCIAL_COVERAGE.md)：
资产负债表为 83/114（73%），利润表为 35/54（65%），现金流量表为
69/81（85%）。这是字段支持率，不代表完整 PTrade API、历史版本或每行非空覆盖。
现有数据库会自动补建可空列；已下载历史季度优先在网页高级选项使用“只重新解析缓存”填充新字段。缓存缺失时先智能补齐；命令行刷新方式见财务覆盖表。

## 当前免费行情通道不能直接补齐的项目

- **Level-2 逐笔委托/成交**：PTrade 明确要求 L2，含毫秒时间、委托/成交编号、
  买卖关联编号、撤单标记和通道号。普通 TDX 分笔接口缺少这些信息，需有授权的 L2 源。
- **ETF 申赎与 PCF 剩余缺口**：已新增交易所来源，但沪市历史、深市连续历史覆盖、
  申赎代码、部分现金字段口径和成分停牌状态仍待补。不能将最新清单用于过去日期，
  指数成分、季度持仓也不能替代每日申赎清单。
- **完整银行/券商/保险财报**：现有 FINVALUE 不足以证明金融行业专用字段完整；
  需补充专门财务报表源，并按 PTrade 表和字段核验。
- **真实账户数据**：资金、持仓、柜台订单、账户成交、券商融券库存与费率
  来自券商/PTrade 交易连接。模拟引擎产生的记录应标为模拟数据。

## 接近一比一需要单独验收的语义

1. **时间可见性**：区分财报期末、公告日、数据修订日；历史查询只使用当时可见版本。
   仅按报告期前填充会产生未来数据风险。
2. **接口返回与参数**：字段名、类型、代码后缀、单位、频率、时区、日期边界、
   默认参数、排序、缺失值、无权限时行为及 pandas/字典形状都需要对照。
3. **历史证券与成分**：区分当前名单、历史成分、生效日期及退市证券，避免幸存者偏差。
   PTrade 自身 `get_stock_blocks` 文档说明返回当前板块；`get_index_stocks` 则支持日期。
4. **不得伪造字段**：缺队列或交易编号时不能用普通成交反推成真实 L2；
   未知财务字段不能统一填零；涨跌停价不能无条件用昨收乘固定百分比。

### 已观察证券资料与指数成分的版本

DuckDB 的 `metadata_versions` 保留证券资料和指定日期指数成分的观察版本。
通过 `DuckDBWriter` 更新资料或成分时，旧值和新值均留存；相同内容不重复记录，
回退到较早内容会形成新的观察记录。已有数据库首次打开时仅按当前时间留存现有值，
不把上市日或成分行日期当成首次观察时间。直接绕过 writer 的 SQL 更新不保证逐次留存。

`writer.metadata_as_of(kind, record_key, observed_at)` 可读取指定观察时点已留存的版本。
`kind` 为 `stock_metadata` 或 `index_constituents`，键分别为证券代码和
`<指数代码>:<原始成分行日期>`；`observed_at` 必须带时区。早于首次观察时返回 `None`，
不使用后来快照补造过去的证券池。完整导出包含 `metadata/metadata_versions.parquet`。

版本留存不能恢复尚未取得的历史退市名单或官方成分生效档案。只读覆盖报告中的
`historical_metadata` 显示全部本地版本的观察时间范围，`complete_universe_verified` 仍为 `false`。
CN 完整包的 `manifest.json` 同样保留财报历史时点与证券池尚未完整验收的标记。

## 建议实施顺序

1. 已完成可直接确认的财务字段映射；继续核验剩余字段的表口径、单位与历史公告可见性，保留现有批量季度下载路径。
2. 已完成基础快照与五档子集适配；继续补充缺失字段的可信来源。
3. 已修复板块下载和解码；后续对齐 XBHS 分类，并版本化存储证券/行业/成分数据。
4. 已接入历史分笔与分时曲线；继续验证历史保留范围、分钟单位与频率语义，保持与 L2 的能力边界。
5. 已接入官方 PCF 与部分真实历史日期；优先核查连续历史覆盖和缺口，再补金融行业报表及有授权的 L2 源。
6. 用目标 PTrade 版本的真实样本做逐接口、逐字段差异测试；单纯的字段数量不能作为一比一验收标准。

## ETF日线历史覆盖

默认股票数据与ETF扩展分开交付，普通ETF价格回测不要求PCF。默认Desk包排除ETF；需要ETF时使用独立K线扩展入口。旧的明确指定ETF核验仍可通过Mootdx分页补充，必要时依次尝试腾讯证券、东方财富未复权日线。具体操作见[网页指南](WEB_DATA_ADMIN.md#etf-选择与回测)。

当前目录不等于历史证券池；有记录和源包日期全部入库也不能证明上市以来无缺口。未上市、募集失败和非独立交易份额按真实生命周期或交易代码处理，不生成上市前价格。沪市目录来自官方分页，深市当前发现依赖通达信目录，完整历史退市名单仍需核验。

本地 `data/ETF_HISTORY_CATALOGUE.csv` 是逐代码覆盖快照，可查看来源、实际日期范围、生命周期、交易代码和核验依据；它不是下载任务历史。数量随更新变化。2026-11-22的一次核验和修正记录见[历史核验报告](archive/reports/ETF_HISTORY_20261122.md)。

## 通达信获取示例

以下接口通过 `SmartRouter` 按需读取，不依赖账户登录。核验日期：2026-11-20。
本页区分 PTrade 的已确认字段子集与通达信原始数据接口，能力边界见本页的接口对照表。

## 快照与五档

```python
from simtradedata.router import SmartRouter

with SmartRouter() as router:
    snapshots = router.get_snapshot(["600519.SS", "000001.SZ", "510300.SS"])
    book = router.get_gear_price("510300.SS")
    books = router.get_gear_price(["600519.SS", "510300.SS"])
```

`get_snapshot` 对字符串和列表都返回按证券代码索引的字典。
`get_gear_price` 对字符串返回单证券的 `bid_grp` / `offer_grp`，对列表返回按证券索引的字典。
两次调用会分别请求实时数据，不保证快照与随后获取的五档来自同一时刻。

| 快照字段 | 来源与单位 |
| --- | --- |
| `last_px`、`preclose_px`、`open_px`、`high_px`、`low_px` | 源报价，元 |
| `business_balance` | 源成交额，元 |
| `business_amount`、`business_amount_in`、`business_amount_out` | 源总量、内盘、外盘，由手 × 100 换算为股/份 |
| `bid_grp`、`offer_grp` | 1–5 档；每档为 `[价格, 股/份数量, 0]`，快照第一档另附空队列 `{}` |
| `px_change_rate` | `(最新价 / 昨收 - 1) × 100`，百分数；昨收大于零时提供 |
| `wavg_px` | 成交额 / 股或份成交量，元；成交量大于零时提供 |

以上单位适用于已核验的沪深股票和 ETF，不作为债券、期货等品种的单位承诺。
原始 `get_realtime_quotes` 保留源数量单位（手），不能把它的 `volume` 与适配快照的股/份数量混用。
证券匹配使用返回的市场和代码，支持漏返、乱序和沪深同代码；每批最多请求 80 个证券。

未提供的字段包括交易状态、涨跌停价、带日期的交易所时间戳、动态市盈率、
完整盘口委买委卖总量及成交笔数等。缺字段不填零；无 L2 委托笔数依照 PTrade 文档为零，队列为空。
零价格的空档保留。没有返回记录时快照为空字典，单证券档位为两个空档位字典；
连接异常仍沿用路由的 `DataSourceError`，调用方应自行处理，不能把通信失败视为合法空行情。

## 当前板块、F10 与历史数据

```python
from simtradedata.router import SmartRouter

with SmartRouter() as router:
    blocks = router.get_blocks("block_zs.dat")
    blocks.to_parquet("tdx-index-blocks.parquet", index=False)

    catalog = router.get_f10_catalog("600000.SS")
    text = router.get_f10_detail("600000.SS", "最新提示")

    trades = router.get_history_transactions("600000.SS", "2026-11-20", start=0, offset=20)
    curve = router.get_history_minutes("600000.SS", "2026-11-20")
    trades.to_parquet("tdx-trades.parquet", index=False)
    curve.to_parquet("tdx-intraday-curve.parquet", index=False)
```

| 数据 | 返回与限制 |
| --- | --- |
| 板块 | DataFrame：`blockname/block_type/code_index/code`；支持 `block.dat`、`block_zs.dat`、`block_fg.dat` |
| F10 目录 | DataFrame；使用实际目录名称获取正文 |
| F10 正文 | 原始字符串，无正文时为 `None`；未自动结构化为财务报表 |
| 历史分笔 | DataFrame：`time/price/vol/buyorsell`；保留通达信原始数量与方向值，分页 `start` 为记录偏移 |
| 历史分时曲线 | DataFrame：`price/vol`；保留源顺序和原始数量，不补造时间戳或分钟 OHLC |

板块下载按服务器实际返回长度推进偏移，避免 SDK 固定步长造成重叠；
解析验证文件长度、记录数、每条六位数字代码和每块最多 400 个代码，异常时拒绝返回。
实测 `block.dat` 为 16,862 条，`block_zs.dat` 为 11,554 条，`block_fg.dat` 为 20,548 条，
全部代码格式有效，同文件同板块内无重复成员。这不证明其与交易所官方成分一致。
板块名称与 `block_type` 为通达信分类，不是 PTrade XBHS 分类；原始文件缺逐成员市场标识，
不要单靠数字代码将所有成员盲目转换成 PTrade 后缀，也不要将当前成员用于任意历史日期。

历史分笔只有 `HH:MM`，方向含通达信值 5；不提供毫秒、成交编号和委托关联编号。
历史分时曲线实测为 240 条。两者都未承诺多年历史覆盖，不替代 PTrade L2 接口或分钟 K 线。
保存样本时应同时记录请求日期、获取时间和板块文件名，便于追溯。

## 自动健康检查

```bash
uv run python -m scripts.check_mootdx_interfaces \
  --interfaces snapshot blocks f10 history_transactions history_minutes \
  --timeout 90 --json-output logs/validation/tdx-extra-data.json
```

这些接口已纳入默认检查列表，每项使用独立进程和超时，单项失败不会隐藏其他结果。
检查验证快照价格及五档、板块代码与重复成员、F10 正文、历史价格和数量。
历史接口请求最近应完成交易日；源返回没有完整交易日期，因此该检查不能证明返回内容的实际日期或历史完整性。
这些检查不会修改生产数据库，也不会自动归档实时行情。

## 按配套应用需求选择新增来源

本项目面向SimTradeLab / SimTradeDesk的共享历史数据包，不以接口数量作为覆盖完整性的指标。

| 来源 | 当前状态 | 边界 |
| --- | --- | --- |
| 通达信官方 `g4day/YYYYMMDD.zip` | 已接入近期增量更新与独立健康探针 | `.cod/.md1`按市场校验，股票及沪深ETF样本对照价格、成交量、金额；不是全历史包替代品，旧日期和未发布日期可能404 |
| 新浪美股历史日线 | 已调研，未自动混入现有美股管道 | AAPL 1984-09-07实测新浪价26.50、Yahoo价约0.118304，拆股口径不同；历史成交量和金额也需校准，不直接当作同口径备源 |
| SEC EDGAR公司财务 | 候选 | 接入必须完整保留期间、单位、披露日和修订，不能照搬只截最近20条的示例或把当前修订值当作历史时点已知值 |
| Yahoo Chart直连 | 候选访问方式 | 与现有yfinance共用Yahoo上游，不计作独立抗故障来源 |

美股继续使用现有价格口径。新下载不再以OHLC均价乘成交量填造 `money`；缺失值在导出中保持NULL。历史估算值没有来源证明，不自动批量覆盖，也不宣称真实成交额已完整。

## 可转债基础资料（2026-12-31新增）

已接入东方财富 `RPT_BOND_CB_LIST` 沪深来源目录，实测完整分页取得1,067条记录。来源包含已退市、待上市及历史分离式债券；这是来源目录覆盖，不能等同于券商当前可交易名单或历史回测证券池。其他市场记录未混入沪深目录。

字段依据PTrade API文档仓库的`ptradeAPI/docs/original/Ptrade东莞.md`原文中 `get_cb_info()` 的字段定义核对。这里只确认数据字段子集，没有PTrade平台实测，不承诺不同券商的完整调用兼容。

| 确认字段 | 来源 | 口径 |
| --- | --- | --- |
| `bond_code/bond_name` | `SECUCODE/SECURITY_NAME_ABBR` | 来源市场校验后转换为`.SS/.SZ` |
| `stock_code/stock_name` | `CONVERT_STOCK_CODE/SECURITY_SHORT_NAME` | 正股市场独立识别，不沿用债券市场 |
| `list_date` | `LISTING_DATE` | YYYYMMDD；待上市或未知时保持空 |
| `convert_date/maturity_date` | `TRANSFER_START_DATE/EXPIRE_DATE` | 转股起始日、到期日，YYYYMMDD |
| `convert_price` | 行情附加字段`TRANSFER_PRICE` | 当前转股价，元；不使用`INITIAL_TRANSFER_PRICE`替代 |
| `convert_value` | 行情附加字段`TRANSFER_VALUE` | 来源转股价值，元，不用不同时间的正股价格重算 |
| `premium_rate` | 行情附加字段`TRANSFER_PREMIUM_RATIO` | 来源溢价率百分数，可为负 |

`get_cb_info`按观察日筛除来源已知的待上市、已退市及已到期记录，不按是否有报价剔除停牌或缺报价证券；完整来源记录仍由`get_convertible_bonds`保留。该筛选不确认券商交易权限。`convert_rate` 缺少确认口径，未推算。缺失报价或日期保持NULL。行情附加字段分批获取，不能视为同一交易所时刻的原子快照，也没有补造行情时间戳。

```python
from simtradedata.router import SmartRouter

with SmartRouter() as router:
    info = router.get_cb_info()  # 按来源已知生命周期筛选的当前字段子集
    catalogue = router.get_convertible_bonds()  # 含生命周期、观察时间和原始记录
```

每次下载按实际UTC观察时间保留一个完整快照，不把上市日或转股日当成首次获知时间。快照保存到DuckDB的`convertible_bonds`，完整CN导出包含`metadata/convertible_bonds.parquet`；历史观察版本均保留，当前快照应按最大`observed_at`选取。原始记录、请求参数和SHA256同时保存。观察版本不能恢复首次采集之前的历史转股价。

```bash
uv run python scripts/download_convertible_bonds.py
# 使用独立数据库
uv run python scripts/download_convertible_bonds.py --db-path /path/to/cn.duckdb
```

分页必须满足来源声明的总页数及总记录数；重复证券、分页漂移、字段或哈希不符时验收失败。接口失败或目录为空时保留旧快照，不把部分返回当作完整名单。该独立命令不下载债券历史行情，不自动更改股票池，也不提供账户申购、可交易状态或券商库存数据。
