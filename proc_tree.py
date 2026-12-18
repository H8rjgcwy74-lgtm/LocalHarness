"""proc_tree.py — 跨平台结束整棵子进程树。

Windows 没有 POSIX 进程组；只 kill 主进程会留下 npx/uvx、shell 派生的孤儿。
这里统一用 taskkill /F /T /PID，POSIX 用 killpg(SIGKILL)，失败再回退主进程。
"""
from __future__ import annotations

import os
import signal
import subprocess
from typing import Any

import error_log


def popen_kwargs() -> dict[str, Any]:
    """让子进程独立成组/会话，便于之后整组终止。"""
    if os.name == "nt":
        return {"creationflags": getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def kill_process_tree(proc: Any, *, wait: float = 5.0) -> None:
    """proc 可以是 Popen，也可以是 pid。尽力终止整棵树，不抛出。"""
    if proc is None:
        return
    pid = getattr(proc, "pid", proc)
    try:
        pid = int(pid)
    except Exception:
        return

    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        except Exception as e:
            error_log.swallow("proc_tree.taskkill", e)
        if hasattr(proc, "wait"):
            try:
                proc.wait(timeout=wait)
                return
            except Exception as e:
                error_log.swallow("proc_tree.wait", e)
        if hasattr(proc, "kill"):
            try:
                proc.kill()
            except Exception as e:
                error_log.swallow("proc_tree.kill", e)
        return

    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception as e:
        error_log.swallow("proc_tree.killpg", e)
        try:
            if hasattr(proc, "kill"):
                proc.kill()
            else:
                os.kill(pid, signal.SIGKILL)
        except Exception as e2:
            error_log.swallow("proc_tree.kill", e2)
        return
    if hasattr(proc, "wait"):
        try:
            proc.wait(timeout=wait)
        except Exception as e:
            error_log.swallow("proc_tree.wait", e)
