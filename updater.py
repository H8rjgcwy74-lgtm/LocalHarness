"""updater.py — 基于 GitHub 分支的标准更新流程（检查 / 下载校验 / 暂存 / 外部更新器替换）。

设计要点：
  * 只从固定的官方仓库读取，目标固定到具体 commit SHA，不跟随移动的分支；
  * 下载源码归档后做大小、压缩包结构、路径穿越、链接、必需文件与版本校验；
  * 真正替换前先暂存；替换在独立的外部更新器进程里完成，主进程优雅退出；
  * 源码更新只覆盖归档里的文件（被覆盖/删除的旧文件先备份），保留 .venv/.env/data 等；
  * macOS 打包应用（有源码目录 + .venv + PyInstaller）先更新源码，再用新源码重新打包，
    最后原子切换 .app 并保留上一版；失败时回滚源码/应用并重新启动旧版；
  * 本模块顶层只依赖标准库 + app_meta，便于被复制到用户数据目录后作为独立更新器运行。
"""
from __future__ import annotations

import argparse
import base64
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import app_meta

USER_AGENT = f"LocalHarness/{app_meta.APP_VERSION}"
API_BASE = "https://api.github.com"
ARCHIVE_BASE = f"https://github.com/{app_meta.REPO}/archive"
RAW_BASE = f"https://raw.githubusercontent.com/{app_meta.REPO}"
MAX_ARCHIVE_BYTES = 120 * 1024 * 1024
MAX_EXTRACT_BYTES = 400 * 1024 * 1024
MAX_API_BYTES = 8 * 1024 * 1024
API_HOSTS = ("api.github.com",)
ARCHIVE_HOSTS = ("github.com", "codeload.github.com")
MAX_EXTRACT_FILES = 8000
PROTECTED_TOP = {".git", ".venv", "data", "build", "dist", ".pyi_cache",
                 ".tools", "__pycache__", ".env"}
