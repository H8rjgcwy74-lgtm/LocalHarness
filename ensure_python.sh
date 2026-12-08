#!/usr/bin/env bash
# 跨 Mac/Linux 的 Python 探测与免管理员安装（被启动器 source）
# 用法：ROOT="/path/to/pkg"; source "$ROOT/ensure_python.sh"
# 结果：$PY_BOOT 是可用的 Python 3.13.15（找不到时才退而用其它 3.11+）
# 说明：Finder 双击 .app 时 PATH 只有 /usr/bin，看不到 Homebrew / python.org，
#       所以除 PATH 外还主动扫描常见全局安装路径。

ROOT="${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
PY_BOOT=""

# 版本编码：3.13 -> 3*10+13 = 43（对齐 python 的 sys.version_info[0]*10+[1]）
_version_ge() {  # $1=解释器路径 $2=最小编码；合格则回 0
    local v
    v="$("$1" -c 'import sys;print(sys.version_info[0]*10+sys.version_info[1])' 2>/dev/null || echo 0)"
    [ "$v" -ge "$2" ] 2>/dev/null
}
_accept() { _version_ge "$1" 41; }   # 3.11+

# 0) 本文件夹已有可用的 .venv（最快，也避免重复下载）
VPY="$ROOT/.venv/bin/python"
if [ -x "$VPY" ] && _accept "$VPY"; then PY_BOOT="$VPY"; fi

# 1) PATH 里的解释器（优先 3.13，其次任意 3.11+）
if [ -z "$PY_BOOT" ]; then
    for c in python3.13 python3.12 python3.11 python3 python; do
        if command -v "$c" >/dev/null 2>&1; then
            exe="$(command -v "$c")"
            if _accept "$exe"; then PY_BOOT="$exe"; break; fi
        fi
    done
fi

# 2) 主动扫描全局安装路径（Finder 双击时 PATH 看不到这些，但仍能找到）
if [ -z "$PY_BOOT" ]; then
    GLOBAL_CANDIDATES=(
        "/usr/local/bin/python3.13"
        "/usr/local/bin/python3"
        "/opt/homebrew/bin/python3.13"
        "/opt/homebrew/bin/python3"
        "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
        "$HOME/hb/bin/python3.13"          # 用户级 Homebrew（短前缀）
        "$HOME/homebrew/bin/python3.13"
        "$HOME/.pyenv/versions/3.13.15/bin/python3"
        "$HOME/miniconda3/bin/python3"
        "$HOME/anaconda3/bin/python3"
    )
    # 两轮：先严格找 3.13.15，再接受任意 3.11+
    for want in 31315 0; do
        for exe in "${GLOBAL_CANDIDATES[@]}"; do
            [ -x "$exe" ] || continue
            if [ "$want" -eq 31315 ] 2>/dev/null; then
                exact="$("$exe" -c 'import sys;print(sys.version_info[0]*10000+sys.version_info[1]*100+sys.version_info[2])' 2>/dev/null || echo 0)"
                [ "$exact" -eq 31315 ] 2>/dev/null || continue
            fi
            if _accept "$exe"; then PY_BOOT="$exe"; break 2; fi
        done
    done
fi

# 3) 没有就下载 uv（官方单文件），再用 uv 装固定版本 3.13.15，全程不碰系统目录
if [ -z "$PY_BOOT" ]; then
    echo "未检测到 Python 3.13.15，正在自动下载独立 Python（uv，免管理员）..."
    TOOLS="$ROOT/.tools"
    mkdir -p "$TOOLS"
    UV="$TOOLS/uv"
    if [ ! -x "$UV" ]; then
        if ! command -v curl >/dev/null 2>&1; then
            echo "❌ 自动安装需要 curl，请先装 curl 或手动安装 Python 3.13.15。"
            return 1
        fi
        # 官方安装脚本，UV_INSTALL_DIR 让 uv 只落在本文件夹里
        curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$TOOLS" sh || return 1
    fi
    if [ ! -x "$UV" ]; then
        echo "❌ uv 下载失败，请手动安装 Python 3.13.15 后重试。"
        return 1
    fi
    "$UV" python install 3.13.15 || return 1
    PYPATH="$("$UV" python find 3.13.15 2>/dev/null)"
    if [ -z "$PYPATH" ] || [ ! -x "$PYPATH" ]; then
        echo "❌ 独立 Python 3.13.15 安装失败，请检查网络后重试。"
        return 1
    fi
    PY_BOOT="$PYPATH"
    echo "已安装独立 Python: $PY_BOOT"
fi

export PY_BOOT
