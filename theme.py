"""theme.py — 深浅主题 + 跟随系统。

设计：harness_gui 的模块级颜色常量（NAVY/CARD/TEXT...）由本模块写入，
切换主题时重新 apply 到 harness_gui 的 globals，再重建 UI，
这样 1000 多行里引用常量的地方自动用新配色，无需逐处改。

跟随系统：
  macOS   defaults read -g AppleInterfaceStyle  == Dark
  Windows HKCU\\...\\Themes\\Personalize  AppsUseLightTheme == 0
  Linux   gsettings get org.gnome.desktop.interface color-scheme

用户可用环境变量 LOCAL_HARNESS_THEME=light|dark 强制指定（否则跟随系统）。
"""
from __future__ import annotations

import os
import subprocess
import sys

# 语义色键名 = harness_gui 里的模块变量名 + 额外语义键
LIGHT = {
    "NAVY": "#122A47", "NAVY_DEEP": "#0C1E33", "NAVY_LIGHT": "#1D4167",
    "CYAN": "#48D6C8", "CYAN_DARK": "#158C83",
    "BG": "#F2F6FA", "CARD": "#FFFFFF", "TEXT": "#1E2D3D",
    "MUTED": "#7B8CA0", "LINE": "#E2EAF3",
    # 语义扩展
    "SIDE_BG": "#122A47",        # 侧栏背景
    "SIDE_TEXT": "#DCE9F5",      # 侧栏文字
    "SIDE_MUTED": "#7E94AC",     # 侧栏次要文字
    "SIDE_ACTIVE": "#1D4167",    # 侧栏选中/按钮
    "SIDE_HOVER": "#245080",
    "SIDE_LIST_BG": "#173A5E",   # 会话列表底
    "MAIN_BG": "#F2F6FA",        # 主区背景 (=BG)
    "CARD_ALT": "#F8FBFD",       # 隔行/次级卡片
    "TAB_BG": "#E9EFF6",         # 未选中 tab
    "TAB_ACTIVE": "#FFFFFF",     # 选中 tab
    "TAB_HOVER": "#DCE7F2",
    "HEADING_BG": "#EEF3F8",     # 表头
    "CHAT_BG": "#FFFFFF",        # 对话背景
    "CHAT_YOU": "#1E2D3D",       # 用户文字（中性深色，避开代码的薄荷绿）
    "CHAT_META_YOU": "#158C83",
    "CHAT_META_AGENT": "#4A7FA8",
    "CHAT_SYS": "#7B8CA0",
    "CHAT_LINK": "#1668B0",
    "CODE_FG": "#B23A6B", "CODE_BG": "#FCEEF3",
    "CODEBLOCK_FG": "#23405C", "CODEBLOCK_BG": "#EDF2F7",
    "QUOTE_FG": "#5A6E84",
    "TOOL_FG": "#7B8CA0", "TOOL_BG": "#F5F7FA",
    "OK_BG": "#E3F6F3", "WARN_BG": "#FDECEA", "WARN_FG": "#C0392B",
    "CHIP_BG": "#E7F2FB", "CHIP_FG": "#1B6FA8",
    "BTN_DISABLED": "#B9DED9",
    "TOGGLE_OFF": "#EAF0F7",
    "SHADOW": "#D8E4F1",
    "HEADING_FG": "#122A47",   # 标题/按钮前景（浅色主题）
    "SELECT_BG": "#B8E1DC",    # 对话区选中底色（柔和青，活动/非活动一致，避免闪烁）
    "SELECT_FG": "#122A47",    # 对话区选中文字色
    "ENTRY_BG": "#FFFFFF",     # 输入框底色
    "ENTRY_BORDER": "#E2EAF3", # 输入框边框
}

