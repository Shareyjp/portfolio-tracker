#!/usr/bin/env python3
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional, Tuple

import pt
import record_store


def _expected_trade_date(now, benchmark, provider):
    try:
        exchange, code = pt._parse_symbol_like(benchmark)
        return pt.market_calendar.latest_completed_day(
            now, provider, benchmark=exchange + code,
            fetcher=lambda: pt.fetch_kline(pt.Position(exchange, code, 0), provider, limit=240)), None
    except Exception as exc:
        return None, str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="检查最近应完成交易日的 close 日志")
    parser.add_argument("--config", default=None)
    parser.add_argument("--file", default=record_store.DEFAULT_DAILY)
    parser.add_argument("--benchmark", default="SH000001")
    parser.add_argument("--provider", default="auto")
    args = parser.parse_args()

    now = pt._now_cn()
    expected, fallback_error = _expected_trade_date(now, args.benchmark, args.provider)
    if expected is None:
        print(f'[CLOSE WARN] 无法确认应完成交易日：{fallback_error}；未按工作日推定')
        return 0
    try:
        cfg = pt.load_config(Path(args.config)) if args.config else None
        path = pt.data_path(args.file, cfg.account_id, config_path=args.config) if cfg else Path(args.file)
        entries, issues = record_store.read_entries(path) if path.exists() else ([], [])
        if issues:
            print("[CLOSE WARN] 日志存在损坏：" + "; ".join(issues))
            return 0
        records = [r for _, r in record_store.select_entries(entries)]
        if cfg:
            record_store.require_account(records, cfg.account_id)
    except Exception as exc:
        print(f"[CLOSE WARN] 日志读取失败：{exc}")
        return 0

    dates = {
        str(record.get("trade_date") or "").strip()
        for record in records
        if str(record.get("trade_date") or "").strip()
    }
    latest = max(dates) if dates else "无"
    source_note = ""

    if expected in dates:
        record = next(r for r in records if r.get("trade_date") == expected)
        problems = record_store.account_issues(record)
        if problems:
            print(f"[CLOSE WARN] {expected} " + "；".join(problems) + source_note)
        else:
            print(f"[CLOSE OK] {expected} 账户收盘快照已记录{source_note}")
        missing = record.get("missing_nav_symbols") or []
        if missing:
            print(f"[NAV WAIT] {expected} 缺少确认净值：{', '.join(missing)}")
    else:
        print(
            f"[CLOSE WARN] 缺少 {expected} 收盘日志，最近记录={latest}{source_note}。"
            "收盘后请运行 bash log_close.sh；若已跨日，请用历史收盘补录，"
            "不要拿今天盘中数据冒充。"
        )
    # 提醒不能阻断正常看盘。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
