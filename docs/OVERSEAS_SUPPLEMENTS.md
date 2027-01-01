# 海外补充数据

2026-12-31补充现有US、DE、TW、HK股票包，股票数量、行情日期和ETF独立下载边界不变。

| 市场 | 财务股票数／行数 | 每日估值股票数／行数 | 除权息股票数／行数 |
| --- | ---: | ---: | ---: |
| US | 3,633／166,639 | 2,182／4,914,969 | 2,818／93,681 |
| DE | 537／6,098 | 0／0 | 1／12 |
| TW | 1,805／1,866 | 1,087／2,676,080 | 415／3,592 |
| HK | 19／183 | 0／0 | 1／12 |

美国财务由SEC companyfacts缓存及其SHA256来源凭据重建，保留首次披露数据；报告在申报日之后才可用。利润与营收按单季度，资产负债表按报告期末，金额为USD。估值仅用于普通股类别、股数和行情拆股口径能够核验的证券；缺少依据时保留财务、不给估值。上游最新完整性未认证。

本轮增加跨市场同一发行人的SEC年度财务：德国SAP、德意志银行、BioNTech、费森尤斯医疗、QIAGEN、Linde；台湾台积电、联电、中华电信、日月光、南茂；香港阿里巴巴、京东、百度、网易、携程、蔚来、小鹏、理想汽车、百胜中国。核对CIK和发行人名称，只使用缓存中最早出现的年度申报金额，申报日之后才可用，不保证缓存包含最初版本的全部事实。`financial_period_basis=annual_income; balance_at_report_end`，不能按季度金额解释。`financial_currency_by_symbol`记录EUR、TWD、CNY或USD；财报币种可能不同于交易币种，不借用ADR股数或比例计算估值。

台湾本轮修订保存了2,909个TWSE日期响应，尚有0个原行情日期未得到成功来源响应；标准估值文件覆盖1,087只股票、2,676,080条记录。每只股票的首末日期及行数列在清单date_coverage中，时间跨度不代表连续覆盖。交易所计算说明确认PE使用已披露近四季EPS、PB使用最近一季净值，且不作回溯计算。资料在当日收盘后可用；缺失值不补零、不向前填充。TPEx连续历史入口仍未取得有效响应，政府提供的2026-11-30上柜快照保留在研究目录。

Yahoo历史现金股利、拆股事件与现有行情校验单位，恢复历史每股现金股利口径；来源不证明配股数据。台湾使用TWSE官方TWT49U按年度查询2015年至行情截止日，只纳入能够核验现金除息且无已知混合／股数变更事件的证券，不把“权值＋息值”作为所有事件的现金股利，不编造送股比例。来源凭据与未解决记录随包保存在`metadata/supplement_evidence.json`。

Yahoo返回429限流，同花顺港股分红返回403；DE/HK除权息因此仅有SAP.DE与0700.HK各一只通过核验。此覆盖不表示全市场完整，也不表示完整PTrade兼容。清单中的接口白名单和逐字段证券范围需要DeskX运行时执行，目前扩展导入及白名单执行尚未完成。

