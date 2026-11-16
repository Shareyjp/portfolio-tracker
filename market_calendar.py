"""Completed exchange sessions from observed index bars, never weekday guesses."""
from __future__ import annotations
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path

import record_store

CLOSE_READY = time(15, 5)


def completed_cutoff(now):
    return (now.date() if now.time() >= CLOSE_READY else now.date() - timedelta(days=1)).isoformat()


def normalize_days(history, cutoff):
    days = set()
    for value, _ in history:
        day = date.fromisoformat(str(value))
        if day.weekday() >= 5:
            raise ValueError('交易日源包含周末，请核对接口')
        if day.isoformat() <= cutoff:
            days.add(day.isoformat())
    if not days:
        raise ValueError('没有可验证的已完成交易日')
    return sorted(days)


def latest_completed_day(now, provider='auto', *, cache_path=Path('data/.pt_cache/calendar.json'), fetcher=None, benchmark='SH000001'):
    """Reuse a same-day/same-phase cache; stale calendars cannot authorize writes."""
    key = (now.date().isoformat(), now.time() >= CLOSE_READY, provider, benchmark)
    path = Path(cache_path)
    try:
        cached = json.loads(path.read_text())
        if tuple(cached['key']) == key:
            return normalize_days([(day, 1) for day in cached['days']], completed_cutoff(now))[-1]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if fetcher is None:
        import pt
        fetcher = lambda: pt.fetch_kline(pt.Position('SH', '000001', 0), provider, limit=240)
    history, error = fetcher()
    if not history:
        raise ValueError('无法确认交易日：' + (error or '指数历史为空'))
    days = normalize_days(history, completed_cutoff(now))
    # Persist only validated observations. Do not cache a still-delayed close:
    # retry on the next invocation until today's bar becomes available.
    if days[-1] == now.date().isoformat() or now.time() < CLOSE_READY or now.weekday() >= 5:
        record_store.atomic_write(path, json.dumps({'key': key, 'days': days, 'fetched_at': now.isoformat()}, ensure_ascii=False).encode())
    return days[-1]
