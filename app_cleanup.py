"""app_cleanup.py — 应用垃圾扫描与清理（构建产物 / 旧版应用 / 可重建缓存）。

严格只清理「本程序自己生成、删了不会丢用户数据」的东西：
  * 源码目录下的 build/、dist/build-*、旧 dist/*.app、.pyi_cache、__pycache__
  * 用户级 PyInstaller 缓存
  * 系统临时目录里超过 24 小时的 lh_* / harness_iconset_* 目录
  * 更新器遗留的暂存/下载/旧备份/旧运行目录
  * ~/Applications 里安装脚本留下的 backup 应用、以及当前 .app 同级的旧备份

绝不碰：源码文件、.venv、.git、.env、data/（会话/审计/记忆/上传）、当前运行的应用、
dist 里最新的 Local Harness.app，以及任何用户没被扫描确认的路径。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import app_meta


@dataclass
class JunkItem:
    key: str
    paths: list[Path] = field(default_factory=list)
    bytes: int = 0
    entries: int = 0


@dataclass
class CleanResult:
    bytes_freed: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def _frozen_app_path() -> Path | None:
    p = Path(sys.executable).resolve()
    for parent in (p, *p.parents):
        if parent.suffix.lower() == ".app":
            return parent
    return None


def _read_build_info() -> dict:
    if not is_frozen():
        return {}
    try:
        p = Path(getattr(sys, "_MEIPASS")) / "build_info.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def default_source_root() -> Path | None:
    """正在运行的源码目录（打包版从其 build_info.json 的 source_root 取得）。"""
    if not is_frozen():
        return Path(__file__).resolve().parent
    raw = str(_read_build_info().get("source_root") or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    try:
        p = p.resolve()
        if (p / "harness_gui.py").is_file() and (p / "build_app.py").is_file():
            return p
    except OSError:
        return None
    return None


def default_user_dir() -> Path:
    override = os.environ.get("LOCAL_HARNESS_HOME")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / app_meta.APP_NAME
    elif sys.platform == "win32":
        base = (Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
                / app_meta.APP_NAME)
    else:
        base = Path.home() / ".local" / "share" / "LocalHarness"
    return base


def default_pyinstaller_cache() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "pyinstaller"
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or
                    (Path.home() / "AppData" / "Local"))
        return base / "pyinstaller"
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "pyinstaller"


def _path_size(path: Path) -> tuple[int, int]:
    """返回 (字节数, 条目数)；不跟随符号链接。"""
    try:
        st = path.lstat()
    except OSError:
        return 0, 0
    if path.is_symlink() or not path.is_dir():
        return int(st.st_size), 1
    total = 0
    entries = 1
    try:
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            base = Path(dirpath)
            keep = []
            for d in dirnames:
                dp = base / d
                if dp.is_symlink():
                    continue
                keep.append(d)
            dirnames[:] = keep
            entries += len(filenames) + len(dirnames)
            for name in filenames:
                try:
                    total += (base / name).lstat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total, entries


def _make_item(key: str, paths: list[Path]) -> JunkItem:
    item = JunkItem(key=key)
    for p in paths:
        try:
            if not (p.exists() or p.is_symlink()):
                continue
        except OSError:
            continue
        b, n = _path_size(p)
        item.paths.append(p)
        item.bytes += b
        item.entries += max(1, n)
    return item


def _read_latest_app_path(root: Path) -> Path | None:
    try:
        raw = (root / "dist" / "latest_app_path.txt").read_text(encoding="utf-8").strip()
        return Path(raw).resolve() if raw else None
    except (OSError, ValueError):
        return None


def scan(root: str | Path | None = None, *, user_dir: str | Path | None = None,
         app_path: str | Path | None = None, temp_root: str | Path | None = None,
         pyinstaller_cache: str | Path | None = None,
         install_dir: str | Path | None = None, now: float | None = None,
         stale_hours: float = 24.0,
         update_stale_hours: float = 1.0) -> list[JunkItem]:
    """扫描可清理项；只读，不删除任何东西。"""
    items: list[JunkItem] = []
    root_p = Path(root).resolve() if root else default_source_root()
    user_p = Path(user_dir).expanduser().resolve() if user_dir else default_user_dir()
    temp_p = Path(temp_root).expanduser().resolve() if temp_root else Path(tempfile.gettempdir())
    pyi_p = Path(pyinstaller_cache).expanduser() if pyinstaller_cache else default_pyinstaller_cache()
    install_p = Path(install_dir).expanduser() if install_dir else (Path.home() / "Applications")
    apps_running = Path(app_path).expanduser().resolve() if app_path else None
    now_ts = float(now if now is not None else time.time())
    stale_secs = max(0.0, float(stale_hours)) * 3600.0
    update_secs = max(0.0, float(update_stale_hours)) * 3600.0

    if root_p is not None and root_p.is_dir():
        # 1) PyInstaller 工作目录
        build = root_p / "build"
        if build.is_dir() and not build.is_symlink():
            items.append(_make_item("build", [build]))
        # 2) dist/build-* 与更新器残留的 .updating-*
        dist = root_p / "dist"
        dist_builds: list[Path] = []
        old_apps: list[Path] = []
        if dist.is_dir() and not dist.is_symlink():
            latest = _read_latest_app_path(root_p)
            latest_r = latest.resolve() if latest else None
            canonical = (dist / f"{app_meta.APP_NAME}.app").resolve()
            for child in sorted(dist.iterdir()):
                try:
                    if child.is_symlink():
                        continue
                    if child.is_dir() and (child.name.startswith("build-")
                                           or child.name.startswith(".updating-")):
                        dist_builds.append(child)
                    elif child.is_dir() and child.name.lower().endswith(".app"):
                        cr = child.resolve()
                        if cr == canonical or (latest_r is not None and cr == latest_r):
                            continue
                        if apps_running is not None and cr == apps_running:
                            continue
                        old_apps.append(child)
                except OSError:
                    continue
        if dist_builds:
            items.append(_make_item("dist_builds", dist_builds))
        if old_apps:
            items.append(_make_item("old_dist_apps", old_apps))
        # 3) 源码目录本机 PyInstaller 缓存
        pyi_local = root_p / ".pyi_cache"
        if pyi_local.is_dir() and not pyi_local.is_symlink():
            items.append(_make_item("pyi_cache", [pyi_local]))
        # 4) 源码目录里的 __pycache__（避开依赖/构建/数据目录）
        skip = {".venv", ".git", "dist", "build", "data", ".tools", ".pyi_cache",
                "assets", "node_modules"}
        caches: list[Path] = []
        for dirpath, dirnames, _filenames in os.walk(root_p, followlinks=False):
            base = Path(dirpath)
            dirnames[:] = [d for d in dirnames
                           if d not in skip and not (base / d).is_symlink()]
            for d in list(dirnames):
                if d == "__pycache__":
                    p = base / d
                    caches.append(p)
                    dirnames.remove(d)
        if caches:
            items.append(_make_item("pycache", caches))

    # 5) 用户级 PyInstaller 缓存
    if pyi_p.is_dir() and not pyi_p.is_symlink():
        items.append(_make_item("pyinstaller_cache", [pyi_p]))

    # 6) 系统临时目录里的旧测试/GUI 临时目录
    temp_dirs: list[Path] = []
    if temp_p.is_dir():
        try:
            for child in temp_p.iterdir():
                name = child.name
                if not (name.startswith("lh_") or name.startswith("harness_iconset_")):
                    continue
                try:
                    if child.is_symlink() or not child.is_dir():
                        continue
                    if now_ts - child.stat().st_mtime >= stale_secs:
                        temp_dirs.append(child)
                except OSError:
                    continue
        except OSError:
            pass
    if temp_dirs:
        items.append(_make_item("temp_dirs", sorted(temp_dirs)))

    # 7) 更新器暂存/下载/旧备份/旧运行目录（保留 last_update.json / update.log / manifest）
    upd_dir = user_p / "updates"
    upd_children: list[Path] = []
    for sub in ("staging", "downloads", "backups", "runtime"):
        d = upd_dir / sub
        if not d.is_dir():
            continue
        try:
            for child in d.iterdir():
                try:
                    if child.is_symlink():
                        continue
                    if now_ts - child.stat().st_mtime >= update_secs:
                        upd_children.append(child)
                except OSError:
                    continue
        except OSError:
            continue
    if upd_children:
        items.append(_make_item("update_artifacts", sorted(upd_children)))

    # 8) 当前应用同级的旧备份（更新器在桌面/安装目录留在 .app 旁边的 backup）
    backup_apps: list[Path] = []
    if apps_running is not None:
        parent = apps_running.parent
        for pat in (f".{apps_running.name}.backup-*", f".{apps_running.name}.updating-*"):
            try:
                for child in parent.glob(pat):
                    if child.is_dir() and not child.is_symlink():
                        backup_apps.append(child)
            except OSError:
                continue
    if backup_apps:
        items.append(_make_item("app_backups", sorted(set(backup_apps))))

    # 9) 安装脚本留下的旧版备份（~/Applications/Local Harness (backup XXX).app）
    install_backups: list[Path] = []
    if install_p.is_dir():
        try:
            for child in install_p.iterdir():
                if (child.is_dir() and not child.is_symlink()
                        and child.name.startswith(f"{app_meta.APP_NAME} (backup ")
                        and child.name.endswith(".app")):
                    install_backups.append(child)
        except OSError:
            pass
    if install_backups:
        items.append(_make_item("old_install_backups", sorted(install_backups)))

    return [it for it in items if it.paths]


def total_size(items: list[JunkItem]) -> int:
    return sum(int(i.bytes) for i in items)


def clean(items: list[JunkItem]) -> CleanResult:
    """删除扫描得到的路径；单项失败记录错误但不影响其它项。"""
    res = CleanResult()
    for item in items:
        for p in item.paths:
            p = Path(p)
            try:
                exists = p.exists() or p.is_symlink()
            except OSError:
                exists = False
            if not exists:
                continue
            size, _ = _path_size(p)
            try:
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                res.bytes_freed += size
                res.removed += 1
            except Exception as e:
                res.errors.append(f"{p.name}: {type(e).__name__}: {e}")
    return res


def format_bytes(num: int | float) -> str:
    n = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"
