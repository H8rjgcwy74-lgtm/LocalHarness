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
import sys
import time
import logging
import hashlib
import secrets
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


def _is_hex64(value: str) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdefABCDEF" for c in value))


def _verify_records_tail(records: list[dict], source: str, key: bytes = b"",
                         hmac_from: int | None = None, base_seq: int = 0,
                         base_hash: str = "0" * 64) -> tuple[bool, str]:
    """校验基线之后一段记录的哈希链 / HMAC / seq 连续性。"""
    prev, seq = base_hash, int(base_seq)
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
        prev, seq = got_hash, rseq
    return True, ""


def _verify_records(records: list[dict], source: str, key: bytes = b"",
                    hmac_from: int | None = None) -> tuple[bool, str]:
    """校验一串审计记录自身的哈希链 / HMAC / seq 连续性。"""
    return _verify_records_tail(records, source, key, hmac_from, 0, "0" * 64)


def _acceptance_baseline(anchor: Any) -> tuple[dict | None, str]:
    """读取锚点里用户显式确认的历史异常基线（最近一条），并校验整组单调合法。

    基线在签名锚点内，篡改会触发锚点 MAC 校验失败。未确认过返回 (None, "")；
    结构损坏或顺序回退则 fail-closed 返回错误，不能当作“没有基线”继续。
    """
    if not isinstance(anchor, dict) or "accepted_issues" not in anchor:
        return None, ""
    items = anchor.get("accepted_issues")
    if not isinstance(items, list) or not items:
        return None, "accepted issue records invalid"
    prev_seq, prev_count, prev_off = -1, -1, -1
    for it in items:
        if not isinstance(it, dict):
            return None, "accepted issue record invalid"
        try:
            seq = int(it.get("seq", -1))
            cnt = int(it.get("count", -1))
            off = int(it.get("offset", -1))
        except Exception:
            return None, "accepted baseline invalid"
        h = str(it.get("hash") or "")
        jh = str(it.get("history_sha256") or "")
        dh = str(it.get("db_history_sha256") or "")
        try:
            dv = int(it.get("digest_v", 1) or 1)
        except Exception:
            return None, "accepted baseline invalid"
        if (seq < 0 or not _is_hex64(h) or (seq == 0 and h != "0" * 64)
                or cnt < 0 or off < 0 or dv not in (1, 2)
                or not _is_hex64(jh) or not _is_hex64(dh)):
            return None, "accepted baseline invalid"
        if seq < prev_seq or cnt < prev_count or off < prev_off:
            return None, "accepted baselines not monotonic"
        prev_seq, prev_count, prev_off = seq, cnt, off
    return items[-1], ""


def _verify_jsonl_after(records: list[dict], key: bytes,
                        hmac_from: int | None, base: dict) -> tuple[bool, str]:
    """只强校验已确认基线之后新增的 JSONL 记录。

    基线本身来自签名锚点或完整 hash+HMAC 验证过的链尾（见 _select_trusted_baseline）；
    这里按确认时记录的 JSONL 条数 ``count`` 切掉全部历史段落，避免旧尾部伪造记录
    影响新链，也不依赖旧基线记录继续留在文件里。
    """
    try:
        base_seq = int(base.get("seq", -1))
        base_count = int(base.get("count", -1))
    except Exception:
        return False, "accepted baseline invalid"
    base_hash = str(base.get("hash") or "")
    if base_seq < 0 or base_count < 0 or not _is_hex64(base_hash):
        return False, "accepted baseline invalid"
    if base_count > len(records):
        return False, (f"jsonl accepted history truncated: {len(records)} records "
                       f"< accepted count {base_count}")
    hist_digest = str(base.get("history_sha256") or "")
    try:
        digest_v = int(base.get("digest_v", 1) or 1)
    except Exception:
        digest_v = 1
    if _history_digest(records[:base_count], full=(digest_v >= 2)) != hist_digest:
        return False, "jsonl accepted history modified"
    return _verify_records_tail(records[base_count:], "jsonl", key, hmac_from,
                                base_seq, base_hash)


def _verify_one_record(rec: Any, key: bytes, hmac_from: int | None,
                       prev_hash: str, prev_seq: int) -> tuple[bool, str, str, int]:
    """验证单条记录能否接在 (prev_seq, prev_hash) 之后，返回 (ok, err, hash, seq)。"""
    if not isinstance(rec, dict):
        return False, "invalid record", "", -1
    try:
        rseq = int(rec.get("seq", -1))
    except Exception:
        rseq = -1
    got_hash = str(rec.get("hash") or "")
    if audit_integrity.record_hash(rec) != got_hash:
        return False, f"seq {rec.get('seq')}: hash mismatch", "", rseq
    if str(rec.get("prev_hash") or "") != prev_hash:
        return False, f"seq {rec.get('seq')}: prev_hash mismatch", "", rseq
    if rseq != int(prev_seq) + 1:
        return False, f"seq {rec.get('seq')}: seq mismatch", "", rseq
    got_hmac = str(rec.get("hmac") or "")
    if got_hmac:
        if not key or not audit_integrity.verify_hmac(rec, key):
            return False, f"seq {rseq}: hmac mismatch", "", rseq
    elif hmac_from is not None and rseq >= int(hmac_from):
        return False, f"seq {rseq}: missing hmac", "", rseq
    return True, "", got_hash, rseq


