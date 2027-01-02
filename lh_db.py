"""
lh_db.py — Local Harness 的 SQLite 结构化存储。

只存 LH 系统信息：聊天消息、审计事件（以及后续的摘要/任务索引）。
workspace 里的实际文件、上传、媒体仍留在磁盘，数据库只存元数据/路径。

JSONL 仍保留为导出/快照格式；数据库是主读取源，缺失时从 JSONL 导入。
"""
from __future__ import annotations
import error_log

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  session_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  ts REAL NOT NULL,
  ts_local TEXT NOT NULL,
  type TEXT NOT NULL,
  data_json TEXT NOT NULL,
  role TEXT,
  text TEXT,
  tool_calls_json TEXT,
  tool_call_id TEXT,
  tool_name TEXT,
  prev_hash TEXT,
  hash TEXT,
  PRIMARY KEY (session_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_messages_session_seq
  ON messages(session_id, seq);

CREATE TABLE IF NOT EXISTS audit_events (
  seq INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  ts_local TEXT NOT NULL,
  event TEXT NOT NULL,
  session_id TEXT,
  run_id TEXT,
  actor TEXT,
  data_json TEXT,
  prev_hash TEXT,
  hash TEXT,
  raw_json TEXT
);
"""


def db_path(ws: Path) -> Path:
    return Path(ws).resolve() / "harness.db"


def connect(ws: Path) -> sqlite3.Connection:
    p = db_path(ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(_SCHEMA)
    # 旧库升级：保留原始事件 JSON，哈希校验必须逐字段一致。
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_events)")}
        if "raw_json" not in cols:
            conn.execute("ALTER TABLE audit_events ADD COLUMN raw_json TEXT")
    except Exception as e:
        error_log.swallow("lh_db.connect", e)
    conn.commit()
    return conn


def count_messages(conn: sqlite3.Connection, sid: str) -> int:
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id=?", (sid,)
        ).fetchone()[0])
    except Exception:
        return 0


def insert_message(conn: sqlite3.Connection, sid: str, rec: dict,
                   view: dict) -> bool:
    try:
        conn.execute(
            "INSERT OR REPLACE INTO messages"
            "(session_id,seq,ts,ts_local,type,data_json,role,text,"
            "tool_calls_json,tool_call_id,tool_name,prev_hash,hash)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, int(rec.get("seq", 0)), float(rec.get("ts", 0) or 0),
             str(rec.get("ts_local", "")), str(rec.get("type", "message")),
             json.dumps(rec.get("data") or {}, ensure_ascii=False),
             str(view.get("role", "")), str(view.get("text", "")),
             json.dumps(view.get("tool_calls") or [], ensure_ascii=False,
                        default=str),
             str(view.get("tool_call_id", "")), str(view.get("name", "")),
             str(rec.get("prev_hash", "")), str(rec.get("hash", ""))))
        return True
    except Exception:
        return False


def commit(conn: sqlite3.Connection):
    try:
        conn.commit()
    except Exception as e:
        error_log.swallow("lh_db.commit", e)


def delete_messages(conn: sqlite3.Connection, sid: str) -> bool:
    try:
        conn.execute("DELETE FROM messages WHERE session_id=?", (sid,))
        return True
    except Exception:
        return False


def load_message_rows(conn: sqlite3.Connection, sid: str) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(
            "SELECT * FROM messages WHERE session_id=? ORDER BY seq", (sid,)
        ).fetchall())
    except Exception:
        return []


def load_records(conn: sqlite3.Connection, sid: str) -> list[dict]:
    out = []
    for r in load_message_rows(conn, sid):
        item = {
            "seq": int(r["seq"]),
            "ts_local": str(r["ts_local"] or ""),
            "role": str(r["role"] or r["type"] or "message"),
            "text": str(r["text"] or ""),
        }
        try:
            calls = json.loads(r["tool_calls_json"] or "[]")
            if calls:
                item["tool_calls"] = calls
        except Exception as e:
            error_log.swallow("lh_db.load_records", e)
        if r["tool_call_id"]:
            item["tool_call_id"] = str(r["tool_call_id"])
        if r["tool_name"]:
            item["name"] = str(r["tool_name"])
        out.append(item)
    return out


def load_message_dicts(conn: sqlite3.Connection, sid: str) -> list[tuple[int, dict]]:
    out = []
    for r in load_message_rows(conn, sid):
        try:
            data = json.loads(r["data_json"])
        except Exception:
            continue
        out.append((int(r["seq"]), data))
    return out


def import_messages(conn: sqlite3.Connection, sid: str, path: Path,
                    view_builder) -> int:
    """把 JSONL 导入 SQLite；返回导入条数。已有数据库行时不重复导入。"""
    if not path.exists() or count_messages(conn, sid) > 0:
        return 0
    return sync_messages(conn, sid, path, view_builder)


def sync_messages(conn: sqlite3.Connection, sid: str, path: Path,
                  view_builder, *, force: bool = False) -> int:
    """把 JSONL 中 SQLite 缺失的消息补进库（按 seq 对齐，支持部分导入/写库失败后修复）。

    返回补入条数。调用方按文件签名缓存结果，不会每次读取都全量扫描。
    """
    if not path.exists():
        return 0
    try:
        existing = {int(r[0]) for r in conn.execute(
            "SELECT seq FROM messages WHERE session_id=?", (sid,)).fetchall()}
    except Exception:
        return 0
    n = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    seq = int(rec.get("seq", 0) or 0)
                    if seq in existing:
                        continue
                    view = view_builder(rec)
                    if insert_message(conn, sid, rec, view):
                        n += 1
                        existing.add(seq)
                except Exception:
                    continue
        if n:
            commit(conn)
    except Exception as e:
        error_log.swallow("lh_db.sync_messages", e)
    return n


# ---------------- audit ----------------

def count_audit(conn: sqlite3.Connection) -> int:
    try:
        return int(conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0])
    except Exception:
        return 0


def max_audit(conn: sqlite3.Connection) -> tuple[int, str]:
    try:
        r = conn.execute(
            "SELECT seq,hash FROM audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if r:
            return int(r["seq"]), str(r["hash"] or "")
    except Exception as e:
        error_log.swallow("lh_db.max_audit", e)
    return 0, "0" * 64


def insert_audit(conn: sqlite3.Connection, rec: dict) -> bool:
    try:
        conn.execute(
            "INSERT OR REPLACE INTO audit_events"
            "(seq,ts,ts_local,event,session_id,run_id,actor,data_json,"
            "prev_hash,hash,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (int(rec.get("seq", 0)), float(rec.get("ts", 0) or 0),
             str(rec.get("ts_local", "")), str(rec.get("event", "")),
             str(rec.get("session_id", "")), str(rec.get("run_id", "")),
             str(rec.get("actor", "")),
             json.dumps(rec.get("data") or {}, ensure_ascii=False, default=str),
             str(rec.get("prev_hash", "")), str(rec.get("hash", "")),
             json.dumps(rec, ensure_ascii=False, sort_keys=True,
                        default=str)))
        return True
    except Exception:
        return False


def import_audit(conn: sqlite3.Connection, path: Path) -> int:
    if not path.exists() or count_audit(conn) > 0:
        return 0
    n = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    if insert_audit(conn, json.loads(line)):
                        n += 1
                except Exception:
                    continue
        commit(conn)
    except Exception as e:
        error_log.swallow("lh_db.import_audit", e)
    return n


def sync_audit_records(conn: sqlite3.Connection, records: list[dict]) -> int:
    """把给定记录中 SQLite 缺失的 seq 补进 audit_events；不覆盖已有行。"""
    try:
        existing = {int(r["seq"]) for r in conn.execute(
            "SELECT seq FROM audit_events").fetchall()}
    except Exception as e:
        error_log.swallow("lh_db.sync_audit_records", e)
        return 0
    n = 0
    try:
        for rec in records or []:
            try:
                if not isinstance(rec, dict):
                    continue
                seq = int(rec.get("seq", 0) or 0)
                if seq in existing:
                    continue
                if insert_audit(conn, rec):
                    n += 1
                    existing.add(seq)
            except Exception:
                continue
        if n:
            commit(conn)
    except Exception as e:
        error_log.swallow("lh_db.sync_audit_records", e)
    return n


def sync_audit(conn: sqlite3.Connection, path: Path) -> int:
    """把 JSONL 中 SQLite 缺失的 seq 补进 audit_events（JSONL 为主、SQLite 为镜像）。

    只补缺失行，不覆盖已有行：已有行与 JSONL 不一致时由 verify_chain 报告，
    不会在这里被静默修复。返回补入条数。
    """
    if not path.exists():
        return 0
    records: list[dict] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except Exception:
                    continue
    except Exception as e:
        error_log.swallow("lh_db.sync_audit", e)
        return 0
    return sync_audit_records(conn, records)


def _audit_row_rec(r: sqlite3.Row) -> dict | None:
    try:
        raw = r["raw_json"]
    except Exception:
        raw = None
    if raw:
        try:
            rec = json.loads(raw)
            if isinstance(rec, dict):
                return rec
        except Exception as e:
            error_log.swallow("lh_db._audit_row_rec", e)
    rec = {
        "seq": int(r["seq"]), "ts": float(r["ts"] or 0),
        "ts_local": str(r["ts_local"] or ""),
        "event": str(r["event"] or ""),
        "session_id": str(r["session_id"] or ""),
        "run_id": str(r["run_id"] or ""),
        "actor": str(r["actor"] or ""),
        "data": {},
        "prev_hash": str(r["prev_hash"] or ""),
        "hash": str(r["hash"] or ""),
    }
    try:
        rec["data"] = json.loads(r["data_json"] or "{}")
    except Exception as e:
        error_log.swallow("lh_db._audit_row_rec", e)
    return rec


def audit_rows(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    try:
        rows = conn.execute(
            "SELECT * FROM audit_events ORDER BY seq DESC LIMIT ?", (limit,)
        ).fetchall()
        return [x for x in (_audit_row_rec(r) for r in reversed(rows)) if x]
    except Exception:
        return []


def all_audit(conn: sqlite3.Connection) -> list[dict]:
    try:
        rows = conn.execute("SELECT * FROM audit_events ORDER BY seq").fetchall()
        return [x for x in (_audit_row_rec(r) for r in rows) if x]
    except Exception:
        return []


def audit_mirror_columns(conn: sqlite3.Connection) -> list[tuple[int, str, str]]:
    """审计镜像的派生列（供 verify_chain 核对 data_json 与权威 raw_json 一致）。"""
    try:
        rows = conn.execute(
            "SELECT seq, data_json, raw_json FROM audit_events ORDER BY seq"
        ).fetchall()
        return [(int(r["seq"]), r["data_json"] or "", r["raw_json"] or "")
                for r in rows]
    except Exception:
        return []
