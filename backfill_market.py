#!/usr/bin/env python3
"""Backfill confirmed market prices without reconstructing historical holdings."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import math
import os
from pathlib import Path
import tempfile

import requests

import pt
import market_calendar
import record_store


def normalize_history(rows):
    result = {}
    for raw_date, raw_close in rows:
        day = date.fromisoformat(str(raw_date))
        close = float(raw_close)
        if not math.isfinite(close) or close <= 0:
            raise ValueError(f"无效收盘价：{day} {close}")
        result[day.isoformat()] = close
    if not result:
        raise ValueError("历史行情为空")
    return sorted(result.items())


def fetch_history(position, limit=240):
    """Fetch unadjusted closes; never substitute a current quote for a past date."""
    symbol = position.symbol.lower()
    errors = []
    try:
        response = requests.get(
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            # Keep the sixth (adjustment) field empty for unadjusted prices.
            # Omitting its separator makes Tencent reject the whole request.
            params={"param": f"{symbol},day,,,{limit},"},
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
            timeout=10,
        )
        response.raise_for_status()
        payload = pt._parse_json_maybe_assignment(response.text)
        if payload.get("code") not in (None, 0, "0"):
            raise ValueError(f"腾讯接口错误：{payload.get('msg')}")
        rows = payload.get("data", {}).get(symbol, {}).get("day", [])
        return normalize_history((row[0], row[2]) for row in rows), "tencent-history"
    except Exception as exc:
        errors.append(f"腾讯：{exc}")
    try:
        response = requests.get(
            "https://push2his.eastmoney.com/api/qt/stock/kline/get",
            params={
                "secid": pt._eastmoney_secid(position), "klt": 101, "fqt": 0,
                "beg": 0, "end": 20500101, "lmt": limit,
                "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53",
                "ut": "fa5fd1943c7b386f172d6893dbfba10b",
            },
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
        )
        response.raise_for_status()
        data = response.json().get("data") or {}
        rows = data.get("klines") or data.get("kline") or []
        return normalize_history((row.split(",")[0], row.split(",")[2]) for row in rows), "eastmoney-history"
    except Exception as exc:
        errors.append(f"东方财富：{exc}")
    raise RuntimeError(f"{position.symbol} 历史行情获取失败；" + "；".join(errors))


def market_row(position, history, trade_date, source):
    prior = [(day, close) for day, close in history if day <= trade_date]
    if not prior or prior[-1][0] != trade_date:
        raise ValueError(f"{position.symbol} 缺少 {trade_date} 确认收盘价")
    values = [close for _, close in prior]
    close = values[-1]
    previous = values[-2] if len(values) >= 2 else None
    return {
        "symbol": position.symbol, "code": position.code,
        "exchange": "OF" if isinstance(position, pt.OffPosition) else position.exchange,
        "name": position.name or "", "price": close, "preclose": previous,
        "change": None if previous is None else close - previous,
        "pct": None if previous is None else (close / previous - 1) * 100,
        "ma5": pt._sma(values, 5), "ma10": pt._sma(values, 10),
        "ma30": pt._sma(values, 30), "price_source": source,
        "shares": None, "cost": None, "position_value": None,
        "weight": None, "unreal_pnl": None, "unreal_pnl_pct": None,
        "day_pnl": None, "day_pnl_pct": None,
        "open": None, "high": None, "low": None, "volume": None, "amount": None,
    }


def fetch_nav_history(position, required_dates):
    """Try F10 when the main NAV history does not cover a requested date."""
    history, error = pt._fetch_off_nav_history(position)
    values = dict(normalize_history(history)) if history else {}
    warnings = [error] if error else []
    if set(required_dates).issubset(values):
        return sorted(values.items()), warnings
    # Use date-filtered F10 pages so a delayed or older NAV can be recovered.
    # Keep enough preceding observations for MA30 if the primary source failed.
    earliest, latest = min(required_dates), max(required_dates)
    seen = set()
    try:
        for page in range(1, 13):
            response = requests.get(
                "https://api.fund.eastmoney.com/f10/lsjz",
                params={"fundCode": position.code, "pageIndex": page,
                        "pageSize": 20, "startDate": "", "endDate": latest},
                headers={"User-Agent": "Mozilla/5.0",
                         "Referer": f"https://fundf10.eastmoney.com/jjjz_{position.code}.html"},
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("ErrCode") not in (None, 0, "0"):
                raise ValueError(f"F10接口错误：{payload.get('ErrMsg')}")
            data = payload.get("Data")
            if not isinstance(data, dict) or not isinstance(data.get("LSJZList"), list):
                raise ValueError("F10历史净值列表缺失")
            raw_rows = data["LSJZList"]
            if not raw_rows:
                break
            rows = normalize_history((r["FSRQ"], r["DWJZ"]) for r in raw_rows)
            new_dates = set(dict(rows)) - seen
            if not new_dates:
                raise ValueError("F10分页未前进")
            seen.update(new_dates)
            values.update(rows)
            if sum(day <= earliest for day in values) >= 30:
                break
            total = payload.get("TotalCount")
            if total is not None and len(seen) >= int(total):
                break
    except Exception as exc:
        warnings.append(f"{position.symbol} F10备用净值接口：{exc}")
    return sorted(values.items()), warnings


def repair_missing_nav(records, positions, nav_histories, timestamp):
    """Fill only explicitly missing NAVs in market-only records."""
    updates = {}
    for record in records:
        if record.get("market_data_only") is not True:
            continue
        day = record["trade_date"]
        off_rows = list(record.get("off_rows") or [])
        present = {row["symbol"] for row in off_rows}
        added = set()
        for symbol in record.get("missing_nav_symbols") or []:
            history = nav_histories.get(symbol, [])
            if symbol in present or day not in dict(history):
                continue
            row = market_row(positions[symbol], history, day, "nav_history")
            row.update({"is_off": True, "nav_date": day})
            off_rows.append(row)
            present.add(symbol)
            added.add(symbol)
        if added:
            updates[day] = {
                **record, "off_rows": off_rows,
                "missing_nav_symbols": [s for s in record["missing_nav_symbols"] if s not in added],
                "nav_backfilled_at": timestamp,
            }
    return updates


def repair_account_nav(records, nav_histories, timestamp):
    """Revalue only recorded historical shares; confirmation never changes holdings."""
    updates = {}
    for record in records:
        if record.get('market_data_only') is True:
            continue
        day = record['trade_date']
        quotes, positions, changed = {}, [], set()
        for row in record.get('off_rows', []):
            if not record_store.finite_number(row.get('shares')):
                raise ValueError(f'{day} 缺少真实历史份额，不能修订账户净值')
            symbol = row['symbol']
            positions.append(pt.OffPosition(symbol[2:], float(row['shares']), row.get('cost'), row.get('name')))
            quote = {**row, 'jzrq': row.get('nav_date')}
            history = nav_histories.get(symbol, [])
            if symbol in record.get('missing_nav_symbols', []) and day in dict(history):
                point = market_row(positions[-1], history, day, 'nav_history')
                quote.update(point)
                quote.update(jzrq=day, price_source='nav_history')
                changed.add(symbol)
            quotes[symbol] = quote
        if not changed:
            continue
        calculated = {}
        pt.attach_off_snapshot(calculated, pt.PortfolioConfig(0, [], positions), quotes)
        new_rows = []
        for old, current in zip(record.get('off_rows', []), calculated['off_rows']):
            if old['symbol'] in changed:
                new_rows.append({**old, **{k: current[k] for k in (
                    'price', 'preclose', 'pct', 'change', 'price_source', 'nav_date',
                    'position_value', 'unreal_pnl', 'unreal_pnl_pct', 'day_pnl', 'day_pnl_pct')},
                    **{k: quotes[old['symbol']][k] for k in ('ma5', 'ma10', 'ma30')},
                    'estimate_time': None, 'provider': 'nav_history',
                    'received_at': timestamp, 'valuation_status': 'confirmed'})
            else:
                new_rows.append(dict(old))
        updates[day] = {**record, **{k: v for k, v in calculated.items() if k != 'off_rows'},
                        'off_rows': new_rows, 'nav_backfilled_at': timestamp,
                        'missing_nav_symbols': [s for s in record['missing_nav_symbols'] if s not in changed]}
    return updates


def build_records(cfg, histories, nav_histories, trade_dates, timestamp):
    records = []
    for day in trade_dates:
        rows = []
        for position in cfg.positions:
            history, source = histories[position.symbol]
            row = market_row(position, history, day, source)
            if row["ma30"] is None:
                raise ValueError(f"{position.symbol} 在 {day} 的历史不足30日，尚未写入")
            rows.append(row)
        off_rows, missing_nav = [], []
        for position in cfg.off_positions:
            history = nav_histories.get(position.symbol, [])
            if day not in dict(history):
                missing_nav.append(position.symbol)
                continue
            row = market_row(position, history, day, "nav_history")
            row.update({"is_off": True, "nav_date": day})
            off_rows.append(row)
        records.append({
            "v": 1, "trade_date": day, "ts": timestamp,
            "provider_requested": "historical", "provider_used": "historical",
            "market_data_only": True, "price_adjustment": "none", "account_id": cfg.account_id,
            "note": "仅补录历史行情及确认净值；历史持仓、现金、盈亏未知，未补记定投。",
            "cash": None, "total_value": None, "day_pnl": None,
            "day_pnl_pct": None, "total_pnl": None, "total_pnl_pct": None,
            "rows": rows, "off_rows": off_rows, "missing_nav_symbols": missing_nav,
        })
    return records


def write_records(path, original, records, updates=None):
    path = Path(path).resolve()
    with record_store.record_lock(path):
        return _write_records_locked(path, original, records, updates)


def _write_records_locked(path, original, records, updates=None):
    """Append corrected revisions and new days, preserving every original byte."""
    updates = updates or {}
    if not records and not updates:
        return None
    if path.read_bytes() != original:
        raise RuntimeError("收盘文件在补录期间发生变化，请重跑")
    _, issues = record_store.read_entries(path)
    if issues:
        raise ValueError("先修复损坏记录再补录：" + "; ".join(issues))
    # Corrections are new revisions. Every original source byte remains intact.
    old_records = record_store.load_records(path)
    by_date = {r['trade_date']: r for r in old_records}
    for day, update in updates.items():
        if day not in by_date or update.get('trade_date') != day:
            raise ValueError('未找到待修订记录')
        if update.get('account_id', 'default') != by_date[day].get('account_id', 'default'):
            raise ValueError('修订账户不一致')
    new_days = [r['trade_date'] for r in records]
    if len(new_days) != len(set(new_days)) or set(new_days) & set(by_date):
        raise ValueError('新增补录包含重复日期；更正必须追加修订')
    additions = list(updates.values()) + records
    ids = {r.get('account_id', 'default') for r in old_records + additions}
    if len(ids) > 1:
        raise ValueError('不同账户不能共用日志')
    if not additions:
        return None
    payload = original + (b'\n' if original and not original.endswith(b'\n') else b'')
    payload += ''.join(pt.encode_daily_record(row, path) + '\n' for row in additions).encode()
    if path.read_bytes() != original:
        raise RuntimeError("收盘文件在补录期间发生变化，请重跑")
    backup = record_store.backup_file(path, "before_market_backfill")
    fd, tmp = tempfile.mkstemp(prefix=".pt_backfill_", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, path.stat().st_mode & 0o777)
        if path.read_bytes() != original:
            raise RuntimeError("收盘文件在写入前发生变化，请重跑")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="portfolio.json")
    parser.add_argument("--file", default=record_store.DEFAULT_DAILY)
    parser.add_argument("--start", type=date.fromisoformat, help="扫描起点；默认扫描最早记录之后的全部缺口")
    parser.add_argument("--repair-account-nav", action="store_true", help="按已记录份额追加确认净值修订，不改当前账户")
    parser.add_argument("--end", type=date.fromisoformat, help="最多补到该日期（含）")
    parser.add_argument("--dry-run", action="store_true", help="获取、检查并预览，不写入")
    args = parser.parse_args()
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        if Path("/etc/ssl/cert.pem").exists():
            os.environ.setdefault(name, "/etc/ssl/cert.pem")
    try:
        cfg = pt.load_config(Path(args.config))
        path = pt.data_path(args.file, cfg.account_id, config_path=args.config)
        original = path.read_bytes()
        existing = pt.load_daily_records(path)
        if not existing:
            raise ValueError("缺少历史收盘记录，无法确定补录起点")
        record_store.require_account(existing, cfg.account_id)
        start = args.start or min(date.fromisoformat(row['trade_date']) for row in existing) + timedelta(days=1)
        now = pt._now_cn()
        cutoff = date.fromisoformat(market_calendar.completed_cutoff(now))
        end = min(args.end, cutoff) if args.end else cutoff
        pending = [r for r in existing if (r.get("market_data_only") is True or args.repair_account_nav)
                   and r.get("missing_nav_symbols") and date.fromisoformat(r["trade_date"]) <= end
                   and (args.start is None or date.fromisoformat(r['trade_date']) >= args.start)]
        days, histories = [], {}
        if start <= end:
            benchmark = pt.Position(exchange="SH", code="000001", shares=0)
            calendar, source = fetch_history(benchmark, limit=max(240, (end - start).days + 60))
            if date.fromisoformat(calendar[0][0]) > start:
                raise ValueError("指数历史未覆盖补录起点，尚未写入")
            calendar_days = market_calendar.normalize_days(calendar, end.isoformat())
            recorded = {r['trade_date'] for r in existing}
            days = [day for day in calendar_days if start <= date.fromisoformat(day) <= end and day not in recorded]
            if any(date.fromisoformat(day).weekday() >= 5 for day in days):
                raise ValueError("指数日K包含周末，交易日数据需核对")
            print(f"扫描起点={start}；指数接口最新={calendar[-1][0]}；"
                  f"收盘补录截止={end}；来源={source}", flush=True)
        if not days:
            print("指定范围内没有待追加的已收盘交易日。", flush=True)
        if not days and not pending:
            print("没有已标记的缺失净值需要重查；未写入任何记录。")
            return 0
        if days:
            print("待补录交易日：" + ", ".join(days), flush=True)
        positions = {p.symbol: p for p in cfg.off_positions}
        required = {p.symbol: set(days) for p in cfg.off_positions} if days else {}
        for record in pending:
            for symbol in record["missing_nav_symbols"]:
                # A removed watch item may still have an outstanding old NAV.
                if symbol not in positions:
                    if not (symbol.startswith("OF") and len(symbol) == 8 and symbol[2:].isdigit()):
                        raise ValueError(f"无效的缺失净值代码：{symbol}")
                    positions[symbol] = pt.OffPosition(code=symbol[2:], shares=0)
                required.setdefault(symbol, set()).add(record["trade_date"])
        with ThreadPoolExecutor(max_workers=4) as pool:
            if days:
                histories = dict(zip((p.symbol for p in cfg.positions), pool.map(lambda p: fetch_history(p, limit=max(240, (end - start).days + 60)), cfg.positions)))
            nav_results = list(pool.map(lambda symbol: fetch_nav_history(positions[symbol], required[symbol]), required))
        nav_histories = {}
        for symbol, (history, warnings) in zip(required, nav_results):
            nav_histories[symbol] = history
            for warning in warnings:
                print(f"[NAV WARN] {warning}", flush=True)
            missing = sorted(required[symbol] - set(dict(history)))
            if missing:
                latest = history[-1][0] if history else "无"
                print(f"[NAV WAIT] {symbol} 缺失日期={', '.join(missing)}；"
                      f"已取得净值最新={latest}；保留缺失标记，下次运行重查。", flush=True)
        timestamp = now.isoformat(timespec="seconds")
        records = build_records(cfg, histories, nav_histories, days, timestamp)
        updates = repair_missing_nav(pending, positions, nav_histories, timestamp)
        if args.repair_account_nav:
            updates.update(repair_account_nav(pending, nav_histories, timestamp))
        for record in pending:
            day = record["trade_date"]
            if day in updates:
                count = len(record['missing_nav_symbols']) - len(updates[day]['missing_nav_symbols'])
                print(f"{day}：待回补确认净值 {count} 项；仍缺失 {updates[day]['missing_nav_symbols']}")
        for record in records:
            print(f"{record['trade_date']}：场内 {len(record['rows'])} 项，确认净值 {len(record['off_rows'])} 项；缺失净值 {record['missing_nav_symbols']}")
        if args.dry_run:
            print("预览完成，未写入。")
        else:
            backup = write_records(path, original, records, updates)
            if backup:
                print(f"已追加 {len(records)} 个交易日，修补 {len(updates)} 日缺失净值；备份：{backup}")
            else:
                print("尚无新增可写入的数据；原记录保持不变。")
        return 0
    except Exception as exc:
        print(f"[ERROR] 补录失败：{exc}")
        if any(s in str(exc) for s in ("NameResolutionError", "Failed to resolve", "nodename nor servname")):
            print("[NETWORK] 域名解析失败，请检查运行环境的网络权限和DNS；此错误不能据此判定行情源停服。")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
