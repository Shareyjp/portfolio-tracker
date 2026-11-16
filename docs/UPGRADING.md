# 升级与开发流程

## 已有 Git 工作副本

先关闭正在写账户或收盘记录的进程，检查当前分支和未提交改动：

```bash
git status
git fetch origin
```

保存本地代码变更并独立备份个人数据后，再将已发布更新合入使用分支。干净的 `main` 可运行 `git pull --ff-only`；有冲突或分叉时先对比，不强制覆盖。

升级依赖，迁移旧日志，再检查报告：

```bash
python -m pip install -r requirements.txt
python record_tools.py organize
python record_tools.py organize --apply
python record_tools.py report
```

若使用网页，安装 `requirements-dashboard.txt`。记录迁移幂等，重复执行不会重复追加历史；新旧日志存在冲突时先核对。

## 本次行为变化

1. 收盘不再执行估值自动定投。原 daily_add/weekly_add 继续保留，但需要 `ledger plan` 生成计划，再按实际确认份额录入流水。旧参数 --no-apply-off-add 仍兼容。
2. 正式收盘需要当日已完成的指数交易日和有效收盘行情；--allow-open 不再绕过验证。交易日源失败时停止，不按工作日猜测。
3. 新账本由 `ledger init` 显式建立。先核对现金、份额及期初市值，不将过去自动估算份额当作真实成交记录。未知旧流水不自动恢复。
4. 账户编号默认仍为 default。新增 account_id 会改变默认数据目录，不会自动移动旧历史；已有日志中缺失 account_id 的记录视为 default，不能直接混写其他编号。
5. 净值更正追加修订，不替换历史行；真实快照的延迟净值用 --repair-account-nav，先 --dry-run 检查。
6. 安装命令自动使用 constraints.txt 中的已验证直接依赖版本。升级后运行 `python -m pip check`。

新账本配置不能交给旧版自动定投代码继续写；代码回退前应保留完整账户副本，避免账本与余额不一致。个人数据的迁移需要独立操作，代码更新本身不迁移日常账户。

## 当前使用目录没有 `.git`

保留当前运行目录，在另一个目录克隆仓库。先比较本地程序与仓库版本，将需要保留的功能整理到开发分支。不要直接用仓库旧版覆盖日常运行目录。

验证新版本后，可将自己的 `portfolio.json` 与完整 `data/` 复制到新工作副本，并独立保留原目录。复制时保留符号链接和目录结构。个人计划、日志及备份按需保留在本地，不进入公开提交。先迁移旧日志、生成报告核对，再切换日常入口。

复制过去的 `.venv` 可能带有旧机器或旧目录的绝对路径，建议在新工作副本重新创建。实际账户路径与代码目录不同，运行前确认使用的是哪一份配置。

## 开发与发布

```bash
git switch -c feature/your-change
python -m unittest discover -s tests -v
git diff --check
git diff
git status --short
```

检查改动后，按文件明确暂存并提交，避免将个人数据混入：

```bash
git add README.md pt.py tests/
git diff --cached
git commit -m "修正行情缺失导致资产缩水的显示问题" -m "1. 缺失持仓报价时将完整总资产与权重标为未知。" -m "2. 单独展示已知资产，并补充缺失行情回归测试。"
```

有可用 GitHub 登录后，将开发分支推送并通过 Pull Request 合入主分支。公开仓库的读取和克隆无需 Token；写入需要有效身份验证。凭据不要写进 remote URL、源代码或文档。

提交标题和正文使用中文。正文编号说明具体修改、行为变化、验证结果，避免仅写“优化代码”。

保留升级前的提交编号和独立数据备份。代码回退与数据恢复是两个动作，不能用回退代码代替恢复账户。
