#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
. ./launcher_common.sh
select_project_config preview
prepare_project_runtime
if ! python -c 'import streamlit, streamlit_autorefresh, pandas; from packaging.version import Version; assert Version(streamlit.__version__) >= Version("1.49.0")' >/dev/null 2>&1; then
  python -m pip install -r requirements-dashboard.txt
fi
python -m streamlit run streamlit_app.py --server.address 127.0.0.1 --server.port "${PORT:-8501}" "$@"
