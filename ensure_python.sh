#!/usr/bin/env bash
# 跨 Mac/Linux 的 Python 探测与免管理员安装。
# 两种用法都支持：
#   1) 被启动器 source：ROOT="/path/to/pkg"; source "$ROOT/ensure_python.sh" → 结果在 $PY_BOOT
#   2) 直接执行自检：   ./ensure_python.sh [包目录] → 打印探测到的解释器路径
# 结果：$PY_BOOT 是可用的 Python 3.13.15（找不到时才退而用其它 3.12+）
# 说明：Finder 双击 .app 时 PATH 只有 /usr/bin，看不到 Homebrew / python.org，
#       所以除 PATH 外还主动扫描常见全局安装路径。

ROOT="${ROOT:-${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}}"
PY_BOOT=""

# 兼容两种运行方式：被 source 时用 return，直接执行时用 exit
(return 0 2>/dev/null) && _SOURCED=1 || _SOURCED=0
_fail() {
    echo "$1"
    if [ "$_SOURCED" -eq 1 ]; then return 1; else exit 1; fi
}

# 版本编码：3.13 -> 3*10+13 = 43（对齐 python 的 sys.version_info[0]*10+[1]）
_version_ge() {  # $1=解释器路径 $2=最小编码；合格则回 0
    local v
    v="$("$1" -c 'import sys;print(sys.version_info[0]*10+sys.version_info[1])' 2>/dev/null || echo 0)"
    [ "$v" -ge "$2" ] 2>/dev/null
}

# 基础能力：创建 .venv 需要 venv + ensurepip；GUI 需要 tkinter。
# Linux 上 Debian/Ubuntu/Mint 的 python3-venv 与 python3-tk 是拆分包，
# 只看版本号会选中缺组件的系统 Python，导致 bootstrap 失败且终端一闪即关。
_missing_caps() {  # 输出 "venv-pip,tkinter" 之类的缺失项
    local py="$1" miss=""
    "$py" -c 'import venv, ensurepip' >/dev/null 2>&1 || miss="venv-pip"
    "$py" -c 'import tkinter' >/dev/null 2>&1 || miss="${miss:+$miss,}tkinter"
    printf '%s' "$miss"
}
_venv_ready() { _version_ge "$1" 42 && "$1" -c 'import tkinter' >/dev/null 2>&1; }

_hint_broken_python() {
    local exe="$1" miss="$2"
    echo "❌ Python 环境缺少基础设施组件：$exe"
    case "$miss" in
        *venv-pip*) echo "  - 缺少 venv / pip（ensurepip，无法创建 .venv）" ;;
    esac
    case "$miss" in
        *tkinter*) echo "  - 缺少 tkinter（图形界面需要）" ;;
    esac
    case "$(uname -s 2>/dev/null || echo unknown)" in
        Linux)
            echo "Debian / Ubuntu / Mint 请执行：sudo apt install python3-venv python3-tk"
            echo "Fedora 请执行：sudo dnf install python3-tkinter"
            ;;
        Darwin)
            echo "请安装 python.org 官方 Python 3.12+（自带 venv 与 tkinter），"
            echo "或给 Homebrew Python 另装对应版本的 python-tk。"
            ;;
    esac
}

_PARTIAL_EXE=""
_PARTIAL_MISS=""
_note_partial() {
    [ -n "$2" ] || return 0
    if [ -z "$_PARTIAL_MISS" ]; then
        _PARTIAL_EXE="$1"
        _PARTIAL_MISS="$2"
        return 0
    fi
    case "$2" in
        *venv-pip*)
            case "$_PARTIAL_MISS" in *venv-pip*) ;; *) _PARTIAL_MISS="venv-pip,$_PARTIAL_MISS" ;; esac ;;
    esac
    case "$2" in
        *tkinter*)
            case "$_PARTIAL_MISS" in *tkinter*) ;; *) _PARTIAL_MISS="${_PARTIAL_MISS:+$_PARTIAL_MISS,}tkinter" ;; esac ;;
    esac
}
_try_candidate() {
    local miss
    _version_ge "$1" 42 || return 1
    miss="$(_missing_caps "$1")"
    if [ -z "$miss" ]; then PY_BOOT="$1"; return 0; fi
    _note_partial "$1" "$miss"
    return 1
}

