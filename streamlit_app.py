from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
import streamlit as st
from streamlit_autorefresh import st_autorefresh

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from pt import (
    MA60_REFERENCE_SYMBOLS,
    Position,
    attach_ma60_references,
    attach_off_snapshot,
    compute_snapshot,
    fetch_off_quotes,
    fetch_quotes,
    load_config,
    _off_value_label,
)

def _fmt_signed(v: Any) -> str:
    try:
        x = float(v)
    except Exception:
        return "-"
    return f"{x:+.2f}"


def _fmt_pct(v: Any) -> str:
    try:
        x = float(v)
    except Exception:
        return "-"
    return f"{x:+.2f}%"


def _parse_symbol(s: str) -> Position | None:
    text = str(s or "").strip().upper()
    if len(text) == 8 and text[:2] in {"SH", "SZ"} and text[2:].isdigit():
        return Position(exchange=text[:2], code=text[2:], shares=0.0)
    return None


st.set_page_config(page_title="Portfolio Tracker", layout="wide")

st.title("Portfolio Tracker · ETF 组合跟踪")
st.caption("做好人，买好股；低估买入红利 ETF，拿着不烧心。")

with st.sidebar:
    default_config = os.environ.get("CONFIG") or ("portfolio.json" if (THIS_DIR / "portfolio.json").exists() else "portfolio.example.json")
    cfg_path = st.text_input("账户配置", value=default_config)
    provider = st.selectbox("行情来源", options=["auto", "eastmoney", "tencent"], index=0)
    benchmark = st.text_input("参考指数", value="SH000001")
    interval = st.slider("刷新间隔（秒）", min_value=2, max_value=30, value=5, step=1)
    max_points = st.slider("保留采样点数", min_value=60, max_value=1980, value=600, step=60)
    debug = st.checkbox("显示错误详情", value=False)

st_autorefresh(interval=interval * 1000, key="refresh")

try:
    config_file = Path(cfg_path).expanduser()
    if not config_file.is_absolute():
        config_file = THIS_DIR / config_file
    cfg = load_config(config_file)
except Exception as e:
    if debug:
        st.error(f"cfg err: {e}")
    else:
        st.error("配置读取失败，请检查文件路径和格式。")
    st.stop()

if config_file.resolve() == (THIS_DIR / "portfolio.example.json").resolve():
    st.info("当前为零持仓示例。复制为 portfolio.json 并填写账户后，可查看自己的组合。")

fetch_positions = list(cfg.positions)
benchmark_pos = _parse_symbol(benchmark)
if benchmark_pos is None and benchmark:
    st.warning("参考指数格式应为 SH000001 / SZ399001")
if benchmark_pos is not None and all(p.symbol != benchmark_pos.symbol for p in fetch_positions):
    fetch_positions.append(benchmark_pos)

quotes, err = fetch_quotes(fetch_positions, provider=provider)
if err:
    if debug:
        st.warning(f"src err: {err}")
    else:
        st.warning("部分行情暂不可用，请稍后刷新或切换来源。")

snapshot = compute_snapshot(cfg, quotes)
attach_ma60_references(snapshot, cfg.positions, provider=provider)
if cfg.off_positions:
    off_quotes, off_err = fetch_off_quotes(cfg.off_positions, provider=provider)
    attach_off_snapshot(snapshot, cfg, off_quotes)
    if off_err and debug:
        st.warning(f"off src err: {off_err}")

if benchmark_pos is not None:
    bq = quotes.get(benchmark_pos.symbol, {})
    snapshot["benchmark"] = {
        "symbol": benchmark_pos.symbol,
        "name": bq.get("name") or benchmark_pos.symbol,
        "price": bq.get("price"),
        "pct": bq.get("pct"),
        "change": bq.get("change"),
        "open": bq.get("open"),
        "high": bq.get("high"),
        "low": bq.get("low"),
        "preclose": bq.get("preclose"),
    }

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

account_signature = (str(config_file.resolve()), cfg.cash, tuple(cfg.positions), tuple(cfg.off_positions))
if st.session_state.get("history_account") != account_signature:
    st.session_state.history = []
    st.session_state.history_account = account_signature

