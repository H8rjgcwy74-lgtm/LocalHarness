"""
app_paths.py — 统一路径解析（源码运行 / PyInstaller 打包 两套模式）

设计目标：打包成自包含 .app 后彻底摆脱对"程序文件夹"的依赖，
躲开 macOS 对桌面目录的 TCC 限制。

两类路径严格分开：
  * 资源（resource）：只读，随 bundle 走。源码模式=源码目录，打包模式=sys._MEIPASS
  * 数据（user_dir）：可写，固定在用户主目录的应用数据区。.env / 会话 / 审计 / 上传都在这。

为什么数据不放 bundle：bundle 在受保护目录（如桌面）时可能不可写，
且打包后每次启动 _MEIPASS 是全新临时目录，写在那里的东西会丢。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "Local Harness"


def is_frozen() -> bool:
    """是否运行在 PyInstaller 打包后的环境。"""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def _bundle_dir() -> Path:
    """资源根目录（打包后的临时解压目录 / 源码目录）。"""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent


def resource(*parts: str) -> Path:
    """只读资源路径：assets / seed_skills 等随程序分发的内容。"""
    return _bundle_dir().joinpath(*parts)


def user_dir() -> Path:
    """
    可写数据根目录，跨平台、固定在用户主目录。
    Mac:     ~/Library/Application Support/Local Harness
    Windows: %APPDATA%/Local Harness
    Linux:   ~/.local/share/LocalHarness
    可用 LOCAL_HARNESS_HOME 环境变量覆盖（便于测试/迁移）。
    """
    override = os.environ.get("LOCAL_HARNESS_HOME")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / APP_NAME
    else:
        base = Path.home() / ".local" / "share" / "LocalHarness"
    return base


def data_dir() -> Path:
    """agent 工作区（会话/审计/上传/缓存）。"""
    return user_dir() / "data"


def env_path() -> Path:
    """配置文件 .env（含 API key，0600 权限，绝不进 bundle）。"""
    return user_dir() / ".env"


def ensure_user_dirs() -> Path:
    """确保数据目录存在，返回数据根目录。"""
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d
