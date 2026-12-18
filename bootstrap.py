#!/usr/bin/env python3
"""
bootstrap.py — 跨平台依赖安装器（Mac / Linux / Windows 通用）

    python3 bootstrap.py             # 创建/修复 .venv 并按 requirements.txt 装依赖
    python3 bootstrap.py --force     # 强制重建 .venv
    Windows: py -3 bootstrap.py

不需要管理员权限，不碰系统 Python；只在本文件夹里建 .venv。
启动器（start.command / start.sh / start.bat）在 .venv 缺失时会自动调用它。
"""

from __future__ import annotations
import error_log

import os
import sys
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
MIN = (3, 12)
IMPORT_CHECK = ("langchain", "langchain_openai", "markitdown", "docx",
                "pptx", "openpyxl", "reportlab", "dotenv",
                "imageio_ffmpeg")


def _py_version(exe: str) -> tuple[int, int] | None:
    try:
        out = subprocess.check_output(
            [exe, "-c", "import sys;print(sys.version_info[0],sys.version_info[1])"],
            stderr=subprocess.DEVNULL, timeout=15)
        a, b = out.decode().strip().split()
        return int(a), int(b)
    except Exception:
        return None


# 固定版本：uv 兜底下载时一律装这个版本，避免版本漂移
PYTHON_VERSION = "3.13.15"


def _global_python() -> str | None:
    """主动扫描常见全局安装路径（Finder 双击时 PATH 只有 /usr/bin 看不到它们）。"""
    if sys.platform == "win32":
        cands = [
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python313\python.exe"),
            r"C:\Python313\python.exe",
            r"C:\Program Files\Python313\python.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python312\python.exe"),
        ]
    else:
        cands = [
            "/usr/local/bin/python3.13", "/usr/local/bin/python3",
            "/opt/homebrew/bin/python3.13", "/opt/homebrew/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3",
            os.path.expanduser("~/hb/bin/python3.13"),
            os.path.expanduser("~/homebrew/bin/python3.13"),
            os.path.expanduser("~/.pyenv/versions/3.13.15/bin/python3"),
            os.path.expanduser("~/miniconda3/bin/python3"),
            os.path.expanduser("~/anaconda3/bin/python3"),
        ]
    for exe in cands:
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            v = _py_version(exe)
            if v and v >= MIN:
                return exe
    return None


def _uv_python() -> str | None:
    """本机没有 3.12+ 时，用官方 uv 下载免管理员的独立 Python（固定 3.13.15）。"""
    tools = ROOT / ".tools"
    if not tools.exists():
        tools.mkdir(parents=True)
    uv = tools / ("uv.exe" if sys.platform == "win32" else "uv")
    if not uv.exists():
        print(f"未检测到 Python 3.12+，正在下载独立 Python {PYTHON_VERSION}（uv，免管理员）...")
        try:
            if sys.platform == "win32":
                env = dict(os.environ, UV_INSTALL_DIR=str(tools))
                subprocess.check_call(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                     "-Command", "irm https://astral.sh/uv/install.ps1 | iex"],
                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                env = dict(os.environ, UV_INSTALL_DIR=str(tools))
                subprocess.check_call(
                    ["sh", "-c", "curl -LsSf https://astral.sh/uv/install.sh | sh"],
                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print(f"❌ uv 下载失败: {e}")
            return None
    if not uv.exists():
        print("❌ uv 未下载成功，请手动安装 Python 3.12+。")
        return None
    try:
        subprocess.check_call([str(uv), "python", "install", PYTHON_VERSION])
        out = subprocess.check_output([str(uv), "python", "find", PYTHON_VERSION],
                                      stderr=subprocess.DEVNULL)
        return out.decode().strip()
    except Exception as e:
        print(f"❌ 独立 Python 安装失败: {e}")
        return None


def find_python() -> str | None:
    """优先当前解释器（够新就用），否则探测本机 3.12+，再不行自动下载。"""
    if sys.version_info >= MIN:
        return sys.executable
    candidates = ["python3.13", "python3.12", "python3",
                  "python", "py"]
    for name in candidates:
        exe = shutil.which(name)
        if not exe:
            continue
        if name == "py":  # Windows launcher: py -3
            for flag in ("-3", ""):
                cmd = [exe] + ([flag] if flag else []) + [
                    "-c", "import sys;print(sys.version_info[0],sys.version_info[1])"]
                try:
                    out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=15)
                    a, b = out.decode().strip().split()
                    if (int(a), int(b)) >= MIN:
                        return exe + (" -3" if flag else "")
                except Exception as e:
                    error_log.swallow("bootstrap.find_python", e)
            continue
        v = _py_version(exe)
        if v and v >= MIN:
            return exe
    # PATH 找不到（如 Finder 双击，PATH 只有 /usr/bin）时，主动扫描全局安装路径
    found = _global_python()
    if found:
        return found
    return _uv_python()


