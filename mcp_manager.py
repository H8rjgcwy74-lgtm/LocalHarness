"""
mcp_manager.py — MCP server 注册表 + 配置 + 工具放行清单（默认关闭）

职责：
  * 读写 mcp.json（server 定义 + 用户勾选放行的工具清单）
  * 按配置启动 / 终止 / 重启本地 stdio server 进程（进程组级 kill，可自由 kill）
  * 只把"用户勾选过的工具"交给 harness_core 注册成 agent 工具
  * 生命周期事件落审计（mcp.start / mcp.stop / mcp.fail）

配置放哪：`app_paths.user_dir()/mcp.json`（与 .env 同级）。
  为什么不在工作区里：工作区是 agent 的自由读写区，配置放在里面等于让 agent
  自己给自己开工具、自己换 server。放在 user_dir 后，agent 在任何权限模式下都
  写不到（工作区外路径对 agent 一律只读），harness_core 另把它列进硬禁区。
  日志同理：`user_dir()/mcp_logs/<server>.log`。

mcp.json 结构：
  {
    "version": 1,
    "servers": {
      "<name>": {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "/path"],
        "env": {},            # 额外环境变量（会并进子进程环境）
        "cwd": "",            # 工作目录，空 = 继承
        "enabled": true,      # 是否随 MCP 总开关启动
        "allowed_tools": {"read_file": true},   # 只有这里为 true 的工具才会注册给 agent
        "tools_cache": [ {name, description, inputSchema}, ... ]  # 上次发现的工具清单
      }
    }
  }
新发现的工具默认不在 allowed_tools 里 → 默认不放行，必须用户手动勾。
"""
from __future__ import annotations
import error_log

import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Any, Callable

import app_paths
from atomic_write import atomic_write
from mcp_client import MCPServer, MCPError, MCPServerKilled

MAX_TOOL_NAME = 64
_NAME_OK = re.compile(r"[^A-Za-z0-9_-]")


def config_path() -> Path:
    return app_paths.user_dir() / "mcp.json"


def log_dir() -> Path:
    return app_paths.user_dir() / "mcp_logs"


def _empty_config() -> dict:
    return {"version": 1, "servers": {}}


def load_config(path: Path | None = None) -> dict:
    """读 mcp.json；不存在 / 坏掉都退回空配置（不抛，避免卡启动）。"""
    p = Path(path) if path else config_path()
    if not p.is_file():
        return _empty_config()
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return _empty_config()
    if not isinstance(obj, dict):
        return _empty_config()
    servers = obj.get("servers")
    if not isinstance(servers, dict):
        obj["servers"] = {}
    obj.setdefault("version", 1)
    return obj


def save_config(cfg: dict, path: Path | None = None) -> Path:
    """原子写 + 0600（配置里可能有 server 的环境变量/令牌）。"""
    p = Path(path) if path else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(p, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                 mode=0o600, unique=False)
    return p


def exposed_tool_name(server: str, tool: str, taken: set[str]) -> str:
    """给模型看的工具名：mcp_<server>_<tool>，只留 [A-Za-z0-9_-]，≤64 且不重名。"""
    base = "mcp_" + _NAME_OK.sub("_", f"{server}_{tool}")
    if len(base) > MAX_TOOL_NAME:
        digest = hashlib.sha256(f"{server}/{tool}".encode()).hexdigest()[:6]
        base = base[:MAX_TOOL_NAME - 7] + "_" + digest
    name = base
    n = 2
    while name in taken:
        suffix = f"_{n}"
        name = base[:MAX_TOOL_NAME - len(suffix)] + suffix
        n += 1
    taken.add(name)
    return name


