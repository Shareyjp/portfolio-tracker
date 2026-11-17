# Portfolio Tracker — ETF 组合跟踪

**做好人，买好股；低估买入红利 ETF，拿着不烧心。**

用公开行情跟踪 A 股 ETF 与场外基金，在终端或网页查看价格、持仓、盈亏和均线，记录收盘，补齐漏跑的历史行情。支持 macOS / Linux，使用 Python 3.12+。

支持确认交易/分红/出入金账本、CSV 导入对账、含现金流收益统计，以及注明来源的指数估值和成分重合参考。网页功能重构暂不包含在这次更新中。

这句话是项目的长期投资理念。均线只提供价格观察参考，不能单独判断低估；红利 ETF 同样可能回撤。

## 开始使用

```bash
git clone https://github.com/Shareyjp/portfolio-tracker.git
cd portfolio-tracker
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp portfolio.example.json portfolio.json
```

编辑 `portfolio.json` 中的现金、份额与单位成本。示例持仓均为零，定投默认关闭；0 份标的可作为观察项。

```bash
# 看一次行情；省略 --once 可持续刷新
python pt.py watch --config portfolio.json --once

# 网页面板
python -m pip install -r requirements-dashboard.txt
streamlit run streamlit_app.py --server.address 127.0.0.1
```

macOS 可双击 `pt.command` 打开菜单，或使用 `quote_once.command`、`run_dashboard.command`、`log_close.command`。Linux 可运行对应的 `bash *.sh`。入口会复用可用的 `.venv`，缺失时创建，失效时先备份再重建。可用 `PROJECT_PYTHON=/path/to/python3` 指定 Python。

首次预览行情和网页可使用示例配置；正式收盘记录需要先建立自己的配置。公开行情接口可能变更或限频，建议刷新间隔 5 秒以上。

## 价格与均线

- 普通场内标的在终端显示 MA5 / MA10 / MA30。
- `SH512890`、`SZ159263`、`SH515180`、`SH561580` 默认单独显示 **MA60−3% / MA60 / MA60+5%**，零份额观察项也显示；每项可用 `reference: true/false` 配置参考组。
- MA60 使用前复权日 K 的最近 60 个完整交易日；15:05 前排除当日未完成 K 线，并显示实际截止日期。
- 少于 60 个有效交易日或数据源失败时留空，不用短期均线替代。终端与网页共用计算逻辑。
- 场外基金区分盘中估值 `Off(est)`、确认净值 `Off(nav)` 与混合来源 `Off(mix)`；QDII 净值可能延后发布。
- 实际持仓缺少有效价格时，总资产和权重显示未知；已知部分单独说明，不把缺失持仓算作零。报价时间与界面刷新时间分别保留。

均线三档不会触发买卖。持仓当日估算与账面浮盈亏也不等于包含历史卖出、分红和出入金的累计投资收益。

## 收盘与漏跑补录

当日收盘后运行：

```bash
python pt.py close --config portfolio.json
```

收盘按当前场外估值暂记 `daily_add` / `weekly_add`，并备份账户；确认净值发布后，后续运行收盘或终端看盘会按对应日期的净值校正份额和成本，保留校正历史。确认净值尚未发布时继续保留待校正状态，旧版累计份额不反推。它按计划金额模拟投入，不代表平台实际成交；使用真实账本的账户跳过估值暂记，应按实际成交录入。可用旧参数 `--no-apply-off-add` 临时跳过新的定投暂记；看盘只校正已有记录，不产生新定投。

15:05 后，须由指数历史日 K 确认当日交易已完成，且持仓行情时间属于当日收盘，才写正式记录；无法核实时不按工作日猜测。旧 `--allow-open` 不能绕过这些检查。`--force` 追加同日修订、保留旧版。报价入口会提示最近应完成交易日的快照是否完整。

漏跑并跨日后，运行历史补录：

```bash
python backfill_market.py --dry-run
python backfill_market.py
# 默认扫描最早记录之后的所有日期，包括中间漏跑日
# 可用 --start YYYY-MM-DD --end YYYY-MM-DD 限定范围
# 用历史快照中已经记录的份额修订延迟公布的确认净值
python backfill_market.py --repair-account-nav --dry-run
python backfill_market.py --repair-account-nav
```

