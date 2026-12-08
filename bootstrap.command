#!/bin/bash
# Mac 双击入口：调用跨平台 bootstrap.py 重建 .venv（按 requirements.txt）
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"
source "$ROOT/ensure_python.sh" || { read -r -p "按回车关闭..."; exit 1; }
"$PY_BOOT" bootstrap.py --force
read -r -p "按回车关闭..."
