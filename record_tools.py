#!/usr/bin/env python3
"""Offline record reports and an idempotent, backed-up legacy migration."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import date, datetime
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import uuid

import record_store as store


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def write_text(path, text):
    store.atomic_write(path, text.encode("utf-8"))


def organize(root, apply=False):
    """Archive named backups only, preserve every daily revision and source byte."""
    root = Path(root).resolve()
    backups = sorted(p for folder in (root, root / "data") for p in folder.glob("*.bak*")
                     if p.is_file() and not p.is_symlink())
    legacy, target = root / "data/.pt_daily.dat", root / store.DEFAULT_DAILY
    migrate = legacy.is_file() and not legacy.is_symlink()
    original = legacy.read_bytes() if migrate else None
    entries, issues = store.read_entries(legacy) if migrate else ([], [])
    if issues:
        raise ValueError("原日志存在损坏，停止迁移：" + "; ".join(issues))
    payload = ("".join(store.encode_record(r, target) + "\n" for _, r in entries)).encode()
    if migrate and target.exists() and target.read_bytes() != payload:
        raise ValueError("daily.jsonl 已存在且内容不同，停止迁移")
    moves = []
    for source in backups:
        relative = source.relative_to(root)
        destination = root / "backups/legacy" / relative
        value = digest(source.read_bytes())
        if destination.exists() and digest(destination.read_bytes()) != value:
            raise ValueError(f"归档目标已存在且内容不同：{destination}")
        moves.append((source, destination, value))
    print(f"{'执行' if apply else '预览'}：归档 {len(moves)} 个旧备份；迁移 {len(entries)} 条收盘记录。")
    if not apply:
        return

    manifest_path = root / "backups/legacy/manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else []
    known = {item["original_path"] for item in manifest}
    for source, destination, value in moves:
        relative = source.relative_to(root).as_posix()
        if relative not in known:
            manifest.append({"original_path": relative,
                             "archived_path": destination.relative_to(root).as_posix(),
                             "sha256": value, "bytes": source.stat().st_size})
            known.add(relative)
    if moves:
        # Save the recovery map before moving anything. Reruns resume safely.
        write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    for source, destination, value in moves:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if digest(source.read_bytes()) != value:
            raise RuntimeError(f"归档期间文件变化：{source}")
        source.replace(destination)
        if digest(destination.read_bytes()) != value:
            raise RuntimeError(f"归档校验失败：{destination}")

    if migrate:
        with store.record_lock(legacy), store.record_lock(target):
            if legacy.read_bytes() != original:
                raise RuntimeError("原日志在迁移期间发生变化，请重跑")
            saved = store.backup_file(legacy, "before_jsonl_migration", root=root)
            if target.exists() and target.read_bytes() != payload:
                raise RuntimeError("目标日志在迁移期间发生变化，请重跑")
            store.atomic_write(target, payload)
            converted, errors = store.read_entries(target)
            if errors or [r for _, r in converted] != [r for _, r in entries]:
                raise RuntimeError("迁移校验失败；原文件仍保留")
            link = legacy.with_name(".daily-migration-" + uuid.uuid4().hex)
            try:
                link.symlink_to(target.name)
                link.replace(legacy)
            finally:
                if link.is_symlink():
                    link.unlink()
            print(f"原始日志备份：{saved.relative_to(root)}；旧路径保留兼容链接。")


def daily_summary(record, revision_count):
    kind = "market" if record.get("market_data_only") is True else "account"
    flags = store.account_issues(record)
    active = [r for r in record.get("rows", []) if store.finite_number(r.get("shares"))
              and float(r["shares"]) != 0]
    known = sum(store.finite_number(r.get("day_pnl")) for r in active)
    day_pnl = record.get("day_pnl")
    if day_pnl is None:
        day_pnl = record.get("dpnl_total")
    if kind == "account" and active and known < len(active):
        flags.append(f"当日盈亏行情不全({known}/{len(active)})")
        day_pnl = None
    missing = record.get("missing_nav_symbols") or []
    if missing:
        flags.append("缺确认净值:" + ",".join(missing))
    stale = [r.get("symbol", "?") for r in record.get("off_rows", [])
             if store.finite_number(r.get("shares")) and float(r["shares"]) != 0
             and r.get("nav_date") and str(r["nav_date"]) < record["trade_date"]]
    if stale:
        flags.append("持有基金净值日期较早:" + ",".join(stale))
    if date.fromisoformat(record["trade_date"]).weekday() >= 5:
        flags.append("原始交易日期为周末，未自动改期")
    total_pnl = record.get("total_pnl")
    if total_pnl is None:
        total_pnl = record.get("upnl_total")
    return {
        "trade_date": record["trade_date"], "kind": kind, "revisions": revision_count,
        "recorded_at": record.get("ts"), "cash": record.get("cash"),
        "on_exchange_assets": record.get("total_value"),
        "holding_day_pnl_estimate": day_pnl, "unrealized_pnl": total_pnl,
        "off_exchange_valuation": record.get("off_total_value"),
        "day_pnl_coverage": f"{known}/{len(active)}" if active else "",
        "issues": "; ".join(flags),
    }


def number(value, digits=2):
    return f"{float(value):,.{digits}f}" if store.finite_number(value) else "—"


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def report(root, config_path=None):
    root = Path(root).resolve()
    from account_config import validate_config, data_path
    config_path = Path(config_path) if config_path is not None else Path('portfolio.json')
    if not config_path.is_absolute():
        config_path = root / config_path
    config_bytes = config_path.read_bytes()
    config = json.loads(config_bytes)
    cfg = validate_config(config)
    account_root = config_path.resolve().parent
    path = data_path(store.DEFAULT_DAILY, cfg.account_id, config_path=config_path)
    if cfg.account_id == 'default' and not path.exists() and (account_root / 'data/.pt_daily.dat').exists():
        path = account_root / 'data/.pt_daily.dat'
    raw = path.read_bytes() if path.exists() else None
    entries, issues = store.read_entries(path) if raw is not None else ([], [])
    store.require_account([r for _, r in entries], cfg.account_id)
    selected = store.select_entries(entries)
    counts = Counter(r['trade_date'] for _, r in entries)
    summaries = [daily_summary(r, counts[r['trade_date']]) for _, r in selected]
    out = account_root / "reports" if cfg.account_id == "default" else account_root / "reports" / cfg.account_id
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    market = [r["trade_date"] for _, r in selected if r.get("market_data_only") is True]
    duplicate_dates = {day: count for day, count in counts.items() if count > 1}
    flagged = [r for r in summaries if r["issues"]]
    metadata = {
        "generated_at": stamp, "source": os.path.relpath(path, account_root),
        "source_sha256": digest(raw) if raw is not None else None,
        "config_sha256": digest(config_bytes),
        "raw_records": len(entries), "trade_dates": len(selected),
        "duplicate_dates": duplicate_dates, "market_only_dates": market,
        "decode_issues": issues, "flagged_dates": flagged,
        "selected_source_lines": {r["trade_date"]: line for line, r in selected},
    }
    contents = {}
    contents["audit.json"] = json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"
    stream = io.StringIO(newline="")
    fields = list(summaries[0]) if summaries else ["trade_date", "kind", "issues"]
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    writer.writerows(summaries)
    contents["daily.csv"] = "\ufeff" + stream.getvalue()
    latest = summaries[-1]["trade_date"] if summaries else "无"
    links = ["[日汇总 CSV](daily.csv)", "[检查明细](audit.json)",
             f"[文件说明](<{os.path.relpath(root / 'docs/RECORDS.md', out)}>)"]
    for filename, label in (("TRADING_PLAN.md", "当前计划"), ("journal/README.md", "交易与讨论记录")):
        if (account_root / filename).is_file():
            links.insert(0, f"[{label}](<{os.path.relpath(account_root / filename, out)}>)")
    lines = ["# 账户与记录总览", "", f"生成时间：{stamp}。最新已记录日期：{latest}。",
             f"这是离线生成的视图；账户为 `{cfg.account_id}`，配置为 `{config_path.name}`，原始记录以 `{os.path.relpath(path, account_root)}` 为准。",
             f"运行 `.venv/bin/python record_tools.py report --config {shlex.quote(str(config_path))}` 刷新；本页不是实时行情。", "",
             " · ".join(links), "",
             "## 当前账本", "", f"场内账面现金：**{number(config.get('cash'))} 元**（待券商余额核对）。",
             "份额和成本来自当前配置；以下不使用历史价格估算当前市值。", "",
             "| 类别 | 名称 | 代码 | 份额 | 单位成本 | 定投金额 |",
             "|---|---|---|---:|---:|---|"]
    for key, label in (("positions", "场内"), ("off_positions", "场外")):
        for position in config.get(key, []):
            if not position.get("shares"):
                continue
            rule = []
            if position.get("daily_add"):
                rule.append(f"每日{number(position['daily_add'])}")
            if position.get("weekly_add"):
                rule.append(f"每周{position.get('weekly_day', '?')} {number(position['weekly_add'])}")
            lines.append(f"| {label} | {cell(position.get('name', ''))} | {position['code']} | "
                         f"{number(position.get('shares'), 4 if label == '场外' else 0)} | "
                         f"{number(position.get('cost'), 4)} | {'；'.join(rule) or '—'} |")
    lines += ["", "## 记录检查", "",
              f"- {len(entries)} 条原始版本，{len(selected)} 个日期；{len(duplicate_dates)} 个日期有修订记录。",
              "- 同日优先账户快照，再按记录时间、追加顺序选择最新版本；所有旧版仍保留。",
              f"- {len(market)} 个日期只有市场补录：{', '.join(market) or '无'}。",
              f"- 无法读取的行：{len(issues)}。有质量提示的日期：{len(flagged)}（包含净值发布延迟）。",
              "- 离线检查不推定节假日，也不能据此保证交易日没有缺漏。",
              "- 收益统计请用 `pt.py ledger --config 配置路径 report`；仅凭快照不能恢复未记录的真实流水。", ""]
    if issues:
        lines += ["### 损坏记录", ""] + [f"- {cell(issue)}" for issue in issues] + [""]
    lines += ["## 最近十个记录日期", "",
              "场内资产含现金；场外估值单列。日盈亏按当日所持份额与昨收估算，浮盈亏按账面成本计算，"
              "均不等于包含历史卖出、手续费和出入金的累计投资收益。缺少行情显示为空。", "",
              "| 日期 | 类型 | 版本数 | 场内资产 | 持仓当日估算 | 浮盈亏 | 场外估值 | 提示 |",
              "|---|---|---:|---:|---:|---:|---:|---|"]
    for r in summaries[-10:]:
        lines.append(f"| {r['trade_date']} | {'市场补录' if r['kind'] == 'market' else '账户'} | "
                     f"{r['revisions']} | {number(r['on_exchange_assets'])} | "
                     f"{number(r['holding_day_pnl_estimate'])} | {number(r['unrealized_pnl'])} | "
                     f"{number(r['off_exchange_valuation'])} | {cell(r['issues']) or '—'} |")
    contents["overview.md"] = "\n".join(lines) + "\n"
    current = path.read_bytes() if path.exists() else None
    if current != raw or config_path.read_bytes() != config_bytes:
        raise RuntimeError("报告生成期间源文件发生变化，请重跑")
    for name, text in contents.items():
        write_text(out / name, text)
    print(f"已生成 {out / 'overview.md'}：{len(entries)} 条原始记录，{len(selected)} 个日期，"
          f"{len(issues)} 条损坏记录；未修改账户和行情。")
    return 2 if issues else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    sub = parser.add_subparsers(dest="command", required=True)
    report_parser = sub.add_parser("report", help="离线生成账户总览、日汇总CSV和检查报告")
    report_parser.add_argument("--config", type=Path, default=Path("portfolio.json"),
                               help="账户配置路径（相对路径基于 --root）")
    migrate = sub.add_parser("organize", help="预览旧备份归档及可读日志迁移")
    migrate.add_argument("--apply", action="store_true", help="执行归档和迁移；原始日志先备份")
    args = parser.parse_args()
    try:
        if args.command == "organize":
            organize(args.root, args.apply)
            return 0
        return report(args.root, args.config)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[ERROR] {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
