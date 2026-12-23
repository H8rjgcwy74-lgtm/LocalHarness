"""
mcp_client.py — 极简 MCP stdio 客户端（零第三方依赖）

为什么不用官方 `mcp` SDK：
  1. 依赖体积：mcp 1.x / 2.x 会拖进 starlette / uvicorn / sse-starlette / pyjwt[crypto]
     / jsonschema / pydantic-settings 等一串服务端依赖，打包体积和 bootstrap 风险都变大
     （本项目踩过"清单漏依赖 → 新机器 bootstrap 直接废"的坑）。
  2. 进程控制：我们要求"能像后台任务一样自由 kill server 进程"。SDK 的 stdio_client
     把子进程藏在 anyio task group 里，拿不到 pid；这里自己 Popen(start_new_session=True)
     → killpg(SIGKILL) 精确杀整个进程组，和 task_runner 的做法一致。
  3. 我们只需要客户端一侧（stdio 本地 server），不需要 server / HTTP / SSE / 鉴权。

协议依据（MCP 规范 + 官方 SDK 1.30.0 源码核对）：
  * stdio 传输：每行一条 JSON-RPC 2.0 消息，UTF-8，`\\n` 分隔，消息内不含换行。
  * 握手：initialize(protocolVersion, capabilities, clientInfo) → 服务端返回
    protocolVersion / capabilities / serverInfo / instructions → 客户端发
    notifications/initialized（通知，无 id）。
  * 工具：tools/list（可用 nextCursor 翻页）→ tools/call(name, arguments)
    → CallToolResult{content: [ContentBlock], structuredContent?, isError}。
  * ContentBlock：text / image / audio / resource(embedded) / resource_link。
  * 客户端不声明 sampling / roots / elicitation 能力；服务端若仍发请求，
    只应答 ping，其余一律 -32601 Method not found。

本模块只负责"一个 server 进程 + 一条 JSON-RPC 通道"，不含权限治理；
治理（确认 / 关键词闸门 / 结果包裹 / 审计）在 harness_core 的工具工厂里。
"""
from __future__ import annotations
import error_log
from proc_tree import kill_process_tree, popen_kwargs

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

# 我们支持的协议版本；服务端可返回它自己的版本，按服务端返回的为准继续。
PROTOCOL_VERSION = "2025-11-25"
CLIENT_INFO = {"name": "local-harness", "version": "1.0"}

# 单次 tools/call 的结果文本上限（与 run_bash 的 20000 字符一致，防撑爆上下文）
MAX_RESULT_CHARS = 20000
# 日志文件超过这个大小就轮转一次
LOG_ROTATE_BYTES = 2 * 1024 * 1024

_STATE_STOPPED = "stopped"
_STATE_STARTING = "starting"
_STATE_READY = "ready"
_STATE_ERROR = "error"
_STATE_KILLED = "killed"
_STATE_EXITED = "exited"


class MCPError(Exception):
    """MCP 通道层错误（启动失败 / 超时 / 协议错误 / 进程退出）。"""


class MCPServerKilled(MCPError):
    """server 进程被用户终止（kill），不是崩溃。"""


# ------------------------------------------------------------
# 环境：打包成 .app 后从 Finder 双击启动，PATH 只有系统默认那几条，
# npx / uvx / node 常常找不到。这里补一次登录 shell 的 PATH + 常见安装目录。
# ------------------------------------------------------------
_COMMON_BIN = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
               str(Path.home() / ".local" / "bin"), str(Path.home() / "bin"))
_login_path_cache: str | None = None
_login_path_lock = threading.Lock()


def _login_shell_path() -> str:
    """跑一次登录 shell 拿用户真实 PATH（结果缓存，只算一次）。"""
    global _login_path_cache
    with _login_path_lock:
        if _login_path_cache is not None:
            return _login_path_cache
        val = ""
        shell = os.environ.get("SHELL") or "/bin/zsh"
        try:
            r = subprocess.run([shell, "-lc", 'printf %s "$PATH"'],
                               capture_output=True, text=True, timeout=5)
            val = (r.stdout or "").strip()
        except Exception:
            val = ""
        _login_path_cache = val
        return val


