#!/usr/bin/env bash
# Linux 双击/终端：生成 Local Harness.desktop（图标 = Logo）
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"
source "$ROOT/ensure_python.sh" || exit 1
"$PY_BOOT" make_app.py --install