class MCPManager:
    """server 注册表。线程安全：所有状态变更在 _lock 下。"""

    def __init__(self, ws: Path, audit: Any = None,
                 on_log: Callable[[str], None] | None = None,
                 cfg_path: Path | None = None, logs: Path | None = None):
        self.ws = Path(ws)
        self.audit = audit
        self._on_log = on_log
        self._cfg_path = Path(cfg_path) if cfg_path else config_path()
        self._log_dir = Path(logs) if logs else log_dir()
        self._lock = threading.RLock()
        self._cfg = load_config(self._cfg_path)
        self._servers: dict[str, MCPServer] = {}
        self._exposed: dict[str, tuple[str, str]] = {}   # exposed -> (server, tool)

    # ---------- 内部 ----------
    def _emit(self, text: str):
        if self._on_log:
            try:
                self._on_log(text)
            except Exception as e:
                error_log.swallow("mcp_manager.MCPManager._emit", e)

    def _audit(self, event: str, data: dict):
        if self.audit is None:
            return
        try:
            self.audit.log(event, actor="system", data=data)
        except Exception as e:
            error_log.swallow("mcp_manager.MCPManager._audit", e)

    def _defs(self) -> dict:
        with self._lock:
            return self._cfg.setdefault("servers", {})

    def _server_obj(self, name: str) -> MCPServer:
        with self._lock:
            srv = self._servers.get(name)
            if srv is not None:
                return srv
            d = self._defs().get(name) or {}
            srv = MCPServer(
                name,
                d.get("command") or "",
                d.get("args") or [],
                d.get("env") or {},
                d.get("cwd") or "",
                log_dir=self._log_dir,
                on_log=self._on_log,
                ws=self.ws,
                env_allow=list(d.get("env_allow") or []),
                fs_mode=str(d.get("fs_mode") or ""),
            )
            self._servers[name] = srv
            return srv

    # ---------- 配置 ----------
    def reload_config(self) -> dict:
        with self._lock:
            self._cfg = load_config(self._cfg_path)
            return self._cfg

    def config(self) -> dict:
        with self._lock:
            return self._cfg

    def server_names(self) -> list[str]:
        return sorted(self._defs().keys())

    def server_def(self, name: str) -> dict:
        return dict(self._defs().get(name) or {})

    def _write_cfg(self):
        with self._lock:
            save_config(self._cfg, self._cfg_path)

    def set_server_enabled(self, name: str, on: bool) -> dict:
        """开关某个 server：开 → 立即启动；关 → 终止进程并保持停止。"""
        with self._lock:
            d = self._defs().setdefault(name, {})
            d["enabled"] = bool(on)
            self._write_cfg()
        if on:
            return self.start(name)
        self.stop(name, reason="disabled")
        return self.status(name)

    def set_tool_enabled(self, name: str, tool: str, on: bool):
        """勾/取消某个工具。只有勾中的工具才会注册给 agent。"""
        with self._lock:
            d = self._defs().setdefault(name, {})
            allowed = d.setdefault("allowed_tools", {})
            if on:
                allowed[tool] = True
            else:
                allowed.pop(tool, None)
            self._write_cfg()

    # ---------- 生命周期 ----------
    def start(self, name: str) -> dict:
        d = self.server_def(name)
        if not d.get("command"):
            return {"name": name, "state": "error",
                    "last_error": "mcp.json 里这个 server 没有 command"}
        srv = self._server_obj(name)
        try:
            st = srv.start()
        except MCPError as e:
            self._audit("mcp.fail", {"server": name, "error": str(e)[:200]})
            self._emit(f"[mcp {name}] 启动失败：{str(e)[:200]}\n")
            return srv.status()
        self._cache_tools(name, st.get("tool_defs") or [])
        self._audit("mcp.start", {"server": name, "pid": st.get("pid"),
                                  "tools": len(st.get("tools") or []),
                                  "fs_mode": st.get("fs_mode", ""),
                                  "fs_isolation": st.get("fs_isolation", ""),
                                  "sandbox_provider": st.get("sandbox_provider", "")})
        return self.status(name)

    def stop(self, name: str, reason: str = "user") -> dict:
        with self._lock:
            srv = self._servers.get(name)
        if srv is not None:
            srv.kill(reason=reason, by_user=(reason == "user"))
        self._audit("mcp.stop", {"server": name, "reason": reason})
        return self.status(name)

    def restart(self, name: str) -> dict:
        with self._lock:
            srv = self._servers.get(name)
        try:
            if srv is None:
                return self.start(name)
            st = srv.restart()
        except MCPError as e:
            self._audit("mcp.fail", {"server": name, "error": str(e)[:200]})
            return self.status(name)
        self._cache_tools(name, st.get("tool_defs") or [])
        self._audit("mcp.start", {"server": name, "pid": st.get("pid"),
                                  "reason": "restart",
                                  "fs_mode": st.get("fs_mode", ""),
                                  "fs_isolation": st.get("fs_isolation", ""),
                                  "sandbox_provider": st.get("sandbox_provider", "")})
        return self.status(name)

    def start_enabled(self) -> list[dict]:
        """启动所有 enabled 的 server（总开关打开 / 应用启动时调用）。"""
        out = []
        for name in self.server_names():
            if self.server_def(name).get("enabled"):
                out.append(self.start(name))
        return out

    def kill_all(self, reason: str = "app-exit"):
        """杀掉所有 server 进程组（应用退出 / 总开关关闭）。"""
        with self._lock:
            servers = list(self._servers.values())
        for srv in servers:
            try:
                srv.kill(reason=reason, by_user=False)
            except Exception as e:
                error_log.swallow("mcp_manager.MCPManager.kill_all", e)
        self._audit("mcp.stop", {"reason": reason, "all": True})

    # ---------- 工具 ----------
    def _cache_tools(self, name: str, tool_defs: list[dict]):
        with self._lock:
            d = self._defs().setdefault(name, {})
            d["tools_cache"] = [
                {"name": str(t.get("name")),
                 "description": str(t.get("description") or ""),
                 "inputSchema": t.get("inputSchema") or {"type": "object",
                                                          "properties": {}}}
                for t in tool_defs if isinstance(t, dict) and t.get("name")
            ]
            self._write_cfg()

    def refresh_tools(self, name: str) -> list[dict]:
        """重新拉工具清单并写回缓存（server 运行时才有效）。"""
        with self._lock:
            srv = self._servers.get(name)
        if srv is None:
            return []
        try:
            defs = srv.list_tools(refresh=True)
        except MCPError:
            return []
        self._cache_tools(name, defs)
        return defs

    def tool_defs(self, name: str) -> list[dict]:
        """某 server 的工具清单：运行时用活的，否则用缓存。"""
        with self._lock:
            srv = self._servers.get(name)
        if srv is not None:
            try:
                live = srv.list_tools()
            except MCPError:
                live = []
            if live:
                return live
        return list(self.server_def(name).get("tools_cache") or [])

    def allowed_tools(self, name: str) -> dict:
        return dict(self.server_def(name).get("allowed_tools") or {})

    def tool_specs(self) -> list[dict]:
        """交给 harness_core 注册的工具清单：只含"server 已启用 + 用户勾选过"的工具。"""
        specs: list[dict] = []
        taken: set[str] = set()
        with self._lock:
            self._exposed = {}
        for name in self.server_names():
            if not self.server_def(name).get("enabled"):
                continue          # 被停用的 server 不注册任何工具
            allowed = self.allowed_tools(name)
            if not allowed:
                continue
            for tdef in self.tool_defs(name):
                tname = str(tdef.get("name") or "")
                if not tname or not allowed.get(tname):
                    continue
                exposed = exposed_tool_name(name, tname, taken)
                with self._lock:
                    self._exposed[exposed] = (name, tname)
                specs.append({
                    "server": name,
                    "tool": tname,
                    "exposed": exposed,
                    "description": str(tdef.get("description") or ""),
                    "input_schema": tdef.get("inputSchema") or {"type": "object",
                                                                 "properties": {}},
                })
        return specs

    def resolve_exposed(self, exposed: str) -> tuple[str, str] | None:
        with self._lock:
            return self._exposed.get(exposed)

    def call(self, server: str, tool: str, arguments: dict | None = None) -> dict:
        """调用工具。server 没在跑就抛 MCPServerKilled（绝不偷偷自动重启）。"""
        with self._lock:
            srv = self._servers.get(server)
        if srv is None or srv.status()["state"] != "ready":
            raise MCPServerKilled(
                f"MCP server '{server}' 没有在运行（已被终止或启动失败）。"
                f"请在「任务」页重启它，或在设置里检查 mcp.json。")
        return srv.call_tool(tool, arguments or {})

    # ---------- 状态 ----------
    def status(self, name: str) -> dict:
        d = self.server_def(name)
        with self._lock:
            srv = self._servers.get(name)
        st = srv.status() if srv is not None else {
            "name": name, "state": "stopped", "pid": None, "uptime": 0.0,
            "calls": 0, "tools": [], "tool_defs": [], "last_error": "",
            "log_path": "", "command": d.get("command", ""),
            "args": list(d.get("args") or []), "server_info": {},
            "protocol": "", "instructions": "",
            "fs_mode": "", "fs_isolation": "", "sandbox_provider": "",
            "sandbox_detail": "",
        }
        st["enabled"] = bool(d.get("enabled"))
        st["allowed_tools"] = self.allowed_tools(name)
        st["tool_defs"] = self.tool_defs(name)
        st["command_line"] = " ".join(
            [str(d.get("command") or "")] + [str(a) for a in (d.get("args") or [])])
        return st

    def status_all(self) -> list[dict]:
        return [self.status(n) for n in self.server_names()]
