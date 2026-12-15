"""
error_log.py — 统一错误/降级落盘。

分流：
  * data/logs/errors.jsonl  —— 未预期错误、带 traceback、可供排查；
  * data/logs/harness.log   —— 预期内的降级/警告（轮转）；
  * audit/events.jsonl      —— 安全与权限事件仍走 AuditLogger，不混入普通错误。

原则：失败可以降级，但不能无痕。
"""
from __future__ import annotations

import json
import sys
import time
import traceback
import threading
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_LOGGER: logging.Logger | None = None
_WS: Path | None = None
_AUDIT: Any = None


def _redact(text: str) -> str:
    s = str(text or "")
    # 只做最小必要脱敏；错误日志不应包含正文/密钥，但防御性处理常见形态。
    import re
    s = re.sub(r"sk-[A-Za-z0-9_\-]{12,}", "[REDACTED]", s)
    s = re.sub(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*\S+",
               r"\1=[REDACTED]", s)
    return s[:4000]


def _ensure(ws: Path):
    global _LOGGER, _WS
    ws = Path(ws).resolve()
    if _LOGGER is not None and _WS == ws:
        return
    logs = ws / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    lg = logging.getLogger("harness.errors")
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    for h in list(lg.handlers):
        lg.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    fh = RotatingFileHandler(logs / "harness.log", maxBytes=2 * 1024 * 1024,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter(
        "[%(asctime)s] %(levelname)s %(name)s: %(message)s"))
    lg.addHandler(fh)
    _LOGGER = lg
    _WS = ws


def install_hooks(ws: Path, audit: Any = None):
    """安装未捕获异常兜底（sys / thread）。Tk 回调在 GUI 里另装。"""
    global _AUDIT
    _ensure(ws)
    if audit is not None:
        _AUDIT = audit

    def _sys_hook(exc_type, exc, tb):
        report_error("process", "uncaught", exc,
                     traceback_text="".join(traceback.format_exception(exc_type, exc, tb)),
                     level="error")
        try:
            sys.__excepthook__(exc_type, exc, tb)
        except Exception:
            pass

    def _thread_hook(args):
        report_error("thread", "uncaught", args.exc_value,
                     level="error",
                     traceback_text="".join(traceback.format_exception(
                         args.exc_type, args.exc_value, args.exc_traceback)))

    sys.excepthook = _sys_hook
    try:
        threading.excepthook = _thread_hook
    except Exception:
        pass


def report_error(component: str, operation: str, exc: BaseException | None = None,
                 *, session_id: str = "", level: str = "warning",
                 traceback_text: str = "", user_visible: bool = False,
                 audit_event: str = "", audit_data: dict | None = None,
                 extra: dict | None = None) -> dict:
    """统一错误/降级入口；返回写入的记录。"""
    ws = _WS
    if ws is None:
        return {}
    _ensure(ws)
    lvl = str(level or "warning").lower()
    rec = {
        "ts": round(time.time(), 3),
        "ts_local": time.strftime("%Y-%m-%d %H:%M:%S"),
        "level": lvl,
        "component": str(component or ""),
        "operation": str(operation or ""),
        "session_id": str(session_id or ""),
        "user_visible": bool(user_visible),
        "exc_type": type(exc).__name__ if exc is not None else "",
        "message": _redact(str(exc) if exc is not None else ""),
        "extra": extra or {},
    }
    if traceback_text:
        rec["traceback"] = _redact(traceback_text)
    if lvl in ("warning", "error", "critical") or user_visible:
        with _LOCK:
            try:
                with (ws / "logs" / "errors.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except Exception:
                pass
    if _LOGGER is not None:
        try:
            text = f"{rec['component']}.{rec['operation']}: " \
                   f"{rec['exc_type']}: {rec['message']}"
            if lvl in ("error", "critical"):
                _LOGGER.error(text)
            elif lvl == "info":
                _LOGGER.info(text)
            else:
                _LOGGER.warning(text)
        except Exception:
            pass
    if audit_event and _AUDIT is not None:
        try:
            data = dict(audit_data or {})
            data.setdefault("component", component)
            data.setdefault("operation", operation)
            data.setdefault("error", rec["message"][:300])
            _AUDIT.log(audit_event, session_id=session_id, actor="system", data=data)
        except Exception:
            pass
    return rec
