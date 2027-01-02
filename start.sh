#!/usr/bin/env bash
# Linux 启动器：先 splash，再加载 agent；Python/依赖缺失自动处理。
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"

_lh_pause_exit() {
    if [ -t 0 ]; then read -r -p "按回车关闭..." || true; fi
    exit 1
}

source "$ROOT/ensure_python.sh" || _lh_pause_exit

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    echo "正在创建 .venv 并安装依赖..."
    "$PY_BOOT" "$ROOT/bootstrap.py" || _lh_pause_exit
fi

if [ ! -f "$ROOT/.venv/.deps_ok" ]; then
    if ! "$PY" -c "import langchain, langchain_core" >/dev/null 2>&1; then
        echo "依赖不完整，正在修复..."
        "$PY_BOOT" "$ROOT/bootstrap.py" --force || _lh_pause_exit
    fi
    touch "$ROOT/.venv/.deps_ok" 2>/dev/null || true
fi

if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "❌ 当前 .venv 缺少 tkinter，图形界面无法启动。"
    case "$(uname -s 2>/dev/null || echo unknown)" in
        Linux) echo "Debian / Ubuntu / Mint 请执行：sudo apt install python3-tk" ;;
        Darwin) echo "请安装带 tkinter 的 python.org 官方 Python 3.12+。" ;;
    esac
    _lh_pause_exit
fi

# 首次启动顺手生成应用外壳（Local Harness.desktop）
if [ ! -f "$ROOT/Local Harness.desktop" ] && [ -f "$ROOT/make_app.py" ]; then
    echo "首次启动：正在生成 Local Harness.desktop ..."
    "$PY" "$ROOT/make_app.py" >/dev/null 2>&1 || true
fi

exec "$PY" splash.py "$@" || _lh_pause_exit
