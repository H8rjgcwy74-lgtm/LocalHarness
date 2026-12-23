"""
audit_log.py — 本地 harness 的统一审计日志（append-only + 哈希链）

解决之前四个缺口：
  1. GUI 工具日志只在内存，关窗即失  -> 每次工具调用/结果落盘 events.jsonl
  2. calls.jsonl 只记云调用          -> 云事件同时进 events.jsonl（带 session_id）
  3. log.warning 走 stderr，双击 GUI 看不到 -> 捕获到 warnings.log + events.jsonl
  4. 对话历史不落盘                  -> 由 session_store 负责，事件里记哈希

设计：
  * data/audit/events.jsonl：全局事件流（主记录），每条含 seq / ts / session_id /
    event / data / prev_hash / hash（+ HMAC 签名 hmac）。
  * SQLite audit_events 为镜像：写入时先落 JSONL 再插 SQLite；启动时按 JSONL 补齐
    缺失行，verify_chain 同时核对两份记录与链，不一致会报告而不是静默偏向 SQLite。
  * 外部锚定：最新 seq/hash 写到 data/ 之外的 audit_integrity.state_dir()，
    带 HMAC 签名；verify_chain 用它发现尾部截断与回滚旧日志。
  * 完整性口径：可检测单条修改、中间删除、seq/prev 连续性问题、双写不一致；
    尾部截断依靠外部锚点；HMAC 密钥在系统钥匙串（macOS）或 0600 状态文件，
    无密钥不能重算带签名的链。同用户同时控制 data/、状态目录与密钥/钥匙串时
    仍可重算整条链，这是本机完整性自检的剩余边界。
  * data/audit/warnings.log：人类可读的 warning 文本（带时间戳）。
  * 敏感字段（query / content / spec / answer ...）只记长度 + SHA256，不记正文。
  * JSONL 写入加锁 + flush + fsync；单进程内同一 workspace 复用同一个 AuditLogger。
"""

from __future__ import annotations

import json
import os
import time
import logging
import hashlib
import threading
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None
from collections import deque
from pathlib import Path
from typing import Any, Callable

import lh_db
import error_log
import audit_integrity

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


def _read_jsonl_records(path: Path) -> tuple[list[dict], str]:
    """读取 JSONL 事件；返回 (records, error)。损坏行会作为 error 返回。"""
    records: list[dict] = []
    if not Path(path).exists():
        return records, ""
    try:
        with Path(path).open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception as e:
                    return records, f"jsonl line {lineno}: invalid json ({type(e).__name__})"
                if not isinstance(rec, dict):
                    return records, f"jsonl line {lineno}: invalid record"
                records.append(rec)
    except Exception as e:
        return records, f"jsonl read failed: {type(e).__name__}: {str(e)[:120]}"
    return records, ""


def _verify_records(records: list[dict], source: str, key: bytes = b"",
                    hmac_from: int | None = None) -> tuple[bool, str]:
    """校验一串审计记录自身的哈希链 / HMAC / seq 连续性。"""
    prev, seq, count = "0" * 64, 0, 0
    for idx, rec in enumerate(records, 1):
        if not isinstance(rec, dict):
            return False, f"{source} record {idx}: invalid record"
        try:
            rseq = int(rec.get("seq", -1))
        except Exception:
            rseq = -1
        got_hash = str(rec.get("hash") or "")
        expect_hash = audit_integrity.record_hash(rec)
        if got_hash != expect_hash:
            return False, f"{source} seq {rec.get('seq')}: hash mismatch"
        if str(rec.get("prev_hash") or "") != prev:
            return False, f"{source} seq {rec.get('seq')}: prev_hash mismatch"
        if rseq != seq + 1:
            return False, f"{source} seq {rec.get('seq')}: seq mismatch"
        got_hmac = str(rec.get("hmac") or "")
        if got_hmac:
            if not key:
                return False, f"{source} seq {rseq}: hmac key unavailable"
            if not audit_integrity.verify_hmac(rec, key):
                return False, f"{source} seq {rseq}: hmac mismatch"
        elif hmac_from is not None and rseq >= int(hmac_from):
            return False, f"{source} seq {rseq}: missing hmac"
        prev, seq, count = got_hash, rseq, count + 1
    return True, ""


