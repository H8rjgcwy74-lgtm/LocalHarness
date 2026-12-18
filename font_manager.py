"""font_manager.py — 中文字体检测与按需安装（Noto Sans CJK SC, SIL OFL 1.1）

界面默认字体依赖系统中文字体；Linux 精简系统/容器里可能没有。这里提供：
  * has_cjk_font(root)：检查 Tk 当前可见的字体族；
  * font_file_installed()：检查用户字体目录里是否已有安装好的文件；
  * download_and_install()：从固定来源下载、校验 SHA-256、原子安装到用户字体目录。

不静默下载；不阻塞启动；失败就保持英文界面。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import error_log
from atomic_write import replace_with_retry

FONT_FILENAME = "NotoSansCJKsc-Regular.otf"
FONT_FAMILY = "Noto Sans CJK SC"
FONT_SIZE = 16437364
FONT_SHA256 = "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b"
FONT_VERSION = "Noto Sans CJK SC Regular (2.004)"
LICENSE_NAME = "SIL Open Font License 1.1"

# 主源：jsDelivr 固定 commit（不可变）；备源：本仓库 release 资产。
FONT_URLS = (
    "https://cdn.jsdelivr.net/gh/notofonts/noto-cjk@f8d157532fbfaeda587e826d4cd5b21a49186f7c/"
    "Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf",
    "https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases/download/v1.0.5/"
    "NotoSansCJKsc-Regular.otf",
)
LICENSE_URL = ("https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases/download/"
               "v1.0.5/LICENSE-NotoSansCJK.txt")

CJK_FAMILIES = (
    "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", "Noto Sans SC",
    "Source Han Sans SC", "WenQuanYi Micro Hei", "Hiragino Sans GB",
    "Arial Unicode MS",
)


def has_cjk_font(root) -> bool:
    """Tk 当前是否能看见任意一个中文字体族（尽力检测，缺字形仍可能漏判）。"""
    try:
        import tkinter.font as tkfont
        fams = set(tkfont.families(root))
        return any(name in fams for name in CJK_FAMILIES)
    except Exception:
        return False


def install_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Fonts"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Microsoft" / "Windows" / "Fonts"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "fonts"


def font_file_installed() -> Path | None:
    p = install_dir() / FONT_FILENAME
    try:
        if not p.is_file() or p.stat().st_size != FONT_SIZE:
            return None
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return p if h.hexdigest() == FONT_SHA256 else None
    except OSError:
        return None


def _download_one(url: str, dest: Path, progress=None, cancel=None) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "LocalHarness/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
        total = FONT_SIZE
        got = 0
        while True:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("cancelled")
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if got > FONT_SIZE + 1024 * 1024:
                raise RuntimeError("font file is larger than expected")
            if progress:
                try:
                    progress(min(99, int(got * 100 / total)))
                except Exception as e:
                    error_log.swallow("font_manager.progress", e)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    if dest.stat().st_size != FONT_SIZE:
        raise RuntimeError(f"size mismatch ({dest.stat().st_size} != {FONT_SIZE})")
    h = hashlib.sha256()
    with open(dest, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    if h.hexdigest() != FONT_SHA256:
        raise RuntimeError("SHA-256 mismatch")


def _register_windows(path: Path) -> None:
    try:
        import ctypes
        gdi = ctypes.windll.gdi32
        gdi.AddFontResourceExW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint,
                                           ctypes.c_void_p]
        gdi.AddFontResourceExW.restype = ctypes.c_int
        gdi.AddFontResourceExW(str(path), 0, None)
        # 通知已运行的程序字体变化；Tk 仍可能需要重启
        user32 = ctypes.windll.user32
        user32.SendMessageTimeoutW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ctypes.POINTER(ctypes.c_size_t)]
        user32.SendMessageTimeoutW(0xFFFF, 0x001D, 0, None, 0x0002, 2000, None)
    except Exception as e:
        error_log.swallow("font_manager.register_windows", e)
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows NT\CurrentVersion\Fonts",
                             0, winreg.KEY_SET_VALUE)
        with key:
            winreg.SetValueEx(key, f"{FONT_FAMILY} (TrueType)", 0,
                              winreg.REG_SZ, FONT_FILENAME)
    except Exception as e:
        error_log.swallow("font_manager.register_windows_registry", e)


def _refresh_font_cache() -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        subprocess.run(["fc-cache", "-f"], check=False, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        error_log.swallow("font_manager.refresh_font_cache", e)


def download_and_install(progress=None, cancel=None) -> tuple[bool, str]:
    """下载并安装字体。返回 (ok, error)。已安装时直接成功。"""
    if font_file_installed():
        return True, ""
    target_dir = install_dir()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, f"{type(e).__name__}: {e}"
    target = target_dir / FONT_FILENAME
    errors = []
    for url in FONT_URLS:
        fd, tmp_name = tempfile.mkstemp(prefix="lh_font_", suffix=".part",
                                        dir=str(target_dir))
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            _download_one(url, tmp, progress=progress, cancel=cancel)
            replace_with_retry(tmp, target)
            try:
                os.chmod(target, 0o644)
            except OSError:
                pass
            if sys.platform == "win32":
                _register_windows(target)
            else:
                _refresh_font_cache()
            if progress:
                try:
                    progress(100)
                except Exception as e:
                    error_log.swallow("font_manager.progress", e)
            return True, ""
        except Exception as e:
            errors.append(f"{url.split('/')[2]}: {type(e).__name__}: {e}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return False, "; ".join(errors)[:500]
