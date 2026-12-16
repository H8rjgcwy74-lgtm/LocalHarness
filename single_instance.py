"""single_instance.py — 单实例文件锁 + 「请把窗口叫出来」请求。

同一份用户数据目录（app_paths.user_dir()）同时只允许一个 GUI 实例运行：
  * 第一个实例用 flock（Windows 用 msvcrt.locking）独占 instance.lock；
  * 之后启动的实例拿不到锁 → 写 show_window.request 后直接退出；
  * 常驻后台的实例在轮询里发现请求文件 → 还原窗口并删除请求。

进程异常退出时操作系统会自动释放文件锁，不会留下需要手动清理的死锁。
"""
from __future__ import annotations
import error_log

import os
from pathlib import Path

import app_paths


class InstanceLock:
    def __init__(self, base: Path | None = None):
        self.dir = Path(base) if base is not None else app_paths.user_dir()
        self.lock_path = self.dir / "instance.lock"
        self.req_path = self.dir / "show_window.request"
        self._fh = None
        self.held = False

    def acquire(self) -> bool:
        """尝试拿锁。成功返回 True（持有直到 release / 进程退出）。

        锁设施本身出错时放行（返回 True），不因为文件系统问题挡住启动。
        """
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fh = open(self.lock_path, "a+", encoding="utf-8")
        except Exception:
            return True
        try:
            if os.name == "nt":
                import msvcrt
                # msvcrt.locking 锁 1 个字节：空文件先写一个字节占位
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write("\n")
                    fh.flush()
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    fh.close()
                    return False
            else:
                import fcntl
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    fh.close()
                    return False
            try:
                fh.seek(0)
                fh.truncate()
                fh.write(str(os.getpid()))
                fh.flush()
            except Exception as e:
                error_log.swallow("single_instance.InstanceLock.acquire", e)
            self._fh = fh
            self.held = True
            return True
        except Exception:
            try:
                fh.close()
            except Exception as e:
                error_log.swallow("single_instance.InstanceLock.acquire", e)
            return True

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
