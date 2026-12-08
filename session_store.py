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
import uuid
import time
import hashlib
import datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import message_to_dict, messages_from_dict


def _now() -> str:
    return datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _new_id() -> str:
    return ("s_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_"
            + uuid.uuid4().hex[:6])


class SessionStore:
    def __init__(self, ws: Path, audit: Any = None):
        self.ws = Path(ws).resolve()
        self.dir = self.ws / "sessions"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "index.json"
        self.trash = self.ws / "audit" / "session_trash"
        self.trash.mkdir(parents=True, exist_ok=True)
        self.audit = audit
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
        except Exception:
            pass
        return base

    def _save_index(self):
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.index, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.index_path)

    def _meta(self, sid: str) -> dict | None:
        for s in self.index["sessions"]:
            if s.get("id") == sid:
                return s
        return None

    def _log(self, event: str, sid: str, data: dict | None = None):
        if self.audit is not None:
            try:
                self.audit.log(event, session_id=sid, actor="user", data=data or {})
            except Exception:
                pass

    # ---------- 会话 CRUD ----------
    def list_sessions(self) -> list[dict]:
        return [dict(s) for s in self.index["sessions"]]

    def active_id(self) -> str | None:
        return self.index.get("active")

    def create_session(self, title: str | None = None, *, activate: bool = True,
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

    def switch(self, sid: str) -> list[Any]:
        if self._meta(sid) is None:
            raise ValueError(f"unknown session: {sid}")
        self.index["active"] = sid
        self._save_index()
        self._log("session.switch", sid, {"title": self._meta(sid)["title"]})
        return self.load_messages(sid)

    def delete(self, sid: str) -> bool:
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
        self.index["sessions"] = [s for s in self.index["sessions"] if s["id"] != sid]
        if self.index.get("active") == sid:
            self.index["active"] = (self.index["sessions"][0]["id"]
                                    if self.index["sessions"] else None)
        if self.index.get("active") is None:
            # 至少保留一个会话，界面不会进入空状态
            self.create_session("会话 1", activate=True, _bootstrap=True)
        self._save_index()
        self._log("session.delete", sid, {
            "title": meta["title"],
            "message_count": meta.get("message_count", 0),
            "archived_to": str(dst.name) if dst else "none",
        })
        return True

    def rename(self, sid: str, title: str) -> bool:
        meta = self._meta(sid)
        if meta is None:
            return False
        new = str(title or "").strip()[:40] or meta.get("title", "会话")
        meta["title"] = new
        meta["updated_at"] = _now()
        self._save_index()
        self._log("session.rename", sid, {"title": new})
        return True

    def clear_messages(self, sid: str | None = None) -> bool:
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
        src.write_text("", encoding="utf-8")
        meta["message_count"] = 0
        meta["updated_at"] = _now()
        self._save_index()
        self._log("session.clear", sid, {
            "title": meta["title"],
            "archived_to": str(dst.name) if dst else "none",
        })
        return True

    # ---------- 消息流 ----------
    def load_messages(self, sid: str | None = None) -> list[Any]:
        sid = sid or self.index.get("active")
        if not sid:
            return []
        path = self.dir / f"{sid}.jsonl"
        if not path.exists():
            return []
        msgs: list[Any] = []
        try:
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    if "data" in rec:
                        msgs.extend(messages_from_dict([rec["data"]]))
        except Exception:
            pass
        return msgs

    def append_messages(self, messages: list[Any], sid: str | None = None):
        """追加消息（每条带 seq/ts/hash 链），并更新元数据。"""
        sid = sid or self.index.get("active")
        if not sid or not messages:
            return
        path = self.dir / f"{sid}.jsonl"
        seq, prev = self._tail(path)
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
                    seq, prev = seq + 1, h
                f.flush()
        except Exception as e:
            print(f"[SESSION_WRITE_FAILED] {sid}: {e}", flush=True)
        meta = self._meta(sid)
        if meta is not None:
            meta["message_count"] = seq
            meta["updated_at"] = _now()
            self._save_index()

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
        except Exception:
            pass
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
