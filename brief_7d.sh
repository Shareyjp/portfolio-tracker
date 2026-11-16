#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

. ./launcher_common.sh
select_project_config preview "$@"
prepare_project_runtime

DAYS="${DAYS:-7}"
TOP="${TOP:-10}"
SCAN="${SCAN:-6}"
ANN="${ANN:-3}"
EARN="${EARN:-3}"
NEWS="${NEWS:-3}"

echo "[INFO] 读取配置：$CONFIG"
python pt.py brief --config "$CONFIG" --days "$DAYS" --top "$TOP" --scan "$SCAN" --ann "$ANN" --earn "$EARN" --news "$NEWS" "$@"
