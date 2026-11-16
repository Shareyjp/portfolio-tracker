#!/usr/bin/env bash

# POSIX-compatible helpers, also sourced by the macOS zsh menu.
project_python_supported() {
  [ -x "$1" ] && "$1" -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' >/dev/null 2>&1
}

ensure_project_venv() {
  pt_venv_dir="${1:-.venv}"
  if project_python_supported "$pt_venv_dir/bin/python"; then
    return 0
  fi

  pt_selected_python=""
  if [ -n "${PROJECT_PYTHON:-}" ]; then
    if ! project_python_supported "$PROJECT_PYTHON"; then
      echo "[ERROR] PROJECT_PYTHON 必须指向可用的 Python 3.12+：$PROJECT_PYTHON"
      return 1
    fi
    pt_selected_python="$PROJECT_PYTHON"
  else
    pt_path_python="$(command -v python3 2>/dev/null || true)"
    for pt_candidate in "$pt_path_python" \
      /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 \
      /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
      /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
      /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
      if project_python_supported "$pt_candidate"; then
        pt_selected_python="$pt_candidate"
        break
      fi
    done
  fi
  if [ -z "$pt_selected_python" ]; then
    echo "[ERROR] 找不到可用的 Python 3.12+，请安装或设置 PROJECT_PYTHON。"
    return 1
  fi

  if [ -e "$pt_venv_dir" ] || [ -L "$pt_venv_dir" ]; then
    pt_venv_backup="${pt_venv_dir}.broken-$(date +%Y%m%d-%H%M%S)-$$"
    if [ -e "$pt_venv_backup" ] || [ -L "$pt_venv_backup" ]; then
      echo "[ERROR] 环境备份路径已存在：$pt_venv_backup"
      return 1
    fi
    mv "$pt_venv_dir" "$pt_venv_backup" || return 1
    echo "[WARN] 旧环境已备份：$pt_venv_backup"
  fi
  echo "[INFO] 使用 $pt_selected_python 创建虚拟环境。"
  "$pt_selected_python" -m venv "$pt_venv_dir"
}

setup_project_certificates() {
  if [ -f /etc/ssl/cert.pem ]; then
    export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"
    export REQUESTS_CA_BUNDLE="${REQUESTS_CA_BUNDLE:-/etc/ssl/cert.pem}"
  fi
}
