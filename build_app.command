#!/bin/bash
# macOS 双击：构建自包含 Local Harness.app（方案 A），并安装到 ~/Applications。
# 首次需要联网下载 Python / 依赖；构建期间不要关闭终端窗口。
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"
mkdir -p "$ROOT/logs"
LOG="$ROOT/logs/build_app-$(date +%Y%m%d-%H%M%S).log"

# 终端输出同时写入日志，失败后仍可查看完整原因
exec > >(tee -a "$LOG") 2>&1

finish() {
    rc=$?
    trap - EXIT
    echo
    if [ "$rc" -eq 0 ]; then
        echo "完成。应用在：$HOME/Applications/Local Harness.app"
        echo "没有自动打开；需要时在 Finder 里双击即可。"
    else
        echo "构建失败（退出码 $rc）。日志：$LOG"
        echo "常见原因：网络中断、磁盘空间不足，或终端没有读取本文件夹的权限。"
        echo "若提示 Operation not permitted，请把本文件夹移到主目录，或在"
        echo "系统设置 → 隐私与安全性 → 文件与文件夹 中给终端授权后重试。"
    fi
    echo
    read -r -p "按回车关闭..." || true
    exit "$rc"
}
trap finish EXIT

if [ "$(uname -s)" != "Darwin" ]; then
    echo "此脚本只用于 macOS。Windows / Linux 请用 make_app.bat / make_app.sh。"
    exit 1
fi

echo "== 构建自包含 Local Harness.app =="
echo "日志：$LOG"
echo

source "$ROOT/ensure_python.sh" || exit 1

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    echo "首次构建：正在创建 .venv 并安装依赖（可能需要几分钟）..."
    "$PY_BOOT" "$ROOT/bootstrap.py" || exit 1
fi

# 依赖不完整时先修复，避免 PyInstaller 分析到一半才报缺模块
if ! "$PY" -c 'import langchain, langchain_openai, markitdown, docx, pptx, openpyxl, reportlab, dotenv, imageio_ffmpeg' >/dev/null 2>&1; then
    echo "依赖不完整，正在修复..."
    "$PY_BOOT" "$ROOT/bootstrap.py" || exit 1
fi

if ! "$PY" -c 'import PyInstaller' >/dev/null 2>&1; then
    echo "正在补装 PyInstaller..."
    "$PY" -m pip install -r "$ROOT/requirements.txt" || exit 1
fi

echo
echo "开始打包。首次构建通常需要几分钟，构建期间请不要关闭这个窗口。"
echo
"$PY" "$ROOT/build_app.py" --install
