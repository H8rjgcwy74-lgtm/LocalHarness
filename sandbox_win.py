"""sandbox_win.py — Windows 执行沙箱启动器（AppContainer 首选 / 受限令牌备用）

两种用法（全部由 sandbox.py 调用，不依赖任何第三方预编译沙箱二进制）：
  * --config <json>：读取启动计划 → 在 Windows 沙箱内创建真实子进程（继承本进程
    stdout/stderr）→ 等待退出并返回相同退出码；启动器被杀/退出时 Job Object 的
    KILL_ON_JOB_CLOSE 会把容器内整棵进程树一并回收；
  * --probe <appcontainer|restricted> [--profile NAME] [--workspace DIR]：自检当前
    机器能否创建对应沙箱并运行 `cmd /c exit 0`（sandbox.status 用结果选择实际生效模式）。

隔离实现全部走系统 API（ctypes）：
  * AppContainer：CreateAppContainerProfile + SECURITY_CAPABILITIES（含
    internetClient / privateNetworkClientServer 能力）启动低权限容器；文件授权
    由 sandbox.py 用 icacls 授予 workspace / 专用临时目录 / Python 运行时；
  * 受限令牌：默认降级策略 wr_denyuser 使用 CreateRestrictedToken(DISABLE_MAX_PRIVILEGE |
    SANDBOX_INERT | WRITE_RESTRICTED) 并附带限制 SID 列表（登录 SID、Everyone、合成
    工作区 SID）。WRITE_RESTRICTED 让限制 SID 只参与写检查，因此子进程能正常加载系统
    DLL 启动；读隔离由 sandbox.py 在运行期对受保护路径临时加当前用户 DENY(read) ACE
    提供（退出或超时恢复），授权目录（workspace / 临时目录 / 额外目录 / 运行时）仍由
    合成 SID 放行写权限。不带 WRITE_RESTRICTED 的旧策略（full*）在标准用户权限下会因
    pass-2 读检查要求系统 DLL 授予合成 SID 而必然失败，仅保留作诊断 opt-in；
  * Job Object：KILL_ON_JOB_CLOSE，做进程树可靠管理与强杀。

本文件也可在非 Windows 上 import（仅纯函数部分，供单元测试）。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
import subprocess
import sys

# ---- Win32 常量
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
SW_HIDE = 0
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
SE_GROUP_ENABLED = 0x00000004
SE_GROUP_LOGON_ID = 0xC0000000
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF
TOKEN_ALL_ACCESS = 0x000F01FF
DISABLE_MAX_PRIVILEGE = 0x00000001
SANDBOX_INERT = 0x00000002
WRITE_RESTRICTED = 0x00000008
USERS_SID = "S-1-5-32-545"
EVERYONE_SID = "S-1-1-0"
INTERACTIVE_SID = "S-1-5-4"
AUTHENTICATED_USERS_SID = "S-1-5-11"
LOCAL_SID = "S-1-2-0"
CONSOLE_LOGON_SID = "S-1-2-1"

_STRATEGY_ALL_SIDS = (
    "logon", "everyone", "users", "interactive", "authusers", "local",
    "consolelogon", "rsid",
)
_RESTRICTED_STRATEGIES = {
    # name: (restricting SID names, window mode)
    # 经验证：非 WRITE_RESTRICTED 的受限令牌在标准用户权限下会因 pass-2 读检查
    # 要求系统 DLL 授予合成 rsid（普通用户无法修改系统目录 ACL）而必然以 rc=5
    # 失败。WRITE_RESTRICTED 让限制 SID 只参与写检查；读隔离由启动器在运行期对
    # 受保护路径临时加当前用户 DENY(read) ACE 提供（退出/超时恢复，状态文件兜底）。
    "wr_denyuser": (("logon", "everyone", "rsid"), "hidden"),
}
_WRITE_RESTRICTED_STRATEGIES = {"wr_denyuser"}
_DISABLE_USER_STRATEGIES = {"wr_denyuser"}

# 仅用于诊断/兼容旧配置：无 WRITE_RESTRICTED 的策略在当前 Windows 会话不可达。
# 默认探测不再尝试，可通过 LOCAL_HARNESS_WIN_RESTRICTED_LEGACY_PROBE=1 显式开启。
_LEGACY_RESTRICTED_STRATEGIES = {
    "full": (_STRATEGY_ALL_SIDS, "hidden"),
    "full_nowindow": (_STRATEGY_ALL_SIDS, "nowindow"),
    "full_detached": (_STRATEGY_ALL_SIDS, "detached"),
    "full_no_users": (tuple(s for s in _STRATEGY_ALL_SIDS if s != "users"),
                      "hidden"),
    "full_min": (("logon", "everyone", "rsid"), "hidden"),
    "full_min_nowindow": (("logon", "everyone", "rsid"), "nowindow"),
}


def _restricted_strategy_spec(name: str) -> tuple[tuple[str, ...], str]:
    if name in _RESTRICTED_STRATEGIES:
        return _RESTRICTED_STRATEGIES[name]
    if name in _LEGACY_RESTRICTED_STRATEGIES:
        return _LEGACY_RESTRICTED_STRATEGIES[name]
    return _RESTRICTED_STRATEGIES["wr_denyuser"]


def restricted_strategy_names() -> list[str]:
    """按优先级返回受限令牌启动策略（探测时依次尝试）。"""
    names = list(_RESTRICTED_STRATEGIES)
    if os.environ.get("LOCAL_HARNESS_WIN_RESTRICTED_LEGACY_PROBE") == "1":
        names += list(_LEGACY_RESTRICTED_STRATEGIES)
    return names


def restricted_strategy_window_mode(name: str) -> str:
    return _restricted_strategy_spec(name)[1]


def restricted_strategy_sids(name: str) -> tuple[str, ...]:
    return _restricted_strategy_spec(name)[0]
STD_INPUT_HANDLE = -10
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3

HR_ALREADY_EXISTS = 0x800700B7
INTERNET_CLIENT_SID = "S-1-15-3-1"
PRIVATE_NETWORK_SID = "S-1-15-3-3"

# ---- ctypes 基础类型（不依赖 wintypes，非 Windows 也能定义）
HANDLE = ctypes.c_void_p
DWORD = ctypes.c_uint32
BOOL = ctypes.c_int
WORD = ctypes.c_uint16
LPVOID = ctypes.c_void_p
LPWSTR = ctypes.c_wchar_p
LPCWSTR = ctypes.c_wchar_p
SIZE_T = ctypes.c_size_t
ULONG_PTR = ctypes.c_size_t
LARGE_INTEGER = ctypes.c_int64


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", DWORD), ("lpSecurityDescriptor", LPVOID),
                ("bInheritHandle", BOOL)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", DWORD), ("lpReserved", LPWSTR), ("lpDesktop", LPWSTR),
        ("lpTitle", LPWSTR), ("dwX", DWORD), ("dwY", DWORD),
        ("dwXSize", DWORD), ("dwYSize", DWORD),
        ("dwXCountChars", DWORD), ("dwYCountChars", DWORD),
        ("dwFillAttribute", DWORD), ("dwFlags", DWORD),
        ("wShowWindow", WORD), ("cbReserved2", WORD),
        ("lpReserved2", LPVOID), ("hStdInput", HANDLE),
        ("hStdOutput", HANDLE), ("hStdError", HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", LPVOID)]


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", LPVOID), ("Capabilities", LPVOID),
                ("CapabilityCount", DWORD), ("Reserved", DWORD)]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", LPVOID), ("Attributes", DWORD)]


class TRUSTEE_W(ctypes.Structure):
    _fields_ = [("pMultipleTrustee", LPVOID),
                ("MultipleTrusteeOperation", DWORD),
                ("TrusteeForm", DWORD),
                ("TrusteeType", DWORD),
                ("ptstrName", LPVOID)]


class EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [("grfAccessPermissions", DWORD),
                ("grfAccessMode", DWORD),
                ("grfInheritance", DWORD),
                ("Trustee", TRUSTEE_W)]


class TOKEN_DEFAULT_DACL(ctypes.Structure):
    _fields_ = [("DefaultDacl", LPVOID)]


class ACL_HEADER(ctypes.Structure):
    _fields_ = [("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte),
                ("AclSize", WORD), ("AceCount", WORD), ("Sbz2", WORD)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", HANDLE), ("hThread", HANDLE),
                ("dwProcessId", DWORD), ("dwThreadId", DWORD)]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", LARGE_INTEGER),
        ("PerJobUserTimeLimit", LARGE_INTEGER),
        ("LimitFlags", DWORD),
        ("MinimumWorkingSetSize", SIZE_T),
        ("MaximumWorkingSetSize", SIZE_T),
        ("ActiveProcessLimit", DWORD),
        ("Affinity", ULONG_PTR),
        ("PriorityClass", DWORD),
        ("SchedulingClass", DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", SIZE_T),
        ("JobMemoryLimit", SIZE_T),
        ("PeakProcessMemoryUsed", SIZE_T),
        ("PeakJobMemoryUsed", SIZE_T),
    ]


# ---------------------------------------------------------------- 纯函数（跨平台可测）
def build_env_block(env: dict[str, str]) -> str:
    """生成 CreateProcessW(CREATE_UNICODE_ENVIRONMENT) 需要的环境块（双 NUL 结尾）。"""
    items: list[tuple[str, str]] = []
    for k, v in (env or {}).items():
        ks = str(k)
        vs = "" if v is None else str(v)
        if not ks or "=" in ks or "\x00" in ks or "\x00" in vs:
            continue
        items.append((ks, vs))
    items.sort(key=lambda kv: kv[0].upper())
    return "".join(f"{k}={v}\x00" for k, v in items) + "\x00"


def command_line(argv: list[str]) -> str:
    """按 Windows 命令行规则拼接 argv（与 subprocess.list2cmdline 一致）。"""
    return subprocess.list2cmdline([str(a) for a in argv])


def merge_launch_env(base: dict[str, str], extra: dict[str, str] | None) -> dict[str, str]:
    out = dict(base)
    for k, v in (extra or {}).items():
        if k and v is not None:
            out[str(k)] = str(v)
    return out


def resolve_executable(argv: list[str], env: dict[str, str] | None = None) -> str:
    """解析可执行文件绝对路径（AppContainer 下依赖系统搜索不可靠，先由启动器解析）。"""
    if not argv:
        raise ValueError("empty argv")
    exe = str(argv[0])
    if os.path.isabs(exe) and os.path.isfile(exe):
        return exe
    envp = env if env is not None else os.environ
    path = envp.get("PATH") or envp.get("Path") or os.environ.get("PATH", "")
    found = shutil.which(exe, path=path)
    if not found:
        sysroot = envp.get("SystemRoot") or envp.get("SYSTEMROOT") or os.environ.get("SystemRoot", r"C:\Windows")
        cand = os.path.join(sysroot, "System32",
                            exe if exe.lower().endswith(".exe") else exe + ".exe")
        if os.path.isfile(cand):
            found = cand
    if not found:
        if os.path.isfile(exe):
            found = os.path.abspath(exe)
        else:
            raise FileNotFoundError(f"executable not found: {exe}")
    return found


# ---------------------------------------------------------------- Win32 绑定（仅 Windows 调用）
_LIBS = None


def _load():
    global _LIBS
    if _LIBS is not None:
        return _LIBS
    if os.name != "nt":
        raise OSError("Windows sandbox API is only available on Windows")
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    uenv = ctypes.WinDLL("userenv", use_last_error=True)

    k32.InitializeProcThreadAttributeList.argtypes = [
        LPVOID, DWORD, DWORD, ctypes.POINTER(SIZE_T)]
    k32.InitializeProcThreadAttributeList.restype = BOOL
    k32.UpdateProcThreadAttribute.argtypes = [
        LPVOID, DWORD, SIZE_T, LPVOID, SIZE_T, LPVOID, LPVOID]
    k32.UpdateProcThreadAttribute.restype = BOOL
    k32.DeleteProcThreadAttributeList.argtypes = [LPVOID]
    k32.DeleteProcThreadAttributeList.restype = None
    k32.CreateProcessW.argtypes = [
        LPCWSTR, LPWSTR, LPVOID, LPVOID, BOOL, DWORD, LPVOID, LPCWSTR, LPVOID, LPVOID]
    k32.CreateProcessW.restype = BOOL
    k32.CreateProcessAsUserW.argtypes = [
        HANDLE, LPCWSTR, LPWSTR, LPVOID, LPVOID, BOOL, DWORD, LPVOID, LPCWSTR,
        LPVOID, LPVOID]
    k32.CreateProcessAsUserW.restype = BOOL
    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = HANDLE
    k32.CloseHandle.argtypes = [HANDLE]
    k32.CloseHandle.restype = BOOL
    k32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
    k32.WaitForSingleObject.restype = DWORD
    k32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
    k32.GetExitCodeProcess.restype = BOOL
    k32.TerminateProcess.argtypes = [HANDLE, ctypes.c_uint]
    k32.TerminateProcess.restype = BOOL
    k32.ResumeThread.argtypes = [HANDLE]
    k32.ResumeThread.restype = DWORD
    k32.CreateJobObjectW.argtypes = [LPVOID, LPCWSTR]
    k32.CreateJobObjectW.restype = HANDLE
    k32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, LPVOID, DWORD]
    k32.SetInformationJobObject.restype = BOOL
    k32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    k32.AssignProcessToJobObject.restype = BOOL
    k32.TerminateJobObject.argtypes = [HANDLE, ctypes.c_uint]
    k32.TerminateJobObject.restype = BOOL
    k32.LocalFree.argtypes = [LPVOID]
    k32.LocalFree.restype = LPVOID
    k32.GetStdHandle.argtypes = [ctypes.c_int32]
    k32.GetStdHandle.restype = HANDLE
    k32.CreateFileW.argtypes = [LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE]
    k32.CreateFileW.restype = HANDLE
    k32.GetHandleInformation.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
    k32.GetHandleInformation.restype = BOOL
    k32.DuplicateHandle.argtypes = [
        HANDLE, HANDLE, HANDLE, ctypes.POINTER(HANDLE), DWORD, BOOL, DWORD]
    k32.DuplicateHandle.restype = BOOL

    adv.OpenProcessToken.argtypes = [HANDLE, DWORD, ctypes.POINTER(HANDLE)]
    adv.OpenProcessToken.restype = BOOL
    adv.GetTokenInformation.argtypes = [
        HANDLE, ctypes.c_int, LPVOID, DWORD, ctypes.POINTER(DWORD)]
    adv.GetTokenInformation.restype = BOOL
    adv.SetEntriesInAclW.argtypes = [
        DWORD, ctypes.POINTER(EXPLICIT_ACCESS_W), LPVOID, ctypes.POINTER(LPVOID)]
    adv.SetEntriesInAclW.restype = DWORD
    adv.CreateRestrictedToken.argtypes = [
        HANDLE, DWORD, DWORD, LPVOID, DWORD, LPVOID, DWORD, LPVOID,
        ctypes.POINTER(HANDLE)]
    adv.CreateRestrictedToken.restype = BOOL
    adv.SetTokenInformation.argtypes = [HANDLE, ctypes.c_int, LPVOID, DWORD]
    adv.SetTokenInformation.restype = BOOL
    adv.GetLengthSid.argtypes = [LPVOID]
    adv.GetLengthSid.restype = DWORD
    adv.FreeSid.argtypes = [LPVOID]
    adv.FreeSid.restype = LPVOID
    adv.ConvertStringSidToSidW.argtypes = [LPCWSTR, ctypes.POINTER(LPVOID)]
    adv.ConvertStringSidToSidW.restype = BOOL
    adv.ConvertSidToStringSidW.argtypes = [LPVOID, ctypes.POINTER(LPVOID)]
    adv.ConvertSidToStringSidW.restype = BOOL
    adv.IsTokenRestricted.argtypes = [HANDLE]
    adv.IsTokenRestricted.restype = BOOL

    uenv.CreateAppContainerProfile.argtypes = [
        LPCWSTR, LPCWSTR, LPCWSTR, LPVOID, DWORD, ctypes.POINTER(LPVOID)]
    uenv.CreateAppContainerProfile.restype = ctypes.c_long
    uenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
        LPCWSTR, ctypes.POINTER(LPVOID)]
    uenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long

    _LIBS = {"k32": k32, "adv": adv, "uenv": uenv}
    return _LIBS


def _local_free(libs, addr) -> None:
    if addr:
        libs["k32"].LocalFree(int(addr))


def _sid_from_string(s: str) -> int:
    libs = _load()
    psid = LPVOID()
    if not libs["adv"].ConvertStringSidToSidW(s, ctypes.byref(psid)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(psid.value)


def _sid_to_string(psid: int) -> str:
    libs = _load()
    out = LPVOID()
    if not libs["adv"].ConvertSidToStringSidW(int(psid), ctypes.byref(out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(out.value)
    finally:
        libs["k32"].LocalFree(out.value)


def current_token_restricted_info() -> dict:
    """诊断：当前进程令牌本身是否受限，以及其限制 SID 列表。

    如果调用者（如外层 agent 沙箱）已用受限令牌运行，CreateRestrictedToken 会
    把新的限制列表与父令牌求交集，导致子沙箱拿不到自己的合成 SID。
    """
    libs = _load()
    adv = libs["adv"]
    k32 = libs["k32"]
    htok = HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(htok)):
        return {"error": ctypes.get_last_error()}
    holders: list = []
    try:
        is_r = bool(adv.IsTokenRestricted(htok))
        sids: list[str] = []
        try:
            buf = _token_info_buf(adv, htok, 11, holders)   # TokenRestrictedSids
        except OSError:
            buf = None
        if buf is not None:
            count = ctypes.cast(buf, ctypes.POINTER(DWORD))[0]
            ptr_size = ctypes.sizeof(ctypes.c_void_p)
            arr = ctypes.cast(ctypes.addressof(buf) + ptr_size,
                              ctypes.POINTER(SID_AND_ATTRIBUTES))
            for i in range(int(count)):
                if arr[i].Sid:
                    try:
                        sids.append(_sid_to_string(int(arr[i].Sid)))
                    except Exception as e:
                        sids.append(f"<{type(e).__name__}>")
        return {"is_restricted": is_r, "restricted_sids": sids}
    finally:
        k32.CloseHandle(htok)


def ensure_profile(name: str) -> str:
    """创建（或复用）AppContainer Profile，返回 SID 字符串。"""
    libs = _load()
    uenv = libs["uenv"]
    psid = LPVOID()
    hr = uenv.CreateAppContainerProfile(
        name, name, "Local Harness exec sandbox", None, 0, ctypes.byref(psid))
    if hr != 0:
        code = hr & 0xFFFFFFFF
        if not psid.value:
            psid2 = LPVOID()
            hr2 = uenv.DeriveAppContainerSidFromAppContainerName(
                name, ctypes.byref(psid2))
            if hr2 != 0:
                raise OSError(f"CreateAppContainerProfile failed: HRESULT 0x{code:08X}")
            psid = psid2
    if not psid.value:
        raise OSError("CreateAppContainerProfile returned empty SID")
    try:
        return _sid_to_string(int(psid.value))
    finally:
        libs["adv"].FreeSid(int(psid.value))


def _token_info_buf(adv, htok, cls: int, holders: list) -> ctypes.Array | None:
    size = DWORD(0)
    adv.GetTokenInformation(htok, cls, None, 0, ctypes.byref(size))
    if not size.value:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if not adv.GetTokenInformation(htok, cls, buf, size.value, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    holders.append(buf)
    return buf


def _set_token_default_dacl(hres, htok, rsid: int, libs, holders: list,
                            logon_sid: int = 0) -> None:
    """把当前用户 SID 与合成限制 SID 的 GENERIC_ALL 并入受限令牌默认 DACL。

    子进程新建的内核对象（管道、事件、conhost 等）使用令牌默认 DACL：
      * pass-1 需要当前用户 SID —— 提权父进程默认 DACL 只有 Administrators/
        SYSTEM/登录 SID，缺用户 SID 会在早期初始化以 0xC0000142 死亡；
      * pass-2 需要合成限制 SID —— 否则受限令牌连自己新建的对象都打不开。
    只影响沙箱子进程创建的对象，不会扩大普通用户权限。
    """
    adv = libs["adv"]
    adv.SetEntriesInAclW.argtypes = [
        DWORD, ctypes.POINTER(EXPLICIT_ACCESS_W), LPVOID, ctypes.POINTER(LPVOID)]
    adv.SetEntriesInAclW.restype = DWORD
    ubuf = _token_info_buf(adv, htok, 1, holders)        # TokenUser
    dbuf = _token_info_buf(adv, htok, 6, holders)        # TokenDefaultDacl
    if ubuf is None or dbuf is None:
        return
    user_sid = int(ctypes.cast(ubuf, ctypes.POINTER(SID_AND_ATTRIBUTES))[0].Sid or 0)
    old_dacl = int(ctypes.cast(dbuf, ctypes.POINTER(LPVOID))[0] or 0)
    sids = [p for p in (user_sid, int(logon_sid or 0), int(rsid or 0)) if p]
    if not sids:
        return
    ea = (EXPLICIT_ACCESS_W * len(sids))()
    for i, sid_ptr in enumerate(sids):
        ea[i].grfAccessPermissions = 0x10000000      # GENERIC_ALL
        ea[i].grfAccessMode = 1                     # GRANT_ACCESS
        ea[i].grfInheritance = 0
        ea[i].Trustee.pMultipleTrustee = None
        ea[i].Trustee.MultipleTrusteeOperation = 0
        ea[i].Trustee.TrusteeForm = 0               # TRUSTEE_IS_SID
        ea[i].Trustee.TrusteeType = 0               # TRUSTEE_IS_UNKNOWN
        ea[i].Trustee.ptstrName = sid_ptr
    new_acl = LPVOID()
    old_arg = LPVOID(old_dacl) if old_dacl else None
    rc = adv.SetEntriesInAclW(len(sids), ea, old_arg, ctypes.byref(new_acl))
    if rc != 0:
        raise OSError(f"SetEntriesInAclW default DACL failed: winerror {rc}")
    try:
        tdl = TOKEN_DEFAULT_DACL()
        tdl.DefaultDacl = new_acl.value
        if not adv.SetTokenInformation(hres, 6, ctypes.byref(tdl), ctypes.sizeof(tdl)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if new_acl.value:
            libs["k32"].LocalFree(new_acl)


def _token_logon_sid(htok, libs, holders: list) -> int:
    """取出当前进程令牌里的登录 SID（受限令牌需要它访问窗口站/桌面并保活）。"""
    adv = libs["adv"]
    k32 = libs["k32"]
    size = DWORD(0)
    adv.GetTokenInformation(htok, 2, None, 0, ctypes.byref(size))  # TokenGroups
    if not size.value:
        return 0
    buf = ctypes.create_string_buffer(size.value)
    if not adv.GetTokenInformation(htok, 2, buf, size.value, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    holders.append(buf)
    count = ctypes.cast(buf, ctypes.POINTER(DWORD))[0]
    ptr_size = ctypes.sizeof(ctypes.c_void_p)
    arr = ctypes.cast(ctypes.addressof(buf) + ptr_size,
                      ctypes.POINTER(SID_AND_ATTRIBUTES))
    for i in range(int(count)):
        if (int(arr[i].Attributes) & SE_GROUP_LOGON_ID) == SE_GROUP_LOGON_ID:
            return int(arr[i].Sid or 0)
    return 0


def _make_restricted_token(sid_str: str, strategy: str = "full") -> int:
    """当前进程令牌的受限版本：删除特权 + 限制 SID 列表。

    默认降级策略 wr_denyuser 使用 WRITE_RESTRICTED：限制 SID 只参与写检查，
    子进程可正常加载系统目录中只授予 Users/Everyone 的 DLL，并通过合成工作区 SID
    获得 workspace / 专用临时目录 / 额外授权目录 / Python 运行时的写权限；读隔离
    由 sandbox.py 在运行期对受保护路径临时加当前用户 DENY(read) ACE 提供。
    同时禁用 INTERACTIVE 会话 SID 并保留登录 SID/Everyone/合成 SID 以兼容窗口站与
    控制台启动；不包含当前用户 / Administrators；不叠加 LUA_TOKEN。Capability SID
    （S-1-15-2-*）不能作为限制 SID（CreateRestrictedToken 返回 WinError 87）。
    legacy 策略（full*，默认不探测，仅 LOCAL_HARNESS_WIN_RESTRICTED_LEGACY_PROBE=1）
    不带 WRITE_RESTRICTED，读写都走 pass-2；标准用户下系统 DLL 缺少合成 SID 时
    会以 rc=5 启动失败，保留供诊断与旧配置。
    """
    if not sid_str:
        raise ValueError("missing restricted SID")
    libs = _load()
    k32 = libs["k32"]
    adv = libs["adv"]
    htok = HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_ALL_ACCESS,
                                ctypes.byref(htok)):
        raise ctypes.WinError(ctypes.get_last_error())
    hres = HANDLE()
    holders: list = []
    owned_sids: list[int] = []
    try:
        names = restricted_strategy_sids(strategy)
        logon = _token_logon_sid(htok, libs, holders)
        sid_ptrs: list[int] = []
        if "logon" in names and logon:
            sid_ptrs.append(logon)
        dis_ptrs: list[int] = []
        if strategy in _DISABLE_USER_STRATEGIES:
            # 不能 deny 主用户 SID（TokenUser）：那会让受限进程无法访问自身
            # profile/TEMP/AppData 并以 rc=5 启动失败。改 deny INTERACTIVE：
            # 进程仍可启动；受保护路径由启动器在子进程运行期加当前用户 DENY(read)
            # ACE 阻断（主程序与子进程共用用户 SID，只能运行期临时阻断）。
            inter_sid = _sid_from_string(INTERACTIVE_SID)
            owned_sids.append(inter_sid)
            dis_ptrs.append(inter_sid)
        sid_map = {
            "everyone": EVERYONE_SID,
            "users": USERS_SID,
            "interactive": INTERACTIVE_SID,
            "authusers": AUTHENTICATED_USERS_SID,
            "local": LOCAL_SID,
            "consolelogon": CONSOLE_LOGON_SID,
        }
        rsid = 0
        for nm in names:
            if nm == "rsid":
                rsid = _sid_from_string(sid_str)
                p = rsid
            elif nm in sid_map:
                p = _sid_from_string(sid_map[nm])
            else:
                continue
            owned_sids.append(p)
            sid_ptrs.append(p)
        arr = (SID_AND_ATTRIBUTES * len(sid_ptrs))()
        for i, p in enumerate(sid_ptrs):
            arr[i].Sid = p
            arr[i].Attributes = 0
        dis_arr = (SID_AND_ATTRIBUTES * len(dis_ptrs))()
        for i, p in enumerate(dis_ptrs):
            dis_arr[i].Sid = p
            dis_arr[i].Attributes = 0
        flags = DISABLE_MAX_PRIVILEGE | SANDBOX_INERT
        if strategy in _WRITE_RESTRICTED_STRATEGIES:
            flags |= WRITE_RESTRICTED
        if not adv.CreateRestrictedToken(
                htok, flags, len(dis_ptrs), dis_arr if dis_ptrs else None,
                0, None, len(sid_ptrs), arr, ctypes.byref(hres)):
            err = ctypes.get_last_error()
            raise OSError(f"CreateRestrictedToken failed (flags=0x{flags:X}, "
                          f"sid={sid_str}): {ctypes.FormatError(err)} ({err})")
        _set_token_default_dacl(hres, htok, rsid, libs, holders,
                                logon_sid=logon)
        return int(hres.value)
    except Exception:
        if hres.value:
            k32.CloseHandle(hres)
        raise
    finally:
        for s in owned_sids:
            if s:
                _local_free(libs, s)
        k32.CloseHandle(htok)


_ACL_API = None


def _acl_api():
    """GetNamedSecurityInfo/SetNamedSecurityInfo 等 ACL API（用于运行期临时 DENY）。"""
    global _ACL_API
    if _ACL_API is not None:
        return _ACL_API
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.OpenProcessToken.argtypes = [HANDLE, DWORD, ctypes.POINTER(HANDLE)]
    adv.OpenProcessToken.restype = BOOL
    adv.GetTokenInformation.argtypes = [HANDLE, ctypes.c_int, LPVOID, DWORD,
                                        ctypes.POINTER(DWORD)]
    adv.GetTokenInformation.restype = BOOL
    adv.GetNamedSecurityInfoW.argtypes = [
        LPCWSTR, DWORD, DWORD, ctypes.POINTER(LPVOID), ctypes.POINTER(LPVOID),
        ctypes.POINTER(LPVOID), ctypes.POINTER(LPVOID), ctypes.POINTER(LPVOID)]
    adv.GetNamedSecurityInfoW.restype = DWORD
    adv.SetNamedSecurityInfoW.argtypes = [
        LPWSTR, DWORD, DWORD, LPVOID, LPVOID, LPVOID, LPVOID]
    adv.SetNamedSecurityInfoW.restype = DWORD
    adv.GetSecurityDescriptorControl.argtypes = [
        LPVOID, ctypes.POINTER(WORD), ctypes.POINTER(DWORD)]
    adv.GetSecurityDescriptorControl.restype = BOOL
    adv.GetAce.argtypes = [LPVOID, DWORD, ctypes.POINTER(LPVOID)]
    adv.GetAce.restype = BOOL
    adv.GetLengthSid.argtypes = [LPVOID]
    adv.GetLengthSid.restype = DWORD
    adv.InitializeAcl.argtypes = [LPVOID, DWORD, DWORD]
    adv.InitializeAcl.restype = BOOL
    adv.AddAce.argtypes = [LPVOID, DWORD, DWORD, LPVOID, DWORD]
    adv.AddAce.restype = BOOL
    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = HANDLE
    k32.CloseHandle.argtypes = [HANDLE]
    k32.CloseHandle.restype = BOOL
    k32.LocalFree.argtypes = [LPVOID]
    k32.LocalFree.restype = LPVOID
    _ACL_API = (adv, k32)
    return _ACL_API


def _acl_current_user_sid(adv, k32) -> bytes:
    htok = HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(htok)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = DWORD(0)
        adv.GetTokenInformation(htok, 1, None, 0, ctypes.byref(size))
        if not size.value:
            raise OSError("empty TokenUser size")
        buf = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(htok, 1, buf, size.value, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid_ptr = int(ctypes.cast(buf, ctypes.POINTER(SID_AND_ATTRIBUTES))[0].Sid or 0)
        if not sid_ptr:
            raise OSError("TokenUser SID missing")
        return ctypes.string_at(sid_ptr, int(adv.GetLengthSid(LPVOID(sid_ptr))))
    finally:
        k32.CloseHandle(htok)


def _acl_read_entries(path: str) -> tuple[bool, list[bytes]]:
    adv, k32 = _acl_api()
    p_dacl = LPVOID()
    p_sd = LPVOID()
    rc = adv.GetNamedSecurityInfoW(
        path, 1, 4, None, None, ctypes.byref(p_dacl), None, ctypes.byref(p_sd))
    if rc != 0:
        raise OSError(f"GetNamedSecurityInfoW({path}) winerror {rc}")
    try:
        ctrl = WORD(0)
        rev = DWORD(0)
        protected = False
        if adv.GetSecurityDescriptorControl(p_sd, ctypes.byref(ctrl), ctypes.byref(rev)):
            protected = bool(ctrl.value & 0x1000)   # SE_DACL_PROTECTED
        hdr = ACL_HEADER.from_address(p_dacl.value)
        aces: list[bytes] = []
        for idx in range(int(hdr.AceCount)):
            pa = LPVOID()
            if not adv.GetAce(p_dacl, idx, ctypes.byref(pa)) or not pa.value:
                raise OSError(f"GetAce failed for {path}[{idx}]")
            hb = (ctypes.c_ubyte * 4).from_address(pa.value)
            ace_size = int(hb[2]) | (int(hb[3]) << 8)
            if ace_size < 4:
                raise OSError(f"invalid ACE size in {path}[{idx}]")
            aces.append(ctypes.string_at(pa.value, ace_size))
        return protected, aces
    finally:
        if p_sd.value:
            k32.LocalFree(p_sd)


def _acl_write_entries(path: str, protected: bool, aces: list[bytes]) -> None:
    adv, _k32 = _acl_api()
    total = 8 + sum(len(a) for a in aces)
    buf = ctypes.create_string_buffer(max(total, 8))
    addr = ctypes.c_void_p(ctypes.addressof(buf))
    if not adv.InitializeAcl(addr, total, 2):
        raise ctypes.WinError(ctypes.get_last_error())
    for raw in aces:
        rb = ctypes.create_string_buffer(raw, len(raw))
        if not adv.AddAce(addr, 2, 0xFFFFFFFF, ctypes.c_void_p(ctypes.addressof(rb)), len(raw)):
            raise ctypes.WinError(ctypes.get_last_error())
    info = 4 | (0x80000000 if protected else 0)
    rc = adv.SetNamedSecurityInfoW(path, 1, info, None, None, addr, None)
    if rc != 0:
        raise OSError(f"SetNamedSecurityInfoW({path}) winerror {rc}")


def _restore_acl_records(records: list[dict]) -> None:
    for rec in reversed(records):
        try:
            _acl_write_entries(rec["path"], bool(rec.get("protected")),
                               [base64.b64decode(x) for x in rec.get("aces", [])])
        except Exception as e:
            sys.stderr.write(f"[sandbox_win] restore ACL failed for {rec.get('path')}: "
                             f"{type(e).__name__}: {e}\n")


def restore_transient_deny_state(state_path: str) -> bool:
    """父进程清理：启动器被强杀时从状态文件恢复临时 DENY 修改的 DACL。"""
    if not state_path or not os.path.isfile(state_path):
        return False
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        records = data.get("records") if isinstance(data, dict) else None
        if isinstance(records, list):
            _restore_acl_records(records)
        return True
    except Exception as e:
        sys.stderr.write(f"[sandbox_win] restore transient state failed: "
                         f"{type(e).__name__}: {e}\n")
        return False
    finally:
        try:
            os.unlink(state_path)
        except OSError as e:
            sys.stderr.write(f"[sandbox_win] unlink transient state failed: {e}\n")


def _transient_deny_read(paths: list[str] | None, state_path: str = ""):
    """在受限子进程运行期间给受保护路径临时加当前用户 DENY(read) ACE。

    返回恢复闭包。主用户 SID 必须保留在令牌里以维持启动；运行期 DENY 只挡住
    同一用户 SID 的读取（主程序已加载启动器；GUI 在子进程运行期间也不能读这些
    路径，退出后立即恢复）。状态文件供父进程在启动器超时/被强杀时兜底恢复。
    """
    if not paths:
        return lambda: None
    try:
        adv, k32 = _acl_api()
    except Exception as e:
        raise RuntimeError(f"transient read deny unavailable "
                           f"(ACL API failed): {type(e).__name__}: {e}") from e
    try:
        user_sid = _acl_current_user_sid(adv, k32)
    except Exception as e:
        # fail-closed：拿不到当前用户 SID 就无法施加运行期读隔离，
        # 不能继续以 restricted 名义启动一个可读受保护路径的子进程。
        raise RuntimeError(f"transient read deny unavailable "
                           f"(current user SID failed): {type(e).__name__}: {e}") from e
    records: list[dict] = []
    for raw_path in paths:
        path = str(raw_path)
        if not path or not os.path.exists(path):
            continue
        try:
            protected, aces = _acl_read_entries(path)
        except Exception as e:
            raise RuntimeError(f"transient read deny failed reading ACL for "
                               f"{path}: {type(e).__name__}: {e}") from e
        already = False
        for raw in aces:
            if len(raw) >= 8 and raw[0] == 1 and raw[8:] == user_sid:
                if (int.from_bytes(raw[4:8], "little") & 0x89) == 0x89:
                    already = True
                    break
        records.append({"path": path, "protected": protected, "aces": aces,
                        "apply": not already})
    if not records:
        return lambda: None
    state_records = [{"path": r["path"], "protected": r["protected"],
                      "aces": [base64.b64encode(a).decode() for a in r["aces"]]}
                     for r in records]
    if state_path:
        try:
            tmp = state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"records": state_records}, f)
            os.replace(tmp, state_path)
        except Exception as e:
            raise RuntimeError(f"transient read deny failed writing state "
                               f"{state_path}: {type(e).__name__}: {e}") from e
    applied_records: list[dict] = []
    try:
        for rec in records:
            if not rec["apply"]:
                continue
            flags = 3 if os.path.isdir(rec["path"]) else 0     # 目录 OI|CI 继承到子项
            deny = bytearray(8 + len(user_sid))
            deny[0] = 1                                       # ACCESS_DENIED_ACE_TYPE
            deny[1] = flags
            deny[2:4] = len(deny).to_bytes(2, "little")
            # 只拒绝读数据/列目录/读扩展属性/读属性 (0x89)，不拒绝 READ_CONTROL/SYNCHRONIZE：
            # 仍能挡住 GENERIC_READ 打开（Python open/read、dir/list），同时保证
            # 退出后 SetNamedSecurityInfoW 恢复原 DACL 可用。
            deny[4:8] = (0x89).to_bytes(4, "little")
            deny[8:] = user_sid
            try:
                _acl_write_entries(rec["path"], rec["protected"],
                                   [bytes(deny)] + rec["aces"])
            except Exception as e:
                raise RuntimeError(f"transient read deny failed for "
                                   f"{rec['path']}: {type(e).__name__}: {e}") from e
            applied_records.append(rec)
    except BaseException:
        # 部分 ACE 已写入时先自恢复；状态文件保留给父进程清理兜底再恢复一次。
        if applied_records:
            _restore_acl_records([
                {"path": r["path"], "protected": r["protected"],
                 "aces": [base64.b64encode(a).decode() for a in r["aces"]]}
                for r in applied_records])
        raise
    restored = {"done": False}

    def _restore() -> None:
        if restored["done"]:
            return
        restored["done"] = True
        _restore_acl_records(state_records)
        if state_path:
            try:
                os.unlink(state_path)
            except OSError as e:
                sys.stderr.write(f"[sandbox_win] unlink transient state failed: {e}\n")

    return _restore


HANDLE_FLAG_INHERIT = 0x00000001
DUPLICATE_SAME_ACCESS = 0x00000002


def _inherit_copy(libs, h: int) -> int:
    """确保标准句柄可被继承：已是可继承句柄原样返回，否则复制一个可继承副本。"""
    k32 = libs["k32"]
    flags = DWORD(0)
    if k32.GetHandleInformation(h, ctypes.byref(flags)) and (flags.value & HANDLE_FLAG_INHERIT):
        return h
    cur = k32.GetCurrentProcess()
    dup = HANDLE()
    if not k32.DuplicateHandle(cur, h, cur, ctypes.byref(dup), 0, True,
                               DUPLICATE_SAME_ACCESS):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(dup.value)


def _std_handles(libs) -> tuple[list[int], list[int]]:
    k32 = libs["k32"]
    invalid = ctypes.c_void_p(-1).value
    handles: list[int] = []
    own: list[int] = []
    for idx, std in ((0, STD_INPUT_HANDLE), (1, STD_OUTPUT_HANDLE), (2, STD_ERROR_HANDLE)):
        # 标准输入也必须继承真实句柄：MCP/DSH 通过 stdin 管道通信，
        # 固定给 NUL 会让子进程立刻读到 EOF 并退出。
        h = k32.GetStdHandle(std)
        if not h or h == invalid:
            sa = SECURITY_ATTRIBUTES()
            sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = None
            sa.bInheritHandle = True
            h = k32.CreateFileW("NUL", GENERIC_READ if idx == 0 else GENERIC_WRITE,
                                FILE_SHARE_READ | FILE_SHARE_WRITE,
                                ctypes.addressof(sa), OPEN_EXISTING, 0, None)
            if not h or h == invalid:
                raise ctypes.WinError(ctypes.get_last_error())
            own.append(int(h))
        else:
            h2 = _inherit_copy(libs, int(h))
            if h2 != int(h):
                own.append(h2)
            h = h2
        handles.append(int(h))
    return handles, own


def _create_job(libs):
    k32 = libs["k32"]
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(
            job, JobObjectExtendedLimitInformation,
            ctypes.addressof(info), ctypes.sizeof(info)):
        k32.CloseHandle(job)
        return None
    return job


def _unique_handles(handles: list[int]) -> list[int]:
    """PROC_THREAD_ATTRIBUTE_HANDLE_LIST 不允许重复句柄，否则 CreateProcess 报 87。"""
    out: list[int] = []
    seen: set[int] = set()
    for h in handles or []:
        ih = int(h)
        if ih in seen:
            continue
        seen.add(ih)
        out.append(ih)
    return out


def _attr_list(libs, handles: list[int], sec_caps=None):
    k32 = libs["k32"]
    count = 2 if sec_caps is not None else 1
    size = SIZE_T(0)
    k32.InitializeProcThreadAttributeList(None, count, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(size.value)
    addr = ctypes.addressof(buf)
    if not k32.InitializeProcThreadAttributeList(addr, count, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    harr = None
    try:
        uniq = _unique_handles(handles)
        harr = (HANDLE * len(uniq))(*uniq)
        if not k32.UpdateProcThreadAttribute(
                addr, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                ctypes.addressof(harr), ctypes.sizeof(harr), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        if sec_caps is not None:
            if not k32.UpdateProcThreadAttribute(
                    addr, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                    ctypes.addressof(sec_caps), ctypes.sizeof(sec_caps), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
    except Exception:
        k32.DeleteProcThreadAttributeList(addr)
        raise
    return buf, harr


def _spawn_and_wait(argv: list[str], cwd: str, env: dict[str, str], *,
                    token: int | None = None, sid_str: str | None = None,
                    window_mode: str = "hidden",
                    read_deny_paths: list[str] | None = None,
                    deny_state_path: str = "") -> int:
    """在沙箱内创建进程、等待退出并返回退出码。token 由本函数负责关闭。"""
    if not argv:
        raise ValueError("empty argv")
    libs = _load()
    k32 = libs["k32"]
    handles: list[int] = []
    own: list[int] = []
    job = None
    attr_buf = None
    pi = PROCESS_INFORMATION()
    app_sid = 0
    cap_sids: list[int] = []
    caps_arr = None
    sec_caps = None
    created = False
    restore_acl = None
    try:
        handles, own = _std_handles(libs)
        job = _create_job(libs)
        if token is None:
            if not sid_str:
                raise ValueError("missing AppContainer SID")
            app_sid = _sid_from_string(sid_str)
            cap_sids = [_sid_from_string(INTERNET_CLIENT_SID),
                        _sid_from_string(PRIVATE_NETWORK_SID)]
            caps_arr = (SID_AND_ATTRIBUTES * len(cap_sids))()
            for i, cs in enumerate(cap_sids):
                caps_arr[i].Sid = cs
                caps_arr[i].Attributes = SE_GROUP_ENABLED
            sec_caps = SECURITY_CAPABILITIES()
            sec_caps.AppContainerSid = app_sid
            sec_caps.Capabilities = ctypes.addressof(caps_arr)
            sec_caps.CapabilityCount = len(cap_sids)
            sec_caps.Reserved = 0
        attr_buf, _harr = _attr_list(libs, handles, sec_caps)
        exe = resolve_executable(argv, env)
        cmd = command_line([exe] + [str(a) for a in argv[1:]])
        cmd_buf = ctypes.create_unicode_buffer(cmd)
        env_buf = ctypes.create_unicode_buffer(build_env_block(env))
        if not os.path.isdir(cwd):
            raise OSError(f"working directory missing: {cwd}")
        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
        si.StartupInfo.wShowWindow = SW_HIDE
        si.StartupInfo.hStdInput = handles[0]
        si.StartupInfo.hStdOutput = handles[1]
        si.StartupInfo.hStdError = handles[2]
        si.lpAttributeList = ctypes.addressof(attr_buf)
        # 受限令牌子进程默认继承/自建隐藏控制台（STARTF_USESHOWWINDOW+SW_HIDE），
        # 某些环境下需要无窗口/分离模式才能启动（由策略探测选择）；AppContainer
        # 始终用 CREATE_NO_WINDOW。
        flags = (CREATE_UNICODE_ENVIRONMENT
                 | EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED)
        if token is None or window_mode == "nowindow":
            flags |= CREATE_NO_WINDOW
        elif window_mode == "detached":
            flags |= DETACHED_PROCESS
        cmd_ptr = ctypes.cast(cmd_buf, LPWSTR)
        env_addr = ctypes.addressof(env_buf)
        if token is None:
            ok = k32.CreateProcessW(
                exe, cmd_ptr, None, None, True, flags, env_addr, cwd,
                ctypes.addressof(si), ctypes.addressof(pi))
        else:
            ok = k32.CreateProcessAsUserW(
                token, exe, cmd_ptr, None, None, True, flags, env_addr, cwd,
                ctypes.addressof(si), ctypes.addressof(pi))
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(f"CreateProcess failed: {ctypes.FormatError(err)} "
                          f"(winerror {err})")
        if job:
            if not k32.AssignProcessToJobObject(job, pi.hProcess):
                k32.CloseHandle(job)
                job = None
        # 子进程已创建（挂起态）：仅 WRITE_RESTRICTED 回退策略需要运行期 DENY 读
        if read_deny_paths and token is not None:
            restore_acl = _transient_deny_read(read_deny_paths, deny_state_path)
        if k32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
            err = ctypes.get_last_error()
            k32.TerminateProcess(pi.hProcess, 1)
            raise OSError(f"ResumeThread failed: {ctypes.FormatError(err)} "
                          f"(winerror {err})")
        created = True
    finally:
        if attr_buf is not None:
            k32.DeleteProcThreadAttributeList(ctypes.addressof(attr_buf))
        for h in own:
            if h:
                k32.CloseHandle(h)
        if token is not None:
            k32.CloseHandle(token)
        if pi.hThread:
            k32.CloseHandle(pi.hThread)
        if app_sid:
            _local_free(libs, app_sid)
        for cs in cap_sids:
            _local_free(libs, cs)
        if not created:
            if restore_acl is not None:
                restore_acl()
                restore_acl = None
            if job:
                k32.CloseHandle(job)
                job = None
            if pi.hProcess:
                # 挂起态进程若在恢复前启动失败，job 可能未关联成功；显式终止避免遗留。
                if not k32.TerminateProcess(pi.hProcess, 1):
                    err = ctypes.get_last_error()
                    sys.stderr.write(f"[sandbox_win] terminate suspended helper failed: "
                                     f"{ctypes.FormatError(err)} ({err})\n")
                k32.CloseHandle(pi.hProcess)
                pi.hProcess = None
    try:
        k32.WaitForSingleObject(pi.hProcess, INFINITE)
        code = DWORD(0)
        if not k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(code.value)
    finally:
        if job:
            # KILL_ON_JOB_CLOSE：主进程结束后回收仍在容器里运行的遗留子进程
            k32.CloseHandle(job)
            job = None
        # 回收遗留子进程后再恢复受保护路径 DACL
        if restore_acl is not None:
            restore_acl()
            restore_acl = None
        if pi.hProcess:
            k32.CloseHandle(pi.hProcess)


def _opt(args: list[str], name: str, default: str = "") -> str:
    for i in range(len(args) - 1):
        if args[i] == name:
            return args[i + 1]
    return default


def _probe(provider: str, profile: str = "", workspace: str = "",
           restricted_sid: str = "", strategy: str = "",
           python_exe: str = "", temp_dir: str = "") -> int:
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    sysdir = os.path.join(sysroot, "System32")
    cmd = os.path.join(sysdir, "cmd.exe")
    if not os.path.isfile(cmd):
        raise OSError(f"cmd.exe not found at {cmd}")
    work = workspace if workspace and os.path.isdir(workspace) else sysdir
    cwd = work
    env = dict(os.environ)
    if temp_dir and os.path.isdir(temp_dir):
        # 与真实执行路径（merge_launch_env 的 TEMP/TMP）保持一致，避免把「原始
        # %TEMP% 未授权」误判成沙箱启动失败。
        env["TEMP"] = env["TMP"] = temp_dir
    if python_exe:
        if not os.path.isfile(python_exe):
            raise OSError(f"probe python not found: {python_exe}")
        # 探测标准与实际命令一致：Python 能在沙箱内启动、读取自身运行时并在工作区
        # 读写一个探针文件（比只跑 cmd /c exit 0 更能发现运行时 ACL/遍历问题）。
        code = ("import pathlib,sys; p=pathlib.Path(sys.argv[1])/'lh_probe.tmp'; "
                "p.write_text('ok',encoding='utf-8'); "
                "assert p.read_text(encoding='utf-8')=='ok'; p.unlink()")
        argv = [python_exe, "-c", code, work]
    else:
        argv = [cmd, "/c", "exit", "0"]
    if provider == "appcontainer":
        if not profile:
            raise ValueError("--profile is required for the appcontainer probe")
        sid = ensure_profile(profile)
        rc = _spawn_and_wait(argv, cwd, env, sid_str=sid)
    elif provider == "restricted":
        if not restricted_sid:
            raise ValueError("--sid is required for the restricted probe")
        strat = strategy or restricted_strategy_names()[0]
        token = _make_restricted_token(restricted_sid, strat)
        rc = _spawn_and_wait(argv, cwd, env, token=token,
                             window_mode=restricted_strategy_window_mode(strat))
    else:
        raise ValueError(f"unknown provider: {provider}")
    if rc != 0:
        sys.stderr.write(f"probe command exited with code {rc}\n")
        # 透传探针子进程的真实退出码，使调用方（sandbox._win_probe）能识别
        # rc=5 / ERROR_ACCESS_DENIED 等具体失败原因。
        return rc if rc > 0 else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args:
            sys.stderr.write("usage: sandbox_win.py --config <json> | --probe <provider> ...\n")
            return 2
        if args[0] == "--probe":
            provider = args[1] if len(args) > 1 else "appcontainer"
            return _probe(provider, _opt(args, "--profile", ""),
                          _opt(args, "--workspace", ""),
                          _opt(args, "--sid", ""),
                          _opt(args, "--strategy", ""),
                          _opt(args, "--python", ""),
                          _opt(args, "--temp", ""))
        if args[0] == "--config" and len(args) >= 2:
            path = args[1]
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            try:
                os.unlink(path)
            except OSError:
                pass
            provider = str(cfg.get("provider") or "")
            cmd_argv = [str(a) for a in (cfg.get("argv") or [])]
            cwd = str(cfg.get("cwd") or os.getcwd())
            env = merge_launch_env(os.environ, cfg.get("extra_env") or {})
            if provider == "appcontainer":
                sid = str(cfg.get("sid") or "")
                if not sid:
                    raise ValueError("missing sid")
                return _spawn_and_wait(cmd_argv, cwd, env, sid_str=sid)
            if provider == "restricted":
                sid = str(cfg.get("restricted_sid") or "")
                if not sid:
                    raise ValueError("missing restricted_sid")
                strat = str(cfg.get("restricted_strategy")
                            or restricted_strategy_names()[0])
                token = _make_restricted_token(sid, strat)
                deny_paths = None
                if strat in _WRITE_RESTRICTED_STRATEGIES:
                    raw_paths = cfg.get("read_deny_paths") or []
                    if isinstance(raw_paths, list):
                        deny_paths = [str(p) for p in raw_paths if p]
                return _spawn_and_wait(
                    cmd_argv, cwd, env, token=token,
                    window_mode=restricted_strategy_window_mode(strat),
                    read_deny_paths=deny_paths,
                    deny_state_path=path + ".acl")
            raise ValueError(f"unknown sandbox provider: {provider}")
        sys.stderr.write("usage: sandbox_win.py --config <json> | --probe <provider> ...\n")
        return 2
    except Exception as e:
        msg = f"[sandbox_win] {type(e).__name__}: {e}\n"
        try:
            sys.stderr.write(msg)
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        return 125


if __name__ == "__main__":
    sys.exit(main())
