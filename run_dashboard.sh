#!/usr/bin/env bash
set -eu
set -o pipefail 2>/dev/null || true

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

if [[ ! -d ".venv" ]]; then
  echo "[ERROR] missing env: $SCRIPT_DIR/.venv"
  echo "bootstrap:"
  echo "  python3 -m venv .venv"
  echo "  source .venv/bin/activate"
  echo "  export SSL_CERT_FILE=/etc/ssl/cert.pem"
  echo "  export REQUESTS_CA_BUNDLE=/etc/ssl/cert.pem"
  echo "  python -m pip install -r requirements-dashboard.txt"
  exit 2
fi

# shellcheck disable=SC1091
source ".venv/bin/activate"

export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"
export REQUESTS_CA_BUNDLE="${REQUESTS_CA_BUNDLE:-/etc/ssl/cert.pem}"

python -c "import streamlit" >/dev/null 2>&1 || {
  echo "[INFO] installing deps..."
  python -m pip install -r requirements-dashboard.txt
}

echo "[INFO] http://127.0.0.1:8501"
# Force IPv4 loopback (some envs can't bind to localhost(::1)).
streamlit run streamlit_app.py --server.address 127.0.0.1 --server.port 8501
