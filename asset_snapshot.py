"""Account valuation: unknown prices stay unknown, with explicit coverage."""
from __future__ import annotations
from datetime import datetime
import math
from typing import Any, Dict, Optional, List
from account_config import PortfolioConfig, is_reference


def _to_float(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def valid_price(value):
    value = _to_float(value)
    return value if value is not None and value > 0 else None


def attach_off_snapshot(
    snapshot: Dict[str, Any],
    cfg: PortfolioConfig,
    off_quotes: Dict[str, Dict[str, Any]],
    off_ma_by_symbol: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
) -> Dict[str, Any]:
    off_rows: List[Dict[str, Any]] = []
    off_total_value = 0.0
    off_known_cost_basis = 0.0
    off_known_value_for_cost = 0.0
    off_known_prev_value = 0.0
    off_known_today_value_for_prev = 0.0
    off_upnl_count = 0
    off_dpnl_count = 0

    for p in cfg.off_positions:
        q = off_quotes.get(p.symbol, {})
        ma = (off_ma_by_symbol or {}).get(p.symbol) or {}
        price = valid_price(q.get("price"))
        preclose = valid_price(q.get("preclose"))
        config_name = (p.name or "").strip()
        name = config_name if config_name else (q.get("name") or "")
        pos_value = p.shares * price if price is not None else (0.0 if p.shares == 0 else None)
        off_total_value += pos_value or 0.0

        unreal_pnl = None
        unreal_pnl_pct = None
        if p.cost is not None and price is not None and p.shares:
            off_upnl_count += 1
            off_known_cost_basis += p.cost * p.shares
            off_known_value_for_cost += price * p.shares
            unreal_pnl = (price - p.cost) * p.shares
            try:
                unreal_pnl_pct = (price / p.cost - 1) * 100
            except ZeroDivisionError:
                unreal_pnl_pct = None

        day_pnl = None
        day_pnl_pct = None
        if preclose is not None and price is not None and p.shares:
            off_dpnl_count += 1
            off_known_prev_value += preclose * p.shares
            off_known_today_value_for_prev += price * p.shares
            day_pnl = (price - preclose) * p.shares
            try:
                day_pnl_pct = (price / preclose - 1) * 100
            except ZeroDivisionError:
                day_pnl_pct = None

        off_rows.append(
            {
                "symbol": p.symbol,
                "exchange": "OF",
                "code": p.code,
                "name": name,
                "shares": p.shares,
                "cost": p.cost,
                "price": price,
                "quote_time": q.get("quote_time"),
                "received_at": q.get("received_at"),
                "provider": q.get("provider"),
                "estimate_time": q.get("estimate_time"),
                "valuation_status": "missing" if pos_value is None else "available",
                "open": None,
                "high": None,
                "low": None,
                "pct": _to_float(q.get("pct")),
                "change": _to_float(q.get("change")),
                "preclose": preclose,
                "volume": None,
                "amount": None,
                "position_value": pos_value,
                "unreal_pnl": unreal_pnl,
                "unreal_pnl_pct": unreal_pnl_pct,
                "day_pnl": day_pnl,
                "day_pnl_pct": day_pnl_pct,
                "ma5": _to_float(ma.get("ma5")),
                "ma10": _to_float(ma.get("ma10")),
                "ma30": _to_float(ma.get("ma30")),
                "weight": None,
                "is_off": True,
                "price_source": q.get("price_source"),
                "nav_date": q.get("jzrq") or q.get("nav_date"),
            }
        )

    active_count = sum(bool(p.shares) for p in cfg.off_positions)
    missing = [r['symbol'] for r in off_rows if r['position_value'] is None]
    snapshot['off_known_total_value'] = off_total_value
    snapshot['off_missing_price_symbols'] = missing
    if missing:
        off_total_value = None
    off_total_pnl = None
    off_total_pnl_pct = None
    if off_upnl_count > 0 and off_upnl_count == active_count:
        off_total_pnl = off_known_value_for_cost - off_known_cost_basis
        off_total_pnl_pct = off_total_pnl / off_known_cost_basis * 100 if off_known_cost_basis else None

    off_day_pnl = None
    off_day_pnl_pct = None
    if off_known_prev_value > 0 and off_dpnl_count == active_count:
        off_day_pnl = off_known_today_value_for_prev - off_known_prev_value
        off_day_pnl_pct = off_day_pnl / off_known_prev_value * 100

    snapshot["off_rows"] = off_rows
    snapshot["off_total_value"] = off_total_value
    snapshot["off_total_pnl"] = off_total_pnl
    snapshot["off_total_pnl_pct"] = off_total_pnl_pct
    snapshot["off_day_pnl"] = off_day_pnl
    snapshot["off_day_pnl_pct"] = off_day_pnl_pct
    snapshot["off_upnl_count"] = off_upnl_count
    snapshot["off_dpnl_count"] = off_dpnl_count
    return snapshot



def compute_snapshot(
    cfg: PortfolioConfig, quotes: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    rows = []
    total_value = cfg.cash

    active_count = 0
    upnl_count = 0
    dpnl_count = 0

    known_cost_basis = 0.0
    known_value_for_cost = 0.0

    known_prev_value = cfg.cash
    known_today_value_for_prev = cfg.cash

    rt_volume_total = 0.0
    rt_amount_total = 0.0
    rt_volume_count = 0
    rt_amount_count = 0

    for p in cfg.positions:
        q = quotes.get(p.symbol, {})
        price = valid_price(q.get("price"))
        preclose = valid_price(q.get("preclose"))
        volume = _to_float(q.get("volume"))
        amount = _to_float(q.get("amount"))
        config_name = (p.name or "").strip()
        name = config_name if config_name else (q.get("name") or "")
        pos_value = p.shares * price if price is not None else (0.0 if p.shares == 0 else None)
        total_value += pos_value or 0.0

        if volume is not None:
            rt_volume_total += float(volume)
            rt_volume_count += 1
        if amount is not None:
            rt_amount_total += float(amount)
            rt_amount_count += 1

        if p.shares:
            active_count += 1

        unreal_pnl = None
        unreal_pnl_pct = None
        if p.cost is not None and price is not None and p.shares:
            upnl_count += 1
            known_cost_basis += p.cost * p.shares
            known_value_for_cost += price * p.shares
            unreal_pnl = (price - p.cost) * p.shares
            try:
                unreal_pnl_pct = (price / p.cost - 1) * 100
            except ZeroDivisionError:
                unreal_pnl_pct = None

        day_pnl = None
        day_pnl_pct = None
        if preclose is not None and price is not None and p.shares:
            dpnl_count += 1
            known_prev_value += preclose * p.shares
            known_today_value_for_prev += price * p.shares
            day_pnl = (price - preclose) * p.shares
            try:
                day_pnl_pct = (price / preclose - 1) * 100
            except ZeroDivisionError:
                day_pnl_pct = None

        rows.append(
            {
                "symbol": p.symbol,
                "reference_group": is_reference(p),
                "exchange": p.exchange,
                "code": p.code,
                "name": name,
                "shares": p.shares,
                "cost": p.cost,
                "price": price,
                "quote_time": q.get("quote_time"),
                "received_at": q.get("received_at"),
                "provider": q.get("provider"),
                "estimate_time": q.get("estimate_time"),
                "valuation_status": "missing" if pos_value is None else "available",
                "open": q.get("open"),
                "high": q.get("high"),
                "low": q.get("low"),
                "pct": q.get("pct"),
                "change": q.get("change"),
                "preclose": preclose,
                "volume": volume,
                "amount": amount,
                "position_value": pos_value,
                "unreal_pnl": unreal_pnl,
                "unreal_pnl_pct": unreal_pnl_pct,
                "day_pnl": day_pnl,
                "day_pnl_pct": day_pnl_pct,
            }
        )

    missing = [r['symbol'] for r in rows if r['position_value'] is None]
    known_total_value = total_value
    if missing:
        total_value = None
    for r in rows:
        r['weight'] = None if total_value is None else (r['position_value'] / total_value * 100 if total_value else 0.0)

    upnl_total = None
    upnl_total_pct = None
    if upnl_count > 0 and upnl_count == active_count:
        upnl_total = known_value_for_cost - known_cost_basis
        upnl_total_pct = upnl_total / known_cost_basis * 100 if known_cost_basis else None

    dpnl_total = None
    dpnl_total_pct = None
    if known_prev_value > 0 and dpnl_count > 0 and dpnl_count == active_count:
        dpnl_total = known_today_value_for_prev - known_prev_value
        dpnl_total_pct = dpnl_total / known_prev_value * 100

    return {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "cash": cfg.cash,
        "total_value": total_value,
        "known_total_value": known_total_value,
        "missing_price_symbols": missing,
        "valuation_complete": not missing,
        "account_id": cfg.account_id,
        "active_count": active_count,
        "day_pnl": dpnl_total,
        "day_pnl_pct": dpnl_total_pct,
        "day_pnl_count": dpnl_count,
        "total_pnl": upnl_total,
        "total_pnl_pct": upnl_total_pct,
        "upnl_total": upnl_total,
        "upnl_total_pct": upnl_total_pct,
        "upnl_count": upnl_count,
        "dpnl_total": dpnl_total,
        "dpnl_total_pct": dpnl_total_pct,
        "dpnl_count": dpnl_count,
        "rt_volume_total": (rt_volume_total if rt_volume_count > 0 else None),
        "rt_amount_total": (rt_amount_total if rt_amount_count > 0 else None),
        "rt_volume_count": rt_volume_count,
        "rt_amount_count": rt_amount_count,
        "rows": rows,
    }
