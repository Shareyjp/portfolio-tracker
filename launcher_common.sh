#!/usr/bin/env bash
# Source after changing into the project directory.

. ./ensure_venv.sh

select_project_config() {
  pt_config_mode="${1:-preview}"
  if [ "$#" -gt 0 ]; then shift; fi
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --config)
        if [ "$#" -lt 2 ]; then
          echo "[ERROR] --config 缺少配置路径。"
          return 2
        fi
        CONFIG="$2"
        shift
        ;;
      --config=*) CONFIG="${1#--config=}" ;;
    esac
    shift
  done
  if [ -n "${CONFIG:-}" ]; then
    if [ ! -f "$CONFIG" ]; then
      echo "[ERROR] 配置文件不存在：$CONFIG"
      return 2
    fi
  elif [ -f portfolio.json ]; then
    CONFIG=portfolio.json
  elif [ "$pt_config_mode" = preview ]; then
    CONFIG=portfolio.example.json
    echo "[INFO] 使用零持仓示例预览；请复制为 portfolio.json 后填写自己的账户。"
  else
    echo "[ERROR] 请先复制 portfolio.example.json 为 portfolio.json 并填写账户。"
    return 2
  fi
  if [ ! -f "$CONFIG" ]; then
    echo "[ERROR] 配置文件不存在：$CONFIG"
    return 2
  fi
  export CONFIG
}

prepare_project_runtime() {
  ensure_project_venv .venv || return
  . .venv/bin/activate
  setup_project_certificates
  if ! python -c 'import requests, rich' >/dev/null 2>&1; then
    python -m pip install -r requirements.txt || return
  fi
}