# 0) 本文件夹已有可用的 .venv（最快，也避免重复下载）
VPY="$ROOT/.venv/bin/python"
if [ -x "$VPY" ] && _venv_ready "$VPY"; then PY_BOOT="$VPY"; fi

# 1) PATH 里的解释器（优先 3.13，其次任意 3.12+，且 venv/pip 与 tkinter 齐全）
if [ -z "$PY_BOOT" ]; then
    for c in python3.13 python3.12 python3 python; do
        if command -v "$c" >/dev/null 2>&1; then
            exe="$(command -v "$c")"
            if _try_candidate "$exe"; then break; fi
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
    # 两轮：先严格找 3.13.15，再接受任意 3.12+
    for want in 31315 0; do
        for exe in "${GLOBAL_CANDIDATES[@]}"; do
            [ -x "$exe" ] || continue
            if [ "$want" -eq 31315 ] 2>/dev/null; then
                exact="$("$exe" -c 'import sys;print(sys.version_info[0]*10000+sys.version_info[1]*100+sys.version_info[2])' 2>/dev/null || echo 0)"
                [ "$exact" -eq 31315 ] 2>/dev/null || continue
            fi
            if _try_candidate "$exe"; then break 2; fi
        done
    done
fi

# Linux 上已有 3.12+ 但缺 tkinter 时，独立 Python 也不能凭空补系统 Tcl/Tk；
# 直接给出系统包命令，避免先下载一大包再失败。
if [ -z "$PY_BOOT" ] && [ -n "$_PARTIAL_MISS" ]; then
    case "$(uname -s 2>/dev/null || echo unknown)" in
        Linux)
            case "$_PARTIAL_MISS" in
                *tkinter*)
                    _hint_broken_python "$_PARTIAL_EXE" "$_PARTIAL_MISS"
                    _fail "❌ 请先安装上面的系统组件，再重新启动。" || return 1
                    ;;
            esac
            ;;
    esac
fi

# 3) 没有就下载固定版本 uv（校验 SHA-256），再用 uv 装固定版本 3.13.15，不碰系统目录
UV_VERSION="0.14.0"
UV_BASE_URL="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}"

_uv_asset() {
    local os arch
    os="$(uname -s 2>/dev/null || echo unknown)"
    arch="$(uname -m 2>/dev/null || echo unknown)"
    case "${os}:${arch}" in
        Darwin:arm64) echo "uv-aarch64-apple-darwin.tar.gz" ;;
        Darwin:x86_64) echo "uv-x86_64-apple-darwin.tar.gz" ;;
        Linux:x86_64) echo "uv-x86_64-unknown-linux-gnu.tar.gz" ;;
        Linux:aarch64|Linux:arm64) echo "uv-aarch64-unknown-linux-gnu.tar.gz" ;;
        *) return 1 ;;
    esac
}

_uv_sha() {
    case "$1" in
        uv-aarch64-apple-darwin.tar.gz)
            echo "9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1" ;;
        uv-x86_64-apple-darwin.tar.gz)
            echo "07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45" ;;
        uv-aarch64-unknown-linux-gnu.tar.gz)
            echo "8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef" ;;
        uv-x86_64-unknown-linux-gnu.tar.gz)
            echo "5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9" ;;
        *) return 1 ;;
    esac
}

_file_sha256() {
    if command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" 2>/dev/null | awk '{print $1}'
    elif command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" 2>/dev/null | awk '{print $1}'
    else
        echo ""
    fi
}

