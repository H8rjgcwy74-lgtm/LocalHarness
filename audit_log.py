"""
audit_log.py — 本地 harness 的统一审计日志（append-only + 哈希链）

解决之前四个缺口：
  1. GUI 工具日志只在内存，关窗即失  -> 每次工具调用/结果落盘 events.jsonl
  2. calls.jsonl 只记云调用          -> 云事件同时进 events.jsonl（带 session_id）
  3. log.warning 走 stderr，双击 GUI 看不到 -> 捕获到 warnings.log + events.jsonl
  4. 对话历史不落盘                  -> 由 session_store 负责，事件里记哈希

设计：
  * data/audit/events.jsonl：全局事件流，每条含 seq / ts / session_id / event / data /
    prev_hash / hash。哈希链可检测篡改或截断（verify_chain）。
  * data/audit/warnings.log：人类可读的 warning 文本（带时间戳）。
  * 敏感字段（query / content / spec / answer ...）只记长度 + SHA256，不记正文。
  * 所有写入加锁 + flush + fsync；单进程内同一 workspace 复用同一个 AuditLogger。
"""

from __future__ import annotations

import json
import os
import time
import logging
import hashlib
import threading
from collections import deque
from pathlib import Path
from typing import Any, Callable

import lh_db
import error_log

_LOG = logging.getLogger("harness")

# 后台子任务的 run_id 通过 thread-local 自动注入审计记录：
# 子任务跑在独立线程里， set_current_run() 设置后，该线程所有 audit.log()
# 都自动带上 run_id，无需改动每个工具调用点。主 agent 线程不设置 → run_id 为空。
_run_local = threading.local()


def set_current_run(run_id: str = ""):
    _run_local.run_id = run_id or ""


def current_run_id() -> str:
    return getattr(_run_local, "run_id", "") or ""


def in_child_agent() -> bool:
    """当前线程是否在后台子代理里（用于禁止子代理调用 ask_user）。"""
    return bool(current_run_id())


def ts_local() -> str:
    import datetime as _dt
    return _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def digest(value: Any) -> dict:
    """只留长度和哈希，不泄漏正文。"""
    if value is None:
        return {"len": 0, "sha256": ""}
    s = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str)
    return {"len": len(s), "sha256": hashlib.sha256(s.encode("utf-8")).hexdigest()}


# 这些参数可能携带文件内容 / 密钥 / 云查询正文，审计里一律只留摘要
_REDACT_KEYS = {
    "query", "content", "old", "new", "spec", "text", "answer",
    "args", "result", "payload", "lines", "bullets", "rows",
}


def summarize_args(args: Any) -> dict:
    """工具入参摘要：路径等保留，正文类字段只留摘要。"""
    if not isinstance(args, dict):
        return digest(args)
    out: dict[str, Any] = {}
    for k, v in args.items():
        key = str(k)
        if key in _REDACT_KEYS:
            out[key] = digest(v)
        elif isinstance(v, (str, int, float, bool)) or v is None:
            s = str(v)
            out[key] = s if len(s) <= 200 else s[:200] + "…"
        else:
            out[key] = digest(v)
    return out


