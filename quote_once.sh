#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

. ./launcher_common.sh
select_project_config preview "$@"
prepare_project_runtime

echo "[INFO] 读取配置：$CONFIG"
BENCHMARK="${BENCHMARK:-SH000001}"
DAILY="${DAILY:-data/daily.jsonl}"
CASH="${CASH:-}"
if [ "${CHECK_CLOSE:-1}" != "0" ]; then
  python check_close_log.py --config "$CONFIG" --file "$DAILY" --benchmark "$BENCHMARK" --provider auto || true
fi
if [ -n "${CASH}" ]; then
  python pt.py watch --once --config "$CONFIG" --provider auto --benchmark "$BENCHMARK" --daily "$DAILY" --cash "$CASH" "$@"
else
  python pt.py watch --once --config "$CONFIG" --provider auto --benchmark "$BENCHMARK" --daily "$DAILY" "$@"
fi