def _history_digest(records: list[dict], full: bool = True) -> str:
    """已确认历史段落的规范摘要：确认后旧 JSONL/镜像历史不得再被改动或删行。

    full=True 包含 hash/hmac 等全部字段；仅兼容旧确认记录时用 full=False。
    """
    h = hashlib.sha256()
    for rec in records:
        if not isinstance(rec, dict):
            h.update(b"!invalid!\n")
            continue
        if full:
            body = json.dumps(rec, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"), default=str)
        else:
            body = audit_integrity.canonical_record(rec)
        h.update(body.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _db_history_digest(records: list[dict], base_seq: int, full: bool = True) -> str:
    old: list[dict] = []
    for rec in records:
        if not isinstance(rec, dict):
            old.append(rec)
            continue
        try:
            rseq = int(rec.get("seq", -1))
        except Exception:
            rseq = -1
        if rseq <= int(base_seq):
            old.append(rec)
    return _history_digest(old, full=full)


def _select_trusted_baseline(records: list[dict], key: bytes, anchor: Any,
                             file_size: int) -> tuple[dict | None, str]:
    """为“标为正常”选择可信基线，绝不把未验证的 JSONL 尾行当基线。

    来源只允许两种：
      1) 已通过 HMAC 签名校验的旧锚点（并可沿其后连续且 hash+HMAC 均有效的记录延伸）；
      2) 旧锚点无效/缺失时，整条 JSONL 链 hash 连续且尾部带有效 HMAC 签名。
    返回值含 seq/hash（新链起点）、count（历史 JSONL 条数，校验时整段跳过）、
    offset（确认时文件字节数，供并发进程同步写位置）。
    """
    if not key:
        return None, "hmac key unavailable"
    count = len(records)
    offset = max(0, int(file_size or 0))
    anchor_ok = False
    if anchor is not None:
        try:
            anchor_ok, _ = audit_integrity.verify_anchor(anchor, key)
        except Exception:
            anchor_ok = False
    if anchor_ok:
        try:
            aseq = int(anchor.get("seq", 0) or 0)
            ahash = str(anchor.get("hash") or "")
            hmac_from = max(1, int(anchor.get("hmac_from") or 1))
        except Exception:
            return None, "anchor fields invalid"
        if aseq < 0 or not _is_hex64(ahash):
            return None, "anchor fields invalid"
        base_seq, base_hash, trusted = aseq, ahash, "anchor"
        # 沿锚点之后的连续有效记录前移（只接受 hash+HMAC 都通过的记录）
        start_idx = 0
        can_extend = True
        if aseq > 0:
            idx = None
            for i, rec in enumerate(records):
                if not isinstance(rec, dict):
                    continue
                try:
                    if int(rec.get("seq", -1)) == aseq:
                        idx = i
                        break
                except Exception:
                    continue
            if idx is None:
                can_extend = False
            else:
                rec = records[idx]
                ok_rec = (str(rec.get("hash") or "") == ahash
                          and audit_integrity.record_hash(rec) == ahash
                          and (aseq < hmac_from or audit_integrity.verify_hmac(rec, key)))
                if not ok_rec:
                    can_extend = False
                else:
                    start_idx = idx + 1
        if can_extend:
            cur_hash, cur_seq = ahash, aseq
            for rec in records[start_idx:]:
                ok, _err, rh, rs = _verify_one_record(rec, key, hmac_from,
                                                      cur_hash, cur_seq)
                if not ok:
                    break
                cur_hash, cur_seq = rh, rs
                base_seq, base_hash, trusted = cur_seq, cur_hash, "anchor+tail"
        return {"seq": base_seq, "hash": base_hash, "count": count,
                "offset": offset, "trusted": trusted,
                "history_sha256": _history_digest(records[:count])}, ""

    # 无有效签名锚点：只接受整条 hash 链连续且尾部带有效 HMAC 的日志
    if not records:
        if anchor is None:
            return {"seq": 0, "hash": "0" * 64, "count": 0,
                    "offset": offset, "trusted": "empty",
                    "history_sha256": _history_digest([])}, ""
        return None, "anchor invalid and no verified chain baseline"
    first_hmac_seq = 0
    for rec in records:
        if not isinstance(rec, dict):
            return None, "jsonl record invalid"
        if rec.get("hmac"):
            try:
                first_hmac_seq = int(rec.get("seq", 0) or 0)
            except Exception:
                first_hmac_seq = 0
            break
    if not first_hmac_seq:
        return None, "no verified anchor or HMAC-signed chain to baseline"
    ok, err = _verify_records(records, "jsonl", key, first_hmac_seq)
    if not ok:
        return None, f"cannot establish trusted baseline: {err}"
    last = records[-1]
    try:
        lseq = int(last.get("seq", 0) or 0)
    except Exception:
        lseq = 0
    lh = str(last.get("hash") or "")
    if lseq <= 0 or not _is_hex64(lh):
        return None, "jsonl tail invalid"
    return {"seq": lseq, "hash": lh, "count": count,
            "offset": offset, "trusted": "chain",
            "history_sha256": _history_digest(records[:count])}, ""

def _records_after(records: list[dict], base_seq: int) -> list[dict]:
    """取 seq 严格大于基线的记录（历史已确认段落跳过）。"""
    out: list[dict] = []
    for rec in records:
        if not isinstance(rec, dict):
            out.append(rec)
            continue
        try:
            rseq = int(rec.get("seq", -1))
        except Exception:
            rseq = -1
        if rseq > int(base_seq):
            out.append(rec)
    return out


_ACCEPT_TOKENS: dict[str, tuple[str, tuple, float]] = {}
_ACCEPT_TOKENS_LOCK = threading.RLock()


def _norm_expected_baseline(expected: Any) -> dict | None:
    if not isinstance(expected, dict):
        return None
    try:
        seq = int(expected.get("seq", -1))
        count = int(expected.get("count", -1))
        offset = int(expected.get("offset", -1))
    except Exception:
        return None
    h = str(expected.get("hash") or "")
    jh = str(expected.get("history_sha256") or "")
    if seq < 0 or count < 0 or offset < 0 or not _is_hex64(h) or not _is_hex64(jh):
        return None
    return {"seq": seq, "hash": h, "count": count, "offset": offset,
            "history_sha256": jh}


def _ui_caller_ok() -> bool:
    """确认令牌只能由 GUI 确认流程铸造（阻止 agent 脚本直接申请令牌）。"""
    try:
        caller = sys._getframe(1).f_back
        name = Path(caller.f_code.co_filename).name.lower()
        return name == "harness_gui.py"
    except Exception:
        return False


def mint_accept_token(ws: Path, expected: dict) -> str:
    """由 GUI 在用户明确确认后铸造的一次性“标为正常”令牌（120 秒有效）。"""
    if not _ui_caller_ok():
        raise PermissionError("audit accept token must be minted by the GUI confirmation flow")
    exp = _norm_expected_baseline(expected)
    if exp is None:
        raise ValueError("invalid expected audit baseline")
    now = time.monotonic()
    tok = secrets.token_urlsafe(24)
    with _ACCEPT_TOKENS_LOCK:
        for k, (_w, _e, until) in list(_ACCEPT_TOKENS.items()):
            if until < now:
                _ACCEPT_TOKENS.pop(k, None)
        _ACCEPT_TOKENS[tok] = (str(Path(ws).resolve()), tuple(exp.items()), now + 120.0)
    return tok


def _consume_accept_token(ws: Path, expected: Any, token: Any) -> tuple[bool, str]:
    if not token or not expected:
        return False, "user confirmation required"
    exp = _norm_expected_baseline(expected)
    if exp is None:
        return False, "expected baseline invalid"
    tok = str(token)
    with _ACCEPT_TOKENS_LOCK:
        rec = _ACCEPT_TOKENS.get(tok)
        if rec is None:
            return False, "confirmation token invalid or already used"
        ws0, exp0, until = rec
        now = time.monotonic()
        if now > until:
            _ACCEPT_TOKENS.pop(tok, None)
            return False, "confirmation token expired"
        if ws0 != str(Path(ws).resolve()):
            return False, "confirmation token workspace mismatch"
        if dict(exp0) != exp:
            return False, "confirmation baseline changed; please confirm again"
        _ACCEPT_TOKENS.pop(tok, None)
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
        self._accepted_issues: list[dict] = []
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

        accepted: dict | None = None
        acc_err = ""
        anchor_pre_ok = False
        if anchor is not None:
            try:
                self._hmac_from = max(1, int(anchor.get("hmac_from") or 1))
            except Exception:
                self._hmac_from = 1
            self._legacy_backfill = _normalize_backfill(anchor.get("legacy_backfill"))
            try:
                anchor_pre_ok, _ = audit_integrity.verify_anchor(anchor, self._key)
            except Exception:
                anchor_pre_ok = False
            if anchor_pre_ok:
                accepted, acc_err = _acceptance_baseline(anchor)
                if accepted is not None:
                    self._accepted_issues = audit_integrity._clean_acceptances(
                        anchor.get("accepted_issues"))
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

        # 已确认基线：旧尾部（可能含伪造高 seq 行）不属于新链，写位置按新链尾部/基线恢复
        if accepted is not None:
            try:
                _acc_cnt = int(accepted.get("count", 0) or 0)
            except Exception:
                _acc_cnt = -1
            if 0 <= _acc_cnt <= len(records):
                _tail_acc = records[_acc_cnt:]
                if _tail_acc:
                    _last = _tail_acc[-1]
                    try:
                        tail_seq = int(_last.get("seq", 0) or 0)
                    except Exception:
                        tail_seq = 0
                    tail_hash = str(_last.get("hash") or tail_hash)
                else:
                    tail_seq = int(accepted.get("seq", 0) or 0)
                    tail_hash = str(accepted.get("hash") or "0" * 64)

        # 迁移/启动校验：尚无锚点时允许旧的纯哈希链（hmac_from=None 不做强制）。
        # 用户显式确认过历史异常时，只强校验确认基线之后的记录。
        if accepted is not None and anchor_pre_ok and not acc_err:
            ok_jsonl, err_jsonl = _verify_jsonl_after(
                records, self._key, self._hmac_from, accepted)
        else:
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
                and accepted is None and "missing hmac" in str(err_jsonl or "")):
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
                if accepted is not None:
                    # 已确认基线：只补新链尾部缺失行；绝不把旧历史里被跳过的
                    # 伪造/无签名/尾部多余记录重新导入 SQLite 镜像。
                    _cnt = int(accepted.get("count", 0) or 0)
                    _tail = records[_cnt:] if 0 <= _cnt <= len(records) else []
                    n = lh_db.sync_audit_records(self.db, _tail)
                else:
                    n = lh_db.sync_audit(self.db, self.path)
                if n:
                    self.startup_repaired = n
            except Exception as e:
                error_log.report_error("audit", "sync_sqlite", e, level="error")
                self._mark_degraded(f"sqlite sync failed: {type(e).__name__}: {str(e)[:120]}")

        # 已确认基线：启动时也核对 SQLite 旧历史摘要，避免旧行被改后仅 GUI 校验发现
        if ok_jsonl and accepted is not None and self.db is not None:
            try:
                _acc_seq = int(accepted.get("seq", 0) or 0)
                _dv = int(accepted.get("digest_v", 1) or 1)
                _db_all = lh_db.all_audit(self.db)
                if (_db_history_digest(_db_all, _acc_seq, full=(_dv >= 2))
                        != str(accepted.get("db_history_sha256") or "")):
                    self.startup_issue = self.startup_issue or "sqlite accepted history modified"
                    self._mark_degraded("sqlite accepted history modified")
            except Exception as e:
                error_log.swallow("audit_log.AuditLogger._init_integrity.db_history", e)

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
            if ok_a and acc_err:
                ok_a, err_a = False, acc_err
            if not ok_a:
                self._anchor_broken = True
                self.startup_issue = self.startup_issue or f"anchor invalid: {err_a}"
            else:
                try:
                    aseq = int(anchor.get("seq", 0) or 0)
                    ahash = str(anchor.get("hash") or "")
                except Exception:
                    aseq, ahash = -1, ""
                base_seq_chk = int(accepted.get("seq", 0) or 0) if accepted else 0
                base_hash_chk = str(accepted.get("hash") or "") if accepted else ""
                acc_count_chk = int(accepted.get("count", 0) or 0) if accepted else 0
                tail_records = (records[acc_count_chk:]
                                if accepted is not None and 0 <= acc_count_chk <= len(records)
                                else records)
                rec_at_anchor = None
                if aseq > 0:
                    for _r in (tail_records if accepted is not None else records):
                        try:
                            if int(_r.get("seq", -1)) == aseq:
                                rec_at_anchor = _r
                                break
                        except Exception:
                            continue
                if aseq < 0:
                    self._anchor_broken = True
                    self.startup_issue = self.startup_issue or "anchor fields invalid"
                elif accepted is not None and aseq < base_seq_chk:
                    self._anchor_broken = True
                    self.startup_issue = self.startup_issue or "anchor below accepted baseline"
                elif accepted is not None and aseq == base_seq_chk:
                    if ahash != base_hash_chk:
                        self._anchor_broken = True
                        self.startup_issue = self.startup_issue or f"anchor mismatch at seq {aseq}"
                elif accepted is None and aseq > tail_seq:
                    self._anchor_broken = True
                    self.startup_issue = self.startup_issue or (
                        f"tail truncated or rolled back: anchor seq {aseq} > chain last seq {tail_seq}")
                elif aseq > 0 and (rec_at_anchor is None
                                   or str(rec_at_anchor.get("hash") or "") != ahash):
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

        # 恢复 seq / prev：JSONL 为主；已确认基线且尚无新记录时从基线继续
        if (accepted is not None and not parse_err
                and len(records) == int(accepted.get("count", 0) or 0)):
            self._seq = int(accepted.get("seq", 0) or 0)
            self._prev = str(accepted.get("hash") or "0" * 64)
        elif records:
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

    def _refresh_anchor_locked(self, file_size: int) -> bool:
        """在持有文件锁时从磁盘刷新已确认基线；JSONL 尚未追加时返回 True（已有可靠写位置）。

        普通 log() 写锚点前必须以此为准，不能拿进程内陈旧 accepted_issues 覆盖另一
        进程刚写入的新基线（正式版/BETA 共用数据目录的真实并发路径）。
        """
        try:
            anchor = audit_integrity.read_anchor(self.ws)
        except Exception as e:
            error_log.swallow("audit_log.AuditLogger._refresh_anchor_locked.read", e)
            return False
        if not isinstance(anchor, dict):
            return False
        try:
            ok_a, _ = audit_integrity.verify_anchor(anchor, self._key)
        except Exception:
            ok_a = False
        if not ok_a:
            return False
        acc, acc_err = _acceptance_baseline(anchor)
        if acc_err:
            return False
        try:
            self._hmac_from = max(1, int(anchor.get("hmac_from") or self._hmac_from or 1))
        except Exception as e:
            error_log.swallow("audit_log.AuditLogger._refresh_anchor_locked.hmac_from", e)
        if acc is None:
            self._accepted_issues = []
            return False
        self._accepted_issues = audit_integrity._clean_acceptances(
            anchor.get("accepted_issues"))
        try:
            base_seq = int(acc.get("seq", 0) or 0)
            base_hash = str(acc.get("hash") or "0" * 64)
            acc_off = int(acc.get("offset", -1))
        except Exception:
            return False
        if int(file_size) == acc_off:
            self._seq, self._prev = base_seq, base_hash
            return True
        return False

    def _sync_tail_from_disk_locked(self) -> None:
        """在已持有审计文件锁时，把 _seq/_prev 同步到 JSONL 尾部（跨进程追加）。"""
        try:
            st = self.path.stat()
        except OSError:
            self._seq, self._prev = 0, "0" * 64
            self._disk_sig = None
            return
        sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        try:
            at_accepted_baseline = self._refresh_anchor_locked(st.st_size)
        except Exception as e:
            error_log.swallow("audit_log.AuditLogger._sync_tail_from_disk_locked.anchor", e)
            at_accepted_baseline = False
        if at_accepted_baseline:
            self._disk_sig = sig
            return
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

    def _prev_acceptances_locked(self, anchor: Any) -> tuple[list[dict] | None, dict | None, str]:
        """读取当前签名锚点里已有的确认基线；畸形基线 fail-closed。"""
        if not isinstance(anchor, dict):
            return [], None, ""
        try:
            ok_a, _ = audit_integrity.verify_anchor(anchor, self._key)
        except Exception:
            ok_a = False
        if not ok_a:
            return [], None, ""
        acc, err = _acceptance_baseline(anchor)
        if err:
            return None, None, err
        items = list(anchor.get("accepted_issues") or []) if acc is not None else []
        return items, acc, ""

    def accept_preview(self) -> dict:
        """只读预览“标为正常”将采用的**可信基线**（供 GUI 弹窗展示并与确认绑定）。"""
        with self._lock:
            with self._file_lock:
                records, parse_err = _read_jsonl_records(self.path)
                if parse_err:
                    return {"ok": False,
                            "error": f"事件日志含无法解析的行，无法确认基线：{parse_err}"}
                try:
                    file_size = self.path.stat().st_size if self.path.exists() else 0
                except OSError:
                    file_size = 0
                anchor = audit_integrity.read_anchor(self.ws)
                base, berr = _select_trusted_baseline(records, self._key, anchor, file_size)
                if base is None:
                    return {"ok": False, "error": berr or "cannot establish trusted baseline"}
                _items, prev, perr = self._prev_acceptances_locked(anchor)
                if perr:
                    return {"ok": False, "error": perr}
                if prev is not None:
                    try:
                        if (int(base["seq"]) < int(prev.get("seq", 0))
                                or int(base["count"]) < int(prev.get("count", 0))
                                or int(base["offset"]) < int(prev.get("offset", 0))):
                            return {"ok": False,
                                    "error": "accepted baseline cannot move backwards"}
                    except Exception:
                        return {"ok": False, "error": "accepted baseline invalid"}
                return {"ok": True, "baseline": base}

    def accept_issue(self, reason: str = "", expected: dict | None = None,
                     confirmation: str | None = None) -> dict:
        """用户显式确认当前历史异常并把校验基线前移到**可信**检查点。

        仅 GUI 红色确认弹窗可调用：需要一次性 confirmation 令牌 + 与弹窗一致的
        expected(seq/hash/count/offset)。基线只取自 HMAC 签名有效的旧锚点（可沿其后
        连续 hash+HMAC 有效的记录延伸），或旧锚点不可用但整条 JSONL 链已通过 hash+HMAC
        校验的尾部；绝不直接信任未验证的 JSONL 尾行。旧 JSONL 不改写；此后按确认时
        记录的 JSONL 条数跳过全部历史段落，只强校验新增记录。若 SQLite 镜像多出基线
        之后的旧行，先备份到 audit_state/accepted_evidence/，用事务删除并随锚点原子提交。
        """
        okc, errc = _consume_accept_token(self.ws, expected, confirmation)
        if not okc:
            return {"ok": False, "error": errc}
        exp = _norm_expected_baseline(expected)
        if exp is None:
            return {"ok": False, "error": "expected baseline invalid"}
        with self._lock:
            with self._file_lock:
                records, parse_err = _read_jsonl_records(self.path)
                if parse_err:
                    return {"ok": False,
                            "error": f"事件日志含无法解析的行，无法确认基线：{parse_err}"}
                v = verify_chain(self.ws)
                if v.get("ok") and not self.degraded:
                    return {"ok": False, "error": "audit chain is already ok"}
                err = str(v.get("error") or "")
                if self.degraded and str(self.degraded_reason or ""):
                    if self.degraded_reason not in err:
                        err = (err + ": " if err else "") + self.degraded_reason
                if not err:
                    err = str(reason or self.startup_issue or "audit issue")
                if not self._key:
                    return {"ok": False, "error": "hmac key unavailable"}
                try:
                    file_size = self.path.stat().st_size if self.path.exists() else 0
                except OSError:
                    file_size = 0
                anchor = audit_integrity.read_anchor(self.ws)
                base, berr = _select_trusted_baseline(records, self._key, anchor, file_size)
                if base is None:
                    return {"ok": False, "error": berr or "cannot establish trusted baseline"}
                try:
                    base_seq = int(base["seq"])
                    base_hash = str(base["hash"])
                    base_count = int(base["count"])
                    base_offset = int(base["offset"])
                except Exception:
                    return {"ok": False, "error": "trusted baseline invalid"}
                prev_accs, prev, perr = self._prev_acceptances_locked(anchor)
                if perr:
                    return {"ok": False, "error": perr}
                if prev_accs is None:
                    prev_accs = []
                if prev is not None:
                    try:
                        if (base_seq < int(prev.get("seq", 0))
                                or base_count < int(prev.get("count", 0))
                                or base_offset < int(prev.get("offset", 0))):
                            return {"ok": False,
                                    "error": "accepted baseline cannot move backwards"}
                    except Exception:
                        return {"ok": False, "error": "accepted baseline invalid"}
                # 弹窗展示的基线必须与落盘基线一致（防停留期间追加/篡改）
                if any(exp[k] != base[k] for k in (
                        "seq", "hash", "count", "offset", "history_sha256")):
                    return {"ok": False,
                            "error": "audit log changed while confirming; please confirm again"}

                # SQLite 镜像若在基线之后还有旧行：先完整备份，再在事务里删掉；
                # 锚点写失败会回滚，避免“库已裁剪但确认失败”的非原子状态。
                extra: list[dict] = []
                all_db: list[dict] = []
                read_db = self.db
                tmp_db = None
                if read_db is None and lh_db.db_path(self.ws).exists():
                    try:
                        tmp_db = lh_db.connect(self.ws)
                        read_db = tmp_db
                    except Exception as e:
                        error_log.swallow("audit_log.accept_issue.open_db", e)
                if read_db is not None:
                    try:
                        all_db = lh_db.all_audit(read_db)
                        for r in all_db:
                            try:
                                if int(r.get("seq", 0) or 0) > base_seq:
                                    extra.append(r)
                            except Exception:
                                extra.append(r)
                    except Exception as e:
                        return {"ok": False,
                                "error": f"sqlite read failed: {type(e).__name__}: {str(e)[:120]}"}
                    finally:
                        if tmp_db is not None:
                            try:
                                tmp_db.close()
                            except Exception as e:
                                error_log.swallow("audit_log.accept_issue.close_db", e)
                db_hist = _db_history_digest(all_db, base_seq, full=True)
                evidence = ""
                if extra:
                    try:
                        d = audit_integrity.state_dir(self.ws) / "accepted_evidence"
                        d.mkdir(parents=True, exist_ok=True)
                        evp = d / f"{time.time_ns()}-{os.getpid()}.json"
                        payload = {"at": round(time.time(), 3),
                                   "reason": err[:300],
                                   "baseline_seq": base_seq, "rows": extra}
                        audit_integrity._atomic_write_fsync(
                            evp, json.dumps(payload, ensure_ascii=False, default=str),
                            mode=0o600)
                        evidence = str(evp)
                    except Exception as e:
                        return {"ok": False,
                                "error": f"evidence backup failed: {type(e).__name__}: {str(e)[:120]}"}

                item = {"v": 1, "at": round(time.time(), 3), "by": "user",
                        "seq": base_seq, "hash": base_hash, "count": base_count,
                        "offset": base_offset, "trusted": str(base.get("trusted") or ""),
                        "history_sha256": str(base.get("history_sha256") or ""),
                        "db_history_sha256": db_hist,
                        "digest_v": 2,
                        "reason": err[:300]}
                if extra:
                    item["db_trimmed"] = len(extra)
                    item["evidence"] = evidence
                accs = (list(prev_accs) + [item])[-20:]
                hf = 1
                if isinstance(anchor, dict):
                    try:
                        ok_a, _ = audit_integrity.verify_anchor(anchor, self._key)
                        if ok_a:
                            hf = max(1, int(anchor.get("hmac_from") or 1))
                    except Exception:
                        hf = 1
                new_hmac_from = min(hf, base_seq + 1)
                db_mutated = False
                try:
                    if self.db is not None and extra:
                        self.db.execute(
                            "DELETE FROM audit_events WHERE seq > ?", (base_seq,))
                        db_mutated = True
                    audit_integrity.write_anchor(
                        self.ws, seq=base_seq, hash_=base_hash,
                        hmac_from=new_hmac_from, key=self._key,
                        legacy_backfill=self._legacy_backfill or None,
                        acceptances=accs)
                    if db_mutated:
                        self.db.commit()
                except Exception as e:
                    if self.db is not None:
                        try:
                            self.db.rollback()
                        except Exception as e2:
                            error_log.swallow("audit_log.accept_issue.rollback", e2)
                    return {"ok": False,
                            "error": f"anchor/sqlite commit failed: {type(e).__name__}: {str(e)[:120]}"}

                v2 = verify_chain(self.ws)
                if not v2.get("ok"):
                    self._anchor_broken = True
                    self._mark_degraded(
                        f"accepted baseline verification failed: {v2.get('error', '')}")
                    return {"ok": False,
                            "error": str(v2.get("error") or "verification failed after baseline")}

                self._accepted_issues = audit_integrity._clean_acceptances(accs)
                self._hmac_from = new_hmac_from
                self._seq, self._prev = base_seq, base_hash
                self._anchor_broken = False
                self.degraded = False
                self.degraded_reason = ""
                self.startup_issue = ""
                try:
                    st = self.path.stat()
                    self._disk_sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                except OSError:
                    self._disk_sig = None
                return {"ok": True, "accepted_issue": item, "verify": v2}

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

    与 AuditLogger.log() 共用审计文件锁，避免读到「JSONL 已写、SQLite 未提交」的
    双写中间态而误报链损坏。不修改任何文件；返回
    {"ok", "count", "error", "anchored", "hmac", "anchor_seq"}。
    """
    ws = Path(ws).resolve()
    lock = _verify_chain_lock(ws)
    if lock is None:
        return _verify_chain_body(ws)
    try:
        lock.__enter__()
    except Exception as e:
        error_log.swallow("audit_log.verify_chain.lock", e)
        return _verify_chain_body(ws)
    try:
        return _verify_chain_body(ws)
    finally:
        try:
            lock.__exit__(None, None, None)
        except Exception as e:
            error_log.swallow("audit_log.verify_chain.unlock", e)


def _verify_chain_lock(ws: Path) -> Any:
    """返回与写入端相同的审计文件锁；仅在锁文件已存在时加锁（只读不新建文件）。"""
    jsonl_path = ws / "audit" / "events.jsonl"
    lock_path = Path(str(jsonl_path.resolve()) + ".lock")
    if not lock_path.is_file():
        return None
    try:
        return _audit_file_lock(jsonl_path)
    except Exception as e:
        error_log.swallow("audit_log._verify_chain_lock", e)
        return None


def _verify_chain_body(ws: Path) -> dict:
    ws = Path(ws).resolve()
    result: dict[str, Any] = {"ok": False, "count": 0, "error": "",
                              "anchored": False, "hmac": False, "anchor_seq": 0,
                              "legacy_backfilled": {}, "accepted_issue": {}}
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
        max_seq = 0
        for _r in records:
            try:
                max_seq = max(max_seq, int(_r.get("seq", 0) or 0))
            except Exception:
                continue
        hmac_from = None
        accepted: dict | None = None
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
            accepted, acc_err = _acceptance_baseline(anchor)
            if acc_err:
                result["error"] = acc_err
                return result
            if accepted is not None:
                result["accepted_issue"] = dict(accepted)
            result["anchored"] = True

        base_seq = 0
        base_hash = "0" * 64
        base_count = 0
        jsonl_tail: list[dict] = records
        if accepted is not None:
            try:
                base_seq = int(accepted.get("seq", 0) or 0)
                base_hash = str(accepted.get("hash") or "0" * 64)
                base_count = int(accepted.get("count", 0) or 0)
            except Exception:
                result["error"] = "accepted baseline invalid"
                return result
            if base_count < 0 or base_count > len(records):
                result["error"] = (f"jsonl accepted history truncated: "
                                   f"{len(records)} records < accepted count {base_count}")
                return result
            # 确认时记录的历史 JSONL 条数之后才是新链（旧尾部伪造/无签名行整段跳过）
            jsonl_tail = records[base_count:]

        # 1) JSONL 自身的链（已确认基线之前跳过；之后强校验）
        if accepted is not None:
            ok, err = _verify_jsonl_after(records, key, hmac_from, accepted)
        else:
            ok, err = _verify_records(records, "jsonl", key, hmac_from)
        if not ok:
            result["error"] = err
            return result
        if records:
            result["hmac"] = any(isinstance(r, dict) and r.get("hmac") for r in records)

        # 2) SQLite 镜像自身的链（已确认基线之前跳过）
        db_records: list[dict] = []
        db_columns: list[tuple[int, str, str]] = []
        if lh_db.db_path(ws).exists():
            try:
                conn = lh_db.connect(ws)
                try:
                    db_records = lh_db.all_audit(conn)
                    db_columns = lh_db.audit_mirror_columns(conn)
                finally:
                    try:
                        conn.close()
                    except Exception as e:
                        error_log.swallow("audit_log.verify_chain.close", e)
            except Exception as e:
                error_log.report_error("audit", "verify_db", e, level="error")
                result["error"] = f"sqlite read failed: {type(e).__name__}: {str(e)[:120]}"
                return result
        # 2b) data_json 是镜像的派生列：必须与权威 raw_json 的 data 字段一致，
        # 篡改 data_json（即使 raw/哈希未变）也要报出来。
        for _seq, _dj, _raw in db_columns:
            if not _raw:
                continue
            try:
                _rec = json.loads(_raw)
            except Exception:
                continue
            if not isinstance(_rec, dict):
                continue
            try:
                _got_data = json.loads(_dj) if _dj else {}
            except Exception:
                result["error"] = f"sqlite data_json invalid at seq {_seq}"
                return result
            _exp_data = _rec.get("data")
            if _exp_data is None:
                _exp_data = {}
            try:
                _exp_s = json.dumps(_exp_data, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), default=str)
                _got_s = json.dumps(_got_data, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), default=str)
            except Exception:
                continue
            if _exp_s != _got_s:
                result["error"] = f"sqlite data_json mismatch at seq {_seq}"
                return result
        if accepted is not None:
            try:
                _dv = int(accepted.get("digest_v", 1) or 1)
            except Exception:
                _dv = 1
            db_old_digest = _db_history_digest(db_records, base_seq, full=(_dv >= 2))
            if db_old_digest != str(accepted.get("db_history_sha256") or ""):
                result["error"] = "sqlite accepted history modified"
                return result
            db_tail = _records_after(db_records, base_seq)
            ok, err = _verify_records_tail(db_tail, "sqlite", key, hmac_from,
                                           base_seq, base_hash)
            if not ok:
                result["error"] = err
                return result
        else:
            db_tail = db_records
            if db_records:
                ok, err = _verify_records(db_records, "sqlite", key, hmac_from)
                if not ok:
                    result["error"] = err
                    return result

        # 3) 双写一致性：确认基线之后两份必须逐条对齐（不静默偏向 SQLite）
        if len(jsonl_tail) != len(db_tail):
            result["error"] = (f"sqlite/jsonl mismatch: jsonl={len(jsonl_tail)} "
                               f"sqlite={len(db_tail)}")
            return result
        for i, (jr, sr) in enumerate(zip(jsonl_tail, db_tail), 1):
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
            if accepted is not None:
                if aseq < base_seq:
                    result["error"] = "anchor below accepted baseline"
                    return result
                if aseq == base_seq:
                    # 基线本身由签名锚点承载（旧锚点或已验证链尾），无需依赖旧 JSONL 行
                    if ahash != base_hash:
                        result["error"] = f"anchor mismatch at seq {aseq}"
                        return result
                else:
                    rec = None
                    for _r in jsonl_tail:
                        try:
                            if int(_r.get("seq", -1)) == aseq:
                                rec = _r
                                break
                        except Exception:
                            continue
                    if rec is None:
                        result["error"] = f"anchor mismatch at seq {aseq}"
                        return result
                    if str(rec.get("hash") or "") != ahash:
                        result["error"] = f"anchor mismatch at seq {aseq}"
                        return result
            else:
                if aseq > max_seq:
                    result["error"] = (f"tail truncated or rolled back: anchor seq {aseq} "
                                       f"> chain last seq {max_seq}")
                    return result
                if aseq > 0:
                    rec = None
                    for _r in records:
                        try:
                            if int(_r.get("seq", -1)) == aseq:
                                rec = _r
                                break
                        except Exception:
                            continue
                    if rec is None:
                        result["error"] = f"anchor mismatch at seq {aseq}"
                        return result
                    if str(rec.get("hash") or "") != ahash:
                        result["error"] = f"anchor mismatch at seq {aseq}"
                        return result

        legacy_bf = _normalize_backfill(anchor.get("legacy_backfill")) if anchor else {}
        if not legacy_bf and accepted is None:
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
