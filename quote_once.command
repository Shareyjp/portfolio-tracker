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

# macOS 上部分环境 pip/requests 会遇到证书链问题；这里直接指向系统证书
export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"
export REQUESTS_CA_BUNDLE="${REQUESTS_CA_BUNDLE:-/etc/ssl/cert.pem}"

python -c "import requests, rich" >/dev/null 2>&1 || {
  echo "[INFO] 正在安装依赖..."
  python -m pip install -r requirements.txt
}

# 默认用 auto（优先 Eastmoney，失败则尝试腾讯）；需要的话可传参覆盖，例如：
#   ./quote_once.command --provider tencent
#   ./quote_once.command --provider auto
echo "[INFO] 读取配置：$CONFIG"
BENCHMARK="${BENCHMARK:-SH000001}"
DAILY="${DAILY:-data/.pt_daily.dat}"
CASH="${CASH:-}"
extra=()
if [[ -n "${CASH}" ]]; then
  extra+=(--cash "$CASH")
fi
python pt.py watch --once --config "$CONFIG" --provider auto --benchmark "$BENCHMARK" --daily "$DAILY" "${extra[@]}" "$@"
