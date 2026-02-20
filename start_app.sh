#!/usr/bin/env bash
set -euo pipefail

export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"

PORT=7860

# 1) 清理占用 7860 端口的进程
PORT_PIDS=$(lsof -ti:${PORT} || true)
if [[ -n "${PORT_PIDS}" ]]; then
  kill -9 ${PORT_PIDS} || true
fi

# 2) 清理当前用户占用 GPU 的进程
if command -v nvidia-smi >/dev/null 2>&1; then
  USER_NAME=$(id -un)
  GPU_PIDS=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits 2>/dev/null | tr -d ' ' || true)
  if [[ -n "${GPU_PIDS}" ]]; then
    for pid in ${GPU_PIDS}; do
      if ps -o user= -p "${pid}" 2>/dev/null | grep -q "^${USER_NAME}$"; then
        kill -9 "${pid}" || true
      fi
    done
  fi
fi

sleep 2

export GRADIO_APP_HOST=0.0.0.0
export GRADIO_APP_PORT=${PORT}
python app.py
