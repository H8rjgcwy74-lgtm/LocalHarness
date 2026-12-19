"""session_portability.py — 会话记录导入 / 导出（原生归档包 + 跨平台适配器）。

范围：
  * 原生归档包（.lhsessions.zip / .zip）：manifest.json + sessions/<sid>.jsonl
    （原样保留 LocalHarness 哈希链与工具调用记录）+ 可选 <sid>.summary.json；
    可无损回导。
  * Markdown 只读导出：便于归档/阅读；不支持回导。
  * 跨平台导入适配器（只导入用户本地导出文件，不登录第三方账号、不联网）：
      - DeepSeek 官网导出 ZIP（manifest export_format_version=3，
        chat_session_index.json + chat_sessions/<id>.json，parent_id 消息树）；
      - ChatGPT 导出 conversations.json（mapping 树，取 current_node 路径）；
      - Claude 导出 conversations.json（chat_messages 线性列表）；
      - 通用 JSON / JSONL（role/content 消息或 {"title","messages":[...]}）。
    外部平台内容按尽力映射生成新的本地哈希链（不沿用外部哈希）。

安全：
  * 只由 GUI 调用，不注册为 agent 工具；写入只落在 data/sessions/ 与 messages 表。
  * 压缩包当作不可信输入：白名单条目、路径/重名/大小/解压总量/条目数限制、
    CRC 读取、sha/链校验；不 extractall、不执行历史中的工具调用。
  * 导入永远分配新 sid、不覆盖、不切换活动会话。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, message_to_dict, messages_from_dict

import error_log
from atomic_write import atomic_write, replace_with_retry

BUNDLE_FORMAT = "localharness.sessions"
BUNDLE_VERSION = 1
MAX_FILE_BYTES = 512 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 1024 * 1024 * 1024
MAX_ZIP_ENTRIES = 4096
MAX_SESSIONS_PER_BUNDLE = 1000
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_SUMMARY_BYTES = 4 * 1024 * 1024
MAX_SUMMARY_TEXT_CHARS = 200000
MAX_SUMMARY_SHORT_CHARS = 50000
MAX_TITLE_CHARS = 60
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class PortabilityError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or ""


# ---------------------------------------------------------------- small helpers
def _now_str() -> str:
    return _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _clean_text(value: Any, limit: int = 10000) -> str:
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", str(value or ""))
    s = s.strip()
    if len(s) > limit:
        s = s[:limit] + "…"
    return s


def _clean_title(title: Any, fallback: str) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(title or "")).strip()
    s = s[:MAX_TITLE_CHARS].strip()
    return s or fallback


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            v = float(value)
        except (OverflowError, ValueError, TypeError):
            return None
        if v != v or v < 0:      # NaN / negative
            return None
        return v / 1000.0 if v > 1e12 else v
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", s):
        try:
            v = float(s)
        except (OverflowError, ValueError):
            return None
        return v / 1000.0 if v > 1e12 else v
    try:
        dt = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.datetime.now().astimezone().tzinfo)
        return dt.timestamp()
    except Exception:
        return None


def _fmt_local(ts: float | None) -> str:
    try:
        t = float(ts) if ts is not None else time.time()
        return _dt.datetime.fromtimestamp(t).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return _now_str()


def _safe_entry_name(name: str) -> bool:
    if not name or "\\" in name or name.startswith("/"):
        return False
    parts = name.split("/")
    if any(p in ("..",) for p in parts):
        return False
    if len(name) > 400:
        return False
    return True


def _check_zip_entries(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise PortabilityError("too_many_entries", f"{len(infos)} > {MAX_ZIP_ENTRIES}")
    seen: set[str] = set()
    total = 0
    for zi in infos:
        name = zi.filename
        if not name:
            raise PortabilityError("unreadable_archive", "empty entry name")
        if not _safe_entry_name(name):
            raise PortabilityError("unreadable_archive", f"unsafe entry name: {name[:80]}")
        if name in seen:
            raise PortabilityError("unreadable_archive", f"duplicate entry: {name[:80]}")
        seen.add(name)
        total += max(0, int(zi.file_size or 0))
        if total > MAX_TOTAL_UNCOMPRESSED:
            raise PortabilityError("too_large", "uncompressed size exceeds limit")
    return infos


def _read_zip_entry(zf: zipfile.ZipFile, name: str, limit: int) -> bytes:
    try:
        zi = zf.getinfo(name)
    except KeyError:
        raise PortabilityError("missing_file", name)
    if int(zi.file_size or 0) > limit:
        raise PortabilityError("too_large", f"{name} declares {zi.file_size} bytes")
    try:
        with zf.open(zi, "r") as f:
            data = f.read(limit + 1)
    except PortabilityError:
        raise
    except Exception as e:
        raise PortabilityError("unreadable_archive", f"{name}: {type(e).__name__}")
    if len(data) > limit:
        raise PortabilityError("too_large", f"{name} exceeds {limit} bytes")
    return data


# ---------------------------------------------------------------- message / chain helpers
def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                t = b.get("text")
                if isinstance(t, str):
                    parts.append(t)
                elif b.get("type") in ("image_url", "image", "image_asset_pointer", "video", "input_audio"):
                    parts.append("[media]")
                else:
                    parts.append(str(b)[:300])
            else:
                parts.append(str(b)[:200])
        return "\n".join(p for p in parts if p)
    if content is None:
        return ""
    return str(content)


def _role_label(mtype: str) -> str:
    return {"human": "User", "ai": "Assistant", "tool": "Tool",
            "system": "System"}.get(str(mtype or ""), str(mtype or "Message"))


def _msg_text(msg: Any) -> str:
    return _content_text(getattr(msg, "content", ""))


def verify_jsonl_bytes(raw: bytes) -> tuple[bool, str, list[dict]]:
    """校验一段会话 JSONL 的哈希链与消息结构。返回 (ok, error, records)。"""
    if not raw:
        return True, "", []
    try:
        text = raw.decode("utf-8")
    except Exception as e:
        return False, f"invalid utf-8: {type(e).__name__}", []
    records: list[dict] = []
    prev, seq = "0" * 64, 0
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception as e:
            return False, f"line {lineno}: invalid json ({type(e).__name__})", []
        if not isinstance(rec, dict):
            return False, f"line {lineno}: record is not an object", []
        body = {k: v for k, v in rec.items() if k != "hash"}
        payload = json.dumps(body, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"))
        h = rec.get("hash")
        if hashlib.sha256(payload.encode("utf-8")).hexdigest() != h:
            return False, f"line {lineno}: hash mismatch", []
        try:
            rseq = int(rec.get("seq", -1))
        except Exception:
            return False, f"line {lineno}: invalid seq", []
        if rec.get("prev_hash") != prev or rseq != seq + 1:
            return False, f"line {lineno}: chain mismatch", []
        data = rec.get("data")
        if not isinstance(data, dict):
            return False, f"line {lineno}: missing message data", []
        try:
            messages_from_dict([data])
        except Exception as e:
            return False, f"line {lineno}: invalid message ({type(e).__name__})", []
        records.append(rec)
        prev, seq = str(h), rseq
    return True, "", records


def _build_jsonl(entries: list[tuple[Any, float | None]],
                 default_ts: float | None = None) -> bytes:
    """把外部适配器生成的新消息列表写成 LocalHarness 会话 JSONL（新哈希链）。"""
    lines: list[str] = []
    prev = "0" * 64
    base = default_ts if default_ts is not None else time.time()
    for i, (msg, ts) in enumerate(entries, 1):
        t = float(ts) if ts is not None else base
        rec: dict[str, Any] = {
            "seq": i,
            "ts": round(t, 3),
            "ts_local": _fmt_local(t),
            "type": getattr(msg, "type", "message"),
            "data": message_to_dict(msg),
            "prev_hash": prev,
        }
        payload = json.dumps(rec, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"))
        h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        rec["hash"] = h
        lines.append(json.dumps(rec, ensure_ascii=False))
        prev = h
    return ("\n".join(lines) + "\n").encode("utf-8") if lines else b""


def _make_message(role: str, text: str, ts: float | None) -> Any | None:
    text = str(text or "")
    r = (role or "").lower()
    if r in ("user", "human"):
        kw = {"ts": _fmt_local(ts)} if ts is not None else {}
        return HumanMessage(content=text, additional_kwargs=kw)
    if r in ("assistant", "ai", "bot", "model"):
        return AIMessage(content=text)
    if r in ("tool", "function"):
        return AIMessage(content=("[tool] " + text) if text else "")
    if r in ("system", "developer"):
        return None
    if not text:
        return None
    return HumanMessage(content=text, additional_kwargs={"ts": _fmt_local(ts)} if ts is not None else {})


def _fallback_title(messages: list[Any], label: str) -> str:
    for m in messages:
        if getattr(m, "type", "") == "human":
            t = _msg_text(m).strip().splitlines()[0][:40].strip()
            if t:
                return t
    return f"{label} 会话"


# ---------------------------------------------------------------- native bundle parse
def _parse_native_zip(zf: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> dict:
    names = {zi.filename for zi in infos if not zi.is_dir()}
    manifest_raw = _read_zip_entry(zf, "manifest.json", MAX_MANIFEST_BYTES)
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except Exception as e:
        raise PortabilityError("invalid_json", f"manifest.json: {type(e).__name__}")
    if not isinstance(manifest, dict) or manifest.get("format") != BUNDLE_FORMAT:
        raise PortabilityError("not_session_bundle", "unexpected manifest format")
    ver = manifest.get("version")
    if ver != BUNDLE_VERSION:
        raise PortabilityError("unsupported_bundle_version", f"version={ver!r}")
    rows = manifest.get("sessions")
    if not isinstance(rows, list):
        raise PortabilityError("invalid_json", "manifest.sessions is not a list")
    if len(rows) > MAX_SESSIONS_PER_BUNDLE:
        raise PortabilityError("too_many_entries", f"sessions={len(rows)}")
    if not rows:
        raise PortabilityError("no_conversations", "bundle has no sessions")

    expected: set[str] = {"manifest.json"}
    # 先把清单里声明的文件全部纳入白名单（即使某个会话校验失败，也不把其摘要当未知条目）
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid0 = str(row.get("id") or "")
        if not _SID_RE.match(sid0):
            continue
        if str(row.get("path") or "") == f"sessions/{sid0}.jsonl":
            expected.add(f"sessions/{sid0}.jsonl")
        if str(row.get("summary_path") or "") == f"sessions/{sid0}.summary.json":
            expected.add(f"sessions/{sid0}.summary.json")
    candidates: list[dict] = []
    now = _now_str()
    for row in rows:
        sid = str((row or {}).get("id") or "") if isinstance(row, dict) else ""
        if not _SID_RE.match(sid):
            candidates.append({
                "source": "native", "original_id": sid, "title": f"session {sid or '?'}",
                "message_count": 0, "created_at": now, "updated_at": now,
                "valid": False, "error": "invalid session id in manifest",
                "warnings": [], "lossy": False, "raw_jsonl": b"", "summary": None,
                "fingerprint": "", "source_key": "", "source_format": "localharness.sessions.v1",
            })
            continue
        jname = f"sessions/{sid}.jsonl"
        sname = f"sessions/{sid}.summary.json"
        row_path = str(row.get("path") or jname)
        if row_path != jname or jname not in names:
            candidates.append(_invalid_candidate("native", sid, row, "missing session file"))
            continue
        expected.add(jname)
        raw = _read_zip_entry(zf, jname, MAX_TOTAL_UNCOMPRESSED)
        declared_sha = str(row.get("sha256") or "")
        if not _HEX64_RE.match(declared_sha):
            candidates.append(_invalid_candidate("native", sid, row, "missing/invalid sha256"))
            continue
        if _sha256_hex(raw) != declared_sha.lower():
            candidates.append(_invalid_candidate("native", sid, row, "sha256 mismatch"))
            continue
        ok, err, records = verify_jsonl_bytes(raw)
        if not ok:
            candidates.append(_invalid_candidate("native", sid, row, f"invalid chain: {err}"))
            continue
        # 原生包也不许夹带 system/developer 角色消息：会话历史里只应有
        # human / ai / tool；否则导入后会被当作模型 system prompt 送达（对齐外部适配器策略）。
        bad_roles: list[str] = []
        for rec in records:
            try:
                m = messages_from_dict([rec.get("data")])[0]
                mt = str(getattr(m, "type", "") or "").lower()
            except Exception:
                mt = ""
            if mt in ("system", "developer"):
                bad_roles.append(mt)
                break
        if bad_roles:
            candidates.append(_invalid_candidate(
                "native", sid, row,
                "system/developer messages are not allowed in imported sessions"))
            continue
        warnings: list[str] = []
        if row.get("message_count") is not None and int(row.get("message_count", 0) or 0) != len(records):
            warnings.append("message_count_mismatch")
        summary = None
        s_path = str(row.get("summary_path") or "")
        if s_path:
            if s_path != sname or sname not in names:
                warnings.append("summary_missing")
            else:
                expected.add(sname)
                try:
                    sraw = _read_zip_entry(zf, sname, MAX_SUMMARY_BYTES)
                    sdecl = str(row.get("summary_sha256") or "")
                    if not _HEX64_RE.match(sdecl):
                        # 摘要必须带 sha256 校验；缺失/非法时忽略摘要（不导入未校验内容）
                        warnings.append("summary_sha256_missing")
                    elif _sha256_hex(sraw) != sdecl.lower():
                        warnings.append("summary_sha256_mismatch")
                    else:
                        sdoc = json.loads(sraw.decode("utf-8"))
                        summary = _validate_summary(sdoc, len(records))
                        if summary is None:
                            warnings.append("summary_invalid")
                except Exception:
                    warnings.append("summary_invalid")
        title = _clean_title(row.get("title"), f"会话 {sid[-6:]}")
        created_at = _clean_text(row.get("created_at") or now, 40)
        updated_at = _clean_text(row.get("updated_at") or created_at, 40)
        fp = _sha256_hex(raw)
        candidates.append({
            "source": "native", "original_id": sid, "title": title,
            "message_count": len(records), "created_at": created_at,
            "updated_at": updated_at, "valid": True, "error": "",
            "warnings": warnings, "lossy": False, "raw_jsonl": raw,
            "summary": summary, "fingerprint": fp,
            "source_key": _sha256_hex(f"localharness|{fp}".encode()),
            "source_format": "localharness.sessions.v1",
        })
    # 白名单：不认识的条目（除 Finder 元数据）拒绝
    extras = []
    for n in names:
        if n in expected:
            continue
        if n.startswith("__MACOSX/") or n.endswith("/.DS_Store") or n == ".DS_Store":
            continue
        extras.append(n)
    if extras:
        raise PortabilityError("unreadable_archive",
                               f"unexpected entries: {sorted(extras)[:3]}")
    return {"source": "native", "sessions": candidates, "warnings": []}


def _validate_summary(sdoc: Any, msg_count: int) -> dict | None:
    if not isinstance(sdoc, dict):
        return None
    try:
        upto = int(sdoc.get("upto", 0) or 0)
    except Exception:
        return None
    if upto < 0 or upto > msg_count:
        return None
    text = sdoc.get("text")
    summary = sdoc.get("summary")
    if not isinstance(text, str) or not isinstance(summary, str):
        return None
    if len(text) > MAX_SUMMARY_TEXT_CHARS or len(summary) > MAX_SUMMARY_SHORT_CHARS:
        return None
    return {"text": text, "summary": summary, "upto": upto,
            "updated_at": _clean_text(sdoc.get("updated_at") or "", 40)}


def _invalid_candidate(source: str, original_id: str, row: dict, error: str) -> dict:
    now = _now_str()
    return {
        "source": source, "original_id": str(original_id or ""),
        "title": _clean_title(row.get("title") if isinstance(row, dict) else "",
                              f"会话 {str(original_id or '')[-6:]}"),
        "message_count": 0,
        "created_at": _clean_text(row.get("created_at") if isinstance(row, dict) else "", 40) or now,
        "updated_at": _clean_text(row.get("updated_at") if isinstance(row, dict) else "", 40) or now,
        "valid": False, "error": error, "warnings": [], "lossy": False,
        "raw_jsonl": b"", "summary": None, "fingerprint": "", "source_key": "",
        "source_format": source,
    }


# ---------------------------------------------------------------- DeepSeek export v3
def _deepseek_linearize(session: dict) -> list[dict]:
    msgs = session.get("messages")
    if not isinstance(msgs, list):
        return []
    by_id: dict[int, dict] = {}
    for m in msgs:
        if isinstance(m, dict):
            try:
                mid = int(m.get("id"))
            except Exception:
                continue
            by_id[mid] = m
    cur = session.get("current_message_id")
    try:
        cur = int(cur) if cur is not None else None
    except Exception:
        cur = None
    if cur not in by_id:
        cur = max(by_id) if by_id else None
    chain: list[dict] = []
    seen: set[int] = set()
    while cur is not None and cur in by_id and cur not in seen:
        seen.add(cur)
        m = by_id[cur]
        chain.append(m)
        try:
            nxt = m.get("parent_id")
            cur = int(nxt) if nxt is not None else None
        except Exception:
            cur = None
    chain.reverse()
    return chain


def _deepseek_fragment_text(frags: Any, role: str) -> str:
    if not isinstance(frags, list):
        return ""
    if role == "USER":
        parts: list[str] = []
        for f in frags:
            if not isinstance(f, dict):
                continue
            t = str(f.get("type") or "")
            if t in ("REQUEST", "TIP") and isinstance(f.get("content"), str):
                parts.append(f["content"])
            elif t == "FILE":
                for fe in (f.get("files") or []):
                    if isinstance(fe, dict):
                        name = str(fe.get("file_name") or "file")
                        try:
                            size = int(fe.get("file_size") or 0)
                        except Exception:
                            size = 0
                        parts.append(f"[附件] {name} ({size} bytes)")
        return "\n\n".join(parts)
    think: list[str] = []
    search: list[str] = []
    resp: list[str] = []
    extra: list[str] = []
    for f in frags:
        if not isinstance(f, dict):
            continue
        t = str(f.get("type") or "")
        if t == "THINK" and isinstance(f.get("content"), str):
            think.append(f["content"])
        elif t in ("RESPONSE", "TEMPLATE_RESPONSE") and isinstance(f.get("content"), str):
            resp.append(f["content"])
        elif t == "TOOL_SEARCH":
            qs = f.get("queries") or []
            if qs:
                search.append("查询: " + "; ".join(str(q) for q in qs if q))
            for r in (f.get("results") or []):
                if isinstance(r, dict) and r.get("url"):
                    title = r.get("title") or ""
                    search.append(f"- {title} {r.get('url')}".strip())
        elif t == "TOOL_OPEN":
            if f.get("url"):
                search.append(f"- [打开] {f.get('title') or ''} {f.get('url')}".strip())
        elif t == "READ_LINK":
            for r in (f.get("results") or []):
                if isinstance(r, dict) and r.get("url"):
                    search.append(f"- [读取] {r.get('title') or ''} {r.get('url')}".strip())
        elif t == "TOOL_FIND" and f.get("pattern"):
            extra.append(f"[查找] {f.get('pattern')}")
        elif t == "TIP" and isinstance(f.get("content"), str):
            extra.append(f["content"])
        elif t == "FILE":
            for fe in (f.get("files") or []):
                if isinstance(fe, dict):
                    extra.append(f"[附件] {fe.get('file_name') or 'file'} "
                                 f"({int(fe.get('file_size') or 0)} bytes)")
    sections: list[str] = []
    if think:
        sections.append("[思考]\n" + "\n".join(think))
    if search:
        sections.append("[联网搜索]\n" + "\n".join(search))
    if resp:
        sections.append("\n\n".join(resp))
    if extra:
        sections.append("\n".join(extra))
    return "\n\n".join(sections)


def _parse_deepseek_session(row: dict, raw: bytes, index_updated: Any,
                            base_ts: float) -> dict:
    try:
        session = json.loads(raw.decode("utf-8"))
    except Exception as e:
        return _invalid_candidate("deepseek", str(row.get("id") or ""), row,
                                  f"invalid session json ({type(e).__name__})")
    if not isinstance(session, dict):
        return _invalid_candidate("deepseek", str(row.get("id") or ""), row,
                                  "session json is not an object")
    sid = str(row.get("id") or session.get("id") or "")
    chain = _deepseek_linearize(session)
    entries: list[tuple[Any, float | None]] = []
    last_ts: float | None = None
    for m in chain:
        role = str(m.get("role") or "").upper()
        if role not in ("USER", "ASSISTANT"):
            continue
        text = _deepseek_fragment_text(m.get("fragments"), role)
        if not text.strip():
            continue
        ts = _parse_ts(m.get("inserted_at"))
        if ts is not None:
            last_ts = ts
        msg = _make_message("user" if role == "USER" else "assistant", text, ts)
        if msg is not None:
            entries.append((msg, ts))
    raw_jsonl = _build_jsonl(entries, default_ts=base_ts)
    ok, err, records = verify_jsonl_bytes(raw_jsonl)
    if not ok:
        return _invalid_candidate("deepseek", sid, row, f"generated chain invalid: {err}")
    created_ts = _parse_ts(session.get("inserted_at"))
    updated_ts = _parse_ts(index_updated) or _parse_ts(row.get("updated_at")) or last_ts or base_ts
    title = _clean_title(session.get("title"), "DeepSeek 会话")
    fp = _sha256_hex(raw_jsonl)
    return {
        "source": "deepseek", "original_id": sid, "title": title,
        "message_count": len(records),
        "created_at": _fmt_local(created_ts if created_ts is not None else base_ts),
        "updated_at": _fmt_local(updated_ts),
        "valid": True, "error": "", "warnings": ["lossy_external"] if entries else [],
        "lossy": True, "raw_jsonl": raw_jsonl, "summary": None,
        "fingerprint": fp,
        "source_key": _sha256_hex(f"deepseek|{sid}|{row.get('updated_at') or ''}".encode()),
        "source_format": "deepseek_export_v3",
    }


def _parse_deepseek_zip(zf: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> dict:
    names = {zi.filename for zi in infos if not zi.is_dir()}
    manifest_raw = _read_zip_entry(zf, "manifest.json", MAX_MANIFEST_BYTES)
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except Exception as e:
        raise PortabilityError("invalid_json", f"manifest.json: {type(e).__name__}")
    ver = manifest.get("export_format_version") if isinstance(manifest, dict) else None
    if ver != 3:
        raise PortabilityError("deepseek_unsupported_version",
                               f"export_format_version={ver!r} (need 3)")
    if "chat_session_index.json" not in names:
        raise PortabilityError("deepseek_missing_index", "missing chat_session_index.json")
    idx_raw = _read_zip_entry(zf, "chat_session_index.json", MAX_MANIFEST_BYTES)
    try:
        index = json.loads(idx_raw.decode("utf-8"))
    except Exception as e:
        raise PortabilityError("invalid_json", f"chat_session_index.json: {type(e).__name__}")
    if not isinstance(index, list):
        raise PortabilityError("deepseek_missing_index", "index is not a list")
    rows = [r for r in index if isinstance(r, dict) and r.get("id")]
    if not rows:
        raise PortabilityError("no_conversations", "empty chat_session_index.json")
    warnings: list[str] = []
    # 按更新时间倒序，最多取前 1000 条
    rows.sort(key=lambda r: _parse_ts(r.get("updated_at")) or 0, reverse=True)
    if len(rows) > MAX_SESSIONS_PER_BUNDLE:
        warnings.append(f"truncated_to_{MAX_SESSIONS_PER_BUNDLE}")
        rows = rows[:MAX_SESSIONS_PER_BUNDLE]
    base_ts = time.time()
    candidates: list[dict] = []
    for row in rows:
        sid = str(row.get("id") or "").strip()
        if (not sid or "/" in sid or "\\" in sid or ".." in sid or len(sid) > 200):
            candidates.append(_invalid_candidate("deepseek", sid, row, "unsafe session id"))
            continue
        entry = f"chat_sessions/{sid}.json"
        if entry not in names:
            candidates.append(_invalid_candidate("deepseek", sid, row, f"missing {entry}"))
            continue
        try:
            raw = _read_zip_entry(zf, entry, MAX_TOTAL_UNCOMPRESSED)
            cand = _parse_deepseek_session(row, raw, row.get("updated_at"), base_ts)
        except PortabilityError as e:
            cand = _invalid_candidate("deepseek", sid, row, f"{e.code}: {e.detail}")
        except Exception as e:
            cand = _invalid_candidate("deepseek", sid, row, f"{type(e).__name__}: {str(e)[:120]}")
        cand.setdefault("original_id", sid)
        candidates.append(cand)
    return {"source": "deepseek", "sessions": candidates, "warnings": warnings}


# ---------------------------------------------------------------- ChatGPT / Claude / generic
def _chatgpt_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, dict):
        return _content_text(content)
    parts = content.get("parts")
    if isinstance(parts, list):
        out: list[str] = []
        for p in parts:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict):
                if isinstance(p.get("text"), str):
                    out.append(p["text"])
                elif p.get("content_type") in ("image_asset_pointer",) or "asset_pointer" in p:
                    out.append("[图片]")
                else:
                    out.append("[附件]")
            elif p is not None:
                out.append(str(p))
        return "\n".join(x for x in out if x)
    if isinstance(content.get("text"), str):
        return content["text"]
    if isinstance(content.get("result"), str):
        return content["result"]
    return ""


def _parse_chatgpt_objects(convs: list, source_file_hash: str = "") -> dict:
    candidates: list[dict] = []
    base_now = _now_str()
    for conv in convs[:MAX_SESSIONS_PER_BUNDLE]:
        if not isinstance(conv, dict):
            continue
        mapping = conv.get("mapping")
        if not isinstance(mapping, dict):
            candidates.append(_invalid_candidate("chatgpt", "", conv if isinstance(conv, dict) else {},
                                                  "missing mapping"))
            continue
        cur = conv.get("current_node")
        if cur not in mapping:
            leaves = [nid for nid, node in mapping.items()
                      if isinstance(node, dict) and not node.get("children")]
            cur = leaves[-1] if leaves else (next(iter(mapping)) if mapping else None)
        chain: list[dict] = []
        seen: set[str] = set()
        while cur is not None and cur in mapping and cur not in seen:
            seen.add(cur)
            node = mapping.get(cur)
            if not isinstance(node, dict):
                break
            chain.append(node)
            cur = node.get("parent")
        chain.reverse()
        entries: list[tuple[Any, float | None]] = []
        last_ts: float | None = None
        for node in chain:
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            author = msg.get("author") if isinstance(msg.get("author"), dict) else {}
            role = str(author.get("role") or "").lower()
            text = _chatgpt_content_text(msg.get("content"))
            if not text.strip():
                continue
            ts = _parse_ts(msg.get("create_time"))
            if ts is not None:
                last_ts = ts
            m = _make_message(role, text, ts)
            if m is not None:
                entries.append((m, ts))
        base_ts = _parse_ts(conv.get("update_time")) or _parse_ts(conv.get("create_time")) or last_ts or time.time()
        raw_jsonl = _build_jsonl(entries, default_ts=base_ts)
        ok, err, records = verify_jsonl_bytes(raw_jsonl)
        cid = str(conv.get("conversation_id") or conv.get("id") or "")
        if not ok:
            candidates.append(_invalid_candidate("chatgpt", cid, conv, f"generated chain invalid: {err}"))
            continue
        created_ts = _parse_ts(conv.get("create_time")) or base_ts
        updated_ts = _parse_ts(conv.get("update_time")) or last_ts or base_ts
        title = _clean_title(conv.get("title"), _fallback_title([m for m, _ in entries], "ChatGPT"))
        fp = _sha256_hex(raw_jsonl)
        ckey_src = json.dumps(conv, ensure_ascii=False, sort_keys=True, default=str)
        candidates.append({
            "source": "chatgpt", "original_id": cid, "title": title,
            "message_count": len(records),
            "created_at": _fmt_local(created_ts), "updated_at": _fmt_local(updated_ts),
            "valid": True, "error": "",
            "warnings": ["lossy_external"] if entries else [], "lossy": True,
            "raw_jsonl": raw_jsonl, "summary": None, "fingerprint": fp,
            "source_key": _sha256_hex(f"chatgpt|{cid}|{ckey_src[:4000]}".encode()),
            "source_format": "chatgpt_export",
        })
    if not candidates:
        raise PortabilityError("no_conversations", "no conversations found")
    return {"source": "chatgpt", "sessions": candidates, "warnings": []}


def _claude_text(msg: dict) -> str:
    text = msg.get("text")
    if isinstance(text, str) and text.strip():
        return text
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return _content_text(content)
    return ""


def _parse_claude_objects(convs: list) -> dict:
    candidates: list[dict] = []
    for conv in convs[:MAX_SESSIONS_PER_BUNDLE]:
        if not isinstance(conv, dict):
            continue
        msgs = conv.get("chat_messages")
        if msgs is None:
            msgs = conv.get("messages")
        if not isinstance(msgs, list):
            candidates.append(_invalid_candidate("claude", str(conv.get("uuid") or ""),
                                                  conv, "missing chat_messages"))
            continue
        entries: list[tuple[Any, float | None]] = []
        last_ts: float | None = None
        for m in msgs:
            if not isinstance(m, dict):
                continue
            sender = str(m.get("sender") or m.get("role") or "").lower()
            role = "user" if sender in ("human", "user") else (
                "assistant" if sender in ("assistant", "ai") else sender)
            text = _claude_text(m)
            atts = m.get("attachments") or m.get("files") or []
            names = [str(a.get("file_name") or a.get("name") or "file")
                     for a in atts if isinstance(a, dict)]
            if names:
                text = (text + "\n\n" if text else "") + "\n".join(f"[附件] {n}" for n in names)
            if not text.strip():
                continue
            ts = _parse_ts(m.get("created_at") or m.get("create_time"))
            if ts is not None:
                last_ts = ts
            msg = _make_message(role, text, ts)
            if msg is not None:
                entries.append((msg, ts))
        base_ts = _parse_ts(conv.get("updated_at")) or _parse_ts(conv.get("created_at")) or last_ts or time.time()
        raw_jsonl = _build_jsonl(entries, default_ts=base_ts)
        ok, err, records = verify_jsonl_bytes(raw_jsonl)
        cid = str(conv.get("uuid") or conv.get("id") or "")
        if not ok:
            candidates.append(_invalid_candidate("claude", cid, conv, f"generated chain invalid: {err}"))
            continue
        created_ts = _parse_ts(conv.get("created_at")) or base_ts
        updated_ts = _parse_ts(conv.get("updated_at")) or last_ts or base_ts
        title = _clean_title(conv.get("name") or conv.get("title"),
                             _fallback_title([m for m, _ in entries], "Claude"))
        fp = _sha256_hex(raw_jsonl)
        ckey_src = json.dumps(conv, ensure_ascii=False, sort_keys=True, default=str)
        candidates.append({
            "source": "claude", "original_id": cid, "title": title,
            "message_count": len(records),
            "created_at": _fmt_local(created_ts), "updated_at": _fmt_local(updated_ts),
            "valid": True, "error": "",
            "warnings": ["lossy_external"] if entries else [], "lossy": True,
            "raw_jsonl": raw_jsonl, "summary": None, "fingerprint": fp,
            "source_key": _sha256_hex(f"claude|{cid}|{ckey_src[:4000]}".encode()),
            "source_format": "claude_export",
        })
    if not candidates:
        raise PortabilityError("no_conversations", "no conversations found")
    return {"source": "claude", "sessions": candidates, "warnings": []}


def _generic_content(msg: dict) -> str:
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, (list, dict)):
        return _content_text(c)
    if isinstance(msg.get("text"), str):
        return msg["text"]
    return ""


def _generic_session_from_messages(msgs: list, title_hint: Any = "",
                                   created_hint: Any = None,
                                   updated_hint: Any = None,
                                   original_id: str = "") -> dict:
    entries: list[tuple[Any, float | None]] = []
    last_ts: float | None = None
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or m.get("sender") or m.get("type") or "").lower()
        text = _generic_content(m)
        if not text.strip():
            continue
        ts = _parse_ts(m.get("ts") or m.get("timestamp") or m.get("create_time")
                       or m.get("created_at") or m.get("time"))
        if ts is not None:
            last_ts = ts
        msg = _make_message(role, text, ts)
        if msg is not None:
            entries.append((msg, ts))
    base_ts = (_parse_ts(updated_hint) or _parse_ts(created_hint) or last_ts or time.time())
    raw_jsonl = _build_jsonl(entries, default_ts=base_ts)
    ok, err, records = verify_jsonl_bytes(raw_jsonl)
    if not ok:
        return {"source": "generic", "original_id": original_id, "title": "generic",
                "message_count": 0, "created_at": _fmt_local(base_ts),
                "updated_at": _fmt_local(base_ts), "valid": False,
                "error": f"generated chain invalid: {err}", "warnings": [],
                "lossy": True, "raw_jsonl": b"", "summary": None,
                "fingerprint": "", "source_key": "", "source_format": "generic"}
    title = _clean_title(title_hint, _fallback_title([m for m, _ in entries], "通用"))
    fp = _sha256_hex(raw_jsonl)
    created_ts = _parse_ts(created_hint) or base_ts
    updated_ts = _parse_ts(updated_hint) or last_ts or base_ts
    return {
        "source": "generic", "original_id": original_id, "title": title,
        "message_count": len(records),
        "created_at": _fmt_local(created_ts), "updated_at": _fmt_local(updated_ts),
        "valid": True, "error": "",
        "warnings": ["lossy_external"] if entries else [], "lossy": True,
        "raw_jsonl": raw_jsonl, "summary": None, "fingerprint": fp,
        "source_key": _sha256_hex(f"generic|{original_id}|{fp}".encode()),
        "source_format": "generic_json",
    }


def _generic_from_obj(obj: Any) -> dict:
    sessions: list[dict] = []
    if isinstance(obj, list):
        if not obj:
            raise PortabilityError("no_conversations", "empty list")
        if all(isinstance(x, dict) and ("role" in x or "sender" in x) for x in obj):
            sessions.append(_generic_session_from_messages(obj, "", None, None, "json"))
        else:
            for i, item in enumerate(obj[:MAX_SESSIONS_PER_BUNDLE]):
                if isinstance(item, dict) and isinstance(item.get("messages"), list):
                    sessions.append(_generic_session_from_messages(
                        item["messages"], item.get("title") or item.get("name"),
                        item.get("created_at") or item.get("create_time"),
                        item.get("updated_at") or item.get("update_time"),
                        str(item.get("id") or item.get("uuid") or f"item-{i}")))
                elif isinstance(item, dict) and ("role" in item or "sender" in item):
                    sessions.append(_generic_session_from_messages([item], "", None, None, "json"))
    elif isinstance(obj, dict):
        if isinstance(obj.get("messages"), list):
            sessions.append(_generic_session_from_messages(
                obj["messages"], obj.get("title") or obj.get("name"),
                obj.get("created_at") or obj.get("create_time"),
                obj.get("updated_at") or obj.get("update_time"),
                str(obj.get("id") or obj.get("uuid") or "json")))
        elif isinstance(obj.get("conversations"), list):
            return _generic_from_obj(obj["conversations"])
        elif isinstance(obj.get("sessions"), list):
            return _generic_from_obj(obj["sessions"])
        elif "role" in obj or "sender" in obj:
            sessions.append(_generic_session_from_messages([obj], "", None, None, "json"))
    if not sessions:
        raise PortabilityError("unsupported_format", "no recognizable messages")
    return {"source": "generic", "sessions": sessions, "warnings": []}


def _detect_json_objects(obj: Any) -> dict:
    # ChatGPT conversations.json
    if isinstance(obj, dict) and isinstance(obj.get("mapping"), dict):
        return _parse_chatgpt_objects([obj])
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        if any(isinstance(x.get("mapping"), dict) for x in obj[:20]):
            convs = [x for x in obj if isinstance(x, dict) and isinstance(x.get("mapping"), dict)]
            if convs:
                return _parse_chatgpt_objects(convs)
        if any(isinstance(x.get("chat_messages"), list) for x in obj[:20]):
            convs = [x for x in obj if isinstance(x, dict) and isinstance(x.get("chat_messages"), list)]
            if convs:
                return _parse_claude_objects(convs)
    return _generic_from_obj(obj)


def _parse_json_bytes(raw: bytes, fname: str = "") -> dict:
    try:
        text = raw.decode("utf-8-sig")
    except Exception as e:
        raise PortabilityError("invalid_json", f"not utf-8: {type(e).__name__}")
    try:
        obj = json.loads(text)
    except Exception:
        # 尝试按 JSONL 解析（通用）
        msgs = []
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                m = json.loads(line)
            except Exception:
                raise PortabilityError("invalid_json", f"line {lineno}")
            if isinstance(m, dict):
                msgs.append(m)
        if not msgs:
            raise PortabilityError("invalid_json", "empty")
        return {"source": "generic",
                "sessions": [_generic_session_from_messages(msgs, "", None, None, "jsonl")],
                "warnings": []}
    return _detect_json_objects(obj)


# ---------------------------------------------------------------- preview
def preview_file(path: Path, store: Any = None) -> dict:
    """解析并校验待导入文件；不写任何会话数据。返回预览结构。"""
    path = Path(path)
    base = {"ok": False, "error": "", "detail": "", "file": str(path),
            "file_name": path.name, "file_sha256": "", "source": "",
            "sessions": [], "warnings": []}
    try:
        if not path.is_file():
            raise PortabilityError("missing_file", "file not found")
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise PortabilityError("too_large", f"{size} bytes > {MAX_FILE_BYTES}")
        if size == 0:
            raise PortabilityError("empty_file", "empty file")
        base["file_sha256"] = _file_sha256(path)
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path, "r") as zf:
                infos = _check_zip_entries(zf)
                names = {zi.filename for zi in infos if not zi.is_dir()}
                if "manifest.json" in names:
                    mraw = _read_zip_entry(zf, "manifest.json", MAX_MANIFEST_BYTES)
                    try:
                        manifest = json.loads(mraw.decode("utf-8"))
                    except Exception as e:
                        raise PortabilityError("invalid_json", f"manifest.json: {type(e).__name__}")
                    if isinstance(manifest, dict) and manifest.get("format") == BUNDLE_FORMAT:
                        res = _parse_native_zip(zf, infos)
                    elif isinstance(manifest, dict) and "export_format_version" in manifest:
                        res = _parse_deepseek_zip(zf, infos)
                    else:
                        raise PortabilityError("unrecognized_archive", "unknown manifest")
                elif "conversations.json" in names:
                    raw = _read_zip_entry(zf, "conversations.json", MAX_TOTAL_UNCOMPRESSED)
                    res = _parse_json_bytes(raw, "conversations.json")
                else:
                    raise PortabilityError("unrecognized_archive", "no manifest.json / conversations.json")
        else:
            raw = path.read_bytes()
            res = _parse_json_bytes(raw, path.name)
        base["ok"] = True
        base["source"] = res.get("source", "")
        base["sessions"] = res.get("sessions", [])
        base["warnings"] = res.get("warnings", [])
        if not base["sessions"]:
            raise PortabilityError("no_conversations", "no sessions found")
        if store is not None:
            mark_duplicates(store, base)
        return base
    except PortabilityError as e:
        base["error"] = e.code
        base["detail"] = e.detail
        return base
    except Exception as e:
        base["error"] = "parse_failed"
        base["detail"] = f"{type(e).__name__}: {str(e)[:160]}"
        return base


def mark_duplicates(store: Any, result: dict) -> None:
    """标记与现有会话或同批重复的候选（不改动现有会话）。"""
    existing_hashes: set[str] = set()
    existing_source: set[str] = set()
    try:
        metas = store.list_sessions()
    except Exception:
        metas = []
    for meta in metas:
        sid = str(meta.get("id") or "")
        p = store.dir / f"{sid}.jsonl" if sid else None
        if p is not None and p.exists():
            try:
                existing_hashes.add(_sha256_hex(p.read_bytes()))
            except OSError as e:
                error_log.swallow("session_portability.mark_duplicates", e)
        if meta.get("content_sha256"):
            existing_hashes.add(str(meta["content_sha256"]))
        if meta.get("source_key"):
            existing_source.add(str(meta["source_key"]))
    seen_hashes: set[str] = set()
    seen_source: set[str] = set()
    for c in result.get("sessions") or []:
        dup = False
        fp = str(c.get("fingerprint") or "")
        sk = str(c.get("source_key") or "")
        if fp and (fp in existing_hashes or fp in seen_hashes):
            dup = True
        if sk and (sk in existing_source or sk in seen_source):
            dup = True
        c["duplicate"] = bool(dup and c.get("valid", False))
        if fp:
            seen_hashes.add(fp)
        if sk:
            seen_source.add(sk)


# ---------------------------------------------------------------- export
def _snapshot_for_export(store: Any, sids: list[str]) -> tuple[list[dict], list[dict]]:
    snapshots: list[dict] = []
    skipped: list[dict] = []
    metas = {str(m.get("id")): m for m in store.list_sessions()}
    for sid in sids:
        meta = metas.get(str(sid))
        if meta is None:
            skipped.append({"id": sid, "title": "", "reason": "not_found"})
            continue
        try:
            with store._lock:
                path = store.dir / f"{sid}.jsonl"
                raw = path.read_bytes() if path.exists() else b""
                sp = store.summary_path(sid)
                sraw = sp.read_bytes() if sp.exists() else b""
        except Exception as e:
            skipped.append({"id": sid, "title": meta.get("title", ""),
                            "reason": f"{type(e).__name__}: {str(e)[:100]}"})
            continue
        ok, err, records = verify_jsonl_bytes(raw)
        if not ok:
            skipped.append({"id": sid, "title": meta.get("title", ""), "reason": err})
            continue
        summary_raw = None
        if sraw:
            try:
                sdoc = json.loads(sraw.decode("utf-8"))
                if _validate_summary(sdoc, len(records)) is not None:
                    summary_raw = sraw
            except Exception:
                summary_raw = None
        snapshots.append({
            "id": str(sid), "title": _clean_title(meta.get("title"), f"会话 {sid[-6:]}"),
            "created_at": _clean_text(meta.get("created_at"), 40) or _now_str(),
            "updated_at": _clean_text(meta.get("updated_at"), 40) or _now_str(),
            "message_count": len(records), "raw": raw, "summary_raw": summary_raw,
            "summary_doc": json.loads(summary_raw.decode("utf-8")) if summary_raw else None,
        })
    return snapshots, skipped


def _manifest_for_export(snapshots: list[dict], app_version: str = "") -> dict:
    rows = []
    for s in snapshots:
        row = {
            "id": s["id"], "title": s["title"],
            "created_at": s["created_at"], "updated_at": s["updated_at"],
            "message_count": s["message_count"],
            "path": f"sessions/{s['id']}.jsonl",
            "sha256": _sha256_hex(s["raw"]),
            "chain_ok": True,
        }
        if s["summary_raw"]:
            row["summary_path"] = f"sessions/{s['id']}.summary.json"
            row["summary_sha256"] = _sha256_hex(s["summary_raw"])
        rows.append(row)
    return {
        "format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
        "exported_at": _now_str(), "app": "LocalHarness",
        "app_version": str(app_version or ""), "sessions": rows,
    }


def write_bundle_file(store: Any, sids: list[str], dest: Path,
                      app_version: str = "") -> dict:
    """导出原生归档包到 dest（临时文件 + 原子替换）。返回结果与审计。"""
    dest = Path(dest)
    res: dict[str, Any] = {"ok": False, "sessions": 0, "messages": 0, "bytes": 0,
                           "sha256": "", "skipped": [], "error": ""}
    tmp = None
    try:
        snapshots, skipped = _snapshot_for_export(store, sids)
        res["skipped"] = skipped
        if not snapshots:
            raise PortabilityError("no_sessions", "no valid sessions to export")
        if not dest.parent.exists():
            raise PortabilityError("export_failed", f"destination directory missing: {dest.parent}")
        manifest = _manifest_for_export(snapshots, app_version)
        tmp = dest.parent / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for s in snapshots:
                zf.writestr(f"sessions/{s['id']}.jsonl", s["raw"])
                if s["summary_raw"]:
                    zf.writestr(f"sessions/{s['id']}.summary.json", s["summary_raw"])
        replace_with_retry(tmp, dest)
        tmp = None
        sha = _file_sha256(dest)
        total_bytes = dest.stat().st_size
        res.update({"ok": True, "sessions": len(snapshots),
                    "messages": sum(s["message_count"] for s in snapshots),
                    "bytes": total_bytes, "sha256": sha})
        try:
            store._log("session.export", "", {
                "format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
                "sessions": res["sessions"], "messages": res["messages"],
                "bytes": res["bytes"], "sha256": res["sha256"], "ok": True})
        except Exception as e:
            error_log.swallow("session_portability.write_bundle_file.audit", e)
        return res
    except Exception as e:
        code = e.code if isinstance(e, PortabilityError) else "export_failed"
        res["error"] = code
        res["detail"] = e.detail if isinstance(e, PortabilityError) else f"{type(e).__name__}: {str(e)[:160]}"
        try:
            store._log("session.export", "", {
                "format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
                "sessions": res["sessions"], "messages": res["messages"],
                "bytes": res["bytes"], "ok": False, "error": code})
        except Exception as e2:
            error_log.swallow("session_portability.write_bundle_file.audit", e2)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as e2:
                error_log.swallow("session_portability.write_bundle_file.cleanup", e2)
        return res


def render_markdown_session(meta: dict, records: list[dict]) -> str:
    lines: list[str] = []
    lines.append(f"## {meta.get('title') or 'Session'}")
    lines.append("")
    lines.append(f"- ID: `{meta.get('id', '')}`")
    lines.append(f"- Created: {meta.get('created_at', '')}")
    lines.append(f"- Updated: {meta.get('updated_at', '')}")
    lines.append(f"- Messages: {len(records)}")
    lines.append("")
    for rec in records:
        try:
            msg = messages_from_dict([rec.get("data")])[0]
        except Exception:
            msg = None
        role = _role_label(getattr(msg, "type", rec.get("type", "")) if msg is not None else rec.get("type", ""))
        ts = rec.get("ts_local") or _fmt_local(rec.get("ts"))
        lines.append(f"### {rec.get('seq', '?')}. {role} · {ts}")
        lines.append("")
        if msg is not None:
            text = _msg_text(msg)
            if text.strip():
                lines.append(text.rstrip())
                lines.append("")
            for tc in (getattr(msg, "tool_calls", None) or []):
                if isinstance(tc, dict):
                    name = tc.get("name") or (tc.get("function") or {}).get("name") or "tool"
                    args = tc.get("args")
                    if args is None:
                        args = (tc.get("function") or {}).get("arguments")
                    try:
                        args_s = json.dumps(args, ensure_ascii=False, default=str)
                    except Exception:
                        args_s = str(args)
                    lines.append(f"- Tool call: `{name}` `{args_s[:2000]}`")
            if getattr(msg, "tool_calls", None):
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_markdown(store: Any, sids: list[str]) -> tuple[str, dict]:
    snapshots, skipped = _snapshot_for_export(store, sids)
    parts: list[str] = [
        "# Local Harness — session export\n",
        "> 只读导出，不支持重新导入（read-only export, not importable）。"
        "对话可能包含敏感信息，请妥善保管。\n",
    ]
    total_msgs = 0
    rendered = 0
    for s in snapshots:
        ok, err, records = verify_jsonl_bytes(s["raw"])
        if not ok:
            skipped.append({"id": s["id"], "title": s["title"], "reason": err})
            continue
        meta = {"id": s["id"], "title": s["title"],
                "created_at": s["created_at"], "updated_at": s["updated_at"]}
        parts.append(render_markdown_session(meta, records))
        rendered += 1
        total_msgs += len(records)
    text = "\n---\n\n".join(parts) + "\n"
    return text, {"sessions": rendered, "messages": total_msgs, "skipped": skipped}


def write_markdown_file(store: Any, sids: list[str], dest: Path) -> dict:
    dest = Path(dest)
    res: dict[str, Any] = {"ok": False, "sessions": 0, "messages": 0,
                           "bytes": 0, "skipped": [], "error": ""}
    try:
        text, info = render_markdown(store, sids)
        res["skipped"] = info["skipped"]
        if not info["sessions"]:
            raise PortabilityError("no_sessions", "no valid sessions to export")
        atomic_write(dest, text, unique=True)
        res.update({"ok": True, "sessions": info["sessions"],
                    "messages": info["messages"],
                    "bytes": dest.stat().st_size})
        try:
            store._log("session.export", "", {
                "format": "markdown", "sessions": res["sessions"],
                "messages": res["messages"], "bytes": res["bytes"], "ok": True})
        except Exception as e:
            error_log.swallow("session_portability.write_markdown_file.audit", e)
        return res
    except Exception as e:
        code = e.code if isinstance(e, PortabilityError) else "export_failed"
        res["error"] = code
        res["detail"] = e.detail if isinstance(e, PortabilityError) else f"{type(e).__name__}: {str(e)[:160]}"
        try:
            store._log("session.export", "", {
                "format": "markdown", "sessions": 0, "messages": 0,
                "bytes": 0, "ok": False, "error": code})
        except Exception as e2:
            error_log.swallow("session_portability.write_markdown_file.audit", e2)
        return res


# ---------------------------------------------------------------- import execution
def import_candidates(store: Any, result: dict, indices: list[int]) -> dict:
    """把预览结果中选中的候选项写入当前 store（新建会话）。"""
    imported: list[dict] = []
    failed: list[dict] = []
    sessions = result.get("sessions") or []
    for idx in indices:
        if not isinstance(idx, int) or idx < 0 or idx >= len(sessions):
            failed.append({"index": idx, "title": "", "error": "invalid index"})
            continue
        c = sessions[idx]
        if not c.get("valid"):
            failed.append({"index": idx, "title": c.get("title", ""),
                           "error": c.get("error") or "invalid session"})
            continue
        extra = {
            "imported_from": str(c.get("source") or "native"),
            "source_format": str(c.get("source_format") or c.get("source") or ""),
            "source_id": str(c.get("original_id") or "")[:200],
            "source_updated_at": str(c.get("updated_at") or "")[:40],
            "content_sha256": str(c.get("fingerprint") or "")[:64],
            "source_key": str(c.get("source_key") or "")[:64],
        }
        try:
            meta = store.import_session_candidate(
                raw_jsonl=c.get("raw_jsonl") or b"",
                title=c.get("title") or "导入会话",
                created_at=c.get("created_at") or _now_str(),
                updated_at=c.get("updated_at") or _now_str(),
                summary=c.get("summary"),
                extra_meta=extra)
            imported.append(meta)
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:140]}"
            failed.append({"index": idx, "title": c.get("title", ""), "error": msg})
            try:
                store._log("session.import.skip", "", {
                    "reason": "write_failed", "error": msg[:160],
                    "sha256": str(c.get("fingerprint") or "")[:64]})
            except Exception as e2:
                error_log.swallow("session_portability.import_candidates.audit", e2)
    return {"ok": not failed, "imported": imported, "failed": failed}


def export_default_name(kind: str = "zip") -> str:
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    if kind == "md":
        return f"LocalHarness-sessions-{stamp}.md"
    return f"LocalHarness-sessions-{stamp}.lhsessions.zip"
