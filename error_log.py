"""
error_log.py — 统一错误/降级落盘。

分流：
  * data/logs/errors.jsonl  —— 未预期错误 / 需要人工关注的错误，带 traceback（轮转）；
  * data/logs/harness.log   —— 预期内的降级/警告与错误摘要（轮转）；
  * data/logs/swallowed.jsonl —— 被 except 吞掉的异常（限流聚合、轮转，供审计）；
  * audit/events.jsonl      —— 安全与权限事件仍走 AuditLogger，不混入普通错误。

原则：失败可以降级，但不能无痕；普通警告不污染 errors.jsonl，错误不丢 traceback。
"""
from __future__ import annotations

import json
import re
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

# swallow() 的限流状态：key -> {"bucket", "written", "suppressed", "last"}
_SWALLOW_STATE: dict[str, dict] = {}
_SWALLOW_QUOTA = 3          # 每个 key 每分钟最多原样写 3 条，其余只计数
_SWALLOW_MAX_BYTES = 2 * 1024 * 1024
_SWALLOW_BACKUPS = 2
_ERROR_MAX_BYTES = 2 * 1024 * 1024
_ERROR_BACKUPS = 2

_REDACT_SK = re.compile(r"sk-[A-Za-z0-9_\-]{12,}")
_REDACT_KV = re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*\S+")


def _redact(text: str) -> str:
    s = str(text or "")
    # 只做最小必要脱敏；错误日志不应包含正文/密钥，但防御性处理常见形态。
    s = _REDACT_SK.sub("[REDACTED]", s)
    s = _REDACT_KV.sub(r"\1=[REDACTED]", s)
    return s[:4000]


def _ensure(ws: Path):
    global _LOGGER, _WS
    ws = Path(ws).resolve()
    with _LOCK:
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
            except Exception as e:
                pass
        fh = RotatingFileHandler(logs / "harness.log", maxBytes=2 * 1024 * 1024,
                                 backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "[%(asctime)s] %(levelname)s %(name)s: %(message)s"))
        lg.addHandler(fh)
        _LOGGER = lg
        _WS = ws


def _swallow_file(ws: Path) -> Path:
    return ws / "logs" / "swallowed.jsonl"


def _append_error_jsonl(ws: Path, rec: dict) -> None:
    """追加一条 errors.jsonl；超过上限时轮转（.1 / .2），避免长期运行无限增长。"""
    p = ws / "logs" / "errors.jsonl"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size >= _ERROR_MAX_BYTES:
            oldest = p.with_name(p.name + f".{_ERROR_BACKUPS}")
            if oldest.exists():
                oldest.unlink()
            for i in range(_ERROR_BACKUPS - 1, 0, -1):
                src = p.with_name(p.name + f".{i}")
                if src.exists():
                    src.replace(p.with_name(p.name + f".{i + 1}"))
            p.replace(p.with_name(p.name + ".1"))
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass  # 日志设施自身的失败不能再抛给调用方


def _append_swallowed(ws: Path, rec: dict) -> None:
    """追加一行到 swallowed.jsonl；超过上限时轮转（.1 / .2）。"""
    p = _swallow_file(ws)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size >= _SWALLOW_MAX_BYTES:
            oldest = p.with_name(p.name + f".{_SWALLOW_BACKUPS}")
            if oldest.exists():
                oldest.unlink()
            for i in range(_SWALLOW_BACKUPS - 1, 0, -1):
                src = p.with_name(p.name + f".{i}")
                if src.exists():
                    src.replace(p.with_name(p.name + f".{i + 1}"))
            p.replace(p.with_name(p.name + ".1"))
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        pass  # 日志设施自身的失败不能再抛给调用方