def venv_python() -> Path:
    if sys.platform == "win32":
        return VENV / "Scripts" / "python.exe"
    return VENV / "bin" / "python"


def healthy(py: Path) -> bool:
    if not py.exists():
        return False
    code = "import " + ", ".join(IMPORT_CHECK)
    try:
        return subprocess.call([str(py), "-c", code],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=60) == 0
    except Exception:
        return False


def _warn_tk(py: Path):
    """GUI 需要 tkinter；Linux 上是系统包，pip 装不了。"""
    try:
        subprocess.check_output([str(py), "-c", "import tkinter"],
                                stderr=subprocess.DEVNULL, timeout=30)
    except Exception:
        if sys.platform.startswith("linux"):
            print("⚠️ 缺少 tkinter：GUI 会启动失败。请装系统包 python3-tk "
                  "（Debian/Ubuntu: sudo apt install python3-tk；Fedora: sudo dnf install python3-tkinter）。")
        else:
            print("⚠️ 缺少 tkinter：GUI 可能无法启动，请重装 Python 3.12+（python.org 安装包自带）。")


def main() -> int:
    force = "--force" in sys.argv
    print("== Local Harness 环境安装 ==")
    print(f"文件夹: {ROOT}")

    py = find_python()
    if not py:
        print("❌ 没找到 Python 3.12+。请先安装 Python 3.12 或更新版本。")
        return 1
    print(f"使用解释器: {py}")

    target = venv_python()
    if target.exists() and healthy(target) and not force:
        print(f"✅ .venv 已就绪：{target}（如需重建加 --force）")
        _warn_tk(target)
        try:
            (VENV / ".deps_ok").write_text("ok\n", encoding="utf-8")
        except Exception as e:
            error_log.swallow("bootstrap.main", e)
        return 0

    if VENV.exists():
        print("移除旧 .venv ...")
        shutil.rmtree(VENV, ignore_errors=True)

    # Windows 的 "py -3" 是两个 token
    py_cmd = py.split() if " " in py else [py]
    print("创建 .venv ...")
    try:
        subprocess.check_call(py_cmd + ["-m", "venv", str(VENV)])
    except Exception as e:
        print(f"❌ 创建 venv 失败: {e}")
        return 1

    target = venv_python()
    print("升级 pip ...")
    subprocess.call([str(target), "-m", "pip", "install", "--upgrade", "pip"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("安装依赖（按 requirements.txt，首次约几分钟）...")
    try:
        subprocess.check_call([str(target), "-m", "pip", "install", "--no-compile",
                               "-r", str(ROOT / "requirements.txt")])
    except Exception as e:
        print(f"❌ 依赖安装失败: {e}")
        return 1

    if not healthy(target):
        print("❌ 依赖自检未通过，请重新运行一次 bootstrap。")
        return 1

    _warn_tk(target)
    # 标记依赖已自检，启动器就不用每次 import 一堆重型库
    try:
        (VENV / ".deps_ok").write_text("ok\n", encoding="utf-8")
    except Exception as e:
        error_log.swallow("bootstrap.main", e)
    print("✅ 依赖安装完成。")
    if sys.platform == "win32":
        print("以后双击 start.bat 启动（不用选解释器）。")
    else:
        print("以后运行 ./start.command（Mac 双击）或 ./start.sh 启动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
