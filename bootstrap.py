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

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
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
            _python_command(exe) + ["-c", "import sys;print(sys.version_info[0],sys.version_info[1])"],
            stderr=subprocess.DEVNULL, timeout=15)
        a, b = out.decode().strip().split()
        return int(a), int(b)
    except Exception:
        return None


# 固定版本：uv 兜底下载时一律装这个版本，避免版本漂移
PYTHON_VERSION = "3.13.15"
UV_VERSION = "0.14.0"
UV_SHA256 = {
    "uv-aarch64-apple-darwin.tar.gz":
        "9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1",
    "uv-x86_64-apple-darwin.tar.gz":
        "07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45",
    "uv-aarch64-unknown-linux-gnu.tar.gz":
        "8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef",
    "uv-x86_64-unknown-linux-gnu.tar.gz":
        "5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9",
    "uv-aarch64-pc-windows-msvc.zip":
        "8499027486706f43a068b484e8ff22cc2eafe84d9207da46de848832544ff404",
    "uv-x86_64-pc-windows-msvc.zip":
        "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f",
}
UV_MAX_BYTES = 80 * 1024 * 1024
UV_MAX_SECONDS = 300


def _python_command(py: str | Path) -> list[str]:
    """Turn a find_python() result into argv without splitting spaced paths.

    Only the Windows py launcher is returned as "path/to/py.exe -3"; regular
    interpreter paths may contain spaces and must stay a single argv item.
    """
    s = str(py)
    if s.endswith(" -3"):
        exe = s[:-3]
        base = exe.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base in ("py", "py.exe", "py.bat", "py.cmd"):
            return [exe, "-3"]
    return [s]


_CAP_CHECKS = (
    ("venv-pip", "import venv, ensurepip"),
    ("tkinter", "import tkinter"),
)


def _missing_capabilities(py: str | Path) -> list[str]:
    """Return missing launcher prerequisites for a base interpreter.

    Debian/Ubuntu/Mint split venv/pip and tkinter into system packages, so a
    version-only check can pick a Python that cannot bootstrap or show a GUI.
    """
    argv = _python_command(py)
    missing: list[str] = []
    for label, code in _CAP_CHECKS:
        try:
            rc = subprocess.call(argv + ["-c", code],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, timeout=30)
        except Exception:
            rc = 1
        if rc != 0:
            missing.append(label)
    return missing


def _print_prereq_error(py: str | Path, missing: list[str]) -> None:
    print(f"❌ Python 环境缺少基础设施组件：{py}")
    if "venv-pip" in missing:
        print("  - 缺少 venv / pip（ensurepip，无法创建 .venv）")
    if "tkinter" in missing:
        print("  - 缺少 tkinter（图形界面需要）")
    if sys.platform.startswith("linux"):
        print("Debian / Ubuntu / Mint 请执行：sudo apt install python3-venv python3-tk")
        print("Fedora 请执行：sudo dnf install python3-tkinter")
    elif sys.platform == "darwin":
        print("请安装 python.org 官方 Python 3.12+（自带 venv 与 tkinter），"
              "或给 Homebrew Python 另装对应版本的 python-tk。")
    else:
        print("请安装官方 Python 3.12+，并勾选 pip 与 tcl/tk 组件。")


def _safe_extract_tar(tf: tarfile.TarFile, dest: Path) -> None:
    """Reject absolute paths, traversal and links before extracting to dest."""
    dest_r = dest.resolve()
    for member in tf.getmembers():
        name = str(member.name or "")
        parts = Path(name).parts
        if (not name or Path(name).is_absolute() or ".." in parts
                or member.issym() or member.islnk() or member.isdev()):
            raise RuntimeError(f"unsafe tar member: {name!r}")
        target = (dest_r / name).resolve()
        if target != dest_r and dest_r not in target.parents:
            raise RuntimeError(f"tar member escapes destination: {name!r}")
    try:
        tf.extractall(dest_r, filter="data")
    except TypeError:
        tf.extractall(dest_r)


def _uv_matches_pin(uv_path: Path) -> bool:
    try:
        out = subprocess.check_output(
            [str(uv_path), "--version"], stderr=subprocess.DEVNULL, timeout=15)
        text = out.decode("utf-8", "replace").strip()
        return text.split()[:2] == ["uv", UV_VERSION]
    except Exception:
        return False


