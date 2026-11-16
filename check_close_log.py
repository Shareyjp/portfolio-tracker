#!/usr/bin/env python3
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional, Tuple

import pt
import record_store


def _previous_weekday(day: date) -> date:
    current = day - timedelta(days=1)
    while current.weekday() >= 5:
        current -= timedelta(days=1)
    return current


def _weekday_fallback(now: datetime) -> str:
    day = now.date()
    if day.weekday() < 5 and now.time() >= pt._CN_MARKET_CLOSE_READY:
        return day.isoformat()
    return _previous_weekday(day).isoformat()


def _expected_trade_date(
    now: datetime, benchmark: str, provider: str
) -> Tuple[str, Optional[str]]:
    try:
        exchange, code = pt._parse_symbol_like(benchmark)
        position = pt.Position(exchange=exchange, code=code, shares=0)
        history, error = pt.fetch_kline(position, provider, limit=20)
        if history:
            today = now.date().isoformat()
            dates = sorted({str(td) for td, _close in history if str(td) <= today})
            # 日K接口在盘中通常已经包含今天的未完成K线；15:05前不能把它
            # 当作应当存在的收盘记录。
            if now.time() < pt._CN_MARKET_CLOSE_READY and today in dates:
                dates.remove(today)
            if dates:
                return dates[-1], None
        return _weekday_fallback(now), error or "历史K线为空"
    except Exception as exc:
        return _weekday_fallback(now), str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="检查最近应完成交易日的 close 日志")
    parser.add_argument("--file", default=record_store.DEFAULT_DAILY)
    parser.add_argument("--benchmark", default="SH000001")
    parser.add_argument("--provider", default="auto")
    args = parser.parse_args()

    now = pt._now_cn()
    expected, fallback_error = _expected_trade_date(now, args.benchmark, args.provider)
    path = Path(args.file)
    try:
        entries, issues = record_store.read_entries(path) if path.exists() else ([], [])
        if issues:
            print("[CLOSE WARN] 日志存在损坏：" + "; ".join(issues))
            return 0
        records = [r for _, r in record_store.select_entries(entries)]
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
    if fallback_error:
        source_note = "（交易日按工作日回退）"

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