def _normalize_backfill(info: Any) -> dict:
    """规范化“旧版补签”标记；结构无效/计数非正一律视为无标记。"""
    if not isinstance(info, dict):
        return {}
    try:
        count = int(info.get("count", 0) or 0)
        first = int(info.get("seq_first", 0) or 0)
        last = int(info.get("seq_last", 0) or 0)
    except Exception:
        return {}
    if count <= 0:
        return {}
    out: dict[str, Any] = {"count": count, "seq_first": first, "seq_last": last}
    at = info.get("at")
    if isinstance(at, (int, float)):
        out["at"] = round(float(at), 3)
    return out


def legacy_backfill_from_records(records: list[dict]) -> dict:
    """从已签名的 audit.hmac_backfill 事件恢复补签标记（兼容升级前已补签的数据）。

    只认带 hmac 的事件；调用方应在链校验通过后使用（事件签名不可伪造）。
    """
    for rec in reversed(records or []):
        if not isinstance(rec, dict):
            continue
        if rec.get("event") != "audit.hmac_backfill" or not str(rec.get("hmac") or ""):
            continue
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        info = _normalize_backfill({
            "count": data.get("count", 0),
            "seq_first": data.get("seq_first", 0),
            "seq_last": data.get("seq_last", 0),
            "at": rec.get("ts", 0),
        })
        if info:
            return info
    return {}


_FILE_LOCKS: dict[str, "_AuditFileLock"] = {}
_FILE_LOCKS_GUARD = threading.RLock()


