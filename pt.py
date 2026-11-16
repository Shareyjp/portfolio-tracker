from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import math
import os
import re
import time
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dt_time, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode

import record_store

try:
    import requests
except ModuleNotFoundError as e:  # pragma: no cover
    raise SystemExit(
        "缺少依赖 requests。请先在本目录执行：pip install -r requirements.txt"
    ) from e

try:
    from rich import box
    from rich.console import Console, Group
    from rich.live import Live
    from rich.table import Table
except ModuleNotFoundError as e:  # pragma: no cover
    raise SystemExit(
        "缺少依赖 rich。请先在本目录执行：pip install -r requirements.txt"
    ) from e

console = Console()

# Dividend/value reference group; other equities keep MA5/10/30.
MA60_REFERENCE_SYMBOLS = frozenset({"SH512890", "SZ159263", "SH515180", "SH561580"})
MA60_REFERENCE_FIELDS = ("ma60_lower", "ma60", "ma60_upper")

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


@dataclass(frozen=True)
class Position:
    exchange: str  # SH / SZ
    code: str  # 6 digits
    shares: float
    cost: Optional[float] = None
    name: Optional[str] = None

    @property
    def symbol(self) -> str:
        return f"{self.exchange.upper()}{self.code}"


@dataclass(frozen=True)
class OffPosition:
    code: str  # 6 digits (fund code)
    shares: float
    cost: Optional[float] = None
    name: Optional[str] = None

    @property
    def symbol(self) -> str:
        return f"OF{self.code}"


@dataclass(frozen=True)
class PortfolioConfig:
    cash: float
    positions: List[Position]
    off_positions: List[OffPosition]


def _read_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_config(path: Path) -> PortfolioConfig:
    raw = _read_json(path)
    cash = float(raw.get("cash", 0) or 0)
    positions_raw = raw.get("positions", [])
    if not isinstance(positions_raw, list) or not positions_raw:
        raise ValueError("config.positions 不能为空（至少 1 个持仓）")

    positions: List[Position] = []
    for item in positions_raw:
        exchange = str(item.get("exchange", "")).upper().strip()
        code = str(item.get("code", "")).strip()
        if exchange not in {"SH", "SZ"}:
            raise ValueError(f"exchange 必须是 SH 或 SZ：{item}")
        if not (len(code) == 6 and code.isdigit()):
            raise ValueError(f"code 必须是 6 位数字：{item}")
        shares = float(item.get("shares", 0) or 0)
        cost = item.get("cost", None)
        cost_f = None if cost in (None, "", "null") else float(cost)
        name = item.get("name", None)
        positions.append(
            Position(exchange=exchange, code=code, shares=shares, cost=cost_f, name=name)
        )

    off_positions_raw = raw.get("off_positions", [])
    if not isinstance(off_positions_raw, list):
        raise ValueError("config.off_positions 必须是数组（可留空）")

    off_positions: List[OffPosition] = []
    for item in off_positions_raw:
        code = str(item.get("code", "")).strip()
        if not (len(code) == 6 and code.isdigit()):
            raise ValueError(f"off_positions.code 必须是 6 位数字：{item}")
        shares = float(item.get("shares", 0) or 0)
        cost = item.get("cost", None)
        cost_f = None if cost in (None, "", "null") else float(cost)
        name = item.get("name", None)
        off_positions.append(
            OffPosition(code=code, shares=shares, cost=cost_f, name=name)
        )

    return PortfolioConfig(cash=cash, positions=positions, off_positions=off_positions)


def _parse_weekday_token(value: Any) -> Optional[int]:
    s = str(value or "").strip().lower()
    if not s:
        return None

    mapping = {
        "mon": 0,
        "monday": 0,
        "tue": 1,
        "tues": 1,
        "tuesday": 1,
        "wed": 2,
        "wednesday": 2,
        "thu": 3,
        "thur": 3,
        "thurs": 3,
        "thursday": 3,
        "fri": 4,
        "friday": 4,
        "sat": 5,
        "saturday": 5,
        "sun": 6,
        "sunday": 6,
        "周一": 0,
        "周二": 1,
        "周三": 2,
        "周四": 3,
        "周五": 4,
        "周六": 5,
        "周日": 6,
        "周天": 6,
        "星期一": 0,
        "星期二": 1,
        "星期三": 2,
        "星期四": 3,
        "星期五": 4,
        "星期六": 5,
        "星期日": 6,
        "星期天": 6,
    }
    if s in mapping:
        return mapping[s]

    if s.isdigit():
        d = int(s)
        if 0 <= d <= 6:
            return d
        if 1 <= d <= 7:
            return (d - 1) % 7
    return None


def _calc_off_auto_add_amount(item: Dict[str, Any], td: date) -> Tuple[float, List[str], List[str]]:
    add_amount = 0.0
    reasons: List[str] = []
    warns: List[str] = []

    daily_add = _to_float(item.get("daily_add"))
    if daily_add is not None and daily_add > 0:
        add_amount += daily_add
        reasons.append(f"daily_add={daily_add:.2f}")

    weekly_add = _to_float(item.get("weekly_add"))
    if weekly_add is not None and weekly_add > 0:
        wd = _parse_weekday_token(item.get("weekly_day"))
        if wd is None:
            warns.append("weekly_add 未执行：weekly_day 缺失或无法识别")
        elif td.weekday() == wd:
            add_amount += weekly_add
            reasons.append(f"weekly_add={weekly_add:.2f}")

    if bool(item.get("dynamic_add")):
        warns.append("dynamic_add=true：该规则由平台决定，脚本暂不自动执行")

    return add_amount, reasons, warns


def _is_off_auto_add_skipped(item: Dict[str, Any], trade_date: str) -> bool:
    raw = item.get("skip_auto_add_trade_dates")
    if raw is None:
        return False
    if isinstance(raw, str):
        return trade_date in {s.strip() for s in raw.split(",") if s.strip()}
    if isinstance(raw, list):
        return trade_date in {str(s).strip() for s in raw if str(s).strip()}
    return False


