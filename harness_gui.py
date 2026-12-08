"""
harness_gui.py — 单窗口图形前端（tkinter，Mac 自带）

启动：./start.command / ./start.sh / start.bat（先跑 splash.py，再加载 agent）
所有按钮 / 状态卡 / 徽标都是自绘圆角 Canvas，不依赖系统主题。
"""

from __future__ import annotations

import os
import sys
import json
import math
import tempfile
import argparse
import threading
import queue
import webbrowser
import tkinter as tk
from tkinter import ttk, scrolledtext, filedialog, font as tkfont
from pathlib import Path

from harness_core import (
    init_workspace, default_workspace, Agent, build_cloud_llm, runtime_config, SUBDIRS,
)
import config_store
import skill_manager
import file_bridge
import i18n
from i18n import t

NAVY = "#122A47"
NAVY_DEEP = "#0C1E33"
NAVY_LIGHT = "#1D4167"
CYAN = "#48D6C8"
CYAN_DARK = "#158C83"
BG = "#F2F6FA"
CARD = "#FFFFFF"
TEXT = "#1E2D3D"
MUTED = "#7B8CA0"
LINE = "#E2EAF3"

import app_paths
ASSETS = app_paths.resource("assets")


def _short(sid: str | None) -> str:
    return (sid or "")[-8:]


def _content_text(m) -> str:
    c = getattr(m, "content", "")
    if isinstance(c, list):
        c = "".join(b.get("text", "") for b in c if isinstance(b, dict))
    return str(c)


def _open_path(p: Path):
    try:
        webbrowser.open(p.resolve().as_uri())
        return
    except Exception:
        pass
    try:
        if sys.platform == "darwin":
            os.system(f'open "{p}"')
        elif sys.platform == "win32":
            os.startfile(str(p))  # type: ignore[attr-defined]
        else:
            os.system(f'xdg-open "{p}"')
    except Exception:
        pass


def _round_points(x1, y1, x2, y2, r):
    pts = []
    for cx, cy, a0 in ((x2 - r, y1 + r, -90), (x2 - r, y2 - r, 0),
                       (x1 + r, y2 - r, 90), (x1 + r, y1 + r, 180)):
        for i in range(5):
            a = math.radians(a0 + i * 22.5)
            pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


class RoundWidget(tk.Canvas):
    """自绘圆角按钮 / 徽标 / 状态卡。"""

    def __init__(self, master, text, *, fill="#EAF0F7", fg=NAVY,
                 active_fill=None, parent_bg=BG, radius=12, padx=16, pady=7,
                 font=None, command=None, anchor="center", width=None):
        super().__init__(master, highlightthickness=0, bd=0, bg=parent_bg)
        self._text = text
        self._fill = fill
        self._fg = fg
        self._active_fill = active_fill or fill
        self._radius = radius
        self._padx = padx
        self._pady = pady
        self._font = tkfont.Font(font=font or ("PingFang SC", 10))
        self._command = command
        self._anchor = anchor
        tw = self._font.measure(text)
        th = self._font.metrics("linespace")
        self.configure(width=width or (tw + padx * 2), height=th + pady * 2)
        if command:
            self.configure(cursor="hand2")
            self.bind("<Button-1>", lambda e: self._invoke())
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<Configure>", lambda e: self.draw())
        self._hovering = False
        self.draw()

    def set_text(self, text: str):
        """改文字时同步重算宽度，避免文字溢出圆角背景。"""
        self._text = str(text)
        w = self._font.measure(self._text) + self._padx * 2
        self.configure(width=max(w, 40))
        self.draw()

    def draw(self):
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 1:
            w = self.winfo_reqwidth()
        if h <= 1:
            h = self.winfo_reqheight()
        fill = self._active_fill if self._hovering else self._fill
        self.create_polygon(_round_points(1, 1, w - 1, h - 1, self._radius),
                            smooth=True, fill=fill, outline=fill)
        if self._anchor == "w":
            self.create_text(self._padx, h / 2, text=self._text, fill=self._fg,
                             font=self._font, anchor="w")
        else:
            self.create_text(w / 2, h / 2, text=self._text, fill=self._fg,
                             font=self._font)

    def _hover(self, on):
        if self._active_fill != self._fill:
            self._hovering = on
            self.draw()

    def _invoke(self):
        if self._command:
            self._command()

    def set_colors(self, fill=None, fg=None, font=None):
        if fill is not None:
            self._fill = fill
            self._active_fill = fill
        if fg is not None:
            self._fg = fg
        if font is not None:
            self._font = tkfont.Font(font=font)
        self.draw()

    def set_enabled(self, enabled: bool):
        self.configure(cursor="arrow" if not enabled else "hand2")
        self.set_colors(fill=CYAN if enabled else "#B9DED9",
                        fg=NAVY_DEEP if enabled else "#F2F6FA")


# 日志分类：颜色（名称走 i18n，按当前语言动态取）
LOG_CATEGORY_COLORS = {
    "session": ("#1B6FA8", "#E7F2FB"),
    "message": ("#158C83", "#E3F6F3"),
    "tool":    ("#A86414", "#FDF1E0"),
    "cloud":   ("#1B6FA8", "#E7F2FB"),
    "config":  ("#7B4FA8", "#F1E9F8"),
    "skill":   ("#7B4FA8", "#F1E9F8"),
    "file":    ("#158C83", "#E3F6F3"),
    "warn":    ("#C0392B", "#FDECEA"),
}


def log_category_name(key: str) -> str:
    return t("cat." + key)


def event_label(ev: str) -> str:
    key = "ev." + ev
    if key in i18n.TEXT:
        return t(key)
    if ev.startswith("cloud."):
        return t("ev.cloud", name=ev.split(".", 1)[1])
    if ev.startswith("config."):
        return t("ev.config", name=ev.split(".", 1)[1])
    if ev.startswith("skill."):
        return t("ev.skill", name=ev.split(".", 1)[1])
    return ev


def _log_category(e: dict) -> str:
    ev = str(e.get("event", ""))
    if "error" in ev or ev == "warning":
        return "warn"
    if ev.startswith("tool."):
        return "tool"
    if ev.startswith("cloud."):
        return "cloud"
    if ev.startswith("config."):
        return "config"
    if ev.startswith("skill."):
        return "skill"
    if ev.startswith("file."):
        return "file"
    if ev.startswith("message."):
        return "message"
    if ev.startswith("session."):
        return "session"
    return "session"


def _audit_value(v) -> str:
    if isinstance(v, dict):
        if "sha256" in v and "len" in v:
            return t("digest", n=v["len"])
        return "，".join(f"{k}={_audit_value(x)}" for k, x in v.items())
    if isinstance(v, list):
        return "、".join(_audit_value(x) for x in v[:6])
    s = str(v)
    return s if len(s) <= 90 else s[:90] + "…"