class _AuditFileLock:
    """跨进程审计写锁（POSIX flock / Windows msvcrt），进程内可重入。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._rlock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    def __enter__(self):
        self._rlock.acquire()
        try:
            if self._depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_EX)
                    elif msvcrt is not None:
                        deadline = time.monotonic() + 30.0
                        # 多个进程可能同时看到空锁文件；写首字节若撞上已持锁者
                        # 会 PermissionError，稍后重试（持锁者已把文件写为 1 字节）。
                        while os.fstat(fd).st_size == 0:
                            try:
                                os.write(fd, b"\0")
                                break
                            except OSError:
                                if time.monotonic() > deadline:
                                    raise
                                time.sleep(0.02)
                        os.lseek(fd, 0, os.SEEK_SET)
                        while True:
                            try:
                                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                                break
                            except OSError:
                                if time.monotonic() > deadline:
                                    raise
                                time.sleep(0.02)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
        except BaseException:
            self._rlock.release()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self._depth -= 1
            if self._depth == 0 and self._fd is not None:
                fd = self._fd
                self._fd = None
                try:
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        except OSError as e:
                            error_log.swallow("audit_log._AuditFileLock.unlock", e)
                finally:
                    os.close(fd)
        finally:
            self._rlock.release()
        return False


def _audit_file_lock(path: Path) -> _AuditFileLock:
    key = str(Path(path).resolve()) + ".lock"
    with _FILE_LOCKS_GUARD:
        lk = _FILE_LOCKS.get(key)
        if lk is None:
            lk = _AuditFileLock(Path(key))
            _FILE_LOCKS[key] = lk
        return lk


class AuditLogger:
    """追加写、哈希链 + HMAC 的事件日志（JSONL 为主，SQLite 为镜像）。"""

    def __init__(self, ws: Path, filename: str = "events.jsonl"):
        self.ws = Path(ws).resolve()
        (self.ws / "audit").mkdir(parents=True, exist_ok=True)
        self.path = self.ws / "audit" / filename
        self._lock = threading.RLock()
        self._key: bytes = b""
        self._hmac_from = 1
        self.degraded = False
        self.degraded_reason = ""
        self.startup_issue = ""
        self.startup_repaired = 0
        self.hmac_backfilled = 0
        self.hmac_backfill_info: dict = {}
        self._legacy_backfill: dict = {}
        self._anchor_broken = False
        self._key_preexisting = False
        self._disk_sig = None
        self._file_lock = _audit_file_lock(self.path)
        try:
            error_log.install_hooks(self.ws)
        except Exception as e:
            error_log.swallow("audit_log.AuditLogger.__init__", e)
        with self._file_lock:
            # 先建立空 JSONL（0600），避免 get_audit 在并发初始化时因文件不存在反复重建 logger
            try:
                if not self.path.exists():
                    fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY, 0o600)
                    os.close(fd)
            except Exception as e:
                error_log.swallow("audit_log.AuditLogger.__init__.touch", e)
            try:
                self.db = lh_db.connect(self.ws)
            except Exception as e:
                self.db = None
                error_log.report_error("audit", "open_sqlite", e, level="error")
                self._mark_degraded(f"sqlite open failed: {type(e).__name__}: {str(e)[:120]}")
            self._init_integrity()
            try:
                st = self.path.stat()
                self._disk_sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            except OSError:
                self._disk_sig = None

    def _mark_degraded(self, reason: str) -> None:
        self.degraded = True
        self.degraded_reason = str(reason or "")[:300]

    def integrity_status(self) -> dict:
        lb = _normalize_backfill(self._legacy_backfill)
        return {"degraded": bool(self.degraded),
                "reason": self.degraded_reason,
                "hmac": bool(self._key),
                "startup_issue": self.startup_issue,
                "hmac_backfilled": int(self.hmac_backfilled or 0),
                "legacy_backfilled": int(lb.get("count", 0) or 0),
                "legacy_backfill": lb,
                "anchor_path": str(audit_integrity.anchor_path(self.ws))}

    def _seal_legacy_missing_hmac(self, records: list[dict], anchor: dict) -> tuple[bool, dict]:
        """旧版本（无 HMAC）在同一数据目录追加的记录：校验链/镜像/锚点后**一次性**补签。

        仅当：哈希链与已有 HMAC 全部有效、锚点本身有效且与链内记录对齐、
        所有缺签记录都在锚点 seq 之后、SQLite 镜像逐条一致（含 hmac 状态），
        且此前从未补签过（锚点无 legacy_backfill 标记、链内无 audit.hmac_backfill
        事件）时，才用当前密钥为缺签记录补上 HMAC（hmac 不参与 record_hash，hash
        链不变），原子重写 JSONL、同步 SQLite，并在锚点写入一次性 legacy_backfill
        标记后推进锚点。任一条件不满足一律不代签（之后新增的无签记录只会告警）。

        返回 (是否补签, 信息)。
        """
        if not records or anchor is None or not self._key or self.db is None:
            return False, {}
        # 一次性消费：已经补签过（锚点标记或链内签名事件）就永不再次自动代签，
        # 防止日后任意新增的无签名记录被启动流程“洗白”。
        if _normalize_backfill(anchor.get("legacy_backfill")):
            return False, {}
        if legacy_backfill_from_records(records):
            return False, {}
        try:
            hmac_from = max(1, int(self._hmac_from or 1))
        except Exception:
            return False, {}
        missing: list[tuple[int, int]] = []
        for idx, rec in enumerate(records):
            if not isinstance(rec, dict):
                return False, {}
            try:
                rseq = int(rec.get("seq", 0) or 0)
            except Exception:
                return False, {}
            if rseq >= hmac_from and not str(rec.get("hmac") or ""):
                missing.append((idx, rseq))
        if not missing:
            return False, {}
        # 1) 只放过「缺 hmac」这一种问题：哈希链 + 已有 HMAC 必须全部有效
        ok0, _ = _verify_records(records, "jsonl", self._key, None)
        if not ok0:
            return False, {}
        # 2) 锚点有效、与链内记录对齐；缺签记录必须全在锚点之后（旧版追加的特征）
        ok_a, _ = audit_integrity.verify_anchor(anchor, self._key)
        if not ok_a:
            return False, {}
        try:
            aseq = int(anchor.get("seq", 0) or 0)
            ahash = str(anchor.get("hash") or "")
        except Exception:
            return False, {}
        if aseq < 0 or aseq > len(records):
            return False, {}
        if aseq > 0 and str(records[aseq - 1].get("hash") or "") != ahash:
            return False, {}
        if any(rseq <= aseq for _, rseq in missing):
            return False, {}
        # 3) SQLite 镜像逐条一致（含 hmac 状态），不一致不代签
        try:
            db_records = lh_db.all_audit(self.db)
        except Exception:
            return False, {}
        if len(db_records) != len(records):
            return False, {}
        for a, b in zip(records, db_records):
            if (audit_integrity.canonical_record(a)
                    != audit_integrity.canonical_record(b)
                    or str(a.get("hmac") or "") != str(b.get("hmac") or "")):
                return False, {}
        # 4) 补签（HMAC 基于 canonical_record，不含 hmac 字段，hash 不变）
        for idx, _rseq in missing:
            rec = records[idx]
            rec["hmac"] = audit_integrity.record_hmac(rec, self._key)
        ok1, _ = _verify_records(records, "jsonl", self._key, hmac_from)
        if not ok1:
            return False, {}
        # 5) 原子重写 JSONL
        text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        try:
            mode = self.path.stat().st_mode & 0o777
        except Exception:
            mode = 0o600
        try:
            audit_integrity._atomic_write_fsync(self.path, text, mode=mode)
        except Exception as e:
            error_log.report_error("audit", "hmac_backfill_write", e, level="error")
            return False, {}
        # 6) 同步 SQLite 对应行
        try:
            ok_db = True
            for idx, _rseq in missing:
                if not lh_db.insert_audit(self.db, records[idx]):
                    ok_db = False
                    break
            lh_db.commit(self.db)
        except Exception as e:
            error_log.report_error("audit", "hmac_backfill_db", e, level="error")
            ok_db = False
        if not ok_db:
            return False, {}
        # 7) 推进锚点到链尾（并写入一次性 legacy_backfill 标记；之后 _init_integrity
        #    会写一条带签名的 audit.hmac_backfill）
        tail_seq = int(records[-1].get("seq", 0) or 0)
        tail_hash = str(records[-1].get("hash") or "")
        marker = {"count": len(missing), "seq_first": missing[0][1],
                  "seq_last": missing[-1][1], "at": round(time.time(), 3)}
        try:
            audit_integrity.write_anchor(
                self.ws, seq=tail_seq, hash_=tail_hash,
                hmac_from=hmac_from, key=self._key, legacy_backfill=marker)
        except Exception as e:
            error_log.report_error("audit", "hmac_backfill_anchor", e, level="error")
            return False, {}
        return True, {**marker, "hmac_from": hmac_from}

    def _init_integrity(self) -> None:
        try:
            self._key_preexisting = audit_integrity.key_exists(self.ws)
        except Exception as e:
            error_log.swallow("audit_log.AuditLogger._init_integrity.key_exists", e)
            self._key_preexisting = False
        try:
            self._key = audit_integrity.load_or_create_key(self.ws, allow_create=True)
        except Exception as e:
            error_log.report_error("audit", "load_hmac_key", e, level="error")
            self._key = b""
        if not self._key:
            self._mark_degraded("hmac key unavailable; plain hash chain only")

        records, parse_err = _read_jsonl_records(self.path)
        anchor = audit_integrity.read_anchor(self.ws)
        tail_seq, tail_hash, first_hmac_seq = 0, "0" * 64, 0
        for rec in records:
            try:
                rseq = int(rec.get("seq", 0) or 0)
            except Exception:
                rseq = 0
            if rseq > tail_seq:
                tail_seq = rseq
                tail_hash = str(rec.get("hash") or tail_hash)
            if rec.get("hmac") and not first_hmac_seq:
                first_hmac_seq = rseq

        if anchor is not None:
            try:
                self._hmac_from = max(1, int(anchor.get("hmac_from") or 1))
            except Exception:
                self._hmac_from = 1
            self._legacy_backfill = _normalize_backfill(anchor.get("legacy_backfill"))
        elif first_hmac_seq:
            self._hmac_from = first_hmac_seq
        elif tail_seq > 0:
            # 旧数据迁移：已有记录是纯哈希链，从下一条新事件开始加 HMAC
            self._hmac_from = tail_seq + 1
        else:
            self._hmac_from = 1

        # 首次初始化：在空日志时立即写入 seq=0 锚点。否则首次建密钥/首条事件前
        # 崩溃会在下次启动因“密钥已存在但锚点缺失”永久判 broken，无法自愈。
        if anchor is None and not records and self._key:
            try:
                audit_integrity.write_anchor(
                    self.ws, seq=0, hash_="0" * 64,
                    hmac_from=self._hmac_from, key=self._key)
                anchor = audit_integrity.read_anchor(self.ws)
            except Exception as e:
                error_log.report_error("audit", "init_anchor", e, level="error")
                self._mark_degraded(f"anchor write failed: {type(e).__name__}: {str(e)[:120]}")

        # 迁移/启动校验：尚无锚点时允许旧的纯哈希链（hmac_from=None 不做强制）
        ok_jsonl, err_jsonl = _verify_records(
            records, "jsonl", self._key,
            self._hmac_from if anchor is not None else None)
        if parse_err:
            ok_jsonl, err_jsonl = False, parse_err

        # 旧用户升级兼容：老版本/旧安装包在同一数据目录追加的无 HMAC 记录
        # （典型：v1.0.5 稳定版与 v1.0.6-BETA 共用数据目录）会在锚点之后缺签名。
        # 链、镜像、锚点都自洽时自动补签并推进锚点，避免永久卡在 missing hmac；
        # 任何异常迹象（锚点内缺签、链/镜像不一致、锚点无效等）一律不代签。
        if (not ok_jsonl and not parse_err and anchor is not None
                and "missing hmac" in str(err_jsonl or "")):
            sealed, info = self._seal_legacy_missing_hmac(records, anchor)
            if sealed:
                self.hmac_backfilled = int(info.get("count", 0) or 0)
                self.hmac_backfill_info = dict(info)
                self._legacy_backfill = _normalize_backfill(info)
                anchor = audit_integrity.read_anchor(self.ws)
                ok_jsonl, err_jsonl = _verify_records(
                    records, "jsonl", self._key, self._hmac_from)
                _LOG.info("audit hmac backfill: %s", info)

        # 兼容升级前（51aca43）已补签但锚点尚无标记的数据：从已签名的
        # audit.hmac_backfill 事件恢复持久标记，后续写入锚点时带回去。
        if ok_jsonl and not self._legacy_backfill:
            self._legacy_backfill = legacy_backfill_from_records(records)

        # JSONL 是主记录：合法时把 SQLite 缺失的行补齐（镜像修复）。
        # SQLite 多出/不一致的行不在这里掩盖，由 verify_chain 报告。
        if ok_jsonl and self.db is not None:
            try:
                n = lh_db.sync_audit(self.db, self.path)
                if n:
                    self.startup_repaired = n
            except Exception as e:
                error_log.report_error("audit", "sync_sqlite", e, level="error")
                self._mark_degraded(f"sqlite sync failed: {type(e).__name__}: {str(e)[:120]}")

        # 旧数据迁移 vs 锚点被删：
        # 只有「首次升级的旧纯哈希链（无 HMAC 记录，且本次启动前没有 HMAC 密钥）」才允许
        # 按当前链尾补写锚点。已有 HMAC 记录或密钥早已存在时锚点缺失视为异常，
        # 不能静默重建，否则删掉锚点即可把截断/伪造的链“洗白”。
        if anchor is None and tail_seq > 0 and ok_jsonl:
            if first_hmac_seq or self._key_preexisting:
                self._anchor_broken = True
                self.startup_issue = "external anchor missing"
                self._mark_degraded("anchor integrity: external anchor missing")
            else:
                try:
                    audit_integrity.write_anchor(
                        self.ws, seq=tail_seq, hash_=tail_hash,
                        hmac_from=self._hmac_from, key=self._key)
                    anchor = audit_integrity.read_anchor(self.ws)
                except Exception as e:
                    error_log.report_error("audit", "write_anchor", e, level="error")
                    self._mark_degraded(f"anchor write failed: {type(e).__name__}: {str(e)[:120]}")

        # 已有锚点时先核对当前链与锚点：截断/回滚/锚点被改过时不要用新事件把锚点覆盖掉，
        # 否则会把被截断的证据洗掉。发现异常就标记 broken，后续 log() 不再更新锚点。
        if anchor is not None and ok_jsonl:
            ok_a, err_a = audit_integrity.verify_anchor(anchor, self._key)
            if not ok_a:
                self._anchor_broken = True
                self.startup_issue = self.startup_issue or f"anchor invalid: {err_a}"
            else:
                try:
                    aseq = int(anchor.get("seq", 0) or 0)
                    ahash = str(anchor.get("hash") or "")
                except Exception:
                    aseq, ahash = -1, ""
                if aseq < 0:
                    self._anchor_broken = True
                    self.startup_issue = self.startup_issue or "anchor fields invalid"
                elif aseq > tail_seq:
                    self._anchor_broken = True
                    self.startup_issue = self.startup_issue or (
                        f"tail truncated or rolled back: anchor seq {aseq} > chain last seq {tail_seq}")
                elif aseq > 0 and (aseq - 1 >= len(records)
                                   or str(records[aseq - 1].get("hash") or "") != ahash):
                    self._anchor_broken = True
                    self.startup_issue = self.startup_issue or f"anchor mismatch at seq {aseq}"
            if self._anchor_broken:
                self._mark_degraded(f"anchor integrity: {self.startup_issue}")

        if not ok_jsonl:
            self.startup_issue = self.startup_issue or err_jsonl or "jsonl chain invalid"
            self._anchor_broken = True
            self._mark_degraded(f"audit chain invalid: {self.startup_issue}")
            try:
                error_log.report_error("audit", "startup_verify",
                                       self.startup_issue, level="error")
            except Exception as e:
                error_log.swallow("audit_log.AuditLogger._init_integrity", e)

        # 恢复 seq / prev：JSONL 为主；JSONL 为空时回退 SQLite
        if records:
            self._seq, self._prev = tail_seq, tail_hash
        elif self.db is not None:
            try:
                seq_db, prev_db = lh_db.max_audit(self.db)
                self._seq, self._prev = (seq_db, prev_db) if seq_db > 0 else (0, "0" * 64)
            except Exception as e:
                error_log.report_error("audit", "resume_db", e, level="error")
                self._seq, self._prev = 0, "0" * 64
        else:
            self._seq, self._prev = 0, "0" * 64

        if self.hmac_backfilled and not self._anchor_broken:
            try:
                info = dict(self.hmac_backfill_info or {})
                self.log("audit.hmac_backfill", actor="system", data={
                    "count": self.hmac_backfilled,
                    "seq_first": int(info.get("seq_first", 0) or 0),
                    "seq_last": int(info.get("seq_last", 0) or 0),
                    "hmac_from": int(info.get("hmac_from", self._hmac_from) or 1),
                })
            except Exception as e:
                error_log.swallow("audit_log.AuditLogger._init_integrity.backfill_log", e)

    def _sync_tail_from_disk_locked(self) -> None:
        """在已持有审计文件锁时，把 _seq/_prev 同步到 JSONL 尾部（跨进程追加）。"""
        try:
            st = self.path.stat()
        except OSError:
            self._seq, self._prev = 0, "0" * 64
            self._disk_sig = None
            return
        sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if sig == getattr(self, "_disk_sig", None):
            return
        try:
            if st.st_size <= 0:
                self._seq, self._prev = 0, "0" * 64
                self._disk_sig = sig
                return
            # 从文件末尾按块向前找最后一条完整行：单条审计记录可能 >256KB，
            # 固定读尾块会从半行开始导致 JSON 解析失败、_seq/_prev 不更新。
            with self.path.open("rb") as f:
                end = st.st_size
                pos = end
                buf = b""
                last_line = b""
                while pos > 0:
                    step = min(65536, pos)
                    pos -= step
                    f.seek(pos)
                    buf = f.read(step) + buf
                    trimmed = buf.rstrip(b"\r\n")
                    if not trimmed:
                        if pos == 0:
                            break
                        continue
                    nl = trimmed.rfind(b"\n")
                    if nl >= 0:
                        last_line = trimmed[nl + 1:]
                        break
                    if pos == 0:
                        last_line = trimmed
                        break
            if not last_line.strip():
                self._seq, self._prev = 0, "0" * 64
            else:
                rec = json.loads(last_line.decode("utf-8", "replace"))
                seq = int(rec.get("seq", 0) or 0)
                prev = str(rec.get("hash") or "0" * 64)
                if seq > 0:
                    self._seq, self._prev = seq, prev
            self._disk_sig = sig
        except Exception as e:
            error_log.swallow("audit_log.AuditLogger._sync_tail_from_disk_locked", e)

    def log(self, event: str, *, session_id: str = "", actor: str = "system",
            data: dict | None = None, run_id: str | None = None) -> dict:
        """追加一条事件。返回写入的记录（含 hash 与 hmac）。

        run_id=None 时自动取当前线程的 thread-local（后台子任务设置）；
        显式传 "" 可强制不带 run_id。hash 链包含该字段，防篡改自动覆盖。
        写 JSONL 失败时不推进 seq/prev、不写 SQLite，并标记 degraded；
        写 SQLite / 锚点失败时 JSONL 已落盘，标记 degraded 供界面与 verify 告警。"""
        with self._lock:
            with self._file_lock:
                self._sync_tail_from_disk_locked()
                new_seq = self._seq + 1
                rid = current_run_id() if run_id is None else run_id
                rec: dict[str, Any] = {
                    "seq": new_seq,
                    "ts": round(time.time(), 3),
                    "ts_local": ts_local(),
                    "event": event,
                    "session_id": session_id or "",
                    "run_id": rid or "",
                    "actor": actor,
                    "data": data or {},
                    "prev_hash": self._prev,
                }
                payload = audit_integrity.canonical_record(rec)
                h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                rec["hash"] = h
                if self._key:
                    rec["hmac"] = audit_integrity.record_hmac(rec, self._key)
                try:
                    with self.path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        f.flush()
                        os.fsync(f.fileno())
                except Exception as e:
                    self._mark_degraded(f"jsonl write failed: {type(e).__name__}: {str(e)[:120]}")
                    error_log.report_error("audit", "write_jsonl", e,
                                           level="error", session_id=session_id,
                                           extra={"event": event})
                    return rec
                self._seq, self._prev = new_seq, h
                try:
                    st = self.path.stat()
                    self._disk_sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                except OSError:
                    self._disk_sig = None
                if self.db is not None:
                    try:
                        if not lh_db.insert_audit(self.db, rec):
                            raise RuntimeError("insert_audit returned False")
                        self.db.commit()
                    except Exception as e:
                        self._mark_degraded(f"sqlite write failed: {type(e).__name__}: {str(e)[:120]}")
                        error_log.report_error("audit", "write_sqlite", e,
                                               level="error", session_id=session_id,
                                               extra={"event": event})
                if not self._anchor_broken:
                    try:
                        audit_integrity.write_anchor(
                            self.ws, seq=new_seq, hash_=h,
                            hmac_from=self._hmac_from, key=self._key,
                            legacy_backfill=self._legacy_backfill or None)
                    except Exception as e:
                        self._mark_degraded(f"anchor write failed: {type(e).__name__}: {str(e)[:120]}")
                        error_log.report_error("audit", "write_anchor", e,
                                               level="error", session_id=session_id,
                                               extra={"event": event})
                return rec

_AUDITORS: dict[str, AuditLogger] = {}
_AUDITORS_LOCK = threading.RLock()


def get_audit(ws: Path) -> AuditLogger:
    """同一 workspace 复用同一个 logger（避免多实例 seq 冲突）。"""
    key = str(Path(ws).resolve())
    with _AUDITORS_LOCK:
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
    """校验审计链：JSONL 与 SQLite 双写一致性 + HMAC + data/ 之外的外部锚点。

    不修改任何文件；返回 {"ok", "count", "error", "anchored", "hmac", "anchor_seq"}。
    """
    ws = Path(ws).resolve()
    result: dict[str, Any] = {"ok": False, "count": 0, "error": "",
                              "anchored": False, "hmac": False, "anchor_seq": 0,
                              "legacy_backfilled": {}}
    try:
        jsonl_path = ws / "audit" / "events.jsonl"
        if jsonl_path.exists():
            records, parse_err = _read_jsonl_records(jsonl_path)
        else:
            records, parse_err = [], ""
        if parse_err:
            result["error"] = parse_err
            return result
        key = audit_integrity.load_key(ws)
        anchor = audit_integrity.read_anchor(ws)
        hmac_from = None
        if anchor is not None:
            ok_a, err_a = audit_integrity.verify_anchor(anchor, key)
            if not ok_a:
                result["error"] = err_a
                return result
            try:
                hmac_from = max(1, int(anchor.get("hmac_from") or 1))
                result["anchor_seq"] = int(anchor.get("seq", 0) or 0)
            except Exception:
                result["error"] = "anchor fields invalid"
                return result
            result["anchored"] = True

        # 1) JSONL 自身的链
        if records:
            ok, err = _verify_records(records, "jsonl", key, hmac_from)
            if not ok:
                result["error"] = err
                return result
            result["hmac"] = any(isinstance(r, dict) and r.get("hmac") for r in records)

        # 2) SQLite 镜像自身的链
        db_records: list[dict] = []
        if lh_db.db_path(ws).exists():
            try:
                conn = lh_db.connect(ws)
                try:
                    db_records = lh_db.all_audit(conn)
                finally:
                    try:
                        conn.close()
                    except Exception as e:
                        error_log.swallow("audit_log.verify_chain.close", e)
            except Exception as e:
                error_log.report_error("audit", "verify_db", e, level="error")
                result["error"] = f"sqlite read failed: {type(e).__name__}: {str(e)[:120]}"
                return result
        if db_records:
            ok, err = _verify_records(db_records, "sqlite", key, hmac_from)
            if not ok:
                result["error"] = err
                return result

        # 3) 双写一致性：两份必须逐条对齐（不静默偏向 SQLite）
        if len(records) != len(db_records):
            result["error"] = (f"sqlite/jsonl mismatch: jsonl={len(records)} "
                               f"sqlite={len(db_records)}")
            return result
        for i, (jr, sr) in enumerate(zip(records, db_records), 1):
            if (str(jr.get("seq")) != str(sr.get("seq"))
                    or str(jr.get("hash") or "") != str(sr.get("hash") or "")
                    or audit_integrity.canonical_record(jr)
                    != audit_integrity.canonical_record(sr)):
                result["error"] = (f"sqlite/jsonl mismatch at record {i} "
                                   f"(seq {jr.get('seq')})")
                return result

        count = len(records)

        # 4) 外部锚点：截断/回滚/重算锚点之前的记录都会在这里对不上
        if anchor is None:
            if count > 0:
                result["error"] = "external anchor missing"
                return result
        else:
            aseq = int(result["anchor_seq"])
            ahash = str(anchor.get("hash") or "")
            if aseq > count:
                result["error"] = (f"tail truncated or rolled back: anchor seq {aseq} "
                                   f"> chain last seq {count}")
                return result
            if aseq > 0:
                rec = records[aseq - 1]
                if str(rec.get("hash") or "") != ahash:
                    result["error"] = f"anchor mismatch at seq {aseq}"
                    return result

        legacy_bf = _normalize_backfill(anchor.get("legacy_backfill")) if anchor else {}
        if not legacy_bf:
            legacy_bf = legacy_backfill_from_records(records)
        if legacy_bf:
            result["legacy_backfilled"] = legacy_bf
        result["ok"] = True
        result["count"] = count
        if count == 0:
            result["error"] = "no events yet"
        return result
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        return result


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
