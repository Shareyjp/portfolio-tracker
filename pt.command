#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

CONFIG="${CONFIG:-portfolio.json}"
if [[ ! -f "$CONFIG" ]]; then
  CONFIG="portfolio.example.json"
fi

if [[ ! -f "$CONFIG" ]]; then
  echo "[ERROR] 找不到配置文件：portfolio.json / portfolio.example.json"
  exit 2
fi

if [[ ! -d ".venv" ]]; then
  echo "[INFO] 未找到 .venv，正在创建虚拟环境..."
  python3 -m venv .venv
fi

source ".venv/bin/activate"

export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"
export REQUESTS_CA_BUNDLE="${REQUESTS_CA_BUNDLE:-/etc/ssl/cert.pem}"

python -c "import requests, rich" >/dev/null 2>&1 || {
  echo "[INFO] 正在安装依赖..."
  python -m pip install -r requirements.txt
}

echo "[INFO] 读取配置：$CONFIG"

echo ""
echo "选择一个动作："
echo "  1) 拉一次行情（quote once）"
echo "  2) 实时看盘（watch）"
echo "  3) 收盘写入 close 日快照（close）"
echo "  4) 近 N 天简报（brief）"
echo "  5) 从 snapshots.csv 画图（plot）"
echo "  q) 退出"

choice="${CHOICE:-}"
if [[ -z "$choice" ]]; then
  read -r "choice?请输入选项 [1]: " || true
fi
choice="${choice:-1}"

case "$choice" in
  1)
    BENCHMARK="${BENCHMARK:-SH000001}"
    DAILY="${DAILY:-data/.pt_daily.dat}"
    CASH="${CASH:-}"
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
    DAILY="${DAILY:-data/.pt_daily.dat}"
    CASH="${CASH:-}"
    extra=()
    if [[ -n "${CASH}" ]]; then
      extra+=(--cash "$CASH")
    fi
    python pt.py watch --config "$CONFIG" --provider "$PROVIDER" --interval "$INTERVAL" --benchmark "$BENCHMARK" --daily "$DAILY" "${extra[@]}"
    ;;
  3)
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
  q|Q)
    exit 0
    ;;
  *)
    echo "[ERROR] 未知选项：$choice"
    exit 2
    ;;
esac

