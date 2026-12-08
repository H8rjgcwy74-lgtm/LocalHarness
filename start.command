#!/bin/bash
# Mac 双击启动：先显示 splash，再加载 agent。Python / 依赖缺失都自动处理。
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"

source "$ROOT/ensure_python.sh" || { read -r -p "按回车关闭..."; exit 1; }

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    echo "正在创建 .venv 并安装依赖..."
    "$PY_BOOT" "$ROOT/bootstrap.py" || { read -r -p "按回车关闭..."; exit 1; }
fi

# 依赖标记存在就跳过重型 import 检查，启动更快
if [ ! -f "$ROOT/.venv/.deps_ok" ]; then
    if ! "$PY" -c "import langchain, langchain_core" >/dev/null 2>&1; then
        echo "依赖不完整，正在修复..."
        "$PY_BOOT" "$ROOT/bootstrap.py" --force || { read -r -p "按回车关闭..."; exit 1; }
    fi
    touch "$ROOT/.venv/.deps_ok" 2>/dev/null || true
fi

exec "$PY" splash.py "$@"
