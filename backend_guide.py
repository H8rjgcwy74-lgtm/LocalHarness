"""backend_guide.py — 「获取本地后端」：本机推理引擎的探测、状态与官方入口。

只做三件事，全部只读、不下载也不安装：
  * 探测本机是否已有可用的推理后端在运行（仅本机地址的 HTTP 探活）；
  * 检测常见安装位置，区分「运行中 / 已安装未运行 / 未安装」；
  * 给未安装的用户提供官方入口链接和当前平台可复制的安装命令。

不在应用内自动下载/安装：安装器体积大、涉及签名与供应链审计；
GUI 只打开官方页面或复制命令，由用户在浏览器 / 终端里自己执行。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# 顺序即界面展示顺序：语言模型引擎在前，媒体引擎在后。
ENGINES: tuple[dict, ...] = (
    {"id": "lmstudio", "name": "LM Studio", "group": "llm",
     "url": "https://lmstudio.ai/download", "repo": "",
     "fill_field": "LOCAL_BASE_URL"},
    {"id": "ollama", "name": "Ollama", "group": "llm",
     "url": "https://ollama.com/download", "repo": "https://github.com/ollama/ollama",
     "fill_field": "LOCAL_BASE_URL"},
    {"id": "llamacpp", "name": "llama.cpp", "group": "llm",
     "url": "https://github.com/ggml-org/llama.cpp", "repo": "",
     "fill_field": "LOCAL_BASE_URL"},
    {"id": "vllm", "name": "vLLM", "group": "llm",
     "url": "https://github.com/vllm-project/vllm", "repo": "",
     "fill_field": "LOCAL_BASE_URL"},
    {"id": "comfyui", "name": "ComfyUI", "group": "media",
     "url": "https://github.com/comfyanonymous/ComfyUI", "repo": "",
     "fill_field": "MEDIA_BASE_URL"},
    {"id": "acestep", "name": "ACE-Step 1.5", "group": "media",
     "url": "https://github.com/ACE-Step/ACE-Step-1.5", "repo": "",
     "fill_field": "MEDIA_AUDIO_BASE_URL"},
)

# 当前平台可复制的安装命令；没有合适命令的平台留空（只给官方链接）。
# vLLM 官方主要面向 Linux / WSL2 + NVIDIA GPU，macOS / 原生 Windows 不提供命令。
INSTALL_COMMANDS: dict[str, dict[str, str]] = {
    "lmstudio": {
        "darwin": "brew install --cask lm-studio",
        "win32": "winget install ElementLabs.LMStudio",
    },
    "ollama": {
        "darwin": "brew install ollama",
        "win32": "winget install Ollama.Ollama",
        "linux": "curl -fsSL https://ollama.com/install.sh | sh",
    },
    "llamacpp": {
        "darwin": "brew install llama.cpp",
        "win32": "winget install llama.cpp",
        "linux": "brew install llama.cpp",
    },
    "vllm": {
        "linux": "pip install vllm",
    },
    "comfyui": {
        "darwin": "git clone https://github.com/comfyanonymous/ComfyUI",
        "win32": "git clone https://github.com/comfyanonymous/ComfyUI",
        "linux": "git clone https://github.com/comfyanonymous/ComfyUI",
    },
    "acestep": {
        "darwin": "git clone https://github.com/ACE-Step/ACE-Step-1.5",
        "win32": "git clone https://github.com/ACE-Step/ACE-Step-1.5",
        "linux": "git clone https://github.com/ACE-Step/ACE-Step-1.5",
    },
}

_PROBE_TIMEOUT = 0.6
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
# 本机探活不走系统代理，也不跟随重定向：避免环境里的 HTTP_PROXY 或
# 本机服务返回 302 把探活引向其他地址。
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def platform_key(platform: str | None = None) -> str:
    p = (platform or sys.platform or "").lower()
    if p == "darwin":
        return "darwin"
    if p.startswith("win"):
        return "win32"
    return "linux"


def install_command(engine_id: str, platform: str | None = None) -> str:
    return str(INSTALL_COMMANDS.get(engine_id, {}).get(platform_key(platform), "") or "")


def is_local_url(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(str(url or ""))
    except Exception:
        return False
    if u.scheme not in ("http", "https"):
        return False
    return (u.hostname or "").lower() in _LOCAL_HOSTS


def _as_v1(url: str) -> str:
    u = str(url or "").strip().rstrip("/")
    if not u:
        return ""
    try:
        path = urllib.parse.urlsplit(u).path.rstrip("/")
    except Exception:
        path = ""
    if path.endswith("/v1"):
        return u
    return u + "/v1"


def _get_json(url: str, timeout: float = _PROBE_TIMEOUT):
    req = urllib.request.Request(url, headers={
        "User-Agent": "local-harness-backend-guide",
        "Accept": "application/json",
    })
    with _OPENER.open(req, timeout=timeout) as r:
        status = getattr(r, "status", 200)
        if status != 200:
            return None
        body = r.read(131072)
    if not body:
        return {}
    return json.loads(body.decode("utf-8", "replace"))


def _openai_ok(base: str) -> bool:
    try:
        obj = _get_json(base.rstrip("/") + "/models")
    except Exception:
        return False
    return isinstance(obj, dict) and isinstance(obj.get("data"), list)


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in items:
        x = str(x or "").strip().rstrip("/")
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ---------------------------------------------------------------- running probes
def _probe_lmstudio(vals: dict) -> tuple[bool, str]:
    cands: list[str] = []
    configured = str(vals.get("LOCAL_BASE_URL") or "").strip()
    if configured and is_local_url(configured):
        cands.append(_as_v1(configured))
    cands += ["http://127.0.0.1:1234/v1", "http://127.0.0.1:1235/v1"]
    for base in _dedupe(cands):
        if _openai_ok(base):
            return True, base
    return False, ""


def _probe_ollama(vals: dict) -> tuple[bool, str]:
    base = "http://127.0.0.1:11434"
    ok = False
    try:
        tags = _get_json(base + "/api/tags")
        ok = isinstance(tags, dict) and isinstance(tags.get("models"), list)
    except Exception:
        ok = False
    if not ok:
        ok = _openai_ok(base + "/v1")
    return (ok, base + "/v1") if ok else (False, "")


def _probe_llamacpp(vals: dict) -> tuple[bool, str]:
    base = "http://127.0.0.1:8080"
    ok = False
    try:
        health = _get_json(base + "/health")
        ok = isinstance(health, dict)
    except Exception:
        ok = False
    if not ok:
        ok = _openai_ok(base + "/v1")
    return (ok, base + "/v1") if ok else (False, "")


def _probe_vllm(vals: dict) -> tuple[bool, str]:
    base = "http://127.0.0.1:8000/v1"
    return (True, base) if _openai_ok(base) else (False, "")


def _probe_comfyui(vals: dict) -> tuple[bool, str]:
    cands: list[str] = []
    configured = str(vals.get("MEDIA_BASE_URL") or "").strip()
    if configured and is_local_url(configured):
        cands.append(configured.rstrip("/"))
    cands.append("http://127.0.0.1:8188")
    for base in _dedupe(cands):
        try:
            stats = _get_json(base + "/system_stats")
        except Exception:
            stats = None
        if isinstance(stats, dict) and ("system" in stats or "devices" in stats):
            return True, base
    return False, ""


# ---------------------------------------------------------------- installed probes
def _which(cmd: str) -> str:
    """按 PATH + 常见安装目录查找可执行文件（Finder 启动的 .app PATH 很短）。"""
    home = Path.home()
    extra = [
        os.environ.get("PATH", ""),
        "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
        str(home / ".local" / "bin"),
        str(home / ".lmstudio" / "bin"),
    ]
    path = os.pathsep.join(p for p in extra if p)
    try:
        return shutil.which(cmd, path=path) or ""
    except Exception:
        return ""


def _first_existing(paths) -> str:
    for p in paths:
        if not p:
            continue
        try:
            pp = Path(p).expanduser()
            if pp.exists():
                return str(pp)
        except Exception:
            continue
    return ""


def _localappdata() -> Path | None:
    raw = os.environ.get("LOCALAPPDATA", "")
    return Path(raw) if raw else None


def _installed_lmstudio(vals: dict) -> str:
    home = Path.home()
    cands: list = [
        Path("/Applications/LM Studio.app"),
        home / "Applications" / "LM Studio.app",
        _which("lms"),
        home / ".lmstudio" / "bin" / "lms",
        home / ".lmstudio" / "bin" / "lms.exe",
    ]
    la = _localappdata()
    if la is not None:
        cands += [
            la / "LM Studio" / "LM Studio.exe",
            la / "Programs" / "LM Studio" / "LM Studio.exe",
            la / "LM-Studio" / "LM Studio.exe",
        ]
    try:
        app_dir = home / "Applications"
        app_images = sorted(app_dir.glob("LM*Studio*.AppImage")) if app_dir.is_dir() else []
    except Exception:
        app_images = []
    cands += app_images
    return _first_existing(cands)


def _installed_ollama(vals: dict) -> str:
    home = Path.home()
    cands: list = [
        _which("ollama"),
        Path("/Applications/Ollama.app"),
        home / "Applications" / "Ollama.app",
        "/usr/local/bin/ollama",
        "/usr/bin/ollama",
        home / ".local" / "bin" / "ollama",
    ]
    la = _localappdata()
    if la is not None:
        cands += [la / "Programs" / "Ollama" / "ollama.exe",
                  la / "Ollama" / "ollama.exe"]
    return _first_existing(cands)


def _installed_llamacpp(vals: dict) -> str:
    for cmd in ("llama-server", "llama-cli", "llama"):
        p = _which(cmd)
        if p:
            return p
    return ""


def _installed_vllm(vals: dict) -> str:
    return _which("vllm")


def _installed_comfyui(vals: dict) -> str:
    home = Path.home()
    cands: list = []
    root = str(vals.get("BACKEND_COMFY_ROOT") or "").strip()
    if root:
        cands.append(root)
    cands += ["~/ComfyUI", "~/comfy", "~/ComfyUI-master", "~/Documents/ComfyUI"]
    cands += [Path("/Applications/ComfyUI.app"),
              home / "Applications" / "ComfyUI.app"]
    return _first_existing(cands)


def _probe_acestep(vals: dict) -> tuple[bool, str]:
    """ACE-Step REST（acestep-api）只认本机地址，HTTP 有应答即视为在监听。"""
    cands: list[str] = []
    configured = str(vals.get("MEDIA_AUDIO_BASE_URL") or "").strip()
    if configured and is_local_url(configured):
        cands.append(configured.rstrip("/"))
    cands.append("http://127.0.0.1:8001")
    for base in _dedupe(cands):
        try:
            import media_gen
            ok = bool(media_gen.probe_acestep(base, timeout=_PROBE_TIMEOUT).get("ok"))
        except Exception:
            ok = False
        if ok:
            return True, base
    return False, ""


def _installed_acestep(vals: dict) -> str:
    home = Path.home()
    cands: list = []
    root = str(vals.get("BACKEND_ACESTEP_ROOT") or "").strip()
    if root:
        cands.append(root)
    cands += ["~/ACE-Step-1.5", "~/ACE-Step1.5", "~/ace-step",
              "~/Documents/ACE-Step-1.5", "~/Documents/ACE-Step1.5"]
    for cand in cands:
        try:
            p = Path(os.path.expanduser(str(cand)))
            if p.is_dir() and ((p / "pyproject.toml").is_file()
                               or (p / "acestep").is_dir()
                               or (p / "acestep-api").exists()):
                return str(p)
        except Exception:
            continue
    for w in ("~/ai-models/ACE-Step1.5", "~/ai-models/ACE-Step-1.5"):
        try:
            p = Path(os.path.expanduser(w))
            if p.is_dir():
                return str(p)
        except Exception:
            continue
    return ""


_PROBE_FUNCS = {
    "lmstudio": _probe_lmstudio,
    "ollama": _probe_ollama,
    "llamacpp": _probe_llamacpp,
    "vllm": _probe_vllm,
    "comfyui": _probe_comfyui,
    "acestep": _probe_acestep,
}
_INSTALLED_FUNCS = {
    "lmstudio": _installed_lmstudio,
    "ollama": _installed_ollama,
    "llamacpp": _installed_llamacpp,
    "vllm": _installed_vllm,
    "comfyui": _installed_comfyui,
    "acestep": _installed_acestep,
}


def scan(values: dict | None = None, platform: str | None = None,
         probe=None, installed=None) -> list[dict]:
    """探测所有引擎，返回与 ENGINES 同序的列表。

    每项含 id / name / group / url / repo / fill_field / state /
    endpoint / found_at / command / platform。
    state: running（HTTP 探活成功）> installed（发现安装路径）> missing。
    probe / installed 可注入用于测试。
    """
    vals = values or {}
    plat = platform_key(platform)
    pfn = _PROBE_FUNCS if probe is None else probe
    ifn = _INSTALLED_FUNCS if installed is None else installed

    def one(eng: dict) -> dict:
        eid = eng["id"]
        running, endpoint = False, ""
        fn = pfn.get(eid)
        if fn is not None:
            try:
                running, endpoint = fn(vals)
            except Exception:
                running, endpoint = False, ""
        found_at = ""
        if not running:
            found_at = ""
            ifn_fn = ifn.get(eid)
            if ifn_fn is not None:
                try:
                    found_at = str(ifn_fn(vals) or "")
                except Exception:
                    found_at = ""
        state = "running" if running else ("installed" if found_at else "missing")
        return {
            **eng,
            "state": state,
            "endpoint": endpoint if running else "",
            "found_at": found_at,
            "command": install_command(eid, plat),
            "platform": plat,
        }

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(ENGINES))),
                            thread_name_prefix="backend-guide") as ex:
        return list(ex.map(one, ENGINES))
