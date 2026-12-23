"""
dsh_plugin_manager.py — DSH / Cordis 插件兼容层（实验性，默认关闭）

职责：
  * 读写 plugins.json（与 .env 同级的用户配置，agent 不可写）
  * 启动独立的 Node sidecar（dsh_host/bootstrap.mjs）加载启用的 DSH 插件
  * 把插件通过 ctx.tools.register(defineTool(...)) 注册的工具转成 LocalHarness 工具
  * 插件以外部进程运行，每次工具调用仍由 harness_core 做关键词/源码/禁区闸门与 GUI 确认

plugins.json 结构：
  {
    "version": 1,
    "plugins": {
      "<id>": {
        "name": "<显示名>",
        "path": "/abs/path/to/plugin",
        "enabled": true,
        "config": {}
      }
    }
  }

限制（诚实声明）：
  * 只支持 Node 可加载的 JavaScript 插件（.mjs/.js/.cjs 或已构建的包）；
    TypeScript 源码需先构建，不支持 UI 扩展点。
  * 插件运行在 Node sidecar 中，以当前用户权限运行；不是内核沙箱。
  * 需要系统已安装 Node.js（不随应用打包）。
"""
from __future__ import annotations
import error_log

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import app_paths
from atomic_write import atomic_write
from proc_tree import kill_process_tree, popen_kwargs

MAX_TOOL_NAME = 64
_NAME_OK = re.compile(r"[^A-Za-z0-9_-]")


class DSHPluginError(Exception):
    """插件宿主通道错误（找不到 Node / 启动失败 / 协议错误 / 超时）。"""


class DSHRequestTimeout(DSHPluginError):
    """插件宿主在等待时间内没有响应（可区分于普通协议/进程错误）。"""

    def __init__(self, method: str, timeout: float):
        super().__init__(f"DSH plugin host request timed out ({method})")
        self.method = method
        self.timeout = float(timeout)


def config_path() -> Path:
    return app_paths.user_dir() / "plugins.json"


def log_dir() -> Path:
    return app_paths.user_dir() / "plugin_logs"


def host_script() -> Path:
    return app_paths.resource("dsh_host", "bootstrap.mjs")


def _empty_config() -> dict:
    return {"version": 1, "plugins": {}}


def load_config(path: Path | None = None) -> dict:
    p = Path(path) if path else config_path()
    if not p.is_file():
        return _empty_config()
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return _empty_config()
    if not isinstance(obj, dict):
        return _empty_config()
    if not isinstance(obj.get("plugins"), dict):
        obj["plugins"] = {}
    obj.setdefault("version", 1)
    return obj


def save_config(cfg: dict, path: Path | None = None) -> Path:
    p = Path(path) if path else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(p, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                 mode=0o600, unique=False)
    return p


def exposed_tool_name(plugin_id: str, tool: str, taken: set[str]) -> str:
    base = "dsh_" + _NAME_OK.sub("_", f"{plugin_id}_{tool}")
    if len(base) > MAX_TOOL_NAME:
        digest = hashlib.sha256(f"{plugin_id}/{tool}".encode()).hexdigest()[:6]
        base = base[:MAX_TOOL_NAME - 7] + "_" + digest
    name = base
    n = 2
    while name in taken:
        suffix = f"_{n}"
        name = base[:MAX_TOOL_NAME - len(suffix)] + suffix
        n += 1
    taken.add(name)
    return name


def _host_env() -> dict[str, str]:
    """sidecar 环境：补 PATH，并按 sandbox.sanitize_env 剔除密钥类变量。"""
    try:
        import mcp_client
        return mcp_client.augmented_env({})
    except Exception as e:
        error_log.swallow("dsh_plugin_manager._host_env", e)
        return {k: v for k, v in os.environ.items()
                if k.upper() in ("PATH", "HOME", "USER", "TMPDIR", "TEMP", "TMP",
                                 "SYSTEMROOT", "COMSPEC", "APPDATA", "LOCALAPPDATA",
                                 "LANG", "LC_ALL", "TERM", "SHELL")}


