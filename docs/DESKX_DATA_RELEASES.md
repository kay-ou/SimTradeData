# DeskX 五地区数据发布

已发布以下完整现有历史快照；日期表示实际行情截止日。

| 语言 | 市场 | 股票数 | 截止日期 | 下载 |
| --- | --- | ---: | --- | --- |
| 简体中文 | CN | 5,570 | 2026-12-25 | [CN包](https://github.com/kay-ou/SimTradeData/releases/download/data-cn-2026-12-25/data-cn-2026-12-25.tar.gz) |
| English | US | 6,380 | 2026-12-16 | [US包](https://github.com/kay-ou/SimTradeData/releases/download/data-us-2026-12-16/data-us-2026-12-16.tar.gz) |
| Deutsch | DE | 2,364 | 2026-12-17 | [DE包](https://github.com/kay-ou/SimTradeData/releases/download/data-de-2026-12-17/data-de-2026-12-17.tar.gz) |
| 繁体中文台湾 | TW | 1,991 | 2026-12-16 | [TW包](https://github.com/kay-ou/SimTradeData/releases/download/data-tw-2026-12-16/data-tw-2026-12-16.tar.gz) |
| 繁体中文香港 | HK | 2,445 | 2026-12-17 | [HK包](https://github.com/kay-ou/SimTradeData/releases/download/data-hk-2026-12-17/data-hk-2026-12-17.tar.gz) |

每个发布同时提供同名JSON和SHA256。CN包约1.35GB，保留股票财务、估值、除权及元数据；海外包在股票行情和市场元数据之外，增加了已核验的部分财务、估值和除权息，详见[补充数据说明](OVERSEAS_SUPPLEMENTS.md)。US更新包约442MB。

[独立扩展发布](https://github.com/kay-ou/SimTradeData/releases/tag/extensions-2026-12-31)提供159919.SZ、510300.SS、SPY.US、QQQ.US、VWCE.DE、0050.TW、2800.HK和BTC-USD、ETH-USD各自的归档、清单及SHA256。[扩展下载索引](https://github.com/kay-ou/SimTradeData/releases/download/extensions-2026-12-31/extension-releases.json)提供逐标的下载地址。其他ETF仍可使用按需下载CLI获取，不意味着全ETF市场已发布。

DeskX首次使用的语言与市场对应：简体中文→CN，English→US，Deutsch→DE，繁体中文台湾→TW，繁体中文香港→HK。语言只决定默认市场，不改变行情列名或翻译证券代码。

五地区包是明确请求的独立市场下载，不改变默认网页股票包仅提供CN的边界。包采用现有DeskX/API协议：GitHub标签`data-<market>-<实际截止日期>`，资产同名`.tar.gz`、`.json`及`.sha256`，包内顶层为`cn/`、`us/`、`de/`、`tw/`或`hk/`。`manifest.json`使用`simtrade-data-market-v1`、`mode=full`及真实数据日期；股票文件、股票元数据和交易日期文件为必需项，CN还提供指数成分文件，HK每只股票必须有官方正整数`board_lot`。

构建入口：

```bash
uv run python scripts/build_deskx_releases.py \
  --data-root data --output-root data/deskx-releases \
  --catalogues /path/to/verified-catalogues \
  --hkex-securities /path/to/ListOfSecurities.xlsx
```

海外目录文件为`<market>/catalogue.json`，提供带`kind=EQUITY`或`ETF`的证券目录及观察时间。台湾上市与上柜公司资料可由TWSE公开目录补充；港股每手股数使用[港交所公开清单](https://www.hkex.com.hk/eng/services/trading/securities/securitieslists/ListOfSecurities.xlsx)。现有股票全部历史按证券类型、OHLCV质量和公开来源许可筛选，原数据库保留；无类型依据、行情异常或缺少官方港股每手股数的证券不进入包。受限来源不公开发布，ETF不混入股票包。

CN保留现有股票配套数据；海外包仍标记`data_category=extension`，声明`get_price`、`get_history`，并按各市场实际覆盖增加`get_stock_exrights`和`get_fundamentals`。清单中`coverage_by_dataset`列出可用证券、行数与逐字段覆盖；未覆盖数据不能视为零。当前目录与每手股数不证明历史证券池、历史交易单位或财务公布时点；包中保留未核验状态，不将可下载或格式有效视为完整PTrade兼容。海外交易日期文件是已保存行情的日期集合，不填造交易日或停牌记录。

ETF及BTC/ETH使用独立扩展资产，每只标的有自己的K线、清单及哈希，解压到`extensions/etf/<symbol>/1d/`或`extensions/crypto/<pair>/1d/`。BTC/ETH免费来源使用Yahoo的`BTC-USD`、`ETH-USD`参考行情；成交量保持来源值并标注语义未核验，不冒充某交易所的基础币成交量。日线截止到上一UTC日。

```bash
uv run python scripts/download_extension.py --symbol 159919.SZ --start-date 2010-01-01
uv run python scripts/download_extension.py --market crypto --symbol BTC-USD --start-date 2009-01-01
uv run python scripts/download_extension.py --market crypto --symbol ETH-USD --start-date 2009-01-01
```

五地区市场包可被现有DeskX市场下载器识别。独立ETF/虚拟币包提供直接下载地址与`simtrade-extension-catalog-v1`索引；现有DeskX尚无扩展下载按钮，也尚未执行清单中的接口白名单。扩展包应保持独立，不能通过替换CN股票目录绕过能力限制。
