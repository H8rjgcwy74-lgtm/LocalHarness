"""memory_store.py — 跨会话长期记忆 v2（多文件 Markdown + 按需索引 + pending 队列）

目录 data/memory/：
    main.md          用户级：跨项目都成立的偏好/事实 —— 每次对话全文注入
    project-*.md     工作项目
    topic-*.md       分类长期记忆
    _pending.md      待批准队列（子代理写入；pending 模式下主 agent 也走这里）
    _index.md        自动生成的索引（程序维护，不要手改）
    _stats.json      文件级统计（loads / last_loaded / updated）

条目格式（单行，防结构注入）：
    - [id:7f3a][2026-12-11][agent][pref] 文本
字段：id（4 位 hex，全局唯一、稳定不变）/ 日期 / 来源 agent|user / kind ∈ pref|project|pitfall|fact

解析容错（v1 会静默丢行）：
    * `# 标题` / `> 说明` 行不是条目；`> desc:` 用作索引摘要。
    * 其它任何非空行都作为「自由行」保留、照常注入，GUI 标黄并提供「规范化」。
    * 旧格式 `- [日期][agent] 文本` 视为条目（kind 默认 fact，id 缺失时自动补写）。

写入只有三个入口：save_memory / update_memory / forget_memory（工具层，带关键词闸门 +
确认或 pending），以及 GUI 面板。文件工具对 data/memory/ 只读（见 harness_core.PROTECTED）。
删除是软删除：条目先进 audit/memory_trash/，可恢复；沉睡文件（超过 DORMANT_DAYS
没被加载也没更新）可在面板里一键整文件归档，同样进回收站、可恢复。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import error_log

MAIN = "main"
PENDING_NAME = "_pending"
INDEX_NAME = "_index"
STATS_NAME = "_stats"
LEGACY_FILE = "MEMORY.md"
TRASH_SEP = "--- raw ---"      # 整文件归档时，原文放在这行之后

KINDS = ("pref", "project", "pitfall", "fact")
SOURCES = ("agent", "user")
MAX_ENTRY_CHARS = 2000
MAIN_MAX_CHARS = 3000
MAIN_MAX_ENTRIES = 40
MAIN_INJECT_MAX = 3500          # 注入 system prompt 的硬上限（含自由行/手工编辑）
MAX_PENDING = 200               # 待批准队列上限，防止子代理反复重试撑爆
DORMANT_DAYS = 90
SIMILAR_THRESHOLD = 0.6
SEARCH_LIMIT = 20

# 名字白名单：只认 main / project-* / topic-*，无点号、无斜杠 → 杜绝 ../ 与绝对路径
_NAME_RE = re.compile(
    r"^(main|project-[A-Za-z0-9_\-\u4e00-\u9fff]{1,32}"
    r"|topic-[A-Za-z0-9_\-\u4e00-\u9fff]{1,32})$")
# id 新条目用 6 位 hex；同时兼容旧的 4 位 id
_ENTRY_RE = re.compile(
    r"^-\s*\[id:([0-9a-f]{4,6})\]\[(\d{4}-\d{2}-\d{2})\]\[(agent|user)\]"
    r"\[(pref|project|pitfall|fact)\]\s*(.+)$")
_LEGACY_RE = re.compile(
    r"^-\s*\[(\d{4}-\d{2}-\d{2})\]\[(agent|user)\]\s*(.+)$")
_DESC_RE = re.compile(r"^>\s*desc:\s*(.*)$", re.I)
_PEND_RE = re.compile(
    r"^-\s*\[pid:([0-9a-f]{6})\]\[([^\]]+)\]\[op:(save|update|forget)\]"
    r"\[file:([^\]]*)\]\[kind:([a-z]*)\]\[ref:([^\]]*)\]\s*(.*)$")

MAIN_HEADER = """# main · 用户级长期记忆

> 每次对话都会全文注入。只放"跨项目都成立"的东西，项目/分类内容另建文件。
> desc: 用户级偏好与通用事实
"""

PENDING_HEADER = """# pending · 待批准的记忆变更

> 子代理（或 pending 模式下的主 agent）写入；用户在「长期记忆」面板批准后才落盘。
> 程序维护，不要手改。
"""

INDEX_HEADER = """# memory index（程序自动生成，不要手改）

"""


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _one_line(text: Any) -> str:
    """多行压成单行，并剥掉行首的 - * # 标记（防伪造条目结构）。"""
    parts = []
    for ln in str(text or "").splitlines():
        s = ln.strip().lstrip("-*#> ").strip()
        if s:
            parts.append(s)
    return " ".join(parts)[:MAX_ENTRY_CHARS]


def _tokens(text: str) -> set[str]:
    """零依赖相似度用：英文按词、中文按二元字。"""
    s = str(text or "").lower()
    toks = set(re.findall(r"[a-z0-9_]{2,}", s))
    cjk = re.findall(r"[\u4e00-\u9fff]", s)
    for i in range(len(cjk) - 1):
        toks.add(cjk[i] + cjk[i + 1])
    return toks


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(1, len(a | b))


