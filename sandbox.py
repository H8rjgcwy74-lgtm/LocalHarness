"""sandbox.py — 执行类子进程的 L0/L1 防护（不含 L2）

L0（全平台）：sanitize_env() 剔除环境变量里的密钥类变量（子进程默认继承
os.environ，而 config_store 会把 .env 的值同步进去）。

L1（按平台）：
  * macOS：用系统自带 /usr/bin/sandbox-exec 加载 seatbelt profile，
    “允许默认 + 拒绝受保护路径”，命令由 sandbox-exec 直接 exec，无额外常驻进程。
  * Linux：用 bubblewrap 的 mount namespace 遮蔽受保护路径（Landlock 是
    allow-list，做不了“只拒子路径”），没有 bwrap 时不启用，由调用方回退确认流。
  * Windows：默认用 AppContainer（内核级低权限容器，默认拒绝，只给 workspace、
    专用临时目录和 Python 运行时授权；icacls 授权见 _apply_windows_acl）；
    AppContainer 不可用时降级为受限令牌（DISABLE_MAX_PRIVILEGE | SANDBOX_INERT
    + 限制 SID 列表）：读写都要同时通过当前用户与限制 SID 检查，只对 workspace、
    专用临时目录、额外授权目录和 Python 运行时授予合成限制 SID；系统目录仅靠
    BUILTIN\\Users 的只读/执行 ACE 放行；`.env`、审计目录、程序源码和用户禁止
    文件夹不授予任何限制 SID（位于授权目录内部时还会保护 DACL 并移除 Users/
    合成 SID ACE）。实际启动由 sandbox_win.py 完成。

设计约束：
  * 只作用于执行类子进程（run_bash / run_cmd / run_python / spawn_job），
    不碰 GUI 主进程与进程内工具。
  * 路径必须先 realpath；源码模式 workspace 在程序目录内部，必须排除，
    否则会把工作区一起锁死。
  * 沙箱不可用时不做静默降级：由 harness_core 按 HARNESS_SANDBOX_FALLBACK 处理。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path

import app_paths
import config_store
import error_log
import audit_integrity
from win_text import decode_output

REQUESTED_MODES = ("off", "narrow", "strict")


class SandboxConfigError(RuntimeError):
    """沙箱配置无法安全生效（如额外授权目录与受保护路径重叠）：fail-closed。"""


@dataclass
class SandboxStatus:
    requested: str              # 配置值
    effective: str              # off | narrow | strict | appcontainer | restricted
    provider: str               # seatbelt | bwrap | appcontainer | restricted | none
    detail: str = ""
    bwrap_path: str | None = None
    win_strategy: str = ""      # Windows restricted 令牌探测选中的策略名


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
    if path == root or root in path.parents:
        return True
    try:
        if path.exists() and root.exists() and os.path.samefile(path, root):
            return True
    except OSError as e:
        error_log.swallow("sandbox._under.samefile", e)
    pk = unicodedata.normalize("NFC", os.path.normpath(str(path)))
    rk = unicodedata.normalize("NFC", os.path.normpath(str(root)))
    if sys.platform in ("darwin", "win32"):
        pk, rk = pk.casefold(), rk.casefold()
    return pk == rk or pk.startswith(rk.rstrip(os.sep) + os.sep)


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
        # 工作区根目录的常见密钥文件同样纳入只读保护，避免用户习惯性把 .env
        # 放在工作区时在降级受限令牌路径下被读取（AppContainer 默认也不放行）。
        ws / ".env", ws / ".env.local", ws / ".env.production",
        ud / "mcp.json", ud / "mcp.json.tmp", ud / "mcp_logs",
        ud / "plugins.json", ud / "plugins.json.tmp", ud / "plugin_logs",
        ws / "hooks.json", ws / "hooks.json.tmp", ws / "hooks.json.lock",
        ws / ".seed_skills_installed", ws / ".seed_skills_state.json",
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
    r"(?i)(api[_-]?key|access[_-]?key|secret|token|passw|passphrase|credential|"
    r"private[_-]?key|encryption[_-]?key|authorization|cookie|"
    r"npm_config__?auth|(?:^|[_-])auth(?:$|[_-])|_pwd(?:$|_))")
# 裸 *_KEY 后缀（DASHSCOPE_KEY / OPENAI_KEY 等）；GPG_KEY / SIGNING_KEY 等公钥类保留。
_BARE_KEY_RE = re.compile(r"(?i)(?:^|_)key$")
_PUBLIC_KEY_NAMES = {"GPG_KEY", "SIGNING_KEY", "PUBLIC_KEY"}
# 凭据/密钥路径类变量：扩展子进程不应继承用户配置的密钥文件位置。
_CREDENTIAL_PATH_NAMES = {
    "PGPASSFILE", "AWS_CONFIG_FILE", "DOCKER_CONFIG", "KUBECONFIG", "NETRC",
    "GPG_AGENT_INFO", "GNUPGHOME", "NPM_CONFIG_USERCONFIG", "PIP_CONFIG_FILE",
    "ID_RSA_PATH", "AZURE_CONFIG_DIR", "CLOUDSDK_CONFIG", "KRB5CCNAME",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
}
# 变量名不敏感但值里带凭据：URL 的 [user]:pass@（用户名可为空）、Bearer、key=value。
_SECRET_VALUE_RE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://[^/\s@]*:[^/\s@]+@"
    r"|\bbearer\s+\S+"
    r"|(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|"
    r"accountkey|auth(?:orization)?)\s*=\s*\S+"
    r"|(?<![a-z0-9])sk-[a-z0-9_-]{12,})")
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
        upper = str(key).upper()
        public_key = (upper in _PUBLIC_KEY_NAMES or upper.endswith("_PUBLIC_KEY"))
        bare_key = (not public_key) and bool(_BARE_KEY_RE.search(str(key)))
        if (upper in _SECRET_EXACT or upper in _CREDENTIAL_PATH_NAMES
                or _SECRET_NAME_RE.search(str(key))
                or bare_key
                or _SECRET_VALUE_RE.search(str(src.get(key, "")))):
            src.pop(key, None)
            removed += 1
    return src, removed


def looks_like_denial(text: str) -> bool:
    """判断执行输出是否像沙箱/系统权限拒绝（跨平台 + 常见语言，不依赖英文硬编码）。"""
    t = str(text or "").lower()
    if not t:
        return False
    markers = (
        "operation not permitted", "permission denied", "access is denied",
        "permissionerror", "winerror 5", "errno 13",
        # 中文 / 日文 / 韩文 / 俄文 / 德文 / 法文 / 西文 Windows 常见提示
        "拒绝访问", "访问被拒绝", "アクセスが拒否", "액세스가 거부",
        "отказано в доступе", "zugriff verweigert", "accès refusé",
        "acceso denegado",
    )
    return any(m in t for m in markers)


# ---------------------------------------------------------------- L1 detect
_BWRAP_PROBE: dict[str, bool] = {}
_WIN_PROBE_CACHE: dict[tuple[str, str], tuple[str, str, str]] = {}
_WIN_STRATEGY: dict[tuple[str, str], str] = {}
_WIN_ACL_CACHE: set[tuple] = set()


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
    """清空平台探活与 Windows 授权同步缓存（测试/修改配置后调用）。"""
    _BWRAP_PROBE.clear()
    _WIN_PROBE_CACHE.clear()
    _WIN_STRATEGY.clear()
    _WIN_ACL_CACHE.clear()


# ---------------------------------------------------------------- Windows
def windows_profile_name(ws: Path) -> str:
    """按 workspace + 用户数据目录派生稳定的 AppContainer Profile 名。

    名字只含字母数字/点，长度 < 64（CreateAppContainerProfile 的限制）；
    不同 workspace 用不同 profile，避免旧 workspace 的授权残留到新 workspace。
    """
    raw = (os.path.normcase(str(_real(ws))) + "|"
           + os.path.normcase(str(_real(app_paths.user_dir()))))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"LocalHarness.Exec.{digest}"


def windows_restricted_sid(profile_name: str) -> str:
    """派生受限令牌降级模式使用的稳定限制 SID（合成 SID，不对应任何真实账户）。

    格式类似本地账户 SID（S-1-5-21-...）但不映射到账户；同一 workspace/用户数据
    目录得到同一 SID。只通过 Win32 ACL API 把 workspace/临时目录/额外授权目录/
    运行时授予它（icacls 不认未知 SID），不会扩大其它用户的权限。
    """
    digest = hashlib.sha256(("restricted-write|" + profile_name).encode("utf-8")).digest()
    parts = [str(int.from_bytes(digest[i:i + 4], "little")) for i in range(0, 16, 4)]
    return "S-1-5-21-" + "-".join(parts)


def _windows_restricted_probe(ws_r: Path, plan: dict | None = None) -> tuple[str, str]:
    """依次尝试受限令牌策略，返回 (可用策略名|None, 失败详情)。

    先套用与 materialize_launch 相同的 token ACL（workspace/temp/运行时/保护路径），
    再对每个策略运行 `sandbox_win.py --probe restricted --strategy <name>`。
    真实交互桌面上纯限制令牌可能因窗口站/控制台 ACL 以 rc=5 启动失败；多策略
    覆盖“扩展会话 SID / 无窗口 / 分离进程 / 精简限制集”，全部仍要求读写隔离。
    """
    script = Path(__file__).with_name("sandbox_win.py")
    exe = sys.executable
    if not script.is_file() or not exe:
        return None, "Windows sandbox launcher missing"
    import sandbox_win
    env, _removed = sanitize_env(os.environ, [])
    try:
        cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           "System32", "cmd.exe")
        if plan is None:
            plan = windows_launch_plan([sys.executable, "-c", "pass"], ws_r,
                                       extra_entries=[], include_runtime=True)
        rsid = windows_restricted_sid(plan["profile_name"])
        try:
            _apply_windows_token_grants(plan, rsid)
        except Exception as e:
            return None, (f"restricted grants failed: {type(e).__name__}: "
                          f"{str(e)[:160]}")
        probe_cwd = str(plan["cwd"])
        if not os.path.isdir(probe_cwd):
            probe_cwd = str(ws_r)
        errors: list[str] = []
        for strat in sandbox_win.restricted_strategy_names():
            probe_argv = [exe, str(script), "--probe", "restricted", "--sid", rsid,
                          "--strategy", strat, "--workspace", probe_cwd]
            if plan.get("temp"):
                probe_argv += ["--temp", str(plan["temp"])]
            if exe and os.path.isfile(exe):
                probe_argv += ["--python", exe]
            r = subprocess.run(probe_argv, capture_output=True, timeout=25, env=env)
            if r.returncode == 0:
                return strat, ""
            raw = ((r.stderr or b"") + (b"\n" if r.stderr and r.stdout else b"")
                   + (r.stdout or b""))
            msg = (decode_output(raw).strip().replace("\r", " ")
                   .replace("\n", " ")[:100])
            errors.append(f"{strat}: rc={r.returncode}" + (f" {msg}" if msg else ""))
            low_msg = msg.lower()
            if ("safe_delete_bulk_guard_error" in low_msg
                    or "failed to acquire lock" in low_msg):
                errors.append(
                    "external security guard (e.g. injected host-sandbox DLL) "
                    "conflicts with restricted-token write isolation: it cannot "
                    "write its own lock file; exempt LocalHarness or disable the "
                    "injected guard")
        try:
            diag = sandbox_win.current_token_restricted_info()
        except Exception as e:
            diag = {"error": f"{type(e).__name__}: {str(e)[:80]}"}
        if isinstance(diag, dict):
            diag = dict(diag)
            diag["change_notify"] = _windows_token_has_change_notify()
        return None, ("restricted probe failed (" + "; ".join(errors)
                      + f"); parent_token={diag}")
    except Exception as e:
        return None, f"restricted probe error: {type(e).__name__}: {str(e)[:160]}"


def _win_probe(ws: Path) -> tuple[str, str, str]:
    """实际拉起 sandbox_win.py 自检：先试 AppContainer，失败再试受限令牌。

    受限令牌自检前同样先套用授权计划（与 materialize_launch 相同的 token ACL），
    否则全量受限令牌（读写都受限）在未授权的 workspace 里启动 cmd 会被误判失败。

    AppContainer 自检必须和真实执行一样先套用授权计划（workspace / 临时目录 /
    运行时只读 + 保护路径拒绝）并在 workspace 里启动命令；否则在没有 icacls
    授权的情况下探测 cmd.exe，会把“缺授权”误判成“机器不支持 AppContainer”。
    """
    script = Path(__file__).with_name("sandbox_win.py")
    exe = sys.executable
    if not script.is_file() or not exe:
        return ("off", "none", "Windows sandbox launcher missing")
    env, _removed = sanitize_env(os.environ, [])
    ws_r = _real(ws)
    profile = windows_profile_name(ws_r)
    rsid = windows_restricted_sid(profile)
    probe_cwd = str(ws_r / "workspace")
    try:
        cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           "System32", "cmd.exe")
        plan_argv = [exe, "-c", "pass"] if exe and os.path.isfile(exe) else [cmd, "/c", "exit", "0"]
        plan = windows_launch_plan(plan_argv, ws_r,
                                   extra_entries=[], include_runtime=True)
        import sandbox_win
        sid = sandbox_win.ensure_profile(plan["profile_name"])
        _apply_windows_acl(plan, sid)
        profile = plan["profile_name"]
        probe_cwd = str(plan["cwd"])
        probe_env = dict(env)
        probe_env.update(plan.get("extra_env") or {})
        probe_argv = [exe, str(script), "--probe", "appcontainer",
                      "--profile", profile, "--workspace", probe_cwd]
        if plan.get("temp"):
            probe_argv += ["--temp", str(plan["temp"])]
        if exe and os.path.isfile(exe):
            probe_argv += ["--python", exe]
        r = subprocess.run(probe_argv, capture_output=True, timeout=25, env=probe_env)
        if r.returncode == 0:
            return ("appcontainer", "appcontainer", "Windows AppContainer")
        _raw = (r.stderr or b"") + (b"\n" if r.stderr and r.stdout else b"") + (r.stdout or b"")
        msg = decode_output(_raw).strip().replace("\r", " ").replace("\n", " ")[:220]
        app_err = f"AppContainer probe failed (rc={r.returncode}): {msg}"
        if r.returncode == 5:
            app_err += (" (rc=5/ERROR_ACCESS_DENIED is often caused by external "
                        "security software or a host sandbox blocking AppContainer "
                        "process creation; if such an environment is active, the "
                        "restricted-token fallback may still work)")
    except Exception as e:
        app_err = f"AppContainer probe error: {type(e).__name__}: {str(e)[:160]}"
    strat, rerr = _windows_restricted_probe(ws_r, plan)
    if strat:
        key = (str(ws_r), str(_real(app_paths.user_dir())))
        _WIN_STRATEGY[key] = strat
        return ("restricted", "restricted",
                "Windows restricted-token sandbox (strategy=" + strat
                + "; read/write restrictions: protected paths, source, blocked folders "
                  "and private user files denied; shared system/session paths stay "
                  "readable); " + app_err)
    return ("off", "none", f"{app_err}; {rerr}")


def _windows_status(ws: Path, requested: str) -> SandboxStatus:
    if os.name != "nt":
        return SandboxStatus(requested, "off", "none",
                             "Windows sandbox is only available on Windows")
    ws_r = _real(ws)
    key = (str(ws_r), str(_real(app_paths.user_dir())))
    if key not in _WIN_PROBE_CACHE:
        _WIN_PROBE_CACHE[key] = _win_probe(ws_r)
    eff, prov, detail = _WIN_PROBE_CACHE[key]
    return SandboxStatus(requested, eff, prov, detail,
                         win_strategy=_WIN_STRATEGY.get(key, ""))


def exec_cwd(ws: Path, st: SandboxStatus, fallback: str | Path) -> str:
    """执行类子进程的工作目录：strict / Windows 沙箱用 workspace。"""
    if st.provider in ("appcontainer", "restricted") or st.effective == "strict":
        w = _real(ws) / "workspace"
        try:
            w.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            error_log.swallow("sandbox.exec_cwd", e)
        if w.is_dir():
            return str(w)
    return str(fallback)


def _runtime_roots() -> list[Path]:
    """需要只读+执行权限的运行时目录（Python 解释器/标准库/venv/冻结 _MEIPASS）。"""
    roots: list[Path] = []
    seen: set[str] = set()

    def add(cand) -> None:
        if not cand:
            return
        rp = _real(cand)
        k = str(rp)
        if k in seen:
            return
        seen.add(k)
        if rp.is_dir():
            roots.append(rp)

    for cand in (getattr(sys, "base_prefix", ""), getattr(sys, "prefix", ""),
                 os.path.dirname(sys.executable or "")):
        add(cand)
    try:
        exe_real = Path(sys.executable).resolve() if sys.executable else None
        if exe_real is not None:
            add(exe_real.parent)
    except OSError as e:
        error_log.swallow("sandbox._runtime_roots", e)
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        add(sys._MEIPASS)
    return roots


def _strict_temp_dir(create: bool = True) -> Path:
    p = _real(app_paths.user_dir()) / "sandbox_tmp"
    if create:
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            error_log.swallow("sandbox._strict_temp_dir", e)
    return p


def _plan_extra_grants(ws_r: Path, entries: list[dict] | None, paths: dict,
                       deny_paths: set[str], skip_roots: list[Path]) -> tuple[list[dict], list[str]]:
    """校验 HARNESS_SANDBOX_EXTRA_DIRS 并生成额外授权项（Windows/Unix strict 共用）。"""
    extra_errors: list[str] = []
    grants: list[dict] = []
    seen: set[tuple[str, str]] = set()
    guard_paths: list[Path] = []
    for gp in list(paths["read_deny"]) + list(paths["write_deny"]):
        gpr = _real(gp)
        if str(gpr) in deny_paths:
            continue
        if gpr not in guard_paths:
            guard_paths.append(gpr)
    prog_roots = [r for r in _program_roots() if r.exists()]
    skip = [_real(s) for s in skip_roots if s]
    try:
        if entries is None:
            entries = config_store.sandbox_extra_dirs()
    except Exception as e:
        entries = []
        extra_errors.append(f"invalid HARNESS_SANDBOX_EXTRA_DIRS: {e}")
    for ent in entries or []:
        if isinstance(ent, str):
            ent = {"path": ent, "read_only": False}
        if not isinstance(ent, dict):
            continue
        raw_path = str(ent.get("path") or "")
        if not raw_path:
            continue
        if any(ord(ch) < 32 for ch in raw_path):
            extra_errors.append(f"invalid path (control characters): {raw_path!r}")
            continue
        p = _real(raw_path)
        if any(p == sr or _under(p, sr) for sr in skip):
            continue  # 已由 workspace / 专用临时目录授权覆盖
        if not p.is_dir():
            extra_errors.append(f"folder not found: {raw_path}")
            continue
        if any(p == Path(dp) or _under(p, Path(dp)) for dp in deny_paths):
            extra_errors.append(f"refusing to grant blocked folder: {p}")
            continue
        clash = None
        for gp in guard_paths:
            if _under(gp, p) or _under(p, gp):
                clash = gp
                break
        if clash is not None:
            extra_errors.append(
                f"refusing to grant {p}: overlaps protected path {clash}")
            continue
        if any(_under(p, root) or _under(root, p) for root in prog_roots):
            extra_errors.append(f"refusing to grant program source folder: {p}")
            continue
        read_only = bool(ent.get("read_only", False))
        rights = "RX" if read_only else "M"
        why = "extra_ro" if read_only else "extra"
        k = (str(p), rights)
        if k in seen:
            continue
        seen.add(k)
        grants.append({"path": str(p), "rights": rights, "why": why})
    return grants, extra_errors


def extra_dirs_errors(ws: Path, entries: list[dict] | None = None,
                      env_path: str | Path | None = None) -> list[str]:
    """供设置页即时校验额外授权目录；返回错误列表（空表示可用）。"""
    ws_r = _real(ws)
    workspace = ws_r / "workspace"
    temp = _strict_temp_dir(create=False)
    paths = protected_paths(ws_r, env_path)
    try:
        deny_entries = config_store.deny_dirs()
    except Exception as e:
        deny_entries = []
        error_log.swallow("sandbox.extra_dirs_errors", e)
    deny_paths = {str(_real(Path(e["path"]).expanduser())) for e in deny_entries}
    _, errors = _plan_extra_grants(ws_r, entries, paths, deny_paths, [workspace, temp])
    return errors


def strict_sandbox_plan(ws: Path, env_path: str | Path | None = None,
                        extra_entries: list[dict] | None = None,
                        extra_read_paths: list[str | Path] | None = None) -> dict:
    """Unix strict 模式（仅工作区 + 专用临时目录 + 额外授权文件夹）的纯逻辑计划。

    extra_read_paths 供 MCP/DSH 严格模式自动放行扩展自身运行所需的只读路径
    （例如 DSH 插件目录、MCP 本地脚本所在目录），不授予写权限。
    """
    ws_r = _real(ws)
    workspace = ws_r / "workspace"
    temp = _strict_temp_dir()
    paths = protected_paths(ws_r, env_path)
    try:
        deny_entries = config_store.deny_dirs()
    except Exception as e:
        deny_entries = []
        error_log.swallow("sandbox.strict_sandbox_plan", e)
    deny_paths = {str(_real(Path(e["path"]).expanduser())) for e in deny_entries}
    extra_grants, errors = _plan_extra_grants(
        ws_r, extra_entries, paths, deny_paths, [workspace, temp])
    grants = [
        {"path": str(workspace), "rights": "M", "why": "workspace"},
        {"path": str(temp), "rights": "M", "why": "temp"},
    ] + extra_grants
    protected = [_real(p) for p in list(paths["read_deny"]) + list(paths["write_deny"])]
    for raw in extra_read_paths or []:
        raw_s = str(raw or "").strip()
        if not raw_s:
            continue
        p = _real(raw_s)
        if not p.exists():
            continue
        # 不自动授予以受保护路径为根或位于其中的路径
        if any(p == dp or _under(p, dp) for dp in protected):
            continue
        # 文件入口只放行文件本身（literal / 单文件 ro-bind），不把整个父目录
        # （例如用户家目录）放进允许列表；目录入口按目录只读放行。
        is_dir = p.is_dir()
        target = p
        if any(target == Path(g["path"]) or _under(target, Path(g["path"]))
               for g in grants):
            continue
        if any(str(target) == g["path"] for g in grants):
            continue
        ent = {"path": str(target), "rights": "RX", "why": "ext_read"}
        if not is_dir:
            ent["kind"] = "file"
        grants.append(ent)
    deny_list: list[str] = []
    for p in list(paths["read_deny"]) + list(paths["write_deny"]):
        rp = str(_real(p))
        if rp not in deny_list:
            deny_list.append(rp)
    return {
        "workspace": str(workspace),
        "temp": str(temp),
        "grants": grants,
        "deny_paths": deny_list,
        "runtime_roots": [str(r) for r in _runtime_roots()],
        "errors": errors,
    }


def sandbox_env_overrides(st: SandboxStatus) -> dict[str, str]:
    """strict 模式子进程环境覆盖：Unix 下把临时目录指向专用 sandbox_tmp。"""
    if st.effective == "strict" and os.name != "nt":
        t = str(_strict_temp_dir())
        return {"TMPDIR": t, "TMP": t, "TEMP": t}
    return {}


def windows_launch_plan(argv: list[str], ws: Path,
                        env_path: str | Path | None = None,
                        extra_entries: list[dict] | None = None,
                        include_runtime: bool = True,
                        extra_read_paths: list[str | Path] | None = None) -> dict:
    """生成 Windows 沙箱启动计划（纯函数，不触碰系统；供测试与 materialize_launch 使用）。

    授权口径：
      * workspace 与专用临时目录：Modify（可读写执行）；
      * Python 运行时目录（sys.prefix / base_prefix / 解释器目录 / _MEIPASS）：Read+Execute；
      * 用户在 HARNESS_SANDBOX_EXTRA_DIRS 中显式添加的额外文件夹：Modify（read_only 时 Read+Execute）；
        不能包含受保护路径（.env / audit / sessions / logs / 会话库 / 审计状态目录 / memory /
        skills / references）或程序源码目录，否则额外授权校验报错（fail-closed）；
      * .env / mcp.json / audit / sessions / logs / 会话库：**不授予**任何权限
        （AppContainer 默认拒绝）；若受保护路径或用户禁止文件夹落在授权目录内部，
        追加撤销 allow ACE 的规则（Windows 不认 AppContainer SID 的显式 deny ACE）。
      * token_denies：受限令牌降级额外需要保护的路径（全部受保护路径、用户禁止
        文件夹、程序源码，排除 workspace/额外授权/运行时），用于移除 DACL 里
        Users/合成限制 SID 的 allow ACE。
    """
    ws_r = _real(ws)
    ud = _real(app_paths.user_dir())
    workspace = ws_r / "workspace"
    temp = ud / "sandbox_tmp"
    paths = protected_paths(ws_r, env_path)

    grants: list[dict] = []
    seen_grant: set[tuple[str, str, str]] = set()

    def add_grant(p: Path, rights: str, why: str, kind: str = "") -> None:
        rp = _real(p)
        k = (str(rp), rights, kind)
        if k in seen_grant:
            return
        seen_grant.add(k)
        ent = {"path": str(rp), "rights": rights, "why": why}
        if kind:
            ent["kind"] = kind
        grants.append(ent)

    add_grant(workspace, "M", "workspace")
    add_grant(temp, "M", "temp")

    extra_errors: list[str] = []
    try:
        deny_entries = config_store.deny_dirs()
    except Exception as e:
        deny_entries = []
        error_log.swallow("sandbox.windows_launch_plan", e)
    deny_paths = {str(_real(Path(e["path"]).expanduser())) for e in deny_entries}
    extra_grants, extra_errors = _plan_extra_grants(
        ws_r, extra_entries, paths, deny_paths, [workspace, temp])
    for eg in extra_grants:
        add_grant(Path(eg["path"]), eg["rights"], eg["why"])

    if include_runtime:
        for r in _runtime_roots():
            add_grant(r, "RX", "runtime")

    # 扩展自动只读路径（DSH 插件目录 / dsh_host / Node / MCP 脚本与命令目录）：
    # 目录按 RX 授权，文件只授权文件本身；受保护路径永不放行。
    protected_ext = [_real(p) for p in list(paths["read_deny"]) + list(paths["write_deny"])]
    for raw in extra_read_paths or []:
        raw_s = str(raw or "").strip()
        if not raw_s:
            continue
        p = _real(raw_s)
        if not p.exists():
            continue
        if any(p == dp or _under(p, dp) for dp in protected_ext):
            continue
        if any(p == Path(g["path"]) or _under(p, Path(g["path"])) for g in grants):
            continue
        add_grant(p, "RX", "ext_read", kind="" if p.is_dir() else "file")

    grant_roots = [Path(g["path"]) for g in grants]
    denies: list[dict] = []
    seen_deny: dict[str, dict] = {}

    def add_deny(p: Path, recursive: bool) -> None:
        rp = _real(p)
        if not any(_under(rp, root) for root in grant_roots):
            return
        key = str(rp)
        if key in seen_deny:
            if recursive:
                seen_deny[key]["recursive"] = True
            return
        item = {"path": key, "recursive": bool(recursive)}
        seen_deny[key] = item
        denies.append(item)

    for p in paths["read_deny"]:
        add_deny(p, True)
    try:
        for entry in deny_entries:
            p = Path(entry["path"]).expanduser()
            add_deny(p, bool(entry.get("recursive", True)))
    except Exception as e:
        error_log.swallow("sandbox.windows_launch_plan", e)

    # 受限令牌降级没有 AppContainer 的默认拒绝：还要在令牌 ACL 阶段保护所有
    # 受保护路径、用户禁止文件夹与程序源码（即使它们不在授权目录内、或其 ACL
    # 带有通用 Users 读权限）。AppContainer 的 denies 保持不变，避免影响纯计划测试。
    token_deny_map: dict[str, dict] = {}

    def add_token_deny(p: Path, recursive: bool, must_exist: bool = False) -> None:
        rp = _real(p)
        key = str(rp)
        if key in token_deny_map:
            if recursive:
                token_deny_map[key]["recursive"] = True
            if must_exist:
                token_deny_map[key]["must_exist"] = True
            return
        token_deny_map[key] = {"path": key, "recursive": bool(recursive),
                               "must_exist": bool(must_exist)}

    for d in denies:
        add_token_deny(Path(d["path"]), bool(d.get("recursive", True)),
                       must_exist=True)
    for p in paths["read_deny"]:
        add_token_deny(p, True)
    try:
        for entry in deny_entries:
            add_token_deny(Path(entry["path"]).expanduser(),
                           bool(entry.get("recursive", True)), must_exist=True)
    except Exception as e:
        error_log.swallow("sandbox.windows_launch_plan", e)
    runtime_r = [_real(r) for r in _runtime_roots()]
    for p in paths["program_write_deny"]:
        rp = _real(p)
        # 不覆盖 workspace/额外授权根（源码模式 workspace 可能就在程序目录内）
        if any(_under(rp, Path(g["path"])) for g in grants):
            continue
        # 不覆盖 Python 运行时目录（冻结包的 _MEIPASS / 同目录 .venv 等）
        if any(_under(rp, rr) for rr in runtime_r):
            continue
        add_token_deny(rp, True)
    token_denies = list(token_deny_map.values())

    argv_s = [str(a) for a in argv]
    cwd = str(workspace)
    extra_env = {"TEMP": str(temp), "TMP": str(temp)}
    return {
        "profile_name": windows_profile_name(ws_r),
        "grants": grants,
        "denies": denies,
        "token_denies": token_denies,
        "extra_errors": extra_errors,
        "cwd": cwd,
        "temp": str(temp),
        "extra_env": extra_env,
        "argv": argv_s,
        "config": {"argv": argv_s, "cwd": cwd, "extra_env": extra_env,
                   "read_deny_paths": [d["path"] for d in token_denies]},
    }


def _icacls(args: list[str]) -> tuple[bool, str]:
    from win_text import decode_output
    exe = shutil.which("icacls") or os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe")
    try:
        r = subprocess.run([exe] + args, capture_output=True,
                           timeout=300)
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:160]}"
    if r.returncode == 0:
        return True, ""
    msg = (decode_output(r.stderr, prefer="oem") + " "
           + decode_output(r.stdout, prefer="oem")).strip()
    msg = msg.replace("\r", " ").replace("\n", " ")
    return False, (msg[:300] or f"icacls rc={r.returncode}")


def _windows_token_has_change_notify() -> bool:
    """当前进程令牌是否启用了 SeChangeNotifyPrivilege（绕过路径遍历检查）。

    启用时受限令牌子进程不需要祖先目录的显式遍历 ACE；正常桌面/CI 都启用，
    缺少该特权（外层受限环境）时才给祖先补仅遍历 ACE。
    """
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", ctypes.c_long)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

        LPVOID = ctypes.c_void_p
        adv.OpenProcessToken.argtypes = [LPVOID, wintypes.DWORD,
                                         ctypes.POINTER(LPVOID)]
        adv.OpenProcessToken.restype = wintypes.BOOL
        adv.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                              ctypes.POINTER(LUID)]
        adv.LookupPrivilegeValueW.restype = wintypes.BOOL
        adv.GetTokenInformation.argtypes = [
            LPVOID, ctypes.c_int, LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD)]
        adv.GetTokenInformation.restype = wintypes.BOOL
        k32.GetCurrentProcess.restype = LPVOID
        k32.CloseHandle.argtypes = [LPVOID]
        htok = LPVOID()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008,
                                    ctypes.byref(htok)):
            return True
        try:
            luid = LUID()
            if not adv.LookupPrivilegeValueW(
                    None, "SeChangeNotifyPrivilege", ctypes.byref(luid)):
                return True
            size = wintypes.DWORD(0)
            adv.GetTokenInformation(htok, 3, None, 0, ctypes.byref(size))
            if not size.value:
                return True
            buf = ctypes.create_string_buffer(size.value)
            if not adv.GetTokenInformation(htok, 3, buf, size.value,
                                           ctypes.byref(size)):
                return True
            count = int(ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0])
            arr = ctypes.cast(ctypes.addressof(buf) + 4,
                              ctypes.POINTER(LUID_AND_ATTRIBUTES))
            for i in range(count):
                if (arr[i].Luid.LowPart == luid.LowPart
                        and arr[i].Luid.HighPart == luid.HighPart
                        and (int(arr[i].Attributes) & 0x2)):
                    return True
            return False
        finally:
            k32.CloseHandle(htok)
    except Exception as e:
        error_log.swallow("sandbox.change_notify", e)
        return True


def _grant_ancestor_dirs(grants: list[dict]) -> list[Path]:
    """授权根目录的祖先目录（不含授权根本身及其子目录），由深到浅去重。"""
    roots = [_real(g["path"]) for g in grants]
    out: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        p = root.parent
        while p != p.parent:
            if not any(p == r or _under(p, r) for r in roots):
                k = str(p)
                if k not in seen:
                    seen.add(k)
                    out.append(p)
            p = p.parent
    return out


def _acl_write_denied(err: object) -> bool:
    txt = str(err or "").lower()
    return ("winerror 5" in txt or "access is denied" in txt
            or "拒绝访问" in txt or "rc=5" in txt)


def _apply_windows_acl(plan: dict, sid: str) -> None:
    deny_sig = []
    for d in plan["denies"]:
        try:
            ctime = os.stat(d["path"]).st_ctime_ns
        except OSError:
            ctime = 0
        deny_sig.append((d["path"], bool(d.get("recursive", True)), ctime))
    key = (sid, tuple((g["path"], g["rights"], g.get("kind", "")) for g in plan["grants"]),
           tuple(deny_sig))
    if key in _WIN_ACL_CACHE:
        return
    for g in plan["grants"]:
        if g["why"] != "runtime" and g.get("kind") != "file":
            try:
                Path(g["path"]).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise RuntimeError(f"sandbox mkdir failed for {g['path']}: {e}") from e
    for g in plan["grants"]:
        p = g["path"]
        if g.get("kind") == "file":
            if not os.path.isfile(p):
                raise RuntimeError(f"sandbox file missing: {p}")
            spec = f"*{sid}:{g['rights']}"
        else:
            if not os.path.exists(p):
                if g["why"] == "runtime":
                    continue
                raise RuntimeError(f"sandbox path missing: {p}")
            spec = f"*{sid}:(OI)(CI){g['rights']}"
        # 只给根目录加可继承 ACE（不加 /T）：Windows 会把可继承 ACE 传播到
        # 已有子项（同时避免遍历大目录慢）。子项只拿到“继承”allow ACE，
        # 后面的显式 deny 才不会被 icacls 误当成显式 grant 直接改写成 (N)。
        # 用 /grant:r（替换该 SID 的显式权限），否则从可写(M)改为只读(RX)
        # 时旧 M ACE 会残留（ACE 取并集，只读保护失效）。
        # 不用 /C：icacls 在 /T /C 下部分文件失败仍可能返回 0（fail-open），
        # 去掉 /C 后遇到失败会返回非零，由下面抛错且不写缓存。
        args = [p, "/grant:r", spec, "/Q"]
        ok, msg = _icacls(args)
        if not ok:
            # 只读运行时/扩展路径（如 Program Files 下的系统 Python 或 Node）可能
            # 本来就不允许当前用户改 DACL；保留其现有只读 ACL 而不是让整个沙箱
            # 启动失败（写权限仍只给 workspace/temp，不因此放宽任何写边界）。
            if (g.get("rights") == "RX" and g.get("why") in ("runtime", "ext_read")
                    and _acl_write_denied(msg)):
                error_log.swallow("sandbox.windows_acl.grant_ro_denied",
                                  RuntimeError(f"{p}: {msg}"))
                continue
            raise RuntimeError(f"icacls grant failed for {p}: {msg}")
    # 祖先目录只补“仅遍历/读属性”(X) 非继承 ACE：不依赖 SeChangeNotifyPrivilege
    # 也能穿过 %TEMP%/用户目录到达授权根；不授予列出目录或读文件内容。无权限
    # 修改的祖先（如 C:\Users）跳过，通常已对 Users/ALL APPLICATION PACKAGES 开放遍历。
    if not _windows_token_has_change_notify():
        for anc in _grant_ancestor_dirs(plan["grants"]):
            if not anc.is_dir():
                continue
            ok, msg = _icacls([str(anc), "/grant:r", f"*{sid}:(X)", "/Q"])
            if not ok:
                error_log.swallow("sandbox.windows_traverse_ace",
                                  RuntimeError(f"{anc}: {msg}"))
    # 禁止子目录：Windows 的 AppContainer 访问检查不认针对 AppContainer SID 的
    # 显式 DENY ACE（内核只在受限 SID 集合里找匹配，deny ACE 会被忽略），所以
    # 这里改为“不给它任何 allow ACE”：
    #   1) /inheritance:d 关闭继承并把继承来的 ACE 复制为显式（保留用户/系统权限）；
    #   2) /remove:g 移除 AppContainer SID 的 allow ACE（含刚复制出来的显式项）。
    # 之后新文件从该目录继承（不含 AppContainer SID ACE），子目录/文件全部不可访问。
    missing_deny = False
    for d in plan["denies"]:
        p = d["path"]
        if not os.path.exists(p):
            missing_deny = True
            continue
        recursive = bool(d.get("recursive", True)) and os.path.isdir(p)
        args = [p, "/inheritance:d"]
        if recursive:
            args.append("/T")
        args.append("/Q")
        ok, msg = _icacls(args)
        if not ok:
            raise RuntimeError(f"icacls inheritance:d failed for {p}: {msg}")
        args = [p, "/remove:g", f"*{sid}"]
        if recursive:
            args.append("/T")
        args.append("/Q")
        ok, msg = _icacls(args)
        if not ok:
            raise RuntimeError(f"icacls remove:g failed for {p}: {msg}")
    if not missing_deny:
        _WIN_ACL_CACHE.add(key)


def _apply_windows_token_grants(plan: dict, sid: str) -> None:
    """用 Win32 ACL API 配置受限令牌降级模式的 DACL（icacls 不接受未知合成 SID）。

    1) 对每个授权根目录（workspace / 专用临时目录 / 额外目录 / 运行时）：
       复制原 DACL 的全部 ACE（保留继承标志），移除旧的合成 SID ACE，再追加合成
       SID 的可继承 allow ACE（M 或 RX）。对可写（M）授权还确保当前用户 SID 有一条
       完整写 ACE：受限令牌 pass-1 需要用户自身权限（某些临时目录只有
       SYSTEM/Administrators/OWNER RIGHTS，缺少用户 SID ACE 时 pass-1 会失败）。
    2) 对启动计划里的 denies（`.env`、审计/会话/日志、禁止文件夹等）：
       保护该路径的 DACL（PROTECTED_DACL，复制现有 ACE 为显式并清除继承标志），
       移除其中合成 SID 以及限制列表里的 BUILTIN\\Users 的 allow ACE。这样即使
       受保护路径位于已授权目录（或本身带通用读权限），降级子进程的 pass-2 也
       拿不到任何限制 SID，读写都被内核拒绝；普通用户/GUI 的 ACE 保持不变。
    """
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LPVOID = ctypes.c_void_p

    class ACL_HEADER(ctypes.Structure):
        _fields_ = [("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte),
                    ("AclSize", ctypes.c_ushort), ("AceCount", ctypes.c_ushort),
                    ("Sbz2", ctypes.c_ushort)]

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", LPVOID), ("Attributes", wintypes.DWORD)]

    adv.OpenProcessToken.argtypes = [LPVOID, wintypes.DWORD, ctypes.POINTER(LPVOID)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [
        LPVOID, ctypes.c_int, LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD)]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(LPVOID)]
    adv.ConvertStringSidToSidW.restype = wintypes.BOOL
    adv.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(LPVOID), ctypes.POINTER(LPVOID),
        ctypes.POINTER(LPVOID), ctypes.POINTER(LPVOID),
        ctypes.POINTER(LPVOID)]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
        LPVOID, LPVOID, LPVOID, LPVOID]
    adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.GetLengthSid.argtypes = [LPVOID]
    adv.GetLengthSid.restype = wintypes.DWORD
    adv.GetAce.argtypes = [LPVOID, wintypes.DWORD, ctypes.POINTER(LPVOID)]
    adv.GetAce.restype = wintypes.BOOL
    adv.InitializeAcl.argtypes = [LPVOID, wintypes.DWORD, wintypes.DWORD]
    adv.InitializeAcl.restype = wintypes.BOOL
    adv.AddAce.argtypes = [LPVOID, wintypes.DWORD, wintypes.DWORD, LPVOID, wintypes.DWORD]
    adv.AddAce.restype = wintypes.BOOL
    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = LPVOID
    k32.CloseHandle.argtypes = [LPVOID]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [LPVOID]
    k32.LocalFree.restype = LPVOID

    # 当前进程用户 SID（pass-1 用）
    htok = LPVOID()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(htok)):
        raise RuntimeError(f"OpenProcessToken failed: winerror {ctypes.get_last_error()}")
    try:
        size = wintypes.DWORD(0)
        adv.GetTokenInformation(htok, 1, None, 0, ctypes.byref(size))
        if not size.value:
            raise RuntimeError("GetTokenInformation(TokenUser) returned empty size")
        ubuf = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(htok, 1, ubuf, size.value, ctypes.byref(size)):
            raise RuntimeError(f"GetTokenInformation(TokenUser) failed: "
                               f"winerror {ctypes.get_last_error()}")
        user_ptr = int(ctypes.cast(ubuf, ctypes.POINTER(SID_AND_ATTRIBUTES))[0].Sid or 0)
        if not user_ptr:
            raise RuntimeError("TokenUser SID missing")
        user_len = int(adv.GetLengthSid(LPVOID(user_ptr)))
        user_sid_bytes = ctypes.string_at(user_ptr, user_len)
        # 当前登录会话 SID（pass-1 用；wr_denyuser 策略下用户 SID 被设为 deny-only，
        # 靠会话 SID / 通用组 SID 访问 workspace/temp/runtime 与系统目录）
        logon_sid_bytes = b""
        try:
            size2 = wintypes.DWORD(0)
            adv.GetTokenInformation(htok, 2, None, 0, ctypes.byref(size2))
            if size2.value:
                gbuf = ctypes.create_string_buffer(size2.value)
                if adv.GetTokenInformation(htok, 2, gbuf, size2.value,
                                           ctypes.byref(size2)):
                    cnt = int(ctypes.cast(gbuf, ctypes.POINTER(wintypes.DWORD))[0])
                    garr = ctypes.cast(
                        ctypes.addressof(gbuf) + ctypes.sizeof(ctypes.c_void_p),
                        ctypes.POINTER(SID_AND_ATTRIBUTES))
                    for gi in range(cnt):
                        if int(garr[gi].Attributes) & 0xC0000000:
                            lp = int(garr[gi].Sid or 0)
                            if lp:
                                logon_sid_bytes = ctypes.string_at(
                                    lp, int(adv.GetLengthSid(LPVOID(lp))))
                                break
        except Exception as e:
            error_log.swallow("sandbox.windows_logon_sid", e)
    finally:
        k32.CloseHandle(htok)

    def _sid_bytes(text: str) -> bytes:
        psid = LPVOID()
        if not adv.ConvertStringSidToSidW(text, ctypes.byref(psid)):
            raise RuntimeError(f"invalid restricted SID {text}: "
                               f"winerror {ctypes.get_last_error()}")
        try:
            return ctypes.string_at(psid.value, int(adv.GetLengthSid(psid)))
        finally:
            k32.LocalFree(psid)

    sid_bytes = _sid_bytes(sid)
    # 与 sandbox_win.py 限制列表一致的系统可读 SID：受保护路径不允许它放行
    restricted_system_sids = {
        _sid_bytes("S-1-1-0"),         # Everyone
        _sid_bytes("S-1-5-32-545"),    # BUILTIN\Users
        _sid_bytes("S-1-5-4"),         # INTERACTIVE
        _sid_bytes("S-1-5-11"),        # Authenticated Users
        _sid_bytes("S-1-2-0"),         # LOCAL
        _sid_bytes("S-1-2-1"),         # CONSOLE LOGON
    }
    deny_sids = {sid_bytes} | restricted_system_sids
    if logon_sid_bytes:
        deny_sids.add(logon_sid_bytes)

    deny_items: list[dict] = []
    seen_deny: set[str] = set()
    for d in list(plan.get("denies") or []) + list(plan.get("token_denies") or []):
        key_p = str(d.get("path") or "")
        if not key_p or key_p in seen_deny:
            continue
        seen_deny.add(key_p)
        deny_items.append(d)
    deny_sig = []
    for d in deny_items:
        try:
            ctime = os.stat(d["path"]).st_ctime_ns
        except OSError:
            ctime = 0
        deny_sig.append((d["path"], bool(d.get("recursive", True)), ctime))
    grant_sig = tuple((g["path"], g["rights"], g.get("kind", "")) for g in plan["grants"])
    grant_roots_r = [_real(g["path"]) for g in plan["grants"]]
    key = ("rstr-acl", sid, user_sid_bytes, logon_sid_bytes, grant_sig,
           tuple(deny_sig))
    if key in _WIN_ACL_CACHE:
        return

    def _make_ace(sb: bytes, mask: int, flags: int = 3) -> bytes:
        n = 8 + len(sb)
        b = bytearray(n)
        b[0] = 0                    # ACCESS_ALLOWED_ACE_TYPE
        b[1] = flags                # 默认 OI | CI；祖先遍历 ACE 用 0（不继承）
        b[2:4] = n.to_bytes(2, "little")
        b[4:8] = mask.to_bytes(4, "little")
        b[8:] = sb
        return bytes(b)

    def _read_dacl(path: str) -> tuple[LPVOID, LPVOID, bytes | None]:
        """返回 (p_dacl, p_sd, error_msg)；调用方必须 LocalFree p_sd。"""
        p_dacl = LPVOID()
        p_sd = LPVOID()
        rc = adv.GetNamedSecurityInfoW(
            path, 1, 4, None, None, ctypes.byref(p_dacl), None, ctypes.byref(p_sd))
        if rc != 0:
            return LPVOID(), LPVOID(), f"GetNamedSecurityInfoW failed for {path}: winerror {rc}"
        if not p_dacl.value:
            if p_sd.value:
                k32.LocalFree(p_sd)
            return LPVOID(), LPVOID(), f"null DACL for {path}"
        return p_dacl, p_sd, None

    def _write_dacl(path: str, aces: list[bytes], protected: bool) -> None:
        all_bytes = list(aces)
        total = 8 + sum(len(a) for a in all_bytes)
        acl_buf = ctypes.create_string_buffer(max(total, 8))
        acl_addr = ctypes.c_void_p(ctypes.addressof(acl_buf))
        if not adv.InitializeAcl(acl_addr, total, 2):
            raise RuntimeError(f"InitializeAcl failed for {path}: "
                               f"winerror {ctypes.get_last_error()}")
        for raw in all_bytes:
            rb = ctypes.create_string_buffer(raw, len(raw))
            if not adv.AddAce(acl_addr, 2, 0xFFFFFFFF,
                              ctypes.c_void_p(ctypes.addressof(rb)), len(raw)):
                raise RuntimeError(f"AddAce failed for {path}: "
                                   f"winerror {ctypes.get_last_error()}")
        info = 4 | (0x80000000 if protected else 0)   # DACL | PROTECTED_DACL
        rc = adv.SetNamedSecurityInfoW(path, 1, info, None, None, acl_addr, None)
        if rc != 0:
            raise RuntimeError(f"SetNamedSecurityInfoW failed for {path}: winerror {rc}")

    # 1) 授权目录/文件：合成 SID allow ACE + 可写目录的用户写 ACE
    for g in plan["grants"]:
        p = g["path"]
        file_grant = g.get("kind") == "file"
        if file_grant:
            if not os.path.isfile(p):
                raise RuntimeError(f"sandbox grant file missing: {p}")
        else:
            try:
                Path(p).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise RuntimeError(f"sandbox mkdir failed for {p}: {e}") from e
            if not os.path.isdir(p):
                raise RuntimeError(f"sandbox grant path is not a directory: {p}")
        p_dacl, p_sd, err = _read_dacl(p)
        if err:
            raise RuntimeError(err)
        try:
            hdr = ACL_HEADER.from_address(p_dacl.value)
            keep: list[bytes] = []
            user_has_write = False
            mask = 0x1301BF if g.get("rights") == "M" else 0x1200A9
            for idx in range(int(hdr.AceCount)):
                pa = LPVOID()
                if not adv.GetAce(p_dacl, idx, ctypes.byref(pa)) or not pa.value:
                    raise RuntimeError(f"GetAce failed for {p}[{idx}]")
                hb = (ctypes.c_ubyte * 4).from_address(pa.value)
                ace_type = int(hb[0])
                ace_size = int(hb[2]) | (int(hb[3]) << 8)
                if ace_size < 4:
                    raise RuntimeError(f"invalid ACE size in {p}[{idx}]")
                raw = ctypes.string_at(pa.value, ace_size)
                # ACCESS_ALLOWED_ACE(0) / ACCESS_DENIED_ACE(1): SID at offset 8
                if ace_size >= 8 and ace_type in (0, 1):
                    ace_sid = raw[8:]
                    if ace_sid == sid_bytes or (
                            logon_sid_bytes and ace_sid == logon_sid_bytes):
                        continue
                    if (g.get("rights") == "M" and ace_type == 0
                            and ace_sid == user_sid_bytes):
                        amask = int.from_bytes(raw[4:8], "little")
                        if (amask & 0x1301BF) == 0x1301BF:
                            user_has_write = True
                keep.append(raw)
            ace_flags = 0 if file_grant else 3
            keep.append(_make_ace(sid_bytes, mask, flags=ace_flags))
            if logon_sid_bytes:
                keep.append(_make_ace(logon_sid_bytes, mask, flags=ace_flags))
            if g.get("rights") == "M" and not user_has_write:
                keep.append(_make_ace(user_sid_bytes, mask))
            try:
                _write_dacl(p, keep, protected=False)
            except Exception as e:
                if (g.get("rights") == "RX"
                        and g.get("why") in ("runtime", "ext_read")
                        and _acl_write_denied(e)):
                    error_log.swallow("sandbox.windows_token_acl.grant_ro_denied",
                                      RuntimeError(f"{p}: {e}"))
                    continue
                raise
        finally:
            if p_sd.value:
                k32.LocalFree(p_sd)

    # 1b) 祖先目录：给合成 SID 添加仅遍历 (0x1200A0) 的非继承 allow ACE。
    #     受限令牌可能没有可用的 SeChangeNotifyPrivilege（例如父进程本身受限），
    #     不做这一步时子进程无法穿过 C:\Users\A\AppData\... 到达 workspace/
    #     运行时，会在启动阶段 rc=5；只遍历不授予列出或读取文件内容。
    if not _windows_token_has_change_notify():
        for anc in _grant_ancestor_dirs(plan["grants"]):
            p = str(anc)
            if not os.path.isdir(p):
                continue
            try:
                p_dacl, p_sd, err = _read_dacl(p)
                if err:
                    continue
                try:
                    hdr = ACL_HEADER.from_address(p_dacl.value)
                    keep: list[bytes] = []
                    has_traverse = False
                    for idx in range(int(hdr.AceCount)):
                        pa = LPVOID()
                        if not adv.GetAce(p_dacl, idx, ctypes.byref(pa)) or not pa.value:
                            raise RuntimeError(f"GetAce failed for {p}[{idx}]")
                        hb = (ctypes.c_ubyte * 4).from_address(pa.value)
                        ace_type = int(hb[0])
                        ace_size = int(hb[2]) | (int(hb[3]) << 8)
                        if ace_size < 4:
                            raise RuntimeError(f"invalid ACE size in {p}[{idx}]")
                        raw = ctypes.string_at(pa.value, ace_size)
                        if (ace_size >= 8 and ace_type == 0
                                and (int.from_bytes(raw[4:8], "little") & 0x20)):
                            if raw[8:] == sid_bytes or raw[8:] in deny_sids:
                                has_traverse = True
                        keep.append(raw)
                    if not has_traverse:
                        keep.append(_make_ace(sid_bytes, 0x1200A0, flags=0))
                        if logon_sid_bytes:
                            keep.append(_make_ace(logon_sid_bytes, 0x1200A0, flags=0))
                        _write_dacl(p, keep, protected=False)
                finally:
                    if p_sd.value:
                        k32.LocalFree(p_sd)
            except Exception as e:
                # 常见于 C:\Users 等非当前用户可改 DACL 的祖先：跳过，不影响探测判定
                error_log.swallow("sandbox.windows_traverse_ace", e)

    # 2) 受保护路径 / 用户禁止文件夹 / 程序源码：移除全部限制 SID allow ACE。
    #    未命中任何限制 SID 的路径保持原 DACL 不动（不改 .env / 源码的继承设置）；
    #    位于授权根内且暂不存在的路径不写缓存，等出现后下次执行重新套用保护。
    missing_deny = False
    for d in deny_items:
        p = d["path"]
        if not os.path.exists(p):
            if d.get("must_exist") or any(_under(_real(p), gr)
                                          for gr in grant_roots_r):
                missing_deny = True
            continue
        p_dacl, p_sd, err = _read_dacl(p)
        if err:
            raise RuntimeError(err)
        try:
            hdr = ACL_HEADER.from_address(p_dacl.value)
            keep = []
            changed = False
            for idx in range(int(hdr.AceCount)):
                pa = LPVOID()
                if not adv.GetAce(p_dacl, idx, ctypes.byref(pa)) or not pa.value:
                    raise RuntimeError(f"GetAce failed for {p}[{idx}]")
                hb = (ctypes.c_ubyte * 4).from_address(pa.value)
                ace_type = int(hb[0])
                ace_size = int(hb[2]) | (int(hb[3]) << 8)
                if ace_size < 4:
                    raise RuntimeError(f"invalid ACE size in {p}[{idx}]")
                raw = ctypes.string_at(pa.value, ace_size)
                if ace_size >= 8 and ace_type in (0, 1):
                    if raw[8:] in deny_sids:
                        # 仅遍历 (0x1200A0) 的 allow ACE 不授予读取/列出，保留它以免
                        # 破坏作为运行时/临时目录祖先的受保护目录的路径穿越。
                        if (ace_type == 0
                                and (int.from_bytes(raw[4:8], "little") & ~0x1200A0) == 0):
                            keep.append(raw)
                            continue
                        changed = True
                        continue
                # 关闭继承时把 ACE 转为显式，避免继承标志残留导致保护失效
                b = bytearray(raw)
                b[1] = int(b[1]) & ~0x10          # clear INHERITED_ACE
                keep.append(bytes(b))
            if changed:
                _write_dacl(p, keep, protected=True)
        finally:
            if p_sd.value:
                k32.LocalFree(p_sd)

    if not missing_deny:
        _WIN_ACL_CACHE.add(key)

def materialize_launch(argv: list[str], ws: Path, st: SandboxStatus,
                       env_path: str | Path | None = None,
                       extra_read_paths: list[str | Path] | None = None):
    """返回 (实际要执行的 argv, 清理函数|None)。

    POSIX（seatbelt/bwrap）与沙箱关闭时原样返回：argv 已在 wrap_argv 包装好。
    Windows 沙箱无法通过包装 argv 生效（需要 STARTUPINFOEX/受限令牌），
    这里改为把配置写到沙箱专用临时目录，并返回 sandbox_win.py 启动器命令行；
    调用方应在子进程结束后调用清理函数（启动器读取后也会自行删除配置）。
    """
    if os.name != "nt" or st.provider not in ("appcontainer", "restricted"):
        return list(argv), None
    # 运行时只读授权对 AppContainer 与受限令牌都必需：解释器/venv 需要读取
    # 自己的运行时目录（pyvenv.cfg、stdlib、DLL）；写权限仍只给 workspace/temp。
    plan = windows_launch_plan(argv, ws, env_path,
                               extra_read_paths=extra_read_paths)
    if plan.get("extra_errors"):
        raise RuntimeError("Windows sandbox extra folders: "
                           + "; ".join(plan["extra_errors"]))
    temp = Path(plan["temp"])
    temp.mkdir(parents=True, exist_ok=True)
    Path(plan["cwd"]).mkdir(parents=True, exist_ok=True)
    cfg = dict(plan["config"])
    if st.provider == "appcontainer":
        import sandbox_win
        sid = sandbox_win.ensure_profile(plan["profile_name"])
        _apply_windows_acl(plan, sid)
        cfg["provider"] = "appcontainer"
        cfg["sid"] = sid
    else:
        sid = windows_restricted_sid(plan["profile_name"])
        _apply_windows_token_grants(plan, sid)
        cfg["provider"] = "restricted"
        cfg["restricted_sid"] = sid
        cfg["restricted_strategy"] = getattr(st, "win_strategy", "") or "full"
    cfg_path = temp / f"launch-{os.getpid()}-{uuid.uuid4().hex}.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    launcher = [sys.executable, str(Path(__file__).with_name("sandbox_win.py")),
                "--config", str(cfg_path)]

    acl_state_path = Path(str(cfg_path) + ".acl")

    def _cleanup() -> None:
        try:
            cfg_path.unlink()
        except OSError as e:
            error_log.swallow("sandbox.cleanup_launch_config", e)
        # 启动器若在运行期临时 DENY 期间被超时强杀，由父进程兜底恢复 DACL
        try:
            if acl_state_path.exists():
                import sandbox_win
                sandbox_win.restore_transient_deny_state(str(acl_state_path))
        except Exception as e:
            error_log.swallow("sandbox.cleanup_acl_state", e)

    return launcher, _cleanup


def _ext_raw(values: dict | None, key: str, default: str = "") -> str:
    if values is not None:
        return str(values.get(key, default) or "").strip()
    return str(os.environ.get(key, default) or "").strip()


EXT_FS_MODES = ("follow", "strict", "narrow", "off")


def extension_fs_mode(key: str, values: dict | None = None) -> str:
    """读取 MCP/DSH 读写范围模式：follow / strict / narrow / off，非法值回 follow。"""
    raw = _ext_raw(values, key, "follow").lower()
    return raw if raw in EXT_FS_MODES else "follow"


def extension_env_allow(values: dict | None = None) -> set[str]:
    """MCP/DSH 子进程显式保留的环境变量名（来自 HARNESS_EXT_ENV_ALLOW）。"""
    raw = _ext_raw(values, "HARNESS_EXT_ENV_ALLOW", "")
    return {x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()}


def _ext_exec_values(values: dict | None) -> dict:
    return {
        "HARNESS_EXEC_SANDBOX": _ext_raw(values, "HARNESS_EXEC_SANDBOX", "strict"),
        "HARNESS_SANDBOX_BWRAP": _ext_raw(values, "HARNESS_SANDBOX_BWRAP", ""),
    }


def extension_sandbox(ws: Path, env_path: str | Path | None = None,
                      values: dict | None = None,
                      mode: str | None = None) -> SandboxStatus:
    """MCP/DSH 子进程的路径保护模式。

    * follow（默认）：跟随主 agent 的执行沙箱（HARNESS_EXEC_SANDBOX 的 effective 值）；
    * strict：仅工作区、专用临时目录、额外授权文件夹与运行时（扩展专用只读路径也可加入）；
    * narrow：普通用户文件/家目录/缓存/工作区可读写，只拒绝应用敏感路径（仅 macOS/Linux）；
    * off：用户显式取消 MCP/DSH 读写区域限制。
    Windows 上 strict/narrow 均使用 AppContainer/受限令牌允许列表，两者等效；
    沙箱不可用时 fail-closed，需显式选 off。
    """
    mode = str(mode or "follow").strip().lower()
    if mode not in EXT_FS_MODES:
        mode = "follow"
    if mode == "off":
        return SandboxStatus("off", "off", "none",
                             "MCP/DSH read-write restriction disabled by user")
    if sys.platform.startswith("win"):
        # Windows 上没有 Unix 的“只拒绝敏感子路径”模式：strict / narrow 均使用
        # AppContainer / 受限令牌的允许列表（工作区 + 专用临时目录 + 额外授权文件夹 +
        # 运行时，扩展自身需要的只读路径自动加入），与主 agent Windows 沙箱一致。
        if mode == "follow":
            main = status(ws, _ext_exec_values(values))
            if main.effective in ("appcontainer", "restricted"):
                return SandboxStatus(
                    "follow", main.effective, main.provider,
                    f"follow main agent ({main.effective}: {main.detail})",
                    win_strategy=main.win_strategy)
            if main.effective == "off" and main.requested == "off":
                return SandboxStatus("follow", "off", "none",
                                     "follow main agent (main exec sandbox is off)")
            return SandboxStatus("follow", "off", "none",
                                 f"follow main agent unavailable: {main.detail}")
        st = _windows_status(ws, mode)
        if st.effective in ("appcontainer", "restricted"):
            return st
        return SandboxStatus(mode, "off", "none", st.detail)
    if mode == "follow":
        main = status(ws, _ext_exec_values(values))
        if main.effective in ("strict", "narrow") and main.provider in ("seatbelt", "bwrap"):
            return SandboxStatus("follow", main.effective, main.provider,
                                 f"follow main agent ({main.effective}: {main.detail})",
                                 bwrap_path=main.bwrap_path)
        if main.effective == "off" and main.requested == "off":
            return SandboxStatus("follow", "off", "none",
                                 "follow main agent (main exec sandbox is off)")
        return SandboxStatus("follow", "off", "none",
                             f"follow main agent unavailable: {main.detail}")
    # strict / narrow
    if sys.platform == "darwin":
        exe = "/usr/bin/sandbox-exec"
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            detail = ("macOS seatbelt strict (workspace + allowed folders only)"
                      if mode == "strict" else
                      "macOS seatbelt narrow (normal user files allowed; app-sensitive paths denied)")
            return SandboxStatus(mode, mode, "seatbelt", detail)
        return SandboxStatus(mode, "off", "none", "sandbox-exec not found")
    if sys.platform.startswith("linux"):
        override = _ext_raw(values, "HARNESS_SANDBOX_BWRAP", "")
        path = override or shutil.which("bwrap") or ""
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            if _bwrap_works(path):
                detail = ("bubblewrap strict (workspace + allowed folders only)"
                          if mode == "strict" else
                          "bubblewrap narrow (normal user files allowed; app-sensitive paths masked)")
                return SandboxStatus(mode, mode, "bwrap", detail, bwrap_path=path)
            return SandboxStatus(mode, "off", "none",
                                 "bubblewrap present but unusable (unprivileged userns?)")
        return SandboxStatus(mode, "off", "none",
                             "bubblewrap not found (install bubblewrap or set HARNESS_SANDBOX_BWRAP)")
    return SandboxStatus(mode, "off", "none", "no path sandbox on this platform")


def wrap_extension_argv(argv: list[str], ws: Path, env_path: str | Path | None = None,
                        values: dict | None = None, mode: str | None = None,
                        extra_read_paths: list[str | Path] | None = None
                        ) -> tuple[list[str], SandboxStatus]:
    """按 MCP/DSH 读写模式包装进程 argv；返回 (argv, 状态)。"""
    raw = [str(a) for a in argv]
    mode_n = str(mode or "follow").strip().lower()
    if mode_n not in EXT_FS_MODES:
        mode_n = "follow"
    st = extension_sandbox(ws, env_path, values, mode_n)
    if sys.platform.startswith("win") and st.effective == "off":
        # Windows：显式 strict/narrow，或主沙箱未关闭时的 follow，若 Windows 沙箱
        # 不可用则 fail-closed；用户必须显式选择 off 才能以无隔离方式启动。
        required = mode_n != "off"
        if mode_n == "follow":
            main_req = _ext_raw(values, "HARNESS_EXEC_SANDBOX", "strict").strip().lower()
            required = main_req != "off"
        if required:
            raise SandboxConfigError(
                f"Windows sandbox unavailable for MCP/DSH: {st.detail}; "
                f"set the extension scope to off explicitly to run without isolation")
    if st.effective == "off" or st.provider not in (
            "seatbelt", "bwrap", "appcontainer", "restricted"):
        return raw, st
    if st.provider in ("appcontainer", "restricted"):
        return raw, st
    return wrap_argv(raw, ws, st, env_path,
                     extra_read_paths=extra_read_paths), st


def status(ws: Path, values: dict | None = None) -> SandboxStatus:
    values = values or {}
    requested = str(values.get("HARNESS_EXEC_SANDBOX", "strict") or "strict").strip().lower()
    if requested not in REQUESTED_MODES:
        # full 属于 L2，本期未实现；非法值统一按默认 strict 处理，交给可用性检测。
        if requested == "full":
            error_log.swallow("sandbox.status", "HARNESS_EXEC_SANDBOX=full is not implemented; using strict")
        requested = "strict"
    if requested == "off":
        return SandboxStatus("off", "off", "none", "disabled")

    if sys.platform == "darwin":
        exe = "/usr/bin/sandbox-exec"
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            detail = "macOS seatbelt" + (" (strict allowlist)" if requested == "strict" else "")
            return SandboxStatus(requested, requested, "seatbelt", detail)
        return SandboxStatus(requested, "off", "none", "sandbox-exec not found")

    if sys.platform.startswith("linux"):
        override = str(values.get("HARNESS_SANDBOX_BWRAP", "") or "").strip()
        path = override or shutil.which("bwrap") or ""
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            if _bwrap_works(path):
                detail = "bubblewrap" + (" (strict allowlist)" if requested == "strict" else "")
                return SandboxStatus(requested, requested, "bwrap", detail, path)
            return SandboxStatus(requested, "off", "none",
                                 "bubblewrap present but unusable (unprivileged userns?)")
        return SandboxStatus(requested, "off", "none",
                             "bubblewrap not found (install bubblewrap or set HARNESS_SANDBOX_BWRAP)")

    if sys.platform.startswith("win"):
        return _windows_status(ws, requested)

    return SandboxStatus(requested, "off", "none", "no narrow sandbox on this platform")


# ---------------------------------------------------------------- L1 wrap
def _sbpl_quote(s: str) -> str:
    return (s.replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n").replace("\r", "\\r"))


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


def _mac_strict_ro_roots() -> list[str]:
    """strict 模式下只读放行的系统路径（核心工具/动态库/系统配置）。"""
    cands = ["/System", "/usr", "/bin", "/sbin", "/private/etc", "/etc",
             "/private/var/db/dyld", "/Library", "/Applications",
             "/opt/homebrew", "/usr/local"]
    out: list[str] = []
    for p in cands:
        try:
            if os.path.exists(p) and p not in out:
                out.append(p)
        except OSError as e:
            error_log.swallow("sandbox._mac_strict_ro_roots", e)
    return out


def sbpl_profile_strict(ws: Path, env_path: str | Path | None = None,
                        extra_entries: list[dict] | None = None,
                        extra_read_paths: list[str | Path] | None = None) -> str:
    """strict 模式 seatbelt profile：默认拒绝所有文件读写，仅放行工作区/临时目录/运行时/额外授权。"""
    plan = strict_sandbox_plan(ws, env_path, extra_entries, extra_read_paths)
    if plan["errors"]:
        raise SandboxConfigError("; ".join(plan["errors"]))
    q = _sbpl_quote
    lines = [
        "(version 1)",
        "(allow default)",
        f'(deny file-read* file-write* (subpath "{q("/")}"))',
        # 根目录本身需要可读（否则 dyld/路径解析会直接 abort）
        f'(allow file-read* (literal "/"))',
        # 只放行元数据（stat 等）以兼容路径解析；内容读取仍被拒绝
        f'(allow file-read-metadata (subpath "{q("/")}"))',
    ]
    for r in _mac_strict_ro_roots():
        lines.append(f'(allow file-read* (subpath "{q(r)}"))')
    for d in ("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random", "/dev/tty"):
        try:
            if os.path.exists(d):
                lines.append(f'(allow file-read* file-write* (literal "{q(d)}"))')
        except OSError as e:
            error_log.swallow("sandbox.sbpl_profile_strict", e)
    for r in plan["runtime_roots"]:
        lines.append(f'(allow file-read* (subpath "{q(r)}"))')
    for g in plan["grants"]:
        gp = _sbpl_quote(g["path"])
        if g["rights"] == "M":
            lines.append(f'(allow file-read* file-write* (subpath "{gp}"))')
        elif g.get("kind") == "file":
            lines.append(f'(allow file-read* (literal "{gp}"))')
        else:
            lines.append(f'(allow file-read* (subpath "{gp}"))')
    # 受保护路径/递归禁止文件夹放在最后 → 覆盖上面的 allow
    for p in plan["deny_paths"]:
        lines.append(f'(deny file-read* file-write* (subpath "{q(p)}"))')
    return "\n".join(lines) + "\n"


def _proc_environ_paths(pid: int | None = None) -> list[str]:
    """返回 /proc/<pid>/environ（仅存在的）。线程 environ 由 task 目录整体遮蔽。"""
    base = Path("/proc") / str(int(pid if pid is not None else os.getpid()))
    out: list[str] = []
    envp = base / "environ"
    try:
        if envp.exists():
            out.append(str(envp))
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
    # （子进程自身环境已由 sanitize_env 清洗）。线程路径不逐个枚举（短命线程
    # 会在扫描后退出，导致 bwrap 对不存在的父目录 mkdir 失败）；直接用空的
    # tmpfs 遮住整个 /proc/<pid>/task 目录，稳定覆盖所有线程。
    try:
        for proc_env in _proc_environ_paths():
            args += ["--ro-bind", "/dev/null", proc_env]
        task_dir = Path("/proc") / str(os.getpid()) / "task"
        if task_dir.is_dir():
            args += ["--tmpfs", str(task_dir)]
    except Exception as e:
        error_log.swallow("sandbox._bwrap_argv", e)

    args += ["--"] + list(argv)
    return args


def _bwrap_strict_argv(argv: list[str], ws: Path, st: SandboxStatus,
                       env_path: str | Path | None = None,
                       extra_entries: list[dict] | None = None,
                       extra_read_paths: list[str | Path] | None = None) -> list[str]:
    """strict 模式 bwrap：空根 + 只读系统目录 + 工作区/临时目录/额外授权 + /tmp tmpfs。"""
    assert st.bwrap_path
    plan = strict_sandbox_plan(ws, env_path, extra_entries, extra_read_paths)
    if plan["errors"]:
        raise SandboxConfigError("; ".join(plan["errors"]))
    args = [st.bwrap_path, "--die-with-parent", "--unshare-pid"]
    for d in ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc"):
        try:
            if os.path.islink(d):
                target = os.readlink(d)
                args += ["--symlink", target, d]
            elif os.path.isdir(d):
                args += ["--ro-bind", d, d]
        except OSError as e:
            error_log.swallow("sandbox._bwrap_strict_argv", e)
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for r in plan["runtime_roots"]:
        args += ["--ro-bind", r, r]
    for g in plan["grants"]:
        flag = "--bind" if g["rights"] == "M" else "--ro-bind"
        args += [flag, g["path"], g["path"]]
    grant_roots = [Path(g["path"]) for g in plan["grants"]]
    for p in plan["deny_paths"]:
        pp = Path(p)
        if not any(_under(pp, root) for root in grant_roots):
            continue
        if not pp.exists():
            continue
        if pp.is_dir():
            args += ["--tmpfs", str(pp)]
        else:
            args += ["--ro-bind", "/dev/null", str(pp)]
    args += ["--"] + list(argv)
    return args


def wrap_argv(argv: list[str], ws: Path, st: SandboxStatus,
              env_path: str | Path | None = None,
              extra_read_paths: list[str | Path] | None = None) -> list[str]:
    """按 status.effective 包装 argv；不可用/关闭时原样返回。

    严格模式（strict，Unix）：按 allowlist 构造 seatbelt/bwrap 参数；
    Windows 的 AppContainer / 受限令牌无法靠 argv 包装，由 materialize_launch
    交给 sandbox_win.py 启动器，这里原样返回。
    """
    argv = [str(a) for a in argv]
    if st.effective == "off" or not argv:
        return argv
    if st.provider == "seatbelt":
        if st.effective == "strict":
            profile = sbpl_profile_strict(ws, env_path, extra_read_paths=extra_read_paths)
        else:
            profile = sbpl_profile(ws, env_path)
        return ["/usr/bin/sandbox-exec", "-p", profile] + argv
    if st.provider == "bwrap":
        if st.effective == "strict":
            return _bwrap_strict_argv(argv, ws, st, env_path,
                                      extra_read_paths=extra_read_paths)
        return _bwrap_argv(argv, ws, st, env_path)
    if st.provider in ("appcontainer", "restricted"):
        return argv
    return argv