def _uv_asset_for(sys_platform: str | None = None, machine: str | None = None) -> tuple[str, str]:
    plat = str(sys_platform if sys_platform is not None else sys.platform).lower()
    mach = str(machine if machine is not None else platform.machine()).lower()
    if mach in ("arm64", "aarch64"):
        arch = "aarch64"
    elif mach in ("x86_64", "amd64", "x64"):
        arch = "x86_64"
    else:
        raise RuntimeError(f"unsupported CPU architecture for uv: {mach}")
    if plat == "darwin":
        asset = f"uv-{arch}-apple-darwin.tar.gz"
    elif plat.startswith("linux"):
        asset = f"uv-{arch}-unknown-linux-gnu.tar.gz"
    elif plat in ("win32", "cygwin"):
        asset = f"uv-{arch}-pc-windows-msvc.zip"
    else:
        raise RuntimeError(f"unsupported platform for uv: {plat}")
    sha = UV_SHA256.get(asset)
    if not sha:
        raise RuntimeError(f"no pinned SHA-256 for uv asset: {asset}")
    return asset, sha


def _download_verified_uv(uv_path: Path) -> None:
    """Download the pinned uv release and verify its SHA-256 before extraction."""
    asset, expected = _uv_asset_for()
    url = f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/{asset}"
    tmp_dest = uv_path.with_name(uv_path.name + f".tmp.{os.getpid()}")
    try:
        with tempfile.TemporaryDirectory(prefix="lh_uv_") as td:
            work = Path(td)
            archive = work / asset
            deadline = time.monotonic() + UV_MAX_SECONDS
            total = 0
            with urllib.request.urlopen(url, timeout=60) as resp, archive.open("wb") as f:
                if not str(resp.geturl() or "").lower().startswith("https://"):
                    raise RuntimeError(f"uv download was redirected to a non-HTTPS URL: {resp.geturl()!r}")
                while True:
                    if time.monotonic() > deadline:
                        raise RuntimeError("uv download timed out")
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > UV_MAX_BYTES:
                        raise RuntimeError(f"uv download exceeds {UV_MAX_BYTES} bytes")
                    f.write(chunk)
            h = hashlib.sha256()
            with archive.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            actual = h.hexdigest().lower()
            if actual != expected.lower():
                raise RuntimeError(
                    f"uv SHA-256 mismatch for {asset}: expected {expected}, got {actual}")
            extract = work / "x"
            extract.mkdir()
            if asset.endswith(".zip"):
                with zipfile.ZipFile(archive) as z:
                    z.extractall(extract)
            else:
                with tarfile.open(archive, "r:gz") as tf:
                    _safe_extract_tar(tf, extract)
            found = next((p for p in extract.rglob(uv_path.name) if p.is_file()), None)
            if found is None:
                raise RuntimeError(f"{uv_path.name} not found inside {asset}")
            shutil.copy2(found, tmp_dest)
            tmp_dest.chmod(0o755)
            os.replace(tmp_dest, uv_path)
    finally:
        try:
            if tmp_dest.exists():
                tmp_dest.unlink()
        except OSError:
            pass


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
            if v and v >= MIN and not _missing_capabilities(exe):
                return exe
    return None


def _uv_python() -> str | None:
    """本机没有可用的 3.12+ 时，用官方 uv 下载免管理员的独立 Python（固定 3.13.15）。"""
    tools = ROOT / ".tools"
    if not tools.exists():
        tools.mkdir(parents=True)
    uv = tools / ("uv.exe" if sys.platform == "win32" else "uv")
    if not uv.exists() or not _uv_matches_pin(uv):
        if uv.exists():
            print(f"检测到旧版 uv，正在替换为固定版本 uv {UV_VERSION}（SHA-256 校验）...")
        else:
            print(f"未检测到具备 venv/pip 与 tkinter 的 Python 3.12+，"
                  f"正在下载独立 Python {PYTHON_VERSION}"
                  f"（uv {UV_VERSION}，固定版本 + SHA-256 校验，免管理员）...")
        try:
            _download_verified_uv(uv)
        except Exception as e:
            print(f"❌ uv 下载或校验失败: {e}")
            return None
    if not uv.exists():
        print("❌ uv 未下载成功，请手动安装 Python 3.12+。")
        return None
    try:
        r = subprocess.run([str(uv), "python", "install", PYTHON_VERSION],
                           timeout=600)
        if r.returncode != 0:
            print("❌ 独立 Python 安装失败，请检查网络后重试。")
            return None
        out = subprocess.check_output([str(uv), "python", "find", PYTHON_VERSION],
                                      stderr=subprocess.DEVNULL, timeout=60)
        found = out.decode().strip()
    except Exception as e:
        print(f"❌ 独立 Python 安装失败: {e}")
        return None
    if not found:
        return None
    missing = _missing_capabilities(found)
    if missing:
        _print_prereq_error(found, missing)
        return None
    return found