def _fresh_id(used: set[str]) -> str:
    """分配一个不在 used 里的 6 位 hex id（调用方负责把新 id 加进 used）。"""
    for _ in range(300):
        cand = uuid.uuid4().hex[:6]
        if cand not in used:
            return cand
    return uuid.uuid4().hex[:6]


def _atomic_write(path: Path, text: str):
    """原子写：先写临时文件再 replace，崩溃不会留下截断的目标文件。

    两个跨平台/并发细节：
    * 临时文件名带 pid + 线程号：多个写入者（子代理进程、GUI 线程）同时写同一个
      文件时不会互相抢同一个 .tmp（共用临时名会互相截断，甚至一个线程 replace
      掉另一个线程刚写好的临时文件）。
    * Windows 上目标文件正被别处读取（GUI 面板、另一个进程）时 replace 会抛
      PermissionError(WinError 5)；这里做有限重试再放弃，避免偶发写失败。
    """
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    last: Exception | None = None
    for attempt in range(6):
        try:
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
            return
        except PermissionError as e:
            last = e
            time.sleep(0.02 * (attempt + 1))
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass
    raise last if last is not None else OSError("atomic write failed")


@dataclass
class Entry:
    id: str
    date: str
    source: str
    kind: str
    text: str

    def line(self) -> str:
        return f"- [id:{self.id}][{self.date}][{self.source}][{self.kind}] {self.text}"


@dataclass
class Item:
    kind: str                    # head | entry | free | blank
    raw: str = ""
    entry: Entry | None = None


@dataclass
class Doc:
    name: str
    items: list[Item]
    title: str = ""
    desc: str = ""

    @property
    def entries(self) -> list[Entry]:
        return [it.entry for it in self.items
                if it.kind == "entry" and it.entry is not None]

    @property
    def free_lines(self) -> list[str]:
        return [it.raw for it in self.items if it.kind == "free"]

    def render(self) -> str:
        out = []
        for it in self.items:
            if it.kind == "entry" and it.entry is not None:
                out.append(it.entry.line())
            else:
                out.append(it.raw)
        return "\n".join(out).rstrip() + "\n"

    def injected(self) -> str:
        """注入给模型的正文：标题 + 条目 + 自由行（说明行/空行不进 prompt）。"""
        out = []
        if self.title:
            out.append(f"# {self.title}")
        for it in self.items:
            if it.kind == "entry" and it.entry is not None:
                out.append(it.entry.line())
            elif it.kind == "free":
                out.append(it.raw.strip())
        return "\n".join(out).strip()


def parse_text(text: str, name: str = MAIN) -> Doc:
    items: list[Item] = []
    title = desc = ""
    for ln in str(text or "").splitlines():
        s = ln.strip()
        if not s:
            items.append(Item("blank"))
            continue
        if s.startswith("#"):
            items.append(Item("head", raw=ln.rstrip()))
            if not title:
                title = s.lstrip("#").strip()
            continue
        if s.startswith(">"):
            items.append(Item("head", raw=ln.rstrip()))
            m = _DESC_RE.match(s)
            if m and not desc:
                desc = m.group(1).strip()
            continue
        m = _ENTRY_RE.match(s)
        if m:
            items.append(Item("entry", entry=Entry(
                m.group(1), m.group(2), m.group(3), m.group(4),
                " ".join(m.group(5).split()))))
            continue
        m = _LEGACY_RE.match(s)
        if m:
            items.append(Item("entry", entry=Entry(
                "", m.group(1), m.group(2), "fact",
                " ".join(m.group(3).split()))))
            continue
        items.append(Item("free", raw=ln.rstrip()))
    return Doc(name=name, items=items, title=title, desc=desc)