def augmented_env(extra: dict[str, str] | None = None,
                  allow: set[str] | list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """MCP 子进程环境：清洗后的 os.environ + 登录 shell PATH + 常见 bin 目录 + 显式 env。

    默认按 sandbox.sanitize_env 剔除 key/token/secret 等敏感变量；确实需要继承的
    变量名可用 HARNESS_EXT_ENV_ALLOW 或 mcp.json 里的 env_allow 显式保留。
    mcp.json 的 env 是在清洗后叠加的，因此 server 自己声明的变量不会被过滤。
    """
    src = dict(os.environ)
    try:
        import sandbox
        allowed = set(str(x) for x in (allow or ())) | sandbox.extension_env_allow()
        src, _removed = sandbox.sanitize_env(src, allowed)
    except Exception as e:
        error_log.swallow("mcp_client.augmented_env", e)
        keep = {"PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TEMP", "TMP",
                "SYSTEMROOT", "COMSPEC", "APPDATA", "LOCALAPPDATA", "LANG",
                "LC_ALL", "TERM", "SHELL"}
        src = {k: v for k, v in src.items() if k.upper() in keep}
    env = dict(src)
    parts: list[str] = [p for p in (env.get("PATH") or "").split(os.pathsep) if p]
    for p in (_login_shell_path().split(os.pathsep) + list(_COMMON_BIN)):
        p = p.strip()
        if p and p not in parts:
            parts.append(p)
    env["PATH"] = os.pathsep.join(parts)
    for k, v in (extra or {}).items():
        env[str(k)] = str(v)
    return env


class MCPServer:
    """一个本地 stdio MCP server：持有进程 + JSON-RPC 通道 + 工具清单。

    线程安全：请求可从任意线程发起（工具调用跑在 agent 线程里），
    写 stdin 用 _write_lock，状态用 _lock。
    """

    def __init__(self, name: str, command: str, args: list[str] | None = None,
                 env: dict[str, str] | None = None, cwd: str | None = None,
                 log_dir: Path | None = None, startup_timeout: float = 30.0,
                 request_timeout: float = 120.0,
                 on_log: Callable[[str], None] | None = None,
                 ws: Path | None = None,
                 env_allow: list[str] | None = None,
                 fs_mode: str | None = None):
        self.name = str(name)
        self.command = str(command)
        self.args = [str(a) for a in (args or [])]
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.cwd = str(cwd) if cwd else ""
        self.log_dir = Path(log_dir) if log_dir else None
        self.startup_timeout = float(startup_timeout)
        self.request_timeout = float(request_timeout)
        self._on_log = on_log
        self.ws = Path(ws).resolve() if ws else None
        self.env_allow = [str(x) for x in (env_allow or [])]
        self.fs_mode_override = str(fs_mode).strip().lower() if fs_mode else ""
        self._sandbox: Any = None
        self._launch_cleanup: Callable[[], None] | None = None

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._pending: dict[int, dict[str, Any]] = {}
        self._next_id = 0
        self._reader: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._state = _STATE_STOPPED
        self._last_error = ""
        self._started_at = 0.0
        self._calls = 0
        self._tools: list[dict] = []
        self._tools_stale = False
        self._server_info: dict = {}
        self._instructions = ""
        self._protocol_version = ""
        self._log_path: Path | None = None
        self._killed_by_user = False

    # ---------- 日志 ----------
    def _log(self, text: str):
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}"
        p = self._log_path
        if p is not None:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                with p.open("a", encoding="utf-8", errors="replace") as f:
                    f.write(line + "\n")
            except Exception as e:
                error_log.swallow("mcp_client.MCPServer._log", e)
        if self._on_log:
            try:
                self._on_log(f"[mcp {self.name}] {text}\n")
            except Exception as e:
                error_log.swallow("mcp_client.MCPServer._log", e)

    def _prepare_log(self):
        if self.log_dir is None:
            self._log_path = None
            return
        safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in self.name) or "server"
        p = Path(self.log_dir) / f"{safe}.log"
        try:
            if p.exists() and p.stat().st_size > LOG_ROTATE_BYTES:
                p.replace(p.with_suffix(".log.1"))
        except Exception as e:
            error_log.swallow("mcp_client.MCPServer._prepare_log", e)
        self._log_path = p

    # ---------- 生命周期 ----------
    def start(self) -> dict:
        """启动进程 + 握手 + 拉工具清单。失败抛 MCPError。"""
        with self._lock:
            if self._state in (_STATE_STARTING, _STATE_READY):
                return self.status()
            self._state = _STATE_STARTING
            self._last_error = ""
            self._killed_by_user = False
            self._calls = 0
            self._tools = []
            self._tools_stale = False
        self._prepare_log()
        raw_argv = [self.command] + self.args
        cmd_argv = raw_argv
        sbx: Any = None
        launch_cleanup = None
        child_env = augmented_env(self.env, allow=self.env_allow)
        if self.ws is not None:
            extra_read: list[Path] = []
            try:
                import sandbox
                mode = self.fs_mode_override
                if mode not in sandbox.EXT_FS_MODES:
                    mode = sandbox.extension_fs_mode("HARNESS_MCP_FS_MODE")
                cmd_path = Path(self.command).expanduser()
                resolved = str(cmd_path) if cmd_path.is_absolute() else ""
                if not resolved:
                    found = shutil.which(self.command, path=child_env.get("PATH"))
                    resolved = found or ""
                if resolved:
                    rp = Path(resolved).expanduser()
                    try:
                        rp = rp.resolve()
                    except OSError:
                        pass
                    if rp.exists():
                        extra_read.append(rp if rp.is_dir() else rp.parent)
                # 兼容 `python3 /some/dir/server.py` 一类入口：把 args 中真实存在的
                # 文件（脚本/配置）加入只读路径；不把父目录整体放行。
                for arg in self.args:
                    cand = str(arg).strip()
                    if not cand:
                        continue
                    if cand.startswith("-"):
                        if "=" not in cand:
                            continue
                        cand = cand.split("=", 1)[1].strip()
                    if not cand or cand.startswith("-"):
                        continue
                    ap = Path(cand).expanduser()
                    if not ap.is_absolute():
                        base = Path(self.cwd).expanduser() if self.cwd else Path.cwd()
                        ap = base / ap
                    try:
                        arp = ap.resolve()
                    except OSError:
                        continue
                    if arp.is_file():
                        extra_read.append(arp)
                cmd_argv, sbx = sandbox.wrap_extension_argv(
                    raw_argv, self.ws, mode=mode, extra_read_paths=extra_read)
                if sbx.provider in ("appcontainer", "restricted"):
                    cmd_argv, launch_cleanup = sandbox.materialize_launch(
                        cmd_argv, self.ws, sbx, extra_read_paths=extra_read)
            except Exception as e:
                if launch_cleanup is not None:
                    try:
                        launch_cleanup()
                    except Exception as e2:
                        error_log.swallow("mcp_client.MCPServer.start.cleanup", e2)
                    launch_cleanup = None
                msg = (f"MCP 路径保护初始化失败：{type(e).__name__}: {str(e)[:200]}。"
                       f"可在「安全 → 插件」调整 MCP 读写范围后重试。")
                self._set_error(msg)
                raise MCPError(msg) from e
        with self._lock:
            self._sandbox = sbx
            self._launch_cleanup = launch_cleanup
        sbx_note = (f" [sandbox={sbx.effective}/{sbx.provider}]"
                    if sbx is not None and sbx.effective != "off" else "")
        self._log(f"starting: {self.command} {' '.join(self.args)}{sbx_note}")
        try:
            proc = subprocess.Popen(
                cmd_argv,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                cwd=self.cwd or None, env=child_env,
                **popen_kwargs())   # 独立进程组/会话 → 可精确杀整棵树
        except FileNotFoundError as e:
            self._run_launch_cleanup()
            self._set_error(f"找不到可执行文件 {self.command!r}（{e}）。"
                            f"npx 需要 Node、uvx 需要 uv；请确认已安装且路径正确。")
            raise MCPError(self._last_error) from e
        except Exception as e:
            self._run_launch_cleanup()
            self._set_error(f"启动失败：{type(e).__name__}: {str(e)[:200]}")
            raise MCPError(self._last_error) from e

        with self._lock:
            self._proc = proc
            self._started_at = time.time()
        self._reader = threading.Thread(target=self._read_loop, name=f"mcp-{self.name}-out",
                                        daemon=True)
        self._reader.start()
        self._stderr_thread = threading.Thread(target=self._stderr_loop,
                                               name=f"mcp-{self.name}-err", daemon=True)
        self._stderr_thread.start()

        try:
            res = self._request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},          # 不声明 sampling/roots/elicitation
                "clientInfo": CLIENT_INFO,
            }, timeout=self.startup_timeout)
            with self._lock:
                self._protocol_version = str(res.get("protocolVersion") or "")
                self._server_info = dict(res.get("serverInfo") or {})
                self._instructions = str(res.get("instructions") or "")
            self._notify("notifications/initialized")
            self._tools = self._fetch_tools()
            with self._lock:
                self._state = _STATE_READY
            self._log(f"ready: pid={proc.pid} protocol={self._protocol_version} "
                      f"server={self._server_info.get('name','?')} tools={len(self._tools)}")
            return self.status()
        except MCPServerKilled:
            raise
        except Exception as e:
            detail = self._stderr_tail()
            msg = f"握手失败：{str(e)[:200]}"
            if detail:
                msg += f" | stderr: {detail}"
            self._set_error(msg)
            self.kill(reason="startup-failed", by_user=False, final_state=_STATE_ERROR)
            raise MCPError(msg) from e

    def _run_launch_cleanup(self):
        with self._lock:
            cb = self._launch_cleanup
            self._launch_cleanup = None
        if cb is not None:
            try:
                cb()
            except Exception as e:
                error_log.swallow("mcp_client.MCPServer.launch_cleanup", e)

    def kill(self, reason: str = "user", by_user: bool = True,
             final_state: str | None = None):
        """SIGKILL 整个进程组（等价 pkill -9 <pgid>，不靠名字匹配、不误伤）。"""
        with self._lock:
            proc = self._proc
        if proc is not None:
            kill_process_tree(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception as e:
                    error_log.swallow("mcp_client.MCPServer.kill", e)
        self._run_launch_cleanup()
        self._fail_pending(MCPServerKilled(f"server '{self.name}' was killed ({reason})"))
        with self._lock:
            self._proc = None
            self._killed_by_user = bool(by_user)
            if final_state:
                self._state = final_state
            else:
                self._state = _STATE_KILLED if by_user else _STATE_STOPPED
            if by_user:
                self._last_error = ""
        self._log(f"killed ({reason})")

    def restart(self) -> dict:
        self.kill(reason="restart", by_user=False)
        return self.start()

    def shutdown(self):
        """应用退出时调用：杀掉进程组，不留孤儿。"""
        self.kill(reason="app-exit", by_user=False)

    # ---------- JSON-RPC ----------
    def _send(self, obj: dict):
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise MCPError(f"server '{self.name}' is not running")
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except Exception as e:
                raise MCPError(f"write failed: {type(e).__name__}: {str(e)[:120]}") from e

    def _notify(self, method: str, params: dict | None = None):
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def _request(self, method: str, params: dict | None = None,
                 timeout: float | None = None) -> dict:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            slot: dict[str, Any] = {"event": threading.Event(), "result": None,
                                    "error": None, "exc": None}
            self._pending[rid] = slot
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(msg)
        except Exception:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        tmo = self.request_timeout if timeout is None else timeout
        if not slot["event"].wait(tmo):
            with self._lock:
                self._pending.pop(rid, None)
            raise MCPError(f"{method} timed out after {tmo:.0f}s")
        with self._lock:
            self._pending.pop(rid, None)
        if slot["exc"] is not None:
            raise slot["exc"]
        if slot["error"] is not None:
            err = slot["error"]
            raise MCPError(f"{method} failed: {err.get('message','?')} "
                           f"(code={err.get('code')})")
        return slot["result"] if isinstance(slot["result"], dict) else {}

    def _fail_pending(self, exc: Exception):
        with self._lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for s in slots:
            s["exc"] = exc          # 保留原始异常类型（killed vs 崩溃要能区分）
            s["error"] = {"code": -32000, "message": str(exc)}
            s["event"].set()

    def _read_loop(self):
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    # 规范要求 server 不往 stdout 写非 JSON；真写了只记日志不崩
                    self._log(f"non-JSON stdout: {line[:200]}")
                    continue
                if not isinstance(msg, dict):
                    self._log(f"unexpected stdout message: {line[:200]}")
                    continue
                self._dispatch(msg)
        except Exception as e:
            self._log(f"reader stopped: {type(e).__name__}: {str(e)[:120]}")
        finally:
            self._on_eof()

    def _dispatch(self, msg: dict):
        # 响应（带 id 且有 result/error）
        if "id" in msg and ("result" in msg or "error" in msg):
            try:
                rid = int(msg["id"])
            except (TypeError, ValueError):
                self._log(f"response with non-int id: {str(msg)[:160]}")
                return
            with self._lock:
                slot = self._pending.get(rid)
            if slot is None:
                self._log(f"response for unknown id {rid}")
                return
            slot["result"] = msg.get("result")
            slot["error"] = msg.get("error")
            slot["event"].set()
            return
        method = msg.get("method")
        if not method:
            return
        if "id" in msg:
            # 服务端 → 客户端请求：只应答 ping，其余明确拒绝
            self._answer_server_request(msg)
            return
        # 通知
        if method == "notifications/tools/list_changed":
            with self._lock:
                self._tools_stale = True
            self._log("tools list changed (notification)")
        elif method in ("notifications/message", "notifications/progress"):
            pass   # 日志类通知，忽略（stderr 已有）
        else:
            self._log(f"notification: {method}")

    def _answer_server_request(self, msg: dict):
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        try:
            if method == "ping":
                self._send({"jsonrpc": "2.0", "id": rid, "result": {}})
            else:
                self._send({"jsonrpc": "2.0", "id": rid, "error": {
                    "code": -32601, "message": f"method not found: {method}"}})
                self._log(f"rejected server request: {method}")
        except Exception as e:
            self._log(f"failed to answer server request {method}: {str(e)[:100]}")

    def _stderr_loop(self):
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw in proc.stderr:
                line = raw.rstrip("\n")
                if line:
                    self._log(f"stderr: {line[:500]}")
        except Exception as e:
            error_log.swallow("mcp_client.MCPServer._stderr_loop", e)

    def _on_eof(self):
        """stdout 关闭：进程退出或被杀。"""
        with self._lock:
            proc = self._proc
            killed = self._killed_by_user
            state = self._state
        if proc is not None:
            try:
                proc.wait(timeout=2)
            except Exception as e:
                error_log.swallow("mcp_client.MCPServer._on_eof", e)
        self._fail_pending(MCPError(f"server '{self.name}' exited"))
        with self._lock:
            if state in (_STATE_READY, _STATE_STARTING):
                if killed:
                    self._state = _STATE_KILLED
                else:
                    self._state = _STATE_EXITED
                    tail = self._stderr_tail()
                    self._last_error = ("进程退出" +
                                        (f"：{tail}" if tail else ""))
        self._log(f"stdout closed (state={self._state})")

    def _stderr_tail(self, limit: int = 400) -> str:
        p = self._log_path
        if p is None or not p.exists():
            return ""
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""
        lines = [ln for ln in text.splitlines() if "stderr:" in ln]
        return " / ".join(lines[-3:])[:limit]

    def _set_error(self, msg: str):
        with self._lock:
            self._state = _STATE_ERROR
            self._last_error = msg
        self._log(f"error: {msg}")

    # ---------- 工具 ----------
    def _fetch_tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = ""
        for _ in range(50):          # 翻页保护：最多 50 页
            params = {"cursor": cursor} if cursor else {}
            res = self._request("tools/list", params or None, timeout=self.startup_timeout)
            batch = res.get("tools")
            if isinstance(batch, list):
                for tdef in batch:
                    if isinstance(tdef, dict) and tdef.get("name"):
                        tools.append(tdef)
            cursor = str(res.get("nextCursor") or "")
            if not cursor:
                break
        return tools

    def list_tools(self, refresh: bool = False) -> list[dict]:
        """工具清单（默认用缓存；refresh=True 或服务端通知过变更则重新拉）。"""
        with self._lock:
            stale = self._tools_stale
            cached = list(self._tools)
        if not refresh and not stale:
            return cached
        if self._state != _STATE_READY:
            return cached
        fresh = self._fetch_tools()
        with self._lock:
            self._tools = fresh
            self._tools_stale = False
        return list(fresh)

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        """调用工具。返回 {ok, text, is_error, structured}；通道错误抛 MCPError。"""
        res = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        with self._lock:
            self._calls += 1
        is_error = bool(res.get("isError"))
        text = render_content(res.get("content"), res.get("structuredContent"))
        return {"ok": not is_error, "is_error": is_error, "text": text,
                "structured": res.get("structuredContent")}

    # ---------- 状态 ----------
    def status(self) -> dict:
        with self._lock:
            proc = self._proc
            uptime = (time.time() - self._started_at) if (
                self._state in (_STATE_READY, _STATE_STARTING) and self._started_at) else 0.0
            return {
                "name": self.name,
                "state": self._state,
                "pid": proc.pid if proc is not None and proc.poll() is None else None,
                "uptime": round(uptime, 1),
                "calls": self._calls,
                "tools": [str(t.get("name")) for t in self._tools],
                "tool_defs": [dict(t) for t in self._tools],
                "last_error": self._last_error,
                "log_path": str(self._log_path) if self._log_path else "",
                "command": self.command,
                "args": list(self.args),
                "server_info": dict(self._server_info),
                "protocol": self._protocol_version,
                "instructions": self._instructions,
                "fs_mode": (self._sandbox.requested
                            if self._sandbox is not None else ""),
                "fs_isolation": (self._sandbox.effective
                                 if self._sandbox is not None else ""),
                "sandbox_provider": (self._sandbox.provider
                                     if self._sandbox is not None else ""),
                "sandbox_detail": (self._sandbox.detail
                                   if self._sandbox is not None else ""),
            }


def render_content(content: Any, structured: Any = None) -> str:
    """把 CallToolResult 的 content 块渲染成给模型看的纯文本。

    图片/音频不把 base64 塞进上下文，只给类型和字节数；
    文本与内嵌文本资源原样给；resource_link 只给 uri/name。
    """
    parts: list[str] = []
    if isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                parts.append(str(blk)[:500])
                continue
            kind = blk.get("type")
            if kind == "text":
                parts.append(str(blk.get("text") or ""))
            elif kind in ("image", "audio"):
                data = str(blk.get("data") or "")
                parts.append(f"[{kind} {blk.get('mimeType','?')} "
                             f"base64_chars={len(data)} — 未内联]")
            elif kind == "resource":
                res = blk.get("resource") if isinstance(blk.get("resource"), dict) else {}
                if res.get("text") is not None:
                    parts.append(str(res.get("text")))
                else:
                    blob = str(res.get("blob") or "")
                    parts.append(f"[resource {res.get('uri','?')} "
                                 f"mime={res.get('mimeType','?')} "
                                 f"base64_chars={len(blob)} — 未内联]")
            elif kind == "resource_link":
                parts.append(f"[resource_link uri={blk.get('uri','?')} "
                             f"name={blk.get('name','')}]")
            else:
                parts.append(json.dumps(blk, ensure_ascii=False)[:1000])
    elif content is not None:
        parts.append(str(content)[:2000])
    if not parts and structured is not None:
        try:
            parts.append(json.dumps(structured, ensure_ascii=False, indent=2)[:4000])
        except Exception:
            parts.append(str(structured)[:2000])
    text = "\n".join(p for p in parts if p is not None)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f"\n[TRUNCATED at {MAX_RESULT_CHARS} chars]"
    return text
