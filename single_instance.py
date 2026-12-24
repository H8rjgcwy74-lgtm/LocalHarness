"""single_instance.py — 单实例文件锁 + 「请把窗口叫出来」请求。

同一份用户数据目录（app_paths.user_dir()）同时只允许一个 GUI 实例运行：
  * 第一个实例用 flock（Windows 用 msvcrt.locking）独占 instance.lock；
  * 之后启动的实例拿不到锁 → 写 show_window.request 后直接退出；
  * 常驻后台的实例在轮询里发现请求文件 → 还原窗口并删除请求。

进程异常退出时操作系统会自动释放文件锁，不会留下需要手动清理的死锁。
"""
from __future__ import annotations
import error_log

import errno
import os
from pathlib import Path

import app_paths


def _report_error(operation: str, exc: BaseException) -> None:
    try:
        error_log.report_error("single_instance", operation, exc, level="error")
    except Exception as e:
        error_log.swallow("single_instance._report_error", e)


def _is_busy_error(exc: BaseException) -> bool:
    """True only when the lock is held by another instance, not on lock failure."""
    if isinstance(exc, BlockingIOError):
        return True
    win = getattr(exc, "winerror", None)
    if win is not None:
        # On Windows an OSError also carries errno=EACCES for ACCESS_DENIED (5);
        # only sharing/lock-violation codes mean "another instance holds it".
        return win in (32, 33)  # ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION
    code = getattr(exc, "errno", None)
    return code in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK)


class InstanceLock:
    def __init__(self, base: Path | None = None):
        self.dir = Path(base) if base is not None else app_paths.user_dir()
        self.lock_path = self.dir / "instance.lock"
        self.req_path = self.dir / "show_window.request"
        self._fh = None
        self.held = False
        self.last_error = ""

    def acquire(self) -> bool:
        """尝试拿锁。成功返回 True（持有直到 release / 进程退出）。

        锁设施本身出错时 fail-closed（返回 False 并记录 last_error），
        避免单实例保护静默失效开出两个实例；已持有锁时 last_error 为空。
        """
        self.last_error = ""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            try:
                fh = open(self.lock_path, "r+b")
            except FileNotFoundError:
                fh = open(self.lock_path, "w+b")
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            _report_error("open_lock", e)
            return False
        try:
            # 只在文件为空时补占位字节（此时还没有实例能持锁）；拿到锁后
            # 先写 PID 再截断，避免 Windows 上出现“先截断到 0”被另一实例
            # 写入触发误判的竞态。
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as e:
                    fh.close()
                    if _is_busy_error(e):
                        return False
                    self.last_error = f"{type(e).__name__}: {e}"
                    _report_error("lock", e)
                    return False
            else:
                import fcntl
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as e:
                    fh.close()
                    if _is_busy_error(e):
                        return False
                    self.last_error = f"{type(e).__name__}: {e}"
                    _report_error("lock", e)
                    return False
            try:
                payload = str(os.getpid()).encode("ascii")
                fh.seek(0)
                fh.write(payload)
                fh.truncate(len(payload))
                fh.flush()
            except Exception as e:
                error_log.swallow("single_instance.InstanceLock.acquire", e)
            self._fh = fh
            self.held = True
            return True
        except Exception as e:
            try:
                fh.close()
            except Exception as e2:
                error_log.swallow("single_instance.InstanceLock.acquire", e2)
            self.last_error = f"{type(e).__name__}: {e}"
            _report_error("acquire", e)
            return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name != "nt":
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except Exception as e:
            error_log.swallow("single_instance.InstanceLock.release", e)
        try:
            self._fh.close()
        except Exception as e:
            error_log.swallow("single_instance.InstanceLock.release", e)
        self._fh = None
        self.held = False

    def request_show(self) -> None:
        """后启动实例调用：请已有实例把窗口叫出来。"""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.req_path.write_text(str(os.getpid()), encoding="utf-8")
        except Exception as e:
            error_log.swallow("single_instance.InstanceLock.request_show", e)

    def consume_show_request(self) -> bool:
        """常驻实例轮询调用：有请求就消费掉并返回 True。"""
        try:
            if self.req_path.exists():
                self.req_path.unlink()
                return True
        except FileNotFoundError:
            return False
        except Exception:
            return False
        return False
