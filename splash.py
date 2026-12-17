#!/usr/bin/env python3
"""
splash.py — 极轻量启动画面（只依赖 tkinter）

双击应用后先立刻显示 Logo + 名称，再加载 agent 栈，避免"半天没反应"。
所有重型 import 都在这个窗口画出来之后才发生。
"""
from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path

import i18n
import app_paths
import font_manager
from i18n import t

ASSETS = app_paths.resource("assets")
NAVY = "#122A47"
CYAN = "#48D6C8"
BG = "#F3F7FB"
if sys.platform == "darwin":
    UI_FONT = "PingFang SC"
elif sys.platform == "win32":
    UI_FONT = "Microsoft YaHei"
else:
    UI_FONT = "Noto Sans CJK SC"


def main() -> None:
    # 读语言（复用极轻量 i18n，仅标准库），与 .env 保持一致
    env_path = None
    if "--env" in sys.argv:
        i = sys.argv.index("--env")
        if i + 1 < len(sys.argv):
            env_path = sys.argv[i + 1]
    if env_path is None:
        env_path = app_paths.env_path()
    i18n.load_from_env(env_path)

    root = tk.Tk()
    # 没有中文字体时先显示英文启动画面，避免整屏方框；语言选择不写回 .env。
    if i18n.current() == "zh" and not font_manager.has_cjk_font(root):
        i18n.set_lang("en", env_path, persist=False)
    root.overrideredirect(True)
    root.configure(bg="white")
    w, h = 420, 260
    x = (root.winfo_screenwidth() - w) // 2
    y = (root.winfo_screenheight() - h) // 3
    root.geometry(f"{w}x{h}+{x}+{y}")

    logo = tk.PhotoImage(file=str(ASSETS / "logo.png"))
    frame = tk.Frame(root, bg="white")
    frame.pack(fill="both", expand=True)
    tk.Label(frame, image=logo, bg="white").pack(pady=(26, 10))
    tk.Label(frame, text="Local Harness", bg="white", fg=NAVY,
             font=(UI_FONT, 20, "bold")).pack()
    tk.Label(frame, text=t("splash.starting"), bg="white", fg="#6B7C8F",
             font=(UI_FONT, 11)).pack(pady=(6, 0))
    bar = tk.Frame(frame, bg="#E7EEF6", height=4)
    bar.pack(fill="x", padx=60, pady=(22, 0))
    fill = tk.Frame(bar, bg=CYAN, height=4, width=140)
    fill.pack(side="left")
    tk.Label(frame, text=t("sidebar.footer"), bg="white", fg="#9FB3C8",
             font=(UI_FONT, 9)).pack(side="bottom", pady=12)

    # 先画出启动画面，再加载重型依赖
    root.update()
    root.update_idletasks()

    import harness_gui
    harness_gui.main(splash=root)


if __name__ == "__main__":
    main()