def _format_audit(e: dict) -> str:
    label = event_label(str(e.get("event", "")))
    parts = _audit_parts(e)
    return label + (" · " + parts if parts else "")


def _audit_parts(e: dict) -> str:
    """只要详情部分（不含事件名），用于徽标+详情分离的日志渲染。"""
    parts = []
    for k, v in (e.get("data") or {}).items():
        if k == "sha256":
            continue
        label = t("k." + k) if ("k." + k) in i18n.TEXT else k
        parts.append(f"{label}={_audit_value(v)}")
    return " · ".join(parts)


class HarnessGUI:
    def __init__(self, root: tk.Tk, agent: Agent, ws: Path, env_path: str | None = None):
        self.root = root
        self.agent = agent
        self.ws = ws
        self.env_path = env_path
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.session_sids: list[str] = []
        self._setting_sessions = False
        self._pending_action = None
        self._toast_seq = 0
        self.current_tab = "chat"
        # 语言：从 .env / 环境载入（在任何 t() 调用之前）
        i18n.load_from_env(self.env_path)

        self.logo = tk.PhotoImage(file=str(ASSETS / "logo.png"))
        self.logo_side = tk.PhotoImage(file=str(ASSETS / "logo_side_round.png"))
        self.icon = tk.PhotoImage(file=str(ASSETS / "logo_icon.png"))
        root.iconphoto(True, self.icon)
        root.title(t("app.title"))
        root.geometry("1320x820")
        root.minsize(1100, 700)

        self._setup_style()
        self._build_ui()
        root.after(100, self._poll)   # 只注册一次，语言切换重建 UI 时不重复

    def _build_ui(self):
        """构建整套界面；语言切换时销毁旧控件后调用本方法重建。"""
        root = self.root
        # 销毁旧 UI（root 的直接子控件），PhotoImage 引用保留在 self 上
        for w in list(root.winfo_children()):
            w.destroy()
        root.title(t("app.title"))

        main = ttk.Frame(root, style="Main.TFrame")
        main.pack(fill="both", expand=True)

        side = tk.Frame(main, bg=NAVY, width=300)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        area = ttk.Frame(main, style="Main.TFrame")
        area.pack(side="right", fill="both", expand=True)

        self.sidebar = side
        self._build_sidebar(side)
        self._build_area(area)

        self._refresh_sessions()
        self._reload_chat()
        self._render_audit()
        self._refresh_skills()
        self._load_settings()
        self._update_model_status()
        self._show_tab(getattr(self, "current_tab", "chat"))

    def _switch_language(self):
        """切换中文/英文，写回 .env 并即时重建界面。"""
        if self._busy_guard():
            return
        new = "en" if i18n.current() == "zh" else "zh"
        i18n.set_lang(new, self.env_path, persist=True)
        self._build_ui()
        # 重建后 toast_lbl 是新的，提示切换结果
        self._toast(t("toast.lang"))

    def _setup_style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure("Main.TFrame", background=BG)
        s.configure("Card.TFrame", background=CARD)
        s.configure("Field.TLabel", background=CARD, foreground=TEXT,
                    font=("PingFang SC", 11))
        s.configure("Section.TLabel", background=CARD, foreground=CYAN_DARK,
                    font=("PingFang SC", 11, "bold"))
        s.configure("TLabel", background=BG, foreground=TEXT, font=("PingFang SC", 11))
        # 四个主 tab 用回上一版的样式（圆角分段，选中白底深蓝字）
        s.configure("Tab.TButton", background="#E9EFF6", foreground=MUTED,
                    relief="rounded", borderwidth=1, padding=(20, 9),
                    font=("PingFang SC", 12))
        s.map("Tab.TButton", background=[("active", "#DCE7F2")])
        s.configure("TabActive.TButton", background=CARD, foreground=NAVY,
                    relief="rounded", borderwidth=1, padding=(20, 9),
                    font=("PingFang SC", 12, "bold"))
        s.map("TabActive.TButton", background=[("active", CARD)])

        s.configure("Treeview", background=CARD, fieldbackground=CARD,
                    foreground=TEXT, rowheight=29, borderwidth=0)
        s.configure("Treeview.Heading", background="#EEF3F8", foreground=NAVY,
                    font=("PingFang SC", 10, "bold"), borderwidth=0)

    def _btn(self, parent, text, cmd, *, kind="default", parent_bg=BG,
             radius=12, padx=16, pady=7, font=None, width=None):
        colors = {
            "default": ("#EAF0F7", NAVY, "#D8E4F1"),
            "accent": (CYAN, NAVY_DEEP, CYAN_DARK),
            "side": (NAVY_LIGHT, "white", "#245080"),
            "tab": ("#E9EFF6", MUTED, "#E9EFF6"),
        }
        fill, fg, active = colors[kind]
        return RoundWidget(parent, text, fill=fill, fg=fg, active_fill=active,
                           parent_bg=parent_bg, radius=radius, padx=padx,
                           pady=pady, font=font, command=cmd, width=width)

    # ---------------- 侧栏 ----------------
    def _build_sidebar(self, side: tk.Frame):
        brand = tk.Frame(side, bg=NAVY)
        brand.pack(side="top", fill="x", padx=20, pady=(22, 16))
        tk.Label(brand, image=self.logo_side, bg=NAVY).pack(side="left")
        txt = tk.Frame(brand, bg=NAVY)
        txt.pack(side="left", padx=(12, 0))
        tk.Label(txt, text="Local Harness", bg=NAVY, fg="white",
                 font=("PingFang SC", 16, "bold")).pack(anchor="w")
        tk.Label(txt, text=t("brand.sub"), bg=NAVY, fg="#9FB3C8",
                 font=("PingFang SC", 9)).pack(anchor="w", pady=(3, 0))

        tk.Frame(side, bg=CYAN, height=2).pack(side="top", fill="x", padx=20, pady=(0, 16))

        head = tk.Frame(side, bg=NAVY)
        head.pack(side="top", fill="x", padx=20)
        tk.Label(head, text=t("sessions"), bg=NAVY, fg=CYAN,
                 font=("PingFang SC", 10, "bold")).pack(side="left")
        self.session_count = tk.Label(head, text="", bg=NAVY, fg="#7E94AC",
                                      font=("PingFang SC", 9))
        self.session_count.pack(side="right")

        self.session_list = tk.Listbox(
            side, bg="#173A5E", fg="#E8F1FA", selectbackground=CYAN,
            selectforeground=NAVY_DEEP, bd=0, highlightthickness=0,
            font=("PingFang SC", 11), height=8, activestyle="none")
        self.session_list.pack(side="top", fill="x", padx=14, pady=(10, 8))
        self.session_list.bind("<<ListboxSelect>>", self._on_session_selected)
        self.session_list.bind("<Double-Button-1>", lambda e: self._start_rename())

        sb = tk.Frame(side, bg=NAVY)
        sb.pack(side="top", fill="x", padx=14)
        for label, cmd in ((t("new"), self._new_session), (t("delete"), self._delete_session),
                           (t("clear"), self._clear), (t("rename"), self._start_rename)):
            self._btn(sb, label, cmd, kind="side", parent_bg=NAVY,
                      radius=10, padx=8, pady=6).pack(side="left", padx=3)

        self.rename_bar = tk.Frame(side, bg=NAVY)
        self.rename_var = tk.StringVar()
        self.rename_entry = ttk.Entry(self.rename_bar, textvariable=self.rename_var, width=18)
        self.rename_entry.pack(side="left", fill="x", expand=True, padx=(14, 4), pady=6)
        self.rename_entry.bind("<Return>", lambda e: self._commit_rename())
        self._btn(self.rename_bar, "✓", self._commit_rename, kind="side",
                  parent_bg=NAVY, radius=8, padx=8).pack(side="left", padx=2)
        self._btn(self.rename_bar, "×", self._cancel_rename, kind="side",
                  parent_bg=NAVY, radius=8, padx=8).pack(side="left", padx=(2, 14))
        self.rename_bar.pack_forget()

        tk.Frame(side, bg=CYAN, height=1).pack(side="top", fill="x", padx=20, pady=18)
        tk.Label(side, text=t("models"), bg=NAVY, fg=CYAN,
                 font=("PingFang SC", 10, "bold")).pack(side="top", anchor="w", padx=20)
        self.local_status = RoundWidget(
            side, "", fill=NAVY_LIGHT, fg="#DCE9F5", parent_bg=NAVY,
            radius=12, padx=14, pady=10, font=("PingFang SC", 10), anchor="w")
        self.local_status.pack(side="top", fill="x", padx=14, pady=(10, 6))
        self.cloud_status = RoundWidget(
            side, "", fill=NAVY_LIGHT, fg="#DCE9F5", parent_bg=NAVY,
            radius=12, padx=14, pady=10, font=("PingFang SC", 10), anchor="w")
        self.cloud_status.pack(side="top", fill="x", padx=14, pady=6)
        # 语言切换：中文 / English，即时重建界面（写在 .env 里，重启保持）
        lang_row = tk.Frame(side, bg=NAVY)
        lang_row.pack(side="bottom", fill="x", padx=14, pady=(0, 6))
        tk.Label(lang_row, text=t("language") + ":", bg=NAVY, fg="#7E94AC",
                 font=("PingFang SC", 9)).pack(side="left", padx=(6, 8))
        lang_text = "EN" if i18n.current() == "zh" else "中文"
        self._btn(lang_row, lang_text, self._switch_language, kind="side",
                  parent_bg=NAVY, radius=9, padx=10, pady=5,
                  font=("PingFang SC", 9, "bold")).pack(side="left")

        tk.Label(side, text=t("sidebar.footer"),
                 bg=NAVY, fg="#7E94AC", font=("PingFang SC", 9),
                 justify="left").pack(side="bottom", anchor="w", padx=20, pady=(20, 20))

    # ---------------- 主区 ----------------
    def _build_area(self, area: ttk.Frame):
        header = tk.Frame(area, bg=CARD)
        header.pack(side="top", fill="x", padx=18, pady=(14, 0))
        self.header_session = tk.Label(header, text=t("workspace"), bg=CARD, fg=NAVY,
                                       font=("PingFang SC", 15, "bold"))
        self.header_session.pack(side="left", padx=18, pady=12)
        RoundWidget(header, t("local.only"), fill="#E3F6F3", fg=CYAN_DARK,
                    parent_bg=CARD, radius=12, padx=14, pady=7,
                    font=("PingFang SC", 9, "bold")).pack(side="right", padx=18)

        tabbar = tk.Frame(area, bg=BG)
        tabbar.pack(side="top", fill="x", padx=18, pady=(12, 0))
        self.tab_buttons: dict[str, ttk.Button] = {}
        for key, label in (("chat", t("tab.chat")), ("skills", t("tab.skills")),
                           ("settings", t("tab.settings")), ("audit", t("tab.logs"))):
            btn = ttk.Button(tabbar, text=label, style="Tab.TButton",
                             command=lambda k=key: self._show_tab(k))
            btn.pack(side="left", padx=(0, 4))
            self.tab_buttons[key] = btn

        self.body = tk.Frame(area, bg=BG)
        self.body.pack(side="top", fill="both", expand=True, padx=18, pady=(0, 0))
        self.frames: dict[str, tk.Frame] = {}
        for key in ("chat", "skills", "settings", "audit"):
            f = tk.Frame(self.body, bg=CARD if key == "chat" else BG)
            f.place(in_=self.body, x=0, y=0, relwidth=1, relheight=1)
            self.frames[key] = f
        self._build_chat_tab(self.frames["chat"])
        self._build_skills_tab(self.frames["skills"])
        self._build_settings_tab(self.frames["settings"])
        self._build_audit_tab(self.frames["audit"])
        self._show_tab("chat")

        self.confirm_bar = tk.Frame(area, bg=CARD)
        self.confirm_lbl = ttk.Label(self.confirm_bar, text="", style="Field.TLabel")
        self.confirm_lbl.pack(side="left", padx=14, pady=8)
        self._btn(self.confirm_bar, t("cancel"), self._hide_confirm, parent_bg=CARD).pack(
            side="right", padx=(4, 14), pady=6)
        self._btn(self.confirm_bar, t("confirm"), self._confirm_yes, kind="accent",
                  parent_bg=CARD, radius=10).pack(side="right", padx=4, pady=6)
        self.confirm_bar.pack_forget()

        # toast 背景与窗口一致，底部不再出现白边
        self.toast_lbl = tk.Label(area, text="", anchor="w", bg=BG, fg=MUTED,
                                  font=("PingFang SC", 10))
        self.toast_lbl.pack(side="bottom", fill="x", padx=20, pady=(0, 4))

    def _show_tab(self, key: str):
        self.current_tab = key
        for k, btn in self.tab_buttons.items():
            btn.configure(style="TabActive.TButton" if k == key else "Tab.TButton")
        self.frames[key].tkraise()

    # ---------------- 对话 ----------------
    def _build_chat_tab(self, tab: tk.Frame):
        card = tk.Frame(tab, bg=CARD)
        card.pack(fill="both", expand=True, pady=(10, 0))
        self.welcome = tk.Frame(card, bg=CARD)
        self.welcome.place(relx=0, rely=0, relwidth=1, relheight=1)
        tk.Label(self.welcome, image=self.logo, bg=CARD).pack(pady=(60, 14))
        tk.Label(self.welcome, text="Local Harness", bg=CARD, fg=NAVY,
                 font=("PingFang SC", 22, "bold")).pack()
        tk.Label(self.welcome, text=t("welcome.sub"), bg=CARD, fg=CYAN_DARK,
                 font=("PingFang SC", 12)).pack(pady=(6, 0))

        self.chat_wrap = tk.Frame(card, bg=CARD)
        self.chat_wrap.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.chat = scrolledtext.ScrolledText(
            self.chat_wrap, wrap="word", font=("PingFang SC", 12), bg=CARD, fg=TEXT,
            insertbackground=NAVY, relief="flat", borderwidth=0, padx=18, pady=14)
        self.chat.pack(fill="both", expand=True)
        for tag, color, fnt in (
            ("you", "#175F92", ("PingFang SC", 12, "bold")),
            ("agent", NAVY, ("PingFang SC", 12)),
            ("system", MUTED, ("PingFang SC", 10)),
            ("meta_you", CYAN_DARK, ("PingFang SC", 10)),
            ("meta_agent", "#4A7FA8", ("PingFang SC", 10)),
        ):
            self.chat.tag_configure(tag, foreground=color, font=fnt)
        self.chat.configure(state="disabled")

        inp = tk.Frame(tab, bg=CARD)
        inp.pack(side="bottom", fill="x")
        tools = tk.Frame(inp, bg=CARD)
        tools.pack(side="top", fill="x", padx=(8, 12), pady=(4, 0))
        self._btn(tools, t("upload"), self._upload_files, parent_bg=CARD,
                  radius=9, padx=10, pady=4,
                  font=("PingFang SC", 9)).pack(side="left", padx=(0, 4))
        self._btn(tools, t("save.as"), self._save_artifact, parent_bg=CARD,
                  radius=9, padx=10, pady=4,
                  font=("PingFang SC", 9)).pack(side="left", padx=4)
        tk.Label(tools, text=t("media.hint"),
                 bg=CARD, fg=MUTED, font=("PingFang SC", 8)).pack(side="left", padx=8)
        self.entry = tk.Text(inp, height=3, wrap="word", font=("PingFang SC", 12),
                             bg=CARD, fg=TEXT, insertbackground=NAVY,
                             relief="flat", padx=14, pady=6)
        self.entry.pack(side="left", fill="x", expand=True, padx=(8, 6), pady=8)
        self.entry.bind("<Return>", self._on_return)
        self.entry.bind("<FocusIn>", self._entry_focus_in)
        self.entry.bind("<FocusOut>", self._entry_focus_out)
        self.send_btn = self._btn(inp, t("send"), self._send, kind="accent",
                                  parent_bg=CARD, radius=12, padx=22, pady=8,
                                  font=("PingFang SC", 11, "bold"))
        self.send_btn.pack(side="right", padx=(0, 12), pady=8)
        self._entry_focus_out()

        # 图片缩略图缓存（PhotoImage 必须保持引用，否则被 GC 清除）
        self._thumb_cache: dict[str, tk.PhotoImage] = {}

    # ---------------- 技能 ----------------
    def _build_skills_tab(self, tab: tk.Frame):
        bar = tk.Frame(tab, bg=CARD)
        bar.pack(side="top", fill="x", pady=(12, 8))
        tk.Label(bar, text=t("skills.title"), bg=CARD, fg=NAVY,
                 font=("PingFang SC", 15, "bold")).pack(side="left", padx=14, pady=10)
        for label, cmd in ((t("skill.import"), self._skill_import), (t("skill.trust"), self._skill_trust),
                           (t("delete"), self._skill_delete), (t("skill.open_dir"), self._skill_open_dir)):
            self._btn(bar, label, cmd, parent_bg=CARD, radius=10, padx=12).pack(
                side="right", padx=3, pady=8)

        pane = tk.PanedWindow(tab, orient="vertical", bg=BG, sashwidth=6)
        pane.pack(fill="both", expand=True)
        top = tk.Frame(pane, bg=CARD)
        bottom = tk.Frame(pane, bg=CARD)
        pane.add(top)
        pane.add(bottom)
        self.skill_tree = ttk.Treeview(
            top, columns=("name", "author", "desc", "trust", "dir"), show="headings", height=10)
        for col, text, width in (("name", t("col.name"), 150), ("author", t("col.author"), 130),
                                 ("desc", t("col.desc"), 330), ("trust", t("col.trust"), 80),
                                 ("dir", t("col.dir"), 130)):
            self.skill_tree.heading(col, text=text)
            self.skill_tree.column(col, width=width, anchor="w")
        self.skill_tree.pack(side="left", fill="both", expand=True, padx=10, pady=10)
        sb = ttk.Scrollbar(top, orient="vertical", command=self.skill_tree.yview)
        sb.pack(side="right", fill="y", pady=10)
        self.skill_tree.configure(yscrollcommand=sb.set)
        self.skill_tree.tag_configure("odd", background="#F8FBFD")
        self.skill_tree.tag_configure("even", background=CARD)
        self.skill_tree.bind("<<TreeviewSelect>>", self._skill_selected)
        tk.Label(bottom, text=t("skill.preview"), bg=CARD, fg=MUTED,
                 font=("PingFang SC", 10)).pack(side="top", anchor="w", padx=14, pady=(8, 2))
        self.skill_view = scrolledtext.ScrolledText(
            bottom, wrap="word", font=("Menlo", 10), bg=CARD, fg=TEXT,
            relief="flat", borderwidth=0, padx=14, pady=6)
        self.skill_view.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.skill_view.configure(state="disabled")

    # ---------------- 设置 ----------------
    def _build_settings_tab(self, tab: tk.Frame):
        top = tk.Frame(tab, bg=CARD)
        top.pack(side="top", fill="x", pady=(12, 8))
        tk.Label(top, text=t("settings.title"), bg=CARD, fg=NAVY,
                 font=("PingFang SC", 15, "bold")).pack(side="left", padx=14, pady=10)
        canvas = tk.Canvas(tab, bg=BG, highlightthickness=0)
        canvas.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        sb.pack(side="right", fill="y")
        canvas.configure(yscrollcommand=sb.set)
        card = tk.Frame(canvas, bg=CARD)
        canvas.create_window((0, 0), window=card, anchor="nw")
        card.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        def _wheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
            return "break"
        canvas.bind("<MouseWheel>", _wheel)
        card.bind("<MouseWheel>", _wheel)

        self.setting_vars: dict[str, tk.StringVar] = {}
        self.setting_entries: dict[str, ttk.Entry] = {}
        r = 0

        def section(title):
            nonlocal r
            ttk.Label(card, text=title, style="Section.TLabel").grid(
                row=r, column=0, columnspan=2, sticky="w", padx=20, pady=(18, 4))
            tk.Frame(card, bg=LINE, height=1).grid(
                row=r + 1, column=0, columnspan=2, sticky="ew", padx=20, pady=(0, 8))
            r += 2

        def field(label, key, secret=False):
            nonlocal r
            ttk.Label(card, text=label, style="Field.TLabel").grid(
                row=r, column=0, sticky="w", padx=20, pady=5)
            var = tk.StringVar()
            ent = ttk.Entry(card, textvariable=var, width=56, show="*" if secret else "")
            ent.grid(row=r, column=1, sticky="ew", padx=(10, 20), pady=5)
            self.setting_vars[key] = var
            self.setting_entries[key] = ent
            r += 1

        section(t("section.local"))
        field(t("field.base_url"), "LOCAL_BASE_URL")
        field(t("field.model"), "LOCAL_MODEL")
        field(t("field.api_key"), "LOCAL_API_KEY", secret=True)
        field(t("field.temperature"), "LOCAL_TEMPERATURE")
        field(t("field.max_tokens"), "LOCAL_MAX_TOKENS")
        field(t("field.timeout"), "LOCAL_TIMEOUT")
        section(t("section.cloud"))
        field(t("field.base_url"), "DATA_BASE_URL")
        field(t("field.model"), "DATA_MODEL")
        field(t("field.api_key"), "DASHSCOPE_API_KEY", secret=True)
        show = tk.BooleanVar(value=False)
        def toggle():
            for k in ("LOCAL_API_KEY", "DASHSCOPE_API_KEY"):
                self.setting_entries[k].configure(show="" if show.get() else "*")
        ttk.Checkbutton(card, text=t("show.key"), variable=show,
                        command=toggle).grid(row=r, column=0, sticky="w", padx=20, pady=8)
        r += 1
        self._btn(card, t("save.apply"), self._save_settings, kind="accent",
                  parent_bg=CARD, radius=11, padx=20, pady=9,
                  font=("PingFang SC", 11, "bold")).grid(
            row=r, column=0, columnspan=2, sticky="e", padx=20, pady=(4, 18))
        card.columnconfigure(1, weight=1)

    # ---------------- 日志 ----------------
    def _build_audit_tab(self, tab: tk.Frame):
        bar = tk.Frame(tab, bg=CARD)
        bar.pack(side="top", fill="x", pady=(12, 8))
        tk.Label(bar, text=t("logs.title"), bg=CARD, fg=NAVY,
                 font=("PingFang SC", 15, "bold")).pack(side="left", padx=14, pady=10)
        self.chain_lbl = RoundWidget(bar, "", fill="#E3F6F3", fg=CYAN_DARK,
                                     parent_bg=CARD, radius=12, padx=12, pady=7,
                                     font=("PingFang SC", 9, "bold"))
        self.chain_lbl.pack(side="left", padx=10)
        self._btn(bar, t("refresh"), self._render_audit, parent_bg=CARD,
                  radius=10, padx=14).pack(side="right", padx=(4, 12), pady=8)
        self._btn(bar, t("export"), self._export_log, parent_bg=CARD,
                  radius=10, padx=14).pack(side="right", padx=4, pady=8)

        # 分类过滤条
        filt = tk.Frame(tab, bg=CARD)
        filt.pack(side="top", fill="x", padx=14)
        tk.Label(filt, text=t("filter"), bg=CARD, fg=MUTED,
                 font=("PingFang SC", 9)).pack(side="left", padx=(0, 8))
        self.log_filter = "all"
        self.log_filter_btns: dict[str, RoundWidget] = {}
        for key in ("all", *LOG_CATEGORY_COLORS):
            name = t("all") if key == "all" else log_category_name(key)
            self.log_filter_btns[key] = self._btn(
                filt, name, lambda k=key: self._set_log_filter(k),
                parent_bg=CARD, radius=9, padx=11, pady=5,
                font=("PingFang SC", 9), width=54)
            self.log_filter_btns[key].pack(side="left", padx=2, pady=(0, 6))
        self._set_log_filter("all", render=False)

        card = tk.Frame(tab, bg=CARD)
        card.pack(fill="both", expand=True, padx=14, pady=(2, 6))
        self.audit_view = scrolledtext.ScrolledText(
            card, wrap="word", font=("PingFang SC", 11), bg=CARD, fg=TEXT,
            relief="flat", borderwidth=0, padx=6, pady=6, spacing1=1, spacing3=3)
        self.audit_view.pack(fill="both", expand=True)
        # 事件徽标（彩色小标签）+ 正文 + 时间 + 交替行底色
        for key, (fg, bg) in LOG_CATEGORY_COLORS.items():
            self.audit_view.tag_configure(
                f"badge_{key}", foreground=fg, background=bg,
                font=("PingFang SC", 9, "bold"), borderwidth=0,
                lmargin1=14, lmargin2=14, rmargin=10)
        self.audit_view.tag_configure("log_time", foreground=MUTED,
                                      font=("Menlo", 9))
        self.audit_view.tag_configure("log_detail", foreground=TEXT,
                                      lmargin1=42, lmargin2=42, rmargin=14)
        self.audit_view.tag_configure("log_odd", background="#F8FBFD")
        self.audit_view.tag_configure("log_even", background=CARD)
        self.audit_view.configure(state="disabled")

    # ---------------- 提示 / 确认 ----------------
    def _toast(self, text, error=False):
        self._toast_seq += 1
        seq = self._toast_seq
        self.toast_lbl.configure(text=text, fg="#C0392B" if error else MUTED)
        self.root.after(5000, lambda: self._clear_toast(seq))

    def _clear_toast(self, seq):
        if seq == self._toast_seq:
            self.toast_lbl.configure(text="", fg=MUTED)

    def _confirm(self, text, action):
        self._pending_action = action
        self.confirm_lbl.configure(text=text)
        self.confirm_bar.pack(side="bottom", fill="x", before=self.toast_lbl)

    def _hide_confirm(self):
        self._pending_action = None
        self.confirm_bar.pack_forget()

    def _confirm_yes(self):
        action = self._pending_action
        self._hide_confirm()
        if action:
            action()

    def _busy_guard(self):
        if self.busy:
            self._toast(t("busy"), error=True)
            return True
        return False

    # ---------------- 状态 ----------------
    def _update_model_status(self):
        cfg = self.agent.cfg
        self.local_status.set_text(f"●  {t('local')}  {cfg.model}")
        ok = self.agent.bridge.llm is not None
        self.cloud_status.set_text(f"●  {t('cloud')}  {t('configured') if ok else t('not_configured')}")
        self.cloud_status.set_colors(fg=CYAN if ok else "#7E94AC")

    def _refresh_sessions(self):
        self._setting_sessions = True
        try:
            metas = sorted(self.agent.list_sessions(),
                           key=lambda s: s.get("created_at", ""))
            self.session_sids = [m["id"] for m in metas]
            self.session_list.delete(0, "end")
            for m in metas:
                self.session_list.insert(
                    "end", f"  {m.get('title', t('session.default'))}  {t('session.msg_count', n=m.get('message_count', 0))}")
            active = self.agent.active_session_id()
            if active in self.session_sids:
                idx = self.session_sids.index(active)
                self.session_list.selection_clear(0, "end")
                self.session_list.selection_set(idx)
                self.session_list.see(idx)
            title = next((m.get("title", t("session.default")) for m in metas
                          if m["id"] == active), t("session.default"))
            self.session_count.configure(text=t("session.count", n=len(metas)))
            self.header_session.configure(text=title)
        finally:
            self._setting_sessions = False

    def _ensure_chat_visible(self):
        self.welcome.place_forget()
        self.chat_wrap.place(relx=0, rely=0, relwidth=1, relheight=1)

    def _reload_chat(self):
        msgs = list(getattr(self.agent, "history", []))
        if not msgs:
            self.chat_wrap.place_forget()
            self.welcome.place(relx=0, rely=0, relwidth=1, relheight=1)
            return
        self._ensure_chat_visible()
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        for m in msgs:
            ts = (getattr(m, "additional_kwargs", {}) or {}).get("ts", "")
            role = {"human": t("you"), "ai": t("agent"), "tool": "tool",
                    "system": "system"}.get(getattr(m, "type", ""), getattr(m, "type", "?"))
            text = _content_text(m)[:4000]
            calls = getattr(m, "tool_calls", None) or []
            if calls:
                summary = "; ".join(
                    f"{c.get('name', '?')}({json.dumps(c.get('args', {}), ensure_ascii=False)[:120]})"
                    for c in calls if isinstance(c, dict))
                text = (t("tool.calls", summary=summary) + "\n" + text if text else t("tool.calls", summary=summary))
            self._append_chat_msg(role, text, ts)
        self.chat.see("end")
        self.chat.configure(state="disabled")

    def _append_text(self, widget, text):
        widget.configure(state="normal")
        widget.insert("end", text)
        widget.see("end")
        widget.configure(state="disabled")

    def _thumb(self, path: Path):
        """生成图片缩略图 PhotoImage（缓存，保持引用）。"""
        try:
            key = f"{path}|{path.stat().st_mtime_ns}"
            if key in self._thumb_cache:
                return self._thumb_cache[key]
            from PIL import Image
            im = Image.open(path)
            im.thumbnail((360, 240), Image.LANCZOS)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            out = Path(tempfile.mkdtemp(prefix="lh_thumb_")) / "thumb.png"
            im.save(out, "PNG")
            photo = tk.PhotoImage(file=str(out))
            self._thumb_cache[key] = photo
            return photo
        except Exception:
            return None

    def _render_image_previews(self, text: str):
        """在对话里内联显示媒体：图片缩略图 / 视频标签，点击打开。"""
        for p in file_bridge.find_media_paths(self.ws, text):
            tag = f"img_{abs(hash(str(p)))}"
            self.chat.insert("end", "\n", "system")
            if p.suffix.lower() in file_bridge.VIDEO_EXT:
                # 视频无法用 PIL 抽帧，显示可点击的文件标签
                self.chat.insert("end", "  " + t("video.chip", name=p.name) + "  ", tag)
                self.chat.tag_configure(tag, foreground="#1B6FA8",
                                        background="#E7F2FB",
                                        font=("PingFang SC", 10, "bold"))
            else:
                photo = self._thumb(p)
                if photo is None:
                    continue
                self.chat.image_create("end", image=photo, padx=14, pady=4)
            self.chat.tag_add(tag, "end-2c", "end-1c")
            self.chat.tag_bind(tag, "<Button-1>",
                               lambda e, path=p: _open_path(path))
            # 右键直接另存这个媒体到本机，不必去「产物另存为」里翻找
            self.chat.tag_bind(tag, "<Button-3>",
                               lambda e, path=p: self._save_media(path))

    def _append_chat_msg(self, role, text, ts=""):
        self._ensure_chat_visible()
        meta = {t("you"): "meta_you", t("agent"): "meta_agent"}.get(role, "system")
        body = {t("you"): "you", t("agent"): "agent"}.get(role, "system")
        self.chat.configure(state="normal")
        self.chat.insert("end", f"\n[{ts}] " if ts else "\n", "system")
        self.chat.insert("end", f"【{role}】 ", meta)
        self.chat.insert("end", str(text), body)
        self._render_image_previews(str(text))
        self.chat.see("end")
        self.chat.configure(state="disabled")

    # ---------------- 文件桥 ----------------
    def _upload_files(self):
        paths = filedialog.askopenfilenames(title=t("dlg.upload"),
                                            parent=self.root)
        if not paths:
            return
        try:
            items = file_bridge.upload_files(self.ws, list(paths),
                                             audit=self.agent.audit)
        except Exception as e:
            self._toast(t("toast.upload_fail", e=f"{type(e).__name__}: {str(e)[:120]}"), error=True)
            return
        if not items:
            self._toast(t("toast.no_files"), error=True)
            return
        refs = "\n".join(f"`{i['path']}`" for i in items)
        cur = self.entry.get("1.0", "end").strip()
        if cur and cur != t("entry.placeholder"):
            self.entry.delete("1.0", "end")
            self.entry.insert("1.0", cur + "\n" + refs)
        else:
            self.entry.delete("1.0", "end")
            self.entry.insert("1.0", t("toast.files_insert") + refs)
        self.entry.configure(fg=TEXT)
        self._append_chat_msg(t("you"), t("toast.uploaded_inline", n=len(items)) + refs)
        self._render_audit()
        self._toast(t("toast.uploaded", n=len(items)))

    def _save_media(self, path: Path):
        """把对话里点中的某个媒体另存到本机。"""
        try:
            rel = str(Path(path).resolve().relative_to(self.ws.resolve()))
        except Exception:
            self._toast(t("toast.only_workspace"), error=True)
            return
        dest = filedialog.asksaveasfilename(
            title=t("dlg.save_media"), initialfile=Path(path).name,
            defaultextension=Path(path).suffix, parent=self.root)
        if not dest:
            return
        r = file_bridge.save_artifact(self.ws, rel, dest, audit=self.agent.audit)
        self._toast(t("toast.saved") if r["ok"] else t("toast.save_fail", e=r.get("error", "")),
                    error=not r["ok"])
        if r["ok"]:
            self._render_audit()

    def _save_artifact(self):
        items = file_bridge.list_artifacts(self.ws)
        if not items:
            self._toast(t("toast.no_artifacts"), error=True)
            return
        # 用原生对话框选产物（默认定位到 workspace）
        src = filedialog.askopenfilename(
            title=t("dlg.save_artifact_src"), initialdir=str(self.ws / "workspace"),
            parent=self.root)
        if not src:
            return
        try:
            rel = str(Path(src).resolve().relative_to(self.ws.resolve()))
        except Exception:
            self._toast(t("toast.only_artifacts"), error=True)
            return
        dest = filedialog.asksaveasfilename(
            title=t("dlg.save_artifact_dst"), initialfile=Path(src).name,
            defaultextension=Path(src).suffix, parent=self.root)
        if not dest:
            return
        r = file_bridge.save_artifact(self.ws, rel, dest, audit=self.agent.audit)
        if not r["ok"]:
            self._toast(t("toast.save_fail", e=r["error"]), error=True)
            return
        self._render_audit()
        self._toast(t("toast.saved_to", p=dest))

    def _set_log_filter(self, key: str, render: bool = True):
        self.log_filter = key
        for k, btn in getattr(self, "log_filter_btns", {}).items():
            on = (k == key)
            btn.set_colors(fill=CYAN if on else "#EAF0F7",
                           fg=NAVY_DEEP if on else NAVY)
        if render:
            self._render_audit()

    def _render_audit(self):
        events = self.agent.audit_events(300)
        v = self.agent.verify_audit()
        ok = v.get("ok")
        self.chain_lbl.set_text(t("chain.ok", n=v.get("count", 0)) if ok else t("chain.fail"))
        self.chain_lbl.set_colors(fill="#E3F6F3" if ok else "#FDECEA",
                                  fg=CYAN_DARK if ok else "#C0392B")
        shown = [e for e in events
                 if self.log_filter == "all" or _log_category(e) == self.log_filter]
        self.audit_view.configure(state="normal")
        self.audit_view.delete("1.0", "end")
        for i, e in enumerate(shown):
            cat = _log_category(e)
            row_tag = "log_odd" if i % 2 else "log_even"
            self.audit_view.insert("end", " ", row_tag)
            self.audit_view.insert("end", f"{e.get('ts_local', '')}  ", "log_time")
            badge = event_label(str(e.get("event", "")))
            if not badge:
                badge = log_category_name(cat)
            self.audit_view.insert("end", f" {badge} ", f"badge_{cat}")
            detail = _audit_parts(e) or t("no.detail")
            self.audit_view.insert("end", "\n", row_tag)
            self.audit_view.insert("end", detail + "\n", "log_detail")
        if not shown:
            self.audit_view.insert(
                "end", t("no.events") + "\n", "log_time")
        self.audit_view.see("end")
        self.audit_view.configure(state="disabled")

    def _export_log(self):
        path = filedialog.asksaveasfilename(
            title=t("log.export"), defaultextension=".txt",
            filetypes=[(t("filetype.text"), "*.txt"), ("All", "*.*")], parent=self.root)
        if not path:
            return
        try:
            lines = []
            for e in self.agent.audit_events(2000):
                lines.append(f"[{e.get('seq', '?')}] {e.get('ts_local', '')}  "
                             f"{_format_audit(e)}")
            Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.agent.audit.log("log.export", actor="user",
                                 data={"count": len(lines)})
            self._toast(t("toast.exported", n=len(lines)))
        except Exception as e:
            self._toast(t("toast.export_fail", e=f"{type(e).__name__}: {str(e)[:120]}"), error=True)

    # ---------------- 会话 ----------------
    def _on_session_selected(self, event=None):
        if self._setting_sessions:
            return
        if self._busy_guard():
            self._refresh_sessions()
            return
        sel = self.session_list.curselection()
        if not sel:
            return
        sid = self.session_sids[sel[0]] if sel[0] < len(self.session_sids) else None
        if not sid or sid == self.agent.active_session_id():
            return
        self.agent.switch_session(sid)
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._toast(t("toast.switched"))

    def _start_rename(self):
        if self._busy_guard():
            return
        sid = self.agent.active_session_id()
        if not sid:
            return
        meta = next((m for m in self.agent.list_sessions() if m["id"] == sid), None)
        self.rename_var.set(meta.get("title", t("session.default")) if meta else t("session.default"))
        self.rename_bar.pack(side="top", fill="x")
        self.rename_entry.focus_set()
        self.rename_entry.select_range(0, "end")

    def _cancel_rename(self):
        self.rename_bar.pack_forget()

    def _commit_rename(self):
        title = self.rename_var.get().strip()
        self.rename_bar.pack_forget()
        if not title:
            return
        if self.agent.rename_session(title):
            self._refresh_sessions()
            self._render_audit()
            self._toast(t("toast.renamed", t=title[:20]))

    def _new_session(self):
        if self._busy_guard():
            return
        self.agent.new_session()
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._toast(t("toast.created"))

    def _delete_session(self):
        if self._busy_guard():
            return
        sid = self.agent.active_session_id()
        if sid:
            self._confirm(t("confirm.delete_session", t=self.header_session.cget("text")),
                          lambda: self._do_delete(sid))

    def _do_delete(self, sid):
        self.agent.delete_session(sid)
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._toast(t("toast.deleted"))

    def _clear(self):
        if self._busy_guard():
            return
        sid = self.agent.active_session_id()
        if sid:
            self._confirm(t("confirm.clear"), lambda: self._do_clear(sid))

    def _do_clear(self, sid):
        self.agent.clear_history()
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._toast(t("toast.cleared"))

    # ---------------- 技能 ----------------
    def _refresh_skills(self):
        self.skill_tree.delete(*self.skill_tree.get_children())
        for i, s in enumerate(skill_manager.list_skills(self.ws)):
            self.skill_tree.insert(
                "", "end", iid=s["dir_name"], tags=("odd" if i % 2 else "even",),
                values=(s["name"], s.get("author", ""), s["description"][:100],
                        t("trusted") if s["trusted"] else t("untrusted"), s["dir_name"]))

    def _skill_selected(self, event=None):
        sel = self.skill_tree.selection()
        if not sel:
            return
        text = skill_manager.read_skill(self.ws, sel[0]) or t("skill.read_fail")
        self.skill_view.configure(state="normal")
        self.skill_view.delete("1.0", "end")
        self.skill_view.insert("end", text[:40000])
        self.skill_view.configure(state="disabled")

    def _skill_row(self):
        sel = self.skill_tree.selection()
        if not sel:
            self._toast(t("toast.skill_select"), error=True)
            return None
        for s in skill_manager.list_skills(self.ws):
            if s["dir_name"] == sel[0]:
                return s
        return None

    def _skill_import(self):
        if self._busy_guard():
            return
        src = filedialog.askdirectory(title=t("dlg.skill_dir"), parent=self.root)
        if not src:
            src = filedialog.askopenfilename(
                title=t("dlg.skill_file"),
                filetypes=[("Markdown", "*.md"), ("All", "*.*")], parent=self.root)
        if not src:
            return
        r = skill_manager.import_skill(self.ws, Path(src), audit=self.agent.audit)
        if not r["ok"]:
            self._toast(t("toast.skill_import_fail", e=r["error"]), error=True)
        else:
            self._refresh_skills()
            self._render_audit()
            self._toast(t("toast.skill_imported", n=r["name"]))

    def _skill_trust(self):
        s = self._skill_row()
        if not s:
            return
        want = not s["trusted"]
        self._confirm(t("confirm.trust", n=s["name"], t=t("trusted") if want else t("untrusted")),
                      lambda: self._do_trust(s["dir_name"], want))

    def _do_trust(self, name, want):
        skill_manager.set_trusted(self.ws, name, want, audit=self.agent.audit)
        self._refresh_skills()
        self._render_audit()
        self._toast(t("toast.skill_trust", n=name, t=t("trusted") if want else t("untrusted")))

    def _skill_delete(self):
        s = self._skill_row()
        if not s:
            return
        self._confirm(t("confirm.skill_delete", n=s["name"]),
                      lambda: self._do_skill_delete(s["dir_name"]))

    def _do_skill_delete(self, name):
        r = skill_manager.remove_skill(self.ws, name, audit=self.agent.audit)
        if not r["ok"]:
            self._toast(t("toast.skill_delete_fail", e=r["error"]), error=True)
            return
        self._refresh_skills()
        self._render_audit()
        self._toast(t("toast.skill_deleted", n=name))

    def _skill_open_dir(self):
        _open_path(self.ws / "skills")

    # ---------------- 设置 ----------------
    def _load_settings(self):
        vals = config_store.read_values(self.env_path)
        for k, var in self.setting_vars.items():
            var.set(vals.get(k, config_store.DEFAULTS[k]))

    def _save_settings(self):
        if self._busy_guard():
            return
        new = {k: self.setting_vars[k].get().strip() for k in config_store.DEFAULTS}
        if not new["LOCAL_BASE_URL"] or not new["LOCAL_MODEL"]:
            self._toast(t("toast.config_empty"), error=True)
            return
        try:
            path = config_store.save_values(new, self.env_path)
            self.agent.apply_local_config(config_store.local_config(new))
            self.agent.apply_cloud_config(config_store.build_cloud(new))
        except Exception as e:
            self._toast(t("toast.config_fail", e=f"{type(e).__name__}: {str(e)[:160]}"), error=True)
            return
        self._update_model_status()
        self._render_audit()
        self._toast(t("toast.config_ok", p=path))

    # ---------------- 输入 / 聊天 ----------------
    def _entry_focus_in(self, event=None):
        if self.entry.get("1.0", "end").strip() == t("entry.placeholder"):
            self.entry.delete("1.0", "end")
            self.entry.configure(fg=TEXT)

    def _entry_focus_out(self, event=None):
        if not self.entry.get("1.0", "end").strip():
            self.entry.insert("1.0", t("entry.placeholder"))
            self.entry.configure(fg=MUTED)

    def _on_return(self, event):
        if event.state & 0x1:
            return None
        self._send()
        return "break"

    def _send(self):
        if self.busy:
            return
        text = self.entry.get("1.0", "end").strip()
        if not text or text == t("entry.placeholder"):
            return
        self.entry.delete("1.0", "end")
        self._append_chat_msg(t("you"), text)
        # 从消息里提取图片/视频路径：多模态模型直接看，纯文本模型自动降级为路径文字
        images = file_bridge.find_media_paths(self.ws, text)
        self.busy = True
        self.send_btn.set_enabled(False)
        threading.Thread(target=self._worker, args=(text, images), daemon=True).start()

    def _worker(self, text, images=None):
        def progress(s):
            self.q.put(("log", s))
        try:
            ans = self.agent.chat(text, on_progress=progress, images=images)
            self.q.put(("answer", ans))
        except Exception as e:
            self.q.put(("answer", f"[error] {type(e).__name__}: {str(e)[:200]}"))
        finally:
            self.q.put(("done", ""))

    def _poll(self):
        self._poll_tick = getattr(self, "_poll_tick", 0) + 1
        if not self.busy and self._poll_tick % 20 == 0:
            self._refresh_sessions()
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    pass
                elif kind == "answer":
                    self._append_chat_msg("agent", payload)
                elif kind == "done":
                    self.busy = False
                    self.send_btn.set_enabled(True)
                    self._refresh_sessions()
                    self._render_audit()
        except queue.Empty:
            pass
        self.root.after(100, self._poll)


