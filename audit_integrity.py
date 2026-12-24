"""audit_integrity.py — 审计链的外部锚定、HMAC 密钥与签名辅助。

设计边界：
  * 锚点（最新 seq/hash/hmac_from）放在 data/ 之外的应用状态目录：
    生产环境在 app_paths.user_dir()/audit_state/<workspace-hash>/，
    默认工作区共用；自定义/测试工作区放在 workspace 同级的隐藏目录。
    锚点文件 0600，写入走原子替换；带 HMAC 签名，防止只改 data/ 或篡改锚点。
  * HMAC 密钥：macOS 默认放系统钥匙串（service=com.localharness.audit-hmac）；
    其它平台或钥匙串不可用时回退到状态目录下 0600 的 hmac.key。
    测试/自定义可用 HARNESS_AUDIT_STATE_DIR 隔离状态目录（此时不使用钥匙串）。
  * 剩余边界：攻击者若同时完全控制当前用户账户、钥匙串/密钥文件与锚点目录，
    仍可重算整条链；这是本机完整性自检能到达的上限，不是防同用户的绝对隔离。
"""
from __future__ import annotations

import hashlib
import hmac as _hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import app_paths
import error_log
from atomic_write import replace_with_retry

ANCHOR_VERSION = 2
KEYCHAIN_SERVICE = "com.localharness.audit-hmac"
KEYCHAIN_ACCOUNT = "audit-hmac-v1"
_KEY_HEX_LEN = 64


def _ws_tag(ws: Path) -> str:
    return hashlib.sha256(str(Path(ws).resolve()).encode("utf-8")).hexdigest()[:16]


def _is_prod_ws(ws: Path) -> bool:
    """当前 workspace 是否属于默认数据区（生产运行），而非测试/临时工作区。"""
    try:
        r = Path(ws).resolve()
        ud = app_paths.user_dir().resolve()
        if r == ud or ud in r.parents:
            return True
        try:
            if r == app_paths.data_dir().resolve():
                return True
        except Exception as e:
            error_log.swallow("audit_integrity._is_prod_ws", e)
        if not app_paths.is_frozen():
            try:
                if r == (Path(__file__).resolve().parent / "data").resolve():
                    return True
            except Exception as e:
                error_log.swallow("audit_integrity._is_prod_ws", e)
    except Exception as e:
        error_log.swallow("audit_integrity._is_prod_ws", e)
    return False