def find_node(node: str | None = None) -> str | None:
    node = node or os.environ.get("LOCAL_HARNESS_NODE") or os.environ.get("HARNESS_NODE")
    if node:
        p = Path(node).expanduser()
        return str(p) if p.is_file() else None
    env = _host_env()
    found = shutil.which("node", path=env.get("PATH"))
    if found:
        return found
    for cand in ("/opt/homebrew/bin/node", "/usr/local/bin/node",
                 str(Path.home() / ".local" / "bin" / "node")):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


_STAGE_LOCK = threading.Lock()


def _stage_windows_host(script: Path) -> Path:
    """Windows 沙箱下把 dsh_host 复制到应用数据区的可读目录。

    AppContainer/受限令牌子进程对外部盘符根（仓库在 D: 时）做 realpath/lstat 可能
    EPERM；复制到应用数据目录（通常与 %APPDATA% 同盘）再作为 extra_read 授权，
    既避免放宽源盘根 ACL，也避免 DSH 宿主路径触碰程序源码区。
    """
    try:
        import app_paths
        import shutil
        base = app_paths.user_dir() / "sandbox_runtime"
        dst_dir = base / "dsh_host"
        with _STAGE_LOCK:
            base.mkdir(parents=True, exist_ok=True)
            tmp = base / f".dsh_host-{os.getpid()}-{threading.get_ident()}"
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(script.parent, tmp, dirs_exist_ok=True)
            if dst_dir.exists():
                shutil.rmtree(dst_dir, ignore_errors=True)
            os.replace(tmp, dst_dir)
        return dst_dir / script.name
    except Exception as e:
        error_log.swallow("dsh_plugin_manager._stage_windows_host", e)
        return script