def swallow(where: str, exc: BaseException | str | None = None, *,
            detail: str = "") -> None:
    """记录一处被 except 吞掉的异常（不抛出、不改变控制流）。

    where 用稳定的位置名（如 "harness_gui._refresh_tasks"），不带行号，
    这样代码改动后聚合键不变。同一位置每分钟最多写 _SWALLOW_QUOTA 条，
    其余聚合为一条 suppressed 记录，避免刷爆磁盘。
    """
    ws = _WS
    if ws is None:
        return
    where = str(where or "unknown")
    if isinstance(exc, BaseException):
        etype = type(exc).__name__
        msg = _redact(str(exc))[:300]
    else:
        etype = ""
        msg = _redact(str(exc or ""))[:300]
    try:
        rec = {
            "ts": round(time.time(), 3),
            "ts_local": time.strftime("%Y-%m-%d %H:%M:%S"),
            "where": where,
            "exc_type": etype,
            "message": msg,
        }
        if detail:
            rec["detail"] = _redact(str(detail))[:300]
        with _LOCK:
            key = f"{where}|{etype}"
            now = time.time()
            bucket = int(now // 60)
            st = _SWALLOW_STATE.get(key)
            if st is None or st.get("bucket") != bucket:
                if st and st.get("suppressed"):
                    _append_swallowed(ws, {
                        "ts": round(now, 3),
                        "ts_local": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "where": where, "exc_type": etype,
                        "suppressed": int(st["suppressed"]),
                    })
                st = {"bucket": bucket, "written": 0, "suppressed": 0}
                _SWALLOW_STATE[key] = st
            if st["written"] < _SWALLOW_QUOTA:
                st["written"] += 1
                _append_swallowed(ws, rec)
            else:
                st["suppressed"] += 1
    except Exception as e:
        pass


def flush_swallowed() -> None:
    """退出前把各 key 尚未写出的 suppressed 计数落盘。"""
    ws = _WS
    if ws is None:
        return
    try:
        with _LOCK:
            now = time.time()
            for key, st in list(_SWALLOW_STATE.items()):
                if st.get("suppressed"):
                    where, _, etype = key.partition("|")
                    _append_swallowed(ws, {
                        "ts": round(now, 3),
                        "ts_local": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "where": where, "exc_type": etype,
                        "suppressed": int(st["suppressed"]),
                    })
                    st["suppressed"] = 0
    except Exception as e:
        pass


def swallowed_summary(ws: Path | None = None, limit: int = 30) -> dict:
    """按位置聚合 swallowed.jsonl，返回总计与最近若干条（CLI / 测试用）。"""
    root = Path(ws) if ws is not None else _WS
    if root is None:
        return {"total": 0, "suppressed": 0, "by_where": [], "recent": []}
    files = [_swallow_file(root)] + [
        _swallow_file(root).with_name(_swallow_file(root).name + f".{i}")
        for i in range(1, _SWALLOW_BACKUPS + 1)]
    total = suppressed = 0
    counts: dict[str, int] = {}
    recent: list[dict] = []
    for p in files:
        if not p.is_file():
            continue
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                n = int(rec.get("suppressed", 0) or 0)
                where = str(rec.get("where", ""))
                if n:
                    suppressed += n
                    counts[where] = counts.get(where, 0) + n
                    continue
                total += 1
                counts[where] = counts.get(where, 0) + 1
                recent.append(rec)
        except Exception:
            continue
    recent.sort(key=lambda r: r.get("ts", 0))
    return {
        "total": total + suppressed,
        "suppressed": suppressed,
        "by_where": sorted(
            ({"where": k, "count": v} for k, v in counts.items()),
            key=lambda x: -x["count"])[:limit],
        "recent": recent[-limit:],
    }


def install_hooks(ws: Path, audit: Any = None):
    """安装未捕获异常兜底（sys / thread / unraisable）。Tk 回调在 GUI 里另装。"""
    global _AUDIT
    try:
        _ensure(ws)
    except Exception:
        pass
    if audit is not None:
        _AUDIT = audit

    def _sys_hook(exc_type, exc, tb):
        report_error("process", "uncaught", exc,
                     traceback_text="".join(traceback.format_exception(exc_type, exc, tb)),
                     level="error")
        try:
            sys.__excepthook__(exc_type, exc, tb)
        except Exception as e:
            pass

    def _thread_hook(args):
        report_error("thread", "uncaught", args.exc_value,
                     level="error",
                     traceback_text="".join(traceback.format_exception(
                         args.exc_type, args.exc_value, args.exc_traceback)))

    def _unraisable_hook(args):
        try:
            obj = getattr(args, "object", None)
            where = "unraisable." + (type(obj).__name__ if obj is not None else "?")
            swallow(where, args.exc_value,
                    detail=str(getattr(args, "err_msg", "") or ""))
        except Exception as e:
            pass

    sys.excepthook = _sys_hook
    try:
        threading.excepthook = _thread_hook
    except Exception as e:
        pass
    try:
        sys.unraisablehook = _unraisable_hook
    except Exception as e:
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
    try:
        _ensure(ws)
    except Exception:
        pass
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
    # 分流：errors.jsonl 只收错误/用户可见错误，普通 warning 只进 harness.log；
    # 错误自动补齐 traceback，便于直接定位（不必依赖 Tk/线程钩子）。
    to_errors = lvl in ("error", "critical") or user_visible
    if isinstance(exc, BaseException) and not traceback_text and to_errors:
        try:
            traceback_text = "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__))
        except Exception:
            traceback_text = ""
    if traceback_text:
        rec["traceback"] = _redact(traceback_text)
    if to_errors:
        with _LOCK:
            _append_error_jsonl(ws, rec)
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
        except Exception as e:
            pass
    if audit_event and _AUDIT is not None:
        try:
            data = dict(audit_data or {})
            data.setdefault("component", component)
            data.setdefault("operation", operation)
            data.setdefault("error", rec["message"][:300])
            _AUDIT.log(audit_event, session_id=session_id, actor="system", data=data)
        except Exception as e:
            pass
    return rec
