#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

. ./launcher_common.sh
select_project_config account "$@"
prepare_project_runtime

echo "[INFO] 读取配置：$CONFIG"
python pt.py close --config "$CONFIG" --provider auto "$@"
