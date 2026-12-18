# 同花顺金融数据接入（首轮核查）

同花顺提供 A 股未复权日线和公司行动事件，可用于下载、核查和本地日线更新。
财务及 ETF 接入待实际样本确认后再扩展。

在管理页面“设置：数据目录与 API 凭据”中选择已有中央库目录并填写同花顺 API Key。
也可设置环境变量 `SIMTRADE_DATABASE_DIR` 和 `HITHINK_FINANCE_API_KEY`。
数据目录默认使用用户设置或项目 `data/`，不包含任何特定用户的 Home 路径。
先复用中央库和已有下载文件，不因当前工作副本缺库而另建数据库。
已验证日线正常写入中央库 `stocks`，并记录来源。GitHub 数据包不包含此来源，用户使用自己的 Key 下载。

## 获取 API Key 与费用

核查日期：2026-12-17。

1. 打开 https://fuyao.aicubes.cn/admin/，使用同花顺账号登录。
2. 点击“创建 API Key”，填写用途别名，例如 `simtradedata-research`。
3. 在页面设置中填写 Key，或设置用户环境变量 `HITHINK_FINANCE_API_KEY`；使用环境变量时重新打开终端。
   不要发送到对话、写入代码、命令历史或日志。

官方快速开始：https://fuyao.aicubes.cn/docs/quickstart/。
官网 https://fuyao.aicubes.cn/llms.txt 当前写明“不限制累计调用次数”，但仍会动态限流。
截至核查未找到明确的价格表或永久免费承诺；签发流程未列出支付步骤。
实际账号权限与是否收费以管理页为准。

## 下载与核查

```bash
python -m scripts.download_hithink --output /path/to/local-cache/hithink-inspection --database /path/to/central-data/cn.duckdb
```

默认下载约十年全市场未复权日线，以及复权事件。使用 `--incremental` 下载最近十个交易日日线。
每次使用新的输出目录；下载失败不发布未完成结果。
文件校验失败时保留原始数据、拒收原因及重复记录，命令返回非零；拒收文件不生成规范化数据。
API Key 只发送给签名接口，短期下载 URL 不保存。

已有官方 Parquet 文件可离线核查，不需要 Key：

```bash
python -m scripts.download_hithink --output /path/to/local-cache/hithink-offline --daily-file /path/daily.parquet --actions-file /path/actions.parquet --database /path/to/central-data/cn.duckdb
```

输出保留原始 Parquet、字段规范化后的 `daily.parquet` / `actions.parquet` 和 `report.json`。
校验通过后，将日线写入已有中央库：

```bash
python -m simtradedata.daily_import --database /path/to/central-data/cn.duckdb --parquet /path/to/local-cache/hithink-inspection/daily.parquet --source hithink --market cn
```

日线量为股、金额为元；日期按上海时区转换，`.SH` 转为项目的 `.SS`。
拒绝重复主键、缺失数值、异常 OHLC、非未复权日线和非零点日期。
校验通过仅表示文件内容符合已检查的契约，不证明交易日、证券池或十年历史完整。

默认比较 `600519.SS,000001.SZ,600000.SS`，可通过 `--symbols` 指定逗号分隔证券。
比较逐字段报告重叠记录差异、缺失本地记录及无源样本情况。价格容差 0.005 元、金额 1 元、量精确比较。
没有本地重叠记录不视为两源一致。复权事件本轮仅检查字段与单位，尚未与本地逐事件比较或计算复权系数。

后续扩展需核查代表性样本差异和公司行动口径。

## 2026-12-17 真实接入核查

已使用用户提供的 Key 成功下载近十个交易日日线和全市场复权事件。
日线共 55,783 条、5,581 个证券，日期为 2026-12-04 至 2026-12-17，结构校验通过。
全市场历史日线共 10,461,025 条、5,582 个证券，日期为 2016-12-19 至 2026-12-17，结构校验通过。
复权事件共 57,996 条，存在 3 条多余主键记录；涉及 000601.SZ、000812.SZ、603883.SH。
其中 000601.SZ 完全重复，另外两组同日事件内容不同，不能直接去重、相加或取最后一条。
复权事件被拒收，原始文件及全部 6 条重复组记录保存在独立核查目录。
Windows 工作副本没有 CN DuckDB；后续已找到 WSL 中央库并完成只读样本对照，未修改生产数据。
2026-01-01 至 2026-12-04 五只股票共 1,115 条重叠日线，OHLC 在 0.005 元容差内全部一致；
成交量有 7 条差异，成交额以 1 元容差比较有 1,100 条差异，需进一步核查精度和来源口径。
样本 ETF 510300.SS 在中央库存在 223 条日线，但本次 A 股全量包没有该证券，不以该包替代 ETF 来源。
复权事件还包含 32 条观察日期之后的事件，应区分预告事件与已发生事件，不能直接作为历史已知数据。
SDK、原始数据、核查结果及本机环境笔记保存在仓库外，不作为代码文件提交。

接口契约：https://github.com/Hithink-Tech-Org/Financial-API/blob/main/docs/api/market-dumps.md。