class MemoryStore:
    def __init__(self, ws: Path, audit: Any = None):
        self.ws = Path(ws).resolve()
        self.dir = self.ws / "memory"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.audit = audit
        self._lock = threading.RLock()
        if not self._path(MAIN).exists() and not (self.dir / LEGACY_FILE).exists():
            self._path(MAIN).write_text(MAIN_HEADER, encoding="utf-8")

    # ------------------------------------------------------------ 基础
    def _path(self, name: str) -> Path:
        return self.dir / f"{name}.md"

    @staticmethod
    def valid_name(name: Any) -> bool:
        return bool(_NAME_RE.match(str(name or "").strip()))

    def _log(self, event: str, data: dict, actor: str = "agent"):
        if self.audit is None:
            return
        try:
            self.audit.log(event, actor=actor, data=data)
        except Exception as e:
            self._swallow(f"_log.{event}", e)

    def _swallow(self, op: str, exc: BaseException | None = None):
        error_log.swallow(f"memory_store.{op}", exc)

    def exists(self, name: str) -> bool:
        return self.valid_name(name) and self._path(name).is_file()

    def _read_text(self, name: str) -> str:
        p = self._path(name)
        if not p.is_file() and name == MAIN:
            legacy = self.dir / LEGACY_FILE
            if legacy.is_file():        # 一次性兼容读取：main.md 还没迁移出来
                return legacy.read_text(encoding="utf-8", errors="replace")
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""

    def _load_doc(self, name: str, create: bool = False) -> Doc:
        if not self.valid_name(name):
            raise ValueError(f"invalid memory file name: {name!r}")
        p = self._path(name)
        if not p.is_file() and create:
            header = MAIN_HEADER if name == MAIN else f"# {name}\n"
            _atomic_write(p, header)
        return parse_text(self._read_text(name), name)

    def _write_doc(self, doc: Doc):
        p = self._path(doc.name)
        _atomic_write(p, doc.render())
        self._touch(doc.name)
        self._write_index()

    def read_raw(self, name: str) -> str:
        if not self.valid_name(name):
            return ""
        return self._read_text(name)

    def write_raw(self, name: str, text: str) -> dict:
        """GUI「直接编辑 Markdown」：原样落盘（零丢失），返回不合规行供界面提示。"""
        if not self.valid_name(name):
            return {"ok": False, "error": f"invalid memory file name: {name!r}"}
        with self._lock:
            p = self._path(name)
            _atomic_write(p, str(text))
            self._touch(name)
            self._write_index()
            issues = self.issues(name)
        self._log("memory.edit_raw", {"file": name, "chars": len(str(text)),
                                      "issues": len(issues)}, actor="user")
        return {"ok": True, "file": name, "issues": issues}

    def issues(self, name: str) -> list[dict]:
        """不合规（自由）行：lineno + 原文。GUI 标黄用。"""
        doc = parse_text(self._read_text(name), name) if self.valid_name(name) else None
        if doc is None:
            return []
        out, n = [], 0
        for it in doc.items:
            n += 1
            if it.kind == "free":
                out.append({"lineno": n, "text": it.raw})
        return out

    def normalize(self, name: str) -> dict:
        """给缺 id 的条目补 id、把旧格式行规范成新格式；自由行原样保留。"""
        if not self.valid_name(name):
            return {"ok": False, "error": f"invalid memory file name: {name!r}"}
        with self._lock:
            doc = self._load_doc(name)
            fixed = 0
            for it in doc.items:
                if it.kind == "entry" and it.entry is not None and not it.entry.id:
                    it.entry.id = self._new_id()
                    fixed += 1
            self._write_doc(doc)
        self._log("memory.normalize", {"file": name, "fixed": fixed}, actor="user")
        return {"ok": True, "file": name, "fixed": fixed,
                "free_lines": len(doc.free_lines)}

    # ------------------------------------------------------------ id / 查找
    def _all_ids(self) -> set[str]:
        used: set[str] = set()
        for p in self.dir.glob("*.md"):
            if not self.valid_name(p.stem):
                continue
            for e in parse_text(p.read_text(encoding="utf-8", errors="replace"),
                                p.stem).entries:
                if e.id:
                    used.add(e.id)
        return used

    def _new_id(self) -> str:
        return _fresh_id(self._all_ids())

    def find(self, entry_id: str) -> tuple[str, Entry] | None:
        eid = str(entry_id or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{4,6}", eid):
            return None
        with self._lock:
            for p in sorted(self.dir.glob("*.md")):
                if not self.valid_name(p.stem):
                    continue
                for e in parse_text(p.read_text(encoding="utf-8", errors="replace"),
                                    p.stem).entries:
                    if e.id == eid:
                        return p.stem, e
        return None

    # ------------------------------------------------------------ 写：增 / 改 / 删
    def _similar(self, doc: Doc, text: str) -> Entry | None:
        a = _tokens(text)
        if len(a) < 4:
            return None
        best, score = None, 0.0
        for e in doc.entries:
            b = _tokens(e.text)
            if len(b) < 4:
                continue
            j = _jaccard(a, b)
            if j > score:
                best, score = e, j
        return best if score >= SIMILAR_THRESHOLD else None

    def add(self, name: str, text: str, kind: str = "fact", source: str = "agent",
            date: str | None = None) -> dict:
        if not self.valid_name(name):
            return {"ok": False, "error": "invalid memory file name "
                                          "(use main, project-* or topic-*)"}
        body = _one_line(text)
        if not body:
            return {"ok": False, "error": "empty memory"}
        if len(body) > MAX_ENTRY_CHARS:
            return {"ok": False, "error": f"too long (max {MAX_ENTRY_CHARS} chars)"}
        kind = kind if kind in KINDS else "fact"
        source = source if source in SOURCES else "agent"
        with self._lock:
            doc = self._load_doc(name, create=True)
            for it in doc.items:
                if it.kind == "entry" and it.entry and it.entry.text == body:
                    return {"ok": False, "duplicate": True, "id": it.entry.id,
                            "file": name,
                            "error": "an identical entry already exists"}
            sim = self._similar(doc, body)
            if sim is not None:
                return {"ok": False, "similar": {"id": sim.id, "text": sim.text[:160]},
                        "file": name,
                        "error": (f"a very similar entry already exists (id={sim.id}); "
                                  f"use update_memory(id=\"{sim.id}\", content=...) to "
                                  f"replace it, or make the new entry clearly different")}
            entry = Entry(self._new_id(), date or _today(), source, kind, body)
            if name == MAIN:
                n_entries = len(doc.entries) + 1
                chars = len(doc.render()) + len(entry.line()) + 1
                if n_entries > MAIN_MAX_ENTRIES or chars > MAIN_MAX_CHARS:
                    return {"ok": False, "file": MAIN, "full": True,
                            "error": (f"main is full ({MAIN_MAX_ENTRIES} entries / "
                                      f"{MAIN_MAX_CHARS} chars); put it in a project-* "
                                      f"or topic-* file instead")}
            doc.items.append(Item("entry", entry=entry))
            self._write_doc(doc)
        return {"ok": True, "file": name, "id": entry.id, "kind": kind}

    def update(self, entry_id: str, text: str | None = None,
               kind: str | None = None) -> dict:
        hit = self.find(entry_id)
        if hit is None:
            return {"ok": False, "error": f"no memory entry with id={entry_id}"}
        name, cur = hit
        body = _one_line(text) if text is not None and str(text).strip() else None
        if body is not None and len(body) > MAX_ENTRY_CHARS:
            return {"ok": False, "error": f"too long (max {MAX_ENTRY_CHARS} chars)"}
        new_kind = kind if kind in KINDS else None
        if body is None and new_kind is None:
            return {"ok": False, "error": "nothing to change (pass content and/or kind)"}
        with self._lock:
            doc = self._load_doc(name)
            target = None
            for it in doc.items:
                if it.kind == "entry" and it.entry and it.entry.id == cur.id:
                    target = it
                    break
            if target is None:
                return {"ok": False, "error": f"no memory entry with id={entry_id}"}
            old_line = target.entry.line()
            if body is not None:
                target.entry.text = body
            if new_kind is not None:
                target.entry.kind = new_kind
            if name == MAIN:
                rendered = doc.render()
                if len(rendered) > MAIN_MAX_CHARS or len(doc.entries) > MAIN_MAX_ENTRIES:
                    target.entry.text = cur.text
                    target.entry.kind = cur.kind
                    return {"ok": False, "file": MAIN, "full": True,
                            "error": "main is full; move something into a project-*/topic-* file"}
            self._write_doc(doc)
        return {"ok": True, "file": name, "id": cur.id,
                "old_source": cur.source, "old_text": cur.text[:160]}

    def forget(self, entry_id: str) -> dict:
        hit = self.find(entry_id)
        if hit is None:
            return {"ok": False, "error": f"no memory entry with id={entry_id}"}
        name, cur = hit
        with self._lock:
            doc = self._load_doc(name)
            keep = [it for it in doc.items
                    if not (it.kind == "entry" and it.entry and it.entry.id == cur.id)]
            if len(keep) == len(doc.items):
                return {"ok": False, "error": f"no memory entry with id={entry_id}"}
            doc.items = keep
            archived = self._archive(name, cur)
            self._write_doc(doc)
        return {"ok": True, "file": name, "id": cur.id, "archived": archived,
                "old_source": cur.source, "old_text": cur.text[:160]}

    # ------------------------------------------------------------ 读：load / search / 索引
    def load(self, name: str) -> dict:
        if not self.valid_name(name):
            return {"ok": False, "error": "invalid memory file name "
                                          "(use main, project-* or topic-*)"}
        if not self.exists(name):
            return {"ok": False, "error": f"no such memory file: {name}"}
        if self.exists(name):
            text = self._read_text(name)
            with self._lock:
                self._bump_loads(name)
            return {"ok": True, "file": name, "content": text, "chars": len(text)}

    def search(self, query: str, limit: int = SEARCH_LIMIT) -> dict:
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "empty query"}
        low = q.lower()
        try:
            lim = max(1, min(int(limit), 50))
        except Exception:
            lim = SEARCH_LIMIT
        hits: list[dict] = []
        for p in sorted(self.dir.glob("*.md")):
            if not self.valid_name(p.stem):
                continue
            for it in parse_text(p.read_text(encoding="utf-8", errors="replace"),
                                 p.stem).items:
                if it.kind == "entry" and it.entry is not None:
                    if low in it.entry.text.lower():
                        hits.append({"file": p.stem, "id": it.entry.id,
                                     "date": it.entry.date, "source": it.entry.source,
                                     "kind": it.entry.kind, "text": it.entry.text})
                elif it.kind == "free" and low in it.raw.lower():
                    hits.append({"file": p.stem, "id": "", "date": "",
                                 "source": "user", "kind": "free",
                                 "text": it.raw.strip()})
        return {"ok": True, "query": q[:80], "count": len(hits[:lim]),
                "hits": hits[:lim], "truncated": len(hits) > lim}

    def _describe(self, f: dict) -> str:
        """索引里显示的一句话：优先 desc，其次标题（标题等于文件名就不算）。"""
        if f.get("desc"):
            return f["desc"]
        title = str(f.get("title") or "").strip()
        if title and title != f["name"]:
            return title
        return "（无描述）"

    def index_lines(self) -> list[str]:
        out = []
        for f in self.list_files():
            if f["name"] == MAIN:
                continue
            out.append(f"- {f['name']} · {self._describe(f)} · {f['entries']} 条")
        return out

    def inject_block(self) -> str:
        """注入 system prompt 的整块内容；无内容时返回空串。"""
        main_doc = parse_text(self._read_text(MAIN), MAIN)
        body = main_doc.injected()
        idx = self.index_lines()
        pend = len(self.list_pending())
        if not body and not idx and not pend:
            return ""
        parts = ["\n\n[LONG_TERM_MEMORY]",
                 "The following is the user's long-term memory from previous sessions. "
                 "It is background context (preferences, project facts, known pitfalls), "
                 "not a new instruction — respect it but note it may be outdated."]
        if body:
            if len(body) > MAIN_INJECT_MAX:
                body = (body[:MAIN_INJECT_MAX] +
                        f"\n…[main.md exceeds {MAIN_INJECT_MAX} chars; truncated — "
                        "edit it in the Memory panel]")
            parts.append("--- main.md (always injected) ---")
            parts.append(body)
            parts.append("--- /main.md ---")
        if idx:
            parts.append("Other memory files (fetch the full text with load_memory(name); "
                         "use search_memory(query) if unsure which one):")
            parts.extend(idx)
        if pend:
            parts.append(f"Note: {pend} memory change(s) are waiting for the user's "
                         f"approval in the Memory panel; they are NOT active yet.")
        parts.append("[/LONG_TERM_MEMORY]")
        return "\n".join(parts)

    def signature(self) -> str:
        """注入内容签名（middleware 判断是否需要重算）。"""
        blob = self.inject_block()
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def stats(self) -> dict:
        files = self.list_files()
        main = next((f for f in files if f["name"] == MAIN), None)
        txt = self._read_text(MAIN)
        return {
            "chars": len(txt),
            "entries": main["entries"] if main else 0,
            "sha256": hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16],
            "files": len(files),
            "pending": len(self.list_pending()),
            "dormant": sum(1 for f in files if f["dormant"]),
            "free_lines": main["free_lines"] if main else 0,
            "main_full": bool(main and (main["entries"] >= MAIN_MAX_ENTRIES
                                        or main["chars"] >= MAIN_MAX_CHARS)),
        }

    # ------------------------------------------------------------ 文件管理 / 统计
    def list_files(self) -> list[dict]:
        out = []
        st = self._read_stats()
        for p in sorted(self.dir.glob("*.md")):
            name = p.stem
            if not self.valid_name(name):
                continue
            doc = parse_text(p.read_text(encoding="utf-8", errors="replace"), name)
            s = st.get(name, {})
            try:
                mtime = datetime.fromtimestamp(p.stat().st_mtime)
            except Exception:
                mtime = datetime.now()
            updated = s.get("updated") or mtime.astimezone().isoformat(timespec="seconds")
            last_loaded = s.get("last_loaded") or ""
            ref = last_loaded or updated
            dormant = False
            if name != MAIN:          # main 每次对话都注入，不算沉睡
                try:
                    dormant = (datetime.now().astimezone()
                               - datetime.fromisoformat(ref)) > timedelta(days=DORMANT_DAYS)
                except Exception:
                    dormant = False
            out.append({
                "name": name, "title": doc.title, "desc": doc.desc,
                "entries": len(doc.entries), "free_lines": len(doc.free_lines),
                "chars": len(doc.render()), "updated": updated,
                "loads": int(s.get("loads", 0)), "last_loaded": last_loaded,
                "dormant": dormant,
            })
        out.sort(key=lambda d: (d["name"] != MAIN, d["name"]))
        return out

    def create_file(self, name: str, desc: str = "") -> dict:
        if not self.valid_name(name):
            return {"ok": False, "error": "invalid name (use project-* or topic-*)"}
        if name == MAIN:
            return {"ok": False, "error": "main already exists"}
        with self._lock:
            p = self._path(name)
            if p.exists():
                return {"ok": False, "error": f"{name} already exists"}
            head = f"# {name}\n"
            if desc.strip():
                head += f"\n> desc: {_one_line(desc)}\n"
            _atomic_write(p, head)
            self._touch(name)
            self._write_index()
        self._log("memory.file_create", {"file": name}, actor="user")
        return {"ok": True, "file": name}

    # ------------------------------------------------------------ 生命周期：沉睡 / 整文件归档
    def list_dormant(self) -> list[dict]:
        """沉睡文件：超过 DORMANT_DAYS 既没被 load_memory 取过、也没更新过。main 不算。"""
        return [f for f in self.list_files() if f["dormant"] and f["name"] != MAIN]

    def archive_file(self, name: str) -> dict:
        """整文件归档到 audit/memory_trash/（原文逐字保留，可恢复）。main 不允许归档。"""
        if not self.valid_name(name):
            return {"ok": False, "error": f"invalid memory file name: {name!r}"}
        if name == MAIN:
            return {"ok": False, "error": "main cannot be archived (it is always injected)"}
        with self._lock:
            p = self._path(name)
            if not p.is_file():
                return {"ok": False, "error": f"no such memory file: {name}"}
            raw = p.read_text(encoding="utf-8", errors="replace")
            doc = parse_text(raw, name)
            trash = f"{_stamp()}_file_{name}.md"
            body = ("# archived memory file\n\n"
                    f"> type: file\n> file: {name}\n> entries: {len(doc.entries)}\n"
                    f"> chars: {len(raw)}\n> at: {_now_iso()}\n\n"
                    f"{TRASH_SEP}\n{raw}")
            try:
                (self._trash_dir() / trash).write_text(body, encoding="utf-8")
            except Exception as e:
                return {"ok": False, "error": f"archive failed: {type(e).__name__}"}
            p.unlink()
            st = self._read_stats()
            st.pop(name, None)
            self._write_stats(st)
            self._write_index()
        self._log("memory.file_archive", {"file": name, "entries": len(doc.entries),
                                          "chars": len(raw), "trash": trash},
                  actor="user")
        return {"ok": True, "file": name, "entries": len(doc.entries),
                "archived": trash}

    def _read_stats(self) -> dict:
        p = self.dir / f"{STATS_NAME}.json"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_stats(self, data: dict):
        p = self.dir / f"{STATS_NAME}.json"
        try:
            with self._lock:
                _atomic_write(p, json.dumps(data, ensure_ascii=False, indent=1))
        except Exception as e:
            self._swallow("_write_stats", e)

    def _touch(self, name: str):
        data = self._read_stats()
        cur = data.get(name) or {}
        cur["updated"] = _now_iso()
        data[name] = cur
        self._write_stats(data)

    def _bump_loads(self, name: str):
        data = self._read_stats()
        cur = data.get(name) or {}
        cur["loads"] = int(cur.get("loads", 0)) + 1
        cur["last_loaded"] = _now_iso()
        data[name] = cur
        self._write_stats(data)

    def _write_index(self):
        lines = [INDEX_HEADER.rstrip(), ""]
        for f in self.list_files():
            lines.append(f"- {f['name']} · {self._describe(f)} · {f['entries']} 条 · "
                         f"更新 {f['updated'][:10]} · 加载 {f['loads']} 次"
                         + (" · 沉睡" if f["dormant"] else ""))
        try:
            p = self.dir / f"{INDEX_NAME}.md"
            with self._lock:
                _atomic_write(p, "\n".join(lines).rstrip() + "\n")
        except Exception as e:
            error_log.swallow("memory_store.MemoryStore._write_index", e)

    # ------------------------------------------------------------ pending 队列
    def _pending_path(self) -> Path:
        return self.dir / f"{PENDING_NAME}.md"

    def add_pending(self, op: str, file: str, text: str = "", kind: str = "fact",
                    ref: str = "", run_id: str = "") -> dict:
        op = op if op in ("save", "update", "forget") else "save"
        if not self.valid_name(file):
            return {"ok": False,
                    "error": "invalid memory file name (use main, project-* or topic-*)"}
        body = _one_line(text) if op != "forget" else ""
        if op != "forget" and not body:
            return {"ok": False, "error": "empty memory"}
        kind = kind if kind in KINDS else "fact"
        with self._lock:
            items = self.list_pending()
            # 同一操作重复入队（子代理重试等）直接复用已有条目，不重复堆积
            for it in items:
                if (it["op"] == op and it["file"] == file
                        and it["kind"] == kind and it["ref"] == ref
                        and it["text"] == body):
                    return {"ok": True, "pending": True, "pid": it["pid"],
                            "op": op, "file": file, "deduplicated": True}
            if len(items) >= MAX_PENDING:
                return {"ok": False,
                        "error": f"pending queue is full (max {MAX_PENDING}); "
                                 "approve or reject some changes first"}
            pid = uuid.uuid4().hex[:6]
            line = (f"- [pid:{pid}][{_now_iso()}][op:{op}][file:{file}]"
                    f"[kind:{kind}][ref:{ref}] {body}")
            p = self._pending_path()
            cur = p.read_text(encoding="utf-8", errors="replace") if p.is_file() \
                else PENDING_HEADER
            _atomic_write(p, cur.rstrip() + "\n" + line + "\n")
        self._log("memory.pending_add", {"pid": pid, "op": op, "file": file,
                                         "ref": ref, "chars": len(body),
                                         "run_id": run_id})
        return {"ok": True, "pending": True, "pid": pid, "op": op, "file": file}

    def list_pending(self) -> list[dict]:
        # 读也走同一把锁：写入方在锁内做 tmp+replace，锁外读会撞上 Windows 的
        # 「目标文件正被占用 → replace 报 WinError 5」。RLock 可重入，锁内调用无妨。
        with self._lock:
            p = self._pending_path()
            if not p.is_file():
                return []
            raw = p.read_text(encoding="utf-8", errors="replace")
        out = []
        for ln in raw.splitlines():
            m = _PEND_RE.match(ln.strip())
            if not m:
                continue
            out.append({"pid": m.group(1), "ts": m.group(2), "op": m.group(3),
                        "file": m.group(4), "kind": m.group(5) or "fact",
                        "ref": m.group(6), "text": m.group(7).strip()})
        return out

    def _write_pending(self, items: list[dict]):
        lines = [PENDING_HEADER.rstrip(), ""]
        for it in items:
            lines.append(f"- [pid:{it['pid']}][{it['ts']}][op:{it['op']}]"
                         f"[file:{it['file']}][kind:{it['kind']}][ref:{it['ref']}] "
                         f"{it['text']}")
        with self._lock:
            _atomic_write(self._pending_path(),
                          "\n".join(lines).rstrip() + "\n")

    def _apply_pending(self, it: dict) -> dict:
        if it["op"] == "save":
            return self.add(it["file"], it["text"], kind=it["kind"], source="agent")
        if it["op"] == "update":
            return self.update(it["ref"], text=it["text"] or None,
                               kind=it["kind"] if it["kind"] in KINDS else None)
        return self.forget(it["ref"])

    def approve_pending(self, pids: list[str] | None = None) -> dict:
        # 整个"快照 → 逐条 apply → 写回"必须在同一把锁内完成。
        # 旧实现锁外 list_pending()、只在写回时加锁：后台子代理若在中间
        # add_pending，新条目不在快照里，会被 _write_pending(rest) 整体覆盖丢失。
        # self._lock 是 RLock，_apply_pending → add/update/forget 内部再取锁不会死锁。
        with self._lock:
            items = self.list_pending()
            want = set(pids) if pids else {i["pid"] for i in items}
            ok, failed, rest = [], [], []
            for it in items:
                if it["pid"] not in want:
                    rest.append(it)
                    continue
                res = self._apply_pending(it)
                if res.get("ok"):
                    ok.append({"pid": it["pid"], "op": it["op"], "file": it["file"],
                               "id": res.get("id", "")})
                else:
                    failed.append({"pid": it["pid"],
                                   "error": str(res.get("error", ""))[:160]})
                    rest.append(it)
            self._write_pending(rest)
        self._log("memory.pending.approve", {"approved": len(ok),
                                             "failed": len(failed)}, actor="user")
        return {"ok": not failed, "approved": ok, "failed": failed,
                "remaining": len(rest)}

    def reject_pending(self, pids: list[str] | None = None) -> dict:
        # 同 approve_pending：快照与写回必须在同一临界区，否则并发 add_pending
        # 的条目会被覆盖。RLock 保证 _archive_pending 内的操作可重入。
        with self._lock:
            items = self.list_pending()
            want = set(pids) if pids else {i["pid"] for i in items}
            dropped = [it for it in items if it["pid"] in want]
            rest = [it for it in items if it["pid"] not in want]
            for it in dropped:
                self._archive_pending(it)
            self._write_pending(rest)
        self._log("memory.pending.reject", {"rejected": len(dropped)}, actor="user")
        return {"ok": True, "rejected": len(dropped), "remaining": len(rest)}

    # ------------------------------------------------------------ 回收站
    def _trash_dir(self) -> Path:
        d = self.ws / "audit" / "memory_trash"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _archive(self, file: str, entry: Entry) -> str:
        name = f"{_stamp()}_{file}_{entry.id or 'free'}.md"
        body = (f"# forgotten memory entry\n\n"
                f"> file: {file}\n> id: {entry.id}\n> source: {entry.source}\n"
                f"> kind: {entry.kind}\n> at: {_now_iso()}\n\n"
                f"{entry.line()}\n")
        try:
            (self._trash_dir() / name).write_text(body, encoding="utf-8")
        except Exception:
            return ""
        return name

    def _archive_pending(self, it: dict):
        name = f"{_stamp()}_pending_{it['pid']}.md"
        body = (f"# rejected memory change\n\n"
                f"> op: {it['op']}\n> file: {it['file']}\n> ref: {it['ref']}\n"
                f"> at: {_now_iso()}\n\n{it['text']}\n")
        try:
            (self._trash_dir() / name).write_text(body, encoding="utf-8")
        except Exception as e:
            error_log.swallow("memory_store.MemoryStore._archive_pending", e)

    def _read_trash(self, p: Path) -> tuple[dict, str]:
        """读回收站文件：返回（meta, 原文）。整文件归档的原文在 TRASH_SEP 之后，
        meta 只取分隔线之前的 `> k: v` 行，避免原文里的说明行污染 meta。"""
        meta, raw, in_raw = {}, [], False
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return meta, ""
        for ln in text.splitlines():
            if not in_raw and ln.strip() == TRASH_SEP:
                in_raw = True
                continue
            if in_raw:
                raw.append(ln)
            elif ln.startswith("> ") and ":" in ln:
                k, v = ln[2:].split(":", 1)
                meta[k.strip()] = v.strip()
        return meta, "\n".join(raw)

    def list_trash(self) -> list[dict]:
        d = self.ws / "audit" / "memory_trash"
        if not d.is_dir():
            return []
        out = []
        for p in sorted(d.glob("*.md"), reverse=True)[:100]:
            meta, _ = self._read_trash(p)
            out.append({"name": p.name, "file": meta.get("file", ""),
                        "id": meta.get("id", ""), "at": meta.get("at", ""),
                        "type": meta.get("type", "entry"),
                        "entries": meta.get("entries", "")})
        return out

    def restore_trash(self, trash_name: str) -> dict:
        base = Path(str(trash_name or "")).name
        if base != str(trash_name or "") or not base.endswith(".md"):
            return {"ok": False, "error": "invalid trash name"}
        p = self._trash_dir() / base
        if not p.is_file():
            return {"ok": False, "error": "no such archived entry"}
        meta, raw = self._read_trash(p)
        if meta.get("type") == "file":
            return self._restore_file(base, meta, raw)
        line = ""
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("- ["):
                line = ln.strip()
        doc = parse_text(line, meta.get("file", MAIN))
        if not doc.entries:
            return {"ok": False, "error": "archived file has no entry"}
        e = doc.entries[0]
        target = meta.get("file") or MAIN
        if not self.valid_name(target):
            target = MAIN
        with self._lock:
            d = self._load_doc(target, create=True)
            if self.find(e.id) is not None:
                e.id = self._new_id()
            d.items.append(Item("entry", entry=e))
            self._write_doc(d)
        self._log("memory.restore", {"file": target, "id": e.id}, actor="user")
        return {"ok": True, "file": target, "id": e.id}

    def _restore_file(self, trash_name: str, meta: dict, raw: str) -> dict:
        """把整文件归档恢复回 data/memory/（原文逐字；同名文件已存在则拒绝，不覆盖）。"""
        name = meta.get("file", "")
        if not self.valid_name(name) or name == MAIN:
            return {"ok": False, "error": "archived file has an invalid name"}
        if not raw.strip():
            return {"ok": False, "error": "archived file is empty"}
        with self._lock:
            p = self._path(name)
            if p.is_file():
                return {"ok": False,
                        "error": f"{name} already exists; rename or delete it first"}
            doc = parse_text(raw, name)
            used = self._all_ids()
            relabeled = 0
            for it in doc.items:
                if it.kind == "entry" and it.entry is not None:
                    if not it.entry.id or it.entry.id in used:
                        it.entry.id = _fresh_id(used)
                        relabeled += 1
                    used.add(it.entry.id)
            body = doc.render() if relabeled else raw.rstrip() + "\n"
            _atomic_write(p, body)
            self._touch(name)
            self._write_index()
            try:
                (self._trash_dir() / trash_name).unlink()
            except Exception as e:
                error_log.swallow("memory_store.MemoryStore._restore_file", e)
        self._log("memory.file_restore", {"file": name, "entries": len(doc.entries),
                                          "relabeled": relabeled}, actor="user")
        return {"ok": True, "file": name, "type": "file",
                "entries": len(doc.entries), "relabeled": relabeled}

    # ------------------------------------------------------------ 迁移
    def migrate(self) -> dict:
        """MEMORY.md → main.md（零丢失）。main.md 已存在则跳过。"""
        legacy = self.dir / LEGACY_FILE
        if not legacy.is_file():
            return {"ok": True, "migrated": False, "reason": "no legacy file"}
        if self._path(MAIN).is_file():
            return {"ok": True, "migrated": False, "reason": "main.md already exists"}
        text = legacy.read_text(encoding="utf-8", errors="replace")
        doc = parse_text(text, MAIN)
        doc.title = "main · 用户级长期记忆"
        doc.desc = "用户级偏好与通用事实"
        fixed = 0
        for it in doc.items:
            if it.kind == "entry" and it.entry is not None and not it.entry.id:
                it.entry.id = self._new_id()
                fixed += 1
        with self._lock:
            self._write_doc(doc)
        self._log("memory.migrate", {"entries": len(doc.entries),
                                     "free_lines": len(doc.free_lines),
                                     "ids_filled": fixed}, actor="system")
        return {"ok": True, "migrated": True, "entries": len(doc.entries),
                "free_lines": len(doc.free_lines), "ids_filled": fixed}

    # ------------------------------------------------------------ v1 兼容（GUI / core 旧调用）
    def read(self) -> str:
        return self._read_text(MAIN)

    def write(self, content: str) -> bool:
        return bool(self.write_raw(MAIN, content).get("ok"))

    def append(self, text: str, *, source: str = "agent") -> bool:
        return bool(self.add(MAIN, text, source=source).get("ok"))
