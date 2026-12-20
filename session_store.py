"""
session_store.py — 多会话持久化（新建 / 切换 / 删除 / 清空）

目录结构（全部在 workspace 内，随文件夹搬走）：
  data/sessions/index.json         会话元数据 + 当前 active
  data/sessions/<sid>.jsonl        每个会话的消息流（append-only + 哈希链）
  data/audit/session_trash/        删除/清空时归档的历史文件（可审计、可找回）

消息用 LangChain 官方 message_to_dict / messages_from_dict 序列化，
tool_calls / additional_kwargs["ts"] 都能原样往返。
"""

from __future__ import annotations

import json
import re
import uuid
import time
import hashlib
import datetime
import threading
from pathlib import Path
from typing import Any

from langchain_core.messages import message_to_dict, messages_from_dict

import lh_db
import error_log
from atomic_write import atomic_write


def _now() -> str:
    return datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _new_id() -> str:
    return ("s_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_"
            + uuid.uuid4().hex[:6])


# 会话 id 只可能是 _new_id() 生成的形状；工具传进来的 sid 先过这一道，
# 绝不允许用入参拼路径（防 ../ 与绝对路径）。
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _content_text(content: Any) -> str:
    """把 message content（字符串或多模态块列表）压成纯文本，供检索/展示。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for b in content:
            if isinstance(b, dict):
                t = b.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
                elif b.get("type") in ("image_url", "image", "video", "input_audio"):
                    parts.append("[media]")
                else:
                    parts.append(f"[{b.get('type', 'block')}]")
            else:
                parts.append(str(b)[:200])
        return "\n".join(parts)
    return str(content) if content is not None else ""


def _record_view(rec: dict) -> dict:
    """把一条 jsonl 记录转成只读视图（seq / 时间 / role / 文本 / 工具调用）。"""
    outer = rec.get("data") or {}
    inner = outer.get("data") if isinstance(outer.get("data"), dict) else outer
    role = str(rec.get("type") or outer.get("type") or inner.get("type") or "message")
    view: dict[str, Any] = {
        "seq": int(rec.get("seq", 0) or 0),
        "ts_local": str(rec.get("ts_local", "")),
        "role": role,
        "text": _content_text(inner.get("content")),
    }
    calls = []
    for tc in (inner.get("tool_calls") or []):
        if isinstance(tc, dict):
            calls.append({"name": str(tc.get("name", "")),
                          "id": str(tc.get("id", "")),
                          "args": tc.get("args", {})})
    if calls:
        view["tool_calls"] = calls
    if inner.get("tool_call_id"):
        view["tool_call_id"] = str(inner["tool_call_id"])
    if inner.get("name"):
        view["name"] = str(inner["name"])
    return view


def _looks_unreadable(text: str) -> bool:
    """粗略判断被错误解码的二进制，避免给 trigram 索引塞几十万噪声字符。"""
    if not text:
        return False
    if "\x00" in text:
        return True
    sample = text[:8192]
    bad = sum(1 for ch in sample
              if (ord(ch) < 32 and ch not in "\n\r\t") or ch == "\ufffd")
    return bad >= 10 and bad / max(1, len(sample)) > 0.02


def _record_hay(r: dict) -> str:
    """参与搜索的文本：正文 + 工具名 + 工具参数。"""
    text = str(r.get("text", ""))
    if _looks_unreadable(text):
        text = ""
    parts = [str(r.get("role", "")), str(r.get("name", "")), text]
    for c in (r.get("tool_calls") or []):
        parts.append(str(c.get("name", "")))
        try:
            parts.append(json.dumps(c.get("args", {}), ensure_ascii=False,
                                    sort_keys=True, default=str))
        except Exception as e:
            error_log.swallow("session_store._record_hay", e)
    return " ".join(parts).lower()


def _add_trigrams(index: dict, pos: int, r: dict):
    hay = _record_hay(r)
    if len(hay) < 3:
        return
    seen = set()
    for i in range(len(hay) - 2):
        tri = hay[i:i + 3]
        if tri in seen:
            continue
        seen.add(tri)
        index.setdefault(tri, set()).add(pos)


def _build_trigram(records: list[dict]) -> dict:
    index: dict = {}
    for i, r in enumerate(records):
        _add_trigrams(index, i, r)
    return index


class SessionStore:
    def __init__(self, ws: Path, audit: Any = None):
        self.ws = Path(ws).resolve()
        self.dir = self.ws / "sessions"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "index.json"
        self.trash = self.ws / "audit" / "session_trash"
        self.trash.mkdir(parents=True, exist_ok=True)
        self.audit = audit
        self._lock = threading.RLock()
        try:
            error_log.install_hooks(self.ws, audit)
        except Exception as e:
            error_log.swallow("session_store.SessionStore.__init__", e)
        try:
            self.db = lh_db.connect(self.ws)
        except Exception as e:
            self.db = None
            error_log.report_error("session_store", "open_sqlite", e, level="error")
        # sid -> (file_signature, records, trigram_index_or_None)
        self._cache: dict[str, tuple[tuple[int, int], list[dict], dict | None]] = {}
        self._cache_limit = 6
        # sid -> 上次与 SQLite 对齐时的 JSONL 文件签名（避免每次全量对账）
        self._db_synced: dict[str, tuple[int, int]] = {}
        self.index = self._load_index()
        if not self.index["sessions"]:
            self.create_session("会话 1", activate=True, _bootstrap=True)

    # ---------- index ----------
    def _load_index(self) -> dict:
        base = {"version": 1, "active": None, "sessions": []}
        if not self.index_path.exists():
            return base
        try:
            obj = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("sessions"), list):
                base.update(obj)
            # 过滤掉缺文件的脏记录
            base["sessions"] = [
                s for s in base["sessions"]
                if isinstance(s, dict) and s.get("id")
                and (self.dir / f"{s['id']}.jsonl").exists()
            ]
            ids = {s["id"] for s in base["sessions"]}
            if base.get("active") not in ids:
                base["active"] = base["sessions"][0]["id"] if base["sessions"] else None
        except Exception as e:
            error_log.swallow("session_store.SessionStore._load_index", e)
        return base

    def _save_index(self):
        atomic_write(self.index_path,
                     json.dumps(self.index, ensure_ascii=False, indent=2))

    def _meta(self, sid: str) -> dict | None:
        for s in self.index["sessions"]:
            if s.get("id") == sid:
                return s
        return None

    def _log(self, event: str, sid: str, data: dict | None = None):
        if self.audit is not None:
            try:
                self.audit.log(event, session_id=sid, actor="user", data=data or {})
            except Exception as e:
                error_log.swallow("session_store.SessionStore._log", e)

    # ---------- 会话 CRUD ----------
    def list_sessions(self) -> list[dict]:
        return [dict(s) for s in self.index["sessions"]]

    def active_id(self) -> str | None:
        return self.index.get("active")

    # ---------- per-session memory (model-written context summary) ----------
    def summary_path(self, sid: str) -> Path:
        if not _SID_RE.match(str(sid or "")):
            raise ValueError("invalid session id")
        return self.dir / f"{sid}.summary.json"

    def load_summary(self, sid: str | None = None) -> dict:
        sid = sid or self.active_id()
        try:
            p = self.summary_path(sid)
            if not p.is_file():
                return {}
            obj = json.loads(p.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def save_summary(self, sid: str, text: str, upto: int,
                     summary: str = "") -> dict:
        p = self.summary_path(sid)
        obj = {"text": str(text or "").strip(),
               "summary": str(summary or "").strip(),
               "upto": max(0, int(upto)),
               "updated_at": _now()}
        atomic_write(p, json.dumps(obj, ensure_ascii=False, indent=2))
        self._log("session.memory_write", sid, {"chars": len(obj["text"]),
                                                "summary_chars": len(obj["summary"]),
                                                "upto": obj["upto"]})
        return obj

    def clear_summary(self, sid: str | None = None) -> None:
        sid = sid or self.active_id()
        try:
            self.summary_path(sid).unlink(missing_ok=True)
        except Exception as e:
            error_log.swallow("session_store.SessionStore.clear_summary", e)

    def create_session(self, title: str | None = None, *, activate: bool = True,
                       _bootstrap: bool = False):
        with self._lock:
            return self._create_session_locked(title=title, activate=activate, _bootstrap=_bootstrap)

    def _create_session_locked(self, title: str | None = None, *, activate: bool = True,
                       _bootstrap: bool = False) -> dict:
        sid = _new_id()
        n = len(self.index["sessions"]) + 1
        meta = {
            "id": sid,
            "title": (title or f"会话 {n}").strip()[:60],
            "created_at": _now(),
            "updated_at": _now(),
            "message_count": 0,
        }
        (self.dir / f"{sid}.jsonl").write_text("", encoding="utf-8")
        self.index["sessions"].append(meta)
        if activate or self.index.get("active") is None:
            self.index["active"] = sid
        self._save_index()
        if not _bootstrap:
            self._log("session.create", sid, {"title": meta["title"]})
        return meta

    def switch(self, sid: str):
        with self._lock:
            return self._switch_locked(sid)

    def _switch_locked(self, sid: str) -> list[Any]:
        if self._meta(sid) is None:
            raise ValueError(f"unknown session: {sid}")
        self.index["active"] = sid
        self._save_index()
        self._log("session.switch", sid, {"title": self._meta(sid)["title"]})
        return self.load_messages(sid)

    def import_session_candidate(self, *, raw_jsonl: bytes, title: str,
                                 created_at: str, updated_at: str,
                                 summary: dict | None = None,
                                 extra_meta: dict | None = None,
                                 audit: bool = True) -> dict:
        """导入一条已校验的会话：分配新 sid、原子写入文件、登记索引并同步 SQLite。

        调用方必须先校验 raw_jsonl 的哈希链与消息结构；这里只负责落盘与一致性。
        失败时回滚本次写入（文件/索引/DB 行），不触碰现有会话与活动会话。"""
        with self._lock:
            sid = _new_id()
            path = self.dir / f"{sid}.jsonl"
            tmp = self.dir / f".import-{sid}.jsonl.tmp"
            summary_path = self.summary_path(sid) if summary is not None else None
            added = False
            try:
                data = raw_jsonl if isinstance(raw_jsonl, (bytes, bytearray)) else str(raw_jsonl).encode("utf-8")
                data = bytes(data)
                if data and not data.endswith(b"\n"):
                    data += b"\n"
                tmp.write_bytes(data)
                tmp.replace(path)
                if summary is not None and summary_path is not None:
                    atomic_write(summary_path, json.dumps(
                        summary, ensure_ascii=False, indent=2))
                count = 0
                for line in data.decode("utf-8", "replace").splitlines():
                    if line.strip():
                        count += 1
                meta = {
                    "id": sid,
                    "title": (str(title or "").strip() or "导入会话")[:60],
                    "created_at": str(created_at or _now()),
                    "updated_at": str(updated_at or _now()),
                    "message_count": count,
                }
                for k in ("imported_from", "source_format", "source_id",
                          "source_updated_at", "content_sha256", "source_key"):
                    v = (extra_meta or {}).get(k)
                    if v not in (None, ""):
                        meta[k] = str(v)[:200]
                self.index["sessions"].append(meta)
                self._save_index()
                added = True
                if self.db is not None:
                    try:
                        lh_db.sync_messages(self.db, sid, path, _record_view)
                    except Exception as e:
                        error_log.report_error("session_store", "import_sync_db", e,
                                               level="error", session_id=sid)
                try:
                    import session_files
                    session_files.ensure(self.ws, sid)
                except Exception as e:
                    error_log.swallow("session_store.import_session_candidate.dirs", e)
                self._invalidate(sid)
                if audit:
                    self._log("session.import", sid, {
                        "messages": count,
                        "sha256": str((extra_meta or {}).get("content_sha256") or ""),
                        "source": str((extra_meta or {}).get("imported_from") or "native"),
                        "source_id": str((extra_meta or {}).get("source_id") or ""),
                    })
                return dict(meta)
            except Exception:
                if added:
                    try:
                        self.index["sessions"] = [x for x in self.index["sessions"]
                                                  if x.get("id") != sid]
                        self._save_index()
                    except Exception as e2:
                        error_log.swallow("session_store.import_session_candidate.rollback_index", e2)
                for fp in (path, tmp, summary_path):
                    if fp is None:
                        continue
                    try:
                        fp.unlink(missing_ok=True)
                    except OSError as e2:
                        error_log.swallow("session_store.import_session_candidate.cleanup", e2)
                if self.db is not None:
                    try:
                        lh_db.delete_messages(self.db, sid)
                        lh_db.commit(self.db)
                    except Exception as e2:
                        error_log.swallow("session_store.import_session_candidate.rollback_db", e2)
                self._invalidate(sid)
                raise

    def delete(self, sid: str):
        with self._lock:
            return self._delete_locked(sid)

    def _delete_locked(self, sid: str) -> bool:
        meta = self._meta(sid)
        if meta is None:
            return False
        src = self.dir / f"{sid}.jsonl"
        # 归档而不是硬删：审计可追溯，误删可找回
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = self.trash / f"{sid}_{stamp}.jsonl"
        try:
            if src.exists():
                src.replace(dst)
        except Exception:
            dst = None
        try:
            sp = self.summary_path(sid)
            if sp.exists():
                sp.replace(self.trash / f"{sid}_{stamp}.summary.json")
        except Exception as e:
            error_log.swallow("session_store.SessionStore.delete", e)
        self.index["sessions"] = [s for s in self.index["sessions"] if s["id"] != sid]
        if self.index.get("active") == sid:
            self.index["active"] = (self.index["sessions"][0]["id"]
                                    if self.index["sessions"] else None)
        if self.index.get("active") is None:
            # 至少保留一个会话，界面不会进入空状态
            self.create_session("会话 1", activate=True, _bootstrap=True)
        self._save_index()
        if self.db is not None:
            lh_db.delete_messages(self.db, sid)
            lh_db.commit(self.db)
        self._invalidate(sid)
        self._log("session.delete", sid, {
            "title": meta["title"],
            "message_count": meta.get("message_count", 0),
            "archived_to": str(dst.name) if dst else "none",
        })
        return True

    def rename(self, sid: str, title: str):
        with self._lock:
            return self._rename_locked(sid, title)

    def _rename_locked(self, sid: str, title: str) -> bool:
        meta = self._meta(sid)
        if meta is None:
            return False
        new = str(title or "").strip()[:40] or meta.get("title", "会话")
        meta["title"] = new
        meta["updated_at"] = _now()
        self._save_index()
        self._log("session.rename", sid, {"title": new})
        return True

    def clear_messages(self, sid: str | None = None):
        with self._lock:
            return self._clear_messages_locked(sid)

    def _clear_messages_locked(self, sid: str | None = None) -> bool:
        """清空当前会话消息：旧文件归档，新文件为空，会话本身保留。"""
        sid = sid or self.index.get("active")
        meta = self._meta(sid) if sid else None
        if meta is None:
            return False
        src = self.dir / f"{sid}.jsonl"
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = self.trash / f"{sid}_clear_{stamp}.jsonl"
        try:
            if src.exists():
                src.replace(dst)
        except Exception:
            dst = None
        try:
            sp = self.summary_path(sid)
            if sp.exists():
                sp.replace(self.trash / f"{sid}_clear_{stamp}.summary.json")
        except Exception as e:
            error_log.swallow("session_store.SessionStore.clear_messages", e)
        src.write_text("", encoding="utf-8")
        meta["message_count"] = 0
        meta["updated_at"] = _now()
        if self.db is not None:
            lh_db.delete_messages(self.db, sid)
            lh_db.commit(self.db)
        self._save_index()
        self._invalidate(sid)
        self._log("session.clear", sid, {
            "title": meta["title"],
            "archived_to": str(dst.name) if dst else "none",
        })
        return True

    # ---------- 消息流 ----------
    def load_messages(self, sid: str | None = None) -> list[Any]:
        # 同一 SQLite 连接跨线程复用：读也串行化（与 append_messages 同一把 RLock）
        with self._lock:
            return self._load_messages_locked(sid)

    def _load_messages_locked(self, sid: str | None = None) -> list[Any]:
        sid = sid or self.index.get("active")
        if not sid:
            return []
        path = self.dir / f"{sid}.jsonl"
        if not path.exists():
            return []
        self._ensure_session_import(sid, path)
        msgs: list[Any] = []
        if self.db is not None:
            try:
                for _seq, data in lh_db.load_message_dicts(self.db, sid):
                    msgs.extend(messages_from_dict([data]))
                if msgs:
                    return msgs
            except Exception as e:
                error_log.report_error("session_store", "load_messages_db", e,
                                       level="error", session_id=sid)
        try:
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    if "data" in rec:
                        msgs.extend(messages_from_dict([rec["data"]]))
        except Exception as e:
            error_log.report_error("session_store", "load_messages_jsonl", e,
                                   level="warning", session_id=sid)
        return msgs

    def append_messages(self, messages: list[Any], sid: str | None = None) -> list[int]:
        """追加消息（每条带 seq/ts/hash 链），并更新元数据。返回本次分配到的 seq 列表。"""
        with self._lock:
            sid = sid or self.index.get("active")
            if not sid or not messages:
                return []
            path = self.dir / f"{sid}.jsonl"
            self._ensure_session_import(sid, path if path.exists() else None)
            old_sig = None
            try:
                st = path.stat()
                old_sig = (st.st_mtime_ns, st.st_size)
            except Exception as e:
                error_log.swallow("session_store.SessionStore.append_messages", e)
            seq, prev = self._tail(path)
            assigned: list[int] = []
            new_views: list[dict] = []
            db_failed = False
            try:
                with path.open("a", encoding="utf-8") as f:
                    for m in messages:
                        rec = {
                            "seq": seq + 1,
                            "ts": time.time(),
                            "ts_local": _now(),
                            "type": getattr(m, "type", "message"),
                            "data": message_to_dict(m),
                            "prev_hash": prev,
                        }
                        payload = json.dumps(rec, ensure_ascii=False, sort_keys=True,
                                             separators=(",", ":"))
                        h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                        rec["hash"] = h
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        view = _record_view(rec)
                        new_views.append(view)
                        if self.db is not None and not lh_db.insert_message(
                                self.db, sid, rec, view):
                            db_failed = True
                            error_log.report_error("session_store", "insert_message_db",
                                                   level="error", session_id=sid,
                                                   extra={"seq": rec.get("seq")})
                        seq, prev = seq + 1, h
                        assigned.append(seq)
                    f.flush()
            except Exception as e:
                error_log.report_error("session_store", "append_jsonl", e,
                                       level="error", session_id=sid)
            if self.db is not None:
                lh_db.commit(self.db)
            meta = self._meta(sid)
            if meta is not None:
                meta["message_count"] = seq
                meta["updated_at"] = _now()
                self._save_index()
            try:
                st = path.stat()
                new_sig = (st.st_mtime_ns, st.st_size)
                if self.db is not None and not db_failed:
                    self._db_synced[sid] = new_sig
                elif db_failed:
                    # 写库失败：标记失效，下次读取时从 JSONL 对账补回
                    self._db_synced.pop(sid, None)
                self._cache_append(sid, old_sig, new_sig, new_views)
            except Exception:
                self._invalidate(sid)
            return assigned

    def _tail(self, path: Path) -> tuple[int, str]:
        if not path.exists():
            return 0, "0" * 64
        seq, prev = 0, "0" * 64
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    seq = int(rec.get("seq", seq))
                    prev = str(rec.get("hash", prev))
        except Exception as e:
            error_log.swallow("session_store.SessionStore._tail", e)
        return seq, prev

    def verify(self, sid: str | None = None) -> dict:
        """校验某个会话（默认当前）的消息哈希链。"""
        sid = sid or self.index.get("active")
        path = self.dir / f"{sid}.jsonl" if sid else None
        if path is None or not path.exists():
            return {"ok": False, "error": "no such session"}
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
                    if hashlib.sha256(payload.encode("utf-8")).hexdigest() != h:
                        return {"ok": False, "error": f"line {lineno}: hash mismatch"}
                    if rec.get("prev_hash") != prev or int(rec.get("seq", -1)) != seq + 1:
                        return {"ok": False, "error": f"line {lineno}: chain mismatch"}
                    prev, seq, count = h, seq + 1, count + 1
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "count": count, "error": ""}

    # ---------- 只读记录访问（历史回查用；只读，绝不写） ----------
    def known(self, sid: str) -> bool:
        """这个 sid 是不是 index 里登记过的会话（工具入参校验用）。"""
        s = str(sid or "")
        return bool(_SID_RE.match(s)) and self._meta(s) is not None

    def _records_path(self, sid: str | None) -> Path | None:
        """只认 index 里登记过的 sid —— 路径永远不由工具入参直接拼。"""
        s = str(sid or self.index.get("active") or "")
        if not self.known(s):
            return None
        p = self.dir / f"{s}.jsonl"
        return p if p.exists() else None

    def _invalidate(self, sid: str):
        with self._lock:
            self._cache.pop(sid, None)
            self._db_synced.pop(sid, None)

    def _cache_put(self, sid: str, sig: tuple[int, int],
                   records: list[dict], index: dict | None):
        with self._lock:
            if sid not in self._cache and len(self._cache) >= self._cache_limit:
                # 简单的 FIFO 淘汰：够用，且不会无限占用内存。
                self._cache.pop(next(iter(self._cache)), None)
            self._cache[sid] = (sig, records, index)

    def _cache_get(self, sid: str, sig: tuple[int, int]):
        with self._lock:
            ent = self._cache.get(sid)
            if ent and ent[0] == sig:
                return ent
        return None

    def _cache_append(self, sid: str, old_sig, new_sig,
                      new_views: list[dict]):
        """如果缓存仍然有效，增量追加记录和 trigram；否则只失效。"""
        if not new_views:
            if old_sig is not None and new_sig != old_sig:
                self._invalidate(sid)
            return
        with self._lock:
            ent = self._cache.get(sid)
            if ent is None or old_sig is None or ent[0] != old_sig:
                self._cache.pop(sid, None)
                return
            old_records, idx = ent[1], ent[2]
            start = len(old_records)
            records = old_records + new_views
            if idx is not None:
                for k, r in enumerate(new_views):
                    _add_trigrams(idx, start + k, r)
            if sid not in self._cache and len(self._cache) >= self._cache_limit:
                self._cache.pop(next(iter(self._cache)), None)
            self._cache[sid] = (new_sig, records, idx)

    def _ensure_session_import(self, sid: str, path: Path | None):
        """让 SQLite 与 JSONL 对齐：把库里缺的消息按 seq 补进来。

        不只是「首次导入」——写库失败、外部增补、部分导入都会在这里补齐。
        用文件签名缓存对齐结果：文件没变时不重复全文扫描。
        """
        if self.db is None or path is None:
            return
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except Exception:
            return
        if self._db_synced.get(sid) == sig:
            return
        try:
            n = lh_db.sync_messages(self.db, sid, path, _record_view)
            self._db_synced[sid] = sig
            if n:
                error_log.report_error(
                    "session_store", "sync_jsonl_to_db", level="info",
                    session_id=sid, extra={"messages": n})
        except Exception as e:
            error_log.report_error("session_store", "sync_jsonl_to_db", e,
                                   level="error", session_id=sid)

    def _load_records_cached(self, sid: str | None) -> list[dict]:
        with self._lock:
            return self._load_records_cached_locked(sid)

    def _load_records_cached_locked(self, sid: str | None) -> list[dict]:
        key = str(sid or self.index.get("active") or "")
        path = self._records_path(key)
        if path is None:
            return []
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except Exception:
            return []
        ent = self._cache_get(key, sig)
        if ent is not None:
            return ent[1]
        self._ensure_session_import(key, path)
        if self.db is not None:
            try:
                rows = lh_db.load_records(self.db, key)
                if rows:
                    self._cache_put(key, sig, rows, None)
                    return rows
            except Exception as e:
                error_log.report_error("session_store", "load_records_db", e,
                                       level="error", session_id=key)
        out: list[dict] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(_record_view(json.loads(line)))
                    except Exception:
                        continue
        except Exception:
            return []
        self._cache_put(key, sig, out, None)
        return out

    def load_records(self, sid: str | None = None) -> list[dict]:
        """读某会话的全部记录（只读视图，含 seq）。未知会话返回 []。"""
        return list(self._load_records_cached(sid))

    def _get_trigram_index(self, sid: str) -> tuple[list[dict], dict]:
        key = str(sid or self.index.get("active") or "")
        records = self._load_records_cached(key)
        ent = None
        path = self._records_path(key)
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            ent = self._cache_get(key, sig)
        except Exception:
            sig = (0, 0)
        if ent is not None and ent[2] is not None:
            return ent[1], ent[2]
        idx = _build_trigram(records)
        if ent is not None:
            self._cache_put(key, sig, ent[1], idx)
        return records, idx

    def load_messages_seq(self, sid: str | None = None) -> tuple[list[Any], list[int]]:
        """同 load_messages，但同时给出每条消息的 seq（一一对应）。"""
        with self._lock:
            return self._load_messages_seq_locked(sid)

    def _load_messages_seq_locked(self, sid: str | None = None) -> tuple[list[Any], list[int]]:
        key = str(sid or self.index.get("active") or "")
        path = self._records_path(key)
        if path is None:
            return [], []
        self._ensure_session_import(key, path)
        msgs: list[Any] = []
        seqs: list[int] = []
        if self.db is not None:
            try:
                for seq, data in lh_db.load_message_dicts(self.db, key):
                    got = messages_from_dict([data])
                    msgs.extend(got)
                    seqs.extend([int(seq)] * len(got))
                if msgs:
                    return msgs, seqs
            except Exception as e:
                error_log.report_error("session_store", "load_messages_seq_db", e,
                                       level="error", session_id=key)
        try:
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    if "data" not in rec:
                        continue
                    got = messages_from_dict([rec["data"]])
                    msgs.extend(got)
                    seqs.extend([int(rec.get("seq", 0) or 0)] * len(got))
        except Exception as e:
            error_log.report_error("session_store", "load_messages_seq_jsonl", e,
                                   level="warning", session_id=key)
        return msgs, seqs

    def read_records(self, seq_from: int, seq_to: int, sid: str | None = None) -> list[dict]:
        """按 seq 区间读原文（闭区间）。"""
        try:
            lo, hi = int(seq_from), int(seq_to)
        except Exception:
            return []
        if lo > hi:
            lo, hi = hi, lo
        return [r for r in self.load_records(sid) if lo <= r["seq"] <= hi]

    def search_records(self, query: str, sid: str | None = None,
                       limit: int = 20) -> list[dict]:
        """按关键词检索（trigram 索引 + 精确回表）。返回最近 limit 条命中。"""
        q = str(query or "").strip().lower()
        if not q:
            return []
        try:
            lim = max(1, int(limit))
        except Exception:
            lim = 20
        records, idx = self._get_trigram_index(sid or "")
        hits: list[dict] = []
        if len(q) >= 3:
            candidates = None
            for i in range(len(q) - 2):
                s = idx.get(q[i:i + 3])
                if not s:
                    return []
                candidates = set(s) if candidates is None else candidates & s
                if not candidates:
                    return []
            # 从最新往旧扫，够 limit 条即停（结果仍按时间升序返回）
            for i in sorted(candidates, reverse=True):
                if q in _record_hay(records[i]):
                    hits.append(records[i])
                    if len(hits) >= lim:
                        break
        else:
            for i in range(len(records) - 1, -1, -1):
                if q in _record_hay(records[i]):
                    hits.append(records[i])
                    if len(hits) >= lim:
                        break
        hits.reverse()
        return hits
