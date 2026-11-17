# 真实流水与收益统计

未启用真实账本时，`close` 可按场外定投规则暂记估算份额，再以对应日期公布的确认净值校正；该行为是计划投入的模拟，不代表平台实际成交。启用真实账本后会跳过估值暂记，只有确认流水才改变账户余额。所有金额以人民币计，金额舍入到分，份额和单位成本使用十进制数。

## 建立期初

先对照券商/基金平台核对当前现金、份额和单位成本，再选择一个明确的期初日期。`--opening-value` 是该日期场内、场外和现金的总市值，不是持仓成本。缺失时允许记账，但完整投资收益及 XIRR 保持未知。期初视为该日流水开始之前的状态；同日已包含在期初中的交易不要重复导入。

```bash
python pt.py ledger --config portfolio.json init --date 2025-01-01 --opening-value 1000
# 核对预览；确认时可加 --expected-sha256 预览返回的校验值
python pt.py ledger --config portfolio.json init --date 2025-01-01 --opening-value 1000 --apply
```

这里的日期和金额仅示范语法，真实账户须替换为已核对值。期初不自动生成未知历史交易，也不支持覆盖已有账本。

## 确认交易与 CSV 导入

```bash
python pt.py ledger --config portfolio.json add --id broker-123 --date 2025-01-03 --kind buy --symbol SH512890 --shares 100 --price 2 --fee 1 --source broker
python pt.py ledger --config portfolio.json import confirmed.csv
python pt.py ledger --config portfolio.json import confirmed.csv --apply
python pt.py ledger --config portfolio.json import broker.csv --mapping examples/column-mapping.json
```

写入命令默认仅预览，`--apply` 才保存。`--expected-sha256` 可确保预览后账户未变化。预览会使用锁文件协调访问，但不改变账户内容。批量导入先验证并重放全部流水，现金不足、超额卖出或字段错误会使整批停止。

| 字段 | 规则 |
|---|---|
| `id`、`source` | 必填，源系统稳定编号及来源；组合唯一。source 不能含冒号 |
| `date`、`kind` | 确认日期 `YYYY-MM-DD`、下表标准类型；不接受未来日期 |
| `symbol` | 证券流水填 `SH/SZ/OF` 加六位代码；现金流水留空 |
| `shares`、`price` | 真实确认份额、成交价格；买卖及再投的份额必填，不按估值猜测 |
| `amount` | 正数金额；买卖为未计手续费的成交额，分红为扣税费前金额 |
| `fee` | 非负手续费/税费，默认 0；同一笔费用不要再重复录入 fee 流水 |
| `funding` | 默认 account，影响账户现金；external 表示直接通过账户外资金结算 |
| `reason` | 核对调整或撤销必填原因 |

金额与“份额 × 成交价格”同时填写时需一致，允许 0.01 元舍入差。再投金额包括扣费，实际买入额为 `amount - fee`；未提供 amount 时，按实际份额 × 成交价加扣费计算分红总额。

| kind | 行为与额外字段 |
|---|---|
| buy / sell | 买入/卖出；移动平均成本，卖出净额扣 fee |
| cash_dividend | 现金分红；账户收到 amount - fee |
| reinvest_dividend | 红利再投；提供实际新增份额，不改变现金；amount 作为新增成本 |
| deposit / withdrawal | 外部入金/出金；现金与投资者现金流同时记录 |
| fee | 单独费用；amount 为费用金额，不填额外 fee |
| split | 拆分；ratio 为新份额/旧份额，成本总额不变 |
| adjustment | 已核对的总份额 shares 和可选单位成本 unit_cost；不猜成交 |
| cash_adjustment | 已核对的现金余额 amount，可为 0 |
| void | 追加撤销，target 为原流水的 source:id；保留原行，不删除历史 |

external 只用于 buy、sell、cash_dividend、fee：买入或费用直接外部支付，卖出或分红直接外部收款。不要同时再录一笔对应 deposit/withdrawal，否则会重复计算资金流。再投、拆分、调整和撤销不接受 external。

同一日期按导入/追加顺序重放。重复导入相同 source:id 及相同内容会跳过；同编号不同内容拒绝。更正使用“撤销旧流水 + 新编号的正确流水”。撤销日期不能早于原流水，收益报告在撤销生效后重放有效历史。导出可再次导入原账本并防重；建立另一账户前仍须单独核对期初。

## 待确认定投与对账

```bash
python pt.py ledger --config portfolio.json plan --date 2026-11-16
python pt.py ledger --config portfolio.json plan --date 2026-11-16 --apply
python pt.py ledger --config portfolio.json plans
python pt.py ledger --config portfolio.json reconcile statement.json
python pt.py ledger --config portfolio.json export --out reports/transactions.csv
```

计划使用 daily_add / weekly_add 和跳过日期规则，仅对最近已确认完成的交易日生成；日期须替换为实际日期。保存计划不增加持仓。收到确认份额后录入 buy，附 `--plan-id` 计划编号；一个计划不能重复确认。交易确认日可以晚于计划日。

对账单 JSON 与普通配置格式一致，包括 account_id、cash、positions、off_positions；只输出差异。需要调整时录入真实交易或有原因的核对调整，不能直接编辑已启用账本的余额。系统会检查余额是否与流水重放一致；发现外部修改会停止，避免覆盖。

## 收益口径

```bash
python pt.py ledger --config portfolio.json report
python pt.py ledger --config portfolio.json report --as-of 2025-12-31 --value 1168 --out reports/performance.json
```

报告统计期初以来的分年度/分证券分红、费用、已实现收益、净投入、含分红投资收益和 XIRR。卖出收益包含卖出费用，买入费用进入成本。持仓成本未知的已实现收益标记不完整；“已知成本部分”单独列出。

总收益 = 期末总资产 − 期初总资产 − 期间净投入。分红已经进入资产或外部现金流，不再重复加一次。XIRR 按实际日期年化；多次变号可能有多个解时不自动选择。余额调整无法归因、期初市值未知、期末不完整时不生成看似精确的收益率。没有逐笔资金进出时点的完整估值，暂不提供时间加权收益率。

自动期末估值必须来自真实账户快照，核对该日现金、持仓与流水一致，所有场外持仓具备同日确认净值。缺失时提示原因；手动 `--value` 必须同时指定已核对日期。单证券明细提供分红、费用和已实现收益，不将这些值冒充其完整持有期收益。

## 存储与恢复

`portfolio.json` 内的 `_ledger` 是账本原件，包含期初、不可覆盖的事件及记录时间；`_plans` 保存待确认计划。余额和流水在同一个文件锁中进行备份与原子替换，避免“流水成功、余额失败”。不要单独删除 `_ledger` 或用旧版本自动定投修改它。恢复前另存当前文件，再恢复完整账户备份并重新对账。

## 可重复离线演示

```bash
mkdir -p /tmp/portfolio-demo
cp examples/demo-account.json /tmp/portfolio-demo/account.json
python pt.py ledger --config /tmp/portfolio-demo/account.json init --date 2025-01-01 --opening-value 1000 --apply
python pt.py ledger --config /tmp/portfolio-demo/account.json import examples/transactions.csv
python pt.py ledger --config /tmp/portfolio-demo/account.json import examples/transactions.csv --apply
python pt.py ledger --config /tmp/portfolio-demo/account.json report --as-of 2025-12-31 --value 1168
```

演示结果：现金 1058，场内 50 份、场外 5 份，分红 20、费用 2、已实现收益 48.50、净投入 100、投资收益 68。全部为虚构样例；重复演示请使用新的临时目录。
