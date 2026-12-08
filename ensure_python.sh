#!/usr/bin/env bash
# 跨 Mac/Linux 的 Python 探测与免管理员安装（被启动器 source）
# 用法：ROOT="/path/to/pkg"; source "$ROOT/ensure_python.sh"
# 结果：$PY_BOOT 是可用的 Python 3.11+ 解释器路径

ROOT="${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
PY_BOOT=""

# 0) 本文件夹已有可用的 .venv（最快，也避免重复下载）
VPY="$ROOT/.venv/bin/python"
if [ -x "$VPY" ]; then
    v="$("$VPY" -c 'import sys;print(sys.version_info[0]*10+sys.version_info[1])' 2>/dev/null || echo 0)"
    if [ "$v" -ge 41 ] 2>/dev/null; then PY_BOOT="$VPY"; fi
fi

# 1) 系统里已有的 3.11+
if [ -z "$PY_BOOT" ]; then
for c in python3.13 python3.12 python3.11 python3 python; do
    if command -v "$c" >/dev/null 2>&1; then
        v="$("$c" -c 'import sys;print(sys.version_info[0]*10+sys.version_info[1])' 2>/dev/null || echo 0)"
        if [ "$v" -ge 41 ] 2>/dev/null; then
            PY_BOOT="$(command -v "$c")"
            break
        fi
    fi
done
fi

# 2) 没有就下载 uv（官方单文件），再用 uv 装独立 Python，全程不碰系统目录
if [ -z "$PY_BOOT" ]; then
    echo "未检测到 Python 3.11+，正在自动下载独立 Python（uv，免管理员）..."
    TOOLS="$ROOT/.tools"
    mkdir -p "$TOOLS"
    UV="$TOOLS/uv"
    if [ ! -x "$UV" ]; then
        if ! command -v curl >/dev/null 2>&1; then
            echo "❌ 自动安装需要 curl，请先装 curl 或手动安装 Python 3.11+。"
            return 1
        fi
        # 官方安装脚本，UV_INSTALL_DIR 让 uv 只落在本文件夹里
        curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$TOOLS" sh || return 1
    fi
    if [ ! -x "$UV" ]; then
        echo "❌ uv 下载失败，请手动安装 Python 3.11+ 后重试。"
        return 1
    fi
    "$UV" python install 3.12 || return 1
    PYPATH="$("$UV" python find 3.12 2>/dev/null)"
    if [ -z "$PYPATH" ] || [ ! -x "$PYPATH" ]; then
        echo "❌ 独立 Python 安装失败，请检查网络后重试。"
        return 1
    fi
    PY_BOOT="$PYPATH"
    echo "已安装独立 Python: $PY_BOOT"
fi

export PY_BOOT
