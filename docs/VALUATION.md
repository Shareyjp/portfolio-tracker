# 指数估值、交易成本与成分参考

MA60 观察价格趋势；PE、PB、指数股息率观察基本面估值。两组数据独立保留，缺少基本面数据时显示未知。当前指数估值和成分通过注明来源的 CSV 导入；在线 fetch 仅获取 ETF 价格、成交额和可用的买卖报价。

## 选择参考标的

在场内配置中设置 `reference: true/false`，可加入或退出参考组，零份额观察项也参与。不填写时沿用 SH512890、SZ159263、SH515180、SH561580 四只默认标的。

`index_id` 必须按基金最新正式披露的跟踪指数填写，并与估值 CSV 的 entity_id 一致。程序不会从 ETF 名称猜指数。示例中的 DEMO_INDEX_A/B 仅为演示标识，不能用于真实分析。

## 导入与报告

```bash
python pt.py valuation --config portfolio.json import your-valuations.csv
python pt.py valuation --config portfolio.json import your-valuations.csv --apply
python pt.py valuation --config portfolio.json holdings-import your-holdings.csv --apply
python pt.py valuation --config portfolio.json fetch
python pt.py valuation --config portfolio.json fetch --apply
python pt.py valuation --config portfolio.json report --years 5 --min-samples 60 --out reports/valuation.json
```

导入和抓取默认预览，`--apply` 保存。可用 `--mapping` 映射 CSV 表头。默认文件为配置目录下的 data/valuation.jsonl 与 data/holdings.jsonl；命名账户位于 data/accounts/account_id/。显式 `--file`、`--holdings-file`、`--out` 相对当前工作目录。报告只使用 `--as-of` 截止日期已导入的数据，默认今天。

同一主体、指标、日期、来源、口径、频率的更正追加为新版本，旧行保留并备份；完全相同的重复导入跳过。报告采用该逻辑观测的最新修订，不代表当年当时可获得的信息集。

## 估值 CSV

| 字段 | 含义 |
|---|---|
| entity_type / entity_id | index 和指数标识，或 etf 和 SH/SZ 六位代码 |
| as_of | 数据所属日期，不是抓取日期，不接受未来日期 |
| metric / value | 下表指标和有限数值 |
| source | 必填，可追溯的源名称/文件/网址 |
| basis | 必填，计算口径；如 aggregate_ttm、close、unit_nav |
| frequency | daily / monthly / event，默认 daily |
| currency | 目前仅支持 CNY，默认 CNY |
| observed_at | 可选带时区的报价时间，与 as_of 同日；价差计算必须有 |

| 主体 | metric | 单位/要求 |
|---|---|---|
| index | pe_ttm、pb | 倍数；PE ≤ 0 标记亏损/不可比较，不作为“便宜”信号 |
| index | index_dividend_yield | 百分数，例如 4.5 表示 4.5%；注明过去 12 月等口径 |
| etf | price、unit_nav | 人民币/份；收盘 price 的 basis=close，净值 basis=unit_nav |
| etf | turnover | 成交额，人民币元；并非换手率 |
| etf | bid、ask | 同一时间的买一/卖一价格 |
| etf | distribution_per_share | 实际每份派息，事件日期；不是指数股息率 |

报告保留来源、口径、频率、日期及数据距截止日的天数，不把旧估值标作实时数据。历史分位默认请求五年，只比较同来源、同口径、同频率、同币种的样本，按日期去重；月频每月仅一个样本。样本不足默认 60 个时不给分位；报告注明实际样本数及覆盖区间，不声称拥有缺失年份。分位采用中位秩，等值序列为 50%。

溢折价只在同日收盘价和单位净值齐全时计算，不能与盘中估值混用。买卖价差只在买卖报价时间完全一致且 ask ≥ bid 时计算；数据源没有买卖报价则保持未知。指数股息率与 ETF 派息记录分别展示，不能据此推断未来分红。

## 成分与行业 CSV

必填 `etf,as_of,kind,holding_id,weight_pct,source`。kind 为 holding（证券成分）或 sector（行业）；weight_pct 为百分数。单项及同组权重合计不能超过 100，同一组不能有重复 holding_id。

一个文件中同 ETF、日期、kind、来源的行构成一份完整的“本次披露快照”。更正时重新导入该组全部已披露行，不能只导入一个增量成分。若只有前十大成分，只填写已披露部分，程序展示覆盖率，不补齐未知成分。

重合权重 = 已披露共同成分的 min(左权重, 右权重) 之和；它是已披露部分的下限。报告列出两侧来源、日期及覆盖率；披露日期不同时只作近似观察。行业数据直接列出已披露分布。

## 离线样例

先按流水指南复制临时账户，再执行：

```bash
python pt.py valuation --config /tmp/portfolio-demo/account.json import examples/valuation.csv --apply
python pt.py valuation --config /tmp/portfolio-demo/account.json holdings-import examples/holdings.csv --apply
python pt.py valuation --config /tmp/portfolio-demo/account.json report --as-of 2025-12-31
```

样例应得到 1% 同日收盘溢价、10% 已披露成分重合下限，以及历史样本不足提示。全部为虚构数据，不是投资建议或真实估值。