# 深色：参照 WorkBuddy 的近黑 + 中性灰阶，青色作为唯一强调
DARK = {
    "NAVY": "#2A2D31", "NAVY_DEEP": "#1E1E1E", "NAVY_LIGHT": "#33373D",
    "CYAN": "#48D6C8", "CYAN_DARK": "#48D6C8",
    "BG": "#1E1E1E", "CARD": "#252526", "TEXT": "#D4D4D4",
    "MUTED": "#858585", "LINE": "#3A3D42",
    "SIDE_BG": "#181818",
    "SIDE_TEXT": "#D4D4D4",
    "SIDE_MUTED": "#858585",
    "SIDE_ACTIVE": "#2A2D31",
    "SIDE_HOVER": "#33373D",
    "SIDE_LIST_BG": "#1E1E1E",
    "MAIN_BG": "#1E1E1E",
    "CARD_ALT": "#2A2D31",
    "TAB_BG": "#2A2D31",
    "TAB_ACTIVE": "#1E1E1E",
    "TAB_HOVER": "#33373D",
    "HEADING_BG": "#2A2D31",
    "CHAT_BG": "#252526",
    "CHAT_YOU": "#E8E8E8",
    "CHAT_META_YOU": "#48D6C8",
    "CHAT_META_AGENT": "#6FA8D8",
    "CHAT_SYS": "#858585",
    "CHAT_LINK": "#5CB3F0",
    "CODE_FG": "#E8A0C0", "CODE_BG": "#3A2A33",
    "CODEBLOCK_FG": "#D4D4D4", "CODEBLOCK_BG": "#1B1B1C",
    "QUOTE_FG": "#9AA5B1",
    "TOOL_FG": "#7A8189", "TOOL_BG": "#2A2D31",
    "OK_BG": "#1F3D38", "WARN_BG": "#3D2626", "WARN_FG": "#E08080",
    "CHIP_BG": "#243746", "CHIP_FG": "#7FC4F0",
    "BTN_DISABLED": "#3A4A47",
    "TOGGLE_OFF": "#33373D",
    "SHADOW": "#33373D",
    "HEADING_FG": "#E8E8E8",   # 标题/按钮前景（深色主题需浅色）
    "SELECT_BG": "#2F5D57",    # 对话区选中底色（柔和青，活动/非活动一致）
    "SELECT_FG": "#EAF6F3",    # 对话区选中文字色
    "ENTRY_BG": "#1E1E1E",     # 输入框底色（深色主题不再刺眼白底）
    "ENTRY_BORDER": "#3A3D42", # 输入框边框
}

# 徽标（log badge）的深浅配色：前景 + 背景
BADGES_LIGHT = {
    "session": ("#1B6FA8", "#E7F2FB"), "message": ("#158C83", "#E3F6F3"),
    "tool": ("#A86414", "#FDF1E0"), "cloud": ("#1B6FA8", "#E7F2FB"),
    "config": ("#7B4FA8", "#F1E9F8"), "skill": ("#7B4FA8", "#F1E9F8"),
    "file": ("#158C83", "#E3F6F3"), "warn": ("#C0392B", "#FDECEA"),
}
BADGES_DARK = {
    "session": ("#7FC4F0", "#243746"), "message": ("#48D6C8", "#1F3D38"),
    "tool": ("#E0A860", "#3D3220"), "cloud": ("#7FC4F0", "#243746"),
    "config": ("#B69BE0", "#332A42"), "skill": ("#B69BE0", "#332A42"),
    "file": ("#48D6C8", "#1F3D38"), "warn": ("#E08080", "#3D2626"),
}

_current = None


def system_is_dark() -> bool:
    """检测系统是否为深色模式。"""
    force = os.environ.get("LOCAL_HARNESS_THEME", "").strip().lower()
    if force in ("dark", "deep"):
        return True
    if force in ("light", "bright"):
        return False
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                 capture_output=True, text=True, timeout=2)
            return out.returncode == 0 and "dark" in out.stdout.strip().lower()
        if sys.platform == "win32":
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
        # Linux / 其它：GTK 或 GNOME
        out = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
            capture_output=True, text=True, timeout=2)
        return "dark" in out.stdout.strip().lower()
    except Exception:
        return False


def is_dark() -> bool:
    return bool(_current)


def apply(globs: dict, dark: bool | None = None) -> bool:
    """把配色写入目标模块的 globals 字典。返回是否为深色。"""
    global _current
    if dark is None:
        dark = system_is_dark()
    _current = dark
    palette = DARK if dark else LIGHT
    globs.update(palette)
    # 语义别名：让原有常量名继续有效
    globs["BG"] = palette["MAIN_BG"]
    globs["BADGE_COLORS"] = BADGES_DARK if dark else BADGES_LIGHT
    return dark


def next_theme() -> bool:
    """切换到相反主题，返回切换后是否深色。"""
    global _current
    _current = not bool(_current)
    return _current
