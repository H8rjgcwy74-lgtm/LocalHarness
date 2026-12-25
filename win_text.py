"""win_text.py — 子进程输出解码（Windows UTF-8 / OEM 代码页兼容）。

Windows 上 Python 可能处于 UTF-8 模式（PYTHONUTF8=1 或 Python 3.15+ 默认），
此时 locale.getpreferredencoding(False) 为 utf-8，而 cmd.exe 内置命令仍按控制台
代码页（如 cp936）输出字节；直接用 text=True 会按首选编码解码成乱码。这里先按
原始字节捕获，UTF-8 严格试探失败再回退控制台 / OEM 代码页。
"""
from __future__ import annotations

import os

import error_log


def windows_console_codepage() -> int:
    """当前控制台输出代码页；无控制台时退回系统 OEM 代码页。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        cp = int(k32.GetConsoleOutputCP() or 0)
        if cp:
            return cp
        return int(k32.GetOEMCP() or 0)
    except Exception as e:
        error_log.swallow("win_text.console_codepage", e)
        return 0


def decode_windows_output(raw: bytes | str | None,
                          codepage: int | None = None) -> str:
    """解码 Windows 子进程输出：UTF-8 严格优先，失败回退 OEM/控制台代码页。"""
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    cp = int(codepage) if codepage is not None else windows_console_codepage()
    if cp:
        try:
            return raw.decode(f"cp{cp}")
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return raw.decode("mbcs", errors="replace")
    except LookupError:
        # 非 Windows 上直接调用该 helper（测试）时没有 mbcs 代码页。
        try:
            return raw.decode("gbk")
        except (LookupError, UnicodeDecodeError):
            return raw.decode("utf-8", errors="replace")


def decode_output(raw: bytes | str | None, *,
                  windows: bool | None = None) -> str:
    """按平台解码子进程原始输出；非 Windows 统一 UTF-8（容错替换）。"""
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    is_win = (os.name == "nt") if windows is None else bool(windows)
    if is_win:
        return decode_windows_output(raw)
    return raw.decode("utf-8", errors="replace")
