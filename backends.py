"""backends.py — 本机媒体 / 模型后端的发现、状态与控制。

原则：
  * 不内置任何服务，也不托管子进程的去留；只按**声明好的命令**启停。
  * 命令一律 argv 列表、不经 shell；路径来自本机配置（.env 对 agent 只读）。
  * 状态以 HTTP 探活为准，端口监听只作辅助；「进程活着」与「模型已加载」分开报。
  * 所有动作由调用方写审计（backend.start / stop / sleep / wake / free）。

支持的三类后端：
  * comfyui —— ComfyUI（GET /system_stats、/queue，POST /free）；
  * llm     —— OpenAI 兼容的本地模型服务（LM Studio 等，lms CLI 可选）；
  * http    —— 其它只读状态的服务（如 TTS），只探活不启停。
"""
from __future__ import annotations
import error_log
from proc_tree import kill_process_tree
from win_text import decode_output

import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import struct
import sys
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

COMFY_ROOTS = ("~/ComfyUI", "~/comfy", "~/ComfyUI-master", "~/Documents/ComfyUI")
ACESTEP_ROOTS = ("~/ACE-Step-1.5", "~/ACE-Step1.5", "~/ace-step",
                 "~/Documents/ACE-Step-1.5", "~/Documents/ACE-Step1.5")
STATE_NAME = "backend_sleep.json"

# 探测/扫描很贵（目录遍历、lms 子进程），短 TTL 缓存避免每次刷新都重跑
_CACHE_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 6.0
_MACHO_ARCH_CACHE: dict[tuple, set[str]] = {}


def _macho_arches(path: Path) -> set[str]:
    """读取 Mach-O 文件支持的 CPU 架构（arm64 / x86_64）；非 Mach-O 返回空集。"""
    try:
        st = path.stat()
    except OSError as e:
        error_log.swallow("backends._macho_arches.stat", e)
        return set()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _MACHO_ARCH_CACHE.get(key)
    if hit is not None:
        return set(hit)
    arches: set[str] = set()
    try:
        with path.open("rb") as f:
            head = f.read(8192)
        if len(head) >= 8:
            magic = head[:4]
            names = {0x0100000C: "arm64", 0x01000007: "x86_64"}
            if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
                cpu = struct.unpack("<I", head[4:8])[0]
                if cpu in names:
                    arches.add(names[cpu])
            elif magic in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
                endian = ">" if magic == b"\xca\xfe\xba\xbe" else "<"
                n = struct.unpack(endian + "I", head[4:8])[0]
                for i in range(min(int(n), 32)):
                    off = 8 + i * 20
                    if off + 4 > len(head):
                        break
                    cpu = struct.unpack(endian + "I", head[off:off + 4])[0]
                    if cpu in names:
                        arches.add(names[cpu])
    except OSError as e:
        error_log.swallow("backends._macho_arches.read", e)
    with _CACHE_LOCK:
        if len(_MACHO_ARCH_CACHE) > 64:
            _MACHO_ARCH_CACHE.clear()
        _MACHO_ARCH_CACHE[key] = set(arches)
    return arches


def _prefer_native_argv(argv: list[str]) -> list[str]:
    """macOS 上让通用二进制（如 Python framework）显式使用本机架构 slice。

    某些启动路径下（如从 GUI 应用经 posix_spawn 拉起）Universal Python 会选中
    x86_64 slice，而 ComfyUI venv 里的 torch/PIL 是 arm64 wheel，导入即失败。
    给通用可执行文件加 `arch -<host_arch>` 可稳定选中本机 slice；单架构或脚本不变。
    """
    if sys.platform != "darwin" or not argv:
        return list(argv)
    try:
        host = platform.machine().lower()
        if host not in ("arm64", "x86_64"):
            return list(argv)
        first = str(argv[0] or "")
        if not first or os.path.basename(first) == "arch":
            return list(argv)
        p = Path(first).expanduser()
        if not p.is_absolute():
            found = shutil.which(first)
            if not found:
                return list(argv)
            p = Path(found)
        if not p.is_file():
            return list(argv)
        arches = _macho_arches(p)
        arch_bin = "/usr/bin/arch"
        if len(arches) > 1 and host in arches and os.path.exists(arch_bin):
            return [arch_bin, f"-{host}", *[str(x) for x in argv]]
    except Exception as e:
        error_log.swallow("backends._prefer_native_argv", e)
    return list(argv)


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _cached(key: str, fn, ttl: float = _CACHE_TTL):
    now = time.time()
    with _CACHE_LOCK:
        ent = _CACHE.get(key)
        if ent is not None and now - ent[0] < ttl:
            return ent[1]
    val = fn()
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), val)
    return val


@dataclass
class Backend:
    name: str                 # comfyui | llm | tts
    kind: str                 # comfyui | openai | http
    base: str                 # http://127.0.0.1:8188
    start: list[str] = field(default_factory=list)
    stop: list[str] = field(default_factory=list)
    workdir: str = ""
    log: str = ""
    models_dirs: list[str] = field(default_factory=list)
    model: str = ""
    mode: str = "process"     # process | ondemand | off（语音用）
    engine: str = ""
    provider: str = ""        # llm: lmstudio | ollama | llamacpp | vllm | openai | ""


# ---------------------------------------------------------------- helpers
def _split(cmd: str) -> list[str]:
    try:
        if os.name == "nt":
            # Windows 路径含反斜杠：posix 模式会把反斜杠当转义符吃掉
            parts = shlex.split(cmd or "", posix=False)
            out: list[str] = []
            for p in parts:
                if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
                    p = p[1:-1]
                out.append(p)
            return out
        return shlex.split(cmd or "")
    except Exception:
        return []


def _exists(p: str) -> bool:
    try:
        return bool(p) and Path(os.path.expanduser(p)).exists()
    except Exception:
        return False


def _base_of(url: str, *, openai: bool = False) -> tuple[str, str]:
    """拆成 (origin, host:port)；openai=True 时允许 /v1 前缀。"""
    u = urllib.parse.urlsplit(url or "")
    host = u.hostname or "127.0.0.1"
    port = u.port or (443 if u.scheme == "https" else 80)
    origin = f"{u.scheme or 'http'}://{host}:{port}"
    return origin, f"{host}:{port}"


def _http_json(url: str, timeout: float = 1.5, payload: dict | None = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 method="POST" if payload is not None else "GET")
    req.add_header("User-Agent", "local-harness-backends")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body) if body else {}


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _pidfile(ws: Path, name: str) -> Path:
    return Path(ws) / f"backend_{name}.pid"


def _write_pid(ws: Path, name: str, pid: int) -> None:
    try:
        _pidfile(ws, name).write_text(str(pid), encoding="utf-8")
    except Exception as e:
        error_log.swallow("backends._write_pid", e)


def _read_pid(ws: Path, name: str) -> int:
    try:
        return int(_pidfile(ws, name).read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # Windows 上 os.kill(pid, 0) 会调用 TerminateProcess 直接杀进程，绝不能用；
        # 用 OpenProcess + GetExitCodeProcess 只查存活。
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok) and code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _clear_pidfile(ws: Path, name: str) -> None:
    try:
        _pidfile(ws, name).unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        error_log.swallow("backends._clear_pidfile", e)


def _is_windows() -> bool:
    return os.name == "nt"


def _win_process_path(pid: int) -> str:
    """Windows 进程映像路径（QueryFullProcessImageNameW；失败返回空串）。

    比 tasklist 更可靠：受限环境里 tasklist 可能报身份错误，而同一用户启动的
    进程通常仍可通过 PROCESS_QUERY_LIMITED_INFORMATION 查询。
    """
    if not _is_windows():
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return ""
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return ""
            return str(buf.value or "")
        finally:
            k32.CloseHandle(h)
    except Exception as e:
        error_log.swallow("backends._win_process_path", e)
        return ""


def basename_or_empty(path: Any) -> str:
    try:
        return os.path.basename(str(path or ""))
    except Exception:
        return ""