class AuditLogger:
    """追加写、哈希链的事件日志。"""

    def __init__(self, ws: Path, filename: str = "events.jsonl"):
        self.ws = Path(ws).resolve()
        (self.ws / "audit").mkdir(parents=True, exist_ok=True)
        self.path = self.ws / "audit" / filename
        self._lock = threading.RLock()
        try:
            error_log.install_hooks(self.ws)
        except Exception as e:
            error_log.swallow("audit_log.AuditLogger.__init__", e)
        try:
            self.db = lh_db.connect(self.ws)
            lh_db.import_audit(self.db, self.path)
        except Exception as e:
            self.db = None
            error_log.report_error("audit", "open_sqlite", e, level="error")
        self._seq, self._prev = self._resume()

    def _resume(self) -> tuple[int, str]:
        if self.db is not None:
            try:
                seq, prev = lh_db.max_audit(self.db)
                if seq > 0:
                    return seq, prev
            except Exception as e:
                error_log.report_error("audit", "resume_db", e, level="error")
        if not self.path.exists():
            return 0, "0" * 64
        seq, prev = 0, "0" * 64
        try:
            with self.path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    seq = int(rec.get("seq", seq))
                    prev = str(rec.get("hash", prev))
        except Exception as e:
            error_log.report_error("audit", "resume_jsonl", e, level="error")
        return seq, prev

    def log(self, event: str, *, session_id: str = "", actor: str = "system",
            data: dict | None = None, run_id: str | None = None) -> dict:
        """追加一条事件。返回写入的记录（含 hash）。

        run_id=None 时自动取当前线程的 thread-local（后台子任务设置）；
        显式传 "" 可强制不带 run_id。hash 链包含该字段，防篡改自动覆盖。"""
        with self._lock:
            self._seq += 1
            rid = current_run_id() if run_id is None else run_id
            rec: dict[str, Any] = {
                "seq": self._seq,
                "ts": round(time.time(), 3),
                "ts_local": ts_local(),
                "event": event,
                "session_id": session_id or "",
                "run_id": rid or "",
                "actor": actor,
                "data": data or {},
                "prev_hash": self._prev,
            }
            payload = json.dumps(rec, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"))
            h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            rec["hash"] = h
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except Exception as e:
                error_log.report_error("audit", "write_jsonl", e,
                                       level="error", session_id=session_id,
                                       extra={"event": event})
            if self.db is not None:
                try:
                    lh_db.insert_audit(self.db, rec)
                    lh_db.commit(self.db)
                except Exception as e:
                    error_log.report_error("audit", "write_sqlite", e,
                                           level="error", session_id=session_id,
                                           extra={"event": event})
            self._prev = h
            return rec


_AUDITORS: dict[str, AuditLogger] = {}


def get_audit(ws: Path) -> AuditLogger:
    """同一 workspace 复用同一个 logger（避免多实例 seq 冲突）。"""
    key = str(Path(ws).resolve())
    a = _AUDITORS.get(key)
    if a is None or not a.path.exists():
        a = AuditLogger(Path(key))
        _AUDITORS[key] = a
    return a


def read_events(ws: Path, limit: int = 200) -> list[dict]:
    """读最近 limit 条事件；SQLite 优先，JSONL 兼容回退。"""
    ws = Path(ws).resolve()
    try:
        conn = lh_db.connect(ws)
        if lh_db.count_audit(conn) > 0:
            return lh_db.audit_rows(conn, limit)
    except Exception as e:
        error_log.report_error("audit", "read_events_db", e, level="error")
    path = ws / "audit" / "events.jsonl"
    if not path.exists():
        return []
    out: deque[dict] = deque(maxlen=max(1, limit))
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    out.append({"event": "CORRUPT_LINE", "raw": line[:200]})
    except Exception as e:
        error_log.swallow("audit_log.read_events", e)
    return list(out)


def verify_chain(ws: Path) -> dict:
    """校验哈希链：SQLite 优先，JSONL 兼容回退。"""
    ws = Path(ws).resolve()
    try:
        conn = lh_db.connect(ws)
        records = lh_db.all_audit(conn) if lh_db.count_audit(conn) > 0 else []
        if records:
            prev, seq, count = "0" * 64, 0, 0
            for rec in records:
                h = rec.pop("hash", None)
                payload = json.dumps(rec, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"))
                expect = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                if h != expect:
                    return {"ok": False, "count": count,
                            "error": f"seq {rec.get('seq')}: hash mismatch"}
                if rec.get("prev_hash") != prev:
                    return {"ok": False, "count": count,
                            "error": f"seq {rec.get('seq')}: prev_hash mismatch"}
                if int(rec.get("seq", -1)) != seq + 1:
                    return {"ok": False, "count": count,
                            "error": f"seq {rec.get('seq')}: seq mismatch"}
                prev, seq, count = h, seq + 1, count + 1
            return {"ok": True, "count": count, "error": ""}
    except Exception as e:
        error_log.report_error("audit", "verify_db", e, level="error")
    path = ws / "audit" / "events.jsonl"
    if not path.exists():
        return {"ok": True, "count": 0, "error": "no events yet"}
    prev, seq, count = "0" * 64, 0, 0
    try:
        with path.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                h = rec.pop("hash", None)
                payload = json.dumps(rec, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"))
                expect = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                if h != expect:
                    return {"ok": False, "count": count,
                            "error": f"line {lineno}: hash mismatch"}
                if rec.get("prev_hash") != prev:
                    return {"ok": False, "count": count,
                            "error": f"line {lineno}: prev_hash mismatch"}
                if int(rec.get("seq", -1)) != seq + 1:
                    return {"ok": False, "count": count,
                            "error": f"line {lineno}: seq mismatch"}
                prev, seq, count = h, seq + 1, count + 1
    except Exception as e:
        return {"ok": False, "count": count, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "count": count, "error": ""}


# ---------------- logging 捕获（warning 不再只走 stderr） ----------------

class _AuditLogHandler(logging.Handler):
    def __init__(self, audit: AuditLogger):
        super().__init__(level=logging.WARNING)
        self.audit = audit
        self.fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s")

    def emit(self, record: logging.LogRecord):
        try:
            line = self.fmt.format(record)
            with (self.audit.ws / "audit" / "warnings.log").open(
                    "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as e:
            error_log.swallow("audit_log._AuditLogHandler.emit", e)
        try:
            self.audit.log("warning", actor=record.name, data={
                "level": record.levelname,
                "message": record.getMessage()[:300],
            })
        except Exception as e:
            error_log.swallow("audit_log._AuditLogHandler.emit", e)


_HANDLER: _AuditLogHandler | None = None


def install_log_capture(ws: Path) -> AuditLogger:
    """把 harness logger 的 warning 同时写入 warnings.log 和 events.jsonl。"""
    global _HANDLER
    audit = get_audit(ws)
    logger = logging.getLogger("harness")
    logger.setLevel(logging.WARNING)
    if _HANDLER is not None and _HANDLER in logger.handlers:
        logger.removeHandler(_HANDLER)
    _HANDLER = _AuditLogHandler(audit)
    logger.addHandler(_HANDLER)
    return audit
