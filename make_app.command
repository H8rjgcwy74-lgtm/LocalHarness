#!/bin/bash
# Mac 双击：生成 Local Harness.app（图标 = Logo）
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"
source "$ROOT/ensure_python.sh" || { read -r -p "按回车关闭..."; exit 1; }
"$PY_BOOT" make_app.py --install
read -r -p "按回车关闭..."
