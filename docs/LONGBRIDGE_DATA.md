# Longbridge 数据下载

Longbridge 提供港美股行情，用户自行开通 OpenAPI 并填写自己的凭据下载。
数据用于本地研究和回测；GitHub 不提供此来源的数据包下载。

当前更新仅下载日线，正常写入中央数据库并记录来源。
分钟数据暂不下载；以后手动取得也不进入 GitHub 发布包。

## 用户配置

管理页面“设置：数据目录与 API 凭据”提供中央数据目录、App Key、App Secret 和 Access Token 输入框。
凭据来源：https://open.longbridge.com/dashboard 。使用应用凭据中的 Access Token，不是 OAuth Token。
保存后输入框清空，后端仅返回是否配置，不返回已保存的值。留空保留已有凭据。
配置写入系统用户配置目录 `SimTradeData/settings.json`，不写入项目目录。
可使用 `SIMTRADE_CONFIG_FILE` 指定仓库外的配置文件位置。

数据目录由用户选择：命令行 `--data-dir` 优先于环境变量 `SIMTRADE_DATABASE_DIR`，
再使用保存的数据目录，最后默认项目 `data/`。改变目录后重启管理台。
已有部署变量 `SIMTRADE_DATA_DIR` 保留仓库目录含义，数据库使用其 `data/` 子目录；此部署变量优先于保存的目录。
WSL 中央库应在 WSL 启动管理台，或使用当前服务可访问的共享目录；访问拒绝不代表库不存在。
个人机器的绝对路径及环境笔记保存在仓库外，不写死到通用代码或文档。

命令行也支持 `LONGBRIDGE_APP_KEY`、`LONGBRIDGE_APP_SECRET`、`LONGBRIDGE_ACCESS_TOKEN`，
或本机凭据文件 `--credentials-file`。文件可为包含 `app_key/app_secret/access_token` 的 JSON，
也可逐行使用 `字段=值` / `字段: 值`。不要将凭据文件放入项目。

## 查询样本

在自己的 Python 环境安装官方 `longbridge` SDK。本次验证了 SDK 5.7.0 的调用签名。
下载缓存保存在仓库之外，代码和用户下载的数据分开保存。

```bash
python -m scripts.inspect_longbridge --output /path/to/local-cache/us-sample --database /path/to/central-data/us.duckdb
python -m scripts.inspect_longbridge --output /path/to/local-cache/hk-sample --symbols 700.HK
```

默认日线样本为 AAPL.US、NVDA.US、SPY.US，2026 年 11 月。最多五个证券，日线窗口最多 32 天，
一分钟窗口仅一天；这是小范围核查入口，不是全市场下载器。已有目录应复用文件，不重复下载。
只查询常规交易时段，不混入盘前、盘后或夜盘；分钟时间戳保留 UTC，交易日期按市场时区解释。
US 证券保留 `.US` 后缀，与现有中央 US 库一致。缺失成交额不估算，中央库 NULL 单独统计。
结构校验通过不代表完整历史或独立来源一致；差异不自动覆盖中央库。

已下载且校验通过的日线可写入已有中央库：

```bash
python -m simtradedata.daily_import --database /path/to/central-data/us.duckdb --parquet /path/to/local-cache/us-sample/AAPL.US.parquet --source longbridge --market us
```

## 首轮真实验证（2026-12-17）

AAPL.US、NVDA.US、SPY.US 各取得 20 条日线；腾讯 700.HK 取得 21 条日线；
AAPL.US 的 2026-11-30 取得 390 条一分钟 K 线，全部通过结构校验。
与已有 US 中央库比较：AAPL.US 和 NVDA.US 各匹配 20 条，收盘价全部一致，
部分开高低及成交量有差异；中央库这 40 条成交额均为 NULL，不能据此验证来源成交额。
中央库未找到 SPY.US，其 20 条样本不作为“已对照通过”。未自动覆盖或补写中央库。
实际账号权限、历史额度及可查询范围应逐账号核查，不根据样本推断完整多年历史。

官方历史接口：https://open.longbridge.com/docs/api/list_history_candlesticks.md 。
官方价格页：https://open.longbridge.com/pricing 。
完整下载与 GitHub 来源筛选见[本地下载与 GitHub 数据包](DATA_DOWNLOAD.md)。