def _pid_identity(pid: int, start: list[str]) -> str:
    """返回 "match" / "mismatch" / "unknown"（防 PID 复用误杀）。

    unknown 表示查询进程身份本身失败（权限/系统工具错误）；调用方不得据此
    按 PID 强停，也不能把 PID 当成已确认身份。
    """
    if not start:
        return "match"
    raw = str(start[0] or "")
    if _is_windows():
        import ntpath
        want = ntpath.splitext(ntpath.basename(raw))[0].lower()
        if not want:
            return "match"
        path = _win_process_path(pid)
        if path:
            got = ntpath.splitext(ntpath.basename(path))[0].lower()
            return "match" if got == want else "mismatch"
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
                timeout=5, capture_output=True)
        except Exception as e:
            error_log.swallow("backends.pid_identity.tasklist", e)
            return "unknown"
        if getattr(r, "returncode", 1) != 0:
            return "unknown"
        out = decode_output(getattr(r, "stdout", b""), prefer="oem").strip()
        if not out or out.upper().startswith("INFO:"):
            return "mismatch"
        first = out.split(",")[0].strip().strip('"')
        got = ntpath.splitext(first)[0].lower()
        return "match" if got == want else "mismatch"
    eff = list(start)
    # macOS 的 `arch -<arch> <cmd>` 包装：按真实目标进程核对身份
    if basename_or_empty(eff[0]) == "arch":
        eff = eff[1:]
        if eff and str(eff[0]).startswith("-"):
            eff = eff[1:]
    if not eff:
        eff = list(start)
    raw = str(eff[0] or "")
    want = os.path.basename(raw)
    if not want:
        return "match"
    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="], timeout=3,
            capture_output=True)
    except Exception as e:
        error_log.swallow("backends.pid_identity.ps", e)
        return "unknown"
    if getattr(r, "returncode", 1) != 0:
        return "unknown"
    out = decode_output(getattr(r, "stdout", b"")).strip()
    if not out:
        return "mismatch"
    parts = out.split()
    first = parts[0] if parts else ""
    if os.path.basename(first) == want:
        return "match"
    # macOS framework Python 的 ps 首项会变成 .../Python（python3 启动器也显示为
    # Python，例如 `python3 -m http.server`）：仅允许 Python 解释器家族按命令名匹配，
    # 仍不对整条命令行做子串匹配。
    got_l = os.path.basename(first).lower()
    want_l = want.lower()
    py_re = r"pythonw?(\d+(\.\d+)?)?(\.exe)?"
    if got_l != want_l and re.fullmatch(py_re, got_l) and re.fullmatch(py_re, want_l):
        return "match"
    # macOS framework Python 的 ps 首项会变成 Python.app/.../Python，此时用脚本路径核对
    for tok in eff[1:]:
        tok = str(tok or "")
        if len(tok) >= 4 and (tok.startswith("/") or tok.endswith(".py")) and tok in out:
            return "match"
    return "mismatch"


def _pid_matches(pid: int, start: list[str]) -> bool:
    """兼容入口：仅当身份明确匹配时返回 True。"""
    return _pid_identity(pid, start) == "match"


# ---------------------------------------------------------------- registry
def _lms_bin() -> str:
    """LM Studio CLI 的位置。

    打包后的 .app 从 Finder 启动时 PATH 只有系统目录，`~/.lmstudio/bin`
    不在里面，所以不能只靠 shutil.which。
    """
    p = shutil.which("lms")
    if p:
        return p
    for cand in (Path.home() / ".lmstudio" / "bin" / "lms",
                 Path.home() / ".lmstudio" / "bin" / "lms.exe"):
        try:
            if cand.exists():
                return str(cand)
        except Exception as e:
            error_log.swallow("backends._lms_bin", e)
    return ""


def _is_local_host(host: str) -> bool:
    h = str(host or "").strip().lower().strip("[]")
    return h in ("127.0.0.1", "localhost", "::1")


_LLM_PROVIDER_PORTS = {1234: "lmstudio", 1235: "lmstudio", 11434: "ollama",
                       8000: "vllm", 8080: "llamacpp"}


def _probe_llm_provider(origin: str, base: str, key: str = "", *,
                        hint: str = "", timeout: float = 0.8) -> str:
    """按原生接口特征识别本机模型服务；识别不出返回空串（交给通用 OpenAI）。"""
    def _is_ollama() -> bool:
        code, obj = _probe_json(origin + "/api/tags", key=key, timeout=timeout)
        return (code == 200 and isinstance(obj, dict)
                and isinstance(obj.get("models"), list))

    def _is_lmstudio() -> bool:
        code, obj = _probe_json(origin + "/api/v0/models", key=key, timeout=timeout)
        return (code == 200 and isinstance(obj, dict)
                and isinstance(obj.get("data"), list))

    def _is_llamacpp() -> bool:
        code, obj = _probe_json(origin + "/props", key=key, timeout=timeout)
        return (code == 200 and isinstance(obj, dict) and any(
            k in obj for k in ("default_generation_settings", "generation_settings",
                               "model_path", "model_alias")))

    def _is_vllm() -> bool:
        code, obj = _probe_json(_norm_v1(base) + "/models", key=key, timeout=timeout)
        if not (code == 200 and isinstance(obj, dict)
                and isinstance(obj.get("data"), list)):
            return False
        return any(isinstance(m, dict) and m.get("max_model_len") is not None
                   for m in obj["data"])

    probes = {"ollama": _is_ollama, "lmstudio": _is_lmstudio,
              "llamacpp": _is_llamacpp, "vllm": _is_vllm}
    order = [hint] if hint in probes else []
    order += [p for p in ("ollama", "lmstudio", "llamacpp", "vllm") if p not in order]
    for name in order:
        try:
            if probes[name]():
                return name
        except Exception as e:
            error_log.swallow(f"backends._probe_llm_provider.{name}", e)
    return ""


def _llm_provider(vals: dict) -> str:
    """推断本地模型服务类型：显式 BACKEND_LLM_PROVIDER 优先；否则本机端口开放时
    按原生接口特征（/api/tags、/api/v0/models、/props、/v1/models 的 max_model_len）
    识别，端口表只用于探测顺序以及端口未开放时推断启动命令。"""
    vals = vals or {}
    explicit = str(vals.get("BACKEND_LLM_PROVIDER") or "auto").strip().lower()
    if explicit in ("lmstudio", "ollama", "llamacpp", "vllm", "openai"):
        return explicit
    base = str(vals.get("LOCAL_BASE_URL") or "http://127.0.0.1:1235/v1")
    try:
        u = urllib.parse.urlsplit(base)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "https" else 80)
    except Exception:
        return "openai"
    if not _is_local_host(host):
        return "openai"
    port_guess = _LLM_PROVIDER_PORTS.get(port, "")
    key = str(vals.get("LOCAL_API_KEY") or "").strip()

    def _detect() -> str:
        if not _port_open(host, port, timeout=0.3):
            return port_guess or "openai"
        scheme = u.scheme if u.scheme in ("http", "https") else "http"
        h = f"[{host}]" if ":" in host else host
        origin = f"{scheme}://{h}:{port}"
        return _probe_llm_provider(origin, base, key, hint=port_guess) or "openai"

    return _cached(f"llm_provider|{base}", _detect, ttl=4.0)


def _which_cmd(names: tuple[str, ...], extra: tuple[str, ...] = ()) -> str:
    for nm in names:
        p = shutil.which(nm)
        if p:
            return p
    for raw in extra:
        try:
            p = Path(raw).expanduser()
            if p.is_file():
                return str(p)
        except Exception:
            continue
    return ""


def _ollama_bin() -> str:
    return _which_cmd(("ollama",), (
        "/usr/local/bin/ollama", "/opt/homebrew/bin/ollama",
        str(Path.home() / ".local" / "bin" / "ollama"),
        str(Path.home() / "Applications" / "Ollama.app" / "Contents" / "Resources" / "ollama")))


def _llama_server_bin() -> str:
    return _which_cmd(("llama-server",), (
        "/opt/homebrew/bin/llama-server", "/usr/local/bin/llama-server"))


def _vllm_bin() -> str:
    return _which_cmd(("vllm",), (
        str(Path.home() / ".local" / "bin" / "vllm"),
        "/opt/homebrew/bin/vllm", "/usr/local/bin/vllm"))