补录根据指数历史日 K 识别交易日，只补不复权收盘行情及确认净值；漏日的历史份额、现金和盈亏保持未知，不补记定投。需要至少一条已有记录确定账户与扫描范围。场内行情不完整时停止写入，场外未发布净值标记为待补，下次运行会重查。修订追加新版本、保留原行，写入前备份，重复运行防重。

历史市场补录保留 MA5 / MA10 / MA30 的原始口径，不将其改名冒充前复权 MA60；实时面板会重新计算上述四只标的的 MA60。

```bash
python pt.py daily --tail 5
python record_tools.py report
```

生成的 `reports/overview.md`、`reports/daily.csv` 与 `reports/audit.json` 分别提供账户总览、日汇总和记录检查。没有历史记录时，总览显示“无”，不生成虚构行情。

## 真实账本与估值参考

`python pt.py ledger --help` 提供期初、买卖、现金分红、红利再投、出入金、费用、撤销、CSV 导入导出、对账、定投计划和收益报告。写入默认预览，确认后加 `--apply`。流水与余额在同一账户文件中原子保存，重复导入防重。详见 [真实流水与收益口径](docs/LEDGER.md)，其中包含可在临时账户运行的完整离线示例。

`python pt.py valuation --help` 提供 PE/PB/指数股息率及其历史分位、ETF 同日收盘溢折价、同一时点价差、已披露成分重合和行业分布。基本面和成分目前通过有来源的 CSV 导入；在线抓取仅提供可用的交易行情，缺失数据保持未知。详见 [估值数据格式与计算口径](docs/VALUATION.md)。

## 数据文件与升级

| 文件 | 用途 |
|---|---|
| `portfolio.json` | 自己的现金、持仓、成本、待确认计划及 `_ledger` 真实流水 |
| `data/daily.jsonl` | 收盘原始记录及修订版本 |
| `data/snapshots.csv` | 看盘时保存的采样 |
| `backups/` | 修改前备份，供核对与恢复 |
| `reports/` | 可重新生成的报告 |
| `data/valuation.jsonl`、`data/holdings.jsonl` | 注明来源的估值及成分修订记录 |

这些个人数据默认由 `.gitignore` 排除。可在本地另外维护 `journal/` 与 `TRADING_PLAN.md`，同样不会进入代码提交。

配置可增加 `account_id`（默认 default）。非默认账户的默认数据路径为配置目录下 `data/accounts/<account_id>/`，离线报告为 `reports/<account_id>/`。例如 `python pt.py daily --config portfolio.work.json` 会选择该账户日志；显式指定的路径按当前工作目录解析，混用账户日志会被拒绝。新编号不会自动搬迁旧历史，已有账户改编号前须独立备份和核对。

旧版使用 `data/.pt_daily.dat`。**已有历史数据的用户应先完成迁移，再运行新版本收盘**：

```bash
python record_tools.py organize
python record_tools.py organize --apply
```

迁移保留全部原始版本、先备份，并将旧路径保留为兼容链接。两个文件已经存在且内容冲突时会停止，避免覆盖。详见 [记录口径](docs/RECORDS.md) 和 [升级与开发流程](docs/UPGRADING.md)。

## 其他入口

```bash
python pt.py brief --config portfolio.json --days 7
python pt.py low --all --days 60
python pt.py plot --log data/snapshots.csv --out charts
```

简报使用公开成分股、公告及新闻接口，结果受源站可用性影响。网页图表展示本次会话的采样，不当作完整历史净值。

## 开发与检查

```bash
python -m pip install -r requirements-dashboard.txt
python -m unittest discover -s tests -v
```

GitHub Actions 在 Linux / macOS 与不同 Python 版本上执行检查。测试使用临时目录及模拟行情，不接触真实账户。更新内容见 [CHANGELOG](CHANGELOG.md)。

`requirements*.txt` 自动使用 `constraints.txt` 中已验证的直接依赖版本；这是直接依赖约束，不是全部传递依赖的完整锁文件。升级时一起修改约束并运行测试和 `python -m pip check`。

遇到证书错误时，先检查 Python 的证书安装；macOS 启动入口会在系统证书存在时使用它。网络代理不可用、DNS 失败或接口限流应分别排查，不要关闭 HTTPS 证书校验。

macOS 手动安装依赖时若出现 `CERTIFICATE_VERIFY_FAILED`，可在系统证书文件存在的情况下指定它：

```bash
python -m pip install --cert /etc/ssl/cert.pem -r requirements-dashboard.txt
```