class _HostProcess:
    """一个 Node sidecar 进程 + 行分隔 JSON 通道。"""

    def __init__(self, node: str, script: Path, workspace: Path, log_path: Path,
                 on_log: Callable[[str], None] | None = None,
                 timeout: float = 30.0, sandbox_ws: Path | None = None,
                 fs_mode: str | None = None,
                 extra_read_paths: list[str | Path] | None = None):
        self.node = node
        self.script = Path(script)
        self.workspace = Path(workspace)
        self.sandbox_ws = Path(sandbox_ws).resolve() if sandbox_ws else self.workspace
        self.fs_mode_override = str(fs_mode).strip().lower() if fs_mode else ""
        self.extra_read_paths = [Path(str(p)) for p in (extra_read_paths or [])]
        self.log_path = Path(log_path)
        self.on_log = on_log
        self.timeout = float(timeout)
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._next_id = 0
        self._closed = False
        self._reader: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: list[str] = []
        self._sandbox: Any = None
        self._launch_cleanup: Callable[[], None] | None = None
        self.fs_mode = ""
        self.fs_isolation = ""
        self.sandbox_provider = ""
        self.sandbox_detail = ""

    def _emit(self, text: str):
        if self.on_log:
            try:
                self.on_log(text)
            except Exception as e:
                error_log.swallow("dsh_plugin_manager._HostProcess._emit", e)

    def _log_line(self, text: str):
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}"
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        except Exception as e:
            error_log.swallow("dsh_plugin_manager._HostProcess._log_line", e)
        self._emit(f"[dsh] {text}\n")

    def start(self) -> None:
        env = _host_env()
        if not self.script.is_file():
            raise DSHPluginError(f"dsh host script not found: {self.script}")
        raw_argv = [self.node, str(self.script)]
        cmd_argv = raw_argv
        launch_cleanup = None
        extra_read = [str(self.script.parent), str(self.node)] + [
            str(p) for p in self.extra_read_paths
        ]
        try:
            import sandbox
            mode = self.fs_mode_override
            if mode not in sandbox.EXT_FS_MODES:
                mode = sandbox.extension_fs_mode("HARNESS_DSH_FS_MODE")
            cmd_argv, sbx = sandbox.wrap_extension_argv(
                raw_argv, self.sandbox_ws, mode=mode,
                extra_read_paths=extra_read)
            if sbx.provider in ("appcontainer", "restricted"):
                # Node realpath 在 AppContainer/受限令牌下可能需要访问脚本所在盘符根；
                # 把 dsh_host 复制到应用数据目录（通常是系统盘）再只读授权。
                staged_script = _stage_windows_host(self.script)
                if staged_script != self.script:
                    raw_argv = [self.node, str(staged_script)]
                    cmd_argv = raw_argv
                    extra_read = [str(staged_script.parent), str(self.node)] + [
                        str(p) for p in self.extra_read_paths
                    ]
                # Windows AppContainer/受限令牌需要 Node 安装目录（如 DLL/依赖）可读；
                # Unix strict 保持只读放行 node 文件本身，不扩大为整个父目录。
                win_extra_read = extra_read + [str(Path(self.node).parent)]
                cmd_argv, launch_cleanup = sandbox.materialize_launch(
                    cmd_argv, self.sandbox_ws, sbx, extra_read_paths=win_extra_read)
            self._sandbox = sbx
            self._launch_cleanup = launch_cleanup
            self.fs_mode = sbx.requested
            self.fs_isolation = sbx.effective
            self.sandbox_provider = sbx.provider
            self.sandbox_detail = sbx.detail
        except Exception as e:
            if launch_cleanup is not None:
                try:
                    launch_cleanup()
                except Exception as e2:
                    error_log.swallow("dsh_plugin_manager._HostProcess.start.cleanup", e2)
            raise DSHPluginError(
                f"DSH path sandbox setup failed: {type(e).__name__}: {str(e)[:200]}. "
                f"Adjust the DSH read/write mode in Security → Plugins to retry.") from e
        try:
            self._proc = subprocess.Popen(
                cmd_argv,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(self.workspace), env=env,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                **popen_kwargs(),
            )
        except FileNotFoundError as e:
            self._run_launch_cleanup()
            raise DSHPluginError(f"Node.js not found: {self.node}") from e
        except Exception as e:
            self._run_launch_cleanup()
            raise DSHPluginError(f"failed to start DSH plugin host: {e}") from e
        sbx_note = (f" mode={self.fs_mode} sandbox={self.fs_isolation}/{self.sandbox_provider}"
                    if self.fs_isolation and self.fs_isolation != "off" else
                    (f" mode={self.fs_mode} sandbox=off" if self.fs_mode else ""))
        self._log_line(f"host started pid={self._proc.pid} node={self.node}{sbx_note}")
        self._reader = threading.Thread(target=self._read_loop,
                                        name="dsh-host-out", daemon=True)
        self._stderr_thread = threading.Thread(target=self._stderr_loop,
                                               name="dsh-host-err", daemon=True)
        self._reader.start()
        self._stderr_thread.start()

    def _read_loop(self):
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    self._log_line(f"non-JSON stdout: {line[:300]}")
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and msg.get("id") is not None:
                    self._resolve(msg)
                elif msg.get("event") == "log" or msg.get("log"):
                    self._log_line(str(msg.get("text") or msg.get("log"))[:500])
        except Exception as e:
            error_log.swallow("dsh_plugin_manager._HostProcess._read_loop", e)
        finally:
            reason = "DSH plugin host process exited"
            if self._stderr_tail:
                tail = " | ".join(self._stderr_tail[-8:])[-500:]
                reason += f" | stderr: {tail}"
            self._fail_pending(reason)

    def _stderr_loop(self):
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.rstrip()[:1000]
                self._stderr_tail.append(text)
                if len(self._stderr_tail) > 20:
                    del self._stderr_tail[:10]
                self._log_line(text)
        except Exception as e:
            error_log.swallow("dsh_plugin_manager._HostProcess._stderr_loop", e)

    def _resolve(self, msg: dict):
        mid = msg.get("id")
        with self._lock:
            slot = self._pending.pop(mid, None)
        if slot is None:
            return
        slot["result"] = msg.get("result")
        slot["error"] = msg.get("error")
        slot["event"].set()

    def _fail_pending(self, reason: str):
        with self._lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for slot in slots:
            slot["error"] = reason
            slot["event"].set()

    def request(self, method: str, params: dict | None = None,
                timeout: float | None = None) -> dict:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                raise DSHPluginError("DSH plugin host is not running")
            self._next_id += 1
            mid = self._next_id
            slot = {"event": threading.Event(), "result": None, "error": None}
            self._pending[mid] = slot
            payload = json.dumps({"id": mid, "method": method, "params": params or {}},
                                 ensure_ascii=False) + "\n"
            try:
                with self._write_lock:
                    assert self._proc.stdin is not None
                    self._proc.stdin.write(payload)
                    self._proc.stdin.flush()
            except Exception as e:
                self._pending.pop(mid, None)
                raise DSHPluginError(f"failed to write to DSH plugin host: {e}") from e
        wait_timeout = timeout if timeout is not None else self.timeout
        if not slot["event"].wait(wait_timeout):
            self._pending.pop(mid, None)
            raise DSHRequestTimeout(method, float(wait_timeout))
        if slot["error"]:
            raise DSHPluginError(str(slot["error"]))
        res = slot["result"]
        return res if isinstance(res, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> bool:
        """发送一条不等待响应的请求（如 cancel）：不阻塞调用方。"""
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return False
            self._next_id += 1
            mid = self._next_id
            payload = json.dumps({"id": mid, "method": method, "params": params or {}},
                                 ensure_ascii=False) + "\n"
            try:
                with self._write_lock:
                    assert self._proc.stdin is not None
                    self._proc.stdin.write(payload)
                    self._proc.stdin.flush()
            except Exception as e:
                error_log.swallow("dsh_plugin_manager._HostProcess.notify", e)
                return False
            return True

    def _run_launch_cleanup(self):
        cb = self._launch_cleanup
        self._launch_cleanup = None
        if cb is not None:
            try:
                cb()
            except Exception as e:
                error_log.swallow("dsh_plugin_manager._HostProcess.launch_cleanup", e)

    def stop(self, timeout: float = 3.0):
        proc = self._proc
        if proc is None:
            self._run_launch_cleanup()
            return
        try:
            if proc.poll() is None:
                try:
                    self.request("shutdown", {}, timeout=min(2.0, timeout))
                except Exception as e:
                    error_log.swallow("dsh_plugin_manager._HostProcess.stop", e)
                try:
                    proc.wait(timeout=max(0.5, timeout))
                except subprocess.TimeoutExpired:
                    kill_process_tree(proc)
                    try:
                        proc.wait(timeout=2)
                    except Exception as e:
                        error_log.swallow("dsh_plugin_manager._HostProcess.stop.wait", e)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception as e:
                    error_log.swallow("dsh_plugin_manager._HostProcess.stop.close", e)
            self._fail_pending("DSH plugin host stopped")
            self._proc = None
            self._run_launch_cleanup()


class DSHPluginManager:
    """DSH/Cordis 插件注册表。

    auto_start=False 用于总开关关闭时只看/改配置；auto_start=True 由 Agent 启动。
    """

    def __init__(self, ws: Path, audit: Any = None,
                 on_log: Callable[[str], None] | None = None,
                 cfg_path: Path | None = None, logs: Path | None = None,
                 node: str | None = None, auto_start: bool = False,
                 call_timeout: float = 120.0):
        self.ws = Path(ws)
        # DSH 插件的 workspace 服务与 sidecar cwd 只指向用户工作区（Agent.ws/workspace），
        # 不再把包含 audit/sessions/logs 的 Agent 数据根当工作区暴露给插件。
        self.workspace = self.ws / "workspace"
        self.audit = audit
        self._on_log = on_log
        self._cfg_path = Path(cfg_path) if cfg_path else config_path()
        self._log_dir = Path(logs) if logs else log_dir()
        self._node_arg = node
        self._call_timeout = float(call_timeout) if call_timeout and call_timeout > 0 else 120.0
        self._lock = threading.RLock()
        self._cfg = load_config(self._cfg_path)
        self._host: _HostProcess | None = None
        self._status: dict[str, dict] = {}
        self._specs: list[dict] = []
        self._active_calls: dict[str, _HostProcess] = {}
        self._host_error = ""
        self._live = False
        if auto_start:
            self.start_enabled()

    # ---------- 基础 ----------
    def _emit(self, text: str):
        if self._on_log:
            try:
                self._on_log(text)
            except Exception as e:
                error_log.swallow("dsh_plugin_manager.DSHPluginManager._emit", e)

    def _audit(self, event: str, data: dict):
        if self.audit is None:
            return
        try:
            self.audit.log(event, actor="system", data=data)
        except Exception as e:
            error_log.swallow("dsh_plugin_manager.DSHPluginManager._audit", e)

    def _defs(self) -> dict:
        with self._lock:
            return self._cfg.setdefault("plugins", {})

    def config(self) -> dict:
        with self._lock:
            return self._cfg

    def reload_config(self) -> dict:
        with self._lock:
            self._cfg = load_config(self._cfg_path)
            return self._cfg

    def _write_cfg(self):
        with self._lock:
            save_config(self._cfg, self._cfg_path)

    def plugin_ids(self) -> list[str]:
        return sorted(self._defs().keys())

    def plugin_def(self, plugin_id: str) -> dict:
        return dict(self._defs().get(plugin_id) or {})

    # ---------- 配置修改 ----------
    def set_enabled(self, plugin_id: str, on: bool) -> dict:
        with self._lock:
            d = self._defs().setdefault(plugin_id, {})
            d["enabled"] = bool(on)
            self._write_cfg()
        if self._live:
            self.reload()
        return self.status(plugin_id)

    def add_plugin(self, path: str | Path) -> str:
        """引用一个本地插件目录/入口文件；写回 plugins.json（enabled=true）。"""
        p = Path(str(path)).expanduser().resolve()
        if not p.exists():
            raise DSHPluginError(f"plugin path does not exist: {p}")
        name = p.stem if p.is_file() else p.name
        if p.is_dir():
            pkg = p / "package.json"
            if pkg.is_file():
                try:
                    obj = json.loads(pkg.read_text(encoding="utf-8"))
                    if isinstance(obj, dict) and obj.get("name"):
                        name = str(obj["name"])
                except Exception as e:
                    error_log.swallow("dsh_plugin_manager.add_plugin.pkg", e)
        base_id = _NAME_OK.sub("_", name.split("/")[-1]) or "plugin"
        base_id = base_id[:40]
        with self._lock:
            defs = self._defs()
            pid = base_id
            n = 2
            while pid in defs:
                pid = f"{base_id}_{n}"
                n += 1
            defs[pid] = {"name": name, "path": str(p), "enabled": True, "config": {}}
            self._write_cfg()
        if self._live:
            self.reload()
        return pid

    def remove_plugin(self, plugin_id: str) -> bool:
        with self._lock:
            existed = self._defs().pop(plugin_id, None) is not None
            if existed:
                self._write_cfg()
        if existed and self._live:
            self.reload()
        return existed

    # ---------- 生命周期 ----------
    def _stop_host(self, reason: str = "reload"):
        host = self._host
        self._host = None
        if host is not None:
            host.stop()
        with self._lock:
            self._status.clear()
            self._specs = []
        if reason != "reload":
            self._audit("dsh_plugins.stop", {"reason": reason})

    def start_enabled(self):
        return self.reload()

    def reload(self) -> dict:
        """按 plugins.json 重启 sidecar 并加载 enabled 插件。"""
        with self._lock:
            self._live = True
        self._stop_host("reload")
        with self._lock:
            self._host_error = ""
        cfg = load_config(self._cfg_path)
        with self._lock:
            self._cfg = cfg
            defs = dict(cfg.get("plugins") or {})
        plugins = []
        for pid in sorted(defs.keys()):
            d = defs.get(pid) or {}
            if not d.get("enabled"):
                continue
            plugins.append({
                "id": pid,
                "name": str(d.get("name") or pid),
                "path": str(d.get("path") or ""),
                "config": d.get("config") if isinstance(d.get("config"), dict) else {},
            })
        if not plugins:
            with self._lock:
                for pid, d in defs.items():
                    self._status[pid] = {
                        "id": pid, "name": str(d.get("name") or pid),
                        "path": str(d.get("path") or ""),
                        "enabled": bool(d.get("enabled")),
                        "state": "disabled", "error": "", "tools": [],
                    }
            return self.status_all()
        node = find_node(self._node_arg)
        if not node:
            self._set_host_error("Node.js not found (install Node.js 20+ to use DSH plugins)")
            return self.status_all()
        script = host_script()
        if not script.is_file():
            self._set_host_error(f"DSH host script not found: {script}")
            return self.status_all()
        try:
            self.workspace.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self._set_host_error(f"cannot create workspace: {e}")
            return self.status_all()
        plugin_read_paths = [str(p.get("path") or "") for p in plugins
                             if str(p.get("path") or "").strip()]
        host = _HostProcess(node, script, self.workspace,
                            self._log_dir / "host.log", on_log=self._on_log,
                            sandbox_ws=self.ws,
                            extra_read_paths=plugin_read_paths)
        try:
            host.start()
            res = host.request("load", {"workspace": str(self.workspace.resolve()), "plugins": plugins},
                               timeout=45.0)
        except Exception as e:
            try:
                host.stop()
            except Exception as e2:
                error_log.swallow("dsh_plugin_manager.reload.stop", e2)
            self._set_host_error(f"{type(e).__name__}: {str(e)[:300]}")
            self._audit("dsh_plugins.fail", {"error": str(e)[:300]})
            self._emit(f"[dsh] load failed: {str(e)[:300]}\n")
            return self.status_all()
        with self._lock:
            self._host = host
            self._status = {}
            for p in res.get("plugins") or []:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or "")
                if not pid:
                    continue
                self._status[pid] = {
                    "id": pid,
                    "name": str(p.get("name") or pid),
                    "path": str(p.get("path") or ""),
                    "enabled": True,
                    "state": "ready" if p.get("status") == "loaded" else "error",
                    "error": str(p.get("error") or ""),
                    "tools": [],
                }
            taken: set[str] = set()
            specs: list[dict] = []
            for spec in res.get("tools") or []:
                if not isinstance(spec, dict):
                    continue
                pid = str(spec.get("plugin_id") or "")
                tool = str(spec.get("tool") or "")
                if not pid or not tool:
                    continue
                exposed = exposed_tool_name(pid, tool, taken)
                entry = {
                    "plugin_id": pid,
                    "plugin_name": str(spec.get("plugin_name") or pid),
                    "tool": tool,
                    "exposed": exposed,
                    "description": str(spec.get("description") or ""),
                    "input_schema": spec.get("input_schema") or {
                        "type": "object", "properties": {}},
                }
                specs.append(entry)
                st = self._status.get(pid)
                if st is not None:
                    st["tools"].append({
                        "name": tool, "exposed": exposed,
                        "description": entry["description"],
                    })
            self._specs = specs
            for pid, st in self._status.items():
                self._emit(f"[dsh] {pid}: {st['state']} "
                           f"({len(st.get('tools') or [])} tool(s))"
                           f"{(' — ' + st['error']) if st.get('error') else ''}\n")
            self._audit("dsh_plugins.start", {
                "plugins": len(plugins),
                "ready": sum(1 for s in self._status.values() if s["state"] == "ready"),
                "tools": len(specs),
                "fs_mode": host.fs_mode,
                "fs_isolation": host.fs_isolation,
                "sandbox_provider": host.sandbox_provider,
            })
        return self.status_all()

    def _set_host_error(self, msg: str):
        with self._lock:
            self._host_error = msg
            self._specs = []
            for pid, d in self._defs().items():
                self._status[pid] = {
                    "id": pid, "name": str(d.get("name") or pid),
                    "path": str(d.get("path") or ""),
                    "enabled": bool(d.get("enabled")),
                    "state": "error" if d.get("enabled") else "disabled",
                    "error": msg if d.get("enabled") else "",
                    "tools": [],
                }

    def kill_all(self, reason: str = "app-exit"):
        with self._lock:
            self._live = False
        self._stop_host(reason)

    def status(self, plugin_id: str) -> dict:
        with self._lock:
            if plugin_id in self._status:
                return dict(self._status[plugin_id])
            d = self._defs().get(plugin_id) or {}
            return {
                "id": plugin_id,
                "name": str(d.get("name") or plugin_id),
                "path": str(d.get("path") or ""),
                "enabled": bool(d.get("enabled")),
                "state": "disabled" if d and not d.get("enabled") else "stopped",
                "error": "", "tools": [],
            }

    def status_all(self) -> list[dict]:
        with self._lock:
            out: list[dict] = []
            for pid in sorted(self._defs().keys()):
                out.append(self.status(pid))
            return out

    def host_error(self) -> str:
        with self._lock:
            return self._host_error

    # ---------- 调用 ----------
    def tool_specs(self) -> list[dict]:
        with self._lock:
            return [dict(s) for s in self._specs]

    def call(self, plugin_id: str, tool: str, arguments: dict | None = None,
             timeout: float | None = None, session_id: str = "") -> dict:
        host = self._host
        if host is None:
            msg = self._host_error or "DSH plugin host is not running"
            return {"ok": False, "is_error": True, "text": msg}
        wait = float(timeout) if (timeout is not None and timeout > 0) else self._call_timeout
        call_id = uuid.uuid4().hex[:12]
        with self._lock:
            self._active_calls[call_id] = (host, str(session_id or ""))
        grace = min(1.0, max(0.15, wait * 0.1))
        try:
            res = host.request("call", {
                "plugin": plugin_id,
                "tool": tool,
                "arguments": arguments if isinstance(arguments, dict) else {},
                "call_id": call_id,
                "timeout_ms": max(1, int(wait * 1000)),
            }, timeout=wait + grace)
        except DSHRequestTimeout as e:
            # host 侧超时器没来得及回应（例如插件同步阻塞了事件循环）：
            # 先通知取消，再确认 host 是否还活着；无响应则回收并重启 sidecar。
            self._cancel_call(host, call_id, "timeout")
            self._recover_if_unresponsive(host)
            self._audit("dsh_plugin.timeout", {
                "plugin": plugin_id, "tool": tool, "timeout": round(wait, 3)})
            return {"ok": False, "is_error": True,
                    "text": (f"[DSH_PLUGIN_TIMEOUT] plugin call timed out after "
                             f"{wait:g}s: {plugin_id}/{tool}")}
        except Exception as e:
            return {"ok": False, "is_error": True,
                    "text": f"{type(e).__name__}: {str(e)[:200]}"}
        finally:
            with self._lock:
                self._active_calls.pop(call_id, None)
        if not isinstance(res, dict):
            return {"ok": False, "is_error": True, "text": "invalid host response"}
        return {
            "ok": bool(res.get("ok")),
            "is_error": bool(res.get("is_error")),
            "text": str(res.get("text") or ""),
        }

    def _cancel_call(self, host: _HostProcess, call_id: str, reason: str) -> bool:
        try:
            return bool(host.notify("cancel", {"call_id": call_id, "reason": reason}))
        except Exception as e:
            error_log.swallow("dsh_plugin_manager._cancel_call", e)
            return False

    def cancel_active(self, reason: str = "cancelled",
                      session_id: str | None = None) -> int:
        """请求取消当前正在执行的插件调用（例如用户点「停止」）。

        session_id 给定时只取消该会话发起的调用（多会话并发时停止 A 不误伤 B）；
        不传则取消全部（兼容旧调用）。
        通过非阻塞的 cancel 通知发送；插件是否立即响应取决于其是否尊重 AbortSignal，
        但 sidecar 的调用包装会在收到 cancel 后立即返回，不会继续阻塞对话回合。
        """
        with self._lock:
            active = list(self._active_calls.items())
        count = 0
        for cid, entry in active:
            if isinstance(entry, tuple) and len(entry) == 2:
                host, csid = entry
            else:
                host, csid = entry, ""
            if session_id is not None and str(csid or "") != str(session_id or ""):
                continue
            if self._cancel_call(host, cid, reason):
                count += 1
        if count:
            self._emit(f"[dsh] cancel requested for {count} active call(s)\n")
        return count

    def _recover_if_unresponsive(self, host: _HostProcess) -> None:
        """Python 侧超时后检查 host 是否还能响应；卡死则重启 sidecar。"""
        if self._host is not host:
            return
        try:
            host.request("list_tools", {}, timeout=1.5)
            return
        except Exception as e:
            error_log.swallow("dsh_plugin_manager._recover_if_unresponsive.ping", e)
        self._emit("[dsh] plugin host unresponsive after timeout; restarting sidecar\n")
        self._audit("dsh_plugins.restart", {"reason": "unresponsive-after-timeout"})
        try:
            self.reload()
        except Exception as e:
            error_log.swallow("dsh_plugin_manager._recover_if_unresponsive.reload", e)