def apply_off_auto_adds(
    cfg_path: Path,
    off_quotes: Dict[str, Dict[str, Any]],
    trade_date: str,
) -> Tuple[List[str], List[str], Optional[str]]:
    try:
        raw = _read_json(cfg_path)
    except Exception as e:
        return [], [], f"读取配置失败：{e}"

    items = raw.get("off_positions")
    if not isinstance(items, list) or not items:
        return [], [], None

    try:
        td = date.fromisoformat(str(trade_date))
    except Exception:
        return [], [], f"trade_date 非法：{trade_date}"

    changed = False
    done_msgs: List[str] = []
    warn_msgs: List[str] = []
    now_ts = datetime.now().astimezone().isoformat(timespec="seconds")

    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            continue

        symbol = f"OF{code}"
        last_done = str(item.get("_last_auto_add_trade_date") or "").strip()
        if last_done == trade_date:
            continue
        if _is_off_auto_add_skipped(item, trade_date):
            continue

        add_amount, reasons, warns = _calc_off_auto_add_amount(item, td)
        for w in warns:
            warn_msgs.append(f"{symbol} {w}")
        if add_amount <= 0:
            continue

        q = off_quotes.get(symbol) or {}
        price = _to_float(q.get("price"))
        if price is None or price <= 0:
            price = _to_float(q.get("preclose"))
        if price is None or price <= 0:
            warn_msgs.append(f"{symbol} 自动加仓跳过：无法获取价格")
            continue

        old_shares = _to_float(item.get("shares")) or 0.0
        old_cost = _to_float(item.get("cost"))

        add_shares = add_amount / price
        new_shares = old_shares + add_shares
        if new_shares <= 0:
            continue

        new_cost = old_cost
        if old_cost is not None and old_shares > 0:
            new_cost = (old_cost * old_shares + add_amount) / new_shares
        elif old_cost is None and old_shares <= 0:
            new_cost = price
        elif old_cost is not None and old_shares <= 0:
            new_cost = add_amount / new_shares

        item["shares"] = round(new_shares, 4)
        if new_cost is not None:
            item["cost"] = round(float(new_cost), 4)
        item["_last_auto_add_trade_date"] = trade_date
        item["_last_auto_add_amount"] = round(add_amount, 2)
        item["_last_auto_add_price"] = round(float(price), 4)
        item["_last_auto_add_ts"] = now_ts

        changed = True
        reason_text = "+".join(reasons) if reasons else "auto_add"
        done_msgs.append(
            f"{symbol} {reason_text} 金额={add_amount:.2f} 价格={price:.4f} "
            f"份额={old_shares:.4f}->{new_shares:.4f}"
        )

    if not changed:
        return [], warn_msgs, None

    try:
        record_store.backup_file(cfg_path, "before_auto_add")
        record_store.atomic_write(
            cfg_path, (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        )
    except Exception as e:
        return [], warn_msgs, f"写回配置失败：{e}"

    return done_msgs, warn_msgs, None


def _eastmoney_secid(position: Position) -> str:
    # Eastmoney secid: {market}.{code}, market: 1=SH, 0=SZ
    market = "1" if position.exchange.upper() == "SH" else "0"
    return f"{market}.{position.code}"


def fetch_quotes_eastmoney(positions: Iterable[Position]) -> Dict[str, Dict[str, Any]]:
    url = "https://push2.eastmoney.com/api/qt/ulist.np/get"
    secids = ",".join(_eastmoney_secid(p) for p in positions)
    params = {
        "fltt": 2,
        "invt": 2,
        "secids": secids,
        "fields": "f12,f13,f14,f2,f3,f4,f5,f6,f15,f16,f17,f18",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
    }
    headers = {"User-Agent": "Mozilla/5.0"}
    r = requests.get(url, params=params, headers=headers, timeout=10)
    r.raise_for_status()
    payload = r.json()
    diff = (payload.get("data") or {}).get("diff") or []
    out: Dict[str, Dict[str, Any]] = {}
    for item in diff:
        try:
            code = str(item.get("f12", "")).strip()
            name = item.get("f14", None)
            market_id = item.get("f13", None)
            exchange = "SH" if int(market_id) == 1 else "SZ"
            symbol = f"{exchange}{code}"
            out[symbol] = {
                "provider": "eastmoney",
                "exchange": exchange,
                "code": code,
                "name": name,
                "price": _to_float(item.get("f2")),
                "pct": _to_float(item.get("f3")),
                "change": _to_float(item.get("f4")),
                "volume": _to_float(item.get("f5")),
                "amount": _to_float(item.get("f6")),
                "high": _to_float(item.get("f15")),
                "low": _to_float(item.get("f16")),
                "open": _to_float(item.get("f17")),
                "preclose": _to_float(item.get("f18")),
            }
        except Exception:
            continue
    return out


def fetch_quotes_tencent(positions: Iterable[Position]) -> Dict[str, Dict[str, Any]]:
    # 腾讯简版接口：qt.gtimg.cn
    # 返回示例（字段可能变化）：v_s_sz159338="51~中证A500ETF~159338~1.226~0.001~0.08~12345~67890~...";
    symbols = []
    for p in positions:
        prefix = "sh" if p.exchange.upper() == "SH" else "sz"
        symbols.append(f"s_{prefix}{p.code}")

    url = "https://qt.gtimg.cn/q=" + ",".join(symbols)
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
    r = requests.get(url, headers=headers, timeout=10)
    r.raise_for_status()

    out: Dict[str, Dict[str, Any]] = {}
    for line in r.text.splitlines():
        line = line.strip()
        if not line.startswith("v_s_") or "=" not in line:
            continue
        left, right = line.split("=", 1)
        key = left.strip()
        raw = right.strip().strip(";").strip('"')
        parts = raw.split("~")
        if len(parts) < 6:
            continue

        # key: v_s_sh588200 or v_s_sz159338
        key2 = key.replace("v_s_", "")
        exchange = "SH" if key2.startswith("sh") else "SZ"
        code = key2[2:]

        name = parts[1] if len(parts) > 1 else None
        price = _to_float(parts[3] if len(parts) > 3 else None)
        change = _to_float(parts[4] if len(parts) > 4 else None)
        pct = _to_float(parts[5] if len(parts) > 5 else None)
        volume = _to_float(parts[6] if len(parts) > 6 else None)
        amount = _to_float(parts[7] if len(parts) > 7 else None)

        symbol = f"{exchange}{code}"
        out[symbol] = {
            "provider": "tencent",
            "exchange": exchange,
            "code": code,
            "name": name,
            "price": price,
            "pct": pct,
            "change": change,
            "volume": volume,
            "amount": amount,
        }
    return out


def fetch_quotes(
    positions: Iterable[Position], provider: str
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    positions_list = list(positions)

    def _missing_symbols(quotes: Dict[str, Dict[str, Any]]) -> List[str]:
        missing: List[str] = []
        for p in positions_list:
            q = quotes.get(p.symbol) or {}
            if _to_float(q.get("price")) is None:
                missing.append(p.symbol)
        return missing

    provider = provider.lower().strip()
    if provider not in {"auto", "eastmoney", "tencent"}:
        raise ValueError("provider 只能是 auto/eastmoney/tencent")

    if provider == "eastmoney":
        try:
            return fetch_quotes_eastmoney(positions_list), None
        except Exception as e:
            return {}, f"Eastmoney 拉取失败：{e}"

    if provider == "tencent":
        try:
            return fetch_quotes_tencent(positions_list), None
        except Exception as e:
            return {}, f"腾讯拉取失败：{e}"

    # auto: Eastmoney 优先；若漏部分标的，则用腾讯补齐缺失。
    eastmoney_error: Optional[Exception] = None
    eastmoney_quotes: Dict[str, Dict[str, Any]] = {}
    try:
        eastmoney_quotes = fetch_quotes_eastmoney(positions_list)
    except Exception as e:
        eastmoney_error = e

    if eastmoney_quotes:
        missing = _missing_symbols(eastmoney_quotes)
        if missing:
            missing_set = set(missing)
            missing_positions = [p for p in positions_list if p.symbol in missing_set]
            try:
                tencent_fill = fetch_quotes_tencent(missing_positions)
            except Exception:
                tencent_fill = {}
            for sym in missing:
                q = tencent_fill.get(sym)
                if q and _to_float(q.get("price")) is not None:
                    eastmoney_quotes[sym] = q
        return eastmoney_quotes, None

    try:
        return fetch_quotes_tencent(positions_list), None
    except Exception as e:
        errs = []
        if eastmoney_error is not None:
            errs.append(f"Eastmoney 拉取失败：{eastmoney_error}")
        errs.append(f"腾讯拉取失败：{e}")
        return {}, "auto 拉取失败；" + "；".join(errs)


def fetch_off_quotes_sina(
    off_positions: Iterable[OffPosition],
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    positions = list(off_positions)
    out: Dict[str, Dict[str, Any]] = {}
    errs: List[str] = []
    valid_positions = [
        p for p in positions if len(str(p.code or "").strip()) == 6 and str(p.code).isdigit()
    ]
    if not valid_positions:
        return out, errs

    url = "https://hq.sinajs.cn/list=" + ",".join(
        f"fu_{str(p.code).strip()}" for p in valid_positions
    )
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://finance.sina.com.cn/",
    }
    try:
        r = requests.get(url, headers=headers, timeout=10)
        r.raise_for_status()
        text = r.content.decode("gb18030", errors="replace")
    except Exception as e:
        return out, [f"新浪基金估值拉取失败：{e}"]

    raw_by_code = {
        code: raw
        for code, raw in re.findall(
            r'var\s+hq_str_fu_(\d{6})="([^"]*)"\s*;?', text
        )
    }
    today_cn = _now_cn().date().isoformat()
    for p in valid_positions:
        code = str(p.code).strip()
        raw = raw_by_code.get(code, "").strip()
        if not raw:
            errs.append(f"{code}: 新浪未提供盘中估值")
            continue
        parts = [part.strip() for part in raw.split(",")]
        if len(parts) < 8:
            errs.append(f"{code}: 新浪估值返回字段不足")
            continue

        est_price = _to_float(parts[2])
        nav_price = _to_float(parts[3])
        acc_nav = _to_float(parts[4])
        pct = _to_float(parts[6])
        est_date = parts[7]
        if est_price is None or est_date != today_cn:
            errs.append(f"{code}: 新浪估值不是当日数据")
            continue
        if pct is None and nav_price not in {None, 0}:
            pct = (est_price / nav_price - 1) * 100

        est_clock = parts[1] if len(parts) > 1 else ""
        out[p.symbol] = {
            "provider": "sina_fund_quote",
            "code": code,
            "name": (p.name or "").strip() or parts[0] or code,
            "price": est_price,
            "pct": pct,
            "change": (est_price - nav_price) if nav_price is not None else None,
            "preclose": nav_price,
            "price_source": "estimate_sina",
            "acc_nav": acc_nav,
            "estimate_time": f"{est_date} {est_clock}".strip(),
            "jzrq": None,
        }

    return out, errs


def fetch_off_quotes_eastmoney(
    off_positions: Iterable[OffPosition],
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    out: Dict[str, Dict[str, Any]] = {}
    errs: List[str] = []
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://fund.eastmoney.com/",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    def _fetch_confirmed_nav_from_f10(
        fund_code: str,
    ) -> Tuple[Optional[float], Optional[float], Optional[str], Optional[float]]:
        """
        Best-effort: fetch latest confirmed unit/cumulative NAV.
        Returns: (unit_nav, acc_nav, nav_date, prev_unit_nav)
        """
        # The legacy F10DataApi endpoint started returning an empty assignment in
        # July 2026. Prefer the replacement JSON endpoint and retain the HTML
        # parser below only as a compatibility fallback.
        api_url = "https://api.fund.eastmoney.com/f10/lsjz"
        api_params = {
            "fundCode": fund_code,
            "pageIndex": 1,
            "pageSize": 2,
            "startDate": "",
            "endDate": "",
        }
        try:
            r = requests.get(api_url, params=api_params, headers=headers, timeout=10)
            r.raise_for_status()
            payload = r.json()
            rows = ((payload.get("Data") or {}).get("LSJZList") or [])
            if rows:
                latest = rows[0] if isinstance(rows[0], dict) else {}
                unit = _to_float(latest.get("DWJZ"))
                if unit is not None:
                    acc = _to_float(latest.get("LJJZ"))
                    nav_date = str(latest.get("FSRQ") or "").strip() or None
                    prev_unit = None
                    if len(rows) > 1 and isinstance(rows[1], dict):
                        prev_unit = _to_float(rows[1].get("DWJZ"))
                    return unit, acc, nav_date, prev_unit
        except Exception:
            pass

        url = "https://fund.eastmoney.com/f10/F10DataApi.aspx"
        params = {
            "type": "lsjz",
            "code": fund_code,
            "page": 1,
            "per": 2,
            "sdate": "",
            "edate": "",
        }
        try:
            text = _http_get_text(url, params=params, headers=headers, timeout=10)
        except Exception:
            return None, None, None, None

        m = re.search(r"(<table[^>]*>.*?</table>)", text, flags=re.IGNORECASE | re.DOTALL)
        html_table = m.group(1) if m else text
        parser = _SimpleHTMLTableParser()
        try:
            parser.feed(html_table)
        except Exception:
            return None, None, None, None

        data_rows: List[List[str]] = []
        for row in parser.rows:
            if not row:
                continue
            td = str(row[0] or "").strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", td):
                data_rows.append(row)
        if not data_rows:
            return None, None, None, None

        r0 = data_rows[0]
        unit = _to_float(r0[1] if len(r0) > 1 else None)
        acc = _to_float(r0[2] if len(r0) > 2 else None)
        nav_date = str(r0[0]).strip() if r0 and r0[0] is not None else None

        prev_unit: Optional[float] = None
        if len(data_rows) > 1:
            r1 = data_rows[1]
            prev_unit = _to_float(r1[1] if len(r1) > 1 else None)
        return unit, acc, nav_date, prev_unit

    for p in off_positions:
        code = str(p.code or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            errs.append(f"{code or '-'}: 代码格式错误")
            continue

        # Add a timestamp query to reduce CDN stale-cache hits.
        url = f"https://fundgz.1234567.com.cn/js/{code}.js?rt={int(time.time() * 1000)}"
        try:
            r = requests.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            if "<html" in r.text[:500].lower():
                raise ValueError("基金盘中估值接口已下线（返回 HTML 页面）")
            payload = _parse_json_maybe_assignment(r.text)
            if not isinstance(payload, dict):
                raise ValueError("返回格式异常")

            nav_price = _to_float(payload.get("dwjz"))
            est_price = _to_float(payload.get("gsz"))
            est_time_raw = str(payload.get("gztime") or "").strip()
            est_date = ""
            m_est_date = re.search(r"(\d{4}-\d{2}-\d{2})", est_time_raw)
            if m_est_date:
                est_date = m_est_date.group(1)
            today_cn = _now_cn().date().isoformat()
            has_fresh_estimate = est_price is not None and est_date == today_cn

            jzrq = payload.get("jzrq")
            acc_nav: Optional[float] = None
            f10_unit: Optional[float] = None
            f10_prev: Optional[float] = None

            # 用户口径：当天估算值可用时优先用估算；否则回退确认净值。
            if has_fresh_estimate:
                price = est_price
                price_source = "estimate"
                preclose = nav_price
            else:
                # 当天没有新估算时，尽量用 F10 最新确认净值，避免显示过旧估算。
                f10_unit, f10_acc, f10_date, f10_prev = _fetch_confirmed_nav_from_f10(code)
                if f10_unit is not None:
                    nav_price = f10_unit
                    acc_nav = f10_acc
                    if f10_date:
                        jzrq = f10_date
                preclose = f10_prev if f10_prev is not None else nav_price
                if nav_price is not None:
                    price = nav_price
                    price_source = "nav_f10" if f10_unit is not None else "nav"
                else:
                    price = est_price
                    price_source = "estimate_stale" if est_price is not None else "none"

            pct = _to_float(payload.get("gszzl")) if str(price_source).startswith("estimate") else None
            change = None
            if price is not None and preclose is not None:
                change = float(price) - float(preclose)

            out[p.symbol] = {
                "provider": "eastmoney_fundgz",
                "code": code,
                "name": (p.name or "").strip() or payload.get("name") or code,
                "price": price,
                "pct": pct,
                "change": change,
                "preclose": preclose,
                "price_source": price_source,
                "acc_nav": acc_nav,
                "estimate_time": payload.get("gztime"),
                "jzrq": jzrq,
            }
        except Exception as e:
            # Fallback: if fundgz is unavailable (DNS/CDN issue), try F10 confirmed NAV.
            f10_unit, f10_acc, f10_date, f10_prev = _fetch_confirmed_nav_from_f10(code)
            if f10_unit is not None:
                preclose = f10_prev if f10_prev is not None else f10_unit
                out[p.symbol] = {
                    "provider": "eastmoney_f10_fallback",
                    "code": code,
                    "name": (p.name or "").strip() or code,
                    "price": f10_unit,
                    "pct": None,
                    "change": (f10_unit - preclose) if preclose is not None else None,
                    "preclose": preclose,
                    "price_source": "nav_f10",
                    "acc_nav": f10_acc,
                    "estimate_time": None,
                    "jzrq": f10_date,
                }
            else:
                errs.append(f"{code}: {e}")

    return out, errs


def fetch_off_quotes(
    off_positions: Iterable[OffPosition], provider: str
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    positions = list(off_positions)
    if not positions:
        return {}, None

    # 新浪提供盘中估值；缺失的基金（常见于 QDII）回退东财确认净值。
    out, _ = fetch_off_quotes_sina(positions)
    missing = [p for p in positions if p.symbol not in out]
    errs: List[str] = []
    if missing:
        nav_out, nav_errs = fetch_off_quotes_eastmoney(missing)
        out.update(nav_out)
        errs.extend(nav_errs)
    if errs and not out:
        head = "；".join(errs[:2])
        return {}, f"场外估值拉取失败：{head}"
    if errs:
        head = "；".join(errs[:2])
        return out, f"场外估值部分失败：{head}"
    return out, None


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
        price = _to_float(q.get("price"))
        preclose = _to_float(q.get("preclose"))
        config_name = (p.name or "").strip()
        name = config_name if config_name else (q.get("name") or "")
        pos_value = (p.shares * price) if (price is not None) else 0.0
        off_total_value += pos_value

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
                "nav_date": q.get("jzrq"),
            }
        )

    off_total_pnl = None
    off_total_pnl_pct = None
    if off_known_cost_basis > 0:
        off_total_pnl = off_known_value_for_cost - off_known_cost_basis
        off_total_pnl_pct = off_total_pnl / off_known_cost_basis * 100

    off_day_pnl = None
    off_day_pnl_pct = None
    if off_known_prev_value > 0:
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


def _to_float(x: Any) -> Optional[float]:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).strip()
    if not s or s in {"-", "None", "null"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_json_maybe_assignment(text: str) -> Any:
    s = text.strip()
    if not s:
        raise ValueError("empty response")
    if s.startswith("{") or s.startswith("["):
        return json.loads(s)
    # handle JSONP: callback({...}); or jQuery123({...})
    lb = s.find("{")
    rb = s.rfind("}")
    if 0 <= lb < rb:
        try:
            return json.loads(s[lb : rb + 1])
        except Exception:
            pass
    # handle: varname=...;
    if "=" in s:
        _, rhs = s.split("=", 1)
        rhs = rhs.strip().rstrip(";")
        return json.loads(rhs)
    raise ValueError("unrecognized response format")


def fetch_kline_eastmoney(
    position: Position, *, limit: int = 120, fqt: int = 1
) -> List[Tuple[str, float]]:
    # Eastmoney K-line: push2his.eastmoney.com
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = {
        "secid": _eastmoney_secid(position),
        "klt": 101,  # day
        "fqt": int(fqt),  # 0=none, 1=qfq, 2=hfq
        "beg": 0,
        "end": 20500101,
        "lmt": int(limit),
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55",
        "ut": "fa5fd1943c7b386f172d6893dbfba10b",
    }
    headers = {"User-Agent": "Mozilla/5.0"}
    r = requests.get(url, params=params, headers=headers, timeout=10)
    r.raise_for_status()
    payload = r.json()
    data = payload.get("data") or {}
    kline = data.get("klines") or data.get("kline") or []
    out: List[Tuple[str, float]] = []
    for item in kline:
        if not isinstance(item, str):
            continue
        parts = item.split(",")
        if len(parts) < 3:
            continue
        td = parts[0].strip()
        close = _to_float(parts[2])
        if not td or close is None:
            continue
        out.append((td, float(close)))
    if not out:
        raise ValueError("东方财富历史K线为空")
    return out


def fetch_kline_tencent(position: Position, *, limit: int = 120) -> List[Tuple[str, float]]:
    # 腾讯 K 线：web.ifzq.gtimg.cn
    prefix = "sh" if position.exchange.upper() == "SH" else "sz"
    symbol = f"{prefix}{position.code}"
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    params = {
        "_var": "pt_kline",
        "param": f"{symbol},day,,,{int(limit)},qfq",
    }
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
    r = requests.get(url, params=params, headers=headers, timeout=10)
    r.raise_for_status()
    payload = _parse_json_maybe_assignment(r.text)
    data = (payload.get("data") or {}).get(symbol) or {}
    series = data.get("qfqday") or data.get("day") or []
    out: List[Tuple[str, float]] = []
    for row in series:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        td = str(row[0]).strip()
        close = _to_float(row[2])
        if not td or close is None:
            continue
        out.append((td, float(close)))
    if not out:
        raise ValueError("腾讯历史K线为空")
    return out


def fetch_kline(
    position: Position, provider: str, *, limit: int = 120
) -> Tuple[List[Tuple[str, float]], Optional[str]]:
    provider = provider.lower().strip()
    if provider not in {"auto", "eastmoney", "tencent"}:
        raise ValueError("provider 只能是 auto/eastmoney/tencent")

    em_err: Optional[Exception] = None
    if provider in {"eastmoney", "auto"}:
        try:
            return fetch_kline_eastmoney(position, limit=limit), None
        except Exception as e:
            em_err = e
            if provider == "eastmoney":
                return [], f"Eastmoney K 线拉取失败：{e}"

    try:
        return fetch_kline_tencent(position, limit=limit), None
    except Exception as e:
        if provider == "tencent":
            return [], f"腾讯 K 线拉取失败：{e}"
        errs = []
        if em_err is not None:
            errs.append(f"Eastmoney K 线拉取失败：{em_err}")
        errs.append(f"腾讯 K 线拉取失败：{e}")
        return [], "auto K 线拉取失败；" + "；".join(errs)


def _http_cache_key(url: str, params: Optional[Dict[str, Any]]) -> str:
    normalized = url
    if params:
        items = []
        for k in sorted(params.keys()):
            v = params.get(k)
            if v is None:
                continue
            items.append((str(k), str(v)))
        normalized += "?" + urlencode(items)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _count_cjk(s: str) -> int:
    return len(_CJK_RE.findall(s or ""))


def _maybe_fix_utf8_mojibake(text: str) -> str:
    """
    Fix common mojibake when UTF-8 bytes were decoded as latin-1.
    Example: '中' -> 'ä¸­'.
    This is best-effort and only applied when it *increases* CJK chars.
    """
    s = str(text or "")
    if not s:
        return s
    before = _count_cjk(s)
    try:
        fixed = s.encode("latin-1").decode("utf-8", errors="replace")
    except Exception:
        return s
    after = _count_cjk(fixed)
    # Only apply when it increases CJK characters (common for CN pages).
    if after > before and after >= 2:
        return fixed
    return s


def _http_get_text(
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 10,
    cache_dir: Optional[Path] = None,
    cache_ttl_sec: int = 3600,
    offline: bool = False,
) -> str:
    cache_path: Optional[Path] = None
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        key = _http_cache_key(url, params)
        cache_path = cache_dir / f"{key}.json"
        if cache_path.exists():
            try:
                payload = _read_json(cache_path)
                ts = float(payload.get("ts") or 0)
                if offline or (time.time() - ts) <= float(cache_ttl_sec):
                    return _maybe_fix_utf8_mojibake(str(payload.get("text") or ""))
            except Exception:
                pass
        if offline:
            raise RuntimeError(f"offline 且无可用缓存：{url}")

    r = requests.get(url, params=params, headers=headers, timeout=timeout)
    r.raise_for_status()
    content = r.content
    encodings: List[str] = []
    ct = str(r.headers.get("Content-Type") or "")
    m = re.search(r"charset=([A-Za-z0-9_\\-]+)", ct, flags=re.IGNORECASE)
    if m:
        encodings.append(m.group(1).strip())
    if getattr(r, "encoding", None):
        encodings.append(str(r.encoding))
    if getattr(r, "apparent_encoding", None):
        encodings.append(str(r.apparent_encoding))
    for enc in ("utf-8", "gb18030", "gbk", "gb2312"):
        if enc not in encodings:
            encodings.append(enc)

    text: Optional[str] = None
    for enc in encodings:
        if not enc:
            continue
        try:
            text = content.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        text = content.decode("utf-8", errors="replace")
    text = _maybe_fix_utf8_mojibake(text)

    if cache_path is not None:
        try:
            cache_path.write_text(
                json.dumps({"ts": time.time(), "text": text}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

    return text


def _extract_js_string_field(text: str, field: str) -> Optional[str]:
    s = text.strip()
    needle = field.strip() + ":"
    idx = s.find(needle)
    if idx < 0:
        return None
    i = idx + len(needle)
    while i < len(s) and s[i].isspace():
        i += 1
    if i >= len(s) or s[i] not in {"'", '"'}:
        return None
    quote = s[i]
    i += 1
    raw_buf: List[str] = []
    while i < len(s):
        ch = s[i]
        if ch == "\\":
            # keep escapes in raw; ensure we don't prematurely treat an escaped quote as end
            if i + 1 >= len(s):
                raw_buf.append("\\")
                i += 1
                continue
            raw_buf.append("\\")
            raw_buf.append(s[i + 1])
            i += 2
            continue
        if ch == quote:
            raw = "".join(raw_buf)
            return _js_string_unescape(raw)
        raw_buf.append(ch)
        i += 1
    return None


def _js_string_unescape(raw: str) -> str:
    """
    Best-effort unescape for JS string literals.
    Important: do NOT run unicode_escape on the whole string, otherwise UTF-8
    characters become mojibake (e.g. '中' -> 'ä¸­').
    """
    s = str(raw or "")
    out: List[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            out.append("\\")
            break
        esc = s[i]
        i += 1
        if esc == "u" and i + 4 <= n:
            hex4 = s[i : i + 4]
            if all(c in "0123456789abcdefABCDEF" for c in hex4):
                out.append(chr(int(hex4, 16)))
                i += 4
                continue
            out.append("u")
            continue
        if esc == "x" and i + 2 <= n:
            hex2 = s[i : i + 2]
            if all(c in "0123456789abcdefABCDEF" for c in hex2):
                out.append(chr(int(hex2, 16)))
                i += 2
                continue
            out.append("x")
            continue
        mapping = {
            "\\": "\\",
            "/": "/",
            '"': '"',
            "'": "'",
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "b": "\b",
            "f": "\f",
            "v": "\v",
            "0": "\0",
        }
        out.append(mapping.get(esc, esc))
    return "".join(out)


class _SimpleHTMLTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_tr = False
        self._in_cell = False
        self._cell_buf: List[str] = []
        self._row: List[str] = []
        self.rows: List[List[str]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._in_tr = True
            self._row = []
        elif t in {"td", "th"} and self._in_tr:
            self._in_cell = True
            self._cell_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"td", "th"} and self._in_cell:
            cell_text = html.unescape("".join(self._cell_buf).strip())
            self._row.append(cell_text)
            self._in_cell = False
        elif t == "tr" and self._in_tr:
            if self._row:
                self.rows.append(self._row)
            self._in_tr = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_buf.append(data)


def fetch_fund_top_holdings_eastmoney(
    fund_code: str,
    *,
    top: int = 10,
    cache_dir: Optional[Path] = None,
    offline: bool = False,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Fetch ETF/Fund top holdings (jjcc) from Eastmoney fundf10.
    Note: This uses a public, unofficial endpoint that may change.
    """
    code = str(fund_code).strip()
    if not (len(code) == 6 and code.isdigit()):
        return [], f"fund_code 必须是 6 位数字：{fund_code}"

    url = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"
    params = {"type": "jjcc", "code": code, "topline": int(top), "year": "", "month": ""}
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}
    try:
        text = _http_get_text(
            url,
            params=params,
            headers=headers,
            timeout=10,
            cache_dir=cache_dir,
            cache_ttl_sec=6 * 3600,
            offline=offline,
        )
    except Exception as e:
        return [], f"拉取基金持仓失败：{e}"

    content = _extract_js_string_field(text, "content")
    if not content:
        return [], "解析基金持仓失败：未找到 content 字段（接口可能变更）"

    parser = _SimpleHTMLTableParser()
    try:
        parser.feed(content)
    except Exception:
        return [], "解析基金持仓失败：HTML 解析错误（接口可能变更）"

    holdings: List[Dict[str, Any]] = []
    code_re = re.compile(r"\b(\d{6})\b")
    pct_re = re.compile(r"([0-9]+(?:\.[0-9]+)?)%")

    for row in parser.rows:
        if len(holdings) >= int(top):
            break
        if not row:
            continue
        code_idx = None
        stock_code = None
        for idx, cell in enumerate(row):
            m = code_re.search(str(cell or ""))
            if m:
                stock_code = m.group(1)
                code_idx = idx
                break
        if not stock_code or code_idx is None:
            continue
        stock_name = ""
        if code_idx + 1 < len(row):
            stock_name = str(row[code_idx + 1] or "").strip()

        ratio = None
        for cell in row[code_idx + 2 :]:
            m = pct_re.search(str(cell or ""))
            if m:
                ratio = _to_float(m.group(1))
                break

        holdings.append(
            {"stock_code": stock_code, "stock_name": stock_name, "ratio_pct": ratio}
        )

    if not holdings:
        return [], "解析基金持仓失败：未解析到任何成分股（接口可能变更）"

    return holdings, None


def _guess_a_share_exchange(code: str) -> str:
    c = str(code).strip()
    if not (len(c) == 6 and c.isdigit()):
        return "SZ"
    # heuristic: 6/9 -> SH; others -> SZ
    return "SH" if c[0] in {"6", "9"} else "SZ"


def _parse_notice_date(s: Any) -> Optional[str]:
    if s is None:
        return None
    raw = str(s).strip()
    if not raw:
        return None
    # common formats: YYYY-MM-DD or YYYY-MM-DD HH:MM:SS
    try:
        d = date.fromisoformat(raw[:10])
        return d.isoformat()
    except Exception:
        return None


def fetch_stock_announcements_eastmoney(
    exchange: str,
    stock_code: str,
    *,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    page_size: int = 30,
    cache_dir: Optional[Path] = None,
    offline: bool = False,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Fetch stock announcements from Eastmoney (np-anotice-stock).
    This endpoint is unofficial and may change; errors are returned as strings.
    """
    ex = str(exchange).upper().strip()
    code = str(stock_code).strip()
    if ex not in {"SH", "SZ"}:
        return [], f"exchange 必须是 SH 或 SZ：{exchange}"
    if not (len(code) == 6 and code.isdigit()):
        return [], f"stock_code 必须是 6 位数字：{stock_code}"

    url = "https://np-anotice-stock.eastmoney.com/api/security/ann"
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}

    def _extract_codes(it: Dict[str, Any]) -> List[str]:
        out: List[str] = []
        codes = it.get("codes")
        if isinstance(codes, list):
            for c in codes:
                if isinstance(c, dict):
                    v = c.get("stock_code") or c.get("stockCode") or c.get("code")
                    s = str(v or "").strip()
                    if len(s) == 6 and s.isdigit():
                        out.append(s)
                elif isinstance(c, str):
                    s = c.strip()
                    if len(s) == 6 and s.isdigit():
                        out.append(s)
        for k in ("stock_code", "stockCode", "security_code", "securityCode", "code"):
            s = str(it.get(k) or "").strip()
            m = re.search(r"\b(\d{6})\b", s)
            if m:
                out.append(m.group(1))
        # de-dup, keep order
        seen: set[str] = set()
        uniq: List[str] = []
        for x in out:
            if x not in seen:
                seen.add(x)
                uniq.append(x)
        return uniq

    def _fetch(stock_list: str) -> Tuple[List[Dict[str, Any]], int, int, Optional[str]]:
        params = {
            "sr": -1,
            "page_size": int(page_size),
            "page_index": 1,
            "ann_type": "A",
            "client_source": "web",
            "stock_list": stock_list,
            "f_node": 0,
            "s_node": 0,
        }
        if begin_date:
            params["begin_time"] = str(begin_date).strip()
        if end_date:
            params["end_time"] = str(end_date).strip()
        try:
            text = _http_get_text(
                url,
                params=params,
                headers=headers,
                timeout=10,
                cache_dir=cache_dir,
                cache_ttl_sec=10 * 60,
                offline=offline,
            )
        except Exception as e:
            return [], 0, 0, f"拉取公告失败：{e}"

        try:
            payload = _parse_json_maybe_assignment(text)
        except Exception as e:
            return [], 0, 0, f"公告返回非 JSON：{e}"

        data = payload.get("data") if isinstance(payload, dict) else None
        items: Any = []
        if isinstance(data, dict):
            items = data.get("list") or data.get("data") or []
        if not isinstance(items, list):
            items = []

        out: List[Dict[str, Any]] = []
        match = 0
        total = 0
        verifiable = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            total += 1
            codes = _extract_codes(it)
            if not codes:
                # If we can't verify which stock the item belongs to, skip to avoid mis-attribution.
                continue
            verifiable += 1
            if code not in codes:
                continue
            match += 1

            title = str(it.get("title") or it.get("notice_title") or "").strip()
            if not title:
                continue
            d = _parse_notice_date(
                it.get("notice_date") or it.get("display_time") or it.get("date")
            )
            if not d:
                continue
            out.append(
                {
                    "date": d,
                    "title": title,
                    "art_code": it.get("art_code")
                    or it.get("artCode")
                    or it.get("infoCode"),
                    "url": it.get("url") or "",
                }
            )
        if total > 0 and verifiable == 0:
            return [], 0, total, "公告结果缺少 codes 字段，无法校验股票代码（接口可能变更）"
        if total > 0 and verifiable > 0 and match == 0:
            return [], 0, total, "公告结果未匹配到目标股票（可能 stock_list 格式变更）"
        return out, match, total, None

    # Eastmoney sometimes changes `stock_list` format. Try a few commonly used variants.
    market = "1" if ex == "SH" else "0"
    candidates = [code, f"{ex}{code}", f"{market}.{code}"]
    last_err: Optional[str] = None
    best: Tuple[List[Dict[str, Any]], int, int] = ([], 0, 0)
    for stock_list in candidates:
        out, match, total, err = _fetch(stock_list)
        if err:
            last_err = err
            continue
        if match > best[1] or (match == best[1] and total > best[2]):
            best = (out, match, total)
        # If we can confirm matches, return immediately.
        if match > 0:
            return out, None

    if best[0]:
        return best[0], None
    return [], last_err


def fetch_news_search_eastmoney(
    keyword: str,
    *,
    page_index: int = 1,
    page_size: int = 30,
    cache_dir: Optional[Path] = None,
    offline: bool = False,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Fetch news search results from Eastmoney search API (JSONP).
    """
    kw = str(keyword).strip()
    if not kw:
        return [], "keyword 不能为空"

    url = "https://search-api-web.eastmoney.com/search/jsonp"
    payload = {
        "uid": "",
        "keyword": kw,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {
            "cmsArticleWebOld": {
                "searchScope": "default",
                "sort": "default",
                "pageIndex": int(page_index),
                "pageSize": int(page_size),
                "preTag": "<em>",
                "postTag": "</em>",
            }
        },
    }
    params = {
        "cb": "pt_cb",
        "param": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        "_": int(time.time() * 1000),
    }
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://so.eastmoney.com/"}
    try:
        text = _http_get_text(
            url,
            params=params,
            headers=headers,
            timeout=10,
            cache_dir=cache_dir,
            cache_ttl_sec=10 * 60,
            offline=offline,
        )
    except Exception as e:
        return [], f"拉取新闻搜索失败：{e}"

    results: List[Dict[str, Any]] = []
    try:
        data = _parse_json_maybe_assignment(text)
    except Exception as e:
        return [], f"新闻返回非 JSON：{e}"

    items: List[Any] = []
    if isinstance(data, dict):
        result = data.get("result")
        cms: Any = None
        if isinstance(result, dict):
            cms = (
                result.get("cmsArticleWebOld")
                or result.get("cmsArticleWeb")
                or result.get("cmsArticle")
            )
        elif isinstance(result, list):
            cms = result

        if isinstance(cms, list):
            items = cms
        elif isinstance(cms, dict):
            for k in ("data", "list", "items", "result"):
                v = cms.get(k)
                if isinstance(v, list):
                    items = v
                    break

    for it in items:
        if not isinstance(it, dict):
            continue
        title_raw = str(it.get("title") or "").strip()
        if not title_raw:
            continue
        # remove <em> highlighting tags
        title = re.sub(r"<[^>]+>", "", title_raw)
        title = html.unescape(title).strip()

        d = _parse_notice_date(it.get("date") or it.get("time") or it.get("publishTime"))
        if not d:
            continue

        url_v = str(it.get("url") or it.get("url_w") or it.get("webUrl") or "").strip()
        results.append({"date": d, "title": title, "url": url_v})

    if not results:
        return [], "未返回任何新闻结果（关键词可能过窄或接口变更）"
    return results, None


def _fmt_pct(x: Optional[float]) -> str:
    if x is None:
        return "-"
    return f"{x:+.2f}%"


def _fmt_num(x: Optional[float], digits: int = 3) -> str:
    if x is None:
        return "-"
    return f"{x:.{digits}f}"


def _fmt_signed(x: Optional[float], digits: int = 2) -> str:
    if x is None:
        return "-"
    return f"{x:+.{digits}f}"


def _off_value_label(rows: Iterable[Dict[str, Any]]) -> str:
    sources = [
        str(row.get("price_source") or "").strip()
        for row in rows
        if _to_float(row.get("price")) is not None
    ]
    if not sources:
        return "Off(nav)"
    estimate_flags = [source.startswith("estimate") for source in sources]
    if all(estimate_flags):
        return "Off(est)"
    if any(estimate_flags):
        return "Off(mix)"
    return "Off(nav)"


def _tier_text_588710(
    rows: Iterable[Dict[str, Any]],
    daily_records: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    symbol = "SH588710"
    cur: Optional[Dict[str, Any]] = None
    for row in rows:
        if str(row.get("symbol") or "").strip().upper() != symbol:
            continue
        cur = row
        break

    if not isinstance(cur, dict):
        return None

    price = _to_float(cur.get("price"))
    ma5 = _to_float(cur.get("ma5"))
    ma10 = _to_float(cur.get("ma10"))
    ma30 = _to_float(cur.get("ma30"))
    if price is None:
        return None

    recent_closes: List[float] = []
    if daily_records:
        close_series = _build_close_series_from_daily_records(daily_records)
        recent_closes = list(close_series.get(symbol, []))

    recent20 = recent_closes[-20:] if recent_closes else []
    recent40 = recent_closes[-40:] if recent_closes else []
    recent20_high = max(recent20) if recent20 else None
    recent40_low = min(recent40) if recent40 else None

    above_ma10 = ma10 is not None and price >= ma10
    above_ma30 = ma30 is not None and price >= ma30
    ma5_over_ma10 = ma5 is not None and ma10 is not None and ma5 >= ma10
    near_recent_high = (
        recent20_high is not None and price >= recent20_high * 0.995
    )
    off_recent_low = (
        recent40_low is not None and price >= recent40_low * 1.08
    )

    # Use the latest 1-2 months of closes to judge whether the move is a real
    # breakout, a repair inside the range, or a failed trend.
    if (
        above_ma30
        and (above_ma10 or ma5_over_ma10)
        and (near_recent_high or off_recent_low or recent20_high is None)
    ):
        return "588710: 第1档(重回强势)"
    if above_ma10 or (ma30 is not None and price >= ma30 * 0.985) or off_recent_low:
        return "588710: 第2档(震荡修复)"
    return "588710: 第3档(转弱防守)"


def _fmt_compact_num(x: Optional[float], digits: int = 2) -> str:
    if x is None:
        return "-"
    v = float(x)
    av = abs(v)
    if av >= 1e8:
        return f"{v / 1e8:.{digits}f}亿"
    if av >= 1e4:
        return f"{v / 1e4:.{digits}f}万"
    return f"{v:.{digits}f}"


def _sum_turnover_rows(rows: Iterable[Any]) -> Dict[str, Any]:
    volume_total = 0.0
    amount_total = 0.0
    volume_count = 0
    amount_count = 0

    for row in rows:
        if not isinstance(row, dict):
            continue
        vol = _to_float(row.get("volume"))
        amt = _to_float(row.get("amount"))
        if vol is not None:
            volume_total += float(vol)
            volume_count += 1
        if amt is not None:
            amount_total += float(amt)
            amount_count += 1

    return {
        "volume_total": (volume_total if volume_count > 0 else None),
        "amount_total": (amount_total if amount_count > 0 else None),
        "volume_count": volume_count,
        "amount_count": amount_count,
    }


def _metric_by_symbol(rows: Iterable[Any], field: str) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip()
        if not sym:
            continue
        out[sym] = _to_float(row.get(field))
    return out


def _pct_change(cur: Optional[float], base: Optional[float]) -> Optional[float]:
    if cur is None or base is None or base == 0:
        return None
    return (float(cur) / float(base) - 1.0) * 100.0


def _latest_record_before(
    records: List[Dict[str, Any]], trade_date: str
) -> Optional[Dict[str, Any]]:
    ref = str(trade_date or "").strip()
    if not ref:
        return None
    prev: Optional[Dict[str, Any]] = None
    for rec in records:
        td = str(rec.get("trade_date") or "").strip()
        if not td:
            continue
        if td < ref:
            prev = rec
        elif td >= ref:
            break
    return prev


def _turnover_from_record(record: Optional[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    if not isinstance(record, dict):
        return {"volume_total": None, "amount_total": None}

    vol = _to_float(record.get("volume_total"))
    amt = _to_float(record.get("amount_total"))

    if vol is None or amt is None:
        summed = _sum_turnover_rows(record.get("rows") or [])
        if vol is None:
            vol = _to_float(summed.get("volume_total"))
        if amt is None:
            amt = _to_float(summed.get("amount_total"))

    return {"volume_total": vol, "amount_total": amt}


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
        price = q.get("price")
        preclose = q.get("preclose")
        volume = _to_float(q.get("volume"))
        amount = _to_float(q.get("amount"))
        config_name = (p.name or "").strip()
        name = config_name if config_name else (q.get("name") or "")
        pos_value = (p.shares * price) if (price is not None) else 0.0
        total_value += pos_value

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
                "exchange": p.exchange,
                "code": p.code,
                "name": name,
                "shares": p.shares,
                "cost": p.cost,
                "price": price,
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

    for r in rows:
        r["weight"] = (r["position_value"] / total_value * 100) if total_value else 0.0

    upnl_total = None
    upnl_total_pct = None
    if known_cost_basis > 0:
        upnl_total = known_value_for_cost - known_cost_basis
        upnl_total_pct = upnl_total / known_cost_basis * 100

    dpnl_total = None
    dpnl_total_pct = None
    if known_prev_value > 0 and dpnl_count > 0:
        dpnl_total = known_today_value_for_prev - known_prev_value
        dpnl_total_pct = dpnl_total / known_prev_value * 100

    return {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "cash": cfg.cash,
        "total_value": total_value,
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


_PTD_MAGIC = "PTD1"


def _json_canonical_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _config_digest(cfg_path: Path) -> str:
    raw = _read_json(cfg_path)
    h = hashlib.sha256(_json_canonical_bytes(raw)).hexdigest()
    return h[:12]


def _trade_date_cn(ts: Optional[datetime] = None) -> str:
    if ts is None:
        ts = datetime.now().astimezone()
    if ZoneInfo is None:
        return ts.date().isoformat()
    return ts.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()


def _now_cn() -> datetime:
    ts = datetime.now().astimezone()
    if ZoneInfo is None:
        return ts
    return ts.astimezone(ZoneInfo("Asia/Shanghai"))


def _is_weekend(d: date) -> bool:
    return d.weekday() >= 5


def _last_weekday(d: date) -> date:
    while _is_weekend(d):
        d = d - timedelta(days=1)
    return d


def _prev_weekday(d: date) -> date:
    d = d - timedelta(days=1)
    return _last_weekday(d)


_CN_MARKET_OPEN = dt_time(9, 15)
_CN_MARKET_CLOSE_READY = dt_time(15, 5)


def _cn_market_open_window(ts_cn: datetime) -> bool:
    d = ts_cn.date()
    if _is_weekend(d):
        return False
    t = ts_cn.time()
    return _CN_MARKET_OPEN <= t < _CN_MARKET_CLOSE_READY


def _effective_trade_date_for_close(ts_cn: datetime) -> str:
    d = ts_cn.date()
    if _is_weekend(d):
        return _last_weekday(d).isoformat()
    if ts_cn.time() >= _CN_MARKET_CLOSE_READY:
        return d.isoformat()
    return _prev_weekday(d).isoformat()


def _is_weekend_trade_date(trade_date: str) -> bool:
    td = trade_date.strip()
    if not td:
        return False
    try:
        d = date.fromisoformat(td)
    except ValueError:
        return False
    return _is_weekend(d)


def encode_daily_record(record: Dict[str, Any], out_path: Optional[Path] = None) -> str:
    return record_store.encode_record(record, out_path)


def decode_daily_record(line: str) -> Dict[str, Any]:
    return record_store.decode_record(line)


def load_daily_records(in_path: Path) -> List[Dict[str, Any]]:
    return record_store.load_records(in_path)


def _parse_symbol_like(text: str) -> Tuple[str, str]:
    s = text.strip().upper()
    if not s:
        raise ValueError("symbol 不能为空")

    if "." in s and len(s) >= 9:
        # 159852.SZ / 588200.SH
        left, right = s.split(".", 1)
        code = left.strip()
        exchange = right.strip()
        if exchange in {"SH", "SZ"} and len(code) == 6 and code.isdigit():
            return exchange, code

    if s.startswith(("SH", "SZ")):
        exchange = s[:2]
        code = s[2:]
        if exchange in {"SH", "SZ"} and len(code) == 6 and code.isdigit():
            return exchange, code

    raise ValueError(f"无法解析 symbol：{text}（示例：SZ159852 或 159852.SZ）")


def _find_row_in_record(record: Dict[str, Any], symbol: str) -> Optional[Dict[str, Any]]:
    rows = record.get("rows") or []
    if not isinstance(rows, list):
        return None
    for r in rows:
        if isinstance(r, dict) and r.get("symbol") == symbol:
            return r
    return None


def _low_stats_from_daily_records(
    records: List[Dict[str, Any]], symbol: str, *, days: int
) -> Dict[str, Any]:
    points: List[Dict[str, Any]] = []
    for rec in records:
        td = rec.get("trade_date")
        if not td:
            continue
        row = _find_row_in_record(rec, symbol)
        if not row:
            continue
        close = _to_float(row.get("price"))
        if close is None:
            continue
        low = _to_float(row.get("low"))
        name = str(row.get("name") or "").strip()
        points.append({"trade_date": str(td), "close": close, "low": low, "name": name})

    if not points:
        raise ValueError(f"daily 记录里找不到 {symbol} 的收盘数据")

    use = points[-days:] if days > 0 else points
    last = use[-1]

    min_close = min(use, key=lambda x: x["close"])
    dist_to_close_low = (
        (last["close"] / min_close["close"] - 1) * 100 if min_close["close"] else None
    )

    low_points = [p for p in use if p.get("low") is not None]
    min_low = min(low_points, key=lambda x: x["low"]) if low_points else None
    dist_to_low_low = (
        (last["close"] / float(min_low["low"]) - 1) * 100
        if (min_low and float(min_low["low"]) > 0)
        else None
    )

    return {
        "symbol": symbol,
        "name": last.get("name") or "",
        "last_trade_date": last["trade_date"],
        "last_close": last["close"],
        "window_days": len(use),
        "total_days": len(points),
        "low_coverage_days": len(low_points),
        "min_close": min_close["close"],
        "min_close_trade_date": min_close["trade_date"],
        "dist_to_min_close_pct": dist_to_close_low,
        "min_low": None if min_low is None else float(min_low["low"]),
        "min_low_trade_date": None if min_low is None else min_low["trade_date"],
        "dist_to_min_low_pct": dist_to_low_low,
    }


def _build_close_series_from_daily_records(
    records: List[Dict[str, Any]],
) -> Dict[str, List[float]]:
    # symbol -> closes (chronological; assumes `records` already date-sorted)
    out: Dict[str, List[float]] = {}
    for rec in records:
        rows = rec.get("rows") or []
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            symbol = str(r.get("symbol") or "").strip()
            if not symbol:
                continue
            close = _to_float(r.get("price"))
            if close is None:
                continue
            out.setdefault(symbol, []).append(close)
    return out


def _sma(values: List[float], window: int) -> Optional[float]:
    if window <= 0:
        return None
    if len(values) < window:
        return None
    tail = values[-window:]
    return sum(tail) / float(window)


def ma60_reference_values(
    history: List[Tuple[str, float]], cutoff: str
) -> Dict[str, Any]:
    """Use 60 completed, distinct trading-day qfq closes, never a live quote."""
    by_date: Dict[str, float] = {}
    for raw_day, raw_close in history:
        day = date.fromisoformat(str(raw_day))
        if day.isoformat() > cutoff or _is_weekend(day):
            continue
        close = float(raw_close)
        if not math.isfinite(close) or close <= 0:
            raise ValueError(f"{day} 的前复权收盘价无效")
        by_date[day.isoformat()] = close
    points = sorted(by_date.items())
    value = _sma([close for _, close in points], 60)
    return {
        "ma60": value,
        "ma60_lower": None if value is None else value * 0.97,
        "ma60_upper": None if value is None else value * 1.05,
        "ma60_date": points[-1][0] if points else None,
        "ma60_adjustment": "qfq",
        "ma60_error": None if value is not None else f"完整日K不足60日（{len(points)}日）",
    }


_MA60_HISTORY_CACHE: Dict[
    Tuple[str, str, str, str], Tuple[float, List[Tuple[str, float]], Optional[str]]
] = {}


def attach_ma60_references(
    snapshot: Dict[str, Any], positions: Iterable[Position],
    *, provider: str = "auto", now: Optional[datetime] = None,
) -> None:
    """Attach the selected ETFs' references without using unadjusted account logs.

    Before 15:05 use the last completed session. Cache keys change on a new
    calendar day (qfq may change on ex-dividend day) and again after the close.
    """
    now = now or _now_cn()
    cutoff = _effective_trade_date_for_close(now)
    provider = provider.lower().strip()
    row_symbols = {r.get("symbol") for r in snapshot.get("rows") or []}
    selected = {p.symbol: p for p in positions
                if p.symbol in MA60_REFERENCE_SYMBOLS and p.symbol in row_symbols}
    if not selected:
        return

    def calculate(p: Position) -> Tuple[str, Dict[str, Any]]:
        key = (p.symbol, provider, now.date().isoformat(), cutoff)
        stamp = time.monotonic()
        cached = _MA60_HISTORY_CACHE.get(key)
        ttl = 60 if cached and cached[2] else 300
        if cached is not None and stamp - cached[0] < ttl:
            _, history, error = cached
        else:
            try:
                history, error = fetch_kline(p, provider, limit=125)
            except Exception as exc:
                history, error = [], str(exc)
            _MA60_HISTORY_CACHE[key] = (stamp, history, error)
        try:
            result = ma60_reference_values(history, cutoff)
        except (ValueError, TypeError, OverflowError) as exc:
            result = ma60_reference_values([], cutoff)
            error = str(exc)
        if error and result["ma60"] is None:
            result["ma60_error"] = f"前复权日K不可用：{error}"
        return p.symbol, result

    with ThreadPoolExecutor(max_workers=min(4, len(selected))) as pool:
        values = dict(pool.map(calculate, selected.values()))
    for row in snapshot.get("rows") or []:
        if row.get("symbol") in values:
            for field in ("ma5", "ma10", "ma30"):
                row.pop(field, None)
            row.update(values[row["symbol"]])


# Fund NAV history is shared by close/watch calls in one process. A short
# cache keeps live watch mode from requesting the same seven funds every tick.
_OFF_NAV_HISTORY_CACHE: Dict[
    str, Tuple[float, List[Tuple[str, float]], Optional[str]]
] = {}
_OFF_NAV_HISTORY_CACHE_TTL_SEC = 6 * 60 * 60


def _fund_nav_history_from_pingzhongdata(
    fund_code: str, *, limit: int = 120
) -> List[Tuple[str, float]]:
    """Fetch confirmed unit-NAV history from Eastmoney's public fund JS page."""
    code = str(fund_code or "").strip()
    if len(code) != 6 or not code.isdigit():
        raise ValueError(f"基金代码必须是6位数字：{fund_code}")

    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://fund.eastmoney.com/",
    }
    # The version query reduces stale CDN responses while still allowing the
    # caller-level cache above to control refresh frequency.
    r = requests.get(
        url,
        params={"v": int(time.time())},
        headers=headers,
        timeout=10,
    )
    r.raise_for_status()
    text = r.content.decode("utf-8", errors="replace")

    # Data_netWorthTrend is an array of {x: epoch-ms, y: unit NAV}. A non-greedy
    # match stops at the assignment terminator and avoids parsing unrelated JS.
    m = re.search(
        r"var\s+Data_netWorthTrend\s*=\s*(\[.*?\])\s*;",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m:
        raise ValueError("基金历史净值字段 Data_netWorthTrend 不存在")
    try:
        raw_rows = json.loads(m.group(1))
    except Exception as e:
        raise ValueError(f"基金历史净值解析失败：{e}") from e

    out_by_date: Dict[str, float] = {}
    for item in raw_rows if isinstance(raw_rows, list) else []:
        if not isinstance(item, dict):
            continue
        nav = _to_float(item.get("y"))
        stamp = _to_float(item.get("x"))
        if nav is None or stamp is None or nav <= 0:
            continue
        try:
            tz = ZoneInfo("Asia/Shanghai") if ZoneInfo is not None else None
            td = datetime.fromtimestamp(float(stamp) / 1000.0, tz=tz).date().isoformat()
        except Exception:
            continue
        out_by_date[td] = float(nav)

    rows = sorted(out_by_date.items())
    if limit > 0:
        rows = rows[-int(limit) :]
    if not rows:
        raise ValueError("基金历史净值为空")
    return rows


def _fetch_off_nav_history(
    position: OffPosition, *, limit: int = 120
) -> Tuple[List[Tuple[str, float]], Optional[str]]:
    """Return cached fund NAV history and a non-fatal error message."""
    code = str(position.code or "").strip()
    now = time.time()
    cached = _OFF_NAV_HISTORY_CACHE.get(code)
    if cached is not None:
        ts, rows, err = cached
        if now - ts <= _OFF_NAV_HISTORY_CACHE_TTL_SEC:
            return rows[-limit:] if limit > 0 else list(rows), err

    try:
        rows = _fund_nav_history_from_pingzhongdata(code, limit=max(120, limit))
        err = None
    except Exception as e:
        rows = []
        err = f"{code}: 场外历史净值拉取失败：{e}"
    _OFF_NAV_HISTORY_CACHE[code] = (now, rows, err)
    return rows[-limit:] if limit > 0 else list(rows), err


def _compute_off_mas(
    off_positions: Iterable[OffPosition],
    off_quotes: Dict[str, Dict[str, Any]],
    *,
    limit: int = 120,
) -> Tuple[Dict[str, Dict[str, Optional[float]]], List[str]]:
    """Compute MA5/10/30 for off-exchange funds from unit-NAV history."""
    out: Dict[str, Dict[str, Optional[float]]] = {}
    errors: List[str] = []
    for p in off_positions:
        history, err = _fetch_off_nav_history(p, limit=limit)
        if err:
            errors.append(err)
        q = off_quotes.get(p.symbol, {}) or {}
        price = _to_float(q.get("price"))
        if not history and price is None:
            out[p.symbol] = {"ma5": None, "ma10": None, "ma30": None}
            continue

        series = list(history)
        if price is not None:
            source = str(q.get("price_source") or "")
            # Intraday estimate belongs to today; confirmed NAV belongs to its
            # disclosed NAV date. Replace a same-day point, otherwise append.
            asof = (
                _now_cn().date().isoformat()
                if source.startswith("estimate")
                else str(q.get("jzrq") or "").strip()
            )
            if not asof:
                asof = _now_cn().date().isoformat()
            if series and series[-1][0] == asof:
                series[-1] = (asof, float(price))
            elif not series or asof > series[-1][0]:
                series.append((asof, float(price)))
            else:
                # A stale confirmed quote should still represent the latest
                # point available, without reordering historical observations.
                series[-1] = (series[-1][0], float(price))

        values = [value for _td, value in series]
        out[p.symbol] = {
            "ma5": _sma(values, 5),
            "ma10": _sma(values, 10),
            "ma30": _sma(values, 30),
        }
    return out, errors


def append_daily_log(out_path: Path, record: Dict[str, Any], *, force: bool) -> bool:
    return record_store.append_record(out_path, record, force=force)


def render_table(
    snapshot: Dict[str, Any],
    daily_records: Optional[List[Dict[str, Any]]] = None,
) -> Any:
    def _new_table(title: str, *, reference: bool = False) -> Table:
        t = Table(
            title=title,
            box=box.SIMPLE_HEAVY,
            expand=True,
            padding=(0, 1),
        )
        t.add_column("Symbol", style="cyan", no_wrap=True, min_width=8)
        t.add_column("Name", overflow="fold", ratio=4, min_width=16)
        t.add_column("Price", justify="right", min_width=7)
        t.add_column("Chg%", justify="right", min_width=7)
        t.add_column("Shares", justify="right", min_width=7)
        t.add_column("Value", justify="right", min_width=10)
        t.add_column("Weight", justify="right", min_width=7)
        t.add_column("UPnL", justify="right", min_width=10)
        t.add_column("UPnL%", justify="right", min_width=7)
        for label in (("MA60-3%", "MA60", "MA60+5%") if reference else ("MA5", "MA10", "MA30")):
            t.add_column(label, justify="right", min_width=7)
        if reference:
            t.add_column("AsOf", min_width=10)
        return t

    def _add_rows(t: Table, rows: List[Dict[str, Any]], *, reference: bool = False) -> None:
        for r in rows:
            upnl = r.get("unreal_pnl")
            upnl_pct = r.get("unreal_pnl_pct")
            weight = _to_float(r.get("weight"))
            weight_text = "-" if weight is None else f"{weight:.1f}%"
            cells = [
                r["symbol"],
                r.get("name", "") or "",
                _fmt_num(r.get("price"), 3),
                _fmt_pct(r.get("pct")),
                _fmt_num(r.get("shares"), 0),
                _fmt_num(r.get("position_value"), 2),
                weight_text,
                "-" if upnl is None else f"{upnl:+.2f}",
                "-" if upnl_pct is None else f"{upnl_pct:+.2f}%",
            ]
            fields = MA60_REFERENCE_FIELDS if reference else ("ma5", "ma10", "ma30")
            cells.extend(_fmt_num(r.get(field), 3) for field in fields)
            if reference:
                cells.append(str(r.get("ma60_date") or "-"))
            t.add_row(*cells)

    main_rows = sorted(
        list(snapshot.get("rows") or []),
        key=lambda x: _to_float(x.get("position_value")) or 0.0,
        reverse=True,
    )
    off_rows = sorted(
        list(snapshot.get("off_rows") or []),
        key=lambda x: _to_float(x.get("position_value")) or 0.0,
        reverse=True,
    )

    t = _new_table(f"Portfolio @ {snapshot['ts']}")
    reference_rows = [r for r in main_rows if r.get("symbol") in MA60_REFERENCE_SYMBOLS]
    _add_rows(t, [r for r in main_rows if r.get("symbol") not in MA60_REFERENCE_SYMBOLS])

    total_pnl = snapshot.get("total_pnl")
    total_pnl_pct = snapshot.get("total_pnl_pct")
    if total_pnl is None:
        total_pnl = snapshot.get("upnl_total")
    if total_pnl_pct is None:
        total_pnl_pct = snapshot.get("upnl_total_pct")

    day_pnl = snapshot.get("day_pnl")
    day_pnl_pct = snapshot.get("day_pnl_pct")
    if day_pnl is None:
        day_pnl = snapshot.get("dpnl_total")
    if day_pnl_pct is None:
        day_pnl_pct = snapshot.get("dpnl_total_pct")

    active_count = int(snapshot.get("active_count") or 0)
    upnl_count = int(snapshot.get("upnl_count") or 0)
    day_pnl_count = int(snapshot.get("day_pnl_count") or snapshot.get("dpnl_count") or 0)

    total_pnl_label = "TotalPnL"
    day_pnl_label = "DayPnL"
    if active_count:
        if 0 < upnl_count < active_count:
            total_pnl_label = f"TotalPnL({upnl_count}/{active_count})"
        if 0 < day_pnl_count < active_count:
            day_pnl_label = f"DayPnL({day_pnl_count}/{active_count})"

    t.caption = (
        f"Cash: {snapshot['cash']:.2f}   "
        f"Total: {snapshot['total_value']:.2f}   "
        f"{total_pnl_label}: {_fmt_signed(total_pnl, 2)} ({_fmt_pct(total_pnl_pct)})   "
        f"{day_pnl_label}: {_fmt_signed(day_pnl, 2)} ({_fmt_pct(day_pnl_pct)})"
    )
    tier_588710 = _tier_text_588710(main_rows, daily_records)
    if tier_588710:
        t.caption += f"   {tier_588710}"

    bm = snapshot.get("benchmark")
    if isinstance(bm, dict):
        bm_symbol = str(bm.get("symbol") or "").strip()
        if bm_symbol:
            bm_name = str(bm.get("name") or "").strip() or bm_symbol
            bm_price = _to_float(bm.get("price"))
            bm_pct = _to_float(bm.get("pct"))
            bm_change = _to_float(bm.get("change"))
            if bm_change is None:
                bm_preclose = _to_float(bm.get("preclose"))
                if bm_price is not None and bm_preclose is not None:
                    bm_change = bm_price - bm_preclose
            t.caption += (
                f"   {bm_name}: {_fmt_num(bm_price, 2)} "
                f"{_fmt_signed(bm_change, 2)} ({_fmt_pct(bm_pct)})"
            )
            bm_open = _to_float(bm.get("open"))
            bm_high = _to_float(bm.get("high"))
            bm_low = _to_float(bm.get("low"))
            if bm_open is not None or bm_high is not None or bm_low is not None:
                t.caption += (
                    f" O/H/L={_fmt_num(bm_open, 2)}/"
                    f"{_fmt_num(bm_high, 2)}/{_fmt_num(bm_low, 2)}"
                )

    tables = [t]
    if reference_rows:
        tref = _new_table("红利 / 价值参考", reference=True)
        _add_rows(tref, reference_rows, reference=True)
        tref.caption = "前复权最近60个完整交易日；盘中不含当日。仅作价格参考。"
        unavailable = [r["symbol"] for r in reference_rows if r.get("ma60") is None]
        if unavailable:
            tref.caption += " 数据不足或不可用：" + ", ".join(unavailable)
        tables.append(tref)

    off_total_value = _to_float(snapshot.get("off_total_value"))
    if off_rows:
        off_total_pnl = _to_float(snapshot.get("off_total_pnl"))
        off_total_pnl_pct = _to_float(snapshot.get("off_total_pnl_pct"))
        off_day_pnl = _to_float(snapshot.get("off_day_pnl"))
        off_day_pnl_pct = _to_float(snapshot.get("off_day_pnl_pct"))
        off_value_label = _off_value_label(off_rows)
        toff = _new_table(f"Portfolio @ {snapshot['ts']}")
        _add_rows(toff, off_rows)
        toff.caption = (
            f"{off_value_label}: {_fmt_num(off_total_value, 2)}"
            f"   OffPnL={_fmt_signed(off_total_pnl, 2)} ({_fmt_pct(off_total_pnl_pct)})"
            f"   OffDay={_fmt_signed(off_day_pnl, 2)} ({_fmt_pct(off_day_pnl_pct)})"
        )

        off_err = str(snapshot.get("off_error") or "").strip()
        if off_err:
            toff.caption += f"   OffWarn: {off_err}"
        off_ma_err = str(snapshot.get("off_ma_error") or "").strip()
        if off_ma_err:
            toff.caption += f"   OffMAWarn: {off_ma_err}"
        return Group(*tables, toff)

    off_err = str(snapshot.get("off_error") or "").strip()
    if off_err:
        t.caption += f"   OffWarn: {off_err}"
    off_ma_err = str(snapshot.get("off_ma_error") or "").strip()
    if off_ma_err:
        t.caption += f"   OffMAWarn: {off_ma_err}"
    return Group(*tables) if reference_rows else t


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def append_snapshot_csv(log_path: Path, snapshot: Dict[str, Any]) -> None:
    ensure_parent(log_path)
    exists = log_path.exists()
    fields = [
        "ts",
        "symbol",
        "name",
        "exchange",
        "code",
        "price",
        "pct",
        "shares",
        "position_value",
        "weight",
        "cost",
        "unreal_pnl",
        "unreal_pnl_pct",
        "cash",
        "total_value",
    ]

    with log_path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            w.writeheader()
        for r in snapshot["rows"]:
            w.writerow(
                {
                    "ts": snapshot["ts"],
                    "symbol": r["symbol"],
                    "name": r.get("name") or "",
                    "exchange": r.get("exchange") or "",
                    "code": r.get("code") or "",
                    "price": r.get("price"),
                    "pct": r.get("pct"),
                    "shares": r.get("shares"),
                    "position_value": r.get("position_value"),
                    "weight": r.get("weight"),
                    "cost": r.get("cost"),
                    "unreal_pnl": r.get("unreal_pnl"),
                    "unreal_pnl_pct": r.get("unreal_pnl_pct"),
                    "cash": snapshot["cash"],
                    "total_value": snapshot["total_value"],
                }
            )
        # also log a portfolio row for easy plotting
        w.writerow(
            {
                "ts": snapshot["ts"],
                "symbol": "PORTFOLIO",
                "name": "PORTFOLIO",
                "exchange": "",
                "code": "",
                "price": snapshot["total_value"],
                "pct": "",
                "shares": "",
                "position_value": snapshot["total_value"],
                "weight": 100.0,
                "cost": "",
                "unreal_pnl": "",
                "unreal_pnl_pct": "",
                "cash": snapshot["cash"],
                "total_value": snapshot["total_value"],
            }
        )


def cmd_close(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path)
    cash_override = getattr(args, "cash", None)
    if cash_override is not None:
        try:
            cfg = PortfolioConfig(
                cash=float(cash_override),
                positions=cfg.positions,
                off_positions=cfg.off_positions,
            )
        except Exception:
            console.print(f"[yellow]cash 参数解析失败，已忽略：{cash_override}[/yellow]")

    ts_cn = _now_cn()
    if _cn_market_open_window(ts_cn) and not bool(getattr(args, "allow_open", False)):
        if not args.quiet:
            console.print(
                f"[yellow]当前为交易时段（{ts_cn.strftime('%Y-%m-%d %H:%M %Z')}），"
                f"未写入 close 日快照。若确实要写入请加 --allow-open。[/yellow]"
            )
        return 0

    quotes, err = fetch_quotes(cfg.positions, provider=args.provider)
    if err:
        console.print(f"[red]{err}[/red]")
        return 2

    snapshot = compute_snapshot(cfg, quotes)
    off_quotes: Dict[str, Dict[str, Any]] = {}
    off_err: Optional[str] = None
    if cfg.off_positions:
        off_quotes, off_err = fetch_off_quotes(cfg.off_positions, provider=args.provider)
        off_ma_by_symbol, off_ma_errors = _compute_off_mas(
            cfg.off_positions, off_quotes, limit=120
        )
        attach_off_snapshot(snapshot, cfg, off_quotes, off_ma_by_symbol)
        if off_err:
            snapshot["off_error"] = off_err
        if off_ma_errors:
            snapshot["off_ma_error"] = "; ".join(off_ma_errors[:3])
    provider_used = None
    for q in quotes.values():
        provider_used = q.get("provider")
        if provider_used:
            break

    out_path = Path(args.out)
    trade_date = _effective_trade_date_for_close(ts_cn)

    try:
        existing_records = load_daily_records(out_path) if out_path.exists() else []
    except Exception:
        existing_records = []
    existing_by_date: Dict[str, Dict[str, Any]] = {}
    for r in existing_records:
        td = str(r.get("trade_date") or "").strip()
        if td:
            existing_by_date[td] = r
    existing_record = existing_by_date.get(trade_date)

    # Ordinary equities use MA5/10/30; selected ETFs use qfq MA60 references.
    rows = snapshot.get("rows") or []
    kline_errors: Dict[str, str] = {}
    if not bool(getattr(args, "no_ma", False)):
        ma_provider = str(getattr(args, "ma_provider", "auto") or "auto").strip().lower()
        ma_days = int(getattr(args, "ma_days", 60) or 60)
        if ma_days < 30:
            ma_days = 30

        prior_records = [
            r
            for r in existing_records
            if str(r.get("trade_date") or "") < trade_date
            and not _is_weekend_trade_date(str(r.get("trade_date") or ""))
        ]
        close_series_by_symbol = _build_close_series_from_daily_records(prior_records)
        pos_by_symbol = {p.symbol: p for p in cfg.positions}
        hist_cache: Dict[str, List[Tuple[str, float]]] = {}

        for r in rows:
            if not isinstance(r, dict):
                continue
            symbol = str(r.get("symbol") or "").strip()
            if symbol in MA60_REFERENCE_SYMBOLS:
                continue
            price = _to_float(r.get("price"))
            if not symbol or price is None:
                r["ma5"] = None
                r["ma10"] = None
                r["ma30"] = None
                continue

            series = list(close_series_by_symbol.get(symbol, [])) + [float(price)]

            # Need backfill only when not enough for MA30.
            if len(series) < 30:
                p = pos_by_symbol.get(symbol)
                if p is not None:
                    if symbol not in hist_cache:
                        hist, kerr = fetch_kline(p, ma_provider, limit=ma_days)
                        hist_cache[symbol] = hist
                        if kerr and not hist:
                            kline_errors[symbol] = str(kerr)
                    hist = hist_cache.get(symbol) or []
                    if hist:
                        hist_sorted = sorted(hist, key=lambda x: x[0])
                        hist_series = [c for _td, c in hist_sorted]
                        if hist_series:
                            # align latest close with today's recorded close
                            hist_series[-1] = float(price)
                            series = hist_series

            r["ma5"] = _sma(series, 5)
            r["ma10"] = _sma(series, 10)
            r["ma30"] = _sma(series, 30)

        attach_ma60_references(snapshot, cfg.positions, provider=ma_provider, now=ts_cn)
        for r in rows:
            if r.get("ma60_error"):
                kline_errors[r["symbol"]] = r["ma60_error"]

    # A real account close may supersede a market-only backfill. Otherwise an
    # automatic revision must add missing MA/turnover information.
    should_update = bool(existing_record and existing_record.get("market_data_only") is True)
    if existing_record is not None and not bool(args.force):
        prev_ma_by_symbol: Dict[str, Dict[str, Optional[float]]] = {}
        previous_rows = list(existing_record.get("rows") or [])
        previous_rows.extend(list(existing_record.get("off_rows") or []))
        for rr in previous_rows:
            if not isinstance(rr, dict):
                continue
            sym = str(rr.get("symbol") or "").strip()
            if not sym:
                continue
            prev_ma_by_symbol[sym] = {
                "ma5": _to_float(rr.get("ma5")),
                "ma10": _to_float(rr.get("ma10")),
                "ma30": _to_float(rr.get("ma30")),
                **{k: _to_float(rr.get(k)) for k in MA60_REFERENCE_FIELDS},
                "volume": _to_float(rr.get("volume")),
                "amount": _to_float(rr.get("amount")),
            }

        current_ma_rows = list(rows)
        current_ma_rows.extend(list(snapshot.get("off_rows") or []))
        for rr in current_ma_rows:
            if not isinstance(rr, dict):
                continue
            sym = str(rr.get("symbol") or "").strip()
            if not sym:
                continue
            cur = {
                "ma5": _to_float(rr.get("ma5")),
                "ma10": _to_float(rr.get("ma10")),
                "ma30": _to_float(rr.get("ma30")),
                **{k: _to_float(rr.get(k)) for k in MA60_REFERENCE_FIELDS},
                "volume": _to_float(rr.get("volume")),
                "amount": _to_float(rr.get("amount")),
            }
            prev = prev_ma_by_symbol.get(
                sym,
                {
                    "ma5": None,
                    "ma10": None,
                    "ma30": None,
                    "volume": None,
                    "amount": None,
                },
            )
            for k in ("ma5", "ma10", "ma30", *MA60_REFERENCE_FIELDS):
                if prev.get(k) is None and cur.get(k) is not None:
                    should_update = True
                    break
            if not should_update:
                for k in ("volume", "amount"):
                    pv = _to_float(prev.get(k))
                    cv = _to_float(cur.get(k))
                    if pv is None and cv is not None:
                        should_update = True
                        break
                    if pv is not None and cv is not None and cv > pv * 1.001:
                        should_update = True
                        break
            if should_update:
                break

    turnover = _sum_turnover_rows(rows)

    record = {
        "v": 1,
        "trade_date": trade_date,
        "ts": ts_cn.isoformat(timespec="seconds"),
        "provider_requested": str(args.provider),
        "provider_used": provider_used,
        "config_digest": _config_digest(cfg_path),
        "cash": snapshot.get("cash"),
        "total_value": snapshot.get("total_value"),
        "day_pnl": snapshot.get("day_pnl"),
        "day_pnl_pct": snapshot.get("day_pnl_pct"),
        "day_pnl_count": snapshot.get("day_pnl_count"),
        "active_count": snapshot.get("active_count"),
        "total_pnl": snapshot.get("total_pnl"),
        "total_pnl_pct": snapshot.get("total_pnl_pct"),
        "upnl_total": snapshot.get("upnl_total"),
        "upnl_total_pct": snapshot.get("upnl_total_pct"),
        "dpnl_total": snapshot.get("dpnl_total"),
        "dpnl_total_pct": snapshot.get("dpnl_total_pct"),
        "volume_total": turnover.get("volume_total"),
        "amount_total": turnover.get("amount_total"),
        "volume_count": turnover.get("volume_count"),
        "amount_count": turnover.get("amount_count"),
        "off_total_value": snapshot.get("off_total_value"),
        "off_total_pnl": snapshot.get("off_total_pnl"),
        "off_total_pnl_pct": snapshot.get("off_total_pnl_pct"),
        "off_day_pnl": snapshot.get("off_day_pnl"),
        "off_day_pnl_pct": snapshot.get("off_day_pnl_pct"),
        "off_rows": snapshot.get("off_rows") or [],
        "rows": rows,
    }

    try:
        written = append_daily_log(out_path, record, force=bool(args.force) or should_update)
    except Exception as e:
        console.print(f"[red]写入失败：{e}[/red]")
        return 2

    auto_add_msgs: List[str] = []
    auto_add_warns: List[str] = []
    if cfg.off_positions and not bool(getattr(args, "no_apply_off_add", False)):
        done, warns, auto_err = apply_off_auto_adds(cfg_path, off_quotes, trade_date)
        auto_add_msgs = done
        auto_add_warns = warns
        if auto_err:
            auto_add_warns.append(auto_err)

    if not written:
        if not args.quiet:
            console.print(
                f"[yellow]当天记录已存在（trade_date={record['trade_date']}），已跳过。"
                f"如需追加修订版本请加 --force。[/yellow]"
            )
            for msg in auto_add_msgs:
                console.print(f"[green]自动定投[/green] {msg}")
            if auto_add_warns:
                console.print(f"[yellow]自动定投提示[/yellow] {'; '.join(auto_add_warns)}")
            if kline_errors:
                msg = "; ".join(f"{k}: {v}" for k, v in list(kline_errors.items())[:3])
                console.print(f"[yellow]MA 回填失败（部分）：{msg}[/yellow]")
        return 0

    if not args.quiet:
        tv = record.get("total_value")
        day_pnl = record.get("day_pnl")
        day_pnl_pct = record.get("day_pnl_pct")
        if day_pnl is None:
            day_pnl = record.get("dpnl_total")
        if day_pnl_pct is None:
            day_pnl_pct = record.get("dpnl_total_pct")
        total_pnl = record.get("total_pnl")
        total_pnl_pct = record.get("total_pnl_pct")
        if total_pnl is None:
            total_pnl = record.get("upnl_total")
        if total_pnl_pct is None:
            total_pnl_pct = record.get("upnl_total_pct")

        def _f2(x: Any) -> str:
            return "-" if x is None else f"{float(x):.2f}"

        def _fs(x: Any) -> str:
            return "-" if x is None else f"{float(x):+.2f}"

        def _fp(x: Any) -> str:
            return "-" if x is None else f"{float(x):+.2f}%"

        status = "已更新" if (should_update and not bool(args.force)) else "已记录"
        off_total_value = _to_float(record.get("off_total_value"))
        off_total_pnl = _to_float(record.get("off_total_pnl"))
        off_total_pnl_pct = _to_float(record.get("off_total_pnl_pct"))
        console.print(
            f"[green]{status}[/green] trade_date={record['trade_date']}  "
            f"total={_f2(tv)}  "
            f"DayPnL={_fs(day_pnl)} ({_fp(day_pnl_pct)})  "
            f"TotalPnL={_fs(total_pnl)} ({_fp(total_pnl_pct)})  "
            f"-> {out_path}"
        )
        if off_total_value is not None and off_total_value > 0:
            off_value_label = _off_value_label(record.get("off_rows") or [])
            console.print(
                f"[dim]场外估值  {off_value_label}={_f2(off_total_value)}  "
                f"OffPnL={_fs(off_total_pnl)} ({_fp(off_total_pnl_pct)})[/dim]"
            )

        for msg in auto_add_msgs:
            console.print(f"[green]自动定投[/green] {msg}")
        if auto_add_warns:
            console.print(f"[yellow]自动定投提示[/yellow] {'; '.join(auto_add_warns)}")

        if kline_errors:
            msg = "; ".join(f"{k}: {v}" for k, v in list(kline_errors.items())[:3])
            console.print(f"[yellow]MA 回填失败（部分）：{msg}[/yellow]")

    return 0


def cmd_daily(args: argparse.Namespace) -> int:
    in_path = Path(args.file)
    if not in_path.exists():
        console.print(f"[red]找不到文件：{in_path}[/red]")
        return 2

    try:
        records = load_daily_records(in_path)
    except Exception as e:
        console.print(f"[red]读取失败：{e}[/red]")
        return 2

    if not records:
        console.print("[red]没有可解码的记录[/red]")
        return 2

    tail = int(args.tail)
    show = records[-tail:] if tail > 0 else records

    if args.json:
        for r in show:
            console.print_json(data=r)
        return 0

    from record_tools import daily_summary

    for r in show:
        td = r.get("trade_date") or "-"
        summary = daily_summary(r, 1)
        if r.get("market_data_only") is True:
            console.print(f"{td}  市场补录  " + summary["issues"], markup=False)
            continue
        tv = r.get("total_value")
        day_pnl = summary["holding_day_pnl_estimate"]
        day_pnl_pct = r.get("day_pnl_pct")
        if day_pnl_pct is None:
            day_pnl_pct = r.get("dpnl_total_pct")
        if day_pnl is None:
            day_pnl_pct = None
        total_pnl = r.get("total_pnl")
        total_pnl_pct = r.get("total_pnl_pct")
        if total_pnl is None:
            total_pnl = r.get("upnl_total")
        if total_pnl_pct is None:
            total_pnl_pct = r.get("upnl_total_pct")
        off_tv = _to_float(r.get("off_total_value"))
        off_pnl = _to_float(r.get("off_total_pnl"))
        off_pnl_pct = _to_float(r.get("off_total_pnl_pct"))
        off_value_label = _off_value_label(r.get("off_rows") or [])
        console.print(
            f"{td}  场内资产={_fmt_num(tv, 2)}  "
            f"持仓当日估算={_fmt_signed(day_pnl, 2)} ({_fmt_pct(day_pnl_pct)})  "
            f"浮盈亏={_fmt_signed(total_pnl, 2)} ({_fmt_pct(total_pnl_pct)})"
            + (
                ""
                if off_tv is None or off_tv <= 0
                else f"  {off_value_label}={_fmt_num(off_tv, 2)} OffPnL={_fmt_signed(off_pnl, 2)} ({_fmt_pct(off_pnl_pct)})"
            )
        )
        if summary["issues"]:
            console.print("  提示：" + summary["issues"], markup=False)

    return 0


def cmd_low(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))

    # Resolve targets
    targets: List[Tuple[str, str]] = []
    if args.all:
        for p in cfg.positions:
            targets.append((p.symbol, (p.name or "").strip()))
    else:
        code = (args.code or "").strip()
        symbol_arg = (args.symbol or "").strip()
        exchange_arg = (args.exchange or "").strip().upper()

        if symbol_arg:
            ex, c = _parse_symbol_like(symbol_arg)
            targets.append((f"{ex}{c}", ""))
        elif code:
            if not (len(code) == 6 and code.isdigit()):
                console.print(f"[red]code 必须是 6 位数字：{code}[/red]")
                return 2
            ex = exchange_arg if exchange_arg else ""
            if ex and ex not in {"SH", "SZ"}:
                console.print(f"[red]exchange 必须是 SH 或 SZ：{exchange_arg}[/red]")
                return 2
            if not ex:
                matches = [p for p in cfg.positions if p.code == code]
                if len(matches) == 1:
                    ex = matches[0].exchange
                elif len(matches) > 1:
                    console.print(
                        f"[red]code={code} 在配置里出现多次，请用 --exchange 指定 SH/SZ[/red]"
                    )
                    return 2
                else:
                    console.print(
                        f"[red]code={code} 不在配置里，请用 --symbol SZ{code} 指定[/red]"
                    )
                    return 2
            targets.append((f"{ex}{code}", ""))
        else:
            console.print("[red]请指定 --code/--symbol，或使用 --all[/red]")
            return 2

    in_path = Path(args.file)
    try:
        records = load_daily_records(in_path)
    except Exception as e:
        console.print(f"[red]读取失败：{e}[/red]")
        return 2
    records = [
        r for r in records if not _is_weekend_trade_date(str(r.get("trade_date") or ""))
    ]
    if not records:
        console.print(f"[red]没有可用记录：{in_path}[/red]")
        return 2

    days = int(args.days)
    if days <= 0:
        console.print("[red]days 必须 > 0[/red]")
        return 2

    t = Table(
        title=f"Low distance (last {days} trade days) from daily logs",
        box=box.SIMPLE_HEAVY,
        expand=True,
        padding=(0, 1),
    )
    t.add_column("Symbol", style="cyan", no_wrap=True, min_width=8)
    t.add_column("Last", justify="right", no_wrap=True, min_width=10)
    t.add_column("Close", justify="right", min_width=7)
    t.add_column("Low60", justify="right", min_width=14)
    t.add_column("Dist", justify="right", min_width=9)
    t.add_column("Src", justify="right", no_wrap=True, min_width=5)
    t.add_column("N", justify="right", no_wrap=True, min_width=5)

    any_warn = False
    for symbol, _cfg_name in targets:
        try:
            stats = _low_stats_from_daily_records(records, symbol, days=days)
        except Exception as e:
            console.print(f"[red]{symbol}：{e}[/red]")
            continue

        last_td = stats["last_trade_date"]
        last_close = stats["last_close"]

        min_low = stats.get("min_low")
        min_low_td = stats.get("min_low_trade_date")
        dist_low = stats.get("dist_to_min_low_pct")

        min_close = stats.get("min_close")
        min_close_td = stats.get("min_close_trade_date")
        dist_close = stats.get("dist_to_min_close_pct")

        n = int(stats.get("window_days") or 0)
        if n < days:
            any_warn = True
        low_cov = int(stats.get("low_coverage_days") or 0)

        def _v_date(v: Optional[float], td: Optional[str]) -> str:
            if v is None or not td:
                return "-"
            return f"{v:.3f} ({td})"

        # Prefer intraday low if recorded; otherwise fall back to close-based low.
        if min_low is not None and min_low_td and dist_low is not None:
            low_v = float(min_low)
            low_td = str(min_low_td)
            dist = dist_low
            src = "low" if low_cov == n else f"low{low_cov}/{n}"
        else:
            low_v = float(min_close)
            low_td = str(min_close_td)
            dist = dist_close
            src = "close"

        t.add_row(
            symbol,
            str(last_td),
            f"{float(last_close):.3f}",
            _v_date(low_v, low_td),
            _fmt_pct(dist),
            src,
            f"{n}/{days}",
        )

    if any_warn:
        t.caption = (
            f"提示：记录天数不足 {days} 天时，仅按现有 N 天计算。"
            f"（Src=close 表示未记录日内 low 字段，按收盘价口径计算）"
            f" daily file: {in_path}"
        )
    else:
        t.caption = (
            f"Src=close 表示未记录日内 low 字段，按收盘价口径计算。 daily file: {in_path}"
        )
    console.print(t)
    return 0


_EARN_KEYWORDS = [
    "业绩预告",
    "业绩快报",
    "业绩预增",
    "业绩预减",
    "业绩预亏",
    "业绩预盈",
    "年度报告",
    "季度报告",
    "半年度报告",
    "一季报",
    "三季报",
    "中报",
    "年报",
    "分红",
    "利润分配",
    "业绩说明会",
]


def _is_earnings_title(title: str) -> bool:
    t = str(title or "").replace(" ", "").strip()
    if not t:
        return False
    return any(k in t for k in _EARN_KEYWORDS)


def cmd_brief(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))

    days = int(getattr(args, "days", 7) or 7)
    if days <= 0:
        console.print("[red]--days 必须 > 0[/red]")
        return 2

    top = int(getattr(args, "top", 10) or 10)
    if top <= 0:
        console.print("[red]--top 必须 > 0[/red]")
        return 2

    scan = int(getattr(args, "scan", 6) or 6)
    if scan <= 0:
        scan = top

    n_ann = int(getattr(args, "ann", 3) or 3)
    n_earn = int(getattr(args, "earn", 3) or 3)
    n_news = int(getattr(args, "news", 3) or 3)

    cache_dir_raw = str(getattr(args, "cache_dir", "data/.pt_cache") or "").strip()
    no_cache = bool(getattr(args, "no_cache", False))
    offline = bool(getattr(args, "offline", False))
    cache_dir = None if (no_cache or not cache_dir_raw) else Path(cache_dir_raw)
    if offline and cache_dir is None:
        console.print("[red]--offline 需要启用缓存（不要传 --no-cache 且 --cache-dir 非空）[/red]")
        return 2

    now_cn = _now_cn()
    end_date = now_cn.date().isoformat()
    start_date = (now_cn.date() - timedelta(days=days - 1)).isoformat()
    console.print(f"[dim]简报区间：{start_date} ~ {end_date}（Asia/Shanghai）[/dim]")

    # Best-effort: fetch official ETF names for nicer display / keyword search.
    official_name_by_symbol: Dict[str, str] = {}
    try:
        quotes, qerr = fetch_quotes(cfg.positions, provider="auto")
        if not qerr:
            for p in cfg.positions:
                q = quotes.get(p.symbol, {})
                qn = str(q.get("name") or "").strip()
                if qn:
                    official_name_by_symbol[p.symbol] = qn
    except Exception:
        official_name_by_symbol = {}

    http_cache_dir = (cache_dir / "http") if cache_dir is not None else None

    for pos in cfg.positions:
        display_name = (pos.name or "").strip()
        official_name = official_name_by_symbol.get(pos.symbol, "").strip()
        header_name = display_name or official_name or pos.symbol
        if official_name and display_name and official_name != display_name:
            header_name = f"{display_name} / {official_name}"
        console.rule(f"{pos.symbol}  {header_name}")

        holdings, herr = fetch_fund_top_holdings_eastmoney(
            pos.code, top=top, cache_dir=http_cache_dir, offline=offline
        )
        if herr:
            console.print(f"[yellow]前{top}大成分股拉取失败：{herr}[/yellow]")
            continue

        ht = Table(title=f"前{top}大成分股（最新披露）", box=box.SIMPLE_HEAVY)
        ht.add_column("#", justify="right", no_wrap=True)
        ht.add_column("Code", style="cyan", no_wrap=True)
        ht.add_column("Name", overflow="fold", ratio=4)
        ht.add_column("Weight", justify="right", no_wrap=True)
        for idx, h in enumerate(holdings, start=1):
            ratio = _to_float(h.get("ratio_pct"))
            ht.add_row(
                str(idx),
                str(h.get("stock_code") or ""),
                str(h.get("stock_name") or ""),
                "-" if ratio is None else f"{ratio:.2f}%",
            )
        console.print(ht)

        # Scan announcements of (top) holdings to pick recent catalysts.
        scan_n = min(int(scan), len(holdings))
        ann_items: List[Dict[str, Any]] = []
        earn_items: List[Dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()
        ann_errs: List[str] = []

        for h in holdings[:scan_n]:
            stock_code = str(h.get("stock_code") or "").strip()
            stock_name = str(h.get("stock_name") or "").strip()
            if not stock_code:
                continue
            stock_ex = _guess_a_share_exchange(stock_code)
            items, aerr = fetch_stock_announcements_eastmoney(
                stock_ex,
                stock_code,
                begin_date=start_date,
                end_date=end_date,
                page_size=50,
                cache_dir=http_cache_dir,
                offline=offline,
            )
            if aerr:
                ann_errs.append(f"{stock_code}: {aerr}")
                continue

            for it in items:
                d = str(it.get("date") or "").strip()
                title = str(it.get("title") or "").strip()
                if not d or not title or d < start_date:
                    continue
                key = (d, stock_code, title)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                enriched = {
                    "date": d,
                    "title": title,
                    "stock_code": stock_code,
                    "stock_name": stock_name,
                }
                if _is_earnings_title(title):
                    earn_items.append(enriched)
                else:
                    ann_items.append(enriched)

            if len(ann_items) >= n_ann and len(earn_items) >= n_earn:
                break

        ann_items = sorted(ann_items, key=lambda x: (x["date"], x["title"]), reverse=True)
        earn_items = sorted(earn_items, key=lambda x: (x["date"], x["title"]), reverse=True)

        def _print_list(title: str, items: List[Dict[str, Any]], n: int) -> None:
            if int(n) <= 0:
                return
            console.print(f"[bold]{title}[/bold]")
            if not items:
                console.print("  - 无")
                return
            for it in items[: max(0, int(n))]:
                console.print(
                    f"  - {it['date']} [{it['stock_code']} {it['stock_name']}] {it['title']}"
                )

        _print_list(f"公司公告（近{days}天，Top {n_ann}）", ann_items, n_ann)
        _print_list(f"业绩相关（近{days}天，Top {n_earn}）", earn_items, n_earn)

        if ann_errs:
            console.print(
                "[dim]公告拉取失败（部分）："
                + "; ".join(ann_errs[:3])
                + ("..." if len(ann_errs) > 3 else "")
                + "[/dim]"
            )

        # Industry / policy news: best-effort keyword search
        if int(n_news) <= 0:
            continue
        kw = official_name or display_name
        kw = re.sub(r"ETF.*$", "", kw, flags=re.IGNORECASE).strip()
        kw = kw.replace("基金", "").strip()
        if kw:
            news_items, nerr = fetch_news_search_eastmoney(
                kw, page_size=40, cache_dir=http_cache_dir, offline=offline
            )
            if nerr:
                console.print(f"[yellow]产业新闻抓取失败（{kw}）：{nerr}[/yellow]")
            else:
                news_items = [
                    it
                    for it in news_items
                    if isinstance(it, dict)
                    and str(it.get("date") or "").strip()
                    and str(it.get("date") or "").strip() >= start_date
                ]
                news_items = sorted(
                    news_items, key=lambda x: (str(x.get("date") or ""), str(x.get("title") or "")), reverse=True
                )
                console.print(f"[bold]产业新闻（近{days}天，Top {n_news}，关键词：{kw}）[/bold]")
                if not news_items:
                    console.print("  - 无")
                else:
                    for it in news_items[: max(0, int(n_news))]:
                        console.print(f"  - {it.get('date')} {it.get('title')}")

    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    cash_override = getattr(args, "cash", None)
    if cash_override is not None:
        try:
            cfg = PortfolioConfig(
                cash=float(cash_override),
                positions=cfg.positions,
                off_positions=cfg.off_positions,
            )
        except Exception:
            console.print(f"[yellow]cash 参数解析失败，已忽略：{cash_override}[/yellow]")
    log_path = Path(args.log) if args.log else None
    daily_path = Path(args.daily) if str(getattr(args, "daily", "")).strip() else None

    benchmark_arg = str(getattr(args, "benchmark", "") or "").strip()
    benchmark_pos: Optional[Position] = None
    if benchmark_arg:
        try:
            ex, code = _parse_symbol_like(benchmark_arg)
            benchmark_pos = Position(exchange=ex, code=code, shares=0.0)
        except Exception as e:
            console.print(f"[yellow]benchmark 解析失败，已忽略：{e}[/yellow]")
            benchmark_pos = None

    daily_mtime: Optional[float] = None
    daily_records: List[Dict[str, Any]] = []
    close_series_by_symbol: Dict[str, List[float]] = {}
    last_ma_by_symbol: Dict[str, Dict[str, Optional[float]]] = {}
    prev_trade_date: str = ""
    prev_volume_total: Optional[float] = None
    prev_amount_total: Optional[float] = None

    def _reload_daily_if_needed() -> None:
        nonlocal daily_mtime, daily_records, close_series_by_symbol, last_ma_by_symbol
        nonlocal prev_trade_date, prev_volume_total, prev_amount_total
        if daily_path is None:
            daily_records = []
            close_series_by_symbol = {}
            last_ma_by_symbol = {}
            prev_trade_date = ""
            prev_volume_total = None
            prev_amount_total = None
            daily_mtime = None
            return
        try:
            if not daily_path.exists():
                daily_records = []
                close_series_by_symbol = {}
                last_ma_by_symbol = {}
                prev_trade_date = ""
                prev_volume_total = None
                prev_amount_total = None
                daily_mtime = None
                return
            mtime = float(daily_path.stat().st_mtime)
            if daily_mtime is None or mtime != daily_mtime:
                records = load_daily_records(daily_path)
                records = [
                    r
                    for r in records
                    if not _is_weekend_trade_date(str(r.get("trade_date") or ""))
                ]
                daily_records = records
                close_series_by_symbol = _build_close_series_from_daily_records(records)
                # Use last available (non-null) MA values per symbol; do NOT rely solely on the latest record,
                # since a single failed backfill may produce None and wipe the watch fallback.
                last_ma_by_symbol = {}
                for rec in reversed(records):
                    rows = rec.get("rows") or []
                    if not isinstance(rows, list):
                        continue
                    for rr in rows:
                        if not isinstance(rr, dict):
                            continue
                        sym = str(rr.get("symbol") or "").strip()
                        if not sym:
                            continue
                        cur = last_ma_by_symbol.get(sym)
                        if cur is None:
                            cur = {"ma5": None, "ma10": None, "ma30": None}
                            last_ma_by_symbol[sym] = cur
                        for k in ("ma5", "ma10", "ma30"):
                            if cur.get(k) is None:
                                v = _to_float(rr.get(k))
                                if v is not None:
                                    cur[k] = v

                today_trade_date = _trade_date_cn(_now_cn())
                prev_record = _latest_record_before(records, today_trade_date)
                if isinstance(prev_record, dict):
                    prev_trade_date = str(prev_record.get("trade_date") or "").strip()
                    prev_turnover = _turnover_from_record(prev_record)
                    prev_volume_total = _to_float(prev_turnover.get("volume_total"))
                    prev_amount_total = _to_float(prev_turnover.get("amount_total"))
                else:
                    prev_trade_date = ""
                    prev_volume_total = None
                    prev_amount_total = None

                daily_mtime = mtime
        except Exception:
            # MA 只是附加信息；读取失败不应影响看盘
            daily_records = []
            close_series_by_symbol = {}
            last_ma_by_symbol = {}
            prev_trade_date = ""
            prev_volume_total = None
            prev_amount_total = None
            daily_mtime = None

    def _one() -> Tuple[Optional[Table], Optional[str]]:
        _reload_daily_if_needed()
        fetch_positions: List[Position] = list(cfg.positions)
        if benchmark_pos is not None and all(p.symbol != benchmark_pos.symbol for p in fetch_positions):
            fetch_positions.append(benchmark_pos)

        quotes, err = fetch_quotes(fetch_positions, provider=args.provider)
        if err:
            return None, err
        snapshot = compute_snapshot(cfg, quotes)
        if cfg.off_positions:
            off_quotes, off_err = fetch_off_quotes(cfg.off_positions, provider=args.provider)
            off_ma_by_symbol, off_ma_errors = _compute_off_mas(
                cfg.off_positions, off_quotes, limit=120
            )
            attach_off_snapshot(snapshot, cfg, off_quotes, off_ma_by_symbol)
            if off_err:
                snapshot["off_error"] = off_err
            if off_ma_errors:
                snapshot["off_ma_error"] = "; ".join(off_ma_errors[:3])
        if benchmark_pos is not None:
            bq = quotes.get(benchmark_pos.symbol, {})
            snapshot["benchmark"] = {
                "symbol": benchmark_pos.symbol,
                "name": bq.get("name") or "",
                "price": bq.get("price"),
                "pct": bq.get("pct"),
                "change": bq.get("change"),
                "open": bq.get("open"),
                "high": bq.get("high"),
                "low": bq.get("low"),
                "preclose": bq.get("preclose"),
                "volume": bq.get("volume"),
                "amount": bq.get("amount"),
            }
        snapshot["prev_trade_date"] = prev_trade_date
        snapshot["prev_volume_total"] = prev_volume_total
        snapshot["prev_amount_total"] = prev_amount_total
        # attach MA values (based on close logs)
        for r in snapshot.get("rows") or []:
            if not isinstance(r, dict):
                continue
            sym = str(r.get("symbol") or "").strip()
            if sym in MA60_REFERENCE_SYMBOLS:
                continue
            closes = close_series_by_symbol.get(sym, [])
            fallback = last_ma_by_symbol.get(sym, {})

            ma5 = _sma(closes, 5)
            ma10 = _sma(closes, 10)
            ma30 = _sma(closes, 30)
            r["ma5"] = fallback.get("ma5") if ma5 is None else ma5
            r["ma10"] = fallback.get("ma10") if ma10 is None else ma10
            r["ma30"] = fallback.get("ma30") if ma30 is None else ma30
        attach_ma60_references(snapshot, cfg.positions, provider=args.provider)
        if log_path and not args.no_log:
            append_snapshot_csv(log_path, snapshot)
        return render_table(snapshot, daily_records), None

    if args.once:
        table, err = _one()
        if err:
            console.print(f"[red]{err}[/red]")
            return 2
        console.print(table)
        return 0

    with Live(console=console, refresh_per_second=4) as live:
        while True:
            try:
                table, err = _one()
                if err:
                    live.update(f"[red]{err}[/red]")
                else:
                    live.update(table)
                time.sleep(max(0.5, float(args.interval)))
            except KeyboardInterrupt:
                break
            except Exception as e:
                live.update(f"[red]错误：{e}[/red]")
                time.sleep(2)
    return 0


def cmd_plot(args: argparse.Namespace) -> int:
    import pandas as pd
    import matplotlib.pyplot as plt

    log_path = Path(args.log)
    if not log_path.exists():
        console.print(f"[red]找不到日志文件：{log_path}[/red]")
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    df = pd.read_csv(log_path)
    if df.empty:
        console.print("[red]日志为空[/red]")
        return 2

    df["ts"] = pd.to_datetime(df["ts"])

    # 1) Portfolio value
    p = df[df["symbol"] == "PORTFOLIO"].sort_values("ts")
    if not p.empty:
        plt.figure(figsize=(10, 4))
        plt.plot(p["ts"], p["total_value"], label="Total Value")
        plt.title("Portfolio Total Value")
        plt.xlabel("Time")
        plt.ylabel("CNY")
        plt.tight_layout()
        out1 = out_dir / "portfolio_value.png"
        plt.savefig(out1, dpi=160)
        plt.close()
        console.print(f"[green]已生成[/green] {out1}")

    # 2) Weights per symbol
    w = df[df["symbol"].ne("PORTFOLIO")].copy()
    if not w.empty:
        w = w.sort_values("ts")
        pivot = w.pivot_table(index="ts", columns="symbol", values="weight", aggfunc="last")
        plt.figure(figsize=(10, 5))
        for col in pivot.columns:
            plt.plot(pivot.index, pivot[col], label=col)
        plt.title("Weights (%)")
        plt.xlabel("Time")
        plt.ylabel("%")
        plt.legend(loc="upper left", fontsize=8, ncol=2)
        plt.tight_layout()
        out2 = out_dir / "weights.png"
        plt.savefig(out2, dpi=160)
        plt.close()
        console.print(f"[green]已生成[/green] {out2}")

    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pt.py", description="ETF 组合实时跟踪/记录/画图")
    sub = p.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("watch", help="实时展示并记录快照")
    w.add_argument("--config", default="portfolio.json", help="组合配置 JSON")
    w.add_argument("--provider", default="auto", help="auto/eastmoney/tencent")
    w.add_argument("--interval", type=float, default=5.0, help="轮询间隔（秒）")
    w.add_argument("--log", default="data/snapshots.csv", help="快照 CSV 路径")
    w.add_argument(
        "--daily",
        default=record_store.DEFAULT_DAILY,
        help="close 日志文件（用于计算 MA5/10/30；不存在则显示 -）",
    )
    w.add_argument(
        "--benchmark",
        default="",
        help="附加显示大盘指数（示例：SH000001 或 399001.SZ；留空则不显示）",
    )
    w.add_argument(
        "--cash",
        type=float,
        default=None,
        help="覆盖 config.cash（单位：CNY；不写则使用配置文件里的 cash）",
    )
    w.add_argument("--no-log", action="store_true", help="不写日志")
    w.add_argument("--once", action="store_true", help="只拉一次，不循环")
    w.set_defaults(func=cmd_watch)

    pl = sub.add_parser("plot", help="从快照 CSV 生成走势图")
    pl.add_argument("--log", default="data/snapshots.csv", help="快照 CSV")
    pl.add_argument("--out", default="charts", help="输出目录")
    pl.set_defaults(func=cmd_plot)

    c = sub.add_parser("close", help="收盘后记录可读日快照（JSONL）")
    c.add_argument("--config", default="portfolio.json", help="组合配置 JSON")
    c.add_argument("--provider", default="auto", help="auto/eastmoney/tencent")
    c.add_argument("--out", default=record_store.DEFAULT_DAILY, help="输出文件（每行一条）")
    c.add_argument(
        "--cash",
        type=float,
        default=None,
        help="覆盖 config.cash（单位：CNY；不写则使用配置文件里的 cash）",
    )
    c.add_argument(
        "--no-ma",
        action="store_true",
        help="不计算 MA5/10/30 或红利/价值 MA60 参考线",
    )
    c.add_argument(
        "--allow-open",
        action="store_true",
        help="允许在交易时段写入 close 日快照（默认会跳过，避免把盘中数据当成收盘）",
    )
    c.add_argument("--ma-provider", default="auto", help="MA 历史数据源：auto/eastmoney/tencent")
    c.add_argument("--ma-days", type=int, default=60, help="MA 回填历史天数（至少 30）")
    c.add_argument("--force", action="store_true", help="追加当日修订版本（保留旧版，查看时取最新账户记录）")
    c.add_argument("--quiet", action="store_true", help="不打印摘要")
    c.add_argument(
        "--no-apply-off-add",
        action="store_true",
        help="close 后不把 off_positions 的 daily_add/weekly_add 自动落到 shares/cost",
    )
    c.set_defaults(func=cmd_close)

    d = sub.add_parser("daily", help="解码并查看 close 日志（可选）")
    d.add_argument("--file", default=record_store.DEFAULT_DAILY, help="close 输出文件")
    d.add_argument("--tail", type=int, default=10, help="展示最近 N 条（0=全部）")
    d.add_argument("--json", action="store_true", help="输出可读 JSON")
    d.set_defaults(func=cmd_daily)

    lo = sub.add_parser("low", help="根据 close 日志计算「近 N 日前低」距离")
    lo.add_argument(
        "--config",
        default="portfolio.json",
        help="组合配置 JSON（用于 code->exchange 解析）",
    )
    lo.add_argument("--file", default=record_store.DEFAULT_DAILY, help="close 输出文件")
    lo.add_argument("--days", type=int, default=60, help="窗口：最近 N 个交易日")
    lo.add_argument("--all", action="store_true", help="对配置中的所有持仓计算")
    lo.add_argument("--symbol", default="", help="单个标的（示例：SZ159852 或 159852.SZ）")
    lo.add_argument("--code", default="", help="单个标的代码（6位）；可配合 --exchange")
    lo.add_argument("--exchange", default="", help="SH 或 SZ（当 --code 在配置里无法唯一确定时）")
    lo.set_defaults(func=cmd_low)

    br = sub.add_parser("brief", help="生成持仓相关的近 N 日简报（成分股/公告/业绩/产业新闻）")
    br.add_argument("--config", default="portfolio.json", help="组合配置 JSON")
    br.add_argument("--days", type=int, default=7, help="最近 N 天（含今天，按 Asia/Shanghai）")
    br.add_argument("--top", type=int, default=10, help="每个 ETF 展示前 N 大成分股")
    br.add_argument("--scan", type=int, default=6, help="最多扫描前 N 大成分股的公告（用于挑选 Top3）")
    br.add_argument("--ann", type=int, default=3, help="公司公告条数")
    br.add_argument("--earn", type=int, default=3, help="业绩相关条数（从公告里按关键词筛）")
    br.add_argument("--news", type=int, default=3, help="产业新闻条数（关键词搜索，best-effort）")
    br.add_argument("--cache-dir", default="data/.pt_cache", help="HTTP 缓存目录（空字符串=禁用）")
    br.add_argument("--no-cache", action="store_true", help="禁用 HTTP 缓存")
    br.add_argument("--offline", action="store_true", help="只用缓存，不联网（需缓存命中）")
    br.set_defaults(func=cmd_brief)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
