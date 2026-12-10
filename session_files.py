"""session_files.py — 每个会话的专属文件夹（约定式，非权限隔离）

布局：
    workspace/sessions/<sid>/             该会话的家目录
        workspace/                        agent 自由读写区
        uploads/                          上传文件默认落点

设计要点：
  * **只做约定，不做隔离**：这些目录都在 workspace/ 下，默认权限本来就可读写；
    agent 想看别的会话目录直接给路径即可，不做任何拦截。
  * sid 严格白名单（[A-Za-z0-9_-]），杜绝 ../ 穿越与符号链接命名把戏。
  * 首次访问自动创建（兼容已有老会话：切换过去时补建），不迁移旧文件。
"""
from __future__ import annotations

import re
from pathlib import Path

_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def valid_sid(sid: str | None) -> bool:
    return bool(sid and _SID_RE.match(sid))


def rel(sid: str | None) -> str | None:
    """会话家目录相对 ws 的路径（给 agent 看的）。"""
    return f"workspace/sessions/{sid}" if valid_sid(sid) else None


def uploads_rel(sid: str | None) -> str:
    """该会话 uploads 相对 ws/workspace 的路径（file_bridge.upload_files 的 subdir）。"""
    return f"sessions/{sid}/uploads" if valid_sid(sid) else "uploads"


def dir_for(ws: Path, sid: str | None) -> Path | None:
    """会话家目录绝对路径。sid 非法返回 None（绝不拼出穿越路径）。"""
    if not valid_sid(sid):
        return None
    return (Path(ws).resolve() / "workspace" / "sessions" / sid)


def ensure(ws: Path, sid: str | None) -> Path | None:
    """确保会话家目录存在（含 workspace/ 与 uploads/），返回路径。"""
    d = dir_for(ws, sid)
    if d is None:
        return None
    try:
        (d / "workspace").mkdir(parents=True, exist_ok=True)
        (d / "uploads").mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return d
