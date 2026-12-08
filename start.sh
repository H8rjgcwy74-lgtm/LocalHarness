#!/usr/bin/env bash
# Linux 启动器：先 splash，再加载 agent；Python/依赖缺失自动处理。
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"

source "$ROOT/ensure_python.sh" || exit 1

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    echo "正在创建 .venv 并安装依赖..."
    "$PY_BOOT" "$ROOT/bootstrap.py" || exit 1
fi

if [ ! -f "$ROOT/.venv/.deps_ok" ]; then
    if ! "$PY" -c "import langchain, langchain_core" >/dev/null 2>&1; then
        echo "依赖不完整，正在修复..."
        "$PY_BOOT" "$ROOT/bootstrap.py" --force || exit 1
    fi
    touch "$ROOT/.venv/.deps_ok" 2>/dev/null || true
fi

# 首次启动顺手生成应用外壳（Local Harness.desktop）
if [ ! -f "$ROOT/Local Harness.desktop" ] && [ -f "$ROOT/make_app.py" ]; then
    echo "首次启动：正在生成 Local Harness.desktop ..."
    "$PY" "$ROOT/make_app.py" >/dev/null 2>&1 || true
fi

exec "$PY" splash.py "$@"
