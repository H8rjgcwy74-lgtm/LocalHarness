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
from win_text import decode_output


def _is_windows() -> bool:
    return os.name == "nt"


def popen_kwargs() -> dict[str, Any]:
    """让子进程独立成组/会话，便于之后整组终止。"""
    if _is_windows():
        return {"creationflags": getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _poll_exited(proc: Any) -> bool:
    try:
        fn = getattr(proc, "poll", None)
        return bool(fn is not None and fn() is not None)
    except Exception as e:
        error_log.swallow("proc_tree.poll", e)
        return False


def _wait_proc(proc: Any, wait: float) -> bool:
    """等待进程退出；返回是否已退出。"""
    fn = getattr(proc, "wait", None)
    if fn is None:
        return True
    try:
        fn(timeout=max(0.0, float(wait)))
        return True
    except Exception as e:
        error_log.swallow("proc_tree.wait", e)
        return False


def _fallback_kill(proc: Any, pid: int) -> None:
    try:
        if hasattr(proc, "kill"):
            proc.kill()
        elif _is_windows():
            # pid-only Windows fallback：taskkill 已失败，无法安全强杀时不再做其它
            # 猜测；保留给调用方后续超时报告。
            error_log.swallow("proc_tree.kill", "pid-only process has no kill handle")
        else:
            os.kill(pid, signal.SIGKILL)
    except Exception as e:
        error_log.swallow("proc_tree.kill", e)


def kill_process_tree(proc: Any, *, wait: float = 5.0) -> None:
    """proc 可以是 Popen，也可以是 pid。尽力终止整棵树，不抛出。

    Windows：检查 taskkill 返回码，失败记录原因并回退 proc.kill()；无论哪条路径，
    结束动作后都等待进程真正退出（带超时），避免调用方立刻 poll() 仍看到 None。
    """
    if proc is None:
        return
    pid = getattr(proc, "pid", proc)
    try:
        pid = int(pid)
    except Exception:
        return
    if _poll_exited(proc):
        return

    if _is_windows():
        try:
            r = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, timeout=10)
            if getattr(r, "returncode", 1) != 0:
                detail = (decode_output(getattr(r, "stderr", b""), prefer="oem")
                          or decode_output(getattr(r, "stdout", b""),
                                           prefer="oem")).strip()
                error_log.report_error(
                    "proc_tree", "taskkill_failed",
                    RuntimeError(f"pid {pid} rc={getattr(r, 'returncode', '?')}: "
                                 f"{detail[:200]}"), level="warning")
            elif _wait_proc(proc, wait):
                return
        except Exception as e:
            error_log.report_error("proc_tree", "taskkill", e, level="warning")
        if _poll_exited(proc):
            return
        _fallback_kill(proc, pid)
        if not _wait_proc(proc, wait) and not _poll_exited(proc):
            error_log.swallow(
                "proc_tree.wait_timeout",
                RuntimeError(f"pid {pid} still alive after kill fallback"))
        return

    if _poll_exited(proc):
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception as e:
        error_log.swallow("proc_tree.killpg", e)
        _fallback_kill(proc, pid)
    else:
        pass
    if not _wait_proc(proc, wait) and not _poll_exited(proc):
        error_log.swallow(
            "proc_tree.wait_timeout",
            RuntimeError(f"pid {pid} still alive after kill"))