def _probe_json(url: str, *, method: str = "GET", payload: dict | None = None,
                key: str = "", timeout: float = 1.5) -> tuple[int, Any]:
    """本机探测用 JSON 请求：不走代理、不跟随重定向；返回 (status, json/None)。"""
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "local-harness-backends")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _PROBE_OPENER.open(req, timeout=timeout) as r:
            raw = r.read(262144)
            return int(getattr(r, "status", 200) or 200), (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        return int(e.code or 0), None
    except Exception as e:
        error_log.swallow("backends._probe_json", e)
        return 0, None


def _ollama_models(origin: str, timeout: float = 1.5) -> list[str]:
    code, obj = _probe_json(origin + "/api/tags", timeout=timeout)
    if code == 200 and isinstance(obj, dict):
        out = []
        for m in obj.get("models") or []:
            if isinstance(m, dict):
                nm = m.get("name") or m.get("model") or ""
                if nm:
                    out.append(str(nm))
        return out
    return []


def _ollama_loaded(origin: str, timeout: float = 1.5) -> list[str]:
    code, obj = _probe_json(origin + "/api/ps", timeout=timeout)
    if code == 200 and isinstance(obj, dict):
        out = []
        for m in obj.get("models") or []:
            if isinstance(m, dict):
                nm = m.get("name") or m.get("model") or ""
                if nm:
                    out.append(str(nm))
        return out
    return []


def _comfy_root(vals: dict) -> str:
    root = (vals.get("BACKEND_COMFY_ROOT") or "").strip()
    if root:
        return os.path.expanduser(root)
    for cand in COMFY_ROOTS:
        p = Path(os.path.expanduser(cand))
        if (p / "main.py").exists():
            return str(p)
    return ""


def _acestep_root(vals: dict) -> str:
    root = (vals.get("BACKEND_ACESTEP_ROOT") or "").strip()
    if root:
        return os.path.expanduser(root)
    for cand in ACESTEP_ROOTS:
        p = Path(os.path.expanduser(cand))
        try:
            if ((p / "pyproject.toml").is_file() or (p / "acestep").is_dir()
                    or (p / "acestep-api").exists()):
                return str(p)
        except Exception:
            continue
    return ""


def build(vals: dict) -> list[Backend]:
    """按当前配置构造后端清单；不探测、不启动。"""
    out: list[Backend] = []

    # ComfyUI（图片 + 视频共用）
    media_url = vals.get("MEDIA_BASE_URL") or "http://127.0.0.1:8188"
    root = _comfy_root(vals)
    start = _split(vals.get("BACKEND_COMFY_START") or "")
    if not start and root:
        py = Path(root) / "venv" / "bin" / "python"
        if not py.exists():
            py = Path(root) / "venv" / "Scripts" / "python.exe"
        if py.exists():
            _, hp = _base_of(media_url)
            host, _, port = hp.partition(":")
            start = [str(py), str(Path(root) / "main.py"),
                     "--listen", host or "127.0.0.1", "--port", port or "8188"]
    start = _prefer_native_argv(start)
    models = []
    if root:
        for sub in ("models/checkpoints", "models/diffusion_models", "models/vae",
                    "models/text_encoders", "models/loras"):
            models.append(os.path.join(root, sub))
    out.append(Backend(
        name="comfyui", kind="comfyui", base=media_url, start=start,
        stop=_split(vals.get("BACKEND_COMFY_STOP") or ""),
        workdir=root, log=os.path.join(root, "comfy.log") if root else "",
        models_dirs=[m for m in models if _exists(m)],
        model=vals.get("MEDIA_MODEL") or ""))

    # ACE-Step 1.5（音乐生成，REST API；默认 127.0.0.1:8001）
    ace_url = (str(vals.get("MEDIA_AUDIO_BASE_URL") or "").strip()
               or "http://127.0.0.1:8001")
    ace_root = _acestep_root(vals)
    ace_start = _split(vals.get("BACKEND_ACESTEP_START") or "")
    if not ace_start and ace_root:
        uv = shutil.which("uv")
        try:
            has_proj = ((Path(ace_root) / "pyproject.toml").is_file()
                        or (Path(ace_root) / "uv.lock").is_file())
        except Exception:
            has_proj = False
        if uv and has_proj:
            ace_start = [uv, "run", "acestep-api"]
    ace_start = _prefer_native_argv(ace_start)
    out.append(Backend(
        name="acestep", kind="http", base=ace_url, start=ace_start,
        stop=_split(vals.get("BACKEND_ACESTEP_STOP") or ""),
        workdir=ace_root,
        log=os.path.join(ace_root, "acestep-api.log") if ace_root else "",
        model=str(vals.get("MEDIA_AUDIO_MODEL") or "")))

    # 本地模型服务（LM Studio / Ollama / llama.cpp / vLLM / 任意 OpenAI 兼容）
    llm_url = vals.get("LOCAL_BASE_URL") or "http://127.0.0.1:1235/v1"
    provider = _llm_provider(vals)
    lms = _lms_bin()
    llm_start = _split(vals.get("BACKEND_LLM_START") or "")
    llm_stop = _split(vals.get("BACKEND_LLM_STOP") or "")
    llm_log = ""
    if not llm_start:
        if provider == "lmstudio":
            if lms:
                llm_start = [lms, "server", "start"]
        elif provider == "ollama":
            ob = _ollama_bin()
            if ob:
                llm_start = [ob, "serve"]
        elif provider == "llamacpp":
            lb = _llama_server_bin()
            model_path = str(vals.get("LOCAL_MODEL") or "").strip()
            mp = Path(model_path).expanduser() if model_path else None
            if lb and mp is not None and mp.is_file():
                try:
                    u = urllib.parse.urlsplit(llm_url)
                    host = u.hostname or "127.0.0.1"
                    port = u.port or 8080
                except Exception:
                    host, port = "127.0.0.1", 8080
                llm_start = [lb, "-m", str(mp), "--host", host, "--port", str(port)]
        elif provider == "vllm":
            vb = _vllm_bin()
            model_id = str(vals.get("LOCAL_MODEL") or "").strip()
            if vb and model_id:
                try:
                    u = urllib.parse.urlsplit(llm_url)
                    host = u.hostname or "127.0.0.1"
                    port = u.port or 8000
                except Exception:
                    host, port = "127.0.0.1", 8000
                llm_start = [vb, "serve", model_id, "--host", host, "--port", str(port)]
    if not llm_stop:
        if provider == "lmstudio" and lms:
            llm_stop = [lms, "server", "stop"]
    llm_start = _prefer_native_argv(llm_start)
    if provider == "lmstudio" and lms:
        llm_log = str(Path.home() / ".lmstudio" / "server-logs")
    out.append(Backend(
        name="llm", kind="openai", base=llm_url,
        start=llm_start, stop=llm_stop, log=llm_log,
        model=vals.get("LOCAL_MODEL") or "", provider=provider))

    # 语音：say / speech / piper 是按次合成（没有常驻进程），openai 引擎才是服务。
    # 标明运行方式，别让人以为「没启动」；auto 显示实际探测到的后端。
    tts_url = vals.get("TTS_BASE_URL") or ""
    tts_engine = str(vals.get("TTS_ENGINE") or "auto").strip().lower()
    resolved = ""
    if tts_engine == "auto":
        try:
            import tts as _tts
            primary, avail = _tts.resolve_backend(vals)
            resolved = " → ".join([primary] + [x for x in avail if x != primary]) if avail else ""
        except Exception as e:
            error_log.swallow("backends.build.tts_auto", e)
    if tts_engine == "say":
        tts_mode = "ondemand"
        tts_model = vals.get("TTS_SAY_VOICE") or "Tingting"
    elif tts_engine == "sapi":
        tts_mode = "ondemand"
        tts_model = vals.get("TTS_SAPI_VOICE") or "SAPI"
    elif tts_engine == "espeak":
        tts_mode = "ondemand"
        tts_model = vals.get("TTS_ESPEAK_VOICE") or "espeak"
    elif tts_engine == "speech":
        tts_mode = "ondemand"
        tts_model = (vals.get("TTS_SPEECH_MODEL")
                     or vals.get("TTS_SPEECH_ENGINE") or "speech")
    elif tts_engine == "piper":
        tts_mode = "ondemand"
        tts_model = Path(str(vals.get("TTS_PIPER_MODEL") or "")).name
    elif tts_engine == "auto":
        tts_mode = "ondemand" if resolved else "off"
        tts_model = resolved
    elif tts_engine == "openai" and tts_url:
        tts_mode = "process"
        tts_model = vals.get("TTS_MODEL") or ""
    else:
        tts_mode = "off"
        tts_model = ""
    tts_start = _prefer_native_argv(_split(vals.get("BACKEND_TTS_START") or ""))
    out.append(Backend(
        name="tts", kind="http", base=tts_url,
        start=tts_start,
        stop=_split(vals.get("BACKEND_TTS_STOP") or ""),
        model=str(tts_model or ""), mode=tts_mode, engine=tts_engine))
    return out


SPEECH_ENGINES = (
    "qwen3", "cosyvoice", "voxcpm2", "pocket", "voxtral", "fish-drama3",
    "indextts2", "f5", "higgs", "breeze", "indic-mio", "magpie",
    "magpie-coreml", "moss-nano", "fireredtts3", "moss-voicegenerator")

SAY_VOICES: list[dict] | None = None


def say_voices() -> list[dict]:
    """macOS say 可用嗓音：[{name, locale}]（首次调用会读系统嗓音表，之后缓存）。"""
    global SAY_VOICES
    if SAY_VOICES is not None:
        return SAY_VOICES
    rows: list[dict] = []
    try:
        out = decode_output(subprocess.check_output(["say", "-v", "?"], timeout=8))
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                rows.append({"name": parts[0], "locale": parts[1]})
    except Exception:
        rows = []
    SAY_VOICES = rows
    return rows


def _dir_size(p: Path, cap: int = 4000) -> int:
    """目录内文件总大小（只统计前 cap 个文件，避免超大目录拖慢界面）。"""
    total = 0
    n = 0
    try:
        for f in p.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                except Exception as e:
                    error_log.swallow("backends._dir_size", e)
                n += 1
                if n >= cap:
                    break
    except Exception as e:
        error_log.swallow("backends._dir_size", e)
    return total


def _engine_of(name: str) -> str:
    """按模型名猜它属于哪个 speech 引擎；猜不出返回空（组件/未知）。"""
    n = name.lower()
    for key, eng in (("cosyvoice", "cosyvoice"), ("qwen3", "qwen3"),
                     ("firered", "fireredtts3"), ("moss", "moss-nano"),
                     ("pocket", "pocket"), ("voxcpm", "voxcpm2"),
                     ("indextts", "indextts2"), ("breeze", "breeze"),
                     ("magpie", "magpie"), ("fish", "fish-drama3"),
                     ("voxtral", "voxtral"), ("indic", "indic-mio"),
                     ("higgs", "higgs"), ("f5", "f5")):
        if key in n:
            return eng
    return ""


def speech_models(vals: dict | None = None) -> list[dict]:
    """真正可用的本机语音模型：本地 bundle + speech CLI 的模型缓存。

    只保留「确实有权重」的目录（空壳目录、只有 refs 的 HF 缓存、speaker 编码器
    这类组件都会被过滤掉），避免又出现「怎么装了这么多模型」。
    """
    cfg_bundle = str((vals or {}).get("TTS_BUNDLE_DIR") or "").strip()
    key = f"speech_models|{cfg_bundle}|{os.environ.get('HF_HOME', '')}|{Path.home()}"
    return _cached(key, lambda: _scan_speech_models(cfg_bundle), ttl=8.0)


def _scan_speech_models(cfg_bundle: str = "") -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()

    def add(path: Path, kind: str, engine: str = "", fmt: str = "") -> None:
        key = str(path.resolve())
        if key in seen:
            return
        seen.add(key)
        out.append({"name": path.name, "path": key, "kind": kind,
                    "engine": engine or _engine_of(path.name),
                    "fmt": fmt or "mlx"})

    def add_hf(path: Path, kind: str, engine: str = "", fmt: str = "mlx") -> None:
        # HF 缓存目录名是 models--org--repo；展示时还原成 org/repo
        key = str(path.resolve())
        if key in seen:
            return
        seen.add(key)
        disp = path.name[len("models--"):].replace("--", "/") \
            if path.name.startswith("models--") else path.name
        out.append({"name": disp, "path": key, "kind": kind,
                    "engine": engine or _engine_of(disp), "fmt": fmt})

    # 1) 本地 CosyVoice bundle（含 llm.safetensors 才算完整）
    for base in (Path.home() / "ai-models", Path.home() / "models"):
        try:
            for p in sorted(base.glob("*")):
                if (p / "llm.safetensors").is_file():
                    add(p, "bundle", "cosyvoice")
        except Exception as e:
            error_log.swallow("backends._scan_speech_models", e)
    if cfg_bundle:
        p = Path(cfg_bundle).expanduser()
        if (p / "llm.safetensors").is_file():
            add(p, "bundle", "cosyvoice")

    # 2) speech CLI 下载缓存（HF 结构：models/<org>/<repo>）
    # 目录不存在就直接跳过；Windows 上没有 Library/Caches，不应反复触发异常日志。
    cache = Path.home() / "Library" / "Caches" / "qwen3-speech" / "models"
    if cache.is_dir():
        try:
            for org in sorted(cache.iterdir()):
                if not org.is_dir():
                    continue
                for repo in sorted(org.iterdir()):
                    if not repo.is_dir():
                        continue
                    if _dir_size(repo) < 20 * 1024 * 1024:   # 空壳/半截下载
                        continue
                    eng = _engine_of(repo.name)
                    if not eng:                              # speaker 编码器等组件
                        continue
                    add(repo, "cache", eng)
        except Exception as e:
            error_log.swallow("backends._scan_speech_models", e)

    # 3) 标准 HuggingFace 缓存（refs 目录没有权重，只有 snapshot 才算）
    hub = Path(os.environ.get("HF_HOME") or (Path.home() / ".cache" / "huggingface")) / "hub"
    try:
        for repo in sorted(hub.glob("models--*")):
            snap = repo / "snapshots"
            if not snap.is_dir():
                continue
            size = _dir_size(snap)
            if size < 20 * 1024 * 1024:
                continue
            eng = _engine_of(repo.name)
            if not eng:
                continue
            add_hf(repo, "hf", eng)
    except Exception as e:
        error_log.swallow("backends._scan_speech_models", e)

    # 4) 跨平台 Piper / ONNX 模型：记录 .onnx 文件本身（可直接填 TTS_PIPER_MODEL），
    #    且要求配套 .onnx.json（Piper 必需），避免把任意 ONNX 权重误当 TTS 模型
    for base in (Path.home() / "ai-models", Path.home() / "models"):
        try:
            for p in sorted(base.glob("**/*.onnx")):
                if p.stat().st_size < 5 * 1024 * 1024:   # 过滤极小/占位文件
                    continue
                if not (p.parent / (p.name + ".json")).is_file():
                    continue
                add(p, "piper", "piper", fmt="onnx")
        except Exception as e:
            error_log.swallow("backends._scan_speech_models", e)

    return out


def speech_bundles() -> list[str]:
    """兼容旧调用：本机可用 bundle 目录。"""
    return [m["path"] for m in speech_models() if m["kind"] == "bundle"]


def get(name: str, vals: dict) -> Backend | None:
    return next((b for b in build(vals) if b.name == name), None)


# ---------------------------------------------------------------- status
def _comfy_stats(b: Backend) -> dict:
    origin, _ = _base_of(b.base)
    st = _http_json(origin + "/system_stats", timeout=1.5)
    queue = {}
    try:
        queue = _http_json(origin + "/queue", timeout=1.5)
    except Exception as e:
        error_log.swallow("backends._comfy_stats", e)
    ram_free = None
    try:
        ram_free = (st.get("system") or {}).get("ram_free")
    except Exception as e:
        error_log.swallow("backends._comfy_stats", e)
    return {
        "running": True,
        "version": (st.get("system") or {}).get("comfyui_version", ""),
        "queue_running": len(queue.get("queue_running", []) or []),
        "queue_pending": len(queue.get("queue_pending", []) or []),
        "ram_free": ram_free,
    }


def _openai_stats(b: Backend) -> dict:
    u = b.base.rstrip("/")
    if not u.endswith("/v1"):
        u += "/v1"
    obj = _http_json(u + "/models", timeout=1.5)
    ids = [m.get("id", "") for m in (obj.get("data") or []) if isinstance(m, dict)]
    return {"running": True, "served_models": ids, "served_count": len(ids)}


def status(b: Backend, ws: Path) -> dict:
    _, hp = _base_of(b.base)
    host, _, port = hp.partition(":")
    pid = _read_pid(ws, b.name)
    alive = bool(pid and _alive(pid))
    pid_ident = _pid_identity(pid, b.start) if alive else "mismatch"
    pid_ok = pid_ident == "match"
    all_models = models(b)
    info: dict[str, Any] = {
        "name": b.name, "kind": b.kind, "base": b.base,
        "running": False,
        "port_open": _port_open(host, int(port or 0)),
        "pid": pid if (alive and pid_ident in ("match", "unknown")) else 0,
        "pid_verified": pid_ok,
        "pid_identity": pid_ident,
        "can_start": bool(b.start),
        "can_stop": bool(b.stop) or pid_ok,
        "models": [Path(p).name for p in all_models[:40]],
        "current_model": b.model if b.kind == "openai" else "",
        "mode": b.mode,
        "engine": b.engine,
        "provider": b.provider,
        "can_free": (bool(b.name == "comfyui" and b.kind == "comfyui")
                     or (b.name == "llm" and b.provider in ("lmstudio", "ollama"))),
    }
    # 按目录分组（只有 ComfyUI 的模型是文件；LM Studio 给的是模型 key）
    groups: dict[str, list[str]] = {}
    if b.kind == "comfyui":
        for p in all_models[:80]:
            pp = Path(p)
            groups.setdefault(pp.parent.name, []).append(pp.name)
    info["model_groups"] = groups
    # 按次合成的语音没有进程可探；直接报它当前用哪个声音/模型
    if b.name == "tts" and b.mode != "process":
        info["models"] = [b.model] if b.model else []
        return info
    # 端口没开 = 明确「未运行」，不是错误；只有端口开着但探活失败才算异常
    if not info["port_open"]:
        return info
    if b.name == "acestep":
        try:
            import media_gen
            res = media_gen.probe_acestep(b.base, timeout=1.5)
            if res.get("ok"):
                info["running"] = True
                info["version"] = "ACE-Step 1.5"
            else:
                info["running"] = False
                info["error"] = str(res.get("detail") or "no response")[:160]
        except Exception as e:
            info["running"] = False
            info["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        info["models"] = []
        return info
    try:
        if b.kind == "comfyui":
            info.update(_comfy_stats(b))
        elif b.kind == "openai":
            info.update(_openai_stats(b))
            # lms CLI 找不到时（打包 app 的 PATH 很短），至少用 /v1/models 的列表顶上
            if not info.get("models") and info.get("served_models"):
                info["models"] = list(info["served_models"])
        else:
            info["running"] = True
    except Exception as e:
        info["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        info["running"] = False
    return info


def _tts_status_extra(vals: dict, info: dict) -> dict:
    """给 TTS 行补 ready / ondemand / starts_required，避免把按需引擎误读成不可用。"""
    try:
        import tts as _tts
        eng = str(vals.get("TTS_ENGINE") or "auto").strip().lower()
        if eng == "cosyvoice":      # 旧配置兼容
            eng = "speech"
        if eng == "auto":
            primary, avail = _tts.resolve_backend(vals)
            info["ready"] = bool(primary)
            if primary:
                info["resolved"] = primary
        elif eng in ("off", ""):
            info["ready"] = False
        else:
            ok, reason = _tts.probe_engine(eng, vals)
            info["ready"] = bool(ok)
            if not ok and reason:
                info["not_ready_reason"] = reason
        ondemand = str(info.get("mode") or "") != "process"
        info["ondemand"] = ondemand
        info["starts_required"] = not ondemand
    except Exception as e:
        error_log.swallow("backends._tts_status_extra", e)
    return info


def status_all(vals: dict, ws: Path) -> list[dict]:
    """并行探测所有后端（每个后端的 HTTP 探活互不阻塞），结果顺序与 build 一致。"""
    bs = build(vals)
    if not bs:
        return []
    loaded = loaded_models(vals)
    out: list[dict] = [{} for _ in bs]

    def _probe(i: int, b: Backend):
        try:
            info = status(b, Path(ws))
            if b.name == "tts":
                info = _tts_status_extra(vals, info)
        except Exception as e:
            info = {"name": b.name, "kind": b.kind, "running": False,
                    "error": f"{type(e).__name__}: {str(e)[:160]}"}
        if b.name == "llm":
            info["loaded"] = loaded
        out[i] = info

    with ThreadPoolExecutor(max_workers=min(4, len(bs)),
                            thread_name_prefix="backend-probe") as ex:
        for i, b in enumerate(bs):
            ex.submit(_probe, i, b)
    return out


# ---------------------------------------------------------------- models
def _dir_sig(d: str):
    """目录签名：不只信目录自身 mtime（overlayfs/ext4 等粗粒度时间戳同一 tick 内
    新增文件时 mtime 可能不变），还聚合条目名/大小/mtime，保证增删模型立即可见。"""
    try:
        p = Path(d)
        st = p.stat()
        entries = []
        try:
            for c in sorted(p.iterdir(), key=lambda x: x.name):
                try:
                    cs = c.stat()
                    entries.append((c.name, cs.st_size, cs.st_mtime_ns))
                except Exception:
                    entries.append((c.name, -1, -1))
        except Exception as e:
            error_log.swallow("backends._dir_sig", e)
        return (d, st.st_mtime_ns, tuple(entries))
    except Exception:
        return (d, 0, ())


def models(b: Backend) -> list[str]:
    """已安装的模型（文件 / 目录清单），不依赖后端是否在跑。带短 TTL 缓存；
    目录 mtime 变化会自动失效，新装模型不必等缓存过期。"""
    sig = tuple(_dir_sig(d) for d in b.models_dirs)

    def _scan() -> tuple[str, ...]:
        found: list[str] = []
        for d in b.models_dirs:
            try:
                for p in sorted(Path(d).iterdir()):
                    if p.name.startswith(("put_", ".")) or p.name == "__pycache__":
                        continue
                    if p.is_file() or p.is_dir():
                        found.append(str(p))
            except Exception as e:
                error_log.swallow("backends.models._scan", e)
        if b.kind == "openai" and b.name == "llm":
            found.extend(_lms_models())
        return tuple(found)

    key = f"models|{b.name}|{b.kind}|{sig}"
    return list(_cached(key, _scan, ttl=5.0))


def _comfy_api_model_names(base: str, folder: str, timeout: float = 1.5) -> list[str]:
    """ComfyUI 运行中时用 /models/{folder} 获取服务端实际可见的模型清单。"""
    try:
        origin, _ = _base_of(base or "")
        if not origin:
            return []
        obj = _http_json(origin + "/models/" + urllib.parse.quote(str(folder)),
                         timeout=timeout)
        if isinstance(obj, list):
            return [str(x) for x in obj if isinstance(x, str) and x.strip()]
    except Exception as e:
        error_log.swallow("backends._comfy_api_model_names", e)
    return []


def comfy_dir_names(vals: dict, dirs: tuple[str, ...], limit: int = 60) -> list[str]:
    """ComfyUI 指定 models 子目录（checkpoints / diffusion_models / text_encoders / vae）
    下可作候选的文件名：优先合并运行中服务的 /models/{folder}，再补磁盘扫描结果。"""
    try:
        b = get("comfyui", vals)
        if b is None:
            return []
        names: list[str] = []
        if b.base:
            for folder in dirs:
                for nm in _comfy_api_model_names(b.base, folder):
                    if nm not in names:
                        names.append(nm)
        for p in models(b):
            pp = Path(p)
            if pp.is_file() and pp.parent.name in dirs:
                if pp.name not in names:
                    names.append(pp.name)
        return names[:limit] if limit else names
    except Exception as e:
        error_log.swallow("backends.comfy_dir_names", e)
        return []


def comfy_model_names(vals: dict, limit: int = 60) -> list[str]:
    """ComfyUI 可作图片模型的文件名（checkpoints / diffusion_models 下的文件）。"""
    return comfy_dir_names(vals, ("checkpoints", "diffusion_models"), limit)


class _ProbeNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_PROBE_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _ProbeNoRedirect())


def _norm_v1(base: str) -> str:
    u = str(base or "").strip().rstrip("/")
    if not u:
        return ""
    try:
        path = urllib.parse.urlsplit(u).path.rstrip("/")
    except Exception:
        path = ""
    return u if path.endswith("/v1") else u + "/v1"


_NON_CHAT_MODEL_HINTS = ("embed", "rerank", "whisper", "phonon", "tts")


def _filter_chat_models(ids: list[str]) -> list[str]:
    """从 /v1/models 结果里剔除明显的非对话模型（嵌入/重排/语音等附带模型）。"""
    out: list[str] = []
    for mid in ids:
        low = str(mid or "").lower()
        if not low or any(h in low for h in _NON_CHAT_MODEL_HINTS):
            continue
        out.append(str(mid))
    return out


def probe_openai(base: str, api_key: str = "", *, need_models: bool = False,
                 chat_only: bool = False, timeout: float = 1.5) -> dict:
    """只读探测 OpenAI 兼容服务（GET {base}/v1/models；不走代理、不跟随重定向）。

    返回 {"ok": bool, "detail": str, "models": [id...]}。
    - 200 且响应是模型列表（`data`/`models` 数组）：ok；返回模型 id 列表。
    - 200 但不是模型列表（HTML 页面、其它 JSON 等）：ok=False，detail="not a model endpoint"。
    - 401/403：未带 key 视为可达（需要鉴权）；带了 key 仍被拒视为失败。
    - 其它 HTTP 错误：need_models=True 时算失败（地址可能不对），否则算服务在监听。
    - chat_only=True：剔除嵌入/重排/语音等非对话模型；本机 LM Studio 默认端口
      优先用 `lms ls` 的对话模型列表（与 LM Studio 资源库一致）。
    """
    b = _norm_v1(base)
    if not b:
        return {"ok": False, "detail": "empty", "models": []}
    try:
        u = urllib.parse.urlsplit(b)
        if u.scheme not in ("http", "https") or not u.hostname:
            return {"ok": False, "detail": "invalid url", "models": []}
    except Exception:
        return {"ok": False, "detail": "invalid url", "models": []}
    key = str(api_key or "").strip()
    req = urllib.request.Request(b + "/models", method="GET")
    req.add_header("User-Agent", "local-harness-backends")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    code = 0
    body = b""
    try:
        with _PROBE_OPENER.open(req, timeout=timeout) as r:
            code = int(getattr(r, "status", 200) or 200)
            body = r.read(65536)
    except urllib.error.HTTPError as e:
        code = int(e.code or 0)
        try:
            body = e.read(65536)
        except Exception:
            body = b""
    except Exception as e:
        return {"ok": False,
                "detail": f"{type(e).__name__}: {str(e)[:120]}", "models": []}
    models: list[str] = []
    valid_list = False
    try:
        obj = json.loads(body.decode("utf-8", "replace") or "{}")
        rows = obj.get("data") if isinstance(obj, dict) else None
        if not isinstance(rows, list) and isinstance(obj, dict):
            rows = obj.get("models") if isinstance(obj.get("models"), list) else None
        if isinstance(rows, list):
            valid_list = True
            for m in rows:
                if isinstance(m, dict):
                    mid = m.get("id") or m.get("name") or m.get("model") or ""
                    if mid:
                        models.append(str(mid))
    except Exception as e:
        error_log.swallow("backends.probe_openai.parse", e)
    if 200 <= code < 300 and not models:
        try:
            u2 = urllib.parse.urlsplit(b)
            if _is_local_host(u2.hostname or "") and (u2.port or 80) == 11434:
                origin = f"{u2.scheme}://{u2.hostname}:{u2.port}"
                st_code, tags = _probe_json(origin + "/api/tags", timeout=timeout)
                if (st_code == 200 and isinstance(tags, dict)
                        and isinstance(tags.get("models"), list)):
                    valid_list = True
                    native = [str(m.get("name") or m.get("model") or "")
                              for m in tags.get("models") or []
                              if isinstance(m, dict)]
                    models = [x for x in native if x]
        except Exception as e:
            error_log.swallow("backends.probe_openai.ollama", e)
    if chat_only and 200 <= code < 300:
        try:
            u2 = urllib.parse.urlsplit(b)
            port = u2.port or (443 if u2.scheme == "https" else 80)
            if ((u2.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
                    and port in (1234, 1235)):
                lms_models = _lms_models()
                if lms_models:
                    models = [str(x) for x in lms_models]
                else:
                    models = _filter_chat_models(models)
            else:
                models = _filter_chat_models(models)
        except Exception as e:
            error_log.swallow("backends.probe_openai.chat_only", e)
            models = _filter_chat_models(models)
    if 200 <= code < 300:
        if not valid_list:
            return {"ok": False, "detail": "not a model endpoint", "models": []}
        return {"ok": True, "detail": ("models" if models else "http"),
                "models": models}
    if code in (401, 403):
        if key:
            return {"ok": False, "detail": f"HTTP {code}", "models": models}
        return {"ok": True, "detail": "auth", "models": models}
    if not (200 <= code < 300):
        try:
            u2 = urllib.parse.urlsplit(b)
            if _is_local_host(u2.hostname or "") and (u2.port or 80) == 11434:
                origin = f"{u2.scheme}://{u2.hostname}:{u2.port}"
                if _probe_json(origin + "/api/tags", timeout=timeout)[0] == 200:
                    native = _ollama_models(origin, timeout=timeout)
                    if chat_only:
                        native = _filter_chat_models(native)
                    return {"ok": True, "detail": "models" if native else "http",
                            "models": native}
        except Exception as e:
            error_log.swallow("backends.probe_openai.ollama_fallback", e)
    if not need_models and code:
        return {"ok": True, "detail": f"HTTP {code}", "models": models}
    return {"ok": False, "detail": (f"HTTP {code}" if code else "no response"),
            "models": models}


def probe_local_context(base: str, model: str = "", api_key: str = "",
                        timeout: float = 1.5) -> dict:
    """读取本地模型上下文上限：LM Studio /api/v0/models、Ollama /api/show、
    llama.cpp /props、vLLM/OpenAI /v1/models 的 max_model_len/context_length。

    只读、不走代理、不跟随重定向；都不支持时返回 ok=False（保留 max_tokens 留空）。
    """
    b = _norm_v1(base)
    if not b:
        return {"ok": False, "detail": "empty"}
    try:
        u = urllib.parse.urlsplit(b)
        if u.scheme not in ("http", "https") or not u.hostname:
            return {"ok": False, "detail": "invalid url"}
        root = f"{u.scheme}://{u.netloc}"
    except Exception:
        return {"ok": False, "detail": "invalid url"}
    # 1) LM Studio 专有接口（保持原有最高优先级）
    r = _probe_lmstudio_context(b, root, model, api_key, timeout)
    if r.get("ok"):
        return r
    # LM Studio 已正常应答但模型名不匹配/无上下文时，不必再试其他引擎
    if str(r.get("detail") or "") in ("model not found", "ambiguous model",
                                      "no context length", "no models"):
        return r
    # 2) 其它本地引擎 fallback；仅在本机地址时尝试原生接口，再尝试 v1/models 字段
    if not _is_local_host(u.hostname or ""):
        r2 = _probe_openai_context(b, root, model, api_key, timeout)
        return r2 if r2.get("ok") else r
    tried = [r]
    for fn in (_probe_ollama_context, _probe_llamacpp_context):
        try:
            rr = fn(b, root, model, api_key, timeout)
        except Exception as e:
            error_log.swallow(f"backends.{fn.__name__}", e)
            rr = {"ok": False}
        if rr.get("ok"):
            return rr
        tried.append(rr)
    rr = _probe_openai_context(b, root, model, api_key, timeout)
    if rr.get("ok"):
        return rr
    tried.append(rr)
    return r if str(r.get("detail") or "") not in ("HTTP 404", "no response", "") else tried[-1]


def _probe_lmstudio_context(b: str, root: str, model: str, api_key: str,
                            timeout: float) -> dict:
    key = str(api_key or "").strip()
    req = urllib.request.Request(root + "/api/v0/models", method="GET")
    req.add_header("User-Agent", "local-harness-backends")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    code = 0
    body = b""
    try:
        with _PROBE_OPENER.open(req, timeout=timeout) as r:
            code = int(getattr(r, "status", 200) or 200)
            body = r.read(65536)
    except urllib.error.HTTPError as e:
        code = int(e.code or 0)
    except Exception as e:
        return {"ok": False, "detail": f"{type(e).__name__}: {str(e)[:120]}"}
    if not (200 <= code < 300):
        return {"ok": False, "detail": f"HTTP {code}" if code else "no response"}
    try:
        obj = json.loads(body.decode("utf-8", "replace") or "{}")
    except Exception as e:
        error_log.swallow("backends.probe_local_context.parse", e)
        return {"ok": False, "detail": "invalid json"}
    rows = [m for m in (obj.get("data") if isinstance(obj, dict) else None) or []
            if isinstance(m, dict)]
    if not rows:
        return {"ok": False, "detail": "no models"}

    def _int(v) -> int:
        try:
            return max(0, int(v))
        except (TypeError, ValueError):
            return 0

    want = str(model or "").strip()
    pick = None
    if want:
        for m in rows:
            if str(m.get("id") or m.get("model_key") or "") == want:
                pick = m
                break
        if pick is None:
            return {"ok": False, "detail": "model not found"}
    else:
        loaded = [m for m in rows if str(m.get("state") or "").lower() == "loaded"]
        pick = loaded[0] if loaded else (rows[0] if len(rows) == 1 else None)
        if pick is None:
            return {"ok": False, "detail": "ambiguous model"}
    mx = _int(pick.get("max_context_length") or pick.get("context_length"))
    loaded = _int(pick.get("loaded_context_length"))
    ctx = loaded if loaded > 0 else mx
    if ctx <= 0:
        return {"ok": False, "detail": "no context length"}
    return {
        "ok": True,
        "base": str(b or ""),
        "model": str(pick.get("id") or pick.get("model_key") or want),
        "context": ctx,
        "loaded": loaded,
        "max": mx,
    }


def _probe_ollama_context(b: str, root: str, model: str, api_key: str,
                           timeout: float) -> dict:
    code, obj = _probe_json(root + "/api/tags", key=api_key, timeout=timeout)
    if code != 200 or not isinstance(obj, dict):
        return {"ok": False, "detail": f"HTTP {code}" if code else "no response"}
    names = [str(m.get("name") or m.get("model") or "")
             for m in (obj.get("models") or []) if isinstance(m, dict)]
    names = [n for n in names if n]
    want = str(model or "").strip()
    pick = want if (want and want in names) else (names[0] if names else "")
    if not pick:
        return {"ok": False, "detail": "no models"}
    st, info = _probe_json(root + "/api/show", method="POST",
                           payload={"name": pick}, key=api_key, timeout=timeout)
    if st != 200 or not isinstance(info, dict):
        return {"ok": False, "detail": f"HTTP {st}" if st else "no response"}
    ctx = 0
    mi = info.get("model_info") if isinstance(info.get("model_info"), dict) else {}
    for k, v in mi.items():
        if str(k).lower().endswith(".context_length") or str(k).lower() == "context_length":
            try:
                ctx = max(ctx, int(v))
            except (TypeError, ValueError):
                pass
    if ctx <= 0:
        params = str(info.get("parameters") or "")
        m = re.search(r"(?m)^\s*num_ctx\s+(\d+)", params)
        if m:
            ctx = int(m.group(1))
    if ctx <= 0:
        return {"ok": False, "detail": "no context length"}
    return {"ok": True, "base": b, "model": pick, "context": ctx,
            "loaded": ctx, "max": ctx}


def _probe_llamacpp_context(b: str, root: str, model: str, api_key: str,
                             timeout: float) -> dict:
    code, obj = _probe_json(root + "/props", key=api_key, timeout=timeout)
    if code != 200 or not isinstance(obj, dict):
        return {"ok": False, "detail": f"HTTP {code}" if code else "no response"}
    ctx = 0
    for src in (obj.get("default_generation_settings"),
                obj.get("generation_settings"), obj):
        if not isinstance(src, dict):
            continue
        for k in ("n_ctx", "context_length", "max_context_length"):
            try:
                ctx = max(ctx, int(src.get(k) or 0))
            except (TypeError, ValueError):
                pass
    if ctx <= 0:
        return {"ok": False, "detail": "no context length"}
    picked = str(obj.get("model_path") or obj.get("model_alias") or model or "llama.cpp")
    return {"ok": True, "base": b, "model": picked, "context": ctx,
            "loaded": ctx, "max": ctx}


def _probe_openai_context(b: str, root: str, model: str, api_key: str,
                          timeout: float) -> dict:
    u = urllib.parse.urlsplit(b)
    api_base = b.rstrip("/")
    if not api_base.endswith("/v1"):
        api_base += "/v1"
    code, obj = _probe_json(api_base + "/models", key=api_key, timeout=timeout)
    if code != 200 or not isinstance(obj, dict):
        return {"ok": False, "detail": f"HTTP {code}" if code else "no response"}
    rows = [m for m in (obj.get("data") or []) if isinstance(m, dict)]
    want = str(model or "").strip()
    pick = None
    if want:
        for m in rows:
            if str(m.get("id") or "") == want:
                pick = m
                break
    if pick is None:
        pick = rows[0] if len(rows) == 1 else None
    if pick is None:
        return {"ok": False, "detail": "model not found"}
    ctx = 0
    for k in ("max_model_len", "context_length", "max_context_length",
              "loaded_context_length"):
        try:
            ctx = max(ctx, int(pick.get(k) or 0))
        except (TypeError, ValueError):
            pass
    if ctx <= 0:
        return {"ok": False, "detail": "no context length"}
    return {"ok": True, "base": b,
            "model": str(pick.get("id") or want), "context": ctx,
            "loaded": 0, "max": ctx}


def _lms_models() -> list[str]:
    def _run() -> tuple[str, ...]:
        lms = _lms_bin()
        if not lms:
            return ()
        try:
            raw = subprocess.check_output([lms, "ls", "--json"], timeout=4,
                                          stderr=subprocess.DEVNULL).decode()
            obj = json.loads(raw)
            if isinstance(obj, list):
                out = []
                for x in obj:
                    if isinstance(x, dict):
                        # 只要对话模型；embedding 之类不在 LM Studio 的模型页里显示
                        if str(x.get("type") or "llm").lower() != "llm":
                            continue
                        out.append(str(x.get("modelKey") or x.get("path") or x))
                    else:
                        out.append(str(x))
                return tuple(out)
        except Exception as e:
            error_log.swallow("backends._lms_models._run", e)
        return ()

    return list(_cached("lms_ls", _run, ttl=8.0))


def loaded_models(vals: dict) -> list[str]:
    """当前真正驻留内存的模型：LM Studio / Ollama / llama.cpp / vLLM 原生接口优先。"""
    provider = _llm_provider(vals)
    base = str((vals or {}).get("LOCAL_BASE_URL") or "http://127.0.0.1:1235/v1")
    try:
        origin, hp = _base_of(base)
    except Exception:
        origin, hp = "", ""

    def _run() -> tuple[str, ...]:
        if provider == "ollama":
            out = _ollama_loaded(origin)
            if out:
                return tuple(out)
        lms = _lms_bin() if provider == "lmstudio" else ""
        if lms:
            try:
                raw = subprocess.check_output([lms, "ps", "--json"], timeout=4,
                                              stderr=subprocess.DEVNULL).decode().strip()
                obj = json.loads(raw or "[]")
                out = [str(x.get("identifier") or x.get("modelKey") or x)
                       for x in obj if isinstance(x, dict)]
                if out:
                    return tuple(out)
            except Exception as e:
                error_log.swallow("backends.loaded_models.lms", e)
        # LM Studio HTTP fallback / 其它 OpenAI 兼容服务：仅当端口确实在监听
        try:
            host, _, port_s = hp.partition(":")
            if origin and _port_open(host, int(port_s or 0), timeout=0.3):
                if provider == "lmstudio":
                    code, obj = _probe_json(origin + "/api/v0/models", timeout=1.0)
                    if code == 200 and isinstance(obj, dict):
                        out = [str(m.get("id") or m.get("model_key") or "")
                               for m in (obj.get("data") or [])
                               if isinstance(m, dict)
                               and str(m.get("state") or "").lower() == "loaded"]
                        return tuple(x for x in out if x)
                if provider in ("llamacpp", "vllm", "openai"):
                    api = origin + "/v1/models"
                    code, obj = _probe_json(api, timeout=1.0)
                    if code == 200 and isinstance(obj, dict):
                        out = [str(m.get("id") or "") for m in (obj.get("data") or [])
                               if isinstance(m, dict)]
                        return tuple(x for x in out if x)
        except Exception as e:
            error_log.swallow("backends.loaded_models.http", e)
        return ()

    return list(_cached(f"loaded|{provider}|{base}", _run, ttl=4.0))


# ---------------------------------------------------------------- control
def _wait(b: Backend, ws: Path, want: bool, timeout: float) -> bool:
    deadline = time.time() + max(3.0, timeout)
    while time.time() < deadline:
        try:
            ok = bool(status(b, ws).get("running")) == want
        except Exception:
            ok = False
        if ok:
            return True
        time.sleep(1.0)
    return False


def start(b: Backend, ws: Path, timeout: float = 90.0) -> dict:
    st = status(b, ws)
    if st.get("running"):
        return {"ok": True, "already": True, "status": st}
    if not b.start:
        return {"ok": False, "error": "no_start_command", "status": st}
    clear_cache()
    logf = None
    try:
        if b.log:
            Path(b.log).parent.mkdir(parents=True, exist_ok=True)
            logf = open(b.log, "a", encoding="utf-8", errors="replace")
        popen_kw: dict[str, Any] = {}
        if os.name == "nt":
            popen_kw["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(b.start, cwd=b.workdir or None,
                                stdout=logf or subprocess.DEVNULL,
                                stderr=subprocess.STDOUT if logf else subprocess.DEVNULL,
                                **popen_kw)
        _write_pid(ws, b.name, proc.pid)
        # 守护线程及时回收子进程，避免它退出后变僵尸（Popen 对象被 GC 时也不会报警）
        threading.Thread(target=proc.wait, daemon=True,
                         name=f"backend-reap-{b.name}").start()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        if logf is not None:
            try:
                logf.close()
            except Exception as e:
                error_log.swallow("backends.start", e)
    ok = _wait(b, ws, True, timeout)
    clear_cache()
    return {"ok": ok, "pid": _read_pid(ws, b.name),
            "error": "" if ok else "start_timeout", "status": status(b, ws)}


def stop(b: Backend, ws: Path, timeout: float = 20.0) -> dict:
    st = status(b, ws)
    pid = _read_pid(ws, b.name)
    if pid and not _alive(pid):
        _clear_pidfile(ws, b.name)          # 陈旧 pidfile：进程早就不在了
        pid = 0
    ident = "match"
    if pid and _alive(pid):
        ident = _pid_identity(pid, b.start)
        if ident == "mismatch":
            # PID 被别的进程复用了：绝不误杀，清掉失效 pidfile
            _clear_pidfile(ws, b.name)
            pid = 0
    if not st.get("running") and not st.get("pid") and not pid:
        return {"ok": True, "already": True, "status": st}
    if ident == "unknown" and not b.stop:
        # 身份未确认：禁止按 PID 强停，只报告；留待人工确认/后续查询恢复
        return {"ok": False, "error": "pid_identity_unknown", "status": st}
    if not b.stop and not pid:
        # 外部启动、又没声明停止命令：应用只能看不能停
        return {"ok": False, "error": "no_stop_command", "status": st}
    clear_cache()
    if b.stop:
        try:
            subprocess.run(b.stop, timeout=timeout, capture_output=True)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    pid = _read_pid(ws, b.name)
    if pid and _alive(pid):
        ident2 = _pid_identity(pid, b.start)
        if ident2 == "mismatch":
            _clear_pidfile(ws, b.name)
            pid = 0
        elif ident2 == "unknown":
            # 身份仍未确认：只允许 stop 命令生效，绝不按 PID 强杀
            pid = 0
    if pid and _alive(pid):
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, timeout=10)
            except Exception as e:
                error_log.swallow("backends.stop", e)
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except Exception:
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception as e:
                    error_log.swallow("backends.stop", e)
        if not _wait(b, ws, False, 8):
            if os.name == "nt":
                # 第一次 taskkill 可能只结束了 shim/主进程；再精确打一次进程树。
                kill_process_tree(pid)
            else:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except Exception:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except Exception as e:
                        error_log.swallow("backends.stop", e)
    ok = _wait(b, ws, False, timeout)
    alive = bool(pid and _alive(pid))
    if ok or not alive:
        _clear_pidfile(ws, b.name)
    clear_cache()
    return {"ok": ok, "error": "" if ok else
            ("stop_timeout; pid still alive" if alive else "stop_timeout"),
            "status": status(b, ws)}


def free_comfy(vals: dict) -> dict:
    """让 ComfyUI 释放已加载模型（任务结束后腾内存）。"""
    b = get("comfyui", vals)
    if b is None:
        return {"ok": False, "error": "no_backend"}
    origin, _ = _base_of(b.base)
    try:
        _http_json(origin + "/free", timeout=5,
                   payload={"unload_models": True, "free_memory": True})
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}


# ---------------------------------------------------------------- sleep / wake
def free_llm(vals: dict) -> dict:
    """释放本地模型服务里驻留的模型：LM Studio（lms unload / 自定义命令）与 Ollama（keep_alive=0）。"""
    provider = _llm_provider(vals)
    if provider == "lmstudio":
        cmd = _unload_cmd(vals)
        if not cmd:
            return {"ok": False, "error": "no_unload_command"}
        try:
            proc = subprocess.run(cmd, timeout=45, capture_output=True)
            return {"ok": proc.returncode == 0, "cmd": cmd,
                    "output": (decode_output(proc.stdout) + decode_output(proc.stderr))[-300:]}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    if provider == "ollama":
        base = str(vals.get("LOCAL_BASE_URL") or "http://127.0.0.1:11434/v1")
        origin, _ = _base_of(base)
        names = _ollama_loaded(origin)
        if not names:
            return {"ok": True, "released": []}
        done: list[str] = []
        for nm in names:
            code, _obj = _probe_json(origin + "/api/generate", method="POST",
                                     payload={"model": nm, "keep_alive": 0},
                                     timeout=10)
            if code == 200:
                done.append(nm)
            else:
                return {"ok": False, "released": done,
                        "error": f"HTTP {code} unloading {nm}"}
        return {"ok": True, "released": done}
    return {"ok": False, "error": "free_not_supported"}


def free_backend(vals: dict, name: str) -> dict:
    nm = str(name or "comfyui").strip().lower()
    if nm == "comfyui":
        return free_comfy(vals)
    if nm == "llm":
        return free_llm(vals)
    return {"ok": False, "error": "free_not_supported"}


def state_path(ws: Path) -> Path:
    return Path(ws) / STATE_NAME


def read_state(ws: Path) -> dict:
    try:
        return json.loads(state_path(ws).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_state(ws: Path, obj: dict) -> None:
    try:
        state_path(ws).write_text(json.dumps(obj, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
    except Exception as e:
        error_log.swallow("backends._write_state", e)


def _unload_cmd(vals: dict) -> list[str]:
    custom = _split(vals.get("BACKEND_LLM_UNLOAD_CMD") or "")
    if custom:
        return custom
    lms = _lms_bin()
    return [lms, "unload", "--all"] if lms else []


def _wake_cmd(vals: dict) -> list[str]:
    """唤醒命令；默认留空 —— LM Studio 会在下一次请求时按需加载。"""
    return _split(vals.get("BACKEND_LLM_WAKE_CMD") or "")


def sleep_llm(ws: Path, vals: dict, *, reason: str = "media",
              run_id: str = "") -> dict:
    """卸载本地模型以腾内存；失败不阻塞调用方（返回 ok=False 供上层提示）。

    自定义 BACKEND_LLM_UNLOAD_CMD 优先；LM Studio 走 `lms unload --all`；
    Ollama 走 keep_alive=0（与 free_llm 一致）；其它引擎无可用卸载方式时返回错误。
    """
    custom = _split((vals or {}).get("BACKEND_LLM_UNLOAD_CMD") or "")
    provider = "" if custom else _llm_provider(vals)
    cmd = custom or (_unload_cmd(vals) if provider == "lmstudio" else [])
    if not cmd:
        if provider != "ollama":
            return {"ok": False, "error": "no_unload_command"}
        res = free_llm(vals)
        if not res.get("ok"):
            return {"ok": False,
                    "error": str(res.get("error") or "unload_failed")}
        pcmd = ["ollama", "keep_alive=0"]
        _write_state(ws, {"ts": round(time.time(), 3), "reason": reason,
                          "run_id": run_id, "cmd": pcmd,
                          "model": vals.get("LOCAL_MODEL") or ""})
        clear_cache()
        return {"ok": True, "cmd": pcmd, "output": "",
                "released": list(res.get("released") or []),
                "loaded": loaded_models(vals)}
    try:
        proc = subprocess.run(cmd, timeout=45, capture_output=True)
        out = decode_output(proc.stdout) + decode_output(proc.stderr)
        ok = proc.returncode == 0
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    _write_state(ws, {"ts": round(time.time(), 3), "reason": reason,
                      "run_id": run_id, "cmd": cmd,
                      "model": vals.get("LOCAL_MODEL") or ""})
    clear_cache()
    return {"ok": ok, "cmd": cmd, "output": out[-400:],
            "loaded": loaded_models(vals)}


def wake_llm(ws: Path, vals: dict) -> dict:
    """唤醒：有显式命令就执行，否则靠服务按需加载；成功后才清状态。

    不在这里自动 `lms server start`：休眠只卸载模型，从不停止服务；
    服务本来就没起的话说明它之前就是停的，交给用户在面板里启。
    唤醒失败时保留状态文件（记 wake_attempts），下次还能重试/提示。
    """
    cmd = _wake_cmd(vals)
    out = ""
    rc = 0
    if cmd:
        try:
            proc = subprocess.run(cmd, timeout=90, capture_output=True)
            rc = int(proc.returncode or 0)
            out = (decode_output(proc.stdout) + decode_output(proc.stderr))[-400:]
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    b = get("llm", vals)
    ok = True
    if b is not None:
        try:
            ok = bool(status(b, ws).get("running"))
        except Exception:
            ok = False
    if cmd and rc != 0 and ok:
        # 自定义唤醒命令失败但服务本来就在跑：仍视为服务可用
        pass
    clear_cache()
    if not ok:
        st = read_state(ws)
        if st:
            st["wake_attempts"] = int(st.get("wake_attempts", 0)) + 1
            st["last_wake_ts"] = round(time.time(), 3)
            _write_state(ws, st)
        return {"ok": False, "cmd": cmd, "output": out,
                "error": "backends.wake.llm_not_running"}
    try:
        state_path(ws).unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        error_log.swallow("backends.wake_llm", e)
    return {"ok": True, "cmd": cmd, "output": out}
