#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

. ./launcher_common.sh
select_project_config preview
prepare_project_runtime

echo ""
echo "选择一个动作："
echo "  1) 拉一次行情（quote once）"
echo "  2) 实时看盘（watch）"
echo "  3) 收盘写入 close 日快照（close）"
echo "  4) 近 N 天简报（brief）"
echo "  5) 从 snapshots.csv 画图（plot）"
echo "  6) 刷新账户与记录总览（离线）"
echo "  q) 退出"

choice="${CHOICE:-}"
if [[ -z "$choice" ]]; then
  read -r "choice?请输入选项 [1]: " || true
fi
choice="${choice:-1}"

case "$choice" in
  1)
    BENCHMARK="${BENCHMARK:-SH000001}"
    DAILY="${DAILY:-data/daily.jsonl}"
    CASH="${CASH:-}"
    if [[ "${CHECK_CLOSE:-1}" != "0" ]]; then
      python check_close_log.py --file "$DAILY" --benchmark "$BENCHMARK" --provider auto || true
    fi
    extra=()
    if [[ -n "${CASH}" ]]; then
      extra+=(--cash "$CASH")
    fi
    python pt.py watch --once --config "$CONFIG" --provider auto --benchmark "$BENCHMARK" --daily "$DAILY" "${extra[@]}"
    ;;
  2)
    INTERVAL="${INTERVAL:-5}"
    PROVIDER="${PROVIDER:-auto}"
    BENCHMARK="${BENCHMARK:-SH000001}"
    DAILY="${DAILY:-data/daily.jsonl}"
    CASH="${CASH:-}"
    if [[ "${CHECK_CLOSE:-1}" != "0" ]]; then
      python check_close_log.py --file "$DAILY" --benchmark "$BENCHMARK" --provider "$PROVIDER" || true
    fi
    extra=()
    if [[ -n "${CASH}" ]]; then
      extra+=(--cash "$CASH")
    fi
    python pt.py watch --config "$CONFIG" --provider "$PROVIDER" --interval "$INTERVAL" --benchmark "$BENCHMARK" --daily "$DAILY" "${extra[@]}"
    ;;
  3)
    if [[ "$CONFIG" = "portfolio.example.json" ]]; then
      echo "[ERROR] 请先建立自己的 portfolio.json，再记录收盘。"
      exit 2
    fi
    PROVIDER="${PROVIDER:-auto}"
    python pt.py close --config "$CONFIG" --provider "$PROVIDER"
    ;;
  4)
    DAYS="${DAYS:-7}"
    TOP="${TOP:-10}"
    SCAN="${SCAN:-6}"
    ANN="${ANN:-3}"
    EARN="${EARN:-3}"
    NEWS="${NEWS:-3}"
    python pt.py brief --config "$CONFIG" --days "$DAYS" --top "$TOP" --scan "$SCAN" --ann "$ANN" --earn "$EARN" --news "$NEWS"
    ;;
  5)
    LOG="${LOG:-data/snapshots.csv}"
    OUT="${OUT:-charts}"
    python pt.py plot --log "$LOG" --out "$OUT"
    echo "[INFO] 输出目录：$OUT"
    ;;
  6)
    python record_tools.py report --config "$CONFIG"
    echo "[INFO] 总览：$SCRIPT_DIR/reports/overview.md"
    ;;
  q|Q)
    exit 0
    ;;
  *)
    echo "[ERROR] 未知选项：$choice"
    exit 2
    ;;
esac
