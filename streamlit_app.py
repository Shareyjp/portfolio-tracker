from __future__ import annotations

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
    Position,
    attach_off_snapshot,
    compute_snapshot,
    fetch_off_quotes,
    fetch_quotes,
    load_config,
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


st.set_page_config(page_title="Panel", layout="wide")

st.title("Panel")

with st.sidebar:
    cfg_path = st.text_input("cfg", value="portfolio.json")
    provider = st.selectbox("src", options=["auto", "eastmoney", "tencent"], index=0)
    benchmark = st.text_input("idx", value="SH000001")
    interval = st.slider("tick(s)", min_value=2, max_value=30, value=5, step=1)
    max_points = st.slider("buf", min_value=60, max_value=2000, value=600, step=60)
    debug = st.checkbox("dbg", value=False)

st_autorefresh(interval=interval * 1000, key="refresh")

try:
    cfg = load_config(Path(cfg_path))
except Exception as e:
    if debug:
        st.error(f"cfg err: {e}")
    else:
        st.error("cfg err")
    st.stop()

fetch_positions = list(cfg.positions)
benchmark_pos = _parse_symbol(benchmark)
if benchmark_pos is None and benchmark:
    st.warning("idx 格式应为 SH000001/SZ399001")
if benchmark_pos is not None and all(p.symbol != benchmark_pos.symbol for p in fetch_positions):
    fetch_positions.append(benchmark_pos)

quotes, err = fetch_quotes(fetch_positions, provider=provider)
if err:
    if debug:
        st.warning(f"src err: {err}")
    else:
        st.warning("src err")

snapshot = compute_snapshot(cfg, quotes)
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

if "history" not in st.session_state:
    st.session_state.history = []

st.session_state.history.append(
    {
        "ts": snapshot["ts"],
        "V": snapshot["total_value"],
        **{r["symbol"]: r["weight"] for r in snapshot["rows"]},
    }
)
st.session_state.history = st.session_state.history[-max_points:]

rows = []
table_rows: List[Dict[str, Any]] = list(snapshot.get("rows") or []) + list(snapshot.get("off_rows") or [])
for r in table_rows:
    rows.append(
        {
            "S": r["symbol"],
            "Tag": r.get("name") or "",
            "P": r.get("price"),
            "Δ%": r.get("pct"),
            "Q": r.get("shares"),
            "V": r.get("position_value"),
            "W%": r.get("weight"),
            "PnL": r.get("unreal_pnl"),
            "PnL%": r.get("unreal_pnl_pct"),
        }
    )

df = pd.DataFrame(rows).sort_values("V", ascending=False)

bm = snapshot.get("benchmark") if isinstance(snapshot.get("benchmark"), dict) else {}
bm_price = bm.get("price")
bm_pct = bm.get("pct")
bm_name = bm.get("name") or bm.get("symbol") or "IDX"
off_total_value = snapshot.get("off_total_value")

col1, col2, col3, col4, col5, col6, col7 = st.columns(7)
col1.metric("V", f"{snapshot['total_value']:.2f}")
col2.metric("C", f"{snapshot['cash']:.2f}")
col3.metric("TotalPnL", _fmt_signed(total_pnl), _fmt_pct(total_pnl_pct))
col4.metric("DayPnL", _fmt_signed(day_pnl), _fmt_pct(day_pnl_pct))
col5.metric(str(bm_name), "-" if bm_price is None else f"{float(bm_price):.2f}", _fmt_pct(bm_pct))
col6.metric("Off(est)", "-" if off_total_value is None else f"{float(off_total_value):.2f}")
col7.metric("TS", snapshot["ts"])

st.subheader("POS")
st.dataframe(df, use_container_width=True, hide_index=True)

hist = pd.DataFrame(st.session_state.history)
hist["ts"] = pd.to_datetime(hist["ts"])
hist = hist.set_index("ts")

st.subheader("V")
st.line_chart(hist[["V"]])

weight_cols = [c for c in hist.columns if c not in {"V"}]
if weight_cols:
    st.subheader("W%")
    st.line_chart(hist[weight_cols])
