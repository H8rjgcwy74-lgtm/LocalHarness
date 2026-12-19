"""sandbox.py — 执行类子进程的 L0/L1 防护（不含 L2/Windows L1）

L0（全平台）：sanitize_env() 剔除环境变量里的密钥类变量（子进程默认继承
os.environ，而 config_store 会把 .env 的值同步进去）。

L1（macOS/Linux）：
  * macOS：用系统自带 /usr/bin/sandbox-exec 加载 seatbelt profile，
    “允许默认 + 拒绝受保护路径”，命令由 sandbox-exec 直接 exec，无额外常驻进程。
  * Linux：用 bubblewrap 的 mount namespace 遮蔽受保护路径（Landlock 是
    allow-list，做不了“只拒子路径”），没有 bwrap 时不启用，由调用方回退确认流。

设计约束：
  * 只作用于执行类子进程（run_bash / run_cmd / run_python / spawn_job），
    不碰 GUI 主进程与进程内工具。
  * 路径必须先 realpath；源码模式 workspace 在程序目录内部，必须排除，
    否则会把工作区一起锁死。
  * 沙箱不可用时不做静默降级：由 harness_core 按 HARNESS_SANDBOX_FALLBACK 处理。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import app_paths
import config_store
import error_log
import audit_integrity

REQUESTED_MODES = ("off", "narrow")


@dataclass
class SandboxStatus:
    requested: str              # 配置值
    effective: str              # off | narrow
    provider: str               # seatbelt | bwrap | none
    detail: str = ""
    bwrap_path: str | None = None


def _real(p: Path | str) -> Path:
    try:
        return Path(p).expanduser().resolve()
    except Exception:
        return Path(p).expanduser()


def _program_roots() -> list[Path]:
    roots = [Path(__file__).resolve().parent]
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        try:
            roots.append(Path(sys._MEIPASS).resolve())
        except OSError as e:
            error_log.swallow("sandbox._program_roots", e)
    out: list[Path] = []
    for r in roots:
        if r not in out:
            out.append(r)
    return out


def _under(path: Path, root: Path) -> bool:
    try:
        path = path.resolve()
        root = root.resolve()
    except Exception:
        return False
    return path == root or root in path.parents


def protected_paths(ws: Path, env_path: str | Path | None = None) -> dict[str, list[Path]]:
    """返回 read_deny / write_deny / program_write_deny。

    read_deny：既不许读也不许写（审计、会话、日志、密钥、MCP 配置、会话库）。
    write_deny：只许读不许写（记忆/技能/参考）。
    program_write_deny：程序源码目录中除 workspace 外的条目，只读。
    """
    ws = _real(ws)
    ud = _real(app_paths.user_dir())
    env = _real(env_path) if env_path else _real(app_paths.env_path())
    db = ws / "harness.db"

    read_deny = [
        env, env.with_name(env.name + ".tmp"),
        ud / "mcp.json", ud / "mcp.json.tmp", ud / "mcp_logs",
        ud / "plugins.json", ud / "plugins.json.tmp", ud / "plugin_logs",
        ws / "audit", ws / "sessions", ws / "logs",
        db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"),
    ]
    try:
        # 审计外部锚点 / HMAC 密钥状态目录：子进程不可读写
        read_deny.append(audit_integrity.state_dir(ws))
    except Exception as e:
        error_log.swallow("sandbox.protected_paths", e)
    write_deny = read_deny + [ws / "memory", ws / "skills", ws / "references"]

    # 用户自定义的禁止访问文件夹：递归项交给内核沙箱遮蔽；
    # 非递归项只能由文件工具与命令文本闸门处理。
    try:
        for entry in config_store.deny_dirs():
            if not entry.get("recursive", True):
                continue
            p = Path(entry["path"]).expanduser().resolve()
            read_deny.append(p)
            write_deny.append(p)
    except Exception as e:
        error_log.swallow("sandbox.protected_paths", e)

    program_write_deny: list[Path] = []
    for root in _program_roots():
        if _under(ws, root):
            try:
                for child in root.iterdir():
                    if child == ws or _under(ws, child):
                        continue
                    program_write_deny.append(child)
            except Exception:
                continue
        else:
            program_write_deny.append(root)

    def dedupe(items: list[Path]) -> list[Path]:
        out: list[Path] = []
        seen: set[str] = set()
        for p in items:
            k = str(p)
            if k not in seen:
                seen.add(k)
                out.append(p)
        return out

    return {
        "read_deny": dedupe(read_deny),
        "write_deny": dedupe(write_deny),
        "program_write_deny": dedupe(program_write_deny),
    }


# ---------------------------------------------------------------- L0
_SECRET_NAME_RE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?key|secret|token|passw|credential|"
    r"private[_-]?key|encryption[_-]?key|authorization|cookie|"
    r"npm_config__?auth)")
# 变量名不敏感但值里带凭据：URL 的 user:pass@、Bearer、key=value。
_SECRET_VALUE_RE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@"
    r"|\bbearer\s+\S+"
    r"|(?:password|passwd|secret|token|api[_-]?key)\s*=\s*\S+)")
_SECRET_EXACT = {
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DASHSCOPE_API_KEY",
    "GITHUB_TOKEN", "GH_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN",
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    # 不是密钥本身，但能让子进程借用用户的 SSH agent / askpass 凭证。
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS",
    "GIT_ASKPASS",
}


def sanitize_env(env: dict[str, str] | None = None,
                 allow: set[str] | list[str] | tuple[str, ...] = ()) -> tuple[dict[str, str], int]:
    """复制一份环境并剔除密钥类变量，返回 (env, 剔除数量)。

    采用“按名字剔除”而不是白名单重写：保留 PATH/HOME/普通代理等；
    SSH_AUTH_SOCK / SSH_ASKPASS / GIT_ASKPASS 等凭证转发变量默认剔除，
    需要时可用 allow（HARNESS_EXEC_ENV_ALLOW）显式加回。值不做任何改写。
    """
    src = dict(os.environ if env is None else env)
    allowed = {str(x) for x in allow if str(x).strip()}
    removed = 0
    for key in list(src):
        if key in allowed:
            continue
        if (key in _SECRET_EXACT or _SECRET_NAME_RE.search(key)
                or _SECRET_VALUE_RE.search(str(src.get(key, "")))):
            src.pop(key, None)
            removed += 1
    return src, removed


# ---------------------------------------------------------------- L1 detect
_BWRAP_PROBE: dict[str, bool] = {}


def _bwrap_works(path: str) -> bool:
    if path in _BWRAP_PROBE:
        return _BWRAP_PROBE[path]
    ok = False
    try:
        r = subprocess.run([path, "--dev-bind", "/", "/", "true"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=8)
        ok = r.returncode == 0
    except Exception:
        ok = False
    _BWRAP_PROBE[path] = ok
    return ok


def clear_cache() -> None:
    _BWRAP_PROBE.clear()


def status(ws: Path, values: dict | None = None) -> SandboxStatus:
    values = values or {}
    requested = str(values.get("HARNESS_EXEC_SANDBOX", "narrow") or "narrow").strip().lower()
    if requested not in REQUESTED_MODES:
        # full 属于 L2，本期未实现；非法值统一按 narrow 处理，交给可用性检测。
        if requested == "full":
            error_log.swallow("sandbox.status", "HARNESS_EXEC_SANDBOX=full is not implemented; using narrow")
        requested = "narrow"
    if requested == "off":
        return SandboxStatus("off", "off", "none", "disabled")

    if sys.platform == "darwin":
        exe = "/usr/bin/sandbox-exec"
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return SandboxStatus(requested, "narrow", "seatbelt", "macOS seatbelt")
        return SandboxStatus(requested, "off", "none", "sandbox-exec not found")

    if sys.platform.startswith("linux"):
        override = str(values.get("HARNESS_SANDBOX_BWRAP", "") or "").strip()
        path = override or shutil.which("bwrap") or ""
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            if _bwrap_works(path):
                return SandboxStatus(requested, "narrow", "bwrap", "bubblewrap", path)
            return SandboxStatus(requested, "off", "none",
                                 "bubblewrap present but unusable (unprivileged userns?)")
        return SandboxStatus(requested, "off", "none",
                             "bubblewrap not found (install bubblewrap or set HARNESS_SANDBOX_BWRAP)")

    return SandboxStatus(requested, "off", "none", "no narrow sandbox on this platform")


# ---------------------------------------------------------------- L1 wrap
def _sbpl_quote(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def sbpl_profile(ws: Path, env_path: str | Path | None = None) -> str:
    paths = protected_paths(ws, env_path)
    lines = ["(version 1)", "(allow default)"]
    ws_r = _real(ws)
    # 源码根目录整体禁止写入（否则可在源码目录新建 sitecustomize.py 之类文件，
    # 现有条目枚举不到）；源码模式下 workspace 位于根目录内部，再单独允许它。
    for root in _program_roots():
        if _under(ws_r, root):
            q = _sbpl_quote(str(root))
            lines.append(f'(deny file-write* (subpath "{q}"))')
    for root in _program_roots():
        if _under(ws_r, root):
            q = _sbpl_quote(str(ws_r))
            lines.append(f'(allow file-write* (subpath "{q}"))')
            break
    for p in paths["read_deny"]:
        q = _sbpl_quote(str(p))
        lines.append(f'(deny file-read* file-write* (subpath "{q}"))')
    for p in paths["write_deny"]:
        q = _sbpl_quote(str(p))
        lines.append(f'(deny file-write* (subpath "{q}"))')
    for p in paths["program_write_deny"]:
        q = _sbpl_quote(str(p))
        lines.append(f'(deny file-write* (subpath "{q}"))')
    # 注：macOS 没有 /proc，environ 遮蔽只在 Linux bwrap 分支实现（见 _bwrap_argv）；
    # seatbelt 不写无效的 /proc 规则，避免造成“已遮蔽”的假象。
    return "\n".join(lines) + "\n"


def _proc_environ_paths(pid: int | None = None) -> list[str]:
    """返回 /proc/<pid>/environ 及该进程所有线程的 task/<tid>/environ 路径（仅存在的）。"""
    base = Path("/proc") / str(int(pid if pid is not None else os.getpid()))
    out: list[str] = []
    envp = base / "environ"
    try:
        if envp.exists():
            out.append(str(envp))
    except OSError as e:
        error_log.swallow("sandbox._proc_environ_paths", e)
    try:
        td = base / "task"
        if td.is_dir():
            for x in sorted(td.glob("*/environ")):
                if x.exists() and str(x) not in out:
                    out.append(str(x))
    except OSError as e:
        error_log.swallow("sandbox._proc_environ_paths", e)
    return out


def _bwrap_argv(argv: list[str], ws: Path, st: SandboxStatus,
                env_path: str | Path | None = None) -> list[str]:
    assert st.bwrap_path
    ws = _real(ws)
    paths = protected_paths(ws, env_path)
    args = [st.bwrap_path, "--dev-bind", "/", "/"]

    # 先处理程序源码目录：整体只读，再把 workspace 恢复可写。
    # 遮蔽规则必须放在最后，否则会被 workspace 的重新 bind 覆盖。
    roots = _program_roots()
    ws_under_root = any(_under(ws, r) for r in roots)
    for r in roots:
        if r.exists():
            args += ["--ro-bind", str(r), str(r)]
    if ws_under_root:
        args += ["--bind", str(ws), str(ws)]

    # 文件：用 /dev/null 遮蔽；目录：tmpfs 空目录（写入不落在真实目录）
    for p in paths["read_deny"]:
        if not p.exists():
            # SQLite WAL/SHM 启动时可能还没创建；先补空占位再遮蔽，
            # 否则 GUI 稍后写出的 WAL 会在子进程里可见（Linux 竞态）。
            if p.name in ("harness.db-wal", "harness.db-shm"):
                try:
                    p.touch(exist_ok=True)
                except OSError:
                    continue
            else:
                continue
        if p.is_dir():
            args += ["--tmpfs", str(p)]
        else:
            args += ["--ro-bind", "/dev/null", str(p)]
    for p in paths["write_deny"]:
        if p.exists() and p.is_dir() and p not in paths["read_deny"]:
            args += ["--ro-bind", str(p), str(p)]

    # 遮住 GUI 主进程（及其所有线程）的 environ：启动前 shell export 的敏感变量
    # 不会被子进程经 /proc/<pid>/environ 或 /proc/<pid>/task/<tid>/environ 读到
    # （子进程自身环境已由 sanitize_env 清洗）。
    try:
        for proc_env in _proc_environ_paths():
            args += ["--ro-bind", "/dev/null", proc_env]
    except Exception as e:
        error_log.swallow("sandbox._bwrap_argv", e)

    args += ["--"] + list(argv)
    return args


def wrap_argv(argv: list[str], ws: Path, st: SandboxStatus,
              env_path: str | Path | None = None) -> list[str]:
    """按 status.effective 包装 argv；不可用/关闭时原样返回。"""
    argv = [str(a) for a in argv]
    if st.effective == "off" or not argv:
        return argv
    if st.provider == "seatbelt":
        profile = sbpl_profile(ws, env_path)
        return ["/usr/bin/sandbox-exec", "-p", profile] + argv
    if st.provider == "bwrap":
        return _bwrap_argv(argv, ws, st, env_path)
    return argv
