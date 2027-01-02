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
  * 闹钟（kind=alarm）：一次性定时任务。记录与其它任务同表落盘、在任务页里
    像普通任务一样取消/删除；到点由调度线程投递到 inbox 并唤醒主 agent。
    待触发闹钟不占 outstanding（不阻塞当前回合）、重启后保持 pending。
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
from atomic_write import atomic_write
from proc_tree import kill_process_tree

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
        # outstanding：已 submit 但结果尚未投递到 inbox 的任务数（不含 media/alarm）。
        # 用于编排循环的停止判断，消除「状态已 finish 但 inbox 还没 put」的竞态窗口。
        # 全局值保留给旧调用方；按会话一份供多会话并发各自等待自己的任务。
        self._outstanding = 0
        self._outstanding_by_sid: dict[str, int] = {}
        self._pool = ThreadPoolExecutor(max_workers=max(1, max_workers),
                                        thread_name_prefix="lh-child")
        self._serial = threading.Lock()          # 串行模式用
        self._max_workers = max(1, max_workers)
        self._on_finish = on_finish              # 可选：结果落盘回调
        self._shutdown = False
        self._alarm_thread: threading.Thread | None = None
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
        atomic_write(path, text)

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
        # 进程重启后：running / pending 标记成 interrupted（僵尸）；
        # 待触发闹钟（kind=alarm）保持 pending，重启后由调度线程继续计时/补触发。
        changed = False
        for r in obj["runs"]:
            if r.get("status") in ("running", "pending") and r.get("kind") != "alarm":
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
        # 实时进度只存在内存，不写入 run/index 文件
        rec.pop("progress", None)
        try:
            self._atomic_write(
                self._run_path(run_id),
                json.dumps(rec, ensure_ascii=False, indent=2))
        except Exception as e:
            # 保留内存状态，磁盘稍后可由下一次写入修复；但必须留下可诊断记录。
            error_log.report_error("task_runner", "_persist", e, level="warning")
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
        agent_media = (kind == "media"
                       and str((payload or {}).get("origin") or "user").strip().lower()
                       == "agent")
        with self._lock:
            if self._shutdown:
                return {"error": "runner is shutting down"}
            self._runs[run_id] = rec
            self._cancel[run_id] = threading.Event()
            # 用户主动的媒体是纯后台生成：不参与「同回合等待」的计数；
            # agent 发起的媒体属于后台任务，结果要进 inbox 并唤醒/等待。
            if kind != "media" or agent_media:
                self._outstanding += 1
                sid_key = str(session_id or "")
                self._outstanding_by_sid[sid_key] = \
                    self._outstanding_by_sid.get(sid_key, 0) + 1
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

    # ---------- 闹钟（定时唤醒主 agent） ----------
    def submit_alarm(self, note: str, fire_at: float, *, session_id: str = "") -> dict:
        """创建一个一次性闹钟（kind=alarm）。不占线程池/outstanding，到点由调度线程
        把 note 投进 inbox（kind=alarm）并触发唤醒回调；时长与数量均不设上限。"""
        run_id = "a_" + uuid.uuid4().hex[:12]
        now = _now()
        try:
            fire_at = float(fire_at)
        except (TypeError, ValueError):
            return {"error": "invalid fire_at"}
        try:
            fire_iso = datetime.fromtimestamp(fire_at).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return {"error": "fire_at out of range"}
        rec = {
            "id": run_id,
            "session_id": session_id,
            "kind": "alarm",
            "prompt": str(note)[:2000],
            "mode": "parallel",
            "depends_on": "",
            "status": "pending",
            "created_at": now,
            "updated_at": now,
            "finished_at": "",
            "result_preview": "",
            "result_file": "",
            "delivered": False,
            "error": "",
            "payload": {"fire_at": fire_at, "fire_at_iso": fire_iso},
        }
        with self._cond:
            if self._shutdown:
                return {"error": "runner is shutting down"}
            self._runs[run_id] = rec
            self._cancel[run_id] = threading.Event()
            self._persist(run_id)
            self._ensure_alarm_thread_locked()
            self._cond.notify_all()
        self._audit("alarm.set", run_id,
                    {"fire_at": fire_iso, "note": str(note)[:400]}, session_id)
        return dict(rec)

    def start_alarms(self) -> None:
        """启动闹钟调度线程（应用启动且回调就绪后调用；会补触发已到期的持久化闹钟）。"""
        with self._cond:
            if self._shutdown:
                return
            self._ensure_alarm_thread_locked()
            self._cond.notify_all()

    def _ensure_alarm_thread_locked(self) -> None:
        t = self._alarm_thread
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=self._alarm_loop, daemon=True, name="lh-alarm")
        self._alarm_thread = t
        t.start()

    def _alarm_loop(self) -> None:
        """调度线程：按最近 deadline 等待，到点逐个触发；无闹钟时阻塞等待。"""
        while True:
            due: list[str] = []
            with self._cond:
                if self._shutdown:
                    return
                now = time.time()
                next_deadline: float | None = None
                for rid, rec in self._runs.items():
                    if rec.get("kind") != "alarm" or rec.get("status") != "pending":
                        continue
                    ev = self._cancel.get(rid)
                    if ev is not None and ev.is_set():
                        due.append(rid)
                        continue
                    try:
                        fa = float((rec.get("payload") or {}).get("fire_at"))
                    except (TypeError, ValueError):
                        fa = now          # 时间缺失/损坏：当作立即到期，不丢闹钟
                    if fa <= now:
                        due.append(rid)
                    elif next_deadline is None or fa < next_deadline:
                        next_deadline = fa
                if not due:
                    if next_deadline is None:
                        self._cond.wait()
                    else:
                        timeout = next_deadline - time.time()
                        if timeout > 0:
                            self._cond.wait(timeout=timeout)
                    continue
            for rid in due:
                self._fire_alarm(rid)

    def _fire_alarm(self, run_id: str) -> None:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None or rec.get("kind") != "alarm":
                return
            if rec.get("status") != "pending":
                return
            ev = self._cancel.get(run_id)
            if ev is not None and ev.is_set():
                self._finish(run_id, "", ok=False, cancelled=True, kind="alarm")
                return
            note = str(rec.get("prompt") or "")
            self._finish(run_id, note, ok=True, kind="alarm")

    def pending_alarms(self) -> list[dict]:
        """当前待触发的闹钟（按触发时间升序）。"""
        with self._lock:
            now = time.time()
            out = []
            for rec in self._runs.values():
                if rec.get("kind") != "alarm" or rec.get("status") != "pending":
                    continue
                p = rec.get("payload") or {}
                try:
                    fa = float(p.get("fire_at"))
                except (TypeError, ValueError):
                    fa = now
                out.append({
                    "alarm_id": rec.get("id"),
                    "fire_at": fa,
                    "fires_at": str(p.get("fire_at_iso") or ""),
                    "seconds_left": max(0, int(fa - now)),
                    "note": rec.get("prompt", ""),
                    "session_id": rec.get("session_id", ""),
                })
            out.sort(key=lambda x: x["fire_at"])
            return out

    def cancel_alarm(self, run_id: str) -> bool:
        """只取消闹钟任务（不误取消同 id 的普通任务）。"""
        rec = self.detail(str(run_id or ""))
        if not rec or rec.get("kind") != "alarm":
            return False
        return self.cancel(rec.get("id"))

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
        kill_process_tree(proc)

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
                # 任务记录已被 purge_session 删除：执行器此时才收尾，顺手清理保留的取消标记
                self._cancel.pop(run_id, None)
                self._procs.pop(run_id, None)
                return
            # 幂等：已结束的任务不重复收尾
            if rec.get("status") not in ("pending", "running"):
                return
            kind = kind or rec.get("kind", "agent")
            rec["status"] = "cancelled" if cancelled else ("succeeded" if ok else "failed")
            rec["finished_at"] = _now()
            rec["updated_at"] = _now()
            rec.pop("progress", None)
            rec["result_preview"] = text[:300]
            # 完整结果单独存文件，重启后可恢复投递
            try:
                self._atomic_write(self._out_path(run_id), text)
                rec["result_file"] = self._out_path(run_id).name
            except Exception as e:
                error_log.swallow("task_runner._finish", e)
            if not ok and not cancelled:
                rec["error"] = text[:300]
            payload = rec.get("payload") or {}
            user_media = (kind == "media"
                          and str(payload.get("origin") or "user").strip().lower()
                          != "agent")
            # 用户主动媒体不进 inbox（由 GUI 回调直接上屏/写会话），直接视为已投递；
            # agent 媒体仍按后台任务投递到 inbox。
            rec["delivered"] = (user_media or
                                (kind == "alarm" and cancelled))
            self._persist(run_id)
            sid = rec.get("session_id", "")
            orig_sid = str(sid or "")
            self._cancel.pop(run_id, None)
            self._procs.pop(run_id, None)
            if kind == "alarm":
                ev_name = ("alarm.fire" if ok and not cancelled else
                           ("alarm.cancel" if cancelled else "alarm.fail"))
                self._audit(ev_name, run_id, {"note": text[:400]}, sid)
            else:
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
            # 回调可能把已删除会话的任务回退到活动会话：以刷新后的 sid 入箱
            sid = str(rec.get("session_id") or sid or "")
            # 投递到 inbox（含取消标记、kind 与发起会话，让主 agent 路由到正确会话）；
            # 先投递再减 outstanding：编排循环看到 outstanding=0 时，结果一定已在 inbox 里
            if kind == "alarm":
                # 只有「到点触发」才进 inbox 唤醒；被取消的闹钟只收尾不唤醒
                if not handled and not cancelled and ok:
                    self._inbox.append((run_id, text, True, "alarm", sid))
            elif not user_media:
                if not handled:
                    self._inbox.append(
                        (run_id, text, ok and not cancelled, kind, sid))
                self._outstanding = max(0, self._outstanding - 1)
                sk = orig_sid
                cur = self._outstanding_by_sid.get(sk, 0)
                if cur <= 1:
                    self._outstanding_by_sid.pop(sk, None)
                else:
                    self._outstanding_by_sid[sk] = cur - 1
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
            if rec.get("kind") == "alarm":
                # 闹钟不跑线程/进程：取消即收尾（任务页里和其他任务一样点取消）
                self._finish(run_id, "", ok=False, cancelled=True, kind="alarm")
                self._cond.notify_all()
                return True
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

    def wait_for_inbox_for(self, session_id: str, timeout: float = 5.0) -> bool:
        """阻塞等待指定会话（或无归属）的 inbox 条目（或超时）。不消费条目。"""
        sid = str(session_id or "")
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                for it in self._inbox:
                    s = str(it[4] if len(it) > 4 else "")
                    if not s or s == sid:
                        return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)

    def drain_inbox_for(self, session_id: str) -> list[tuple[str, str, bool, str, str]]:
        """只取出属于指定会话（或无归属）的 inbox 条目，其它会话的留在队列里。"""
        sid = str(session_id or "")
        with self._lock:
            out: list[tuple[str, str, bool, str, str]] = []
            keep: deque = deque()
            for it in self._inbox:
                s = str(it[4] if len(it) > 4 else "")
                if (not s) or s == sid:
                    out.append(it)
                else:
                    keep.append(it)
            self._inbox = keep
            return out

    def active_runs(self) -> list[dict]:
        """当前 pending / running 的任务快照（供媒体休眠等判定并发）。"""
        with self._lock:
            return [dict(r) for r in self._runs.values()
                    if r.get("status") in ("pending", "running")]

    def running_count(self, session_id: str | None = None) -> int:
        """尚未把结果投递到 inbox 的任务数（供编排循环判断是否可以收口）。
        传 session_id 只统计该会话的任务；不传返回全局总数（兼容旧调用）。"""
        with self._lock:
            if session_id is None:
                return self._outstanding
            return int(self._outstanding_by_sid.get(str(session_id or ""), 0))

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
                kind_rec = str(rec.get("kind") or "agent")
                if kind_rec == "media":
                    payload_rec = rec.get("payload") or {}
                    if str(payload_rec.get("origin") or "user").strip().lower() != "agent":
                        continue
                allowed = ("succeeded", "failed", "cancelled") if kind_rec == "media" else ("succeeded", "failed")
                if rec.get("status") not in allowed:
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

    def set_progress(self, run_id: str, text: str) -> None:
        """运行中任务的可选进度文本（仅内存，供任务页实时显示；不额外写盘）。"""
        msg = str(text or "").strip()[:240]
        if not msg:
            return
        now = _now()
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None or rec.get("status") not in ("pending", "running"):
                return
            rec["progress"] = msg
            rec["updated_at"] = now

    def list_runs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            runs = sorted(self._index["runs"],
                          key=lambda r: r.get("created_at", ""), reverse=True)
            out = []
            for r in runs[:limit]:
                d = dict(r)
                live = self._runs.get(d.get("id"))
                if (live is not None
                        and live.get("status") in ("pending", "running")
                        and live.get("progress")):
                    d["progress"] = live["progress"]
                out.append(d)
            return out

    def detail(self, run_id: str) -> dict | None:
        # 内存状态是权威：Windows 上磁盘 replace 可能被并发读短暂挡住，
        # 不能让 GUI/测试因为读盘竞态看到过期的 running。
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is not None:
                return dict(rec)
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

    def purge_session(self, session_id: str) -> int:
        """删会话时清理它的任务列表：取消在跑/待触发的、移除全部记录与收件箱条目。"""
        sid = str(session_id or "")
        if not sid:
            return 0
        ids: list[str] = []
        procs: list[Any] = []
        with self._lock:
            for r in self._index["runs"]:
                if str(r.get("session_id") or "") != sid:
                    continue
                rid = r.get("id")
                if rid and rid not in ids:
                    ids.append(rid)
            for rid in list(self._runs):
                rec = self._runs.get(rid) or {}
                if str(rec.get("session_id") or "") == sid and rid not in ids:
                    ids.append(rid)
            for rid in ids:
                rec = self._runs.get(rid) or {}
                was_running = rec.get("status") == "running"
                if rec.get("status") in ("pending", "running"):
                    ev = self._cancel.get(rid)
                    if ev is None:
                        ev = threading.Event()
                        self._cancel[rid] = ev
                    ev.set()
                    proc = self._procs.get(rid)
                    if proc is not None:
                        procs.append(proc)
                self._runs.pop(rid, None)
                # 在跑任务保留已置位的 cancel event 一小段时间：register_proc 依赖它
                # 处理「Popen 之后、注册之前」被取消的窗口（执行器最终 _finish 时清理）。
                if not was_running:
                    self._cancel.pop(rid, None)
                self._procs.pop(rid, None)
            self._index["runs"] = [r for r in self._index["runs"]
                                   if str(r.get("session_id") or "") != sid]
            sub = int(self._outstanding_by_sid.pop(sid, 0) or 0)
            self._outstanding = max(0, self._outstanding - sub)
            self._inbox = deque(
                it for it in self._inbox
                if str(it[4] if len(it) > 4 else "") != sid)
            self._save_index()
            self._cond.notify_all()
        for proc in procs:
            try:
                self._kill_proc(proc)
            except Exception as e:
                error_log.swallow("task_runner.purge_session.kill", e)
        for rid in ids:
            for p in (self._run_path(rid), self._out_path(rid)):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except Exception as e:
                    error_log.swallow("task_runner.purge_session.unlink", e)
        return len(ids)

    def shutdown_now(self, timeout: float = 3.0) -> dict:
        """应用真正退出时调用：取消全部在跑任务、杀子进程、短暂等待后强收尾。

        返回 {"cancelled": n, "remaining": n}。未能在超时内自行退出的任务会被
        标记为 cancelled 并落盘，避免下次启动仍显示 running。
        """
        self._shutdown = True
        with self._lock:
            # 待触发闹钟不取消：保持 pending 落盘，下次启动继续计时/补触发
            active = [rid for rid, r in self._runs.items()
                      if r.get("status") in ("pending", "running")
                      and r.get("kind") != "alarm"]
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
                    sk = str(rec.get("session_id") or "")
                    cur = self._outstanding_by_sid.get(sk, 0)
                    if cur <= 1:
                        self._outstanding_by_sid.pop(sk, None)
                    else:
                        self._outstanding_by_sid[sk] = cur - 1
                self._cancel.pop(rid, None)
                self._procs.pop(rid, None)
            self._cond.notify_all()
            self._save_index()
        return {"cancelled": len(active), "remaining": len(still)}

    def shutdown(self, wait: bool = False):
        self._shutdown = True
        try:
            with self._cond:
                self._cond.notify_all()
        except Exception as e:
            error_log.swallow("task_runner.shutdown", e)
        self._pool.shutdown(wait=wait, cancel_futures=True)


class _NullLock:
    """串行模式关掉时用的空锁（不做任何同步）。"""
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