st.session_state.history.append(
    {
        "ts": snapshot["ts"],
        "V": snapshot["total_value"],
        **{r["symbol"]: r["weight"] for r in snapshot["rows"]},
    }
)
st.session_state.history = st.session_state.history[-max_points:]

rows = []
reference_rows = []
table_rows: List[Dict[str, Any]] = list(snapshot.get("rows") or []) + list(snapshot.get("off_rows") or [])
for r in table_rows:
    item = {
        "代码": r["symbol"],
        "名称": r.get("name") or "",
        "价格": r.get("price"),
        "数据日期/时间": r.get("quote_time") or r.get("estimate_time") or r.get("nav_date"),
        "涨跌幅%": r.get("pct"),
        "份额": r.get("shares"),
        "市值": r.get("position_value"),
        "仓位%": r.get("weight"),
        "浮盈亏": r.get("unreal_pnl"),
        "浮盈亏%": r.get("unreal_pnl_pct"),
    }
    if r.get("reference_group", r["symbol"] in MA60_REFERENCE_SYMBOLS):
        item.update({
            "MA60-3%": r.get("ma60_lower"),
            "MA60": r.get("ma60"),
            "MA60+5%": r.get("ma60_upper"),
            "截止日期": r.get("ma60_date"),
        })
        reference_rows.append(item)
    else:
        rows.append(item)

df = pd.DataFrame(rows)
if not df.empty:
    df = df.sort_values("市值", ascending=False)

bm = snapshot.get("benchmark") if isinstance(snapshot.get("benchmark"), dict) else {}
bm_price = bm.get("price")
bm_pct = bm.get("pct")
bm_name = bm.get("name") or bm.get("symbol") or "IDX"
off_total_value = snapshot.get("off_total_value")

col1, col2, col3, col4, col5, col6, col7 = st.columns(7)
col1.metric("场内资产", "未知" if snapshot["total_value"] is None else f"{snapshot['total_value']:.2f}")
col2.metric("现金", f"{snapshot['cash']:.2f}")
col3.metric("账面浮盈亏", _fmt_signed(total_pnl), _fmt_pct(total_pnl_pct))
col4.metric("当日持仓估算", _fmt_signed(day_pnl), _fmt_pct(day_pnl_pct))
col5.metric(str(bm_name), "-" if bm_price is None else f"{float(bm_price):.2f}", _fmt_pct(bm_pct))
col6.metric(_off_value_label(snapshot.get("off_rows") or []), "-" if off_total_value is None else f"{float(off_total_value):.2f}")
col7.metric("刷新时间", snapshot["ts"])
if snapshot.get('missing_price_symbols'):
    st.warning('持仓行情缺失：' + ', '.join(snapshot['missing_price_symbols']) + f"。已取得报价部分的资产为 {snapshot['known_total_value']:.2f} 元。")
if snapshot.get('off_missing_price_symbols'):
    st.warning('场外行情缺失：' + ', '.join(snapshot['off_missing_price_symbols']))

st.subheader("持仓与观察")
if not df.empty:
    st.dataframe(df, width="stretch", hide_index=True)
if reference_rows:
    st.subheader("红利 / 价值参考")
    ref_df = pd.DataFrame(reference_rows).sort_values("市值", ascending=False)
    st.dataframe(ref_df, width="stretch", hide_index=True)
    st.caption("前复权最近60个完整交易日；盘中不含当日。仅作价格参考。")
    unavailable = [r["symbol"] for r in snapshot["rows"]
                   if r.get("reference_group", r["symbol"] in MA60_REFERENCE_SYMBOLS) and r.get("ma60") is None]
    if unavailable:
        st.caption("数据不足或不可用：" + ", ".join(unavailable))

hist = pd.DataFrame(st.session_state.history)
hist["ts"] = pd.to_datetime(hist["ts"])
hist = hist.set_index("ts")

st.subheader("本次会话场内资产")
st.line_chart(hist[["V"]])

weight_cols = [c for c in hist.columns if c not in {"V"}]
if weight_cols:
    st.subheader("本次会话场内仓位")
    st.line_chart(hist[weight_cols])
