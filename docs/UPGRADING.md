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
git commit -m "Describe the resulting behavior"
```

有可用 GitHub 登录后，将开发分支推送并通过 Pull Request 合入主分支。公开仓库的读取和克隆无需 Token；写入需要有效身份验证。凭据不要写进 remote URL、源代码或文档。

保留升级前的提交编号和独立数据备份。代码回退与数据恢复是两个动作，不能用回退代码代替恢复账户。
