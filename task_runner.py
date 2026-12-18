"""task_runner.py — 后台子任务调度

设计：
  * 主 agent 通过 spawn_child 工具把长任务派到后台；子任务用的是**同一个 graph**，
    但独立的 messages 列表（graph 无状态，state 全部随 messages 传入），互不踩踏。
  * 调度模式：并发（线程池）或串行（FIFO 单线程），由调用方指定。
  * 结果不直接写会话历史，而是放进 inbox，由主 agent 取出后按**发起时的会话**
    投递：当前会话进对话；别的会话只写回该会话记录，不串台。
  * 每个 run 的状态与完整结果都落盘（index.json + <id>.json + <id>.out.txt），
    进程重启后能恢复「已结束但未投递」的结果，未结束的标 interrupted。
  * 状态只在转换点写盘：start / finish / cancel / delete。
  * 审计 run_id 通过 thread-local 自动注入（见 audit_log.current_run_id）。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import error_log

MAX_KEPT_RUNS = 200          # 索引里最多保留多少条已结束任务
CANCEL_FINALIZE_SECONDS = 1.5  # cancel 后等执行器收尾的上限；超时强制落 cancelled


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
        self._cond = threading.Condition(self._lock)
        # inbox 条目：(run_id, text, ok, kind, session_id)
        # kind ∈ agent / exec / user；主 agent 据此选择包装与目标会话
        self._inbox: deque[tuple[str, str, bool, str, str]] = deque()
        self._runs: dict[str, dict] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._procs: dict[str, Any] = {}          # exec 任务的 Popen 句柄，供精确 kill
        self._exec_executor: Callable[..., str] | None = None  # exec（纯进程）执行器
        self._media_executor: Callable[..., str] | None = None  # 媒体生成执行器
        # outstanding：已 submit 但结果尚未投递到 inbox 的任务数（不含 media）。
        # 用于编排循环的停止判断，消除「状态已 finish 但 inbox 还没 put」的竞态窗口。
        self._outstanding = 0
        self._pool = ThreadPoolExecutor(max_workers=max(1, max_workers),
                                        thread_name_prefix="lh-child")
        self._serial = threading.Lock()          # 串行模式用
        self._max_workers = max(1, max_workers)
        self._on_finish = on_finish              # 可选：结果落盘回调
        self._shutdown = False
        self._index = self._load_index()
        self._runs = {}
        for r in self._index.get("runs", []):
            rid = r.get("id")
            if rid:
                self._runs[rid] = r

    # ---------- 持久化 ----------
    def _run_path(self, run_id: str) -> Path:
        return self.dir / f"{run_id}.json"

    def _out_path(self, run_id: str) -> Path:
        return self.dir / f"{run_id}.out.txt"

    def _atomic_write(self, path: Path, text: str):
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)

    def _load_index(self) -> dict:
        """读索引；损坏或缺失时用逐条 run 文件重建，不再静默清空。"""
        rebuilt = False
        obj = None
        if self.index_path.exists():
            try:
                obj = json.loads(self.index_path.read_text(encoding="utf-8"))
                if not (isinstance(obj, dict) and isinstance(obj.get("runs"), list)):
                    obj = None
            except Exception as e:
                error_log.report_error("task_runner", "load_index", e,
                                       level="warning")
                obj = None
        if obj is None:
            rebuilt = True
            runs = []
            for p in sorted(self.dir.glob("*.json")):
                if p.name == "index.json":
                    continue
                try:
                    r = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(r, dict) and r.get("id"):
                        runs.append(r)
                except Exception as e:
                    error_log.swallow("task_runner._load_index", e)
            obj = {"version": 1, "runs": runs}
        # 进程重启后：running / pending 标记成 interrupted（僵尸）
        changed = False
        for r in obj["runs"]:
            if r.get("status") in ("running", "pending"):
                r["status"] = "interrupted"
                r["updated_at"] = _now()
                changed = True
            if "delivered" not in r:
                r["delivered"] = False
                changed = True
        if rebuilt or changed or not self.index_path.exists():
            try:
                self._atomic_write(
                    self.index_path,
                    json.dumps(obj, ensure_ascii=False, indent=2))
            except Exception as e:
                error_log.swallow("task_runner._load_index", e)
        return obj

    def _save_index(self):
        try:
            self._atomic_write(
                self.index_path,
                json.dumps(self._index, ensure_ascii=False, indent=2))
        except Exception as e:
            error_log.swallow("task_runner._save_index", e)

    def _persist(self, run_id: str):
        """把单个 run 的元数据写盘 + 更新 index。调用方必须持 _lock。"""
        rec = dict(self._runs.get(run_id, {}))
        try:
            self._atomic_write(
                self._run_path(run_id),
                json.dumps(rec, ensure_ascii=False, indent=2))
        except Exception as e:
            error_log.swallow("task_runner._persist", e)
        for i, old in enumerate(self._index["runs"]):
            if old.get("id") == run_id:
                self._index["runs"][i] = rec
                break
        else:
            self._index["runs"].append(rec)
        self._save_index()

    def _prune(self):
        """保留最近 MAX_KEPT_RUNS 个已结束任务，清掉更老的文件。调用方持锁。"""
        terminal = {"succeeded", "failed", "cancelled", "interrupted"}
        done = [r for r in self._index["runs"] if r.get("status") in terminal]
        if len(done) <= MAX_KEPT_RUNS:
            return
        done.sort(key=lambda r: (r.get("finished_at") or r.get("updated_at") or "",
                                 r.get("created_at") or ""))
        drop = done[:len(done) - MAX_KEPT_RUNS]
        drop_ids = {r.get("id") for r in drop}
        self._index["runs"] = [r for r in self._index["runs"]
                               if r.get("id") not in drop_ids]
        for rid in drop_ids:
            self._runs.pop(rid, None)
            self._cancel.pop(rid, None)
            for p in (self._run_path(rid), self._out_path(rid)):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except Exception as e:
                    error_log.swallow("task_runner._prune", e)
        self._save_index()

    def _audit(self, event: str, run_id: str, data: dict | None = None,
               session_id: str = ""):
        if self.audit is None:
            return
        try:
            self.audit.log(event, session_id=session_id, actor="agent",
                           run_id=run_id, data=data or {})
        except Exception as e:
            error_log.swallow("task_runner.TaskRunner._audit", e)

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
            "result_file": "",
            "delivered": False,
            "error": "",
        }
        if kind in ("exec", "media") and payload:
            rec["payload"] = dict(payload)
        with self._lock:
            if self._shutdown:
                return {"error": "runner is shutting down"}
            self._runs[run_id] = rec
            self._cancel[run_id] = threading.Event()
            # media 是纯后台生成：不参与「同回合等待」的计数，用户可继续聊天
            if kind != "media":
                self._outstanding += 1
            self._persist(run_id)
        self._audit("task.start", run_id, {"mode": rec["mode"], "kind": kind,
                                           "prompt": prompt[:400]}, session_id)
        try:
            self._pool.submit(self._execute, run_id, prompt, rec["mode"],
                              kind, payload or {})
        except Exception as e:
            # 线程池已关闭等：直接收尾，避免任务卡在 pending
            self._finish(run_id, f"[{kind.upper()}_ERROR] submit failed: "
                                  f"{type(e).__name__}: {str(e)[:160]}",
                         ok=False, kind=kind)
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
                    rec = self._runs.get(run_id)
                    if rec is None or rec.get("status") != "pending":
                        return
                    rec["status"] = "running"
                    rec["updated_at"] = _now()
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

    @staticmethod
    def _kill_proc(proc: Any):
        """杀掉子进程所在的整个进程组（POSIX）或进程树（Windows）。"""
        if proc is None:
            return
        try:
            import os, signal
            if os.name == "nt":
                import subprocess as _sp
                _sp.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True, timeout=10)
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception as e:
                error_log.swallow("task_runner.TaskRunner._kill_proc", e)

    def register_proc(self, run_id: str, proc: Any):
        """exec 执行器启动子进程后登记句柄，供 cancel() 精确杀进程。

        如果登记时任务已经被取消（取消发生在 Popen 之后、登记之前），
        立刻杀进程组，不让它白跑到底。"""
        killed = False
        with self._lock:
            ev = self._cancel.get(run_id)
            if ev is not None and ev.is_set():
                killed = True
            else:
                self._procs[run_id] = proc
        if killed:
            self._kill_proc(proc)

    def unregister_proc(self, run_id: str):
        with self._lock:
            self._procs.pop(run_id, None)

    def _finish(self, run_id: str, result: str, *, ok: bool,
                cancelled: bool = False, kind: str | None = None):
        text = str(result)
        # 整个收尾（状态、落盘、回调、入箱）在同一把可重入锁内完成：
        # 外部看到的顺序恒为「状态已终结 → 回调已跑 → 结果已入箱」，
        # 不会出现 delete() 插进中间导致回调丢失 / 唤醒计数泄漏。
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return
            # 幂等：已结束的任务不重复收尾
            if rec.get("status") not in ("pending", "running"):
                return
            kind = kind or rec.get("kind", "agent")
            rec["status"] = "cancelled" if cancelled else ("succeeded" if ok else "failed")
            rec["finished_at"] = _now()
            rec["updated_at"] = _now()
            rec["result_preview"] = text[:300]
            # 完整结果单独存文件，重启后可恢复投递
            try:
                self._atomic_write(self._out_path(run_id), text)
                rec["result_file"] = self._out_path(run_id).name
            except Exception as e:
                error_log.swallow("task_runner._finish", e)
            if not ok and not cancelled:
                rec["error"] = text[:300]
            # media 结果不进 inbox（由 GUI 回调直接上屏/写会话），直接视为已投递
            rec["delivered"] = (kind == "media")
            self._persist(run_id)
            sid = rec.get("session_id", "")
            self._cancel.pop(run_id, None)
            self._procs.pop(run_id, None)
            self._audit("task.cancel" if cancelled else
                        ("task.finish" if ok else "task.fail"),
                        run_id, {"result": text[:400]}, sid)
            if self._on_finish is not None:
                try:
                    handled = bool(self._on_finish(run_id, text))
                except Exception as e:
                    error_log.swallow("task_runner._finish.on_finish", e)
                    handled = False
            else:
                handled = False
            if handled:
                # 回调已直接投递（例如会话已切走，结果写回原会话记录）
                rec["delivered"] = True
                self._persist(run_id)
            # 投递到 inbox（含取消标记、kind 与发起会话，让主 agent 路由到正确会话）；
            # 先投递再减 outstanding：编排循环看到 outstanding=0 时，结果一定已在 inbox 里
            if kind != "media":
                if not handled:
                    self._inbox.append(
                        (run_id, text, ok and not cancelled, kind, sid))
                self._outstanding = max(0, self._outstanding - 1)
            self._cond.notify_all()
            self._prune()

    def _cancel_watchdog(self, run_id: str):
        """取消后给执行器一点收尾时间；Windows 上 taskkill 之后线程可能晚于
        测试/界面轮询才退出，不能让状态无限停在 running。"""
        deadline = time.monotonic() + max(0.05, CANCEL_FINALIZE_SECONDS)
        while time.monotonic() < deadline:
            with self._lock:
                rec = self._runs.get(run_id)
                if rec is None or rec.get("status") not in ("pending", "running"):
                    return
            time.sleep(0.05)
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None or rec.get("status") not in ("pending", "running"):
                return
        # _finish 自身幂等；执行器稍后返回时会发现状态已终结而不再收尾。
        self._finish(run_id, "", ok=False, cancelled=True)

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None or rec.get("status") not in ("pending", "running"):
                return False
            ev = self._cancel.get(run_id)
            if ev is None:
                ev = threading.Event()
                self._cancel[run_id] = ev
            ev.set()
            proc = self._procs.get(run_id)
        # exec 任务：精确 SIGKILL 子进程（等价 pkill -9 但不靠名字匹配、不误伤）。
        # 杀整个进程组——bash 命令常派生子进程，只杀主进程会留孤儿。
        if proc is not None:
            self._kill_proc(proc)
        # 不让状态卡在 running：给执行器 1.5s 自己收尾，超时强制终结。
        threading.Thread(target=self._cancel_watchdog, args=(run_id,),
                         daemon=True, name=f"lh-cancel-{run_id[:8]}").start()
        return True

    def inject_user(self, text: str, session_id: str = ""):
        """用户在编排过程中追加的指示，投进收件箱（下一轮注入主 agent）。"""
        with self._lock:
            self._inbox.append(
                ("user", f"[USER_INSTRUCTION] {text}", True, "user", session_id))
            self._cond.notify_all()

    def drain_inbox(self) -> list[tuple[str, str, bool, str, str]]:
        """取出当前所有已完成结果。非阻塞。"""
        with self._lock:
            out = list(self._inbox)
            self._inbox.clear()
        return out

    def has_inbox(self) -> bool:
        with self._lock:
            return bool(self._inbox)

    def has_inbox_for(self, session_id: str) -> bool:
        """收件箱里是否有属于该会话（或没有会话归属）的条目。"""
        with self._lock:
            for rid, _t, _ok, _kind, sid in self._inbox:
                if rid == "user":
                    if not sid or sid == session_id:
                        return True
                elif not sid or sid == session_id:
                    return True
            return False

    def inbox_run_sessions(self) -> list[tuple[str, str]]:
        """收件箱条目的 (run_id, session_id) 快照（用于判断未知/已删会话）。"""
        with self._lock:
            return [(it[0], it[4] if len(it) > 4 else "") for it in self._inbox]

    def mark_delivered(self, run_id: str) -> None:
        """结果已真正落进会话记录：标记 delivered，防止重启后重复补投。"""
        if not run_id or run_id == "user":
            return
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None or rec.get("delivered"):
                return
            rec["delivered"] = True
            self._persist(run_id)

    def wait_for_inbox(self, timeout: float = 5.0) -> bool:
        """阻塞等待 inbox 有新结果（或超时）。不消费条目。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while not self._inbox:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def running_count(self) -> int:
        """尚未把结果投递到 inbox 的任务数（供编排循环判断是否可以收口）。"""
        with self._lock:
            return self._outstanding

    def recover_undelivered(self) -> list[dict]:
        """启动时取出「已结束但还没投递」的结果（上一次进程崩溃/退出遗留）。

        返回 list[{run_id, session_id, kind, text, ok, status}]。
        只读取、不改 delivered 标志——调用方成功写回会话记录后再调 mark_delivered，
        这样写回失败时下次启动还能重试（至少一次，不会静默丢失）。
        """
        out = []
        with self._lock:
            changed = False
            for rec in self._index["runs"]:
                if rec.get("kind") == "media":
                    continue
                if rec.get("status") not in ("succeeded", "failed"):
                    continue
                if rec.get("delivered"):
                    continue
                rid = str(rec.get("id") or "")
                p = self._out_path(rid)
                try:
                    has_file = p.is_file()
                except Exception:
                    has_file = False
                if not has_file:
                    # 没有结果文件（旧版本/文件丢失）：没法补投，标记掉避免每次启动重复检查
                    rec["delivered"] = True
                    if rid in self._runs:
                        self._runs[rid]["delivered"] = True
                    changed = True
                    continue
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")
                except Exception as e:
                    error_log.swallow("task_runner.recover_undelivered", e)
                    continue
                out.append({
                    "run_id": rid,
                    "session_id": str(rec.get("session_id") or ""),
                    "kind": str(rec.get("kind") or "agent"),
                    "text": text,
                    "ok": rec.get("status") == "succeeded",
                    "status": str(rec.get("status") or ""),
                })
            if changed:
                try:
                    self._save_index()
                except Exception as e:
                    error_log.swallow("task_runner.recover_undelivered", e)
        return out

    def list_runs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            runs = sorted(self._index["runs"],
                          key=lambda r: r.get("created_at", ""), reverse=True)
            return [dict(r) for r in runs[:limit]]

    def detail(self, run_id: str) -> dict | None:
        p = self._run_path(run_id)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def delete(self, run_id: str) -> bool:
        """删除任务记录。运行中/等待中的任务不允许删除（先取消）。"""
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is not None and rec.get("status") in ("pending", "running"):
                return False
            if run_id in self._cancel:
                self._cancel[run_id].set()
            removed = False
            if rec is not None:
                removed = True
                self._runs.pop(run_id, None)
            self._cancel.pop(run_id, None)
            new_runs = [r for r in self._index["runs"] if r.get("id") != run_id]
            if len(new_runs) != len(self._index["runs"]):
                removed = True
            self._index["runs"] = new_runs
            self._save_index()
        for p in (self._run_path(run_id), self._out_path(run_id)):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except Exception as e:
                error_log.swallow("task_runner.delete", e)
        return removed

    def shutdown_now(self, timeout: float = 3.0) -> dict:
        """应用真正退出时调用：取消全部在跑任务、杀子进程、短暂等待后强收尾。

        返回 {"cancelled": n, "remaining": n}。未能在超时内自行退出的任务会被
        标记为 cancelled 并落盘，避免下次启动仍显示 running。
        """
        self._shutdown = True
        with self._lock:
            active = [rid for rid, r in self._runs.items()
                      if r.get("status") in ("pending", "running")]
        for rid in active:
            self.cancel(rid)
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception as e:
            error_log.swallow("task_runner.shutdown_now", e)
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while time.monotonic() < deadline:
                still = [rid for rid in active
                         if (self._runs.get(rid) or {}).get("status")
                         in ("pending", "running")]
                if not still:
                    break
                self._cond.wait(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
        with self._lock:
            still = []
            for rid in active:
                rec = self._runs.get(rid)
                if rec is None or rec.get("status") not in ("pending", "running"):
                    continue
                still.append(rid)
                was_kind = rec.get("kind", "agent")
                rec["status"] = "cancelled"
                rec["finished_at"] = _now()
                rec["updated_at"] = _now()
                rec["delivered"] = True
                self._persist(rid)
                if was_kind != "media":
                    self._outstanding = max(0, self._outstanding - 1)
                self._cancel.pop(rid, None)
                self._procs.pop(rid, None)
            self._cond.notify_all()
            self._save_index()
        return {"cancelled": len(active), "remaining": len(still)}

    def shutdown(self, wait: bool = False):
        self._shutdown = True
        self._pool.shutdown(wait=wait, cancel_futures=True)


class _NullLock:
    """串行模式关掉时用的空锁（不做任何同步）。"""
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