REQUIRED_FILES = ("app_meta.py", "harness_gui.py", "splash.py", "updater.py",
                  "build_app.py")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class UpdateError(Exception):
    """带可本地化错误码的更新异常。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = str(code or "unknown")
        self.detail = str(detail or "")


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _swallow(context: str, exc: BaseException) -> None:
    """独立更新器没有 error_log 时的降级记录（写 stderr，不静默吞掉）。"""
    if isinstance(exc, FileNotFoundError):
        return
    try:
        sys.stderr.write(f"[updater] {context}: {type(exc).__name__}: {exc}\n")
    except Exception as e:
        _ = e


class _Logger:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else None
        self._fh = None
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._fh = open(self.path, "a", encoding="utf-8")
                if os.name != "nt":
                    try:
                        os.chmod(self.path, 0o600)
                    except OSError as e2:
                        _swallow("chmod log", e2)
            except OSError as e:
                _swallow("open log", e)
                self._fh = None

    def log(self, message: str) -> None:
        line = f"[{_now_iso()}] {message}"
        if self._fh is not None:
            try:
                self._fh.write(line + "\n")
                self._fh.flush()
            except OSError as e:
                _swallow("write log", e)
        else:
            try:
                sys.stderr.write(line + "\n")
            except Exception as e:
                _ = e

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError as e:
                _swallow("close log", e)
            self._fh = None


# ---------------------------------------------------------------------------
# 当前构建信息 / 版本比较
# ---------------------------------------------------------------------------

def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def _valid_source_root(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        p = Path(path).expanduser()
        return (p.is_dir() and (p / "harness_gui.py").is_file()
                and (p / "build_app.py").is_file() and (p / "updater.py").is_file())
    except OSError:
        return False


def _frozen_app_path() -> Path | None:
    p = Path(sys.executable).resolve()
    for parent in (p, *p.parents):
        if parent.suffix.lower() == ".app":
            return parent
    return None


def _read_resource_build_info() -> dict:
    if not _is_frozen():
        return {}
    p = Path(getattr(sys, "_MEIPASS")) / "build_info.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        _swallow("read build_info", e)
        return {}


def _git(root: Path, *args: str, timeout: float = 4.0) -> str:
    if not (root / ".git").exists():
        return ""
    try:
        r = subprocess.run(["git", "-C", str(root), *args],
                           capture_output=True, timeout=timeout)
        from win_text import decode_output
        return decode_output(r.stdout).strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError) as e:
        _swallow("git", e)
        return ""


def _venv_python(root: Path) -> Path | None:
    cand = (root / ".venv" / "Scripts" / "python.exe") if os.name == "nt" \
        else (root / ".venv" / "bin" / "python")
    try:
        return cand if cand.is_file() else None
    except OSError:
        return None


def _venv_pyinstaller(root: Path) -> Path | None:
    cand = (root / ".venv" / "Scripts" / "pyinstaller.exe") if os.name == "nt" \
        else (root / ".venv" / "bin" / "pyinstaller")
    try:
        return cand if cand.is_file() else None
    except OSError:
        return None


def source_metadata(root: str | Path) -> dict:
    """源码目录的版本/提交元数据：优先 git；工作区被更新器改脏时用 build_info.json。"""
    root = Path(root)
    git_commit = _git(root, "rev-parse", "HEAD")
    git_tree = _git(root, "rev-parse", "HEAD^{tree}")
    ts_raw = _git(root, "log", "-1", "--format=%ct")
    try:
        git_ts = int(ts_raw) if ts_raw else 0
    except ValueError:
        git_ts = 0
    dirty = bool(_git(root, "status", "--porcelain", "--untracked-files=no"))
    local_meta: dict = {}
    try:
        mp = root / "build_info.json"
        if mp.is_file():
            loaded = json.loads(mp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                local_meta = loaded
    except (OSError, ValueError) as e:
        _swallow("read source build_info", e)
    local_commit = str(local_meta.get("commit") or local_meta.get("sha") or "")
    use_local = bool(local_meta) and (dirty or not git_commit) and (
        bool(local_commit) or str(local_meta.get("tree") or ""))
    if use_local:
        commit = local_commit
        tree = str(local_meta.get("tree") or "")
        try:
            ts = int(local_meta.get("commit_ts") or local_meta.get("timestamp") or 0)
        except (TypeError, ValueError):
            ts = 0
    else:
        commit, tree, ts = git_commit, git_tree, git_ts
    return {
        "version": app_meta.APP_VERSION,
        "channel": str(local_meta.get("channel") or app_meta.APP_CHANNEL),
        "commit": commit, "tree": tree, "commit_ts": ts, "dirty": dirty,
    }


def current_build_info() -> dict:
    """收集当前运行实例的版本/commit/更新方式和可更新性。"""
    frozen = _is_frozen()
    build_info = _read_resource_build_info()
    if frozen:
        root = Path(__file__).resolve().parent
        app_path = _frozen_app_path()
        source_root_raw = str(build_info.get("source_root") or "").strip()
        source_root = Path(source_root_raw) if source_root_raw else None
        mode = "frozen_no_source"
        block = "no_source_root"
        worker_py = None
        if _valid_source_root(source_root):
            mode = "frozen_source"
            worker_py = _venv_python(source_root)
            if worker_py is None:
                block = "no_python"
            elif _venv_pyinstaller(source_root) is None:
                block = "no_build_tools"
            else:
                block = ""
        info = {
            "version": str(build_info.get("version") or app_meta.APP_VERSION),
            "channel": str(build_info.get("channel") or app_meta.APP_CHANNEL),
            "frozen": True,
            "app_path": str(app_path) if app_path else "",
            "app_exe": str(Path(sys.executable).resolve()),
            "source_root": str(source_root.resolve()) if source_root and _valid_source_root(source_root) else "",
            "mode": mode,
            "updatable": block == "",
            "update_block_reason": block,
            "worker_python": str(worker_py) if worker_py else "",
            "python": str(Path(sys.executable).resolve()),
            "commit": str(build_info.get("commit") or ""),
            "tree": str(build_info.get("tree") or ""),
            "git_head_ts": int(build_info.get("commit_ts") or 0),
            "dirty": False,
            "built_at": str(build_info.get("built_at") or ""),
        }
    else:
        root = Path(__file__).resolve().parent
        meta = source_metadata(root)
        py = Path(sys.executable)
        info = {
            "version": meta["version"],
            "channel": meta["channel"],
            "frozen": False,
            "app_path": "",
            "app_exe": "",
            "source_root": str(root.resolve()),
            "mode": "source",
            "updatable": True,
            "update_block_reason": "",
            "worker_python": str(py),
            "python": str(py),
            "commit": meta["commit"],
            "tree": meta["tree"],
            "git_head_ts": meta["commit_ts"],
            "dirty": meta["dirty"],
            "built_at": "",
        }
    return info


def parse_version(value: str) -> tuple | None:
    s = str(value or "").strip()
    if not s:
        return None
    s = s.lstrip("vV")
    core, sep, pre = s.partition("-")
    parts: list[int] = []
    for tok in core.split("."):
        m = re.match(r"^(\d+)", tok)
        if not m:
            return None
        parts.append(int(m.group(1)))
    while len(parts) < 3:
        parts.append(0)
    pre_parts: list[tuple[int, object]] = []
    if sep and pre:
        for tok in re.split(r"[._\-+]", pre):
            if not tok:
                continue
            if tok.isdigit():
                pre_parts.append((1, int(tok)))
            else:
                pre_parts.append((0, tok.lower()))
    # 同核心版本：正式版（pre_flag=1）高于预发布版（pre_flag=0）
    return (tuple(parts), 0 if sep and pre else 1, tuple(pre_parts))


def compare_versions(remote: str, local: str) -> int | None:
    """返回 1（remote 更新）/ 0（相同）/ -1（remote 更旧）/ None（无法解析）。"""
    a = parse_version(remote)
    b = parse_version(local)
    if a is None or b is None:
        return None
    if a == b:
        return 0
    return 1 if a > b else -1


def _relation(info: dict, remote_sha: str, remote_tree: str,
              remote_ts: int, remote_version: str) -> str:
    local_sha = str(info.get("commit") or "")
    local_tree = str(info.get("tree") or "")
    if local_sha and local_sha.lower() == remote_sha.lower():
        return "same"
    if local_tree and remote_tree and local_tree.lower() == remote_tree.lower():
        return "same"
    local_version = str(info.get("version") or "")
    if remote_version and local_version:
        cmp = compare_versions(remote_version, local_version)
        if cmp is not None and cmp != 0:
            return "newer" if cmp > 0 else "older"
        if cmp == 0:
            local_ts = int(info.get("git_head_ts") or 0)
            if local_ts and remote_ts:
                if local_ts > remote_ts + 1:
                    return "local_newer"
                if local_ts < remote_ts:
                    return "newer"
            if local_sha and remote_sha and local_sha.lower() != remote_sha.lower():
                return "newer"
            return "same"
    # 至少一边没有版本号：退回 commit / 时间比较
    if local_sha and remote_sha and local_sha.lower() != remote_sha.lower():
        local_ts = int(info.get("git_head_ts") or 0)
        if local_ts and remote_ts and local_ts > remote_ts + 1:
            return "local_newer"
        return "newer"
    return "unknown"


# ---------------------------------------------------------------------------
# GitHub 检查
# ---------------------------------------------------------------------------

def _check_url_host(url: str, allowed_hosts: tuple[str, ...] | set[str]) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        raise UpdateError("network", "only https URLs are allowed")
    if parts.username or parts.password:
        raise UpdateError("network", "credentials in URL are not allowed")
    if parts.port not in (None, 443):
        raise UpdateError("network", "non-standard port is not allowed")
    host = (parts.hostname or "").lower()
    allowed = {h.lower() for h in allowed_hosts}
    if host not in allowed:
        raise UpdateError("network", f"unexpected host: {host or '?'}")


class _RestrictedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """只跟随 HTTPS 同白名单主机的重定向，禁止 HTTPS→HTTP 降级与任意跳转。"""

    def __init__(self, allowed_hosts):
        super().__init__()
        self.allowed_hosts = tuple(sorted({h.lower() for h in allowed_hosts}))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _check_url_host(target, self.allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _open_url(req: urllib.request.Request, timeout: float, allowed_hosts):
    opener = urllib.request.build_opener(_RestrictedRedirectHandler(allowed_hosts))
    return opener.open(req, timeout=timeout)


def _http_get(url: str, timeout: float = 20.0) -> bytes:
    _check_url_host(url, API_HOSTS)
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json, text/plain, */*",
    })
    try:
        with _open_url(req, timeout, API_HOSTS) as r:
            data = r.read(MAX_API_BYTES + 1)
            if len(data) > MAX_API_BYTES:
                raise UpdateError("too_large", f"response exceeds {MAX_API_BYTES} bytes")
            return data
    except UpdateError:
        raise
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:200]
        except Exception as e2:
            _swallow("http error body", e2)
        if e.code in (403, 429) and ("rate limit" in body.lower() or
                                     e.headers.get("X-RateLimit-Remaining") == "0"):
            raise UpdateError("rate_limit", f"HTTP {e.code}") from e
        if e.code == 404:
            raise UpdateError("not_found", "HTTP 404") from e
        raise UpdateError("network", f"HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise UpdateError("network", f"{type(e).__name__}: {e}") from e


def _github_json(url: str, timeout: float = 20.0) -> dict:
    raw = _http_get(url, timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise UpdateError("bad_response", "invalid JSON") from e
    if not isinstance(data, dict):
        raise UpdateError("bad_response", "JSON root is not an object")
    return data


def _raw_text(url: str, timeout: float = 10.0) -> str:
    """读取仓库某个固定 commit 的文本文件。

    走 GitHub contents API（与分支检查同一主机，通常比 raw.githubusercontent 稳）；
    raw.githubusercontent 的 URL 会在这里翻译成 API 地址。
    """
    prefix = RAW_BASE + "/"
    if url.startswith(prefix):
        rest = url[len(prefix):]
        sha, _, path = rest.partition("/")
        if sha and path:
            api_url = f"{API_BASE}/repos/{app_meta.REPO}/contents/{path}?ref={sha}"
            data = _github_json(api_url, timeout=timeout)
            b64 = str(data.get("content") or "").replace("\n", "")
            if b64 and data.get("encoding") == "base64":
                try:
                    return base64.b64decode(b64).decode("utf-8", errors="replace")
                except (ValueError, TypeError) as e:
                    raise UpdateError("bad_response", "invalid base64 content") from e
            raise UpdateError("bad_response", "contents API returned no content")
    return _http_get(url, timeout=timeout).decode("utf-8", errors="replace")


def _parse_version_from_source(text: str) -> str:
    m = re.search(r"""APP_VERSION\s*=\s*["']([^"']+)["']""", text or "")
    if m:
        return m.group(1).strip()
    # 旧版本（app_meta.py 尚未入库时）从侧栏版本标签里提取，如 text="v1.0.5"
    m = re.search(r"""text\s*=\s*["']v(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)["']""", text or "")
    return m.group(1).strip() if m else ""


def check_branch(branch: str, info: dict | None = None, *,
                 fetch_json=None, fetch_text=None) -> dict:
    """检查单个分支（main / beta）。返回固定到 SHA 的更新状态。"""
    if branch not in app_meta.BRANCHES:
        raise UpdateError("bad_response", f"unknown branch: {branch}")
    info = info or current_build_info()
    fjson = fetch_json or _github_json
    ftext = fetch_text or _raw_text
    url = f"{API_BASE}/repos/{app_meta.REPO}/branches/{branch}"
    data = fjson(url)
    try:
        commit_obj = data["commit"]
        sha = str(commit_obj["sha"])
        nested = commit_obj.get("commit") or {}
        tree = str((nested.get("tree") or {}).get("sha") or "")
        message = str(nested.get("message") or "").splitlines()[0][:160]
        date = str((nested.get("committer") or {}).get("date")
                   or (nested.get("author") or {}).get("date") or "")
        html_url = str(commit_obj.get("html_url") or f"{app_meta.REPO_URL}/commit/{sha}")
    except (KeyError, TypeError) as e:
        raise UpdateError("bad_response", "unexpected branch JSON") from e
    if not _SHA_RE.match(sha):
        raise UpdateError("bad_response", "invalid commit SHA")
    if not _SHA_RE.match(tree):
        raise UpdateError("bad_response", "invalid commit tree SHA")
    remote_version = ""
    for rel in ("app_meta.py", "harness_gui.py"):
        try:
            raw = ftext(f"{RAW_BASE}/{sha}/{rel}")
            remote_version = _parse_version_from_source(raw)
        except UpdateError as e:
            if e.code != "not_found":
                _swallow("branch version metadata", e)
        if remote_version:
            break
    try:
        remote_ts = int(_dt.datetime.fromisoformat(
            date.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        remote_ts = 0
    relation = _relation(info, sha, tree, remote_ts, remote_version)
    return {
        "channel": branch,
        "branch": branch,
        "sha": sha,
        "short_sha": sha[:7],
        "tree": tree,
        "commit_ts": remote_ts,
        "date": date,
        "message": message,
        "url": html_url,
        "version": remote_version,
        "display_version": app_meta.display_version(remote_version) if remote_version else "",
        "relation": relation,
        "is_current_channel": branch == str(info.get("channel") or ""),
        "error": "",
        "error_detail": "",
    }


def check_all(info: dict | None = None, *, fetch_json=None, fetch_text=None) -> dict:
    """同时检查 main 与 beta；单分支失败只标在对应状态里，不吞掉另一分支结果。"""
    info = info or current_build_info()
    channels: dict[str, dict] = {}
    for branch in app_meta.BRANCHES:
        try:
            channels[branch] = check_branch(
                branch, info, fetch_json=fetch_json, fetch_text=fetch_text)
        except UpdateError as e:
            channels[branch] = {
                "channel": branch, "branch": branch, "sha": "", "short_sha": "",
                "tree": "", "commit_ts": 0, "date": "", "message": "", "url": app_meta.RELEASES_URL,
                "version": "", "display_version": "", "relation": "error",
                "is_current_channel": branch == str(info.get("channel") or ""),
                "error": e.code, "error_detail": e.detail,
            }
        except Exception as e:  # 网络/解析等意外：保留为可读错误，不崩 GUI
            channels[branch] = {
                "channel": branch, "branch": branch, "sha": "", "short_sha": "",
                "tree": "", "commit_ts": 0, "date": "", "message": "", "url": app_meta.RELEASES_URL,
                "version": "", "display_version": "", "relation": "error",
                "is_current_channel": branch == str(info.get("channel") or ""),
                "error": "unknown", "error_detail": f"{type(e).__name__}: {e}",
            }
    return {"current": info, "channels": channels, "checked_at": _now_iso()}


# ---------------------------------------------------------------------------
# 下载 / 校验 / 解压
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_to(url: str, dest: Path, *, progress=None, cancel=None,
                 opener=None, max_bytes: int = MAX_ARCHIVE_BYTES) -> str:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    if opener is None:
        _check_url_host(url, ARCHIVE_HOSTS)
        open_fn = lambda r, timeout=60: _open_url(r, timeout, ARCHIVE_HOSTS)
    else:
        open_fn = opener
    try:
        with open_fn(req, timeout=60) as resp, \
                open(part, "wb") as f:
            total = 0
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            got = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise UpdateError("cancelled", "download cancelled")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > max_bytes:
                    raise UpdateError("too_large", f"> {max_bytes} bytes")
                f.write(chunk)
                if progress:
                    try:
                        progress(min(99, int(got * 100 / total)) if total else -1)
                    except Exception as e:
                        _swallow("download progress", e)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError as e:
                _swallow("fsync archive", e)
        if got <= 0:
            raise UpdateError("download_failed", "empty response")
        os.replace(part, dest)
    except UpdateError:
        try:
            part.unlink(missing_ok=True)
        except OSError as e:
            _swallow("cleanup partial download", e)
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        try:
            part.unlink(missing_ok=True)
        except OSError as e2:
            _swallow("cleanup partial download", e2)
        raise UpdateError("download_failed", f"{type(e).__name__}: {e}") from e
    if progress:
        try:
            progress(100)
        except Exception as e:
            _swallow("download progress", e)
    return _sha256_file(dest)


def _git_object_sha(kind: bytes, data: bytes) -> bytes:
    h = hashlib.sha1()
    h.update(kind + b" " + str(len(data)).encode("ascii") + b"\0")
    h.update(data)
    return h.digest()


def _git_blob_sha(data: bytes) -> bytes:
    return _git_object_sha(b"blob", data)


def _git_blob_sha_file(path: Path, normalize: bool = False) -> bytes:
    if normalize:
        data = path.read_bytes()
        if b"\0" not in data:
            data = data.replace(b"\r\n", b"\n")
        return _git_blob_sha(data)
    size = path.stat().st_size
    h = hashlib.sha1()
    h.update(b"blob " + str(size).encode("ascii") + b"\0")
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.digest()


def _hash_tree_from_blobs(entries: dict[tuple[str, ...], tuple[str, bytes]]) -> str:
    """按 git tree 对象格式重建 tree SHA（条目为 {路径分段: (mode, blob_sha)}）。"""
    root: dict = {}
    for parts, (fmode, blob) in entries.items():
        node = root
        for part in parts[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                node[part] = nxt
            node = nxt
        node[parts[-1]] = (fmode, blob)

    def hash_node(node: dict) -> bytes:
        items = []
        for name, val in node.items():
            nb = name.encode("utf-8")
            if isinstance(val, dict):
                items.append((nb + b"/", b"40000", hash_node(val)))
            else:
                fmode, blob = val
                items.append((nb, fmode.encode("ascii"), blob))
        items.sort(key=lambda it: it[0])
        body = b"".join(mode + b" " + key.rstrip(b"/") + b"\0" + sha
                        for key, mode, sha in items)
        return _git_object_sha(b"tree", body)

    return hash_node(root).hex()


def _git_tree_sha_from_files(root: Path, mode_map: dict[tuple[str, ...], int],
                            normalize: bool = False) -> str:
    entries: dict[tuple[str, ...], tuple[str, bytes]] = {}
    for parts, mode in mode_map.items():
        p = root.joinpath(*parts)
        fmode = "100755" if (mode & 0o111) else "100644"
        entries[parts] = (fmode, _git_blob_sha_file(p, normalize=normalize))
    return _hash_tree_from_blobs(entries)


def tree_sha_for_files(files: dict[str, tuple[bytes, int]]) -> str:
    """由 {相对路径: (内容, 文件模式)} 计算 git tree SHA（供自检/测试使用）。"""
    entries: dict[tuple[str, ...], tuple[str, bytes]] = {}
    for rel, (data, mode) in files.items():
        parts = tuple(str(rel).replace("\\", "/").strip("/").split("/"))
        if not parts or any(not x or x == ".." for x in parts):
            raise ValueError(f"bad path: {rel}")
        fmode = "100755" if (int(mode) & 0o111) else "100644"
        entries[parts] = (fmode, _git_blob_sha(bytes(data)))
    return _hash_tree_from_blobs(entries)


def safe_extract_zip(zip_path: Path, dest_dir: Path, *,
                     max_files: int = MAX_EXTRACT_FILES,
                     max_bytes: int = MAX_EXTRACT_BYTES,
                     expected_tree: str = "") -> Path:
    """安全解压：拒绝路径穿越/符号链接/可疑卷路径；剥掉 GitHub 归档的顶层目录。

    expected_tree 非空时还会重建归档内容的 git tree SHA 并与固定提交的 tree 比对，
    把信任锚从 TLS/域名延伸到 commit tree（允许 gitattributes eol 导致的 CRLF/LF 等价）。
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        ok_zip = zipfile.is_zipfile(zip_path)
    except OSError as e:
        raise UpdateError("verify_failed", f"{type(e).__name__}: {e}") from e
    if not ok_zip:
        raise UpdateError("verify_failed", "not a valid zip archive")
    try:
        zf_ctx = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise UpdateError("verify_failed", f"{type(e).__name__}: {e}") from e
    with zf_ctx as zf:
        infos = zf.infolist()
        cleaned: list[tuple[zipfile.ZipInfo, tuple[str, ...], int]] = []
        for info in infos:
            raw = info.filename.replace("\\", "/")
            if not raw or raw.endswith("/"):
                # 仍然检查目录路径是否可疑
                pass
            if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
                raise UpdateError("unsafe_zip", f"absolute path: {raw[:120]}")
            parts = [p for p in raw.strip("/").split("/") if p not in ("", ".")]
            if any(p == ".." for p in parts):
                raise UpdateError("unsafe_zip", f"path traversal: {raw[:120]}")
            if not parts:
                continue
            if "__MACOSX" in parts:
                continue
            if ".git" in parts or parts == (".env",):
                raise UpdateError("unsafe_zip", f"forbidden path: {raw[:120]}")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise UpdateError("unsafe_zip", f"symlink entry: {raw[:120]}")
            cleaned.append((info, tuple(parts), mode))
        # 计算公共顶层目录（GitHub archive/<sha>.zip 会带一个顶层文件夹）
        nonempty = [parts for _, parts, _ in cleaned]
        common = ""
        if nonempty:
            first = nonempty[0][0]
            if all(p[0] == first for p in nonempty) and any(len(p) >= 2 for p in nonempty):
                common = first
        out_root = dest_dir / common if common else dest_dir
        out_root.mkdir(parents=True, exist_ok=True)
        out_resolved = out_root.resolve()
        files = 0
        total = 0
        seen: set[tuple[str, ...]] = set()
        mode_map: dict[tuple[str, ...], int] = {}
        for info, parts, mode in cleaned:
            rel_parts = parts[1:] if common and parts[0] == common else parts
            if not rel_parts:
                continue
            if ".git" in rel_parts or rel_parts == (".env",):
                raise UpdateError("unsafe_zip", f"forbidden path: {Path(*rel_parts)}")
            is_dir = info.filename.replace("\\", "/").endswith("/")
            rel = Path(*rel_parts)
            key = tuple(x.lower() for x in rel_parts) if os.name == "nt" else rel_parts
            if not is_dir and key in seen:
                raise UpdateError("unsafe_zip", f"duplicate entry: {rel}")
            if not is_dir:
                seen.add(key)
                if info.file_size and total + info.file_size > max_bytes:
                    raise UpdateError("too_large", "extracted content exceeds limit")
                files += 1
                if files > max_files:
                    raise UpdateError("too_large", "too many files in archive")
            target = out_root / rel
            # 解析后必须仍位于解压根内（防止符号链接祖先/异常条目）
            try:
                target_resolved = target.resolve()
                target_resolved.relative_to(out_resolved)
            except (OSError, ValueError) as e:
                raise UpdateError("unsafe_zip", f"path escapes staging: {rel}") from e
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            mode_map[rel_parts] = mode
            with zf.open(info) as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise UpdateError("too_large", "extracted content exceeds limit")
                    dst.write(chunk)
            perm = mode & 0o777
            if not perm:
                perm = 0o644
            elif perm & 0o111:
                perm |= 0o755
            try:
                os.chmod(target, perm)
            except OSError as e:
                _swallow("chmod extracted file", e)
        if expected_tree:
            exp = str(expected_tree).strip().lower()
            if not _SHA_RE.match(exp):
                raise UpdateError("verify_failed", "invalid expected tree SHA")
            try:
                got = _git_tree_sha_from_files(out_root, mode_map, normalize=False)
                if got.lower() != exp:
                    # git archive 会按 .gitattributes 的 eol 规则转换文本行尾；
                    # 对文本文件把 CRLF 还原成 LF 后再比对一次（二进制含 NUL 不转换）。
                    got_norm = _git_tree_sha_from_files(out_root, mode_map, normalize=True)
                    if got_norm.lower() != exp:
                        raise UpdateError(
                            "verify_failed",
                            f"archive content does not match commit tree "
                            f"({got_norm[:12]} != {exp[:12]})")
            except OSError as e:
                raise UpdateError("verify_failed", f"tree hash failed: {type(e).__name__}: {e}") from e
    return out_root


# ---------------------------------------------------------------------------
# 暂存（下载 + 校验）
# ---------------------------------------------------------------------------

def default_updates_dir() -> Path:
    override = os.environ.get("LOCAL_HARNESS_HOME")
    if override:
        base = Path(override).expanduser().resolve()
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / app_meta.APP_NAME
    elif sys.platform == "win32":
        base = (Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
                / app_meta.APP_NAME)
    else:
        base = Path.home() / ".local" / "share" / "LocalHarness"
    return base / "updates"


def _version_from_tree(root: Path) -> str:
    try:
        text = (root / "app_meta.py").read_text(encoding="utf-8")
        return _parse_version_from_source(text)
    except OSError:
        return ""


def _rmtree_retry(path: Path, attempts: int = 5, delay: float = 0.08) -> None:
    """Windows 上刚解压的文件可能被杀软/索引短暂占用，删除失败时重试几次。"""
    for i in range(max(1, attempts)):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError as e:
            if i + 1 >= attempts:
                _swallow("rmtree staging", e)
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(delay * (i + 1))


def prepare_update(channel: str, status: dict, info: dict | None = None, *,
                   updates_dir=None, progress=None, cancel=None,
                   opener=None, download_url=None) -> dict:
    """下载并暂存目标分支源码，校验后返回可供更新器使用的计划。"""
    info = info or current_build_info()
    if not info.get("updatable"):
        raise UpdateError(str(info.get("update_block_reason") or "not_updatable"), "")
    if channel not in app_meta.BRANCHES:
        raise UpdateError("bad_response", f"unknown channel: {channel}")
    if not isinstance(status, dict) or status.get("error"):
        code = str((status or {}).get("error") or "bad_response") if isinstance(status, dict) else "bad_response"
        raise UpdateError(code, str((status or {}).get("error_detail") or ""))
    sha = str(status.get("sha") or "")
    if not _SHA_RE.match(sha):
        raise UpdateError("bad_response", "missing or invalid target commit SHA")
    expected_tree = str(status.get("tree") or "")
    if not _SHA_RE.match(expected_tree):
        raise UpdateError("bad_response", "missing or invalid target tree SHA")
    updates_dir = Path(updates_dir) if updates_dir else default_updates_dir()
    downloads = updates_dir / "downloads"
    archive = downloads / f"{sha}.zip"
    if archive.exists():
        try:
            if not zipfile.is_zipfile(archive):
                archive.unlink(missing_ok=True)
        except OSError as e:
            _swallow("validate cached archive", e)
            try:
                archive.unlink(missing_ok=True)
            except OSError as e2:
                _swallow("remove bad archive", e2)
    if not archive.exists():
        url = download_url or f"{ARCHIVE_BASE}/{sha}.zip"
        archive_sha256 = _download_to(
            url, archive, progress=progress, cancel=cancel, opener=opener)
    else:
        archive_sha256 = _sha256_file(archive)
        if progress:
            try:
                progress(100)
            except Exception as e:
                _swallow("archive progress", e)
    if cancel is not None and cancel.is_set():
        raise UpdateError("cancelled", "cancelled")
    if progress:
        try:
            progress(-2)   # UI: 下载完成，正在校验/解压
        except Exception as e:
            _swallow("archive progress phase", e)
    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    staging_base = updates_dir / "staging" / f"{sha[:12]}-{stamp}"
    if staging_base.exists():
        _rmtree_retry(staging_base)
    staging_base.mkdir(parents=True, exist_ok=True)
    try:
        staged_root = safe_extract_zip(archive, staging_base,
                                       expected_tree=expected_tree)
        missing = [f for f in REQUIRED_FILES if not (staged_root / f).is_file()]
        if missing:
            raise UpdateError("verify_failed", "missing: " + ", ".join(missing))
        staged_version = _version_from_tree(staged_root)
        expected = str(status.get("version") or "")
        if expected and staged_version and staged_version != expected:
            raise UpdateError(
                "verify_failed",
                f"version mismatch: {staged_version} != {expected}")
        if staged_version:
            status = dict(status)
            status["version"] = staged_version
            status["display_version"] = app_meta.display_version(staged_version)
    except BaseException:
        _rmtree_retry(staging_base)
        raise
    source_root = str(info.get("source_root") or "")
    if source_root:
        try:
            source_root = str(Path(source_root).resolve())
        except OSError as e:
            _swallow("resolve source_root", e)
    kind = "source" if info.get("mode") == "source" else "frozen_source"
    plan = {
        "channel": channel,
        "sha": sha,
        "short_sha": sha[:7],
        "tree": str(status.get("tree") or ""),
        "commit_ts": int(status.get("commit_ts") or 0),
        "version": str(status.get("version") or ""),
        "display_version": str(status.get("display_version") or ""),
        "message": str(status.get("message") or ""),
        "archive": str(archive),
        "archive_sha256": archive_sha256,
        "staging": str(staged_root),
        "staging_base": str(staging_base),
        "target": source_root,
        "kind": kind,
        "app_path": str(info.get("app_path") or ""),
        "worker_python": str(info.get("worker_python") or ""),
        "from_version": str(info.get("version") or ""),
        "from_commit": str(info.get("commit") or ""),
        "updates_dir": str(updates_dir),
        "created_at": _now_iso(),
    }
    return plan


# ---------------------------------------------------------------------------
# 启动独立更新器进程
# ---------------------------------------------------------------------------

def relaunch_spec(info: dict) -> dict:
    """主进程退出后，更新器用来重新启动程序的命令（argv 列表，不经过 shell）。"""
    if info.get("mode") == "source":
        root = Path(info.get("source_root") or ".")
        py = str(info.get("python") or sys.executable)
        return {"argv": [py, str(root / "splash.py")], "cwd": str(root)}
    frozen = bool(info.get("frozen"))
    app = str(info.get("app_path") or "")
    if frozen and sys.platform == "darwin" and app:
        return {"argv": ["/usr/bin/open", "-na", app], "cwd": str(app)}
    exe = str(info.get("app_exe") or sys.executable)
    return {"argv": [exe], "cwd": str(Path(exe).parent)}


def _clean_child_env() -> dict:
    """打包版进程里会带 PyInstaller 的库搜索变量；启动外部 Python/open 前清掉，免得串库。"""
    env = dict(os.environ)
    for k in ("_MEIPASS2", "_PYI_ARCHIVE_FILE", "_PYI_APPLICATION_HOME_DIR",
              "_PYI_PARENT_PROCESS_LEVEL", "PYINSTALLER_RESET_ENVIRONMENT"):
        env.pop(k, None)
    meipass = str(getattr(sys, "_MEIPASS", "") or "")
    bundle = meipass
    if bundle:
        # onedir 的 _internal 上一级也是 bundle 内路径；用最末两级做匹配足够避免误删用户路径
        parts = Path(bundle).parts
        bundle = str(Path(*parts[-2:])) if len(parts) >= 2 else bundle
    if meipass or getattr(sys, "frozen", False):
        for key in ("DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH", "LD_LIBRARY_PATH"):
            raw = env.get(key)
            if not raw:
                continue
            kept = []
            for entry in raw.split(os.pathsep):
                if not entry:
                    continue
                if meipass and meipass in entry:
                    continue
                if bundle and bundle in entry and (getattr(sys, "frozen", False)
                                                   or "_internal" in entry):
                    continue
                kept.append(entry)
            if kept:
                env[key] = os.pathsep.join(kept)
            else:
                env.pop(key, None)
    return env


def _write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError as e:
            _swallow("chmod json temp", e)
    try:
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as e:
            _swallow("remove tmp json", e)
        raise


def start_updater(plan: dict, info: dict | None = None, *,
                  updates_dir=None, wait_timeout: float = 120.0) -> dict:
    """把更新器脚本复制到用户数据区并以独立会话启动，返回握手信息。"""
    updates_dir = Path(updates_dir or plan.get("updates_dir") or default_updates_dir())
    runtime = updates_dir / "runtime" / (
        f"{str(plan.get('sha') or 'update')[:12]}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}")
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        try:
            os.chmod(runtime, 0o700)
        except OSError as e:
            _swallow("chmod runtime dir", e)
    source_root = Path(str(plan.get("target") or ""))
    for name in ("updater.py", "app_meta.py"):
        src = source_root / name
        if not src.is_file():
            # 测试或特殊加载路径：退回当前模块所在目录
            src = Path(__file__).resolve().parent / name
        if not src.is_file():
            raise UpdateError("worker_failed", f"missing {name} for updater worker")
        shutil.copy2(src, runtime / name)
    log_path = updates_dir / "update.log"
    ready_path = runtime / "ready"
    config_path = runtime / "config.json"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    config = {
        "plan": dict(plan),
        "wait_pid": os.getpid(),
        "wait_timeout": float(wait_timeout),
        "updates_dir": str(updates_dir),
        "log_path": str(log_path),
        "ready_path": str(ready_path),
        "last_update_path": str(updates_dir / "last_update.json"),
        "manifest_path": str(updates_dir / "installed_manifest.json"),
        "backup_dir": str(updates_dir / "backups" / f"backup-{stamp}"),
        "relaunch": relaunch_spec(info or current_build_info()),
        "timestamp": stamp,
    }
    _write_json(config_path, config)
    py = str(plan.get("worker_python") or (info or {}).get("worker_python") or "")
    if not py or not Path(py).is_file():
        raise UpdateError("no_python", "updater worker interpreter not found")
    kwargs = {
        "cwd": str(runtime),
        "env": _clean_child_env(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            [py, str(runtime / "updater.py"), "--apply", str(config_path)],
            **kwargs)
    except OSError as e:
        raise UpdateError("worker_failed", f"{type(e).__name__}: {e}") from e
    return {
        "proc": proc,
        "pid": proc.pid,
        "runtime": str(runtime),
        "config": str(config_path),
        "ready": str(ready_path),
        "log": str(log_path),
        "updates_dir": str(updates_dir),
    }


def wait_updater_ready(handle: dict, timeout: float = 15.0) -> tuple[bool, str]:
    """等待更新器写出 ready 握手文件；提前退出则返回日志尾部。"""
    ready = Path(str(handle.get("ready") or ""))
    proc = handle.get("proc")
    deadline = time.monotonic() + max(0.2, float(timeout))
    while time.monotonic() < deadline:
        if ready.exists():
            return True, ""
        rc = proc.poll() if proc is not None else None
        if rc is not None:
            if ready.exists():
                return True, ""
            tail = ""
            try:
                tail = Path(str(handle.get("log") or "")).read_text(
                    encoding="utf-8", errors="replace")[-400:]
            except OSError as e:
                _swallow("read updater log", e)
            return False, f"updater exited rc={rc}: {tail.strip()}"
        time.sleep(0.05)
    return False, "updater did not acknowledge in time"


# ---------------------------------------------------------------------------
# 更新器 worker：等待主进程退出 → 备份/同步/重打包/切换/回滚 → 重启
# ---------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.restype = ctypes.c_void_p
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = ctypes.c_ulong(0)
                if not k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(ctypes.c_void_p(h))
        except Exception as e:
            _swallow("pid alive (windows)", e)
            return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def wait_for_pid_exit(pid: int, timeout: float = 120.0) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if not _pid_alive(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def _safe_join(root: Path, rel: str) -> Path:
    root = root.resolve()
    p = (root / rel).resolve(strict=False)
    try:
        common = os.path.commonpath([os.path.normcase(str(root)),
                                     os.path.normcase(str(p))])
    except ValueError as e:
        raise UpdateError("unsafe_zip", f"path escapes root: {rel}") from e
    if common != os.path.normcase(str(root)):
        raise UpdateError("unsafe_zip", f"path escapes root: {rel}")
    return p


def _replace_file_retry(src: Path, dst: Path, attempts: int = 8, delay: float = 0.05) -> None:
    last: OSError | None = None
    for i in range(max(1, attempts)):
        try:
            os.replace(src, dst)
            return
        except PermissionError as e:
            last = e
            if i + 1 >= attempts:
                break
            time.sleep(delay * (i + 1) * 0.5)
        except OSError as e:
            last = e
            if os.name != "nt" or i + 1 >= attempts:
                break
            time.sleep(delay)
    raise last if last is not None else OSError(f"replace failed: {dst}")


def _replace_dir_retry(src: Path, dst: Path, attempts: int = 12, delay: float = 0.15) -> None:
    last: OSError | None = None
    for i in range(max(1, attempts)):
        try:
            os.replace(src, dst)
            return
        except OSError as e:
            last = e
            if i + 1 >= attempts:
                break
            time.sleep(delay * min(4, i + 1))
    raise last if last is not None else OSError(f"replace dir failed: {dst}")


def _prune_empty_dirs(path: Path, stop: Path) -> None:
    stop = stop.resolve()
    cur = path
    while True:
        try:
            cur_r = cur.resolve()
        except OSError:
            break
        if cur_r == stop or stop not in cur_r.parents:
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _read_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        _swallow("read manifest", e)
        return {}


def _collect_staged_files(staging: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(staging, followlinks=False):
        base = Path(dirpath)
        # 不跟随、不进入链接目录
        dirnames[:] = sorted(d for d in dirnames if not (base / d).is_symlink())
        for name in sorted(filenames):
            p = base / name
            if p.is_symlink() or not p.is_file():
                raise UpdateError("unsafe_zip", f"non-regular staged file: {p.name}")
            if name in (".DS_Store", "build_info.json"):
                continue
            rel = p.relative_to(staging).as_posix()
            parts = tuple(rel.split("/"))
            if parts[0] in PROTECTED_TOP or ".git" in parts:
                continue
            out.append(rel)
    return out


def apply_source_sync(staging: str | Path, target: str | Path, backup_dir: str | Path,
                      manifest_path: str | Path, sha: str,
                      log: "_Logger | None" = None) -> dict:
    """把暂存源码同步进源码目录；返回回滚日志（created/replaced/removed + 旧 manifest）。"""
    staging = Path(staging)
    target = Path(target)
    backup_dir = Path(backup_dir)
    manifest_path = Path(manifest_path)
    if not staging.is_dir() or not target.is_dir():
        raise UpdateError("apply_failed", "staging or target directory missing")
    if log:
        log.log(f"source sync: {staging} -> {target}")
    files = _collect_staged_files(staging)
    new_set = set(files)
    old_manifest_raw = ""
    old_files: set[str] = set()
    try:
        if manifest_path.exists():
            old_manifest_raw = manifest_path.read_text(encoding="utf-8")
            old_data = json.loads(old_manifest_raw)
            if isinstance(old_data, dict) and \
                    str(old_data.get("target") or "") == str(target):
                old_files = {str(x) for x in (old_data.get("files") or []) if x}
    except (OSError, ValueError) as e:
        _swallow("read installed manifest", e)
        old_manifest_raw = ""
        old_files = set()
    obsolete = sorted(old_files - new_set)
    journal: dict = {
        "created": [], "replaced": [], "removed": [],
        "old_manifest": old_manifest_raw,
        "manifest_existed": manifest_path.exists(),
    }
    backup_dir.mkdir(parents=True, exist_ok=True)

    def backup_one(rel: str) -> None:
        src = _safe_join(target, rel)
        if not (src.exists() or src.is_symlink()):
            return
        if src.is_dir() and not src.is_symlink():
            raise UpdateError("apply_failed", f"target path is a directory: {rel}")
        bp = _safe_join(backup_dir, rel)
        bp.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, bp, follow_symlinks=False)
        except OSError as e:
            raise UpdateError("apply_failed", f"backup failed for {rel}: {e}") from e

    try:
        for rel in files:
            src = _safe_join(staging, rel)
            dst = _safe_join(target, rel)
            exists = dst.exists() or dst.is_symlink()
            if exists:
                if dst.is_dir() and not dst.is_symlink():
                    raise UpdateError("apply_failed", f"target path is a directory: {rel}")
                backup_one(rel)
                journal["replaced"].append(rel)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.lh_update_{os.getpid()}.tmp")
            try:
                shutil.copy2(src, tmp, follow_symlinks=False)
                _replace_file_retry(tmp, dst)
            except OSError as e:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError as e2:
                    _swallow("remove sync temp", e2)
                raise UpdateError("apply_failed", f"copy failed for {rel}: {e}") from e
            if not exists:
                journal["created"].append(rel)
            if log:
                log.log(f"  write {rel}")
        for rel in obsolete:
            parts = tuple(str(rel).replace("\\", "/").split("/"))
            if not rel or parts[0] in PROTECTED_TOP or ".git" in parts:
                continue
            dst = _safe_join(target, rel)
            if not (dst.exists() or dst.is_symlink()):
                continue
            if dst.is_dir() and not dst.is_symlink():
                continue
            backup_one(rel)
            try:
                dst.unlink()
            except OSError as e:
                raise UpdateError("apply_failed", f"remove obsolete failed for {rel}: {e}") from e
            journal["removed"].append(rel)
            _prune_empty_dirs(dst.parent, target)
            if log:
                log.log(f"  remove obsolete {rel}")
        manifest = {
            "target": str(target),
            "sha": str(sha or ""),
            "files": sorted(new_set),
            "updated_at": _now_iso(),
        }
        _write_json(manifest_path, manifest)
        return journal
    except BaseException:
        rollback_source_sync(journal, target, backup_dir, manifest_path, log)
        raise


def rollback_source_sync(journal: dict, target: str | Path, backup_dir: str | Path,
                         manifest_path: str | Path, log: "_Logger | None" = None) -> None:
    target = Path(target)
    backup_dir = Path(backup_dir)
    manifest_path = Path(manifest_path)
    if log:
        log.log("rolling back source sync")
    errors = []
    for rel in reversed(list(journal.get("created") or [])):
        try:
            p = _safe_join(target, rel)
            if p.exists() or p.is_symlink():
                p.unlink()
                _prune_empty_dirs(p.parent, target)
        except Exception as e:
            errors.append(f"undo create {rel}: {e}")
    for rel in reversed(list(journal.get("replaced") or []) + list(journal.get("removed") or [])):
        try:
            bp = _safe_join(backup_dir, rel)
            dst = _safe_join(target, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.lh_rollback_{os.getpid()}.tmp")
            shutil.copy2(bp, tmp, follow_symlinks=False)
            _replace_file_retry(tmp, dst)
        except Exception as e:
            errors.append(f"restore {rel}: {e}")
    try:
        if journal.get("manifest_existed") and journal.get("old_manifest"):
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.tmp")
            tmp.write_text(str(journal["old_manifest"]), encoding="utf-8")
            os.replace(tmp, manifest_path)
        else:
            manifest_path.unlink(missing_ok=True)
    except Exception as e:
        errors.append(f"restore manifest: {e}")
    if errors and log:
        log.log("rollback warnings: " + "; ".join(errors[:10]))


def _swap_app_dir(target: Path, new_app: Path, backup: Path,
                  state: dict | None = None) -> None:
    """两步交换 .app；state 记录旧应用是否已移到 backup，便于外层统一兜底恢复。"""
    if backup.exists():
        raise UpdateError("apply_failed", f"backup already exists: {backup.name}")
    _replace_dir_retry(target, backup)
    if state is not None:
        state["old_at_backup"] = True
        state["rollback_error"] = ""
    try:
        _replace_dir_retry(new_app, target)
    except BaseException:
        try:
            if backup.exists() and not target.exists():
                _replace_dir_retry(backup, target)
                if state is not None:
                    state["old_at_backup"] = False
        except Exception as e:
            _swallow("swap app rollback", e)
            if state is not None:
                state["rollback_error"] = f"{type(e).__name__}: {e}"
        raise


def _restore_app_from_backup(target: Path, backup: Path) -> None:
    if not backup.exists():
        return
    if target.exists() or target.is_symlink():
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
    _replace_dir_retry(backup, target)


def _prune_dir_children(parent: Path, keep_name: str) -> None:
    try:
        if not parent.is_dir():
            return
        for p in parent.iterdir():
            if p.name == keep_name:
                continue
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    p.unlink(missing_ok=True)
                except OSError as e:
                    _swallow("prune dir child", e)
    except OSError as e:
        _swallow("prune dir", e)


def _launch_relaunch(spec: dict | None, log: "_Logger | None" = None) -> bool:
    if not isinstance(spec, dict):
        return False
    argv = [str(x) for x in (spec.get("argv") or []) if str(x)]
    if not argv:
        return False
    cwd = spec.get("cwd") or None
    kwargs = {"cwd": cwd, "env": _clean_child_env(), "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(argv, **kwargs)
        return True
    except OSError as e:
        if log:
            log.log(f"relaunch failed: {type(e).__name__}: {e}")
        return False


def _requirements_signature(target: Path) -> str:
    try:
        raw = (target / "requirements.txt").read_text(encoding="utf-8")
    except OSError:
        return ""
    lines = [ln.strip() for ln in raw.splitlines()]
    return "\n".join(ln for ln in lines if ln and not ln.startswith("#"))


def _install_requirements(target: Path, python_exe: Path, log: _Logger) -> None:
    cmd = [str(python_exe), "-m", "pip", "install", "--disable-pip-version-check",
           "--no-input", "-r", str(target / "requirements.txt")]
    log.log("requirements changed; installing: " + " ".join(cmd))
    log_path = log.path
    try:
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as out:
                r = subprocess.run(cmd, cwd=str(target), env=_clean_child_env(),
                                   stdout=out, stderr=subprocess.STDOUT, timeout=1500)
        else:
            r = subprocess.run(cmd, cwd=str(target), env=_clean_child_env(),
                               stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                               timeout=1500)
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError("deps_failed", f"{type(e).__name__}: {e}") from e
    if r.returncode != 0:
        raise UpdateError("deps_failed", f"pip install exited rc={r.returncode}")


def _build_app_from_source(source_root: Path, worker_python: Path,
                           new_app: Path, log: _Logger) -> None:
    build_script = source_root / "build_app.py"
    if not build_script.is_file():
        raise UpdateError("no_build_tools", "build_app.py missing after source update")
    cmd = [str(worker_python), str(build_script), "--output-app", str(new_app)]
    log.log("building app: " + " ".join(cmd))
    log_path = log.path
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as out:
            r = subprocess.run(cmd, cwd=str(source_root), env=_clean_child_env(),
                               stdout=out, stderr=subprocess.STDOUT, timeout=2400)
    else:
        r = subprocess.run(cmd, cwd=str(source_root), env=_clean_child_env(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                           timeout=2400)
    if r.returncode != 0:
        raise UpdateError("build_failed", f"build_app.py exited rc={r.returncode}")
    if not new_app.is_dir():
        raise UpdateError("build_failed", "built app directory missing")
    exe = new_app / "Contents" / "MacOS" / app_meta.APP_NAME
    if sys.platform == "darwin" and not exe.is_file():
        raise UpdateError("build_failed", "built app has no launcher executable")


def _write_last_update(path: Path, result: dict) -> None:
    try:
        _write_json(path, result)
    except OSError as e:
        _swallow("write last_update", e)


def apply_config(config: dict, log: _Logger | None = None,
                 relaunch: bool = True) -> dict:
    """worker 主流程：同步源码 / 重打包并切换 .app；失败时回滚并重启旧版。"""
    plan = config.get("plan") or {}
    updates_dir = Path(config.get("updates_dir") or plan.get("updates_dir") or "")
    log = log or _Logger(config.get("log_path"))
    last_path = Path(config.get("last_update_path") or updates_dir / "last_update.json")
    manifest_path = Path(config.get("manifest_path") or updates_dir / "installed_manifest.json")
    backup_dir = Path(config.get("backup_dir") or updates_dir / "backups" / "backup")
    target = Path(str(plan.get("target") or ""))
    staging = Path(str(plan.get("staging") or ""))
    archive = Path(str(plan.get("archive") or ""))
    kind = str(plan.get("kind") or "")
    result = {
        "ok": False, "error": "", "error_detail": "",
        "from_version": plan.get("from_version", ""),
        "to_version": plan.get("version", ""),
        "from_commit": plan.get("from_commit", ""),
        "to_commit": plan.get("sha", ""),
        "channel": plan.get("channel", ""),
        "mode": kind,
        "finished_at": "",
        "backup": "",
        "log": str(log.path or ""),
        "notified": False,
    }
    log.log(f"apply start: kind={kind} channel={plan.get('channel')} "
            f"sha={plan.get('sha')} target={target}")
    journal = None
    source_changed = False
    app_swapped = False
    new_app = None
    app_backup = None
    target_app = None
    bi_path = None
    bi_existed = False
    old_bi_text = ""
    build_info_changed = False
    swap_state: dict = {"old_at_backup": False, "rollback_error": ""}
    try:
        if kind not in ("source", "frozen_source"):
            raise UpdateError("not_updatable", f"unsupported mode: {kind}")
        if not target.is_dir():
            raise UpdateError("apply_failed", "source root missing")
        if not staging.is_dir():
            raise UpdateError("apply_failed", "staging directory missing")
        old_req_sig = _requirements_signature(target)
        bi_path = target / "build_info.json"
        bi_existed = bi_path.is_file()
        try:
            old_bi_text = bi_path.read_text(encoding="utf-8") if bi_existed else ""
        except OSError:
            bi_existed, old_bi_text = False, ""
        journal = apply_source_sync(staging, target, backup_dir, manifest_path,
                                    str(plan.get("sha") or ""), log)
        source_changed = True
        # 记录“已安装版本”的元数据：重启后即使 git HEAD 仍旧，也能判断已是最新
        _write_json(bi_path, {
            "app_name": app_meta.APP_NAME,
            "version": str(plan.get("version") or ""),
            "channel": str(plan.get("channel") or ""),
            "commit": str(plan.get("sha") or ""),
            "tree": str(plan.get("tree") or ""),
            "commit_ts": int(plan.get("commit_ts") or 0),
            "updated_at": _now_iso(),
        })
        build_info_changed = True
        py = Path(str(plan.get("worker_python") or ""))
        if not py.is_file():
            py2 = _venv_python(target)
            if py2 is not None:
                py = py2
        if _requirements_signature(target) != old_req_sig:
            if not py.is_file():
                raise UpdateError("no_python", "interpreter missing for dependency install")
            _install_requirements(target, py, log)
        if kind == "frozen_source":
            target_app = Path(str(plan.get("app_path") or ""))
            if not target_app.is_dir():
                raise UpdateError("apply_failed", "app bundle missing")
            stamp = str(config.get("timestamp") or time.strftime("%Y%m%d-%H%M%S"))
            new_app = target_app.parent / f".{target_app.name}.updating-{stamp}"
            if new_app.exists():
                shutil.rmtree(new_app, ignore_errors=True)
            if not py.is_file():
                raise UpdateError("no_python", "venv python missing")
            _build_app_from_source(target, py, new_app, log)
            app_backup = target_app.parent / f".{target_app.name}.backup-{stamp}"
            _swap_app_dir(target_app, new_app, app_backup, swap_state)
            app_swapped = True
            swap_state["old_at_backup"] = False
            result["backup"] = str(app_backup)
        else:
            result["backup"] = str(backup_dir)
        # 成功：清理暂存/下载/旧备份；保留最近一份回滚备份
        try:
            staging_base = str(plan.get("staging_base") or "")
            if staging_base:
                shutil.rmtree(Path(staging_base), ignore_errors=True)
            if archive.is_file():
                archive.unlink(missing_ok=True)
            _prune_dir_children(updates_dir / "backups", backup_dir.name)
            if app_swapped and target_app is not None and app_backup is not None:
                for p in target_app.parent.glob(f".{target_app.name}.backup-*"):
                    if p != app_backup and p.is_dir() and not p.is_symlink():
                        shutil.rmtree(p, ignore_errors=True)
        except Exception as e:
            _swallow("post-update cleanup", e)
            log.log(f"post-update cleanup warning: {type(e).__name__}: {e}")
        result["ok"] = True
        result["finished_at"] = _now_iso()
        log.log("apply success")
    except BaseException as e:
        if isinstance(e, UpdateError):
            code, detail = e.code, e.detail
        else:
            code, detail = "apply_failed", f"{type(e).__name__}: {e}"
        result["error"] = code
        result["error_detail"] = detail[:500]
        result["finished_at"] = _now_iso()
        log.log(f"apply failed: {code}: {detail}")
        if not isinstance(e, UpdateError):
            log.log("".join(traceback.format_exception(type(e), e, e.__traceback__))[-2000:])
        if source_changed and not app_swapped and journal is not None:
            try:
                rollback_source_sync(journal, target, backup_dir, manifest_path, log)
            except Exception as e2:
                log.log(f"rollback failed: {type(e2).__name__}: {e2}")
            if build_info_changed and bi_path is not None:
                try:
                    if bi_existed:
                        bi_path.write_text(old_bi_text, encoding="utf-8")
                    else:
                        bi_path.unlink(missing_ok=True)
                except OSError as e3:
                    log.log(f"restore build_info failed: {e3}")
        if new_app is not None and new_app.exists():
            shutil.rmtree(new_app, ignore_errors=True)
        need_restore_app = bool(
            target_app is not None and app_backup is not None
            and app_backup.exists() and (app_swapped or swap_state.get("old_at_backup")))
        if need_restore_app:
            # 包括“第二步 rename 失败且内部回滚也失败”的中间态：只要旧 app 还在
            # backup，就由外层统一恢复，避免更新失败后应用消失。
            try:
                _restore_app_from_backup(target_app, app_backup)
                result["backup"] = ""
            except Exception as e3:
                log.log(f"app rollback failed: {type(e3).__name__}: {e3}")
                result["error_detail"] = (detail + f" (app backup remains at {app_backup})")[:500]
                result["backup"] = str(app_backup)
    _write_last_update(last_path, result)
    if relaunch:
        ok = _launch_relaunch(config.get("relaunch"), log)
        log.log("relaunch " + ("started" if ok else "failed"))
    log.close()
    return result


def _validate_worker_config(config: dict) -> None:
    if not isinstance(config, dict):
        raise ValueError("config root is not an object")
    plan = config.get("plan")
    if not isinstance(plan, dict):
        raise ValueError("plan is missing")
    if plan.get("kind") not in ("source", "frozen_source"):
        raise ValueError("unsupported update kind")
    if not _SHA_RE.match(str(plan.get("sha") or "")):
        raise ValueError("invalid target SHA")
    abs_paths = [("plan.target", plan.get("target")),
                 ("plan.staging", plan.get("staging")),
                 ("updates_dir", config.get("updates_dir")),
                 ("log_path", config.get("log_path")),
                 ("ready_path", config.get("ready_path")),
                 ("last_update_path", config.get("last_update_path")),
                 ("manifest_path", config.get("manifest_path")),
                 ("backup_dir", config.get("backup_dir"))]
    if plan.get("kind") == "frozen_source":
        abs_paths.append(("plan.app_path", plan.get("app_path")))
    for label, raw in abs_paths:
        if not isinstance(raw, str) or not raw or not Path(raw).is_absolute():
            raise ValueError(f"{label} must be an absolute path")
    try:
        int(config.get("wait_pid") or 0)
        float(config.get("wait_timeout") if config.get("wait_timeout") is not None else 120.0)
    except (TypeError, ValueError) as e:
        raise ValueError("invalid wait pid/timeout") from e
    spec = config.get("relaunch")
    if spec is not None:
        if not isinstance(spec, dict):
            raise ValueError("relaunch must be an object")
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or not all(
                isinstance(x, str) and x for x in argv):
            raise ValueError("relaunch.argv must be a non-empty list of strings")
        cwd = spec.get("cwd")
        if cwd and (not isinstance(cwd, str) or not Path(cwd).is_absolute()):
            raise ValueError("relaunch.cwd must be absolute")


def _worker_main(config_path: str) -> int:
    cfg_file = Path(config_path)
    if os.name != "nt":
        # 更新器配置含替换路径与重启命令：只接受 owner-only（无组/其他写权限）的目录/文件
        try:
            for p in (cfg_file.parent, cfg_file):
                if stat.S_IMODE(os.stat(p).st_mode) & 0o022:
                    raise ValueError(f"insecure permissions: {p}")
        except OSError as e:
            try:
                sys.stderr.write(f"[updater] bad config path: {e}\n")
            except Exception as e2:
                _ = e2
            return 2
        except ValueError as e:
            try:
                sys.stderr.write(f"[updater] {e}\n")
            except Exception as e2:
                _ = e2
            return 2
    try:
        config = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        try:
            sys.stderr.write(f"[updater] bad config: {e}\n")
        except Exception as e2:
            _ = e2
        return 2
    try:
        _validate_worker_config(config)
    except ValueError as e:
        try:
            sys.stderr.write(f"[updater] invalid config: {e}\n")
        except Exception as e2:
            _ = e2
        return 2
    log = _Logger(config.get("log_path"))
    ready = Path(str(config.get("ready_path") or ""))
    if str(ready) not in ("", "."):
        try:
            ready.parent.mkdir(parents=True, exist_ok=True)
            ready.write_text("ready", encoding="utf-8")
        except OSError as e:
            log.log(f"ready handshake failed: {type(e).__name__}: {e}")
    wait_pid = int(config.get("wait_pid") or 0)
    timeout = float(config.get("wait_timeout") or 120.0)
    log.log(f"worker started pid={os.getpid()} waiting for parent pid={wait_pid}")
    if wait_pid > 0 and not wait_for_pid_exit(wait_pid, timeout):
        result = {
            "ok": False, "error": "parent_timeout",
            "error_detail": f"parent pid {wait_pid} still running after {timeout:.0f}s",
            "finished_at": _now_iso(), "notified": False,
            "mode": (config.get("plan") or {}).get("kind", ""),
            "channel": (config.get("plan") or {}).get("channel", ""),
            "to_version": (config.get("plan") or {}).get("version", ""),
            "to_commit": (config.get("plan") or {}).get("sha", ""),
            "log": str(log.path or ""),
        }
        log.log("parent did not exit; aborting without changes")
        _write_last_update(Path(str(config.get("last_update_path") or
                                    Path(str(config.get("updates_dir") or "")) /
                                    "last_update.json")), result)
        log.close()
        return 2
    # 给旧进程的文件句柄/端口一点释放时间
    time.sleep(0.35)
    result = apply_config(config, log, relaunch=True)
    return 0 if result.get("ok") else 1


def consume_update_notice(updates_dir: str | Path | None = None) -> dict | None:
    """主程序启动时调用：若上次更新结果尚未提示过，标记已提示并返回它。"""
    path = Path(updates_dir or default_updates_dir()) / "last_update.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        _swallow("read last_update", e)
        return None
    if not isinstance(data, dict) or data.get("notified"):
        return None
    data = dict(data)
    data["notified"] = True
    try:
        _write_json(path, data)
    except OSError as e:
        _swallow("mark notice notified", e)
    return data


def last_update_info(updates_dir: str | Path | None = None) -> dict | None:
    path = Path(updates_dir or default_updates_dir()) / "last_update.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as e:
        _swallow("read last_update info", e)
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Local Harness updater worker")
    ap.add_argument("--apply", metavar="CONFIG", help="apply a prepared update config")
    args = ap.parse_args(argv)
    if args.apply:
        return _worker_main(args.apply)
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
