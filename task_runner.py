"""task_runner.py — 后台子任务调度（BETA）

设计：
  * 主 agent 通过 spawn_child 工具把长任务派到后台；子任务用的是**同一个 graph**，
    但独立的 messages 列表（graph 无状态，state 全部随 messages 传入），互不踩踏。
  * 调度模式：并发（线程池）或串行（FIFO 单线程），由调用方指定。
  * 结果不直接写会话历史，而是放进 inbox，由主 agent 每轮取出来注入、汇总后统一输出。
  * 状态只在三个转换点写盘：start / finish / cancel（不做实时日志流）。
  * 审计 run_id 通过 thread-local 自动注入（见 audit_log.current_run_id）。
"""
from __future__ import annotations

import json
import queue
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class TaskRunner:
    """后台子任务调度器。线程安全：所有状态变更在 _lock 下完成。"""

    def __init__(self, ws: Path, audit: Any = None, max_workers: int = 3,
                 on_finish: Callable[[str, str], None] | None = None):
        self.ws = Path(ws).resolve()
        self.dir = self.ws / "task_runs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "index.json"
        self.audit = audit
        self._lock = threading.RLock()
        # (run_id, text, ok, kind)；kind ∈ agent / exec / user，主 agent 据此选择包装
        self._inbox: queue.Queue[tuple[str, str, bool, str]] = queue.Queue()
        self._runs: dict[str, dict] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._procs: dict[str, Any] = {}          # exec 任务的 Popen 句柄，供精确 kill
        self._exec_executor: Callable[..., str] | None = None  # exec（纯进程）执行器
        self._media_executor: Callable[..., str] | None = None  # 媒体生成执行器
        # outstanding：已 submit 但结果尚未投递到 inbox 的任务数。
        # 用于编排循环的停止判断，消除「状态已 finish 但 inbox 还没 put」的竞态窗口。
        self._outstanding = 0
        self._pool = ThreadPoolExecutor(max_workers=max(1, max_workers),
                                        thread_name_prefix="lh-child")
        self._serial = threading.Lock()          # 串行模式用
        self._max_workers = max(1, max_workers)
        self._on_finish = on_finish              # 可选：结果落盘回调
        self._index = self._load_index()

    # ---------- 持久化 ----------
    def _load_index(self) -> dict:
        if not self.index_path.exists():
            return {"version": 1, "runs": []}
        try:
            obj = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("runs"), list):
                # 进程重启后：running / pending 标记成 interrupted（僵尸）
                for r in obj["runs"]:
                    if r.get("status") in ("running", "pending"):
                        r["status"] = "interrupted"
                        r["updated_at"] = _now()
                return obj
        except Exception:
            pass
        return {"version": 1, "runs": []}

    def _save_index(self):
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._index, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.index_path)

    def _persist(self, run_id: str):
        """把单个 run 的元数据写盘 + 更新 index。调用方必须持 _lock。"""
        rec = dict(self._runs.get(run_id, {}))
        (self.dir / f"{run_id}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        for i, old in enumerate(self._index["runs"]):
            if old.get("id") == run_id:
                self._index["runs"][i] = rec
                break
        else:
            self._index["runs"].append(rec)
        self._save_index()

    def _audit(self, event: str, run_id: str, data: dict | None = None,
               session_id: str = ""):
        if self.audit is None:
            return
        try:
            self.audit.log(event, session_id=session_id, actor="agent",
                           run_id=run_id, data=data or {})
        except Exception:
            pass

    # ---------- 提交与执行 ----------
    def submit(self, prompt: str, *, mode: str = "parallel",
               session_id: str = "", depends_on: str | None = None,
               kind: str = "agent", payload: dict | None = None) -> dict:
        """创建后台任务。mode: parallel | serial；
        kind: agent(子代理) | exec(纯命令) | media(媒体生成)。
        payload: 执行参数（exec: command/language/timeout；media: kind/steps/seed/...），
        不写进 prompt 展示。返回任务元数据。"""
        kind = kind if kind in ("exec", "media") else "agent"
        run_id = "r_" + uuid.uuid4().hex[:12]
        rec = {
            "id": run_id,
            "session_id": session_id,
            "kind": kind,
            "prompt": prompt[:2000],
            "mode": "serial" if mode == "serial" else "parallel",
            "depends_on": depends_on or "",
            "status": "pending",
            "created_at": _now(),
            "updated_at": _now(),
            "finished_at": "",
            "result_preview": "",
            "error": "",
        }
        if kind in ("exec", "media") and payload:
            rec["payload"] = dict(payload)
        with self._lock:
            self._runs[run_id] = rec
            self._cancel[run_id] = threading.Event()
            # media 是纯后台生成：不参与「同回合等待」的计数，用户可继续聊天
            if kind != "media":
                self._outstanding += 1
            self._persist(run_id)
        self._audit("task.start", run_id, {"mode": rec["mode"], "kind": kind,
                                           "prompt": prompt[:400]}, session_id)
        self._pool.submit(self._execute, run_id, prompt, rec["mode"],
                          kind, payload or {})
        return dict(rec)

    def _execute(self, run_id: str, prompt: str, mode: str,
                 kind: str = "agent", payload: dict | None = None):
        """在线程池里跑一个后台任务。agent 用模型执行器；exec 用纯进程执行器。"""
        ev = self._cancel.get(run_id)
        if ev is not None and ev.is_set():
            self._finish(run_id, "", ok=False, cancelled=True, kind=kind)
            return
        # 串行模式：拿锁，保证同一时刻只有一个任务在跑
        serial_lock = self._serial if mode == "serial" else _NullLock()
        try:
            with serial_lock:
                if ev is not None and ev.is_set():
                    self._finish(run_id, "", ok=False, cancelled=True, kind=kind)
                    return
                with self._lock:
                    self._runs[run_id]["status"] = "running"
                    self._runs[run_id]["updated_at"] = _now()
                    self._persist(run_id)
                if kind == "exec":
                    executor = self._exec_executor
                    if executor is None:
                        self._finish(run_id, "[JOB_ERROR] no exec executor configured",
                                     ok=False, kind=kind)
                        return
                    # exec 执行器签名 fn(prompt, run_id, cancel_event, payload)
                    result = executor(prompt, run_id, ev, payload or {})
                elif kind == "media":
                    executor = self._media_executor
                    if executor is None:
                        self._finish(run_id, "[MEDIA_ERROR] no media executor configured",
                                     ok=False, kind=kind)
                        return
                    # media 执行器签名 fn(prompt, run_id, cancel_event, payload)
                    result = executor(prompt, run_id, ev, payload or {})
                    # 取消优先；否则 MEDIA_ERR| / MEDIA_EXC| 表示失败（保留结构化原因给回调翻译）
                    if ev is not None and ev.is_set():
                        self._finish(run_id, result, ok=False,
                                     cancelled=True, kind=kind)
                        return
                    if str(result).startswith(("MEDIA_ERR|", "MEDIA_EXC|")):
                        self._finish(run_id, result, ok=False, kind=kind)
                        return
                else:
                    executor = getattr(self, "_executor", None)
                    if executor is None:
                        self._finish(run_id, "[CHILD_ERROR] no executor configured",
                                     ok=False, kind=kind)
                        return
                    result = executor(prompt, run_id, ev)
                # 取消优先于结果：只要 cancel 被设置，就算 executor 正常返回也标取消
                was_cancelled = ev is not None and ev.is_set()
                self._finish(run_id, result, ok=not was_cancelled,
                             cancelled=was_cancelled, kind=kind)
        except Exception as e:
            self._finish(run_id, f"[{kind.upper()}_ERROR] {type(e).__name__}: {str(e)[:200]}",
                         ok=False, kind=kind)

    def set_executor(self, fn: Callable[[str, str, threading.Event], str]):
        """注入 agent 子代理执行器 fn(prompt, run_id, cancel_event) -> result_text。"""
        self._executor = fn

    def set_exec_executor(self, fn: Callable[..., str]):
        """注入 exec 纯进程执行器 fn(prompt, run_id, cancel_event, payload) -> result_text。"""
        self._exec_executor = fn

    def set_media_executor(self, fn: Callable[..., str]):
        """注入媒体生成执行器 fn(prompt, run_id, cancel_event, payload) -> result_text。"""
        self._media_executor = fn

    def register_proc(self, run_id: str, proc: Any):
        """exec 执行器启动子进程后登记句柄，供 cancel() 精确杀进程。"""
        with self._lock:
            self._procs[run_id] = proc

    def unregister_proc(self, run_id: str):
        with self._lock:
            self._procs.pop(run_id, None)

    def _finish(self, run_id: str, result: str, *, ok: bool,
                cancelled: bool = False, kind: str | None = None):
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return
            kind = kind or rec.get("kind", "agent")
            rec["status"] = "cancelled" if cancelled else ("succeeded" if ok else "failed")
            rec["finished_at"] = _now()
            rec["updated_at"] = _now()
            rec["result_preview"] = str(result)[:300]
            if not ok and not cancelled:
                rec["error"] = str(result)[:300]
            self._persist(run_id)
            sid = rec.get("session_id", "")
        self._audit("task.cancel" if cancelled else
                    ("task.finish" if ok else "task.fail"),
                    run_id, {"result": str(result)[:400]}, sid)
        if self._on_finish is not None:
            try:
                self._on_finish(run_id, str(result))
            except Exception:
                pass
        # 投递到 inbox（含取消标记与 kind，让主 agent 选合适的包装）
        # media 结果不进 inbox：由 GUI 直接上屏，避免再触发一轮模型汇总。
        # 先投递再减 outstanding：编排循环看到 outstanding=0 时，结果一定已在 inbox 里
        if kind != "media":
            self._inbox.put((run_id, str(result), ok and not cancelled, kind))
        with self._lock:
            self._procs.pop(run_id, None)   # 清理可能残留的进程句柄
            if kind != "media":
                self._outstanding = max(0, self._outstanding - 1)

    def cancel(self, run_id: str) -> bool:
        ev = self._cancel.get(run_id)
        if ev is None:
            return False
        ev.set()
        # exec 任务：精确 SIGKILL 子进程（等价 pkill -9 但不靠名字匹配、不误伤）。
        # 杀整个进程组——bash 命令常派生子进程，只杀主进程会留孤儿。
        with self._lock:
            proc = self._procs.get(run_id)
        if proc is not None:
            try:
                import os, signal
                if os.name == "nt":
                    # Windows 没有进程组：taskkill /T 连子进程一起杀
                    import subprocess as _sp
                    _sp.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            capture_output=True, timeout=10)
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return True

    def inject_user(self, text: str):
        """用户在编排过程中追加的指示，投进收件箱（下一轮注入主 agent）。"""
        self._inbox.put(("user", f"[USER_INSTRUCTION] {text}", True, "user"))

    def drain_inbox(self) -> list[tuple[str, str, bool, str]]:
        """取出当前所有已完成结果。非阻塞。"""
        out: list[tuple[str, str, bool, str]] = []
        while True:
            try:
                out.append(self._inbox.get_nowait())
            except queue.Empty:
                break
        return out

    def has_inbox(self) -> bool:
        return not self._inbox.empty()

    def wait_for_inbox(self, timeout: float = 5.0) -> bool:
        """阻塞等待 inbox 有新结果（或超时）。用于主 agent 编排循环。"""
        try:
            item = self._inbox.get(timeout=timeout)
            self._inbox.put(item)   # 放回去，由下一轮 drain_inbox 统一处理
            return True
        except queue.Empty:
            return False

    def running_count(self) -> int:
        """尚未把结果投递到 inbox 的任务数（供编排循环判断是否可以收口）。"""
        with self._lock:
            return self._outstanding

    def list_runs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            runs = sorted(self._index["runs"],
                          key=lambda r: r.get("created_at", ""), reverse=True)
            return [dict(r) for r in runs[:limit]]

    def detail(self, run_id: str) -> dict | None:
        p = self.dir / f"{run_id}.json"
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def delete(self, run_id: str) -> bool:
        with self._lock:
            if run_id in self._cancel:
                self._cancel[run_id].set()   # 先取消运行中任务
            rec = self._runs.get(run_id, {})
            if rec.get("status") in ("pending", "running") and rec.get("kind") != "media":
                self._outstanding = max(0, self._outstanding - 1)
            self._runs.pop(run_id, None)
            self._cancel.pop(run_id, None)
            self._index["runs"] = [r for r in self._index["runs"] if r.get("id") != run_id]
            self._save_index()
        try:
            (self.dir / f"{run_id}.json").unlink()
        except FileNotFoundError:
            pass
        return True

    def shutdown(self, wait: bool = False):
        self._pool.shutdown(wait=wait, cancel_futures=True)


class _NullLock:
    """串行模式关掉时用的空锁（不做任何同步）。"""
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
