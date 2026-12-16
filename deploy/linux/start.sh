#!/usr/bin/env bash
set -euo pipefail

# FormAgent Linux 单机启动脚本（默认仅绑定本机 127.0.0.1:8000）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# 外置共享虚拟环境路径（可通过 FORMAGENT_VENV 覆盖）
VENV_DIR="${FORMAGENT_VENV:-/opt/venvs/formagent}"
PYTHON_BIN="${VENV_DIR}/bin/python"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "[FormAgent] 错误：未找到可用外置虚拟环境 Python：${PYTHON_BIN}" >&2
  echo "请先创建外置 venv 并安装 requirements.txt，或设置 FORMAGENT_VENV。" >&2
  exit 1
fi

export FORMAGENT_DATA_DIR="${FORMAGENT_DATA_DIR:-/var/lib/formagent}"
export FORMAGENT_TIMEZONE="${FORMAGENT_TIMEZONE:-Asia/Shanghai}"
export FORMAGENT_HOST="${FORMAGENT_HOST:-127.0.0.1}"
export FORMAGENT_PORT="${FORMAGENT_PORT:-8000}"

mkdir -p "${FORMAGENT_DATA_DIR}"
cd "${APP_ROOT}"

exec "${PYTHON_BIN}" -m uvicorn formagent.web.app:app \
  --host "${FORMAGENT_HOST}" \
  --port "${FORMAGENT_PORT}"
