"""win_text.py — 子进程输出解码（Windows UTF-8 模式与 OEM/控制台代码页）。

Windows 上子进程输出可能来自：
  * Python（UTF-8 模式 / PYTHONIOENCODING / 普通模式本地代码页）；
  * cmd.exe 自生成输出的内置命令与系统工具（控制台/OEM 代码页，如 cp936）；
  * 现代 CLI 或 type/call 透传内容（UTF-8）。
字节层面 UTF-8 与 GBK 存在不可判定歧义，因此不做启发式猜测：默认按 UTF-8
严格解码、失败回退代码页；已知来源在调用点显式指定（cmd 自生成输出命令 /
系统工具 prefer="oem"，Python 子进程 encoding=python_child_encoding(...)）。
"""
from __future__ import annotations

import codecs
import locale
import os
import re
import sys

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


def windows_oem_codepage() -> int:
    """系统 OEM 代码页（cmd / 控制台程序常用）。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        return int(ctypes.windll.kernel32.GetOEMCP() or 0)
    except Exception as e:
        error_log.swallow("win_text.oem_codepage", e)
        return 0


def _norm_prefer(prefer: str | None) -> str:
    val = "utf8" if prefer is None else str(prefer).strip().lower()
    if val not in ("utf8", "oem"):
        raise ValueError(f"unsupported decode prefer: {prefer!r}")
    return val


def _parse_codepage(codepage: int | str | None) -> int:
    if codepage is None:
        return windows_console_codepage()
    try:
        return int(codepage)
    except (TypeError, ValueError) as e:
        raise ValueError(f"invalid codepage: {codepage!r}") from e


def _decode_with_codepage(raw: bytes, cp: int) -> str | None:
    if cp <= 0:
        return None
    try:
        return raw.decode(f"cp{cp}")
    except (LookupError, UnicodeDecodeError):
        return None


def _gbk_family(cp: int) -> bool:
    return cp in (936, 54936)


def _decode_oem_fallback(raw: bytes, cp: int) -> str | None:
    fallbacks: list[str] = []
    if cp > 0:
        fallbacks.append(f"cp{cp}")
    oem = windows_oem_codepage()
    if oem > 0 and f"cp{oem}" not in fallbacks:
        fallbacks.append(f"cp{oem}")
    if cp > 0 or oem > 0:
        # 仅在中文 GBK 系代码页下尝试 mbcs/gbk，避免 cp1252/cp932 等被误解码成汉字。
        if _gbk_family(cp) or _gbk_family(oem):
            fallbacks.append("mbcs")
            fallbacks.append("gbk")
    else:
        # 非 Windows 上直接调用 helper（测试）时没有系统代码页。
        fallbacks.extend(["mbcs", "gbk"])
    for enc in fallbacks:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return None


def decode_windows_output(raw: bytes | str | None, codepage: int | None = None,
                          *, prefer: str = "utf8") -> str:
    """解码 Windows 子进程输出。

    prefer="utf8"（默认）：UTF-8 严格优先，失败按控制台/OEM 代码页回退；
    prefer="oem"：先按控制台代码页严格解码，失败再尝试 OEM 代码页/mbcs
    （仅 GBK 系代码页追加 gbk），最后以 UTF-8 容错替换兜底。
    """
    pref = _norm_prefer(prefer)
    cp_given = _parse_codepage(codepage) if codepage is not None else None
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    cp = cp_given if cp_given is not None else windows_console_codepage()
    if pref == "oem":
        text = _decode_with_codepage(raw, cp)
        if text is not None:
            return text
        alt = _decode_oem_fallback(raw, cp)
        if alt is not None:
            return alt
        return raw.decode("utf-8", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    text = _decode_with_codepage(raw, cp)
    if text is not None:
        return text
    alt = _decode_oem_fallback(raw, cp)
    if alt is not None:
        return alt
    return raw.decode("utf-8", errors="replace")


def decode_output(raw: bytes | str | None, *, windows: bool | None = None,
                  encoding: str | None = None,
                  prefer: str | None = None) -> str:
    """按平台与调用点已知来源解码子进程原始输出。

    encoding：权威显式编码（如 Python 子进程的 "utf-8" / "cp936"），非法编码报错，
    解码错误按替换符处理；prefer：Windows 默认 "utf8"，"oem" 用于 cmd 自生成
    输出 / 系统工具；非 Windows 默认 UTF-8（容错替换）。
    """
    pref_val = _norm_prefer(prefer) if prefer is not None else "utf8"
    enc = None
    if encoding is not None:
        enc = str(encoding).strip()
        if not enc:
            raise ValueError(f"unknown encoding: {encoding!r}")
        try:
            codecs.lookup(enc)
        except LookupError as e:
            raise ValueError(f"unknown encoding: {encoding!r}") from e
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    if enc:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            return raw.decode(enc, errors="replace")
    is_win = (os.name == "nt") if windows is None else bool(windows)
    if not is_win:
        return raw.decode("utf-8", errors="replace")
    return decode_windows_output(raw, prefer=pref_val)


# 只包含由 cmd 自己生成文本输出的内置命令；type（原样输出文件字节）、call /
# start / for / if（可执行任意子进程或透传内容）不在此列，按默认 UTF-8 优先。
_CMD_OEM_BUILTINS = {
    "assoc", "break", "cd", "chdir", "cls", "color", "copy", "date", "del",
    "dir", "echo", "endlocal", "erase", "exit", "ftype", "goto", "md",
    "mkdir", "move", "path", "pause", "popd", "prompt", "pushd", "rd", "rem",
    "ren", "rename", "rmdir", "set", "setlocal", "shift", "time", "title",
    "ver", "verify", "vol",
}


def cmd_builtin_prefers_oem(command: str) -> bool:
    """cmd /c 命令是否属于 cmd 自生成输出（应按控制台/OEM 代码页解码）。

    * 仅识别确知输出受控制台代码页影响的命令；
    * 支持前置 chcp 切换（chcp 65001 视为 UTF-8；chcp 936 等按后续命令判断）；
    * 不尝试静态推断 .bat 内部 chcp（调用方按默认 UTF-8 优先处理）。
    """
    text = str(command or "").strip()
    if not text:
        return False
    text = re.sub(r"^[\s@(]+", "", text)
    if not text:
        return False
    m = re.match(
        r"(?i)^chcp(?:\s+(\d+))?(?:\s*>\s*\S+)?\s*(?:(?:&&|\|\||&)\s*(.*))?$",
        text)
    if m:
        cp_s = m.group(1)
        rest = (m.group(2) or "").strip()
        if cp_s == "65001":
            return False
        if cp_s and not rest:
            return True       # chcp 936 等自身输出本地化提示
        if not rest:
            return False
        text = re.sub(r"^[\s@(]+", "", rest)
    if re.search(r"(?i)\bchcp\s+65001\b", text):
        return False
    m2 = re.match(r'(?i)^(?:"([^"]+)"|([^\s&|<>()]+))', text)
    if not m2:
        return False
    tok = (m2.group(1) or m2.group(2) or "").strip().lower()
    if tok in _CMD_OEM_BUILTINS:
        return True
    # echo. / echo: / echo( / echo/ 等无空格写法
    return tok.startswith(("echo.", "echo:", "echo(", "echo/"))


def python_child_encoding(argv: list[str] | None = None) -> str:
    """Python 子进程（重定向 stdout/stderr）使用的编码。

    结合 argv 的 -X utf8 / -E / -I 与 PYTHONIOENCODING / PYTHONUTF8 / 本地 locale；
    脚本内 sys.stdout.reconfigure() 无法静态感知（属于已知限制）。
    """
    args = [str(a) for a in (argv or [])]
    utf8_opt: bool | None = None
    for i, a in enumerate(args):
        low = a.lower()
        if low == "-x" and i + 1 < len(args):
            opt = args[i + 1].lower()
            if opt in ("utf8", "utf-8"):
                utf8_opt = True
            elif opt.startswith(("utf8=", "utf-8=")):
                val = opt.split("=", 1)[1]
                utf8_opt = val not in ("0", "false")
        elif low in ("-xutf8", "-xutf-8"):
            utf8_opt = True
    if utf8_opt is True:
        return "utf-8"
    isolated = any(a in ("-I", "-E") for a in args)
    if not isolated:
        io_enc = os.environ.get("PYTHONIOENCODING", "").strip()
        if io_enc:
            enc = io_enc.split(":", 1)[0].strip()
            if enc:
                try:
                    codecs.lookup(enc)
                    return enc
                except LookupError:
                    pass
        if utf8_opt is not False:
            # 父进程自己的 -X utf8 不会被新建子进程继承，只看会被继承的环境变量；
            # Python 3.15+ 默认 UTF-8 模式由下方版本判断覆盖。
            env_utf8 = os.environ.get("PYTHONUTF8", "").strip().lower()
            if env_utf8 not in ("", "0"):
                return "utf-8"
    if utf8_opt is not False and sys.version_info >= (3, 15):
        return "utf-8"
    try:
        return locale.getpreferredencoding(False) or "utf-8"
    except Exception as e:
        error_log.swallow("win_text.python_encoding", e)
        return "utf-8"