def find_python() -> str | None:
    """优先选择 3.12+ 且 venv/pip 与 tkinter 齐全的解释器，否则用 uv 兜底。"""
    partial: list[tuple[str, list[str]]] = []

    def consider(exe: str | None) -> str | None:
        if not exe:
            return None
        v = _py_version(exe)
        if not v or v < MIN:
            return None
        missing = _missing_capabilities(exe)
        if not missing:
            return exe
        partial.append((exe, missing))
        return None

    found = consider(sys.executable)
    if found:
        return found
    for name in ("python3.13", "python3.12", "python3", "python"):
        found = consider(shutil.which(name))
        if found:
            return found
    py_exe = shutil.which("py")
    if py_exe:  # Windows launcher: py -3
        for flag in ("-3", ""):
            found = consider(py_exe + (" " + flag if flag else ""))
            if found:
                return found
    # PATH 找不到（如 Finder 双击，PATH 只有 /usr/bin）时，主动扫描全局安装路径
    found = _global_python()
    if found:
        return found
    # Linux 上已有 3.12+ 但缺 tkinter 时，独立 Python 也补不了系统 Tcl/Tk；
    # 直接给出系统包命令，避免先下载一大包再失败。
    if sys.platform.startswith("linux"):
        for exe, missing in partial:
            if "tkinter" in missing:
                _print_prereq_error(exe, missing)
                return None
    found = _uv_python()
    if found:
        return found
    if partial:
        _print_prereq_error(partial[0][0], partial[0][1])
    else:
        print("❌ 未找到可用的 Python 3.12+（需包含 venv/pip 与 tkinter）。")
    return None


def venv_python() -> Path:
    if sys.platform == "win32":
        return VENV / "Scripts" / "python.exe"
    return VENV / "bin" / "python"


def healthy(py: Path | str) -> bool:
    argv = _python_command(py)
    if not Path(argv[0]).exists() and not shutil.which(argv[0]):
        return False
    code = "import " + ", ".join(IMPORT_CHECK)
    try:
        return subprocess.call(argv + ["-c", code],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=60) == 0
    except Exception:
        return False


def _warn_tk(py: Path) -> bool:
    """GUI 需要 tkinter；Linux 上是系统包，pip 装不了。返回是否可用。"""
    try:
        subprocess.check_output([str(py), "-c", "import tkinter"],
                                stderr=subprocess.DEVNULL, timeout=30)
        return True
    except Exception:
        print(f"❌ 当前 Python 环境缺少 tkinter：{py}")
        if sys.platform.startswith("linux"):
            print("请安装系统包 python3-tk（Debian/Ubuntu/Mint: "
                  "sudo apt install python3-tk；Fedora: sudo dnf install python3-tkinter）。")
        else:
            print("请安装带 tkinter 的 python.org 官方 Python 3.12+。")
        return False


def main() -> int:
    force = "--force" in sys.argv
    print("== Local Harness 环境安装 ==")
    print(f"文件夹: {ROOT}")

    py = find_python()
    if not py:
        print("❌ 无法启动：缺少可用的 Python 3.12+ 环境。")
        return 1
    missing = _missing_capabilities(py)
    if missing:
        _print_prereq_error(py, missing)
        return 1
    print(f"使用解释器: {py}")

    target = venv_python()
    if target.exists() and healthy(target) and not force:
        print(f"✅ .venv 已就绪：{target}（如需重建加 --force）")
        if not _warn_tk(target):
            return 1
        try:
            (VENV / ".deps_ok").write_text("ok\n", encoding="utf-8")
        except Exception as e:
            error_log.swallow("bootstrap.main", e)
        return 0

    if VENV.exists():
        print("移除旧 .venv ...")
        shutil.rmtree(VENV, ignore_errors=True)
        if VENV.exists():
            print("❌ 旧 .venv 无法完全删除（可能被占用），请关闭相关进程后重试，或手动删除该目录。")
            return 1

    py_cmd = _python_command(py)
    print("创建 .venv ...")
    try:
        subprocess.check_call(py_cmd + ["-m", "venv", str(VENV)])
    except Exception as e:
        print(f"❌ 创建 venv 失败: {e}")
        if sys.platform.startswith("linux"):
            print("请确认系统 Python 具备 venv/pip（Debian/Ubuntu/Mint: "
                  "sudo apt install python3-venv）。")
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

    if not _warn_tk(target):
        return 1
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