def state_dir(ws: Path) -> Path:
    """锚点/密钥状态目录（一定在 data/ 之外）。测试可通过环境变量覆盖。"""
    ws_r = Path(ws).resolve()
    override = os.environ.get("HARNESS_AUDIT_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve() / _ws_tag(ws_r)
    tag = _ws_tag(ws_r)
    if _is_prod_ws(ws_r):
        return app_paths.user_dir().resolve() / "audit_state" / tag
    # 自定义/测试工作区：同级隐藏目录，仍满足“在 workspace(data/) 之外”
    return ws_r.parent / f".lh-audit-state-{tag}"


def anchor_path(ws: Path) -> Path:
    return state_dir(ws) / "anchor.json"


def key_file_path(ws: Path) -> Path:
    return state_dir(ws) / "hmac.key"


def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass


def _atomic_write_fsync(path: Path, text: str, mode: int = 0o600) -> None:
    """掉电一致性更好的原子写：temp 写入 + fsync + 原子替换 + fsync 目录（尽力）。"""
    path = Path(path)
    _ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        replace_with_retry(tmp, path)
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as e:
            error_log.swallow("audit_integrity._atomic_write_fsync", e)
        raise


def _valid_key_hex(value: str) -> str:
    s = (value or "").strip()
    if len(s) != _KEY_HEX_LEN:
        return ""
    try:
        bytes.fromhex(s)
    except ValueError:
        return ""
    return s.lower()


# ---------------------------------------------------------------- key store
def _use_keychain(ws: Path) -> bool:
    if os.environ.get("HARNESS_AUDIT_STATE_DIR", "").strip():
        return False     # 测试/隔离环境：确定性使用状态目录
    if sys.platform != "darwin":
        return False
    if os.environ.get("HARNESS_AUDIT_KEYCHAIN", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if not _is_prod_ws(ws):
        return False
    return os.path.isfile("/usr/bin/security") and os.access("/usr/bin/security", os.X_OK)


def _keychain_get() -> str:
    try:
        r = subprocess.run(
            ["/usr/bin/security", "find-generic-password",
             "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=5)
    except Exception:
        return ""
    return _valid_key_hex(r.stdout) if r.returncode == 0 else ""


def _keychain_set(hex_key: str) -> bool:
    # 不在 argv 里传密钥（同用户 ps 可短暂看到）：-w 作为最后一个选项时
    # security 会从 stdin 读取密码并二次确认；提示文本走 stderr。
    try:
        r = subprocess.run(
            ["/usr/bin/security", "add-generic-password",
             "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT,
             "-U", "-w"],
            input=f"{hex_key}\n{hex_key}\n",
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            text=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _read_key_file(path: Path) -> str:
    try:
        if path.is_file():
            return _valid_key_hex(path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    return ""


def load_or_create_key(ws: Path, *, allow_create: bool = True) -> bytes:
    """读取（或首次创建）当前用户的审计 HMAC 密钥；失败返回 b""。"""
    ws_r = Path(ws).resolve()
    use_kc = _use_keychain(ws_r)
    if use_kc:
        hex_key = _keychain_get()
        if hex_key:
            return bytes.fromhex(hex_key)
        if not allow_create:
            # 钥匙串里没有：再看状态目录里是否存过回退密钥
            hex_key = _read_key_file(key_file_path(ws_r))
            return bytes.fromhex(hex_key) if hex_key else b""
        hex_key = secrets.token_hex(32)
        if _keychain_set(hex_key):
            return bytes.fromhex(hex_key)
        # 钥匙串写入失败：回退到状态目录文件
    kp = key_file_path(ws_r)
    hex_key = _read_key_file(kp)
    if hex_key:
        return bytes.fromhex(hex_key)
    if not allow_create:
        return b""
    hex_key = secrets.token_hex(32)
    try:
        _atomic_write_fsync(kp, hex_key + "\n", mode=0o600)
    except Exception as e:
        error_log.report_error("audit", "write_hmac_key", e, level="error")
        return b""
    return bytes.fromhex(hex_key)


def load_key(ws: Path) -> bytes:
    """只读读取密钥，绝不创建（用于校验：密钥缺失必须报错而不是换个新密钥）。"""
    return load_or_create_key(ws, allow_create=False)


def key_exists(ws: Path) -> bool:
    """只读判断 HMAC 密钥是否已存在（区分首次迁移与锚点被删）。"""
    ws_r = Path(ws).resolve()
    if _use_keychain(ws_r) and _keychain_get():
        return True
    return bool(_read_key_file(key_file_path(ws_r)))


def key_fingerprint(key: bytes) -> str:
    if not key:
        return ""
    return hashlib.sha256(key).hexdigest()[:16]


# ---------------------------------------------------------------- record hash
def canonical_record(rec: dict) -> str:
    """哈希/HMAC 的规范载荷：排除 hash 与 hmac 字段本身。"""
    body = {k: v for k, v in rec.items() if k not in ("hash", "hmac")}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def record_hash(rec: dict) -> str:
    return hashlib.sha256(canonical_record(rec).encode("utf-8")).hexdigest()


def record_hmac(rec: dict, key: bytes) -> str:
    if not key:
        return ""
    return _hmac.new(key, canonical_record(rec).encode("utf-8"),
                     hashlib.sha256).hexdigest()


def verify_hmac(rec: dict, key: bytes) -> bool:
    got = str(rec.get("hmac") or "")
    if not got or not key:
        return False
    expect = record_hmac(rec, key)
    try:
        return _hmac.compare_digest(got, expect)
    except Exception:
        return False


# ---------------------------------------------------------------- anchor
def _anchor_payload(anchor: dict) -> str:
    body = {k: v for k, v in anchor.items() if k != "mac"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def read_anchor(ws: Path) -> dict | None:
    p = anchor_path(ws)
    try:
        if not p.is_file():
            return None
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception as e:
        error_log.swallow("audit_integrity.read_anchor", e)
        return None


def anchor_mac(anchor: dict, key: bytes) -> str:
    if not key:
        return ""
    return _hmac.new(key, _anchor_payload(anchor).encode("utf-8"),
                     hashlib.sha256).hexdigest()


def verify_anchor(anchor: dict, key: bytes) -> tuple[bool, str]:
    """校验锚点结构、密钥指纹与 HMAC 签名。"""
    if not isinstance(anchor, dict):
        return False, "anchor invalid"
    try:
        seq = int(anchor.get("seq", -1))
    except Exception:
        return False, "anchor seq invalid"
    if seq < 0:
        return False, "anchor seq invalid"
    h = str(anchor.get("hash") or "")
    if seq > 0 and len(h) != 64:
        return False, "anchor hash invalid"
    fp = str(anchor.get("key_fp") or "")
    got_mac = str(anchor.get("mac") or "")
    if got_mac:
        if not key:
            return False, "hmac key unavailable for anchor"
        if fp and fp != key_fingerprint(key):
            return False, "anchor key fingerprint mismatch"
        expect = anchor_mac(anchor, key)
        try:
            ok = _hmac.compare_digest(got_mac, expect)
        except Exception:
            ok = False
        if not ok:
            return False, "anchor mac mismatch"
    else:
        # 新版本锚点必带 mac；没有 mac 的锚点只可能是异常/伪造（fail-closed）
        return False, "anchor missing mac"
    return True, ""


def _clean_acceptances(items: object) -> list[dict]:
    """规范化用户确认过的历史异常基线；只保留结构完整的最近 20 条。"""
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for it in items[-20:]:
        if not isinstance(it, dict):
            continue
        try:
            seq = int(it.get("seq", -1))
        except Exception:
            continue
        h = str(it.get("hash") or "")
        if seq < 0 or len(h) != 64 or any(c not in "0123456789abcdefABCDEF" for c in h):
            continue
        try:
            cnt = int(it.get("count", -1))
            off = int(it.get("offset", -1))
        except Exception:
            continue
        jh = str(it.get("history_sha256") or "")
        dh = str(it.get("db_history_sha256") or "")
        if (cnt < 0 or off < 0 or len(jh) != 64 or len(dh) != 64
                or any(c not in "0123456789abcdefABCDEF" for c in jh + dh)):
            continue
        try:
            dv = int(it.get("digest_v", 1) or 1)
        except Exception:
            dv = 1
        if dv not in (1, 2):
            dv = 1
        clean = {"v": 1, "seq": seq, "hash": h, "count": cnt, "offset": off,
                 "history_sha256": jh, "db_history_sha256": dh}
        if dv >= 2:
            clean["digest_v"] = dv
        try:
            clean["at"] = round(float(it.get("at") or 0), 3)
        except Exception:
            clean["at"] = 0.0
        if str(it.get("by") or ""):
            clean["by"] = str(it.get("by"))[:32]
        tr = str(it.get("trusted") or "")
        if tr:
            clean["trusted"] = tr[:32]
        reason = str(it.get("reason") or "")[:300]
        if reason:
            clean["reason"] = reason
        try:
            trimmed = max(0, int(it.get("db_trimmed", 0) or 0))
        except Exception:
            trimmed = 0
        if trimmed:
            clean["db_trimmed"] = trimmed
        if str(it.get("evidence") or ""):
            clean["evidence"] = str(it.get("evidence"))[:500]
        out.append(clean)
    return out


def write_anchor(ws: Path, *, seq: int, hash_: str, hmac_from: int,
                 key: bytes, legacy_backfill: dict | None = None,
                 acceptances: list[dict] | None = None) -> Path:
    """原子写入锚点并签名。失败会抛异常（调用方标记降级）。

    legacy_backfill：一次性旧版补签的持久标记（含 count/seq_first/seq_last/at）。
    只要它出现在签名锚点里，后续启动就不再允许自动补签（避免长期信任
    任意新增的无签名记录）；该标记用于保留补签历史与一次性提示，校验通过后
    GUI 不再持续显示“含补签”。

    acceptances：用户显式确认过的历史异常基线（``seq``/``hash`` 为跳过校验的
    历史段落终点；后续仍强校验）。不传时自动保留当前锚点里的记录，避免普通写入
    把用户确认弄丢。锚点整体带 HMAC 签名，旧日志与原始事件不被改写。
    """
    p = anchor_path(ws)
    _ensure_dir(p.parent)
    if acceptances is None:
        try:
            old = read_anchor(ws)
            if isinstance(old, dict) and isinstance(old.get("accepted_issues"), list):
                acceptances = old.get("accepted_issues")
        except Exception as e:
            error_log.swallow("audit_integrity.write_anchor.acceptances", e)
            acceptances = None
    anchor = {
        "v": ANCHOR_VERSION,
        "seq": int(seq),
        "hash": str(hash_ or ""),
        "hmac_from": int(hmac_from or 1),
        "key_fp": key_fingerprint(key),
        "updated_at": round(time.time(), 3),
    }
    acc = _clean_acceptances(acceptances)
    if acc:
        anchor["accepted_issues"] = acc
    if isinstance(legacy_backfill, dict):
        try:
            cnt = int(legacy_backfill.get("count", 0) or 0)
        except Exception:
            cnt = 0
        if cnt > 0:
            try:
                first = int(legacy_backfill.get("seq_first", 0) or 0)
                last = int(legacy_backfill.get("seq_last", 0) or 0)
            except Exception:
                first, last = 0, 0
            at = legacy_backfill.get("at")
            if not isinstance(at, (int, float)):
                at = anchor["updated_at"]
            anchor["legacy_backfill"] = {
                "count": cnt,
                "seq_first": first,
                "seq_last": last,
                "at": round(float(at), 3),
            }
    if key:
        anchor["mac"] = anchor_mac(anchor, key)
    text = json.dumps(anchor, ensure_ascii=False, sort_keys=True)
    _atomic_write_fsync(p, text + "\n", mode=0o600)
    return p
