"""atomic_write.py — 跨平台原子写与文件替换。

Windows 上目标文件正被另一个线程/进程读取时，MoveFileEx（Path.replace）
可能抛 PermissionError [WinError 5]。这里用“临时文件 + 有限重试”处理，
避免状态文件、配置文件和缓存文件偶发写失败。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

_FIXED_LOCKS: dict[str, threading.Lock] = {}
_FIXED_GUARD = threading.Lock()


def _tmp_path(path: Path, unique: bool) -> Path:
    if unique:
        return path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    return path.with_name(f"{path.name}.tmp")


def _cleanup(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _fixed_lock(key: str) -> threading.Lock:
    with _FIXED_GUARD:
        lock = _FIXED_LOCKS.get(key)
        if lock is None:
            lock = _FIXED_LOCKS[key] = threading.Lock()
        return lock


def _replace_loop(tmp: Path, target: Path, text: str, *, encoding: str,
                  mode: int | None, attempts: int, delay: float) -> None:
    last: OSError | None = None
    for attempt in range(max(1, attempts)):
        try:
            if mode is not None:
                # 从创建起就用目标权限（不被 umask 放宽），避免 tmp 短暂全局可读
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
                with os.fdopen(fd, "w", encoding=encoding) as f:
                    f.write(text)
            else:
                tmp.write_text(text, encoding=encoding)
            if mode is not None:
                try:
                    tmp.chmod(mode)
                except OSError:
                    pass
            tmp.replace(target)
            return
        except PermissionError as e:
            last = e
            if attempt + 1 >= attempts:
                break
            time.sleep(max(0.0, delay) * (attempt + 1))
        except BaseException:
            _cleanup(tmp)
            raise
    _cleanup(tmp)
    raise last if last is not None else OSError(f"atomic write failed: {target}")


def replace_with_retry(tmp: Path, target: Path, *, attempts: int = 6,
                       delay: float = 0.02) -> None:
    """把一个已经写好的临时文件替换到目标；Windows 并发读时重试。"""
    last: OSError | None = None
    for attempt in range(max(1, attempts)):
        try:
            tmp.replace(target)
            return
        except PermissionError as e:
            last = e
            if attempt + 1 >= attempts:
                break
            time.sleep(max(0.0, delay) * (attempt + 1))
        except BaseException:
            _cleanup(tmp)
            raise
    _cleanup(tmp)
    raise last if last is not None else OSError(f"atomic replace failed: {target}")


def atomic_write(path: Path, text: str, *, encoding: str = "utf-8",
                 mode: int | None = None, attempts: int = 6,
                 delay: float = 0.02, unique: bool = True) -> None:
    """原子写文本：临时文件 → 可选 chmod → 带重试替换。

    unique=True 用于并发写者/普通数据；False 使用固定的 `<name>.tmp`，
    适合必须被沙箱保护名单精确覆盖的敏感配置（.env / mcp.json）。
    """
    path = Path(path)
    tmp = _tmp_path(path, unique)
    if unique:
        _write(path, tmp, text, encoding=encoding, mode=mode,
               attempts=attempts, delay=delay)
        return
    with _fixed_lock(str(tmp)):
        _write(path, tmp, text, encoding=encoding, mode=mode,
               attempts=attempts, delay=delay)


def _write(path: Path, tmp: Path, text: str, *, encoding: str,
           mode: int | None, attempts: int, delay: float) -> None:
    _cleanup(tmp)  # 上一次失败可能留下同名临时文件
    _replace_loop(tmp, path, text, encoding=encoding, mode=mode,
                  attempts=attempts, delay=delay)