_download_uv() {
    local asset sha tmp archive actual found
    asset="$(_uv_asset)" || {
        echo "❌ 当前系统/架构没有可校验的 uv 发布包，请手动安装 Python 3.13.15。"
        return 1
    }
    sha="$(_uv_sha "$asset")" || {
        echo "❌ 缺少 uv 校验值，请手动安装 Python 3.13.15。"
        return 1
    }
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/lh_uv.XXXXXX" 2>/dev/null)" || {
        echo "❌ 无法创建临时目录，请手动安装 Python 3.13.15。"
        return 1
    }
    archive="$tmp/$asset"
    if ! curl -fL --connect-timeout 20 --max-time 300 --retry 2 -o "$archive" "$UV_BASE_URL/$asset"; then
        rm -rf "$tmp"
        echo "❌ uv 下载失败，请手动安装 Python 3.13.15 后重试。"
        return 1
    fi
    actual="$(_file_sha256 "$archive" | tr 'A-F' 'a-f')"
    if [ "$actual" != "$sha" ]; then
        rm -rf "$tmp"
        echo "❌ uv SHA-256 校验失败，已拒绝安装；请手动安装 Python 3.13.15。"
        return 1
    fi
    if ! tar -xzf "$archive" -C "$tmp" 2>/dev/null; then
        rm -rf "$tmp"
        echo "❌ uv 解压失败，请手动安装 Python 3.13.15。"
        return 1
    fi
    found="$(find "$tmp" -type f -name uv 2>/dev/null | head -n 1)"
    if [ -z "$found" ]; then
        rm -rf "$tmp"
        echo "❌ uv 发布包内未找到可执行文件，请手动安装 Python 3.13.15。"
        return 1
    fi
    mkdir -p "$TOOLS"
    if ! cp "$found" "$UV.tmp.$$" || ! chmod 755 "$UV.tmp.$$" || ! mv -f "$UV.tmp.$$" "$UV"; then
        rm -f "$UV.tmp.$$"
        rm -rf "$tmp"
        echo "❌ uv 安装失败，请手动安装 Python 3.13.15。"
        return 1
    fi
    rm -rf "$tmp"
    return 0
}

_uv_ok() {
    local out
    [ -x "$UV" ] || return 1
    out="$("$UV" --version 2>/dev/null || true)"
    case "$out" in
        "uv ${UV_VERSION}"|"uv ${UV_VERSION} "*) return 0 ;;
        *) return 1 ;;
    esac
}

if [ -z "$PY_BOOT" ]; then
    echo "未检测到完整可用的 Python 3.12+，正在自动下载独立 Python（uv，免管理员）..."
    TOOLS="$ROOT/.tools"
    mkdir -p "$TOOLS"
    UV="$TOOLS/uv"
    if ! _uv_ok; then
        if [ -e "$UV" ]; then
            echo "检测到旧版 uv，正在替换为固定版本 uv ${UV_VERSION}（SHA-256 校验）..."
        fi
        if ! command -v curl >/dev/null 2>&1; then
            _fail "❌ 自动安装需要 curl，请先装 curl 或手动安装 Python 3.13.15。" || return 1
        fi
        _download_uv || { _fail "❌ uv 下载或校验失败，请手动安装 Python 3.13.15 后重试。" || return 1; }
    fi
    if [ ! -x "$UV" ]; then
        _fail "❌ uv 下载失败，请手动安装 Python 3.13.15 后重试。" || return 1
    fi
    "$UV" python install 3.13.15 || { _fail "❌ 独立 Python 3.13.15 安装失败，请检查网络后重试。" || return 1; }
    PYPATH="$("$UV" python find 3.13.15 2>/dev/null)"
    if [ -z "$PYPATH" ] || [ ! -x "$PYPATH" ]; then
        _fail "❌ 独立 Python 3.13.15 安装失败，请检查网络后重试。" || return 1
    fi
    UV_MISS="$(_missing_caps "$PYPATH")"
    if [ -n "$UV_MISS" ] || ! _version_ge "$PYPATH" 42; then
        _hint_broken_python "$PYPATH" "${UV_MISS:-venv-pip,tkinter}"
        _fail "❌ 独立 Python 缺少上述组件，无法启动应用。" || return 1
    fi
    PY_BOOT="$PYPATH"
    echo "已安装独立 Python: $PY_BOOT"
fi

export PY_BOOT

# 直接执行时打印结果，便于手动自检（source 时不打扰）
if [ "$_SOURCED" -eq 0 ]; then
    if [ -n "$PY_BOOT" ]; then
        echo "PY_BOOT=$PY_BOOT"
        "$PY_BOOT" -c 'import sys;print("Python 版本:", sys.version.split()[0])'
        echo "基础设施: venv/pip + tkinter 可用"
    else
        echo "未找到可用 Python。"
        exit 1
    fi
fi