def main(splash=None):
    ap = argparse.ArgumentParser(description="Local Harness GUI")
    ap.add_argument("--workspace", default=str(default_workspace()))
    ap.add_argument("--model", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--env", default=None)
    args = ap.parse_args()

    # 打包后默认 env 指向用户数据目录；显式 --env 仍优先
    if args.env is None:
        args.env = str(config_store.env_path())
        # 确保文件存在（空文件），i18n/配置读写才有落点
        ep = Path(args.env)
        if not ep.exists():
            try:
                ep.parent.mkdir(parents=True, exist_ok=True)
                ep.write_text("", encoding="utf-8")
                ep.chmod(0o600)
            except Exception:
                pass

    ws = init_workspace(args.workspace)
    for sub in SUBDIRS:
        (ws / sub).mkdir(exist_ok=True)
    cfg = runtime_config(args.env)
    if args.model:
        cfg.model = args.model
    if args.base_url:
        cfg.base_url = args.base_url
    cloud = build_cloud_llm(args.env)

    q: queue.Queue = queue.Queue()
    agent = Agent(ws, cfg, cloud_llm=cloud, on_log=lambda s: q.put(("log", s)))
    if splash is not None:
        root = splash
        for w in list(root.winfo_children()):
            w.destroy()
        root.overrideredirect(False)
        root.configure(bg=BG)
    else:
        root = tk.Tk()
    app = HarnessGUI(root, agent, ws, env_path=args.env)
    app.q = q
    root.lift()
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.mainloop()


if __name__ == "__main__":
    main()
