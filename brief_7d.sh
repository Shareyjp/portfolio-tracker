#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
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

# shellcheck disable=SC1091
source ".venv/bin/activate"

export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"
export REQUESTS_CA_BUNDLE="${REQUESTS_CA_BUNDLE:-/etc/ssl/cert.pem}"

python -c "import requests, rich" >/dev/null 2>&1 || {
  echo "[INFO] 正在安装依赖..."
  python -m pip install -r requirements.txt
}

DAYS="${DAYS:-7}"
TOP="${TOP:-10}"
SCAN="${SCAN:-6}"
ANN="${ANN:-3}"
EARN="${EARN:-3}"
NEWS="${NEWS:-3}"

echo "[INFO] 读取配置：$CONFIG"
python pt.py brief --config "$CONFIG" --days "$DAYS" --top "$TOP" --scan "$SCAN" --ann "$ANN" --earn "$EARN" --news "$NEWS" "$@"