研究数据独立下载：[research-overseas-2026-12-31.tar.gz](https://github.com/kay-ou/SimTradeData/releases/download/extensions-2026-12-31/research-overseas-2026-12-31.tar.gz)，[研究下载索引](https://github.com/kay-ou/SimTradeData/releases/download/extensions-2026-12-31/research-releases.json)。保留东方财富港股72,045条财务指标、2,830只证券、报告日期2014-01-31至2026-11-30；台湾上市与上柜MOPS财务模板、月营收、证券参考和历史估值；SAP.DE、0700.HK年报样本。本轮另增715,911条港股核心财务项目金额：资产负债267,114条／3,073只，营收利润229,862条／3,064只，经营、投资、融资现金流218,935条／3,248只；报告日期2014-01-31至2026-11-30。行数按“证券＋报告期＋类型＋项目”计算，不是财报份数；只包含列明的核心项目，不代表完整三表。

研究财务的原始披露日期未核验，港股`CURRENCY`可能是报价币种而非财报币种，台湾出表日期是生成日期；这些数据的API白名单为空，不能注入历史回测财务。研究包保存原始文件、来源清单及哈希，分页总数、条数及重复键检查通过。部分刷新失败记录与成功保留样本同时存在。德国ESEF公开归档API本轮返回错误／超时，未计入成功覆盖。

本次替换同日期标签下的归档、JSON和SHA256，已安装用户需要手动重新下载完整包，不能依赖日期变化触发更新。CN、ETF与BTC/ETH归档不重新构建。

本地更新归档、发布清单和验证记录位于`data/deskx-releases-enriched/`；`data/deskx-releases/`保留更新前的归档与凭据，供重建和回滚参考。

采集与离线重建：

```bash
uv run python scripts/supplement_overseas.py --markets us,de,tw,hk --workers 6
uv run python scripts/supplement_overseas.py --markets de,tw,hk --offline
uv run python scripts/supplement_overseas.py --markets tw --tw-official
uv run python scripts/supplement_overseas.py --markets tw --tw-valuation --workers 1 --max-new-dates 20
uv run python scripts/supplement_overseas.py --markets tw --tw-valuation --workers 1 --offline
uv run python scripts/supplement_overseas.py --tw-government-balances
uv run python scripts/supplement_overseas.py --markets de,tw,hk --sec-international
uv run python scripts/audit_cross_market_financials.py
uv run python scripts/supplement_overseas.py --markets de,hk --cross-market-financials
uv run python scripts/supplement_overseas.py --hk-statements
uv run python scripts/supplement_overseas.py --research-only
uv run python scripts/supplement_overseas.py --hk-research
```

限流后应等待来源恢复再重试，不绕过访问限制。`enrich_market_release`将`data/overseas-supplements/<market>`中已核验且属于原股票证券池的文件加入现有归档；`package_directory`将研究目录单独封装为`research/`。


本轮台湾修订：资产负债字段覆盖1,805只股票，其中政府2026Q3资产快照保守地从2026-12-02起可用，原财报首次公告时间未核验；SEC年度收入资料覆盖台积电、联电、中华电信、日月光和南茂。财务行数不表示完整历史三表。政府字段模式明确金额为TWD，千元倍数以权益／普通股数与公布的每股参考净值交叉核验，总权益回退仅用于单位校验；股数只用于校验单位，不作为历史股本数据。权益字段口径为归属于母公司。

新版市场包附带research/目录，包含上市及上柜MOPS模板、月营收、证券参考和政府估值镜像；该目录的策略接口白名单为空。已有下载标签和实际行情日期保持不变，package_revision表示新修订时间；现有用户需要手动重新下载完整TW包。新本地归档和核验记录位于data/deskx-releases-next/。


2027-01-01逐项补充：德国加入通过法定发行人、CIK和SEC缓存核验的同一发行人财务，并加入巴斯夫与宝马官方报表。部分德国挂牌证券的财报币种为USD或CAD，不能按EUR解释。港股新增涂鸦、陆金所、再鼎医药、汇丰、宏利、哔哩哔哩及万国数据；台湾新增南茂年度财报，以及证券期货和跨行业政府资产负债快照。金额保持原币种，未知字段保持空值。

台湾总权益只在归母权益缺失时用于单位校验，不能替代归母权益字段；不把当前普通股数作为历史股数。保险行业政府模式未明确财报币种，保留研究数据。较早BASF报告和西门子观测因原始发布时间未建立，也保留研究数据。

市场包仍为extension，清单按证券和字段声明覆盖。实际行情截止日保持原值，新修订号和SHA256已写入包及索引，已有安装需要重新下载。当前客户端包格式验证、来源索引和研究文件哈希通过；DeskX运行时接口限制尚未完成。


2027-01-01本轮补充：德国新增阿迪达斯与德国电信官方2025年报（包含2024比较期），香港新增友邦2021–2025年度观测、长和与港交所2024–2025年度资料；台湾新增联发科2024–2025年度报表与鸿海2018–2025年度观测。鸿海2018–2020年未将含义未明确的CNIS映射为归母利润，未知字段仍为空。较早比较期只按实际来源发布日期之后可用，不回填成当年已披露资料。

本轮年度现金流覆盖德国533只、香港19只、台湾7只；经营／投资／融资现金流非空金额数分别为德国5,199／5,215／5,232、香港153／153／153、台湾61／61／61。SEC现金流仅补入披露日期与已有财务行相容的位置，保留原金额和可用日期。财务覆盖数量包括近期资产负债快照，不能解读为全市场完整历史三表。

实际价格截止日和发布标签保持原值，更新package_revision和SHA256，已安装用户需要重新下载完整市场包。全套回归及必要复测共核验1,644项后端测试，55项浏览器测试全部通过；Ruff、发行包构建、当前客户端包格式验证、来源和研究文件哈希通过。历史请求按请求截止日期确认已结束交易日，未确认的日历范围明确拒绝。海外数据仍为extension；DeskX运行时接口限制尚未完成。
