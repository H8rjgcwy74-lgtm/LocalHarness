"""
file_bridge.py — GUI 与 workspace 之间的文件桥（上传 / 另存为 / 图片识别）

安全边界：
  * 上传：外部文件复制进 workspace/uploads/（agent 的自由读写区），不触碰保护目录
  * 另存为：只允许从 workspace/ 内复制出来，目标由用户在系统对话框里选
  * 所有操作写审计事件（只记文件名 / 大小 / 目标，不记正文）
"""

from __future__ import annotations
import error_log

import re
import shutil
import mimetypes
from pathlib import Path
from typing import Any

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".avi", ".webm", ".mkv", ".m4v"}
AUDIO_EXT = {".mp3", ".wav", ".flac", ".ogg", ".opus", ".aac", ".m4a"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT | AUDIO_EXT
_MEDIA_SUFFIXES = ("png|jpe?g|gif|webp|bmp|tiff|mp4|mov|avi|webm|mkv|m4v|"
                   "mp3|wav|flac|ogg|opus|aac|m4a")
# 匹配消息里出现的图片/视频/音频路径（相对或绝对），支持空格用 <...> 包裹
_IMG_RE = re.compile(
    r"(?:<([^>]+?\.(?:" + _MEDIA_SUFFIXES + r"))>|"
    r"([^\s，,；;）)]+?\.(?:" + _MEDIA_SUFFIXES + r")))", re.I)


def _log(audit: Any, event: str, data: dict):
    if audit is not None:
        try:
            audit.log(event, actor="user", data=data)
        except Exception as e:
            error_log.swallow("file_bridge._log", e)


def _safe_name(name: str) -> str:
    n = Path(str(name or "")).name
    n = re.sub(r"[^\w.\-]+", "_", n).strip("._") or "file"
    return n[:120]


def upload_files(ws: Path, sources: list[str], audit: Any = None,
                 subdir: str = "uploads") -> list[dict]:
    """把外部文件复制进 workspace/<subdir>/，返回可引用的相对路径列表。"""
    ws = Path(ws).resolve()
    dest_dir = (ws / "workspace" / subdir).resolve()
    if ws not in dest_dir.parents:
        raise ValueError("upload destination outside workspace")
    dest_dir.mkdir(parents=True, exist_ok=True)
    uploaded: list[dict] = []
    for src in sources:
        p = Path(src)
        if not p.is_file():
            continue
        name = _safe_name(p.name)
        dst = dest_dir / name
        if dst.exists():
            stem, suf = dst.stem, dst.suffix
            i = 2
            while (dest_dir / f"{stem}_{i}{suf}").exists():
                i += 1
            dst = dest_dir / f"{stem}_{i}{suf}"
        shutil.copy2(p, dst)
        rel = str(dst.relative_to(ws))
        info = {
            "name": dst.name,
            "path": rel,
            "bytes": dst.stat().st_size,
            "mime": mimetypes.guess_type(dst.name)[0] or "application/octet-stream",
            "is_image": dst.suffix.lower() in IMAGE_EXT,
            "is_video": dst.suffix.lower() in VIDEO_EXT,
            "is_audio": dst.suffix.lower() in AUDIO_EXT,
        }
        uploaded.append(info)
        _log(audit, "file.upload", {"name": info["name"],
                                    "path": rel, "bytes": info["bytes"]})
    return uploaded


def save_artifact(ws: Path, rel_path: str, dest: str, audit: Any = None) -> dict:
    """把 workspace/ 里的产物另存到用户指定的本机路径。"""
    ws = Path(ws).resolve()
    src = (ws / rel_path).resolve()
    if ws not in src.parents and src != ws:
        return {"ok": False, "error": "source outside workspace"}
    if not src.is_file():
        return {"ok": False, "error": "产物文件不存在"}
    target = Path(dest).expanduser()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    _log(audit, "file.save_as", {"name": src.name, "path": str(src.relative_to(ws)),
                                 "bytes": src.stat().st_size, "dest": str(target)[:200]})
    return {"ok": True, "path": str(target), "bytes": src.stat().st_size}


def list_artifacts(ws: Path, limit: int = 300) -> list[dict]:
    """列出 workspace/ 下可另存的产物（按修改时间倒序）。"""
    root = Path(ws).resolve() / "workspace"
    if not root.exists():
        return []
    items = []
    for p in root.rglob("*"):
        if p.is_file():
            try:
                st = p.stat()
            except Exception:
                continue
            items.append({
                "name": p.name,
                "path": str(p.relative_to(Path(ws).resolve())),
                "bytes": st.st_size,
                "mtime": st.st_mtime,
                "is_image": p.suffix.lower() in IMAGE_EXT,
                "is_video": p.suffix.lower() in VIDEO_EXT,
                "is_audio": p.suffix.lower() in AUDIO_EXT,
            })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:limit]


def snapshot_media(ws: Path) -> dict[str, tuple[int, int]]:
    """给 workspace/ 下所有图片/视频拍快照：相对路径 -> (mtime_ns, size)。"""
    root = Path(ws).resolve() / "workspace"
    out: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return out
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in MEDIA_EXT:
            try:
                st = p.stat()
                out[str(p.relative_to(Path(ws).resolve()))] = (st.st_mtime_ns, st.st_size)
            except Exception:
                continue
    return out


def new_media_since(ws: Path, before: dict[str, tuple[int, int]],
                    limit: int = 12) -> list[str]:
    """找出调用后新增或改动的媒体，返回相对路径（按时间倒序）。"""
    after = snapshot_media(ws)
    changed = [p for p, sig in after.items() if before.get(p) != sig]
    # 用 mtime 倒序，最近生成的优先
    changed.sort(key=lambda p: after[p][0], reverse=True)
    return changed[:limit]


def find_media_paths(ws: Path, text: str) -> list[Path]:
    """从消息正文里找出图片/视频路径（相对 workspace 或绝对路径）。"""
    ws = Path(ws).resolve()
    found: list[Path] = []
    for m in _IMG_RE.finditer(text or ""):
        raw = (m.group(1) or m.group(2) or "").strip()
        if not raw:
            continue
        candidates = [Path(raw), ws / raw]
        for c in candidates:
            try:
                cp = c.resolve()
            except Exception:
                continue
            if cp.is_file() and cp.suffix.lower() in MEDIA_EXT and cp not in found:
                found.append(cp)
                break
    return found


# 兼容旧调用名
find_image_paths = find_media_paths
