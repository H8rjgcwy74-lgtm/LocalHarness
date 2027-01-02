"""app_meta.py — 应用身份与发布通道（纯常量，供主程序、更新器和打包脚本共用）。

版本号在每次发布前手动递增；beta 分支使用带 -BETA / -rc 的预发布版本号。
更新器按 main / beta 分支检查，但只在用户确认后才会真正下载和替换。
"""
from __future__ import annotations

APP_NAME = "Local Harness"
APP_VERSION = "1.0.6-rc"
APP_CHANNEL = "beta"          # 当前构建所在通道：main（稳定）或 beta（测试）
REPO = "H8rjgcwy74-lgtm/LocalHarness"
REPO_URL = f"https://github.com/{REPO}"
RELEASES_URL = f"{REPO_URL}/releases"
BRANCHES = ("main", "beta")
BRANCH_CHANNEL_LABELS = {"main": "stable", "beta": "beta"}


def display_version(version: str | None = None) -> str:
    v = str(version if version is not None else APP_VERSION).strip()
    return v if v.lower().startswith("v") else "v" + v
