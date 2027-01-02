"""
harness_gui.py — 单窗口图形前端（tkinter，Mac 自带）

启动：./start.command / ./start.sh / start.bat（先跑 splash.py，再加载 agent）
所有按钮 / 状态卡 / 徽标都是自绘圆角 Canvas，不依赖系统主题。
"""

from __future__ import annotations

import os
import sys
import re
import json
import math
import html
import tempfile
import time
import argparse
import threading
import queue
from collections import deque
import subprocess
import webbrowser
import tkinter as tk
from tkinter import ttk, scrolledtext, filedialog, simpledialog, messagebox, font as tkfont
from pathlib import Path

from harness_core import (
    init_workspace, default_workspace, Agent, build_cloud_llm, runtime_config, SUBDIRS,
    ChatCancelled, strip_timeline_prefix, _binary_format, context_settings,
)
import config_store
import error_log
import font_manager
import app_meta
import app_cleanup
import updater
import sandbox
import backends as _backends
import backend_guide
import session_portability
import skill_manager
import tts
import media_gen
import ui_prefs
import file_bridge
import md_render
import rich_render

# 拖放文件支持（import 时 tkinterdnd2 自动给 BaseWidget 打上所需方法）
try:
    import tkinterdnd2
    _DND_AVAILABLE = True
except Exception:
    _DND_AVAILABLE = False
import theme
import i18n
from i18n import t

# 界面字体：按平台默认 + 运行期在已创建的 Tk root 上挑系统真实存在的字体。
# PingFang SC 仅 macOS 自带；Windows 用微软雅黑；Linux 常见 Noto Sans CJK / 文泉驿。
if sys.platform == "darwin":
    UI_FONT = "PingFang SC"
elif sys.platform == "win32":
    UI_FONT = "Microsoft YaHei"
else:
    UI_FONT = "Noto Sans CJK SC"


def _detect_ui_font(root) -> str:
    """在已创建的 Tk root 上挑一个真实安装的界面字体（避免缺字体回退到方块）。"""
    order = [UI_FONT, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC",
             "Noto Sans SC", "Source Han Sans SC", "WenQuanYi Micro Hei",
             "Hiragino Sans GB", "Arial Unicode MS"]
    try:
        fams = set(tkfont.families(root))
        for name in order:
            if name in fams:
                return name
    except Exception as e:
        error_log.swallow("harness_gui._detect_ui_font", e)
    return UI_FONT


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
# 由主题系统覆盖上面这些常量 + 注入语义色（SIDE_BG / TAB_BG / CHAT_* 等）
theme.apply(globals())

import app_paths
ASSETS = app_paths.resource("assets")

# 复选框 indicator：clam 默认在选中时画 "×"，换成对勾。用 Pillow 自绘，
# 跨平台一致（aqua 主题 Windows/Linux 没有），且随主题色高亮。
# 按 root 缓存 PhotoImage 并保持引用，防止被 GC 后图标变空白。
_CHECK_MARK_CACHE: dict = {}

def _check_mark_images(root):
    """返回 (选中, 未选中) 两张对勾图标 PhotoImage，按 root 缓存防 GC。"""
    key = id(root)
    if key in _CHECK_MARK_CACHE:
        return _CHECK_MARK_CACHE[key]
    from PIL import Image, ImageDraw, ImageTk
    sz = 16

    def _draw(checked: bool):
        im = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        if checked:
            d.rounded_rectangle((1, 1, sz - 2, sz - 2), radius=3, fill=CYAN_DARK)
            d.line([(4, 8), (7, 11), (12, 5)], fill="#FFFFFF", width=2)
        else:
            d.rounded_rectangle((2, 2, sz - 3, sz - 3), radius=3,
                                outline=MUTED, width=2)
        return ImageTk.PhotoImage(im)

    pair = (_draw(True), _draw(False))
    _CHECK_MARK_CACHE[key] = pair
    return pair


CHAT_PAGE_SIZE = 30       # 首屏/每次“加载更早”渲染的消息数
CHAT_RENDER_BATCH = 8     # 每次 after 回调最多渲染几条，避免一次性卡住
# ▸ 在 PingFang 里比 ▾ 窄 1px；用 hair space 补齐，展开/收起时整行不横移。
TOOL_ARROW_CLOSED = "▸\u200a"
TOOL_ARROW_OPEN = "▾"


def _short(sid: str | None) -> str:
    return (sid or "")[-8:]


def _content_text(m) -> str:
    c = getattr(m, "content", "")
    if isinstance(c, list):
        c = "".join(b.get("text", "") for b in c if isinstance(b, dict))
    return str(c)


def _tool_summary(text: str, limit: int = 90) -> str:
    """把工具消息（可能是一大坨 JSON/正文）压成一行人类可读摘要。"""
    import re as _re
    s = (text or "").strip()
    if not s:
        return t("tool.call")
    # 无信息量的结果：统一成一句，别显示孤零零的 "ok"
    if s.lower() in ("ok", "success", "done", "true", "完成"):
        return "✓ " + t("tool.done")
    # 优先从 "调用工具: read_file(...)" / "Tool calls: read_file(...)" 里提工具名
    m = _re.search(r"(?:调用工具|Tool calls?)\s*[:：]\s*([\w.]+)", s)
    if m:
        name = m.group(1)
        # 多个工具名（逗号分隔）也一并保留
        rest = s[m.end():].strip(" ,，()（）")
        if rest and _re.match(r"^[\w.,\s]+$", rest):
            name += ", " + rest.strip()
        return f"⚙ {name}"
    # 直接是工具结果的 JSON：取首个 key 或压成短文本
    if s.startswith("{"):
        km = _re.match(r'\{\s*"?([\w.]+)"?\s*[:：]', s)
        if km:
            key = km.group(1)
            return f"⚙ {key}" if not s.startswith('{"path"') else f"⚙ read_file · {key}"
    # 其它：压成单行
    s = " ".join(s.split())
    return s if len(s) <= limit else s[:limit] + "…"


def _tool_call_preview(args, limit: int = 160) -> str:
    """把工具参数压成一行，显示调用了什么、带关键参数，不铺开大段正文。"""
    if not isinstance(args, dict):
        return str(args)[:limit]
    parts = []
    for key, value in args.items():
        if key in ("content", "code", "spec", "old", "new"):
            n = len(value) if isinstance(value, str) else len(str(value))
            parts.append(f"{key}=<{n} chars>")
        elif isinstance(value, (dict, list)):
            s = json.dumps(value, ensure_ascii=False)
            parts.append(f"{key}={s[:50]}")
        else:
            s = " ".join(str(value).split())
            parts.append(f"{key}={s[:70]}")
    return ", ".join(parts)[:limit]


def _table_cell_text(cell: str) -> str:
    """表格单元格：去掉行内 markdown 标记，保留可读文字。"""
    s = str(cell or "")
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = s.replace("**", "").replace("__", "").replace("~~", "")
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", s)
    s = s.replace("`", "")
    return html.unescape(s).strip()


def _human_bytes(n: int) -> str:
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _tool_result_summary(text: str, limit: int = 90) -> str:
    """把工具结果压成有信息量的一行：路径、数量、大小，而不是只显示 ok。"""
    raw = str(text or "").strip()
    if not raw:
        return t("tool.done")
    try:
        obj = json.loads(raw)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        if obj.get("ok") is False or obj.get("error"):
            err = str(obj.get("error") or t("tool.failed"))
            msg = " ".join(err.split())[:limit]
            return t("tool.failed_prefix", msg=msg)
        bits = []
        path = obj.get("path")
        if path:
            bits.append(Path(str(path)).name or str(path))
        for key, label in (("items", t("tool.items")), ("hits", t("tool.hits")),
                           ("matches", t("tool.matches")), ("rows", t("tool.rows"))):
            val = obj.get(key)
            if isinstance(val, list):
                bits.append(f"{len(val)} {label}")
        if isinstance(obj.get("bytes"), int):
            bits.append(_human_bytes(obj["bytes"]))
        elif isinstance(obj.get("content"), str):
            bits.append(_human_bytes(len(obj["content"].encode())))
        if isinstance(obj.get("returncode"), int):
            bits.append(f"rc={obj['returncode']}")
        out = obj.get("output") or obj.get("stdout")
        if isinstance(out, str) and out.strip():
            bits.append(" ".join(out.split())[:40])
        return " · ".join(bits)[:limit] if bits else t("tool.done")
    if isinstance(obj, list):
        return f"{len(obj)} {t('tool.items')}"
    return " ".join(raw.split())[:limit]


def _tool_status(result: str | None) -> str:
    if result is None:
        return t("tool.waiting")
    summary = _tool_result_summary(result)
    return summary if summary.startswith(t("tool.failed")) else "✓ " + summary


def _looks_unreadable_text(text: str) -> bool:
    if not text:
        return False
    if "\x00" in text:
        return True
    sample = text[:4096]
    bad = sum(1 for ch in sample
              if (ord(ch) < 32 and ch not in "\n\r\t") or ch == "\ufffd")
    return bad >= 8 and bad / max(1, len(sample)) > 0.02


def _display_text(value, limit: int = 400, path: str = "") -> str:
    """工具详情用：控制字符可见化，长文本/二进制只显示摘要，不铺原始 JSON。"""
    s = str(value if value is not None else "")
    if _looks_unreadable_text(s):
        return t("tool.unreadable", n=len(s), fmt=_binary_format(s, path))
    out = []
    for ch in s:
        o = ord(ch)
        if ch in "\n\t":
            out.append(ch)
        elif o < 32 or o == 127:
            out.append(f"\\x{o:02x}")
        else:
            out.append(ch)
    s = "".join(out)
    if len(s) > limit:
        s = s[:limit] + t("tool.truncated_chars", n=len(s) - limit)
    return s


def _fmt_value(value, limit: int = 300) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}: {_fmt_value(v, max(80, limit // 2))}"
                               for k, v in list(value.items())[:8]) + "}"
    if isinstance(value, list):
        head = ", ".join(_fmt_value(v, max(60, limit // 2)) for v in value[:6])
        more = f" …(+{len(value) - 6})" if len(value) > 6 else ""
        return t("tool.items_count", n=len(value)) + f" {head}{more}"
    if isinstance(value, str):
        return _display_text(value, limit)
    return json.dumps(value, ensure_ascii=False) if value is not None else "null"


def _fmt_args(args) -> str:
    if not args:
        return t("tool.none")
    if not isinstance(args, dict):
        return _fmt_value(args, 1200)
    lines = []
    apath = str(args.get("path") or args.get("file") or "")
    for k, v in args.items():
        if k in ("content", "text", "old", "new", "spec", "code", "script"):
            lines.append(f"{k}: {_display_text(v, 300, apath)}")
        else:
            lines.append(f"{k}: {_fmt_value(v, 400)}")
    return "\n".join(lines)


def _fmt_tool_result(result) -> str:
    raw = str(result or "")
    try:
        obj = json.loads(raw)
    except Exception:
        return _display_text(raw, 5000)
    if isinstance(obj, list):
        return t("tool.items_count", n=len(obj)) + "\n" + "\n".join(
            f"  {i + 1}. {_fmt_value(v, 400)}" for i, v in enumerate(obj[:20]))
    if not isinstance(obj, dict):
        return _display_text(obj, 5000)
    rpath = str(obj.get("path") or obj.get("file") or obj.get("url") or "")
    lines = []
    for k, v in obj.items():
        if k == "hits" and isinstance(v, list):
            lines.append(f"hits: {len(v)}")
            for i, h in enumerate(v[:20], 1):
                if isinstance(h, dict):
                    loc = _display_text(h.get("file", ""), 120)
                    if h.get("line") is not None:
                        loc += f":{h.get('line')}"
                    lines.append(f"  {i}. {loc}  {_display_text(h.get('text', ''), 160, str(h.get('file', '')))}")
                else:
                    lines.append(f"  {i}. {_fmt_value(h, 300)}")
            if len(v) > 20:
                lines.append(t("tool.more_hits", n=len(v) - 20))
        elif k == "items" and isinstance(v, list):
            lines.append(f"items: {len(v)}")
            for i, it in enumerate(v[:30], 1):
                lines.append(f"  {i}. {_fmt_value(it, 240)}")
            if len(v) > 30:
                lines.append(t("tool.more_items", n=len(v) - 30))
        elif k in ("content", "text") and isinstance(v, str):
            lines.append(f"{k}: {_display_text(v, 600, rpath)}")
        elif k in ("output", "stdout", "stderr", "error") and isinstance(v, str):
            lines.append(f"{k}: {_display_text(v, 800, rpath)}")
        else:
            lines.append(f"{k}: {_fmt_value(v, 400)}")
    return "\n".join(lines)


def _tool_detail_text(args, result: str | None, limit: int = 6000) -> str:
    """折叠块展开后的审计视图：参数 + 结果，结构化、转义控制字符，不铺原始 JSON。"""
    args_s = _fmt_args(args)
    result_s = t("tool.not_returned") if result is None else _fmt_tool_result(result)
    text = f"args\n{args_s}\n\nresult\n{result_s}"
    if len(text) > limit:
        text = text[:limit] + t("tool.detail_truncated")
    return text


def _nav_summary_text(text: str, limit: int = 12) -> str:
    """历史指令列表的短标题：取首行、去掉路径/代码块尾巴，避免与正文撞脸。"""
    import re as _re
    s = (text or "").strip()
    first = s.splitlines()[0].strip() if s else ""
    # 去掉 `workspace/...`、纯路径、代码块等尾巴
    first = _re.sub(r"`[^`]*`", "", first).strip()
    first = _re.split(r"\s*workspace[/\\]", first)[0].strip()
    first = _re.sub(r"\s+", " ", first).strip(" ，,。.;；:：")
    if not first:
        first = s.splitlines()[0].strip() if s else "…"
    first = " ".join(first.split())
    return (first[:limit] + "…") if len(first) > limit else (first or "…")


def _open_path(p: Path):
    try:
        webbrowser.open(p.resolve().as_uri())
        return
    except Exception as e:
        error_log.swallow("harness_gui._open_path", e)
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", str(p)], check=False)
        elif sys.platform == "win32":
            os.startfile(str(p))  # type: ignore[attr-defined]
        else:
            subprocess.run(["xdg-open", str(p)], check=False)
    except Exception as e:
        error_log.swallow("harness_gui._open_path", e)


def _round_points(x1, y1, x2, y2, r):
    pts = []
    for cx, cy, a0 in ((x2 - r, y1 + r, -90), (x2 - r, y2 - r, 0),
                       (x1 + r, y2 - r, 90), (x1 + r, y1 + r, 180)):
        for i in range(5):
            a = math.radians(a0 + i * 22.5)
            pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


class PillScrollbar(tk.Canvas):
    """自绘圆角胶囊滚动条：macOS 风格细条，支持拖动/点击轨道/滚轮联动。

    通过 set(first, last) 接收 Treeview 的 yscrollcommand 回调，
    通过 command(fraction) 通知 Treeview 跳转（yview_moveto）。
    """
    def __init__(self, master, command=None, *, width=8, bg="#1E1E1E",
                 thumb="#6B7280", thumb_active="#8A93A0", pad=2):
        # height=1：Canvas 默认高度约 265px，会把会话列表的最小高度撑大，
        # 窗口变矮时把底部状态/语言栏挤出侧栏。实际高度由 grid sticky='ns' 决定。
        super().__init__(master, width=width, height=1, bg=bg,
                         highlightthickness=0, bd=0)
        self._cmd = command
        self._bg = bg
        self._thumb = thumb
        self._thumb_active = thumb_active
        self._pad = pad
        self._first = 0.0
        self._last = 1.0
        self._dragging = False
        self._grab_y = 0
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", lambda e: self._draw(active=True))
        self.bind("<Leave>", lambda e: self._draw())
        self.bind("<MouseWheel>", self._on_wheel)

    def _on_wheel(self, event):
        if self._cmd:
            frac = self._first + (self._last - self._first) * (-1 if event.delta > 0 else 1) * 0.1
            frac = max(0.0, min(1.0, frac))
            self._cmd(frac)
        return "break"

    def set(self, first, last):
        """Treeview yscrollcommand 回调：更新滑块位置/大小。"""
        self._first, self._last = float(first), float(last)
        self._draw()

    def _bar_geometry(self):
        h = self.winfo_height()
        track = max(1, h - 2 * self._pad)
        span = max(0.08, self._last - self._first)   # 滑块最小高度
        th = max(22, int(track * span))
        ty = self._pad + int((track - th) * self._first / max(self._first + (1 - self._last), 1e-6))
        return track, th, ty

    def _draw(self, active=False):
        self.delete("all")
        w = self.winfo_width()
        if w < 2:
            return
        _, th, ty = self._bar_geometry()
        color = self._thumb_active if active or self._dragging else self._thumb
        # 圆角胶囊滑块：两端整圆 + 中间矩形连接成连续胶囊
        # （之前用 arc+宽度0的矩形，中间断开只剩两个弧，显示成两个小圆点）
        r = w / 2
        self.create_oval(0, ty, w, ty + w, fill=color, outline="")
        self.create_oval(0, ty + th - w, w, ty + th, fill=color, outline="")
        self.create_rectangle(0, ty + r, w, ty + th - r, fill=color, outline="")

    def _on_press(self, event):
        _, th, ty = self._bar_geometry()
        if ty <= event.y <= ty + th:
            self._dragging = True
            self._grab_y = event.y - ty
            self._draw(active=True)
        else:
            # 点轨道：跳到点击位置
            track, th, _ = self._bar_geometry()
            frac = max(0.0, min(1.0, (event.y - self._pad - th/2) /
                                max(1, track - th)))
            if self._cmd:
                self._cmd(frac)

    def _on_drag(self, event):
        if not self._dragging:
            return
        track, th, _ = self._bar_geometry()
        new_ty = max(self._pad, min(self._pad + track - th, event.y - self._grab_y))
        frac = (new_ty - self._pad) / max(1, track - th)
        if self._cmd:
            self._cmd(frac)

    def _on_release(self, event):
        self._dragging = False
        self._draw()


class RoundWidget(tk.Canvas):
    """自绘圆角按钮 / 徽标 / 状态卡。"""

    def __init__(self, master, text, *, fill=TOGGLE_OFF, fg=HEADING_FG,
                 active_fill=None, active_fg=None, parent_bg=BG, radius=12,
                 padx=16, pady=7, font=None, command=None, anchor="center", width=None):
        super().__init__(master, highlightthickness=0, bd=0, bg=parent_bg)
        self._text = text
        self._fill = fill
        self._fg = fg
        self._active_fill = active_fill or fill
        self._active_fg = active_fg or fg
        self._radius = radius
        self._padx = padx
        self._pady = pady
        self._font = tkfont.Font(font=font or (UI_FONT, 10))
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
        fg = self._active_fg if self._hovering else self._fg
        self.create_polygon(_round_points(1, 1, w - 1, h - 1, self._radius),
                            smooth=True, fill=fill, outline=fill)
        if self._anchor == "w":
            self.create_text(self._padx, h / 2, text=self._text, fill=fg,
                             font=self._font, anchor="w")
        else:
            self.create_text(w / 2, h / 2, text=self._text, fill=fg,
                             font=self._font)

    def _hover(self, on):
        if self._active_fill != self._fill or self._active_fg != self._fg:
            self._hovering = on
            self.draw()

    def _invoke(self):
        if getattr(self, "_enabled_state", True) and self._command:
            self._command()

    def set_colors(self, fill=None, fg=None, font=None):
        if fill is not None:
            self._fill = fill
            self._active_fill = fill
        if fg is not None:
            self._fg = fg
            self._active_fg = fg
        if font is not None:
            self._font = tkfont.Font(font=font)
        self.draw()

    def set_enabled(self, enabled: bool):
        if not hasattr(self, "_enabled_state"):
            self._enabled_state = True
            self._enabled_colors = (self._fill, self._fg)
        if enabled:
            if not self._enabled_state:
                self.set_colors(fill=self._enabled_colors[0],
                                fg=self._enabled_colors[1])
            self._enabled_state = True
            self.configure(cursor="hand2")
        else:
            if self._enabled_state:
                self._enabled_colors = (self._fill, self._fg)
            self._enabled_state = False
            self.set_colors(fill=BTN_DISABLED, fg=BG)
            self.configure(cursor="arrow")


# 日志分类：颜色随主题动态取（theme.apply 注入 BADGE_COLORS）
def log_category_colors() -> dict:
    return {
        "session": (CHIP_FG, CHIP_BG),
        "message": (CYAN_DARK, OK_BG),
        "tool":    ("#A86414" if not theme.is_dark() else "#E0A860",
                    "#FDF1E0" if not theme.is_dark() else "#3D3220"),
        "cloud":   (CHIP_FG, CHIP_BG),
        "config":  ("#7B4FA8" if not theme.is_dark() else "#B69BE0",
                    "#F1E9F8" if not theme.is_dark() else "#332A42"),
        "skill":   ("#7B4FA8" if not theme.is_dark() else "#B69BE0",
                    "#F1E9F8" if not theme.is_dark() else "#332A42"),
        "file":    (CYAN_DARK, OK_BG),
        "warn":    (WARN_FG, WARN_BG),
    }
LOG_CATEGORY_COLORS = log_category_colors()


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


_DANGER_CMD_RE = re.compile(
    r"(?i)(?:"
    r"\brm\s|\bsudo\b|\bdoas\b|\bshutdown\b|\breboot\b|\bhalt\b|\bpoweroff\b|"
    r"\bmkfs(?:\.\w+)?\b|\bfdisk\b|\bparted\b|\bdiskutil\s+erase\b|"
    r"\bformat\s+[a-z]:|\bdiskpart\b|\bwipefs\b|\bshred\b|"
    r"\bdel\s+/[fsq]|\berase\s+/[fsq]|\brd\s+/s|\brmdir\s+/s|"
    r"\btaskkill\b|\bkill(?:all)?\s+-9\b|\bpkill\b|"
    r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f)|"
    r"\b(?:chmod|chown|chgrp)\s+-R\b|"
    r"(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|python)\b|"
    r">\s*/dev/(?:sd|disk|nvme|rdisk)|"
    r"\bshutil\.rmtree\b|\bos\.(?:remove|unlink|rmdir)\s*\(|"
    r"\bsubprocess\.[a-z]+\s*\([^\n)]*(?:\brm\b|\bdd\b|\bmkfs\b)"
    r")")


def _is_high_risk(kind: str, detail: str) -> bool:
    """执行确认的风险分级：只用于 UI 区分，不改变是否允许执行。"""
    if kind == "poison":
        return True
    if kind not in ("bash", "cmd", "python"):
        return False
    return bool(_DANGER_CMD_RE.search(str(detail or "")))


def initial_window_geometry(screen_w: int, screen_h: int) -> tuple[int, int, int, int, int, int]:
    """按屏幕尺寸收缩默认窗口与最小尺寸，给标题栏/面板留空间。

    固定 1100x700 的最小高度会超过 1280x720 屏幕的任务栏工作区（约 680），
    部分 Linux 窗口管理器因此不提供最大化按钮，窗口也会压住底部区域。
    """
    sw = max(int(screen_w), 640)
    sh = max(int(screen_h), 480)
    w = min(1320, max(820, sw - 80))
    h = min(820, max(480, sh - 120))
    x = max(0, (sw - w) // 2)
    y = max(0, (sh - h) // 3)
    return w, h, x, y, min(1100, w), min(700, h)


class HarnessGUI:
    def __init__(self, root: tk.Tk, agent: Agent, ws: Path, env_path: str | None = None):
        global UI_FONT
        self.root = root
        UI_FONT = _detect_ui_font(root)
        self.agent = agent
        self.ws = ws
        self.env_path = env_path
        self.q: queue.Queue = queue.Queue()
        self._math_jobs: queue.Queue = queue.Queue()
        self._math_results: queue.Queue = queue.Queue()
        self._math_worker_thread: threading.Thread | None = None
        self._math_poll_job = None
        self._math_pending_keys: set = set()
        self._math_waiters: dict = {}
        self._thumb_jobs: queue.Queue = queue.Queue()
        self._thumb_results: queue.Queue = queue.Queue()
        self._thumb_worker_thread: threading.Thread | None = None
        self._thumb_poll_job = None
        self._thumb_inflight: dict[str, list] = {}
        self._thumb_gen = 0
        self.busy = False
        self._wake_pending = False
        self._wake_alarm_pending = False
        self._stream_tag: str | None = None
        self._stream_tags: list[str] = []
        self._stream_pending = ""
        self._stream_cur: dict | None = None   # 当前流式气泡的增量渲染状态
        self._stream_states: list[dict] = []   # 本轮所有流式气泡状态（定稿/清理用）
        self._thinking_sid: str | None = None  # “agent：思考中”占位的归属会话
        self._empty_retry_seq = 0
        self._empty_tokens: dict[str, int] = {}
        self._empty_block_keys: dict[str, str] = {}
        self._retry_notice_keys: dict[str, list[str]] = {}
        self._tool_seq = 0
        self._tool_blocks: dict[str, dict] = {}
        self._tool_result_pending: dict[str, str] = {}
        self._tool_group: dict | None = None
        self._chat_tables: list = []
        self._chat_msgs: list = []
        self._chat_start = 0
        self._chat_render_gen = 0
        self._chat_render_job = None
        self._chat_render_index = 0
        self._chat_render_anchor = None
        self._chat_render_pending: dict[str, str] = {}
        self._chat_loading = False
        self._chat_follow = True
        self._compressing = False
        self._auto_ctx_key = None
        self._ctx_status_tag = None
        self._pending_send = None
        self._pending_auto_turn = False
        self._skip_auto_once = False
        self._ui_no_session = True
        self._font_downloading = False
        self._font_prompted = False
        self._font_fallback = False
        self._resize_job = None
        self._view_sid = None          # 兼容保留；现在界面始终显示活动会话
        self._unread_sids: set[str] = set()   # 在后台会话里完成回复的会话标记
        # ---- 多会话并发：按会话的运行时界面状态 ----
        self.running_sids: set[str] = set()        # 有回合在跑的会话
        self._stopping_sids: set[str] = set()      # 已点停止、等待收尾的会话
        self._live_buf: dict[str, list] = {}       # sid -> 本轮实时事件（流式/工具），切回时重放
        self._live_base: dict[str, int] = {}       # sid -> 本轮开始前的历史长度（判断是否已落盘）
        self._compressing_sids: set[str] = set()   # 正在压缩上下文的会话
        self._pending_sends: dict[str, str] = {}   # sid -> 压缩完成后要发送的消息
        self._pending_auto_sids: set[str] = set()  # sid -> 压缩完成后要起的自动回合
        self._wake_pending_sids: set[str] = set()  # sid -> 回合忙/休眠时记下的唤醒
        self._wake_alarm_sids: set[str] = set()    # 被唤醒原因是闹钟（toast 区分）
        self._auto_ctx_keys: dict[str, tuple] = {} # sid -> 自动压缩去重键
        try:
            self.agent.set_wake_callback(self._on_agent_wake)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI.__init__", e)
        try:
            self.agent.set_media_callback(self._on_media_event)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI.__init__", e)
        try:
            self.agent.set_backend_callback(self._on_backend_event)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI.__init__", e)
        self.session_sids: list[str] = []
        self._setting_sessions = False
        self._pending_action = None
        self._confirm_dialog = None
        # 多会话并发：每个会话各自排队，只有当前查看会话的确认会弹窗；
        # 后台会话的确认不会抢焦点/阻塞当前会话，切过去时再显示。
        self._confirm_queues: dict[str, deque] = {}
        self._confirm_active = None
        self._pending_choices: deque = deque()
        self._toast_seq = 0
        self.current_tab = "chat"
        self._mcp_dirty = False   # 回复期间改过 MCP 勾选 → 回复结束后再重建工具
        self._dsh_dirty = False   # 回复期间重载过 DSH 插件 → 回复结束后再重建工具
        # 语言：从 .env / 环境载入（在任何 t() 调用之前）
        i18n.load_from_env(self.env_path)
        # 没有中文字体时先显示英文，避免整屏方框；不写回 .env，装好字体重启后恢复中文。
        self._font_missing = not font_manager.has_cjk_font(root)
        if self._font_missing and i18n.current() == "zh":
            i18n.set_lang("en", self.env_path, persist=False)
            self._font_fallback = True

        self.logo = tk.PhotoImage(file=str(ASSETS / "logo.png"))
        self.logo_side = tk.PhotoImage(file=str(ASSETS / "logo_side_round.png"))
        self.icon = tk.PhotoImage(file=str(ASSETS / "logo_icon.png"))
        root.iconphoto(True, self.icon)
        root.title(t("app.title"))
        w, h, x, y, min_w, min_h = initial_window_geometry(
            root.winfo_screenwidth(), root.winfo_screenheight())
        root.geometry(f"{w}x{h}+{x}+{y}")
        root.minsize(min_w, min_h)
        self._sidebar_min_w = 300
        self._sidebar_max_w = 380

        # 加载 tkdnd 到现有 root（require 专为现有 root 设计，不需换主窗口类）
        if _DND_AVAILABLE:
            try:
                tkinterdnd2.TkinterDnD.require(root)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI.__init__", e)
        self._setup_style()
        self._build_ui()
        root.report_callback_exception = self._tk_exception
        # 点搜索框外取消其焦点（只注册一次）
        root.bind_all("<Button-1>", self._on_global_click, add="+")
        # 滚轮按指针位置路由：点过侧栏、焦点不在对话区时也能滚对话
        root.bind_all("<MouseWheel>", self._on_global_wheel, add="+")
        # 窗口尺寸变化时，侧栏宽/会话列表高按比例自适应（默认尺寸不变）
        root.bind("<Configure>", self._on_window_resize, add="+")
        root.bind("<Destroy>", self._on_root_destroy, add="+")
        self._poll_job = root.after(100, self._poll)   # 只注册一次，语言切换重建 UI 时不重复
        self._ensure_math_worker()    # 后台预热 matplotlib 字体缓存，不阻塞主线程
        # 闹钟调度：GUI/唤醒回调都就绪后再启动，重启后到期的闹钟此时补触发
        self._alarms_job = root.after(250, self._start_alarms)
        self._notice_job = root.after(700, self._maybe_show_update_notice)
        self._font_prompt_job = None
        if self._font_fallback:
            self._font_prompt_job = root.after(800, self._maybe_prompt_font)

    def _cancel_after_jobs(self):
        """销毁窗口前注销本窗口注册的 Tk after 定时器，避免 invalid command name。"""
        self._quitting = True
        attrs = ("_poll_job", "_alarms_job", "_notice_job", "_font_prompt_job",
                 "_resize_job", "_chat_render_job", "_math_poll_job",
                 "_thumb_poll_job", "_nav_hide_job")
        for attr in attrs:
            job = getattr(self, attr, None)
            if job is None:
                continue
            try:
                self.root.after_cancel(job)
            except Exception as e:
                error_log.swallow("harness_gui._cancel_after_jobs", e)
            setattr(self, attr, None)
        try:
            tw = getattr(self, "_thumb_worker_thread", None)
            if tw is not None and tw.is_alive():
                self._thumb_jobs.put(None)   # 通知缩略图后台线程退出
        except Exception as e:
            error_log.swallow("harness_gui._cancel_after_jobs.thumb", e)
        jobs = getattr(self, "_toast_jobs", None)
        if isinstance(jobs, dict):
            for job in list(jobs.values()):
                try:
                    self.root.after_cancel(job)
                except Exception as e:
                    error_log.swallow("harness_gui._cancel_after_jobs.toast", e)
            jobs.clear()

    def _on_root_destroy(self, event=None):
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        self._cancel_after_jobs()

    def _ui_after(self, win, fn):
        """后台线程完成后回主线程执行；窗口已销毁时静默跳过，避免 Tk 回调指向失效控件。"""
        def run():
            if win is not None:
                try:
                    if not win.winfo_exists():
                        return
                except Exception:
                    return
            try:
                fn()
            except Exception as e:
                # 后台任务回主线程更新 UI 失败不能只进限流表，否则界面会“没反应”却无迹可查。
                error_log.report_error("gui", "ui_after", e, level="error")
        try:
            self.root.after(0, run)
        except Exception as e:
            error_log.swallow("harness_gui._ui_after.schedule", e)

    def _start_alarms(self):
        try:
            self.agent.start_alarms()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._start_alarms", e)

    def _tk_exception(self, exc_type, exc, tb):
        import traceback as _tb
        error_log.report_error(
            "gui", "tk_callback", exc, level="error",
            session_id=(self.agent.active_session_id() or ""),
            traceback_text="".join(_tb.format_exception(exc_type, exc, tb)),
            user_visible=True)

    def _build_ui(self):
        """构建整套界面；语言/主题切换时销毁旧控件后调用本方法重建。"""
        global LOG_CATEGORY_COLORS
        LOG_CATEGORY_COLORS = log_category_colors()
        # 重建 UI 时会话 Label 全被销毁，必须清空签名缓存，
        # 否则 _refresh_sessions 认为数据没变而跳过重建 → 会话列表空
        self._session_sig = None
        root = self.root
        # 销毁旧 UI（root 的直接子控件），PhotoImage 引用保留在 self 上
        for w in list(root.winfo_children()):
            w.destroy()
        root.title(t("app.title"))

        main = ttk.Frame(root, style="Main.TFrame")
        main.pack(fill="both", expand=True)

        side = tk.Frame(main, bg=SIDE_BG, width=getattr(self, "_sidebar_min_w", 300))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        area = ttk.Frame(main, style="Main.TFrame")
        area.pack(side="right", fill="both", expand=True)

        self.sidebar = side
        self._build_sidebar(side)
        self._build_area(area)
        # 焦点控件（会话树/技能树/日志/输入框等）先于 class 绑定截获滚轮：
        # 指针在对话区时滚对话，否则交给原本的 class 绑定。
        for _name in ("session_list", "skill_tree", "task_list",
                      "audit_view", "session_search", "entry"):
            _w = getattr(self, _name, None)
            if _w is not None:
                try:
                    _w.bind("<MouseWheel>", self._on_focus_wheel, add="+")
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._build_ui", e)

        self._refresh_sessions()
        if self._ui_no_session:
            self._show_welcome_home()
        else:
            self._reload_chat()
        # 日志/技能页的内容改为首次切换过去时再加载，避免启动时做完整链校验和磁盘扫描。
        self._load_settings()
        self._update_model_status()
        self._update_ctx_status()
        if getattr(self, "_auto_ctx_probe", False):
            try:
                self._refresh_ctx_detection_async()
            except Exception as e:
                error_log.swallow("harness_gui._build_ui.ctx_detect", e)
        self._set_session_controls(not self._ui_no_session)
        self._show_tab(getattr(self, "current_tab", "chat"))
        self.root.after_idle(lambda: self._apply_responsive_sizes(settle=True))

    def _switch_language(self):
        """切换中文/英文，写回 .env 并即时重建界面。"""
        if self._busy_guard():
            return
        new = "en" if i18n.current() == "zh" else "zh"
        if new == "zh" and not font_manager.has_cjk_font(self.root):
            path = font_manager.font_file_installed()
            if path is not None:
                messagebox.showinfo(t("font.title"), t("font.file_pending"))
            elif messagebox.askyesno(
                    t("font.title"),
                    t("font.prompt", name=font_manager.FONT_VERSION,
                      size=t("font.size"), license=font_manager.LICENSE_NAME)):
                self._download_font()
            else:
                self._toast(t("font.switch_need"))
            return
        i18n.set_lang(new, self.env_path, persist=True)
        self._build_ui()
        # 重建后 toast_lbl 是新的，提示切换结果
        self._toast(t("toast.lang"))

    def _maybe_prompt_font(self):
        """启动时缺中文字体：提示一次下载（不阻塞启动，不写回语言）。"""
        if self._font_prompted or self._font_downloading:
            return
        if font_manager.has_cjk_font(self.root):
            self._font_missing = False
            return
        self._font_prompted = True
        path = font_manager.font_file_installed()
        if path is not None:
            messagebox.showinfo(t("font.title"), t("font.file_pending"))
            return
        if messagebox.askyesno(
                t("font.title"),
                t("font.prompt_startup", name=font_manager.FONT_VERSION,
                  size=t("font.size"), license=font_manager.LICENSE_NAME)):
            self._download_font()
        else:
            self._toast(t("font.missing"))

    def _font_dialog(self):
        """侧栏「字体」按钮：查看状态 / 按需下载。"""
        if font_manager.has_cjk_font(self.root):
            messagebox.showinfo(t("font.title"),
                                t("font.installed", name=font_manager.FONT_VERSION))
            return
        path = font_manager.font_file_installed()
        if path is not None:
            messagebox.showinfo(t("font.title"), t("font.file_pending"))
            return
        if messagebox.askyesno(
                t("font.title"),
                t("font.prompt", name=font_manager.FONT_VERSION,
                  size=t("font.size"), license=font_manager.LICENSE_NAME)):
            self._download_font()

    def _download_font(self):
        """后台下载 + 校验 + 安装；进度窗留在 GUI 线程更新。"""
        if self._font_downloading:
            return
        if font_manager.font_file_installed() and not font_manager.has_cjk_font(self.root):
            messagebox.showinfo(t("font.title"), t("font.file_pending"))
            return
        self._font_downloading = True
        win = tk.Toplevel(self.root)
        win.title(t("font.download_title"))
        win.transient(self.root)
        win.resizable(False, False)
        frame = tk.Frame(win, bg=CARD)
        frame.pack(fill="both", expand=True, padx=18, pady=16)
        lbl = tk.Label(frame, text=t("font.downloading",
                                     name=font_manager.FONT_VERSION, pct=0),
                       bg=CARD, fg=TEXT, font=(UI_FONT, 11),
                       justify="left", wraplength=360)
        lbl.pack(anchor="w")
        bar = ttk.Progressbar(frame, maximum=100, length=360)
        bar.pack(fill="x", pady=(10, 0))
        q: queue.Queue = queue.Queue()
        cancel = threading.Event()
        poll_job = None

        def worker():
            try:
                ok, err = font_manager.download_and_install(
                    progress=lambda pct: q.put(("p", pct)), cancel=cancel)
            except Exception as e:
                ok, err = False, f"{type(e).__name__}: {e}"
            q.put(("d", ok, err))

        threading.Thread(target=worker, daemon=True).start()

        def close():
            nonlocal poll_job
            cancel.set()
            if poll_job is not None:
                try:
                    win.after_cancel(poll_job)
                except Exception as e:
                    error_log.swallow("harness_gui._download_font.cancel", e)
                poll_job = None
            try:
                win.destroy()
            except Exception as e:
                error_log.swallow("harness_gui._download_font.close", e)
            self._font_downloading = False

        def poll():
            nonlocal poll_job
            poll_job = None
            try:
                while True:
                    item = q.get_nowait()
                    if item[0] == "p":
                        pct = int(item[1])
                        bar["value"] = pct
                        lbl.configure(text=t("font.downloading",
                                             name=font_manager.FONT_VERSION, pct=pct))
                    elif item[0] == "d":
                        _, ok, err = item
                        close()
                        if ok:
                            self._font_missing = not font_manager.has_cjk_font(self.root)
                            messagebox.showinfo(t("font.title"),
                                                t("font.installed_restart"))
                        else:
                            messagebox.showerror(t("font.title"),
                                                 t("font.fail", err=str(err)[:300]))
                        return
            except queue.Empty:
                pass
            try:
                if win.winfo_exists():
                    poll_job = win.after(100, poll)
            except Exception as e:
                error_log.swallow("harness_gui._download_font.poll", e)

        win.protocol("WM_DELETE_WINDOW", close)
        poll_job = win.after(100, poll)
        try:
            win.grab_set()
        except Exception as e:
            error_log.swallow("harness_gui._download_font.grab", e)

    def _switch_theme(self):
        """切换深色/浅色主题：更新全局配色 + 重建界面。"""
        if self._busy_guard():
            return
        dark = theme.next_theme()
        self._theme_manual = True  # 手动选过就不再跟随系统
        theme.apply(globals(), dark)
        self.root.configure(bg=BG)
        self._setup_style()
        self._build_ui()
        self._toast(t("theme.dark") if dark else t("theme.light"))

    def _check_system_theme(self):
        """跟随系统深浅色：仅当用户未手动覆盖时自动切换。"""
        if getattr(self, "_theme_manual", False):
            return
        dark = theme.system_is_dark()
        if dark != theme.is_dark():
            theme.apply(globals(), dark)
            self.root.configure(bg=BG)
            self._setup_style()
            self._build_ui()

    def _setup_style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure("Main.TFrame", background=BG)
        s.configure("Card.TFrame", background=CARD)
        s.configure("Field.TLabel", background=CARD, foreground=TEXT,
                    font=(UI_FONT, 11))
        s.configure("Section.TLabel", background=CARD, foreground=CYAN_DARK,
                    font=(UI_FONT, 11, "bold"))
        # 设置页专用标签样式：自适应缩放只改这里，别动全局 Field/Section——
        # 全局样式还被确认条、决策卡、任务卡等界面共用，改它会把别的 tab 字体一起缩。
        s.configure("Settings.Field.TLabel", background=CARD, foreground=TEXT,
                    font=(UI_FONT, 11))
        s.configure("Settings.Section.TLabel", background=CARD, foreground=CYAN_DARK,
                    font=(UI_FONT, 11, "bold"))
        s.configure("Danger.TLabel", background=CARD, foreground=WARN_FG,
                    font=(UI_FONT, 11, "bold"))
        s.configure("TLabel", background=BG, foreground=TEXT, font=(UI_FONT, 11))
        # 输入框（设置页等 ttk.Entry）：跟随主题，深色主题不再刺眼白底。
        # clam 的 TEntry 用 fieldbackground 画输入区；边框相关色统一成 ENTRY_BORDER。
        s.configure("TEntry", fieldbackground=ENTRY_BG, foreground=TEXT,
                    background=ENTRY_BG, bordercolor=ENTRY_BORDER,
                    lightcolor=ENTRY_BORDER, darkcolor=ENTRY_BORDER,
                    insertcolor=TEXT, padding=6)
        s.map("TEntry", fieldbackground=[("focus", ENTRY_BG)],
              foreground=[("focus", TEXT)])
        # 四个主 tab 用回上一版的样式（圆角分段，选中白底深蓝字）
        s.configure("Tab.TButton", background=TAB_BG, foreground=MUTED,
                    relief="rounded", borderwidth=1, padding=(20, 9),
                    font=(UI_FONT, 12))
        s.map("Tab.TButton", background=[("active", TAB_HOVER)])
        s.configure("TabActive.TButton", background=CARD, foreground=HEADING_FG,
                    relief="rounded", borderwidth=1, padding=(20, 9),
                    font=(UI_FONT, 12, "bold"))
        s.map("TabActive.TButton", background=[("active", CARD)])
        # 设置页子标签：三个等宽按钮，跟主 tab 同一套视觉语言。尺寸保持原样
        # （不放大），未选中灰底深灰字、选中白底青色粗字。用按钮而非 Notebook
        # 是因为 Notebook 的标签宽度由文字决定，三个会宽窄不一。
        s.configure("Settings.Sub.TButton", background=TAB_BG, foreground=MUTED,
                    font=(UI_FONT, 10), padding=(4, 7), borderwidth=1,
                    relief="flat")
        s.map("Settings.Sub.TButton", background=[("active", TAB_HOVER)])
        s.configure("Settings.SubActive.TButton", background=CARD, foreground=CYAN_DARK,
                    font=(UI_FONT, 10, "bold"), padding=(4, 7), borderwidth=1,
                    relief="flat")
        s.map("Settings.SubActive.TButton", background=[("active", CARD)])
        # 设置页输入框：分页后空间宽裕，padding 加大、字重正常，视觉更舒展
        s.configure("Settings.TEntry", fieldbackground=ENTRY_BG, foreground=TEXT,
                    background=ENTRY_BG, bordercolor=ENTRY_BORDER,
                    lightcolor=ENTRY_BORDER, darkcolor=ENTRY_BORDER,
                    insertcolor=TEXT, padding=(10, 9), font=(UI_FONT, 11))
        s.map("Settings.TEntry", fieldbackground=[("focus", ENTRY_BG)],
              foreground=[("focus", TEXT)])
        s.configure("Settings.TCheckbutton", background=CARD, foreground=TEXT,
                    font=(UI_FONT, 11))
        # clam 默认给 hover/pressed 套浅色底；深色主题下会整块发白，这里钉死为卡片色
        s.map("Settings.TCheckbutton",
              background=[("active", CARD), ("pressed", CARD), ("selected", CARD)],
              foreground=[("active", TEXT), ("selected", TEXT)])
        # 其余未单独命名的复选框（记忆面板、MCP 管理窗）也统一用卡片色底，
        # 否则 clam 默认的浅色底会在深色主题里变成白块
        s.configure("TCheckbutton", background=CARD, foreground=TEXT,
                    font=(UI_FONT, 11))
        s.map("TCheckbutton",
              background=[("active", CARD), ("pressed", CARD), ("selected", CARD)],
              foreground=[("active", TEXT), ("selected", TEXT)])
        # 媒体类型下拉：跟随主题，避免深色主题里的白色输入框
        s.configure("Media.TCombobox", fieldbackground=ENTRY_BG, background=ENTRY_BG,
                    foreground=TEXT, arrowcolor=TEXT, bordercolor=ENTRY_BORDER,
                    lightcolor=ENTRY_BORDER, darkcolor=ENTRY_BORDER, padding=4)
        s.map("Media.TCombobox",
              fieldbackground=[("readonly", ENTRY_BG), ("focus", ENTRY_BG)],
              foreground=[("readonly", TEXT), ("focus", TEXT)],
              background=[("active", CARD), ("focus", CARD)],
              bordercolor=[("focus", ENTRY_BORDER)],
              lightcolor=[("focus", ENTRY_BORDER)],
              darkcolor=[("focus", ENTRY_BORDER)],
              arrowcolor=[("focus", TEXT)])
        self.root.option_add("*TCombobox*Listbox.background", ENTRY_BG)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", CYAN_DARK)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")

        # 复选框选中态：clam 默认画 "×"，换成对勾。自定义 image indicator，
        # 全局应用到 TCheckbutton（Settings.* 子类继承）。主题重建时 element 已存在
        # 就复用，避免重复创建报错；图标用品牌青底白勾 + 灰空框，深浅主题都清晰。
        # 不挂 Checkbutton.focus：Tk 的 ttkCheckbutton 拿到焦点时会用这个元素画一圈
        # 虚线框（焦点环），深色主题里很扎眼。标签直接挂在 padding 下即可。
        indicator = "Checkbutton.indicator"
        try:
            on_img, off_img = _check_mark_images(self.root)
            if "LHcheck.ind" not in s.element_names():
                s.element_create(
                    "LHcheck.ind", "image", off_img,
                    ("selected", on_img), ("disabled", off_img),
                    ("selected disabled", on_img), width=16, height=16)
            indicator = "LHcheck.ind"
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._setup_style", e)  # 图标不可用（PIL 缺失等）时退回 clam 原生指示框
        try:
            s.layout("TCheckbutton", [
                ("Checkbutton.padding", {"sticky": "nswe", "children": [
                    (indicator, {"side": "left", "sticky": ""}),
                    ("Checkbutton.label", {"side": "left", "sticky": "w"})]})])
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._setup_style", e)  # 布局覆盖失败时退回 clam 原生样式，不影响功能

        s.configure("Treeview", background=CARD, fieldbackground=CARD,
                    foreground=TEXT, rowheight=29, borderwidth=0)
        s.configure("Treeview.Heading", background=HEADING_BG, foreground=HEADING_FG,
                    font=(UI_FONT, 10, "bold"), borderwidth=0)
        # 侧栏会话列表用的 Treeview：深色底、青色选中、无边框
        # clam 主题下 lightcolor/darkcolor 会画出亮色边框，设成底色消掉
        s.configure("Session.Treeview", background=SIDE_LIST_BG,
                    fieldbackground=SIDE_LIST_BG, foreground=SIDE_TEXT,
                    rowheight=32, borderwidth=0,
                    lightcolor=SIDE_LIST_BG, darkcolor=SIDE_LIST_BG)
        s.map("Session.Treeview", background=[("selected", CYAN)],
              foreground=[("selected", NAVY_DEEP)])
        # 侧栏深色滚动条：极细条 + 低调半透明感滑块（macOS 现代风格）
        s.configure("Side.Vertical.TScrollbar", background="#3D4757",
                    troughcolor=SIDE_BG, bordercolor=SIDE_BG,
                    arrowcolor=SIDE_MUTED, darkcolor=SIDE_BG,
                    lightcolor=SIDE_BG, gripcount=0, width=5)
        s.map("Side.Vertical.TScrollbar",
              background=[("active", SIDE_HOVER)],
              troughcolor=[("active", SIDE_BG)])
        # clam 滚动条默认带上下箭头（macOS 原生没有），自定义 layout 去掉箭头，
        # 只留凹槽 + 滑块，做成简洁的细滚动条
        s.layout("Side.Vertical.TScrollbar", [
            ("Vertical.Scrollbar.trough", {"children": [
                ("Vertical.Scrollbar.thumb", {"sticky": "nswe", "expand": 1})
            ], "sticky": "ns"})
        ])
        # 设置页滚动条复用会话栏同款（Side.Vertical.TScrollbar：细条、无箭头）
        # 与会话栏保持一致的滚动条样式，Settings 不再单独配置
        # clam 的 Treeview layout 带 border 元素会画亮色边框，
        # 自定义 layout 去掉它，只留 treearea + scrollbar
        s.layout("Session.Treeview", [
            ("Treeview.treearea", {"sticky": "nswe"})
        ])
        # 技能列表：浅色卡片底、青色选中（与会话列表同款），去掉 clam 白边。
        # 选中态用 map 固定，失焦后也保持同一颜色，不再褪成灰。
        s.configure("Skill.Treeview", background=CARD, fieldbackground=CARD,
                    foreground=TEXT, rowheight=29, borderwidth=0,
                    lightcolor=CARD, darkcolor=CARD)
        s.map("Skill.Treeview", background=[("selected", CYAN),
                                            ("!disabled", CARD)],
              foreground=[("selected", NAVY_DEEP)])
        s.layout("Skill.Treeview", [
            ("Treeview.treearea", {"sticky": "nswe"})
        ])
        # 表头：去掉 clam 的 Treeheading.border（点过表头会留白色焦点框），
        # 只留底色 cell + 文字；颜色与全局 Treeview.Heading 一致
        s.configure("Skill.Treeview.Heading", background=HEADING_BG,
                    foreground=HEADING_FG, font=(UI_FONT, 10, "bold"),
                    borderwidth=0, lightcolor=HEADING_BG, darkcolor=HEADING_BG)
        # 关键：clam 对 heading background 有 active→白 的 map，点过的列会留白框；
        # 把所有状态的背景都钉成 HEADING_BG，无论 active/focus 都不变白
        s.map("Skill.Treeview.Heading",
              background=[("active", HEADING_BG), ("focus", HEADING_BG),
                          ("!disabled", HEADING_BG)],
              foreground=[("active", HEADING_FG), ("focus", HEADING_FG)])
        s.layout("Skill.Treeview.Heading", [
            ("Treeheading.cell", {"sticky": "nswe", "children": [
                ("Treeheading.padding", {"sticky": "nswe", "children": [
                    ("Treeheading.text", {"sticky": "we"})
                ]})
            ]})
        ])
        # 改名栏 ✓/× 用原生 ttk.Button（点击可靠），clam 主题下配色可控

    def _btn(self, parent, text, cmd, *, kind="default", parent_bg=BG,
             radius=12, padx=16, pady=7, font=None, width=None):
        colors = {
            "default": (TOGGLE_OFF, HEADING_FG, SHADOW),
            "accent": (CYAN, NAVY_DEEP, CYAN_DARK),
            "side": (NAVY_LIGHT, "white", SIDE_HOVER),
            "tab": (TAB_BG, MUTED, TAB_BG),
        }
        fill, fg, active = colors[kind]
        return RoundWidget(parent, text, fill=fill, fg=fg, active_fill=active,
                           parent_bg=parent_bg, radius=radius, padx=padx,
                           pady=pady, font=font, command=cmd, width=width)

    # ---------------- 侧栏 ----------------
    def _build_sidebar(self, side: tk.Frame):
        brand = tk.Frame(side, bg=SIDE_BG)
        brand.pack(side="top", fill="x", padx=20, pady=(22, 16))
        tk.Label(brand, image=self.logo_side, bg=SIDE_BG).pack(side="left")
        txt = tk.Frame(brand, bg=SIDE_BG)
        txt.pack(side="left", padx=(12, 0))
        tk.Label(txt, text="Local Harness", bg=SIDE_BG, fg="white",
                 font=(UI_FONT, 16, "bold")).pack(anchor="w")
        tk.Label(txt, text=t("brand.sub"), bg=SIDE_BG, fg=SIDE_MUTED,
                 font=(UI_FONT, 9)).pack(anchor="w", pady=(3, 0))
        # 版本号（logo 标题下方）
        tk.Label(txt, text=app_meta.display_version(), bg=SIDE_BG, fg=SIDE_MUTED,
                 font=(UI_FONT, 8)).pack(anchor="w", pady=(2, 0))

        tk.Frame(side, bg=CYAN, height=2).pack(side="top", fill="x", padx=20, pady=(0, 16))

        head = tk.Frame(side, bg=SIDE_BG)
        head.pack(side="top", fill="x", padx=20)
        tk.Label(head, text=t("sessions"), bg=SIDE_BG, fg=CYAN,
                 font=(UI_FONT, 10, "bold")).pack(side="left")
        # 会话搜索框：Canvas 自绘圆角胶囊 + 内嵌 Entry + 右侧放大镜
        self.SEARCH_HINT = t("search.placeholder")
        self.search_pill = tk.Canvas(head, height=26, bg=SIDE_BG,
                                     highlightthickness=0, bd=0)
        self.search_pill.pack(side="left", fill="x", expand=True, padx=(10, 0))
        self.search_var = tk.StringVar()
        self.session_search = tk.Entry(
            self.search_pill, textvariable=self.search_var,
            bg=SIDE_LIST_BG, fg=SIDE_MUTED, relief="flat", bd=0,
            highlightthickness=0, insertbackground=SIDE_MUTED,
            font=(UI_FONT, 10))
        self.session_search.bind("<FocusIn>", self._search_focus_in)
        self.session_search.bind("<FocusOut>", self._search_focus_out)
        self.search_var.set(self.SEARCH_HINT)
        self.search_var.trace_add("write", lambda *a: self._on_search_changed())
        # Canvas 尺寸变化时重画胶囊背景 + 定位 Entry/放大镜
        self.search_pill.bind(
            "<Configure>",
            lambda e: self._draw_search_pill(e.width))
        self._draw_search_pill(self.search_pill.winfo_width())
        self.session_count = tk.Label(head, text="", bg=SIDE_BG, fg=SIDE_MUTED,
                                      font=(UI_FONT, 9))
        self.session_count.pack(side="right", padx=(8, 0))

        # 会话列表用 ttk.Treeview 两列：名称列左对齐、消息数列右对齐(anchor=e)，
        # 列宽 stretch 自动跟随控件——不用算空格/写死像素，窗口拉动自动适应。
        # 列表占满剩余高度；下面的按钮/模型/上下文和底部栏始终保留。
        list_wrap = tk.Frame(side, bg=SIDE_BG)
        list_wrap.pack(side="top", fill="both", expand=True,
                       padx=14, pady=(10, 8))
        self.session_list_wrap = list_wrap
        self.session_list = ttk.Treeview(
            list_wrap, columns=("name", "count"), show="",
            style="Session.Treeview", height=1, selectmode="browse")
        self.session_list.column("name", width=150, minwidth=100,
                                 anchor="w", stretch=True)
        self.session_list.column("count", width=44, minwidth=36,
                                 anchor="e", stretch=False)
        # 自绘圆角胶囊滚动条（macOS 风格）
        list_sb = PillScrollbar(list_wrap, command=self.session_list.yview_moveto,
                                bg=SIDE_BG, thumb=NAVY_LIGHT,
                                thumb_active=SIDE_MUTED, width=8)
        self.session_list.configure(yscrollcommand=list_sb.set)
        # 用 grid 而非 pack：全屏缩小后 pack 不会把滚动条从旧位置收回，
        # 会被 Treeview 盖到可视区外；grid 会随宽度重新分配列。
        list_wrap.grid_rowconfigure(0, weight=1)
        list_wrap.grid_columnconfigure(0, weight=1)
        self.session_list.grid(row=0, column=0, sticky="nsew")
        list_sb.grid(row=0, column=1, sticky="ns")
        self.session_scrollbar = list_sb
        self.session_list.bind("<Button-1>", self._on_tv_click)
        self.session_list.bind("<Double-Button-1>", self._on_tv_dblclick)

        sb = tk.Frame(side, bg=SIDE_BG)
        sb.pack(side="top", fill="x", padx=14)
        for label, cmd in ((t("new"), self._new_session), (t("delete"), self._delete_session),
                           (t("clear"), self._clear), (t("rename"), self._start_rename)):
            self._btn(sb, label, cmd, kind="side", parent_bg=SIDE_BG,
                      radius=10, padx=8, pady=6).pack(side="left", padx=3)

        tk.Frame(side, bg=CYAN, height=1).pack(side="top", fill="x", padx=20, pady=18)
        tk.Label(side, text=t("models"), bg=SIDE_BG, fg=CYAN,
                 font=(UI_FONT, 10, "bold")).pack(side="top", anchor="w", padx=20)
        self.local_status = RoundWidget(
            side, "", fill=NAVY_LIGHT, fg=SIDE_TEXT, parent_bg=SIDE_BG,
            radius=12, padx=14, pady=10, font=(UI_FONT, 10), anchor="w")
        self.local_status.pack(side="top", fill="x", padx=14, pady=(10, 6))
        self.cloud_status = RoundWidget(
            side, "", fill=NAVY_LIGHT, fg=SIDE_TEXT, parent_bg=SIDE_BG,
            radius=12, padx=14, pady=10, font=(UI_FONT, 10), anchor="w")
        self.cloud_status.pack(side="top", fill="x", padx=14, pady=6)
        # 上下文占用 / 折叠情况（来自 agent 最近一次模型调用）
        self.ctx_status = RoundWidget(
            side, "", fill=NAVY_LIGHT, fg=SIDE_TEXT, parent_bg=SIDE_BG,
            radius=12, padx=14, pady=10, font=(UI_FONT, 10), anchor="w")
        self.ctx_status.pack(side="top", fill="x", padx=14, pady=6)
        self.ctx_compress_btn = self._btn(
            side, t("ctx.compress"), self._compress_context, kind="side",
            parent_bg=SIDE_BG, radius=9, padx=10, pady=6,
            font=(UI_FONT, 9, "bold"))
        self.ctx_compress_btn.pack(side="top", fill="x", padx=14, pady=(0, 6))
        # 语言切换：中文 / English，即时重建界面（写在 .env 里，重启保持）
        lang_row = tk.Frame(side, bg=SIDE_BG)
        lang_row.pack(side="bottom", fill="x", padx=14, pady=(0, 6))
        tk.Label(lang_row, text=t("language") + ":", bg=SIDE_BG, fg=SIDE_MUTED,
                 font=(UI_FONT, 9)).pack(side="left", padx=(6, 8))
        lang_text = "EN" if i18n.current() == "zh" else "中文"
        self._btn(lang_row, lang_text, self._switch_language, kind="side",
                  parent_bg=SIDE_BG, radius=9, padx=10, pady=5,
                  font=(UI_FONT, 9, "bold")).pack(side="left")
        # 主题切换：深色 / 浅色（默认跟随系统，点按手动覆盖）
        theme_text = ("☀ " + t("theme.light")) if theme.is_dark() else ("☾ " + t("theme.dark"))
        self._btn(lang_row, theme_text, self._switch_theme, kind="side",
                  parent_bg=SIDE_BG, radius=9, padx=10, pady=5,
                  font=(UI_FONT, 9, "bold")).pack(side="left", padx=(6, 0))
        self._btn(lang_row, t("font.button"), self._font_dialog, kind="side",
                  parent_bg=SIDE_BG, radius=9, padx=10, pady=5,
                  font=(UI_FONT, 9, "bold")).pack(side="left", padx=(6, 0))

        tk.Label(side, text=t("sidebar.footer"),
                 bg=SIDE_BG, fg=SIDE_MUTED, font=(UI_FONT, 9),
                 justify="left").pack(side="bottom", anchor="w", padx=20, pady=(8, 8))

    # ---------------- 主区 ----------------
    def _build_area(self, area: ttk.Frame):
        header = tk.Frame(area, bg=CARD)
        header.pack(side="top", fill="x", padx=18, pady=(14, 0))
        self.header_session = tk.Label(header, text=t("workspace"), bg=CARD, fg=HEADING_FG,
                                       font=(UI_FONT, 15, "bold"))
        self.header_session.pack(side="left", padx=18, pady=12)
        RoundWidget(header, t("local.only"), fill=OK_BG, fg=CYAN_DARK,
                    parent_bg=CARD, radius=12, padx=14, pady=7,
                    font=(UI_FONT, 9, "bold")).pack(side="right", padx=18)

        tabbar = tk.Frame(area, bg=BG)
        tabbar.pack(side="top", fill="x", padx=18, pady=(12, 0))
        self.tab_buttons: dict[str, ttk.Button] = {}
        for key, label in (("chat", t("tab.chat")), ("tasks", t("tab.tasks")),
                           ("skills", t("tab.skills")),
                           ("settings", t("tab.settings")), ("audit", t("tab.logs"))):
            btn = ttk.Button(tabbar, text=label, style="Tab.TButton",
                             command=lambda k=key: self._show_tab(k), takefocus=0)
            btn.pack(side="left", padx=(0, 4))
            self.tab_buttons[key] = btn

        self.body = tk.Frame(area, bg=BG)
        self.body.pack(side="top", fill="both", expand=True, padx=18, pady=(0, 0))
        self.frames: dict[str, tk.Frame] = {}
        for key in ("chat", "tasks", "skills", "settings", "audit"):
            f = tk.Frame(self.body, bg=CARD if key == "chat" else BG)
            f.place(in_=self.body, x=0, y=0, relwidth=1, relheight=1)
            self.frames[key] = f
        self._build_chat_tab(self.frames["chat"])
        self._build_tasks_tab(self.frames["tasks"])
        self._build_skills_tab(self.frames["skills"])
        self._build_settings_tab(self.frames["settings"])
        self._build_audit_tab(self.frames["audit"])
        # 重建 UI（主题/语言切换）后恢复之前的 tab，不跳回对话
        restore = getattr(self, "_current_tab_key", "chat")
        if restore not in self.frames:
            restore = "chat"
        self._show_tab(restore)

        # 决策卡（ask_user 多选一）：独立 bar，选项按钮动态生成
        self.choice_bar = tk.Frame(area, bg=CARD)
        self.choice_lbl = ttk.Label(self.choice_bar, text="", style="Field.TLabel",
                                    wraplength=900, justify="left")
        self.choice_lbl.pack(side="left", padx=14, pady=8)
        self._choice_btns: list = []
        self.choice_bar.pack_forget()

        # toast 背景与窗口一致，底部不再出现白边
        self.toast_lbl = tk.Label(area, text="", anchor="w", bg=BG, fg=MUTED,
                                  font=(UI_FONT, 10))
        self.toast_lbl.pack(side="bottom", fill="x", padx=20, pady=(0, 4))

    def _show_tab(self, key: str):
        self.current_tab = key
        self._current_tab_key = key   # 重建 UI 后用于恢复
        for k, btn in self.tab_buttons.items():
            btn.configure(style="TabActive.TButton" if k == key else "Tab.TButton")
        self.frames[key].tkraise()
        # 点 tab 按钮后 clam 会在按钮上留虚线焦点框；把焦点交还窗口消掉
        self.root.focus_set()
        self.root.after_idle(self.root.focus_set)   # 兜底：覆盖 Button 的默认焦点处理
        # 切到技能 tab 时刷新列表：外部（GUI 之外）增删 skill 无需重启即可看到
        if key == "skills" and hasattr(self, "skill_tree"):
            self._refresh_skills()
        if key == "tasks" and hasattr(self, "_refresh_tasks"):
            self._refresh_tasks()
        # 日志页首次打开或再次进入时刷新事件，并把完整链校验放到后台线程
        if key == "audit":
            self._render_audit_async()
        if key == "settings":
            fn = getattr(self, "_tts_sync_fn", None)
            if callable(fn):
                self.root.after_idle(fn)

    # ---------------- 对话 ----------------
    # ---------------- 任务 tab（后台子任务） ----------------
    def _build_tasks_tab(self, tab: tk.Frame):
        top = tk.Frame(tab, bg=BG)
        top.pack(side="top", fill="x", pady=(10, 4))
        self.task_count_lbl = ttk.Label(top, text="", style="Field.TLabel")
        self.task_count_lbl.pack(side="left")
        self._btn(top, t("task.refresh"), self._refresh_tasks,
                  parent_bg=BG, radius=8).pack(side="right", padx=(4, 0))
        self.mem_btn = self._btn(top, t("memory.open"), self._open_memory,
                                 parent_bg=BG, radius=8)
        self.mem_btn.pack(side="right")
        self._btn(top, t("cache.clear"), self._clean_caches,
                  parent_bg=BG, radius=8).pack(side="right", padx=(4, 0))

        wrap = tk.Frame(tab, bg=BG)
        wrap.pack(side="top", fill="both", expand=True)
        canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        sb = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        self.task_list = tk.Frame(canvas, bg=BG)
        self.task_list.bind("<Configure>",
                            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.task_list, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        try:
            self._update_memory_badge()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._build_tasks_tab", e)

    def _clean_caches(self):
        """清理可重建缓存：磁盘 doc_cache + 旧缩略图临时目录 + 内存 PhotoImage 缓存。
        不碰会话/审计/记忆/任务数据。清完刷新对话让图片缓存重建。"""
        if not messagebox.askyesno(t("cache.title"), t("cache.ask"), parent=self.root):
            return
        try:
            from cache_cleanup import clean as clean_caches
            res = clean_caches(self.ws)
        except Exception as e:
            self._toast(t("cache.fail").format(err=str(e)[:80]), error=True)
            return
        # 清空 GUI 内存图片缓存（下一次渲染会按需重建）
        n_mem = (len(getattr(self, "_thumb_cache", {})) +
                 len(getattr(self, "_chip_img_cache", {})) +
                 len(getattr(self, "_math_cache", {})))
        self._thumb_cache.clear()
        self._chip_img_cache.clear()
        self._math_cache.clear()
        self._math_img_refs = {}
        self._chip_img_refs = []
        # 重建当前对话（缩略图/胶囊图会重新生成），并刷新任务列表
        try:
            self._reload_chat()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._clean_caches", e)
        try:
            self._refresh_tasks()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._clean_caches", e)
        self._toast(t("cache.done").format(
            disk=res.summary(), mem=n_mem))

    def _update_memory_badge(self):
        """任务 tab 的「长期记忆」按钮角标：有待批准 / main 已满 / 有沉睡文件时提示。"""
        btn = getattr(self, "mem_btn", None)
        if btn is None:
            return
        try:
            st = self.agent.memory_status()
        except Exception:
            return
        label = t("memory.open")
        if st.get("pending"):
            label += f" · {t('memory.badge_pending', n=st['pending'])}"
        elif st.get("main_full"):
            label += f" · {t('memory.badge_full')}"
        elif st.get("dormant"):
            label += f" · {t('memory.badge_dormant', n=st['dormant'])}"
        try:
            btn.set_text(label)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._update_memory_badge", e)

    def _memory_search_pill(self, parent, var, hint, width=300, height=28):
        """记忆面板的搜索框：圆角胶囊 + 放大镜；聚焦只描一圈青色边，不整块变色。"""
        cv = tk.Canvas(parent, width=width, height=height, bg=BG,
                       highlightthickness=0, bd=0)
        ent = tk.Entry(cv, textvariable=var, bg=ENTRY_BG, fg=MUTED, relief="flat",
                       bd=0, highlightthickness=0, insertbackground=TEXT,
                       font=(UI_FONT, 10))
        st = {"focus": False}

        def _pill(c, x0, y0, x1, y1, r, fill):
            c.create_arc(x0, y0, x0 + 2*r, y1, start=90, extent=180,
                         fill=fill, outline="")
            c.create_arc(x1 - 2*r, y0, x1, y1, start=270, extent=180,
                         fill=fill, outline="")
            c.create_rectangle(x0 + r, y0, x1 - r, y1, fill=fill, outline="")

        def draw(*_):
            w = cv.winfo_width() or width
            h = height
            r = 9
            cv.delete("all")
            # 静止时淡边框、聚焦时青色边框；内层永远是输入框底色
            edge = CYAN_DARK if st["focus"] else ENTRY_BORDER
            _pill(cv, 0, 0, w, h, r, edge)
            _pill(cv, 1, 1, w - 1, h - 1, r - 1, ENTRY_BG)
            ent.configure(bg=ENTRY_BG)
            ent.place(x=11, y=4, width=max(30, w-42), height=h-8)
            cx = w - 17
            cv.create_oval(cx-4, h//2-5, cx+4, h//2+3, outline=MUTED, width=1.5)
            cv.create_line(cx+3, h//2+4, cx+7, h//2+8, fill=MUTED, width=1.5)

        def focus_in(_=None):
            st["focus"] = True
            if var.get() == hint:
                var.set("")
            ent.configure(fg=TEXT)
            draw()

        def focus_out(_=None):
            st["focus"] = False
            if not var.get().strip():
                var.set(hint)
                ent.configure(fg=MUTED)
            draw()

        def click_outside(e):
            """单击输入框以外的任何地方都取消焦点（下拉自己的弹出层除外）。"""
            w = e.widget
            if w is ent or w is cv:
                return
            try:
                if "combobox" in str(w.winfo_class()).lower():
                    return
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._memory_search_pill.click_outside", e)
            try:
                cv.winfo_toplevel().focus_set()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._memory_search_pill.click_outside", e)

        ent.bind("<FocusIn>", focus_in)
        ent.bind("<FocusOut>", focus_out)
        cv.bind("<Configure>", draw)
        cv.bind("<Button-1>", lambda e: ent.focus_set())
        cv.winfo_toplevel().bind("<Button-1>", click_outside, add="+")
        var.set(hint)
        cv.after(0, draw)
        return cv, ent

    # ---------------- 数据管理：会话导入 / 导出（仅 GUI 触发，不是 agent 工具） ----------------
    @staticmethod
    def _io_err_text(res: dict) -> str:
        code = str(res.get("error") or "")
        detail = str(res.get("detail") or "")
        key = "io.err." + code
        msg = t(key)
        if msg == key:
            msg = detail or code or "error"
        elif detail:
            msg = f"{msg} ({detail[:120]})"
        return msg

    def _io_run_bg(self, fn, done):
        if getattr(self, "_io_busy", False):
            self._toast(t("io.busy"), error=True)
            return
        self._io_busy = True

        def worker():
            try:
                res = fn()
            except Exception as e:
                res = {"ok": False, "error": "worker_failed",
                       "detail": f"{type(e).__name__}: {str(e)[:160]}"}

            def finish():
                self._io_busy = False
                try:
                    done(res)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._io_run_bg.done", e)
            try:
                self.root.after(0, finish)
            except Exception as e:
                self._io_busy = False
                error_log.swallow("harness_gui.HarnessGUI._io_run_bg", e)

        threading.Thread(target=worker, daemon=True, name="session-io").start()

    def _open_session_io_window(self):
        win = tk.Toplevel(self.root)
        win.title(t("io.title"))
        win.geometry("880x700")
        win.configure(bg=BG)
        win.transient(self.root)
        self._io_data_win = win
        top = tk.Frame(win, bg=CARD)
        top.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(top, text=t("io.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 14, "bold")).pack(side="left", padx=14, pady=10)
        self._btn(top, t("io.close"), win.destroy, parent_bg=CARD,
                  radius=9, padx=12, pady=4).pack(side="right", padx=12, pady=8)
        tk.Label(win, text=t("io.hint"), bg=BG, fg=MUTED, font=(UI_FONT, 9),
                 anchor="w", justify="left", wraplength=820).pack(
            fill="x", padx=20, pady=(0, 8))

        # ---- 导入卡片（放在上面） ----
        imcard = tk.Frame(win, bg=CARD)
        imcard.pack(fill="x", padx=14, pady=(0, 8))
        tk.Label(imcard, text=t("io.import.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 12, "bold")).pack(anchor="w", padx=16, pady=(10, 2))
        tk.Label(imcard, text=t("io.import.hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), anchor="w", justify="left",
                 wraplength=800).pack(fill="x", padx=16)
        imbtn = tk.Frame(imcard, bg=CARD)
        imbtn.pack(fill="x", padx=16, pady=(8, 12))
        self._btn(imbtn, t("io.import.choose"),
                  lambda: self._io_choose_import(win),
                  kind="accent", parent_bg=CARD, radius=9, padx=14, pady=6).pack(side="right")

        # ---- 导出卡片 ----
        excard = tk.Frame(win, bg=CARD)
        excard.pack(fill="both", expand=True, padx=14, pady=(0, 10))
        exhead = tk.Frame(excard, bg=CARD)
        exhead.pack(fill="x", padx=16, pady=(10, 2))
        tk.Label(exhead, text=t("io.export.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 12, "bold")).pack(side="left")
        self._btn(exhead, t("io.export.none"), lambda: self._io_select_all(False),
                  parent_bg=CARD, radius=8, padx=10, pady=3).pack(side="right", padx=(6, 0))
        self._btn(exhead, t("io.export.all"), lambda: self._io_select_all(True),
                  parent_bg=CARD, radius=8, padx=10, pady=3).pack(side="right", padx=(6, 0))
        tk.Label(excard, text=t("io.export.hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), anchor="w", justify="left",
                 wraplength=800).pack(fill="x", padx=16)
        list_wrap = tk.Frame(excard, bg=CARD)
        list_wrap.pack(fill="both", expand=True, padx=16, pady=(6, 4))
        canvas = tk.Canvas(list_wrap, bg=CARD, height=230, highlightthickness=0, bd=0)
        sb = tk.Scrollbar(list_wrap, orient="vertical", command=canvas.yview,
                          width=10, bg=CARD, troughcolor=CARD, relief="flat",
                          bd=0, highlightthickness=0)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=CARD)
        cwin = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(cwin, width=max(1, e.width)))
        self._io_vars = {}
        active = self.agent.active_session_id()
        for meta in sorted(self.agent.list_sessions(),
                           key=lambda m: m.get("created_at", "")):
            sid = str(meta.get("id") or "")
            var = tk.BooleanVar(value=(sid == active))
            self._io_vars[sid] = var
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x", pady=1)
            ttk.Checkbutton(row, style="Settings.TCheckbutton", variable=var,
                            text=str(meta.get("title") or sid)).pack(side="left")
            tk.Label(row, text=t("io.export.row", n=meta.get("message_count", 0),
                                 t=meta.get("updated_at", "")[:16]),
                     bg=CARD, fg=MUTED, font=(UI_FONT, 9)).pack(side="left", padx=(8, 0))
        exbtn = tk.Frame(excard, bg=CARD)
        exbtn.pack(fill="x", padx=16, pady=(2, 12))
        self._btn(exbtn, t("io.export.bundle"), lambda: self._io_export("bundle"),
                  kind="accent", parent_bg=CARD, radius=9, padx=14, pady=6).pack(side="right")
        self._btn(exbtn, t("io.export.md"), lambda: self._io_export("md"),
                  parent_bg=CARD, radius=9, padx=12, pady=6).pack(side="right", padx=(0, 8))

    def _io_select_all(self, value: bool):
        for var in getattr(self, "_io_vars", {}).values():
            try:
                var.set(bool(value))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._io_select_all", e)

    def _io_export(self, kind: str):
        if self._busy_guard():
            return
        sids = [sid for sid, var in getattr(self, "_io_vars", {}).items()
                if var.get()]
        if not sids:
            self._toast(t("io.export.need_sel"), error=True)
            return
        is_md = kind == "md"
        path = filedialog.asksaveasfilename(
            parent=self.root, title=t("io.export.title"),
            initialfile=session_portability.export_default_name("md" if is_md else "zip"),
            defaultextension=".md" if is_md else ".zip",
            filetypes=[(t("io.filetype.md") if is_md else t("io.filetype.zip"),
                        "*.md" if is_md else "*.zip")])
        if not path:
            return
        dest = Path(path)
        try:
            wsr = self.ws.resolve()
            dr = dest.resolve()
            if dr == wsr or wsr in dr.parents:
                if not messagebox.askyesno(t("io.warn_title"),
                                           t("io.export.workspace_warn"),
                                           parent=self.root):
                    return
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._io_export", e)

        if is_md:
            fn = lambda: session_portability.write_markdown_file(
                self.agent.sessions, sids, dest)
        else:
            fn = lambda: session_portability.write_bundle_file(
                self.agent.sessions, sids, dest, app_version=app_meta.display_version())

        def done(res):
            if res.get("ok"):
                skip = (t("io.export.skipped", n=len(res.get("skipped") or []))
                        if res.get("skipped") else "")
                self._toast(t("io.export.done", n=res.get("sessions", 0),
                              m=res.get("messages", 0), b=res.get("bytes", 0),
                              skip=skip))
            else:
                self._toast(t("io.export.fail", e=self._io_err_text(res)),
                            error=True)
        self._io_run_bg(fn, done)

    def _io_choose_import(self, parent_win):
        if self._busy_guard():
            return
        path = filedialog.askopenfilename(
            parent=parent_win or self.root, title=t("io.import.title"),
            filetypes=[(t("io.import.filetypes"), "*.zip *.json *.jsonl"),
                       ("All", "*.*")])
        if not path:
            return
        fn = lambda: session_portability.preview_file(
            Path(path), store=self.agent.sessions)
        self._io_run_bg(fn, lambda res: self._io_show_preview(res, path, parent_win))

    def _io_show_preview(self, res: dict, path: str, parent_win):
        if not res.get("ok"):
            messagebox.showerror(t("io.import.title"), self._io_err_text(res),
                                 parent=parent_win or self.root)
            return
        if self._busy_guard():
            return
        win = tk.Toplevel(parent_win or self.root)
        src_key = str(res.get("source") or "generic")
        src_label = t("io.source." + src_key)
        if src_label == "io.source." + src_key:
            src_label = src_key
        win.title(t("io.import.preview_title", source=src_label))
        win.geometry("840x640")
        win.configure(bg=BG)
        win.transient(parent_win or self.root)
        top = tk.Frame(win, bg=CARD)
        top.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(top, text=t("io.import.preview_title", source=src_label),
                 bg=CARD, fg=HEADING_FG, font=(UI_FONT, 13, "bold")).pack(
            side="left", padx=14, pady=10)
        self._btn(top, t("io.close"), win.destroy, parent_bg=CARD,
                  radius=9, padx=12, pady=4).pack(side="right", padx=12, pady=8)
        info = tk.Label(win, text="", bg=BG, fg=MUTED, font=(UI_FONT, 9),
                        anchor="w", justify="left", wraplength=800)
        info.pack(fill="x", padx=20, pady=(0, 4))
        note = t("io.preview.lossy_external") if src_key != "native" else ""
        warns = list(res.get("warnings") or [])
        if warns:
            note = (note + " " if note else "") + t(
                "io.preview.warnings", text=", ".join(str(x) for x in warns[:4]))
        if note:
            tk.Label(win, text=note, bg=BG, fg=WARN_FG, font=(UI_FONT, 9),
                     anchor="w", justify="left", wraplength=800).pack(
                fill="x", padx=20, pady=(0, 4))
        wrap = tk.Frame(win, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=14, pady=4)
        canvas = tk.Canvas(wrap, bg=CARD, highlightthickness=0, bd=0)
        sb = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview,
                          width=10, bg=CARD, troughcolor=CARD, relief="flat",
                          bd=0, highlightthickness=0)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=CARD)
        cwin = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(cwin, width=max(1, e.width)))
        sessions = list(res.get("sessions") or [])
        vars_: list[tk.BooleanVar] = []
        for i, c in enumerate(sessions):
            valid = bool(c.get("valid"))
            dup = bool(c.get("duplicate"))
            var = tk.BooleanVar(value=(valid and not dup))
            vars_.append(var)
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x", padx=6, pady=3)
            cb = ttk.Checkbutton(row, style="Settings.TCheckbutton", variable=var,
                                 text=str(c.get("title") or f"session {i + 1}"))
            if not valid:
                cb.state(["disabled"])
            cb.pack(side="left")
            meta_txt = t("io.preview.row", n=c.get("message_count", 0),
                         t=str(c.get("updated_at") or "")[:16])
            tk.Label(row, text=meta_txt, bg=CARD, fg=MUTED,
                     font=(UI_FONT, 9)).pack(side="left", padx=(8, 0))
            if not valid:
                st_txt = t("io.preview.status.invalid", e=str(c.get("error") or "")[:60])
                fg = WARN_FG
            elif dup:
                st_txt = t("io.preview.status.dup")
                fg = WARN_FG
            else:
                st_txt = t("io.preview.status.ok")
                fg = CYAN_DARK
            tk.Label(row, text=st_txt, bg=CARD, fg=fg,
                     font=(UI_FONT, 9)).pack(side="right")

        def _update_info(*_):
            try:
                sel = sum(1 for i, v in enumerate(vars_)
                          if v.get() and sessions[i].get("valid"))
                info.configure(text=t("io.preview.summary", n=len(sessions), k=sel))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._io_show_preview", e)
        for v in vars_:
            v.trace_add("write", _update_info)
        _update_info()

        def do_import():
            if self._busy_guard():
                return
            sel = [i for i, v in enumerate(vars_)
                   if v.get() and sessions[i].get("valid")]
            if not sel:
                self._toast(t("io.preview.none"), error=True)
                return
            fn = lambda: session_portability.import_candidates(
                self.agent.sessions, res, sel)

            def done(result):
                try:
                    if win.winfo_exists():
                        win.destroy()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._io_show_preview", e)
                dw = getattr(self, "_io_data_win", None)
                try:
                    if dw is not None and dw.winfo_exists():
                        dw.destroy()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._io_show_preview", e)
                try:
                    self._refresh_sessions()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._io_show_preview", e)
                n = len(result.get("imported") or [])
                f = len(result.get("failed") or [])
                if f:
                    self._toast(t("io.import.done_fail", n=n, f=f), error=True)
                else:
                    self._toast(t("io.import.done", n=n))
            self._io_run_bg(fn, done)

        btm = tk.Frame(win, bg=BG)
        btm.pack(fill="x", padx=14, pady=(0, 12))
        self._btn(btm, t("cancel"), win.destroy, parent_bg=BG,
                  radius=9, padx=14, pady=6).pack(side="left")
        self._btn(btm, t("io.preview.import"), do_import,
                  kind="accent", parent_bg=BG, radius=9, padx=14, pady=6).pack(side="right")

    def _open_deny_dirs(self):
        """管理“禁止 agent 访问的文件夹”：路径 + 是否包含子文件夹。"""
        var = self.setting_vars.get("HARNESS_DENY_DIRS")
        if var is None:
            var = tk.StringVar(value=config_store.DEFAULTS["HARNESS_DENY_DIRS"])
            self.setting_vars["HARNESS_DENY_DIRS"] = var
        entries = config_store.deny_dirs({"HARNESS_DENY_DIRS": var.get()})
        win = tk.Toplevel(self.root)
        win.title(t("deny.title"))
        win.geometry("760x460")
        win.transient(self.root)
        top = tk.Frame(win, bg=BG)
        top.pack(fill="x", padx=16, pady=(12, 4))
        tk.Label(top, text=t("perm.deny_dirs_hint"), bg=BG, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", wraplength=720).pack(anchor="w")
        tk.Label(top, text=t("deny.warn"), bg=BG, fg=WARN_FG,
                 font=(UI_FONT, 9), justify="left", wraplength=720).pack(anchor="w", pady=(4, 0))
        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=6)
        rows = tk.Frame(body, bg=BG)
        rows.pack(fill="both", expand=True)

        def render():
            for w in list(rows.winfo_children()):
                w.destroy()
            if not entries:
                tk.Label(rows, text=t("deny.empty"), bg=BG, fg=MUTED,
                         font=(UI_FONT, 10)).pack(anchor="w", pady=8)
                return
            for idx, ent in enumerate(entries):
                row = tk.Frame(rows, bg=CARD)
                row.pack(fill="x", pady=3)
                tk.Label(row, text=ent["path"], bg=CARD, fg=TEXT,
                         font=(UI_FONT, 10), anchor="w", justify="left",
                         wraplength=470).pack(side="left", padx=8, pady=6)
                rv = tk.BooleanVar(value=bool(ent.get("recursive", True)))
                def _toggle(i=idx, v=rv):
                    entries[i]["recursive"] = bool(v.get())
                ttk.Checkbutton(row, text=t("deny.recursive"), variable=rv,
                                command=_toggle,
                                style="Settings.TCheckbutton").pack(side="left", padx=6)
                def _remove(i=idx):
                    entries.pop(i)
                    render()
                self._btn(row, t("deny.remove"), _remove, parent_bg=CARD,
                          radius=8, padx=9, pady=3).pack(side="right", padx=8)

        def add_dir():
            path = filedialog.askdirectory(parent=win)
            if not path:
                return
            entries.append({"path": path, "recursive": True})
            render()

        def save_close():
            var.set(config_store.deny_dirs_json(entries))
            self._toast(t("deny.updated"))
            win.destroy()

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=16, pady=(0, 12))
        self._btn(bar, t("deny.add"), add_dir, parent_bg=BG, radius=8,
                  padx=12, pady=5).pack(side="left")
        self._btn(bar, t("save.apply"), save_close, kind="accent", parent_bg=BG,
                  radius=8, padx=12, pady=5).pack(side="right")
        self._btn(bar, t("cancel"), win.destroy, parent_bg=BG,
                  radius=8, padx=12, pady=5).pack(side="right", padx=(0, 8))
        render()

    def _ext_mode_text(self, mode: str) -> str:
        mode = str(mode or "").strip().lower()
        if mode not in sandbox.EXT_FS_MODES:
            mode = "follow"
        if mode == "follow":
            try:
                cur = sandbox.status(self.ws, config_store.read_values(self.env_path)).effective
            except Exception as e:
                error_log.swallow("harness_gui._ext_mode_text.follow", e)
                cur = "?"
            return t("ext.fs.mode.follow", mode=cur)
        return t(f"ext.fs.mode.{mode}")

    def _refresh_ext_mode_buttons(self):
        buttons = getattr(self, "_ext_mode_buttons", {}) or {}
        for key, btn in buttons.items():
            var = getattr(self, "setting_vars", {}).get(key)
            mode = str(var.get()).strip().lower() if var is not None else "follow"
            if mode not in sandbox.EXT_FS_MODES:
                mode = "follow"
            try:
                btn.set_text(f"{self._ext_mode_text(mode)}  ▾")
            except Exception as e:
                error_log.swallow("harness_gui._refresh_ext_mode_buttons", e)

    def _sandbox_status_display(self, values=None):
        vals = values if values is not None else config_store.read_values(self.env_path)
        st = sandbox.status(self.ws, vals)
        if st.effective == "off":
            if st.requested == "off":
                return t("sandbox.mode.off"), MUTED
            return t("sandbox.mode.none", detail=st.detail or "-"), WARN_FG
        if st.effective == "strict" and st.provider in ("seatbelt", "bwrap"):
            return t("sandbox.mode.strict." + str(st.provider)), MUTED
        return t("sandbox.mode." + str(st.provider), detail=st.detail or ""), MUTED

    def _refresh_sandbox_status(self):
        lbl = getattr(self, "_sandbox_status_lbl", None)
        if lbl is None:
            return
        try:
            mode, fg = self._sandbox_status_display()
            lbl.configure(text=t("perm.sandbox_status", mode=mode), fg=fg)
        except Exception as e:
            error_log.swallow("harness_gui._refresh_sandbox_status", e)

    def _update_sandbox_rows(self):
        """Unix：沙箱模式只控制「允许访问文件夹」的显隐；禁止访问文件夹始终显示。"""
        if os.name == "nt":
            return
        mode_var = self.setting_vars.get("HARNESS_EXEC_SANDBOX")
        strict = str(mode_var.get()).strip().lower() == "strict" if mode_var is not None else False
        for w in getattr(self, "_extra_dir_widgets", []) or []:
            try:
                w.grid() if strict else w.grid_remove()
            except Exception as e:
                error_log.swallow("harness_gui._update_sandbox_rows", e)

    def _open_sandbox_extra_dirs(self):
        """管理沙箱额外授权文件夹（允许访问）：路径 + 是否只读。"""
        var = self.setting_vars.get("HARNESS_SANDBOX_EXTRA_DIRS")
        if var is None:
            var = tk.StringVar(value=config_store.DEFAULTS["HARNESS_SANDBOX_EXTRA_DIRS"])
            self.setting_vars["HARNESS_SANDBOX_EXTRA_DIRS"] = var
        entries = config_store.sandbox_extra_dirs(
            {"HARNESS_SANDBOX_EXTRA_DIRS": var.get()})
        win = tk.Toplevel(self.root)
        win.title(t("sandbox_extra.title"))
        win.geometry("760x460")
        win.transient(self.root)
        top = tk.Frame(win, bg=BG)
        top.pack(fill="x", padx=16, pady=(12, 4))
        tk.Label(top, text=t("perm.sandbox_extra_dirs_hint"), bg=BG, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", wraplength=720).pack(anchor="w")
        tk.Label(top, text=t("sandbox_extra.warn"), bg=BG, fg=WARN_FG,
                 font=(UI_FONT, 9), justify="left", wraplength=720).pack(anchor="w", pady=(4, 0))
        if os.name != "nt":
            try:
                n_deny = len(config_store.deny_dirs())
            except Exception:
                n_deny = 0
            if n_deny > 0:
                tk.Label(top, text=t("sandbox_extra.deny_note", n=n_deny), bg=BG,
                         fg=WARN_FG, font=(UI_FONT, 9), justify="left",
                         wraplength=720).pack(anchor="w", pady=(4, 0))
        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=6)
        rows = tk.Frame(body, bg=BG)
        rows.pack(fill="both", expand=True)

        def render():
            for w in list(rows.winfo_children()):
                w.destroy()
            if not entries:
                tk.Label(rows, text=t("sandbox_extra.empty"), bg=BG, fg=MUTED,
                         font=(UI_FONT, 10)).pack(anchor="w", pady=8)
                return
            for idx, ent in enumerate(entries):
                row = tk.Frame(rows, bg=CARD)
                row.pack(fill="x", pady=3)
                tk.Label(row, text=ent["path"], bg=CARD, fg=TEXT,
                         font=(UI_FONT, 10), anchor="w", justify="left",
                         wraplength=470).pack(side="left", padx=8, pady=6)
                rv = tk.BooleanVar(value=bool(ent.get("read_only", False)))
                def _toggle(i=idx, v=rv):
                    entries[i]["read_only"] = bool(v.get())
                ttk.Checkbutton(row, text=t("sandbox_extra.read_only"), variable=rv,
                                command=_toggle,
                                style="Settings.TCheckbutton").pack(side="left", padx=6)
                def _remove(i=idx):
                    entries.pop(i)
                    render()
                self._btn(row, t("sandbox_extra.remove"), _remove, parent_bg=CARD,
                          radius=8, padx=9, pady=3).pack(side="right", padx=8)

        def add_dir():
            path = filedialog.askdirectory(parent=win)
            if not path:
                return
            cand = list(entries) + [{"path": path, "read_only": False}]
            try:
                errs = list(sandbox.extra_dirs_errors(self.ws, cand, self.env_path) or [])
            except Exception as e:
                errs = [f"{type(e).__name__}: {e}"]
            if errs:
                self._toast(t("sandbox_extra.invalid", e=errs[0][:160]), error=True)
                return
            entries.append({"path": path, "read_only": False})
            render()

        def save_close():
            try:
                errs = list(sandbox.extra_dirs_errors(self.ws, entries, self.env_path) or [])
            except Exception as e:
                errs = [f"{type(e).__name__}: {e}"]
            if errs:
                self._toast(t("sandbox_extra.invalid", e=errs[0][:160]), error=True)
                return
            var.set(config_store.sandbox_extra_dirs_json(entries))
            self._toast(t("sandbox_extra.updated"))
            win.destroy()

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=16, pady=(0, 12))
        self._btn(bar, t("sandbox_extra.add"), add_dir, parent_bg=BG, radius=8,
                  padx=12, pady=5).pack(side="left")
        self._btn(bar, t("save.apply"), save_close, kind="accent", parent_bg=BG,
                  radius=8, padx=12, pady=5).pack(side="right")
        self._btn(bar, t("cancel"), win.destroy, parent_bg=BG,
                  radius=8, padx=12, pady=5).pack(side="right", padx=(0, 8))
        render()

    def _open_memory(self):
        """长期记忆面板：多文件 / 条目增删改 / pending 批量批准 / Markdown 原文编辑。"""
        store = self.agent.memory
        win = tk.Toplevel(self.root)
        win.title(t("memory.title"))
        win.geometry("1040x700")
        win.transient(self.root)
        st = {"file": "main", "q": "", "src": "all"}

        top = tk.Frame(win, bg=BG)
        top.pack(fill="x", padx=16, pady=(12, 4))
        status = tk.Label(top, text="", anchor="w", bg=BG, fg=TEXT, justify="left",
                          wraplength=1000, font=(UI_FONT, 10))
        status.pack(fill="x")

        mode_row = tk.Frame(win, bg=BG)
        mode_row.pack(fill="x", padx=16, pady=(0, 6))
        mode_var = tk.StringVar(value=str(self.agent._mem.get("confirm", "always")))

        def _mode():
            v = "always" if mode_var.get() == "always" else "pending"
            try:
                vals = config_store.read_values(self.env_path)
                vals["HARNESS_MEMORY_CONFIRM"] = v
                config_store.save_values(vals, self.env_path)
                self.agent.apply_memory_settings(vals)
                if "HARNESS_MEMORY_CONFIRM" in getattr(self, "setting_vars", {}):
                    self.setting_vars["HARNESS_MEMORY_CONFIRM"].set(v)
            except Exception as e:
                self._toast(f"{t('memory.fail')}: {type(e).__name__}: {str(e)[:120]}",
                            error=True)

        ttk.Checkbutton(mode_row, text=t("memory.confirm_mode"), variable=mode_var,
                        onvalue="always", offvalue="pending",
                        command=_mode).pack(side="left")
        self._btn(mode_row, t("memory.trash"),
                  lambda: self._memory_trash(win, render),
                  parent_bg=BG, radius=8, padx=10, pady=4).pack(side="right")
        self._btn(mode_row, t("memory.new_file"), lambda: self._memory_new_file(win, render),
                  parent_bg=BG, radius=8, padx=10, pady=4).pack(side="right", padx=(0, 6))
        arch_btn = self._btn(mode_row, t("memory.archive"),
                             lambda: self._memory_archive_dormant(win, st, render),
                             parent_bg=BG, radius=8, padx=10, pady=4)

        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=4)
        left = tk.Frame(body, bg=BG, width=250)
        left.pack(side="left", fill="y", padx=(0, 10))
        left.pack_propagate(False)
        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True)

        tools = tk.Frame(right, bg=BG)
        tools.pack(fill="x", pady=(0, 6))
        q_var = tk.StringVar(value="")
        q_wrap, q_ent = self._memory_search_pill(tools, q_var, t("memory.search_hint"), width=300)
        q_wrap.pack(side="left")
        tk.Label(tools, text=t("memory.source"), bg=BG, fg=MUTED,
                 font=(UI_FONT, 9)).pack(side="left", padx=(10, 4))
        src_var = tk.StringVar(value="all")
        # 用按钮 + 原生菜单，而不是 ttk.Combobox：菜单弹出不抢焦点，
        # 不会出现系统焦点框；点选后立即收焦点回窗口。
        def _pick_source(v):
            src_var.set(v)
            src_btn.set_text(v + "  ▾")
            render()

        def _popup_source():
            try:
                src_menu.tk_popup(src_btn.winfo_rootx(),
                                  src_btn.winfo_rooty() + src_btn.winfo_height())
            finally:
                src_menu.grab_release()

        src_menu = tk.Menu(tools, tearoff=0, bg=ENTRY_BG, fg=TEXT,
                           activebackground=CYAN_DARK, activeforeground="#FFFFFF",
                           bd=0, relief="flat")
        for _v in ("all", "agent", "user"):
            src_menu.add_command(label=_v, command=lambda v=_v: _pick_source(v))
        src_btn = self._btn(tools, "all  ▾", _popup_source, parent_bg=BG,
                            radius=8, padx=10, pady=4)
        src_btn.pack(side="left")
        self._btn(tools, t("memory.edit_md"),
                  lambda: self._memory_edit_md(win, st["file"], render),
                  parent_bg=BG, radius=8, padx=10, pady=4).pack(side="right")
        norm_btn = self._btn(tools, t("memory.normalize"),
                             lambda: self._memory_normalize(win, st["file"], render),
                             parent_bg=BG, radius=8, padx=10, pady=4)
        norm_btn.pack(side="right", padx=(0, 6))

        wrap = tk.Frame(right, bg=BG)
        wrap.pack(fill="both", expand=True)
        canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        sb = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        listbox = tk.Frame(canvas, bg=BG)
        listbox.bind("<Configure>",
                     lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=listbox, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=16, pady=10)
        self._btn(bar, t("close"), win.destroy, parent_bg=BG).pack(side="right")

        def _set_file(name):
            st["file"] = name
            render()

        def _status_text(files, pend):
            main = next((f for f in files if f["name"] == "main"), None)
            n = main["entries"] if main else 0
            tok = max(1, int((main["chars"] if main else 0) / 3.2))
            others = len(files) - (1 if main else 0)
            txt = t("memory.status", n=n, tok=tok, f=others)
            if pend:
                txt += "  ·  " + t("memory.pending_count", n=len(pend))
            if any(f["dormant"] for f in files):
                txt += "  ·  " + t("memory.badge_dormant",
                                   n=sum(1 for f in files if f["dormant"]))
            return txt

        def render():
            for w in list(left.winfo_children()):
                w.destroy()
            for w in list(listbox.winfo_children()):
                w.destroy()
            files = store.list_files()
            pend = store.list_pending()
            if st["file"] != "__pending__" and not store.exists(st["file"]):
                st["file"] = "main"          # 刚被归档 / 删除的文件
            status.configure(text=_status_text(files, pend))
            st["q"] = q_var.get().strip().lower()
            if st["q"] == t("memory.search_hint").lower():
                st["q"] = ""
            st["src"] = src_var.get() or "all"
            try:
                norm_btn.pack_forget()
                if st["file"] not in ("__pending__",) and store.issues(st["file"]):
                    norm_btn.pack(side="right", padx=(0, 6))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._open_memory.render", e)
            try:
                arch_btn.pack_forget()
                n_dormant = sum(1 for f in files if f["dormant"] and f["name"] != "main")
                if n_dormant:
                    arch_btn.set_text(t("memory.archive", n=n_dormant))
                    arch_btn.pack(side="right", padx=(0, 6))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._open_memory.render", e)
            # ---- 左列：文件 ----
            tk.Label(left, text=t("memory.files"), bg=BG, fg=MUTED, anchor="w",
                     font=(UI_FONT, 9)).pack(fill="x", pady=(0, 4))
            for f in files:
                tag = ""
                if f["dormant"]:
                    tag = " · " + t("memory.dormant")
                if f["free_lines"]:
                    tag += " · " + t("memory.badge_free", n=f["free_lines"])
                label = f"{f['name']}  ({f['entries']}){tag}"
                active = st["file"] == f["name"]
                self._btn(left, label, lambda n=f["name"]: _set_file(n),
                          kind="accent" if active else "default", parent_bg=BG,
                          radius=8, padx=10, pady=5).pack(fill="x", pady=(0, 4))
            if pend:
                self._btn(left, f"{t('memory.pending')}  ({len(pend)})",
                          lambda: _set_file("__pending__"),
                          kind="accent" if st["file"] == "__pending__" else "default",
                          parent_bg=BG, radius=8, padx=10, pady=5).pack(
                    fill="x", pady=(8, 4))
            # ---- 右列：条目 ----
            if st["file"] == "__pending__":
                self._render_pending(listbox, pend, win, render)
                return
            name = st["file"]
            doc_items = []
            raw = store.read_raw(name)
            from memory_store import parse_text
            doc = parse_text(raw, name)
            for it in doc.items:
                if it.kind == "entry" and it.entry is not None:
                    doc_items.append(("entry", it.entry))
                elif it.kind == "free":
                    doc_items.append(("free", it.raw))
            shown = 0
            for kind, payload in doc_items:
                if kind == "entry":
                    e = payload
                    if st["src"] != "all" and e.source != st["src"]:
                        continue
                    if st["q"] and st["q"] not in e.text.lower():
                        continue
                    shown += 1
                    card = tk.Frame(listbox, bg=CARD, padx=12, pady=8)
                    card.pack(fill="x", pady=(0, 6))
                    head = tk.Frame(card, bg=CARD)
                    head.pack(fill="x")
                    tk.Label(head, text=f"[{e.id}]  {e.date}  ·  {e.source}  ·  {e.kind}",
                             bg=CARD, fg=MUTED, anchor="w",
                             font=(UI_FONT, 9)).pack(side="left")
                    self._btn(head, t("memory.delete"),
                              lambda i=e.id, n=name: self._memory_delete(win, n, i, render),
                              parent_bg=CARD, radius=8, padx=8, pady=3).pack(side="right")
                    self._btn(head, t("memory.edit"),
                              lambda i=e.id, n=name: self._memory_edit(win, n, i, render),
                              parent_bg=CARD, radius=8, padx=8,
                              pady=3).pack(side="right", padx=(0, 6))
                    tk.Label(card, text=e.text, bg=CARD, fg=TEXT, anchor="w",
                             justify="left", wraplength=820,
                             font=(UI_FONT, 11)).pack(fill="x", pady=(4, 0))
                else:
                    if st["q"] and st["q"] not in str(payload).lower():
                        continue
                    shown += 1
                    card = tk.Frame(listbox, bg=CARD, padx=12, pady=8)
                    card.pack(fill="x", pady=(0, 6))
                    tk.Label(card, text=t("memory.free_line"), bg=CARD, fg=WARN_FG,
                             anchor="w", font=(UI_FONT, 9)).pack(fill="x")
                    tk.Label(card, text=str(payload), bg=CARD, fg=TEXT, anchor="w",
                             justify="left", wraplength=820,
                             font=(UI_FONT, 11)).pack(fill="x", pady=(4, 0))
            if not shown:
                tk.Label(listbox, text=t("memory.no_match") if (st["q"] or st["src"] != "all")
                         else t("memory.empty"), bg=BG, fg=MUTED, anchor="w",
                         font=(UI_FONT, 10)).pack(fill="x", pady=8)
            self._update_memory_badge()

        q_ent.bind("<KeyRelease>", lambda e: render())
        render()
        win.protocol("WM_DELETE_WINDOW", lambda: (win.destroy(),
                                                  self._update_memory_badge()))

    def _render_pending(self, parent, pend, win, render):
        """待批准队列：逐条批准 / 拒绝，或全部批准 / 全部拒绝。"""
        if not pend:
            tk.Label(parent, text=t("memory.pending_empty"), bg=BG, fg=MUTED,
                     anchor="w", font=(UI_FONT, 10)).pack(fill="x", pady=8)
            return
        row = tk.Frame(parent, bg=BG)
        row.pack(fill="x", pady=(0, 8))
        self._btn(row, t("memory.approve_all"),
                  lambda: self._memory_pending(win, render, approve=True, pids=None),
                  kind="accent", parent_bg=BG, radius=8, padx=10,
                  pady=4).pack(side="left")
        self._btn(row, t("memory.reject_all"),
                  lambda: self._memory_pending(win, render, approve=False, pids=None),
                  parent_bg=BG, radius=8, padx=10, pady=4).pack(side="left", padx=(6, 0))
        for it in pend:
            card = tk.Frame(parent, bg=CARD, padx=12, pady=8)
            card.pack(fill="x", pady=(0, 6))
            head = tk.Frame(card, bg=CARD)
            head.pack(fill="x")
            tk.Label(head, text=f"{it['op']} → {it['file']}"
                                + (f"  ·  id {it['ref']}" if it["ref"] else "")
                                + f"  ·  {it['kind']}  ·  {it['ts'][:16]}",
                     bg=CARD, fg=MUTED, anchor="w",
                     font=(UI_FONT, 9)).pack(side="left")
            self._btn(head, t("memory.reject"),
                      lambda p=it["pid"]: self._memory_pending(win, render,
                                                               approve=False, pids=[p]),
                      parent_bg=CARD, radius=8, padx=8, pady=3).pack(side="right")
            self._btn(head, t("memory.approve"),
                      lambda p=it["pid"]: self._memory_pending(win, render,
                                                               approve=True, pids=[p]),
                      kind="accent", parent_bg=CARD, radius=8, padx=8,
                      pady=3).pack(side="right", padx=(0, 6))
            if it["text"]:
                tk.Label(card, text=it["text"], bg=CARD, fg=TEXT, anchor="w",
                         justify="left", wraplength=820,
                         font=(UI_FONT, 11)).pack(fill="x", pady=(4, 0))

    # ---------------- 记忆面板的各个小动作 ----------------
    def _memory_pending(self, win, render, *, approve: bool, pids):
        try:
            res = (self.agent.memory.approve_pending(pids) if approve
                   else self.agent.memory.reject_pending(pids))
        except Exception as e:
            self._toast(f"{type(e).__name__}: {str(e)[:140]}", error=True)
            return
        if approve and res.get("failed"):
            self._toast(t("memory.pending_fail", n=len(res["failed"])), error=True)
        else:
            self._toast(t("memory.pending_done", n=len(res.get("approved", []))
                          if approve else res.get("rejected", 0)))
        self._render_audit()
        render()

    def _memory_delete(self, win, name, entry_id, render):
        if not messagebox.askyesno(t("memory.title"), t("memory.delete_ask"),
                                   parent=win):
            return
        try:
            res = self.agent.memory.forget(entry_id)
        except Exception as e:
            self._toast(f"{type(e).__name__}: {str(e)[:140]}", error=True)
            return
        if not res.get("ok"):
            self._toast(str(res.get("error", ""))[:160], error=True)
            return
        self._toast(t("memory.deleted"))
        self._render_audit()
        render()

    def _memory_edit(self, win, name, entry_id, render):
        hit = self.agent.memory.find(entry_id)
        if hit is None:
            self._toast(t("memory.no_entry"), error=True)
            return
        _, cur = hit
        dlg = tk.Toplevel(win)
        dlg.title(t("memory.edit_title", id=entry_id))
        dlg.geometry("640x300")
        dlg.transient(win)
        tk.Label(dlg, text=t("memory.edit_hint", file=name), anchor="w", fg=MUTED,
                 font=(UI_FONT, 9)).pack(fill="x", padx=14, pady=(12, 4))
        txt = scrolledtext.ScrolledText(dlg, wrap="word", height=8,
                                       font=(UI_FONT, 11))
        txt.pack(fill="both", expand=True, padx=14, pady=4)
        txt.insert("1.0", cur.text)
        row = tk.Frame(dlg, bg=BG)
        row.pack(fill="x", padx=14, pady=10)
        kind_var = tk.StringVar(value=cur.kind)
        ttk.Label(row, text=t("memory.kind")).pack(side="left")
        ttk.Combobox(row, textvariable=kind_var, width=10, state="readonly",
                     values=("pref", "project", "pitfall", "fact")).pack(
            side="left", padx=(6, 0))

        def save():
            res = self.agent.memory.update(entry_id, text=txt.get("1.0", "end"),
                                           kind=kind_var.get())
            if not res.get("ok"):
                self._toast(str(res.get("error", ""))[:200], error=True)
                return
            self._toast(t("memory.saved"))
            self._render_audit()
            dlg.destroy()
            render()

        self._btn(row, t("cancel"), dlg.destroy, parent_bg=BG).pack(side="right")
        self._btn(row, t("confirm"), save, kind="accent",
                  parent_bg=BG).pack(side="right", padx=(0, 8))

    def _memory_new_file(self, win, render):
        name = simpledialog.askstring(t("memory.new_file"), t("memory.new_file_hint"),
                                      parent=win)
        if not name:
            return
        name = name.strip()
        desc = simpledialog.askstring(t("memory.new_file"), t("memory.new_file_desc"),
                                      parent=win) or ""
        res = self.agent.memory.create_file(name, desc)
        if not res.get("ok"):
            self._toast(str(res.get("error", ""))[:160], error=True)
            return
        self._toast(t("memory.file_created", name=name))
        render()

    def _memory_archive_dormant(self, win, st, render):
        """一键归档沉睡文件（超过 90 天没加载也没更新）：整文件进回收站，可恢复。"""
        store = self.agent.memory
        try:
            files = store.list_dormant()
        except Exception as e:
            self._toast(f"{type(e).__name__}: {str(e)[:140]}", error=True)
            return
        if not files:
            self._toast(t("memory.archive_none"))
            return
        names = "\n".join(t("memory.dormant_line", name=f["name"],
                                n=f["entries"], date=f["updated"][:10])
                          for f in files)
        msg = t("memory.archive_ask", names=names)
        try:
            targets = {f["name"] for f in files}
            n_pend = sum(1 for p in store.list_pending() if p["file"] in targets)
        except Exception:
            n_pend = 0
        if n_pend:
            msg += "\n\n" + t("memory.archive_pending", n=n_pend)
        if not messagebox.askyesno(t("memory.title"), msg, parent=win):
            return
        done, failed = 0, []
        for f in files:
            try:
                res = store.archive_file(f["name"])
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:80]}"}
            if res.get("ok"):
                done += 1
            else:
                failed.append(f"{f['name']}: {str(res.get('error', ''))[:80]}")
        if failed:
            self._toast(t("memory.archive_fail", n=len(failed)) + " "
                        + "; ".join(failed)[:200], error=True)
        else:
            self._toast(t("memory.archived", n=done))
        self._render_audit()
        render()

    def _memory_normalize(self, win, name, render):
        res = self.agent.memory.normalize(name)
        if not res.get("ok"):
            self._toast(str(res.get("error", ""))[:160], error=True)
            return
        self._toast(t("memory.normalized", n=res.get("fixed", 0),
                      f=res.get("free_lines", 0)))
        render()

    def _memory_edit_md(self, win, name, render):
        """高级入口：直接编辑 Markdown 原文。保存时原样落盘，不合规行只提示不丢弃。"""
        store = self.agent.memory
        if name == "__pending__":
            return
        raw = store.read_raw(name)
        dlg = tk.Toplevel(win)
        dlg.title(t("memory.md_title", name=name))
        dlg.geometry("820x600")
        dlg.transient(win)
        tk.Label(dlg, text=t("memory.md_warn"), anchor="w", fg=WARN_FG,
                 justify="left", wraplength=790,
                 font=(UI_FONT, 9)).pack(fill="x", padx=14, pady=(12, 4))
        txt = scrolledtext.ScrolledText(dlg, wrap="word", font=(UI_FONT, 11))
        txt.pack(fill="both", expand=True, padx=14, pady=4)
        txt.insert("1.0", raw)
        issue_lbl = tk.Label(dlg, text="", anchor="w", fg=WARN_FG, justify="left",
                             wraplength=790, font=(UI_FONT, 9))
        issue_lbl.pack(fill="x", padx=14)
        bar = tk.Frame(dlg, bg=BG)
        bar.pack(fill="x", padx=14, pady=10)

        def save():
            res = store.write_raw(name, txt.get("1.0", "end").rstrip() + "\n")
            if not res.get("ok"):
                self._toast(str(res.get("error", ""))[:160], error=True)
                return
            issues = res.get("issues", [])
            if issues:
                preview = "; ".join(f"L{i['lineno']}: {i['text'][:40]}"
                                    for i in issues[:5])
                issue_lbl.configure(text=t("memory.issues", n=len(issues)) + " " + preview)
                self._toast(t("memory.saved"))
                render()
                return
            self._toast(t("memory.saved"))
            dlg.destroy()
            render()

        self._btn(bar, t("cancel"), dlg.destroy, parent_bg=BG).pack(side="right")
        self._btn(bar, t("confirm"), save, kind="accent",
                  parent_bg=BG).pack(side="right", padx=(0, 8))

    def _memory_trash(self, win, outer=None):
        dlg = tk.Toplevel(win)
        dlg.title(t("memory.trash"))
        dlg.geometry("620x420")
        dlg.transient(win)
        tk.Label(dlg, text=t("memory.trash_hint"), anchor="w", fg=MUTED,
                 justify="left", wraplength=590,
                 font=(UI_FONT, 9)).pack(fill="x", padx=14, pady=(12, 6))
        wrap = tk.Frame(dlg, bg=BG)
        wrap.pack(fill="both", expand=True, padx=14, pady=4)
        canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        sb = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        box = tk.Frame(canvas, bg=BG)
        box.bind("<Configure>",
                 lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=box, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        def render():
            for w in list(box.winfo_children()):
                w.destroy()
            items = self.agent.memory.list_trash()
            if not items:
                tk.Label(box, text=t("memory.trash_empty"), bg=BG, fg=MUTED,
                         anchor="w", font=(UI_FONT, 10)).pack(fill="x", pady=8)
                return
            for it in items:
                card = tk.Frame(box, bg=CARD, padx=10, pady=6)
                card.pack(fill="x", pady=(0, 6))
                if it.get("type") == "file":
                    label = (f"{t('memory.trash_file')}  ·  {it['file']}  ·  "
                             f"{it.get('entries') or '?'} {t('memory.entries')}"
                             f"  ·  {it['at'][:16]}")
                else:
                    label = f"{it['name']}  ·  {it['file']}  ·  id {it['id']}"
                tk.Label(card, text=label, bg=CARD, fg=MUTED, anchor="w",
                         font=(UI_FONT, 9)).pack(side="left")
                self._btn(card, t("memory.restore"),
                          lambda n=it["name"]: self._memory_restore(dlg, n, refresh),
                          parent_bg=CARD, radius=8, padx=8, pady=3).pack(side="right")

        def refresh():
            render()
            if outer is not None:       # 恢复后让主面板的文件列表也跟着刷新
                try:
                    outer()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._memory_trash.refresh", e)

        render()

    def _memory_restore(self, dlg, trash_name, render):
        res = self.agent.memory.restore_trash(trash_name)
        if not res.get("ok"):
            self._toast(str(res.get("error", ""))[:160], error=True)
            return
        if res.get("type") == "file":
            self._toast(t("memory.file_restored", name=res.get("file", "")))
        else:
            self._toast(t("memory.restored", id=res.get("id", "")))
        self._render_audit()
        render()
        self._update_memory_badge()

    def _refresh_tasks(self, force: bool = False):
        """从 TaskRunner 读任务列表，渲染卡片。

        「任务」页可见时由 _poll 每秒调一次；内容签名没变就直接返回，
        不重建控件（避免闪烁/滚动位置乱跳），所以用户不用手动刷新。
        """
        runner = getattr(self.agent, "runner", None)
        if runner is None:
            return
        runs = runner.list_runs(limit=50)
        mgr = getattr(self.agent, "mcp", None)
        mcp_states = mgr.status_all() if mgr is not None else []
        sig = (tuple((r.get("id"), r.get("status"), r.get("result_preview"),
                      r.get("finished_at"), r.get("progress")) for r in runs),
               tuple((s.get("name"), s.get("state"), s.get("pid"),
                      s.get("calls"), bool(s.get("last_error"))) for s in mcp_states))
        if not force and sig == getattr(self, "_tasks_sig", None):
            return
        self._tasks_sig = sig
        for w in list(self.task_list.winfo_children()):
            w.destroy()
        # ---- MCP server 进程卡片（和后台任务一样可以随时终止/重启）----
        if mgr is not None:
            tk.Label(self.task_list, text=t("mcp.section"), bg=BG, fg=HEADING_FG,
                     font=(UI_FONT, 11, "bold")).pack(anchor="w", pady=(0, 4))
            for st in mcp_states:
                card = tk.Frame(self.task_list, bg=CARD, padx=12, pady=8)
                card.pack(fill="x", pady=(0, 8), padx=2)
                st_txt = t(f"mcp.st.{st.get('state', 'stopped')}")
                head = f"{st['name']}  [{st_txt}]  {st.get('command_line', '')[:70]}"
                ttk.Label(card, text=head, style="Field.TLabel", wraplength=760,
                          justify="left").pack(anchor="w")
                ttk.Label(card, text=t("mcp.info", pid=st.get("pid") or "-",
                                       uptime=st.get("uptime", 0),
                                       calls=st.get("calls", 0),
                                       tools=len(st.get("tool_defs") or [])),
                          style="Field.TLabel", wraplength=760,
                          justify="left").pack(anchor="w", pady=(2, 0))
                if st.get("last_error"):
                    ttk.Label(card, text=str(st["last_error"])[:200], style="Field.TLabel",
                              wraplength=760, justify="left").pack(anchor="w", pady=(2, 0))
                btns = tk.Frame(card, bg=CARD)
                btns.pack(anchor="w", pady=(6, 0))
                running = st.get("state") in ("ready", "starting")
                first = t("mcp.stop") if running else t("mcp.start")
                first_action = "stop" if running else "start"
                self._btn(btns, first,
                          lambda a=first_action, n=st["name"]: self._mcp_bg(a, n),
                          parent_bg=CARD, radius=8, padx=8).pack(side="left", padx=(0, 6))
                self._btn(btns, t("mcp.restart"),
                          lambda n=st["name"]: self._mcp_bg("restart", n),
                          parent_bg=CARD, radius=8, padx=8).pack(side="left", padx=(0, 6))
                if st.get("log_path"):
                    self._btn(btns, t("mcp.log"),
                              lambda p=st["log_path"]: _open_path(Path(p)),
                              parent_bg=CARD, radius=8, padx=8).pack(side="left")
        status_i18n = {"pending": "task.st.pending", "running": "task.st.running",
                       "succeeded": "task.st.ok", "failed": "task.st.fail",
                       "cancelled": "task.st.cancel", "interrupted": "task.st.interrupt"}
        for r in runs:
            card = tk.Frame(self.task_list, bg=CARD, padx=12, pady=8)
            card.pack(fill="x", pady=(0, 8), padx=2)
            st = r.get("status", "")
            st_txt = t(status_i18n.get(st, st))
            if r.get("kind") == "media":
                sub = (r.get("payload") or {}).get("kind") or ""
                kind = "MEDIA" + (f" {t('media.kind.' + sub)}" if sub else "")
            elif r.get("kind") == "alarm":
                kind = "ALARM"
            else:
                kind = "JOB" if r.get("kind") == "exec" else "AGENT"
            if r.get("kind") == "alarm":
                fire_iso = (r.get("payload") or {}).get("fire_at_iso", "")
                head = (f"{r.get('created_at','')}  [{kind}]  [{st_txt}]  "
                        f"{t('alarm.fires_at', time=fire_iso)}  "
                        f"{r.get('prompt','')[:60]}")
            else:
                head = (f"{r.get('created_at','')}  [{kind}]  [{st_txt}]  "
                        f"{r.get('prompt','')[:60]}")
            ttk.Label(card, text=head, style="Field.TLabel",
                      wraplength=760, justify="left").pack(anchor="w")
            if r.get("progress") and st in ("pending", "running"):
                ttk.Label(card, text=str(r["progress"])[:240], style="Field.TLabel",
                          wraplength=760, justify="left").pack(anchor="w", pady=(2, 0))
            if r.get("result_preview"):
                ttk.Label(card, text=r["result_preview"][:200], style="Field.TLabel",
                          wraplength=760, justify="left").pack(anchor="w", pady=(4, 0))
            btns = tk.Frame(card, bg=CARD)
            btns.pack(anchor="w", pady=(6, 0))
            if st in ("pending", "running"):
                self._btn(btns, t("task.cancel_btn"),
                          lambda rid=r.get("id"): (self.agent.runner.cancel(rid),
                                                   self._refresh_tasks()),
                          parent_bg=CARD, radius=8, padx=8).pack(side="left", padx=(0, 6))
            else:
                self._btn(btns, t("task.delete"),
                          lambda rid=r.get("id"): (self.agent.runner.delete(rid),
                                                   self._refresh_tasks()),
                          parent_bg=CARD, radius=8, padx=8).pack(side="left")
        active = sum(1 for r in runs
                     if r.get("status") in ("pending", "running")
                     and r.get("kind") != "alarm")
        summary = t("task.summary").format(total=len(runs), active=active)
        if mgr is not None:
            summary += "  ｜  " + t("mcp.summary").format(
                total=len(mcp_states),
                active=sum(1 for s in mcp_states
                           if s.get("state") in ("ready", "starting")))
        self.task_count_lbl.configure(text=summary)

    def _mcp_bg(self, action: str, name: str):
        """任务页的 MCP 按钮：起停可能阻塞几秒，放后台线程，完成后刷新界面。"""
        def worker():
            try:
                self._mcp_action(action, name)
            except Exception as e:
                self._toast(f"{type(e).__name__}: {str(e)[:120]}", error=True)
            try:
                self.root.after(0, self._after_mcp_change)
                self.root.after(0, self._refresh_tasks)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._mcp_bg.worker", e)
        threading.Thread(target=worker, daemon=True).start()

    def _build_chat_tab(self, tab: tk.Frame):
        card = tk.Frame(tab, bg=CARD)
        card.pack(fill="both", expand=True, pady=(10, 0))
        self.welcome = tk.Frame(card, bg=CARD)
        self.welcome.place(relx=0, rely=0, relwidth=1, relheight=1)
        tk.Label(self.welcome, image=self.logo, bg=CARD).pack(pady=(60, 14))
        tk.Label(self.welcome, text="Local Harness", bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 22, "bold")).pack()
        tk.Label(self.welcome, text=t("welcome.sub"), bg=CARD, fg=CYAN_DARK,
                 font=(UI_FONT, 12)).pack(pady=(6, 0))

        self.chat_wrap = tk.Frame(card, bg=CARD)
        self.chat_wrap.place(relx=0, rely=0, relwidth=1, relheight=1)
        # 注册对话区为文件拖放目标：拖文件到对话区即可上传
        if _DND_AVAILABLE:
            for w in (card, self.chat_wrap, self.welcome):
                try:
                    w.drop_target_register("DND_Files")
                    w.dnd_bind("<<Drop>>", self._on_files_drop)
                    w.dnd_bind("<<DropEnter>>", self._on_drop_enter)
                    w.dnd_bind("<<DropLeave>>", self._on_drop_leave)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._build_chat_tab", e)
        # 中文界面按字符折行：Tk 的 word 折行只把空白当断点，长串中文会被当成一个
        # 超长“单词”整体挪到下一行（前一行留大片空白，末尾标点/英文被甩到下一行）。
        # 英文界面保留 word 折行，避免把英文单词从中间断开。
        _chat_wrap = "char" if i18n.current() == "zh" else "word"
        self.chat = scrolledtext.ScrolledText(
            self.chat_wrap, wrap=_chat_wrap, font=(UI_FONT, 12), bg=CARD, fg=TEXT,
            insertbackground=HEADING_FG, relief="flat", borderwidth=0, padx=18, pady=14,
            highlightthickness=0)   # 去掉点击后出现的焦点白框
        self.chat.pack(fill="both", expand=True)
        # 对话区允许选中复制；活动/非活动选区用同一柔和色，避免焦点切换时蓝白闪烁
        self.chat.configure(selectbackground=SELECT_BG, selectforeground=SELECT_FG,
                            inactiveselectbackground=SELECT_BG)
        # 点对话区时若焦点在输入框，自动取消其焦点（局部绑定，不干扰其它按钮）
        self.chat.bind("<Button-1>", self._on_chat_click, add="+")
        # 表格拖选复制清洗（Cmd/Ctrl+C 走 <<Copy>> 虚拟事件，先于类绑定）
        self.chat.bind("<<Copy>>", self._on_chat_copy, add="+")
        # 直接接住对话区滚轮并 break，避免和全局路由重复滚动
        for _w in (self.chat, getattr(self.chat, "frame", None)):
            if _w is not None:
                _w.bind("<MouseWheel>", self._on_chat_wheel, add="+")
                _w.bind("<Shift-MouseWheel>",
                        lambda e: (self.chat.xview_moveto(0.0), "break")[1],
                        add="+")
        self.chat.bind("<Configure>",
                       lambda e: self.chat.xview_moveto(0.0), add="+")
        try:
            self.chat.vbar.bind("<ButtonRelease-1>",
                                lambda e: setattr(self, "_chat_follow",
                                                  self._chat_at_bottom()),
                                add="+")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._build_chat_tab", e)
        # 右侧消息导航：滑过原生滚动条弹出历史指令浮层（不额外占位，避免与滑块重合）
        self._nav_items = []          # [(mark_name, summary_text)]，按发送顺序
        self._nav_popup = None
        self._nav_hide_job = None
        self._nav_offset = 0          # 浮层内滚动偏移
        try:
            sb = self.chat.vbar  # ScrolledText 内建滚动条（3.12 起为 vbar）
            sb.bind("<Enter>", self._nav_show_popup)
            sb.bind("<Leave>", self._nav_schedule_hide)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._build_chat_tab", e)
        for tag, color, fnt in (
            ("you", CHAT_YOU, (UI_FONT, 12, "bold")),
            ("agent", HEADING_FG, (UI_FONT, 12)),
            ("system", MUTED, (UI_FONT, 10)),
            ("meta_you", CYAN_DARK, (UI_FONT, 10, "bold")),
            ("meta_agent", CHAT_META_AGENT, (UI_FONT, 10, "bold")),
        ):
            self.chat.tag_configure(tag, foreground=color, font=fnt)
        # ---- 消息排版：用户靠右、助手靠左 ----
        # 关键：bubble tag 的 spacing 必须为 0。这些 tag 加在正文每一行上，
        # 若设 spacing1/3 会被逐行叠加，撑出巨大的行距。消息间隔由独立的 msg_gap 控制。
        self.chat.tag_configure(
            "bubble_you", justify="right", lmargin1=60, lmargin2=60, rmargin=16)
        self.chat.tag_configure(
            "bubble_agent", justify="left", lmargin1=16, lmargin2=16, rmargin=48)
        self.chat.tag_configure(
            "bubble_sys", justify="left", lmargin1=16, lmargin2=16, rmargin=16)
        # 消息间隔：用一个普通空行即可，不再用 spacing（spacing 会被逐行叠加，
        # 挂在角色行上会把角色名和正文之间撑出一大片空白）
        self.chat.tag_configure("msg_gap", spacing1=0, spacing3=0)
        # 工具调用：折叠成一行极淡文字，绝不显示原始 JSON
        self.chat.tag_configure(
            "bubble_tool", justify="left", lmargin1=16, lmargin2=16, rmargin=120)
        self.chat.tag_configure(
            "md_tool", foreground=CHAT_SYS, font=(UI_FONT, 9))
        self.chat.tag_configure(
            "tool_detail", foreground=CHAT_SYS, font=("Menlo", 9),
            lmargin1=52, lmargin2=52, rmargin=80)
        self.chat.tag_configure(
            "ctxstatus", justify="center", lmargin1=0, lmargin2=0, rmargin=0,
            spacing1=6, spacing3=6, foreground=CHAT_SYS,
            font=(UI_FONT, 10, "bold"))
        self.chat.tag_configure("tool_child", lmargin1=34, lmargin2=34)
        # 必须建在 tool_child 之后：Tk 的 tag 优先级按创建顺序，后建的同属性覆盖先建的。
        self.chat.tag_configure("tool_detail_indent",
                                lmargin1=52, lmargin2=52, rmargin=80)
        try:
            self.chat.tag_raise("tool_detail_indent")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._build_chat_tab", e)
        # ---- Markdown 内联样式 ----
        self.chat.tag_configure("md_bold", font=(UI_FONT, 12, "bold"))
        self.chat.tag_configure("md_italic", font=(UI_FONT, 12, "italic"))
        try:
            self.chat.tag_configure("md_bolditalic", font=(UI_FONT, 12, "bold", "italic"))
        except tk.TclError:
            self.chat.tag_configure("md_bolditalic", font=(UI_FONT, 12, "bold"))
        self.chat.tag_configure("md_strike", foreground=CHAT_SYS, overstrike=1)
        # 行内代码：不加背景（那些粉/紫底正是"诡异背景"的来源），只用醒目但柔和的前景色
        code_fg = "#6FD8C4" if theme.is_dark() else "#0E8577"
        self.chat.tag_configure("md_code", font=("Menlo", 11), foreground=code_fg)
        self.chat.tag_configure(
            "md_codeblock", font=("Menlo", 11), foreground=CODEBLOCK_FG,
            background=CODEBLOCK_BG, lmargin1=16, lmargin2=16, spacing1=6, spacing3=6)
        # 标题间距收敛（原来 8/4 偏大）
        self.chat.tag_configure("md_h1", font=(UI_FONT, 15, "bold"), foreground=HEADING_FG,
                                spacing1=8, spacing3=2)
        self.chat.tag_configure("md_h2", font=(UI_FONT, 13, "bold"), foreground=HEADING_FG,
                                spacing1=6, spacing3=2)
        self.chat.tag_configure("md_h3", font=(UI_FONT, 12, "bold"), foreground=HEADING_FG,
                                spacing1=5, spacing3=1)
        self.chat.tag_configure("md_bullet", foreground=CYAN_DARK,
                                font=(UI_FONT, 12, "bold"))
        self.chat.tag_configure("md_quote", foreground=QUOTE_FG,
                                font=(UI_FONT, 11, "italic"))
        self.chat.tag_configure("md_link", foreground=CHAT_LINK,
                                underline=True, font=(UI_FONT, 12, "underline"))
        # 本地文件附件胶囊：浅灰底 + 深色字（对齐 WorkBuddy 附件样式）
        chip_bg = "#E8ECF1" if not theme.is_dark() else "#2A2D31"
        self.chat.tag_configure("md_file_chip", background=chip_bg,
                                foreground=NAVY_DEEP if not theme.is_dark() else SIDE_TEXT,
                                font=(UI_FONT, 11),
                                relief="flat", spacing1=2, spacing3=2)
        self._link_tags: dict[str, str] = {}
        self._chip_img_refs: list = []   # 保活内联胶囊 PhotoImage（防 GC）
        self._chip_img_cache: dict = {}  # 胶囊 PNG 缓存
        self._thumb_cache: dict = {}     # 图片缩略图缓存（PhotoImage 防 GC）
        self._math_cache: dict = {}      # 公式 PhotoImage 缓存
        self._math_img_refs: dict = {}   # id(photo) -> PhotoImage（保活，带上限）
        self._math_seq = 0
        self._math_waiters = {}
        self.chat.configure(state="disabled")

        inp = tk.Frame(tab, bg=CARD)
        inp.pack(side="bottom", fill="x")
        tools = tk.Frame(inp, bg=CARD)
        self._tools_frame = tools
        tools.pack(side="top", fill="x", padx=(8, 12), pady=(4, 0))
        self.upload_btn = self._btn(tools, t("upload"), self._upload_files,
                                    parent_bg=CARD, radius=9, padx=10, pady=4,
                                    font=(UI_FONT, 9))
        self.upload_btn.pack(side="left", padx=(0, 4))
        self._btn(tools, t("save.as"), self._save_artifact, parent_bg=CARD,
                  radius=9, padx=10, pady=4,
                  font=(UI_FONT, 9)).pack(side="left", padx=4)
        # 审批模式下拉（按钮 + 原生菜单，不抢焦点）
        try:
            _ap_mode = config_store.approval_mode(
                config_store.read_values(self.env_path))
        except Exception as e:
            error_log.swallow("harness_gui._build_chat_tab.approval_mode", e)
            _ap_mode = "manual"
        self.approval_mode_var = tk.StringVar(value=_ap_mode)
        self._approval_menu = tk.Menu(
            tools, tearoff=0, bg=ENTRY_BG, fg=TEXT,
            activebackground=CYAN_DARK, activeforeground="#FFFFFF",
            bd=0, relief="flat")
        for _code in config_store.APPROVAL_MODES:
            self._approval_menu.add_command(
                label=self._approval_label(_code),
                command=lambda c=_code: self._set_approval_mode(c))

        def _popup_approval():
            try:
                self._approval_menu.tk_popup(
                    self.approval_btn.winfo_rootx(),
                    self.approval_btn.winfo_rooty() + self.approval_btn.winfo_height())
            finally:
                self._approval_menu.grab_release()

        self.approval_btn = self._btn(
            tools, f"{self._approval_label(_ap_mode)}  ▾",
            _popup_approval, parent_bg=CARD, radius=9, padx=10, pady=4,
            font=(UI_FONT, 9))
        try:
            self.approval_btn.configure(takefocus=0)
        except Exception as e:
            error_log.swallow("harness_gui._build_chat_tab.approval_btn", e)
        self.approval_btn.pack(side="left", padx=4)
        # 直接生成：跳过语言模型，直接调媒体模型
        self.media_var = tk.BooleanVar(value=False)
        self._media_kinds = [(t("media.kind.image"), "image"),
                             (t("media.kind.i2i"), "i2i"),
                             (t("media.kind.video"), "video"),
                             (t("media.kind.i2v"), "i2v"),
                             (t("media.kind.audio"), "audio")]
        ttk.Checkbutton(tools, text=t("media.mode"), variable=self.media_var,
                        style="Settings.TCheckbutton",
                        command=self._toggle_media_mode).pack(side="right", padx=(0, 8))
        self.entry = tk.Text(inp, height=3, wrap="word", font=(UI_FONT, 12),
                             bg=CARD, fg=TEXT, insertbackground=HEADING_FG,
                             relief="flat", borderwidth=0, highlightthickness=0,
                             padx=14, pady=6)
        self.entry.pack(side="left", fill="x", expand=True, padx=(8, 6), pady=8)
        self.entry.bind("<Return>", self._on_return)
        self.entry.bind("<FocusIn>", self._entry_focus_in)
        self.entry.bind("<FocusOut>", self._entry_focus_out)
        self.entry.bind("<<Paste>>", self._entry_on_paste)
        # 注意：不在 <KeyRelease> 上对输入框做任何 get/tag/mark 操作——
        # macOS 的 Tk Text 在中文输入法组字（marked text / 拼音预编辑）期间被
        # 外部触碰会丢掉预编辑文本（拼音消失、候选窗还在），极其影响输入体验。
        # 链接胶囊只在程序化插入（上传/粘贴/预填）、失焦与发送前渲染。
        self._entry_has_links = False
        # 链接整块删除：光标在链接块内/紧邻边界时，一次删掉整个 [name](url)
        self.entry.bind("<BackSpace>", self._entry_link_backspace)
        self.entry.bind("<Delete>", self._entry_link_delete)
        self.send_btn = self._btn(inp, t("send"), self._send, kind="accent",
                                  parent_bg=CARD, radius=12, padx=22, pady=8,
                                  font=(UI_FONT, 11, "bold"))
        self.send_btn.pack(side="right", padx=(0, 12), pady=8)
        # 生成中显示；点击真正中断当前回合（下一块/工具节点前生效）
        self.stop_btn = self._btn(inp, t("chat.stop"), self._stop_agent,
                                  parent_bg=CARD, radius=12, padx=14, pady=8,
                                  font=(UI_FONT, 11, "bold"))
        self._stopping = False
        # 朗读：合成/播放期间显示，可随时打断
        self.tts_stop_btn = self._btn(inp, t("tts.stop"), self._stop_tts,
                                      parent_bg=CARD, radius=12, padx=12, pady=8,
                                      font=(UI_FONT, 11))
        self._tts_proc = None
        self._tts_gen = 0
        self.media_row = tk.Frame(inp, bg=CARD)
        _mk_labels = [l for l, _ in self._media_kinds]
        _mk_codes = [c for _, c in self._media_kinds]
        _mk_label_of = dict(zip(_mk_codes, _mk_labels))
        try:
            _last_kind = str(ui_prefs.load(self.ws).get("media_kind") or "")
        except Exception as e:
            error_log.swallow("harness_gui._build_chat_tab.media_kind", e)
            _last_kind = ""
        if _last_kind not in _mk_codes:
            _last_kind = "image"
        self.media_kind = tk.StringVar(value=_last_kind)

        def _pick_mk(i, remember=True):
            self.media_kind.set(_mk_codes[i])
            mk_btn.set_text(_mk_labels[i] + "  ▾")
            self._on_media_kind_change()
            if remember:
                try:
                    ui_prefs.save(self.ws, {"media_kind": _mk_codes[i]})
                except Exception as e:
                    error_log.swallow("harness_gui._pick_mk.prefs", e)

        mk_menu = tk.Menu(self.media_row, tearoff=0, bg=ENTRY_BG, fg=TEXT,
                          activebackground=CYAN_DARK, activeforeground="#FFFFFF",
                          bd=0, relief="flat")
        for _i, _l in enumerate(_mk_labels):
            mk_menu.add_command(label=_l, command=lambda i=_i: _pick_mk(i))

        def _popup_mk():
            try:
                try:
                    _vals = config_store.read_values(self.env_path)
                except Exception:
                    _vals = {}
                _model = str(_vals.get("MEDIA_MODEL") or "")
                _cur = str(self.media_kind.get() or "image")
                if not media_gen.media_kind_available(_cur, _model):
                    # 当前类型已不可用（如模型从 Chroma 换成普通 checkpoint）→ 回到图片并持久化
                    _cur = "image"
                    self.media_kind.set("image")
                    mk_btn.set_text(_mk_labels[0] + "  ▾")
                    self._on_media_kind_change()
                    try:
                        ui_prefs.save(self.ws, {"media_kind": "image"})
                    except Exception as e:
                        error_log.swallow("harness_gui._popup_mk.prefs", e)
                for _j, _code in enumerate(_mk_codes):
                    if media_gen.media_kind_available(_code, _model):
                        mk_menu.entryconfigure(_j, state="normal", label=_mk_labels[_j])
                    else:
                        mk_menu.entryconfigure(
                            _j, state="disabled",
                            label=_mk_labels[_j] + " · " + t("media.kind.need_chroma"))
                mk_menu.tk_popup(mk_btn.winfo_rootx(),
                                 mk_btn.winfo_rooty() + mk_btn.winfo_height())
            finally:
                mk_menu.grab_release()

        mk_btn = self._btn(self.media_row, _mk_label_of[_last_kind] + "  ▾", _popup_mk,
                           parent_bg=CARD, radius=8, padx=8, pady=3,
                           font=(UI_FONT, 9))
        mk_btn.pack(side="left", padx=(12, 6), pady=(0, 4))
        tk.Label(self.media_row, text=t("media.steps"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9)).pack(side="left")
        self.media_steps = ttk.Entry(self.media_row, width=4, style="Settings.TEntry")
        self.media_steps.insert(0, "4")
        self.media_steps.pack(side="left", padx=(2, 8), pady=(0, 4))
        tk.Label(self.media_row, text=t("media.seed"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9)).pack(side="left")
        self.media_seed = ttk.Entry(self.media_row, width=7, style="Settings.TEntry")
        self.media_seed.insert(0, "0")
        self.media_seed.pack(side="left", padx=(2, 8), pady=(0, 4))
        tk.Label(self.media_row, text=t("media.mode_hint"), bg=CARD, fg=CYAN_DARK,
                 font=(UI_FONT, 9)).pack(side="left")
        try:
            self._on_media_kind_change()   # 记住的上次类型 → 对应默认步数
        except Exception as e:
            error_log.swallow("harness_gui._build_chat_tab.media_steps", e)
        self._entry_focus_out()

    def _link_block_at_cursor(self, keysym):
        """返回光标所在/紧邻的链接块 (start_mark, end_mark)；无则 None。
        BackSpace 看光标左侧，Delete 看光标右侧。"""
        try:
            pos = self.entry.index("insert")
            pos_n = int(self.entry.index(pos).split(".")[1])
            names = [m for m in self.entry.mark_names() if m.startswith("link_blk_") and m.endswith("_s")]
            for s_mark in names:
                i = s_mark[len("link_blk_"):-2]
                e_mark = f"link_blk_{i}_e"
                if s_mark not in self.entry.mark_names() or e_mark not in self.entry.mark_names():
                    continue
                s = self.entry.index(s_mark)
                e = self.entry.index(e_mark)
                if s.split(".")[0] != pos.split(".")[0]:
                    continue   # 不同行
                sn, en = int(s.split(".")[1]), int(e.split(".")[1])
                if keysym == "BackSpace":
                    # 光标在块内，或紧跟块尾（退格删整块）
                    if sn < pos_n <= en:
                        return (s_mark, e_mark)
                else:
                    # 光标在块内，或紧邻块首
                    if sn <= pos_n < en:
                        return (s_mark, e_mark)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._link_block_at_cursor", e)
        return None

    def _entry_delete_link_block(self, blk):
        """整块删除链接：先删该块内的胶囊 image（Text.delete 不移除嵌入图），
        再用 mark 删文本（mark 不受 image 增删影响，字符 index 会偏移）。"""
        try:
            bs, be = self.entry.index(blk[0]), self.entry.index(blk[1])
            # 反向删除块内的 chipimg 占位（Tk Text 没有 image_delete）
            ranges = self.entry.tag_ranges("chipimg")
            to_del = []
            for i in range(0, len(ranges), 2):
                p = self.entry.index(ranges[i])
                if bs <= p < be:
                    to_del.append((ranges[i], ranges[i+1]))
            for a, b in reversed(to_del):
                self.entry.delete(a, b)
            self.entry.delete(blk[0], blk[1])   # 用 mark 名删整块文本
            self.root.after_idle(self._entry_render_links)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._entry_delete_link_block", e)

    def _entry_link_backspace(self, event=None):
        if not getattr(self, "_entry_has_links", False):
            return None   # 普通输入/输入法组字期间不碰 Text（见入口绑定注释）
        blk = self._link_block_at_cursor("BackSpace")
        if blk:
            self._entry_delete_link_block(blk)
            return "break"
        return None

    def _entry_link_delete(self, event=None):
        if not getattr(self, "_entry_has_links", False):
            return None
        blk = self._link_block_at_cursor("Delete")
        if blk:
            self._entry_delete_link_block(blk)
            return "break"
        return None

    # ---------------- 技能 ----------------
    def _build_skills_tab(self, tab: tk.Frame):
        bar = tk.Frame(tab, bg=CARD)
        bar.pack(side="top", fill="x", pady=(12, 8))
        tk.Label(bar, text=t("skills.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 15, "bold")).pack(side="left", padx=14, pady=10)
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
            top, columns=("name", "author", "desc", "trust", "dir"), show="headings",
            height=10, takefocus=0, style="Skill.Treeview")
        for col, text, width in (("name", t("col.name"), 150), ("author", t("col.author"), 130),
                                 ("desc", t("col.desc"), 330), ("trust", t("col.trust"), 80),
                                 ("dir", t("col.dir"), 130)):
            self.skill_tree.heading(col, text=text)
            self.skill_tree.column(col, width=width, anchor="w")
        self.skill_tree.pack(side="left", fill="both", expand=True, padx=10, pady=10)
        # 用原生 tk.Scrollbar（macOS 上是深色圆角、无箭头），与下方预览滚动条样式一致
        sb = tk.Scrollbar(top, orient="vertical", command=self.skill_tree.yview,
                          bg=CARD, troughcolor=CARD, bd=0, highlightthickness=0)
        sb.pack(side="right", fill="y", pady=10, padx=(0, 2))
        self.skill_tree.configure(yscrollcommand=sb.set)
        self.skill_tree.tag_configure("odd", background=CARD_ALT)
        self.skill_tree.tag_configure("even", background=CARD)
        self.skill_tree.tag_configure("active", background=CYAN, foreground=NAVY_DEEP)
        self.skill_tree.bind("<<TreeviewSelect>>", self._skill_selected)
        self.skill_tree.bind("<Button-1>", self._no_focus, add="+")
        tk.Label(bottom, text=t("skill.preview"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 10)).pack(side="top", anchor="w", padx=14, pady=(8, 2))
        self.skill_view = scrolledtext.ScrolledText(
            bottom, wrap="word", font=("Menlo", 10), bg=CARD, fg=TEXT,
            relief="flat", borderwidth=0, padx=14, pady=6, takefocus=0)
        self.skill_view.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        # 可选中复制但不承接焦点：state 必须 normal（disabled 的 Text 鼠标拖选无效），
        # 用 _readonly_key 拦截键盘编辑；失焦选区靠 inactiveselectbackground 保持可见。
        self.skill_view.configure(selectbackground=SELECT_BG, selectforeground=SELECT_FG,
                                  inactiveselectbackground=SELECT_BG)
        self.skill_view.bind("<KeyPress>", self._readonly_key, add="+")
        self.skill_view.bind("<Button-1>", self._no_focus, add="+")

    # ---------------- 设置 ----------------
    def _build_settings_tab(self, tab: tk.Frame):
        top = tk.Frame(tab, bg=CARD)
        top.pack(side="top", fill="x", pady=(12, 8))
        tk.Label(top, text=t("settings.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 15, "bold")).pack(side="left", padx=14, pady=10)
        # 显示 API key：作为整个模型区的全局开关，放在标题栏右侧
        show = tk.BooleanVar(value=False)
        def toggle():
            for k in ("LOCAL_API_KEY", "DASHSCOPE_API_KEY"):
                self.setting_entries[k].configure(show="" if show.get() else "*")
        ttk.Checkbutton(top, style="Settings.TCheckbutton", text=t("show.key"), variable=show,
                        command=toggle).pack(side="right", padx=14, pady=10)
        self._btn(top, t("io.manage"), self._open_session_io_window,
                  parent_bg=CARD, radius=9, padx=14, pady=4, width=100).pack(
            side="right", padx=(0, 6), pady=10)
        # 六个子页（模型 / 上下文 / 媒体 / 超时 / 语音 / 后端）用等宽按钮切换；
        # 每个子页独立滚动（模型等普通页统一 Canvas + Scrollbar），保存按钮固定在下方。
        sub_bar = tk.Frame(tab, bg=BG)
        sub_bar.pack(side="top", fill="x", padx=14, pady=(2, 6))
        body = tk.Frame(tab, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 6))
        self._settings_canvases = {}
        scroll_pages = {}

        def _scroll_page(key):
            """给设置子页套 Canvas + Scrollbar（与对话区/TTS/后端页同款细条）。"""
            outer = tk.Frame(body, bg=BG)
            outer.place(relx=0, rely=0, relwidth=1, relheight=1)
            canvas = tk.Canvas(outer, bg=BG, highlightthickness=0, bd=0)
            sb = tk.Scrollbar(outer, orient="vertical", command=canvas.yview,
                              width=10, bg=BG, troughcolor=BG, relief="flat",
                              bd=0, highlightthickness=0)
            canvas.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            canvas.pack(side="left", fill="both", expand=True)
            content = tk.Frame(canvas, bg=BG)
            win = canvas.create_window((0, 0), window=content, anchor="nw")

            def _update_sb(*_):
                try:
                    bbox = canvas.bbox("all")
                    need = bool(bbox and bbox[3] > canvas.winfo_height() + 1)
                    if need and not sb.winfo_manager():
                        sb.pack(side="right", fill="y", before=canvas)
                    elif not need and sb.winfo_manager():
                        sb.pack_forget()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._settings_scroll_update", e)

            def _content_cfg(*_):
                canvas.configure(scrollregion=canvas.bbox("all"))
                _update_sb()

            def _canvas_cfg(e):
                canvas.itemconfigure(win, width=max(1, e.width))
                _update_sb()

            def _wheel(e):
                step = -1 if getattr(e, "delta", 0) > 0 else 1
                canvas.yview_scroll(step, "units")
                return "break"

            content.bind("<Configure>", _content_cfg)
            canvas.bind("<Configure>", _canvas_cfg)
            canvas.bind("<MouseWheel>", _wheel)
            content.bind("<MouseWheel>", _wheel)
            sb.bind("<MouseWheel>", _wheel)
            self._settings_canvases[key] = canvas
            scroll_pages[key] = outer
            return content

        model_page = _scroll_page("model")
        ctx_page = _scroll_page("context")
        media_page = _scroll_page("media")
        task_page = _scroll_page("task")
        tts_page = tk.Frame(body, bg=BG)
        backend_page = tk.Frame(body, bg=BG)
        for p in (tts_page, backend_page):
            p.place(relx=0, rely=0, relwidth=1, relheight=1)

        sub_buttons = {}
        sub_pages = {"model": scroll_pages["model"],
                     "context": scroll_pages["context"], "media": scroll_pages["media"],
                     "task": scroll_pages["task"], "tts": tts_page,
                     "backend": backend_page}
        def show_sub(key):
            sub_pages[key].tkraise()
            self._settings_sub = key
            c = self._settings_canvases.get(key)
            if c is not None:
                try:
                    c.yview_moveto(0)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI.show_sub", e)
            for k, b in sub_buttons.items():
                b.configure(style=("Settings.SubActive.TButton" if k == key
                                   else "Settings.Sub.TButton"))
            if key == "backend":
                self._refresh_backends(silent=True)
            elif key == "media":
                try:
                    self._refresh_combo_async("MEDIA_MODEL")
                except Exception as e:
                    error_log.swallow("harness_gui.show_sub.media", e)
            elif key == "tts":
                fn = getattr(self, "_tts_sync_fn", None)
                if callable(fn):
                    self.root.after_idle(fn)
        for i, (key, label) in enumerate((("model", t("settings.sub.model")),
                                          ("context", t("settings.sub.context")),
                                          ("media", t("settings.sub.media")),
                                          ("task", t("settings.sub.task")),
                                          ("tts", t("settings.sub.tts")),
                                          ("backend", t("settings.sub.backend")))):
            b = ttk.Button(sub_bar, text=label, style="Settings.Sub.TButton",
                           command=lambda k=key: show_sub(k))
            # 六个页签等宽平分：grid + uniform，避免「后端」这种短词只占一小截
            b.grid(row=0, column=i, sticky="ew", padx=(0, 6))
            sub_bar.columnconfigure(i, weight=1, uniform="settings-sub")
            sub_buttons[key] = b
        show_sub("model")

        # 模型子页：本地 / 云两卡片上下堆叠，按内容自然高度排布；超出视口滚动。
        left = tk.Frame(model_page, bg=CARD)
        left.pack(side="top", fill="x", pady=(0, 8))
        right = tk.Frame(model_page, bg=CARD)
        right.pack(side="top", fill="x")
        # 上下文子页：卡片按内容自然高度、靠上排布
        lower_ctx = tk.Frame(ctx_page, bg=CARD)
        lower_ctx.pack(fill="x")

        self.setting_vars: dict[str, tk.StringVar] = {}
        self.setting_entries: dict[str, ttk.Entry] = {}
        # 记忆写入门槛的开关在「长期记忆」面板里（设置页保持一屏不滚动）；
        # 这里仍要建 var，否则 _save_settings 遍历 DEFAULTS 会 KeyError。
        self.setting_vars["HARNESS_MEMORY_CONFIRM"] = tk.StringVar(
            value=config_store.DEFAULTS["HARNESS_MEMORY_CONFIRM"])

        # 尺寸令牌：所有间距以设计单位表示，实际像素 = 单位 × scale（当前固定 1.0）。
        M = {
            "pad_x": 20,           # 卡片左右内边距
            "field_y": 5,          # 字段行上下
            "section_y": (18, 6),  # 小节标题上下
            "line_y": (0, 10),     # 小节分隔线下
            "row_y": 5,            # 复选框/开关行上下
            "entry_pad": (10, 9),  # 输入框内边距
            "full_y": 2,           # 说明文字上下
            "hint_y": (2, 1),      # 提示文字上下
            "warn_y": (1, 4),      # 警告文字上下
            "font_field": 11,      # 字段/输入字号
            "font_hint": 9,        # 提示文字字号
            "font_section": 11,    # 小节标题字号
        }
        # 缩放边界（比例，非 px）
        MIN_SCALE, FIT_RATIO, SCALE_EPS = 0.55, 0.95, 0.02
        scale_items = []  # (widget, pady_token, padx_token or None)

        def _px(token, s):
            if isinstance(token, tuple):
                return tuple(max(0, round(v * s)) for v in token)
            return max(0, round(token * s))

        def _reg(widget, pad_y, pad_x=None):
            scale_items.append((widget, pad_y, pad_x))

        def make_builder(parent):
            r = [0]
            def section(title):
                lab = ttk.Label(parent, text=title, style="Settings.Section.TLabel")
                lab.grid(row=r[0], column=0, columnspan=2, sticky="w",
                         padx=_px(M["pad_x"], 1), pady=_px(M["section_y"], 1))
                _reg(lab, "section_y", "pad_x")
                line = tk.Frame(parent, bg=LINE, height=1)
                line.grid(row=r[0] + 1, column=0, columnspan=2, sticky="ew",
                          padx=_px(M["pad_x"], 1), pady=_px(M["line_y"], 1))
                _reg(line, "line_y", "pad_x")
                r[0] += 2
            def field(label, key, secret=False, combo=False):
                lab = ttk.Label(parent, text=label, style="Settings.Field.TLabel")
                lab.grid(row=r[0], column=0, sticky="w",
                         padx=_px(M["pad_x"], 1), pady=_px(M["field_y"], 1))
                _reg(lab, "field_y", "pad_x")
                var = tk.StringVar()
                if combo:
                    # 可编辑下拉：候选异步刷新，用户仍可直接输入任意值
                    ent = ttk.Combobox(parent, textvariable=var, width=38,
                                       style="Settings.TEntry", state="normal")
                    ent.bind("<FocusIn>",
                             lambda e, k=key: self._refresh_combo_async(k), add="+")
                else:
                    ent = ttk.Entry(parent, textvariable=var, width=40,
                                    style="Settings.TEntry", show="*" if secret else "")
                ent.grid(row=r[0], column=1, sticky="ew",
                         padx=(_px(M["field_y"], 1), _px(M["pad_x"], 1)),
                         pady=_px(M["field_y"], 1))
                _reg(ent, "field_y")
                ent.bind("<FocusOut>", self._setting_entry_focus_out, add="+")
                self.setting_vars[key] = var
                self.setting_entries[key] = ent
                r[0] += 1
            def full(widget, pady=None, **kw):
                pad = pady if pady is not None else ("full_y", None)
                # 允许调用方传 token 名，或沿用默认 full_y
                tok = pad if isinstance(pad, str) else "full_y"
                widget.grid(row=r[0], column=0, columnspan=2, sticky="w",
                            padx=_px(M["pad_x"], 1), pady=_px(M[tok], 1), **kw)
                _reg(widget, tok, "pad_x")
                r[0] += 1
            parent.columnconfigure(1, weight=1)
            return section, field, full, r

        def _grid_reg(widget, row, pad_y="row_y", pad_x="pad_x"):
            """开关行：按 token 设置 grid 内边距并纳入统一缩放。"""
            widget.grid(row=row, column=0, columnspan=2, sticky="ew",
                        padx=_px(M[pad_x], 1), pady=_px(M[pad_y], 1))
            _reg(widget, pad_y, pad_x)

        secL, fldL, fullL, rL = make_builder(left)
        secR, fldR, fullR, rR = make_builder(right)
        media_card = tk.Frame(media_page, bg=CARD)
        media_card.pack(side="top", fill="x")
        secM, fldM, fullM, rM = make_builder(media_card)
        # 协议自动识别，不再让用户选；保留隐藏变量供 _save_settings 使用
        if "MEDIA_PROTOCOL" not in self.setting_vars:
            self.setting_vars["MEDIA_PROTOCOL"] = tk.StringVar(
                value=config_store.DEFAULTS["MEDIA_PROTOCOL"])
        # OpenAI 兼容路径：默认值即可，服务商不一致时在 .env 覆盖
        for _k in ("MEDIA_OPENAI_EDIT_PATH", "MEDIA_OPENAI_VIDEO_PATH",
                   "MEDIA_OPENAI_STATUS_PATH"):
            self.setting_vars[_k] = tk.StringVar(
                value=config_store.DEFAULTS[_k])
        secC, fldC, fullC, rC = make_builder(lower_ctx)
        task_card = tk.Frame(task_page, bg=CARD)
        task_card.pack(side="top", fill="x")
        secT, fldT, fullT, rT = make_builder(task_card)
        tts_canvas = tk.Canvas(tts_page, bg=BG, highlightthickness=0, bd=0)
        self._settings_canvases["tts"] = tts_canvas
        tts_sb = tk.Scrollbar(tts_page, orient="vertical", command=tts_canvas.yview,
                              width=10, bg=BG, troughcolor=BG, relief="flat",
                              bd=0, highlightthickness=0)
        tts_canvas.configure(yscrollcommand=tts_sb.set)
        tts_sb.pack(side="right", fill="y")
        tts_canvas.pack(side="left", fill="both", expand=True)
        tts_card = tk.Frame(tts_canvas, bg=CARD)
        tts_win = tts_canvas.create_window((0, 0), window=tts_card, anchor="nw")
        def _tts_scroll_update(*_):
            try:
                bbox = tts_canvas.bbox("all")
                need = bool(bbox and bbox[3] > tts_canvas.winfo_height() + 1)
                if need and not tts_sb.winfo_manager():
                    tts_sb.pack(side="right", fill="y", before=tts_canvas)
                elif not need and tts_sb.winfo_manager():
                    tts_sb.pack_forget()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._build_settings_tab._tts_scroll_update", e)

        def _tts_card_cfg(e=None):
            tts_canvas.configure(scrollregion=tts_canvas.bbox("all"))
            _tts_scroll_update()

        def _tts_canvas_cfg(e):
            tts_canvas.itemconfigure(tts_win, width=e.width)
            _tts_scroll_update()

        tts_card.bind("<Configure>", _tts_card_cfg)
        tts_canvas.bind("<Configure>", _tts_canvas_cfg)
        def _tts_wheel(e):
            tts_canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")
            return "break"

        for _w in (tts_canvas, tts_card):
            _w.bind("<MouseWheel>", _tts_wheel)
        secV, fldV, fullV, rV = make_builder(tts_card)

        self._media_probe_labels = {}

        def _probe_row(parent, which: str, full_fn):
            """一行「检测」按钮 + 状态标签（设置 → 模型/媒体/语音共用）。"""
            row = tk.Frame(parent, bg=CARD)
            btn = self._btn(row, t("media.probe.btn"),
                            lambda w=which: self._media_probe_async(w),
                            parent_bg=CARD, radius=8, padx=10, pady=4,
                            font=(UI_FONT, 9))
            btn.pack(side="left")
            lbl = tk.Label(row, text=t("media.probe.hint"), bg=CARD, fg=MUTED,
                           font=(UI_FONT, 9), justify="left", anchor="w")
            lbl.pack(side="left", padx=(8, 0))
            self._media_probe_labels[which] = lbl
            full_fn(row, pady="hint_y")

        # ---- 左列：本地模型 ----
        secL(t("section.local"))
        fldL(t("field.base_url"), "LOCAL_BASE_URL")
        _probe_row(left, "local", fullL)
        fldL(t("field.model"), "LOCAL_MODEL", combo=True)
        fldL(t("field.api_key"), "LOCAL_API_KEY", secret=True)
        fldL(t("field.temperature"), "LOCAL_TEMPERATURE")
        fldL(t("field.max_tokens"), "LOCAL_MAX_TOKENS")
        self._local_ctx_info = None
        self._max_tokens_hint = tk.Label(
            left, text=t("local.max_tokens_hint"), bg=CARD, fg=MUTED,
            font=(UI_FONT, 9), wraplength=900, justify="left")
        fullL(self._max_tokens_hint, pady="hint_y")

        # ---- 右上：云模型 ----
        secR(t("section.cloud"))
        fldR(t("field.base_url"), "DATA_BASE_URL")
        _probe_row(right, "cloud", fullR)
        fldR(t("field.model"), "DATA_MODEL", combo=True)
        fldR(t("field.api_key"), "DASHSCOPE_API_KEY", secret=True)
        fldR(t("field.cloud_query_limit"), "HARNESS_CLOUD_QUERY_LIMIT")
        fullR(tk.Label(right, text=t("cloud.limit_hint"), bg=CARD, fg=MUTED,
                       font=(UI_FONT, 9), wraplength=900, justify="left"),
              pady="hint_y")

        # ---- 媒体生成（直接生成 / 原生工具）----
        secM(t("section.media"))
        fldM(t("field.media_base"), "MEDIA_BASE_URL")
        _probe_row(media_card, "media", fullM)
        fldM(t("field.media_model"), "MEDIA_MODEL", combo=True)
        fldM(t("field.media_image_width"), "MEDIA_IMAGE_WIDTH")
        fldM(t("field.media_image_height"), "MEDIA_IMAGE_HEIGHT")
        fldM(t("field.media_key"), "MEDIA_API_KEY", secret=True)
        # 视频工作流：URL 可独立填，模型名全部按 ComfyUI 文件名
        secM(t("section.media_video"))
        fldM(t("field.media_video_base"), "MEDIA_VIDEO_BASE_URL")
        _probe_row(media_card, "video", fullM)
        fldM(t("field.media_video_model"), "MEDIA_VIDEO_MODEL", combo=True)
        fldM(t("field.media_i2v_model"), "MEDIA_I2V_MODEL", combo=True)
        fldM(t("field.media_video_clip"), "MEDIA_VIDEO_CLIP", combo=True)
        fldM(t("field.media_video_vae"), "MEDIA_VIDEO_VAE", combo=True)
        fldM(t("field.media_video_width"), "MEDIA_VIDEO_WIDTH")
        fldM(t("field.media_video_height"), "MEDIA_VIDEO_HEIGHT")
        fldM(t("field.media_video_duration"), "MEDIA_VIDEO_DURATION")
        fullM(tk.Label(media_card, text=t("media.params_hint"), bg=CARD, fg=MUTED,
                       font=(UI_FONT, 9), wraplength=900, justify="left"),
              pady="hint_y")
        # 音乐生成（ACE-Step 1.5 REST API）
        secM(t("section.media_audio"))
        fldM(t("field.media_audio_base"), "MEDIA_AUDIO_BASE_URL")
        _probe_row(media_card, "audio", fullM)
        fldM(t("field.media_audio_model"), "MEDIA_AUDIO_MODEL")
        fldM(t("field.media_audio_duration"), "MEDIA_AUDIO_DURATION")
        fldM(t("field.media_audio_guidance"), "MEDIA_AUDIO_GUIDANCE")
        fldM(t("field.media_audio_bpm"), "MEDIA_AUDIO_BPM")
        fldM(t("field.media_audio_key_scale"), "MEDIA_AUDIO_KEY_SCALE")
        fldM(t("field.media_audio_language"), "MEDIA_AUDIO_LANGUAGE")
        fldM(t("field.media_audio_format"), "MEDIA_AUDIO_FORMAT")
        fullM(tk.Label(media_card, text=t("media.cfg_hint"), bg=CARD, fg=MUTED,
                       font=(UI_FONT, 9), wraplength=900, justify="left"),
              pady="hint_y")

        # ---- 模型与任务超时（用户可调，单位秒；本地/云模型 timeout 也在这里）----
        secT(t("section.task_limits"))
        fldT(t("field.timeout"), "LOCAL_TIMEOUT")
        fldT(t("field.cloud_timeout"), "CLOUD_TIMEOUT")
        fldT(t("field.job_timeout"), "HARNESS_JOB_TIMEOUT")
        fldT(t("field.task_wait"), "HARNESS_TASK_WAIT")
        fldT(t("field.child_timeout"), "HARNESS_CHILD_TIMEOUT")
        fldT(t("field.media_image_timeout"), "MEDIA_IMAGE_TIMEOUT")
        fldT(t("field.media_video_timeout"), "MEDIA_VIDEO_TIMEOUT")
        fldT(t("field.media_audio_timeout"), "MEDIA_AUDIO_TIMEOUT")
        fullT(tk.Label(task_card, text=t("task.limits_hint"), bg=CARD, fg=MUTED,
                       font=(UI_FONT, 9), wraplength=900, justify="left"),
              pady="hint_y")
        # 关窗行为（macOS 默认转后台，其它平台默认退出；任何平台都可显式设置）
        close_bg = tk.StringVar(
            value="1" if config_store.close_to_background({}) else "0")
        self.setting_vars["CLOSE_TO_BACKGROUND"] = close_bg
        fullT(ttk.Checkbutton(task_card, text=t("app.close_background"),
                              variable=close_bg, onvalue="1", offvalue="0",
                              style="Settings.TCheckbutton"))

        # ---- 语音朗读（auto 自动探测 / speech / openai / piper / say）----
        secV(t("section.tts"))
        tts_engine = tk.StringVar(value=config_store.DEFAULTS["TTS_ENGINE"])
        self.setting_vars["TTS_ENGINE"] = tts_engine
        _codes = tuple(tts.engine_choices())
        _labels = [t(f"tts.engine.{c}") for c in _codes]
        _labels_disp = [x + "  ▾" for x in _labels]
        _r = rV[0]
        _lab = ttk.Label(tts_card, text=t("field.tts_engine"),
                         style="Settings.Field.TLabel")
        _lab.grid(row=_r, column=0, sticky="w",
                  padx=_px(M["pad_x"], 1), pady=_px(M["field_y"], 1))
        try:
            _i0 = _codes.index(str(tts_engine.get()))
        except ValueError:
            _i0 = 0

        def _pick_engine(i):
            tts_engine.set(_codes[i])
            eng_btn.set_text(_labels_disp[i])

        eng_menu = tk.Menu(tts_card, tearoff=0, bg=ENTRY_BG, fg=TEXT,
                           activebackground=CYAN_DARK, activeforeground="#FFFFFF",
                           bd=0, relief="flat")
        for _i, _l in enumerate(_labels):
            eng_menu.add_command(label=_l, command=lambda i=_i: _pick_engine(i))

        def _popup_eng():
            try:
                eng_menu.tk_popup(eng_btn.winfo_rootx(),
                                  eng_btn.winfo_rooty() + eng_btn.winfo_height())
            finally:
                eng_menu.grab_release()

        eng_btn = self._btn(tts_card, _labels_disp[_i0], _popup_eng, parent_bg=CARD,
                            radius=8, padx=10, pady=4, font=(UI_FONT, 10))
        eng_btn.grid(row=_r, column=1, sticky="w",
                     padx=(_px(M["field_y"], 1), _px(M["pad_x"], 1)),
                     pady=_px(M["field_y"], 1))
        rV[0] += 1
        secV(t("section.tts_common"))
        fldV(t("field.tts_max_chars"), "TTS_MAX_CHARS")
        tts_auto = tk.StringVar(value=config_store.DEFAULTS["TTS_AUTO_READ"])
        self.setting_vars["TTS_AUTO_READ"] = tts_auto
        fullV(ttk.Checkbutton(tts_card, text=t("tts.auto_read"), variable=tts_auto,
                              onvalue="1", offvalue="0",
                              style="Settings.TCheckbutton"))
        preview_row = tk.Frame(tts_card, bg=CARD)
        self._tts_preview_btn = self._btn(preview_row, t("tts.preview"),
                                          self._tts_preview_toggle,
                                          parent_bg=CARD, radius=8, padx=10, pady=4,
                                          font=(UI_FONT, 10))
        self._tts_preview_btn.pack(side="left")
        self._tts_preview_label = tk.Label(preview_row, text=t("tts.preview_hint"),
                                           bg=CARD, fg=MUTED, font=(UI_FONT, 9),
                                           justify="left", anchor="w")
        self._tts_preview_label.pack(side="left", padx=(8, 0))
        fullV(preview_row, pady="hint_y")
        self._tts_engine_labels = {}
        self._tts_previewing = False

        # 只显示当前引擎的参数；off 时只保留通用项
        prov_holder = tk.Frame(tts_card, bg=CARD)
        prov_holder.grid(row=rV[0], column=0, columnspan=2, sticky="ew")
        prov_holder.pack_propagate(False)
        prov_holder.configure(height=1)
        rV[0] += 1

        speech_frame = tk.Frame(prov_holder, bg=CARD)
        secVS, fldVS, fullVS, rVS = make_builder(speech_frame)
        secVS(t("section.tts_speech"))
        sp_engine = tk.StringVar(value=config_store.DEFAULTS["TTS_SPEECH_ENGINE"])
        self.setting_vars["TTS_SPEECH_ENGINE"] = sp_engine
        _sp_opts = tuple(_backends.SPEECH_ENGINES)
        _sr = rVS[0]
        ttk.Label(speech_frame, text=t("field.tts_speech_engine"),
                  style="Settings.Field.TLabel").grid(
            row=_sr, column=0, sticky="w",
            padx=_px(M["pad_x"], 1), pady=_px(M["field_y"], 1))

        def _pick_sp(v):
            sp_engine.set(v)
            sp_btn.set_text(v + "  ▾")

        sp_menu = tk.Menu(speech_frame, tearoff=0, bg=ENTRY_BG, fg=TEXT,
                          activebackground=CYAN_DARK, activeforeground="#FFFFFF",
                          bd=0, relief="flat")
        for _v in _sp_opts:
            sp_menu.add_command(label=_v, command=lambda v=_v: _pick_sp(v))

        def _popup_sp():
            try:
                sp_menu.tk_popup(sp_btn.winfo_rootx(),
                                 sp_btn.winfo_rooty() + sp_btn.winfo_height())
            finally:
                sp_menu.grab_release()

        sp_btn = self._btn(speech_frame, str(sp_engine.get() or "cosyvoice") + "  ▾",
                           _popup_sp, parent_bg=CARD, radius=8, padx=10, pady=4,
                           font=(UI_FONT, 10))
        sp_btn.grid(row=_sr, column=1, sticky="w",
                    padx=(_px(M["field_y"], 1), _px(M["pad_x"], 1)),
                    pady=_px(M["field_y"], 1))
        def _sp_code(*_):
            sp_btn.set_text(str(sp_engine.get() or "cosyvoice") + "  ▾")

        sp_engine.trace_add("write", _sp_code)
        rVS[0] += 1
        # CLI / 模型目录 / tokenizer / 额外参数不进界面：自动探测，必要时可写 .env
        for _k in ("TTS_CLI", "TTS_BUNDLE_DIR", "TTS_TOKENIZER", "TTS_SPEECH_ARGS",
                   "TTS_AUTO_ORDER", "TTS_PIPER_CLI", "TTS_PIPER_MODEL", "TTS_PIPER_ARGS"):
            self.setting_vars[_k] = tk.StringVar(value=config_store.DEFAULTS[_k])
        fldVS(t("field.tts_speech_model"), "TTS_SPEECH_MODEL", combo=True)
        fullVS(tk.Label(speech_frame, text=t("tts.model_hint"), bg=CARD, fg=MUTED,
                        font=(UI_FONT, 9), wraplength=880, justify="left"),
               pady="hint_y")
        fldVS(t("field.tts_ref"), "TTS_REF_AUDIO")
        fldVS(t("field.tts_ref_text"), "TTS_REF_TEXT")
        fldVS(t("field.tts_language"), "TTS_LANGUAGE")
        _sp_probe = tk.Label(speech_frame, text=t("tts.probe.idle"), bg=CARD, fg=MUTED,
                             font=(UI_FONT, 9), justify="left", anchor="w",
                             wraplength=880)
        self._tts_engine_labels["speech"] = _sp_probe
        fullVS(_sp_probe, pady="hint_y")

        openai_frame = tk.Frame(prov_holder, bg=CARD)
        secVO, fldVO, fullVO, rVO = make_builder(openai_frame)
        secVO(t("section.tts_openai"))
        fldVO(t("field.tts_base"), "TTS_BASE_URL")
        _probe_row(openai_frame, "tts", fullVO)
        fldVO(t("field.tts_model"), "TTS_MODEL", combo=True)
        fldVO(t("field.tts_voice"), "TTS_VOICE")
        fldVO(t("field.tts_speed"), "TTS_SPEED")
        fldVO(t("field.tts_instructions"), "TTS_INSTRUCTIONS")
        fullVO(tk.Label(openai_frame, text=t("tts.openai_hint"), bg=CARD, fg=MUTED,
                        font=(UI_FONT, 9), wraplength=880, justify="left"),
               pady="hint_y")
        fldVO(t("field.tts_key"), "TTS_API_KEY", secret=True)
        _oai_probe = tk.Label(openai_frame, text=t("tts.probe.idle"), bg=CARD, fg=MUTED,
                              font=(UI_FONT, 9), justify="left", anchor="w",
                              wraplength=880)
        self._tts_engine_labels["openai"] = _oai_probe
        fullVO(_oai_probe, pady="hint_y")

        say_frame = tk.Frame(prov_holder, bg=CARD)
        secVY, fldVY, fullVY, rVY = make_builder(say_frame)
        secVY(t("section.tts_say"))
        fldVY(t("field.tts_say_voice"), "TTS_SAY_VOICE", combo=True)
        fldVY(t("field.tts_say_rate"), "TTS_SAY_RATE")
        fullVY(tk.Label(say_frame, text=t("tts.say_hint"), bg=CARD, fg=MUTED,
                        font=(UI_FONT, 9), wraplength=880, justify="left"),
               pady="hint_y")
        _say_probe = tk.Label(say_frame, text=t("tts.probe.idle"), bg=CARD, fg=MUTED,
                              font=(UI_FONT, 9), justify="left", anchor="w",
                              wraplength=880)
        self._tts_engine_labels["say"] = _say_probe
        fullVY(_say_probe, pady="hint_y")

        auto_frame = tk.Frame(prov_holder, bg=CARD)
        secVA, fldVA, fullVA, rVA = make_builder(auto_frame)
        secVA(t("section.tts_auto"))
        self.setting_vars["TTS_AUTO_PREFER"] = tk.StringVar(
            value=config_store.DEFAULTS["TTS_AUTO_PREFER"])
        _prefer_codes = ("auto",) + tuple(c for c in tts.engine_choices()
                                         if c not in ("auto", "off"))
        _prefer_labels = [t(f"tts.engine.{c}") for c in _prefer_codes]
        _pref_var = self.setting_vars["TTS_AUTO_PREFER"]

        def _pick_pref(i):
            _pref_var.set(_prefer_codes[i])
            pref_btn.set_text(_prefer_labels[i] + "  ▾")
            self._refresh_tts_probe()

        pref_menu = tk.Menu(auto_frame, tearoff=0, bg=ENTRY_BG, fg=TEXT,
                            activebackground=CYAN_DARK, activeforeground="#FFFFFF",
                            bd=0, relief="flat")
        for _i, _l in enumerate(_prefer_labels):
            pref_menu.add_command(label=_l, command=lambda i=_i: _pick_pref(i))

        def _popup_pref():
            try:
                pref_menu.tk_popup(pref_btn.winfo_rootx(),
                                   pref_btn.winfo_rooty() + pref_btn.winfo_height())
            finally:
                pref_menu.grab_release()

        try:
            _pi = _prefer_codes.index(str(_pref_var.get()))
        except ValueError:
            _pi = 0
        pref_btn = self._btn(auto_frame, _prefer_labels[_pi] + "  ▾", _popup_pref,
                             parent_bg=CARD, radius=8, padx=10, pady=4,
                             font=(UI_FONT, 10))
        _pref_lab = ttk.Label(auto_frame, text=t("field.tts_auto_prefer"),
                              style="Settings.Field.TLabel")
        _pref_lab.grid(row=rVA[0], column=0, sticky="w",
                       padx=_px(M["pad_x"], 1), pady=_px(M["field_y"], 1))
        _reg(_pref_lab, "field_y", "pad_x")
        pref_btn.grid(row=rVA[0], column=1, sticky="w",
                      padx=(_px(M["field_y"], 1), _px(M["pad_x"], 1)),
                      pady=_px(M["field_y"], 1))
        _reg(pref_btn, "field_y")
        rVA[0] += 1
        self._tts_probe_label = tk.Label(auto_frame, bg=CARD, fg=MUTED,
                                         font=(UI_FONT, 9), justify="left",
                                         wraplength=880, anchor="w")
        def _refresh_tts_probe(*, refresh: bool = False):
            """刷新探测状态：合并表单当前值后交给后台线程，结果走主线程队列。"""
            try:
                self._refresh_tts_probe_async()
            except Exception as e:
                error_log.swallow("harness_gui._tts_probe", e)

        self._refresh_tts_probe = _refresh_tts_probe
        self._tts_pref_btn = pref_btn
        self._tts_prefer_codes = _prefer_codes
        self._tts_prefer_labels = _prefer_labels
        self._tts_probe_label.configure(text=t("tts.auto_probe_hint"))
        fullVA(self._tts_probe_label, pady="hint_y")

        piper_frame = tk.Frame(prov_holder, bg=CARD)
        secVP, fldVP, fullVP, rVP = make_builder(piper_frame)
        secVP(t("section.tts_piper"))
        fldVP(t("field.tts_piper_model"), "TTS_PIPER_MODEL", combo=True)
        fullVP(tk.Label(piper_frame, text=t("tts.piper_hint"), bg=CARD, fg=MUTED,
                        font=(UI_FONT, 9), wraplength=880, justify="left"),
               pady="hint_y")
        _piper_probe = tk.Label(piper_frame, text=t("tts.probe.idle"), bg=CARD, fg=MUTED,
                                font=(UI_FONT, 9), justify="left", anchor="w",
                                wraplength=880)
        self._tts_engine_labels["piper"] = _piper_probe
        fullVP(_piper_probe, pady="hint_y")

        sapi_frame = tk.Frame(prov_holder, bg=CARD)
        secVW, fldVW, fullVW, rVW = make_builder(sapi_frame)
        secVW(t("section.tts_sapi"))
        fldVW(t("field.tts_sapi_voice"), "TTS_SAPI_VOICE")
        fldVW(t("field.tts_sapi_rate"), "TTS_SAPI_RATE")
        fullVW(tk.Label(sapi_frame, text=t("tts.sapi_hint"), bg=CARD, fg=MUTED,
                        font=(UI_FONT, 9), wraplength=880, justify="left"),
               pady="hint_y")
        _sapi_probe = tk.Label(sapi_frame, text=t("tts.probe.idle"), bg=CARD, fg=MUTED,
                               font=(UI_FONT, 9), justify="left", anchor="w",
                               wraplength=880)
        self._tts_engine_labels["sapi"] = _sapi_probe
        fullVW(_sapi_probe, pady="hint_y")

        espeak_frame = tk.Frame(prov_holder, bg=CARD)
        secVE, fldVE, fullVE, rVE = make_builder(espeak_frame)
        secVE(t("section.tts_espeak"))
        fldVE(t("field.tts_espeak_voice"), "TTS_ESPEAK_VOICE")
        fldVE(t("field.tts_espeak_speed"), "TTS_ESPEAK_SPEED")
        fullVE(tk.Label(espeak_frame, text=t("tts.espeak_hint"), bg=CARD, fg=MUTED,
                        font=(UI_FONT, 9), wraplength=880, justify="left"),
               pady="hint_y")
        _espeak_probe = tk.Label(espeak_frame, text=t("tts.probe.idle"), bg=CARD, fg=MUTED,
                                 font=(UI_FONT, 9), justify="left", anchor="w",
                                 wraplength=880)
        self._tts_engine_labels["espeak"] = _espeak_probe
        fullVE(_espeak_probe, pady="hint_y")

        def _tts_sync(*_):
            for f in (auto_frame, speech_frame, openai_frame, piper_frame, say_frame,
                      sapi_frame, espeak_frame):
                f.pack_forget()
            chosen = {"auto": auto_frame, "speech": speech_frame,
                      "openai": openai_frame, "piper": piper_frame,
                      "say": say_frame, "sapi": sapi_frame,
                      "espeak": espeak_frame}.get(str(tts_engine.get() or "off"))
            if chosen is not None:
                chosen.pack(fill="x")
            self._tts_active_frame = chosen
            # 只有真正显示设置 → 语音子页时才做探测与重排；启动时隐藏页里的
            # update_idletasks 会触发全界面布局，白耗 1 秒以上。
            if not (getattr(self, "current_tab", "") == "settings"
                    and getattr(self, "_settings_sub", "") == "tts"):
                return
            if chosen is not None:
                # 探测含网络/文件扫描：放后台线程，结果走主线程队列更新控件
                self._refresh_tts_probe_async()
                prov_holder.update_idletasks()
                # 显式给高度，避免 pack_forget 后残留上一块的旧高度
                prov_holder.configure(height=max(1, chosen.winfo_reqheight()))
            else:
                prov_holder.configure(height=1)
            tts_card.update_idletasks()
            try:
                tts_canvas.configure(scrollregion=tts_canvas.bbox("all"))
                _tts_scroll_update()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._build_settings_tab._tts_sync", e)
        self._tts_sync_fn = _tts_sync

        def _on_code(*_):
            raw = str(tts_engine.get())
            if raw == "cosyvoice":     # 旧配置：cosyvoice -> speech
                tts_engine.set("speech")
                return
            if raw in _codes:
                eng_btn.set_text(_labels_disp[_codes.index(raw)])
            else:
                eng_btn.set_text(t(f"tts.engine.{raw}") + "  ▾")
            _tts_sync()

        tts_engine.trace_add("write", _on_code)
        _tts_sync()

        # ---- 上下文子页：压缩 + 历史回查（发送侧折叠；记录永不改动）----
        secC(t("section.context"))
        ctx_row = tk.Frame(lower_ctx, bg=CARD)
        _grid_reg(ctx_row, rC[0])
        rC[0] += 1
        var = tk.StringVar(value=self.setting_vars.get(
            "HARNESS_CTX_COMPACT", config_store.DEFAULTS["HARNESS_CTX_COMPACT"]))
        self.setting_vars["HARNESS_CTX_COMPACT"] = var
        ttk.Checkbutton(ctx_row, style="Settings.TCheckbutton", text=t("perm.ctx_compact"), variable=var,
                        onvalue="auto", offvalue="off").pack(side="left")
        hist_row = tk.Frame(lower_ctx, bg=CARD)
        _grid_reg(hist_row, rC[0])
        rC[0] += 1
        var = tk.StringVar(value=self.setting_vars.get(
            "HARNESS_HISTORY_TOOLS", config_store.DEFAULTS["HARNESS_HISTORY_TOOLS"]))
        self.setting_vars["HARNESS_HISTORY_TOOLS"] = var
        ttk.Checkbutton(hist_row, style="Settings.TCheckbutton", text=t("perm.history_tools"), variable=var,
                        onvalue="1", offvalue="0").pack(side="left")
        fldC(t("field.history_tool_max"), "HARNESS_HISTORY_TOOL_MAX")
        auto_win_row = tk.Frame(lower_ctx, bg=CARD)
        _grid_reg(auto_win_row, rC[0])
        rC[0] += 1
        var = tk.StringVar(value=self.setting_vars.get(
            "HARNESS_CTX_AUTO_WINDOW", config_store.DEFAULTS["HARNESS_CTX_AUTO_WINDOW"]))
        self.setting_vars["HARNESS_CTX_AUTO_WINDOW"] = var
        ttk.Checkbutton(auto_win_row, style="Settings.TCheckbutton",
                        text=t("perm.ctx_auto_window"), variable=var,
                        onvalue="1", offvalue="0").pack(side="left")
        fldC(t("field.ctx_window"), "HARNESS_CONTEXT_WINDOW")
        self._ctx_window_hint = tk.Label(
            lower_ctx, text=t("ctx.window_hint"), bg=CARD, fg=MUTED,
            font=(UI_FONT, 9), wraplength=900, justify="left")
        fullC(self._ctx_window_hint, pady="hint_y")
        fldC(t("field.ctx_trigger"), "HARNESS_CTX_TRIGGER")
        fldC(t("field.ctx_target"), "HARNESS_CTX_TARGET")
        fldC(t("field.ctx_keep"), "HARNESS_CTX_KEEP_TURNS")
        fullC(tk.Label(lower_ctx, text=t("perm.context_hint"), bg=CARD, fg=MUTED,
                       font=(UI_FONT, 9), wraplength=900, justify="left"),
              pady="hint_y")

        # ---- 间距/字号缩放工具（当前固定 1.0；内容超出时由各子页滚动）----
        # 每个间距注册为 (控件, 令牌名)，实际像素 = 令牌 × scale。
        _style = ttk.Style(self.root)
        self._setting_scale_last = [None]

        def _apply_scale(f):
            f = max(MIN_SCALE, min(1.0, f))
            for w, tok_y, tok_x in scale_items:
                try:
                    kw = {"pady": _px(M[tok_y], f)}
                    if tok_x:
                        kw["padx"] = _px(M[tok_x], f)
                    w.grid_configure(**kw)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._build_settings_tab._apply_scale", e)
            _style.configure("Settings.TEntry",
                             padding=(_px(M["entry_pad"][0], f),
                                      _px(M["entry_pad"][1], f)),
                             font=(UI_FONT, max(9, round(M["font_field"] * f))))
            _style.configure("Settings.TCheckbutton",
                             font=(UI_FONT, max(9, round(M["font_field"] * f))))
            # 字段/小节字号随 scale 只改 Settings.* 专用样式；
            # 全局面板（确认条 / 决策卡 / 任务卡）的 Field.TLabel 保持原字号。
            _style.configure("Settings.Field.TLabel",
                             font=(UI_FONT, max(9, round(M["font_field"] * f))))
            _style.configure("Settings.Section.TLabel",
                             font=(UI_FONT, max(9, round(M["font_section"] * f)), "bold"))

        _apply_scale(1.0)
        tab.update_idletasks()
        _tts_sync()

        # 后端页：状态是探活出来的，切换/点击都会异步刷新
        self._build_backend_page(backend_page)

        # 保存按钮：内容区下方的固定条，切到任何子页都可见可点
        save_bar = tk.Frame(tab, bg=BG)
        save_bar.pack(side="bottom", fill="x", padx=14, pady=(0, 10))
        self._btn(save_bar, t("save.apply"), self._save_settings, kind="accent",
                  parent_bg=BG, radius=11, padx=20, pady=9,
                  font=(UI_FONT, 11, "bold")).pack(side="right")

    # ---------------- 更新与维护（安全 → 更新与维护） ----------------
    def _updates_dir(self) -> Path:
        return app_paths.user_dir() / "updates"

    def _channel_label(self, ch: str) -> str:
        return t("maint.channel.beta" if ch == "beta" else "maint.channel.stable")

    def _format_update_error(self, code: str, detail: str = "") -> str:
        key = f"update.err.{code or 'unknown'}"
        base = t(key) if key in i18n.TEXT else t("update.err.unknown")
        detail = str(detail or "").strip()
        if detail:
            return t("update.err.with_detail", base=base, detail=detail[:220])
        return base

    def _format_update_exception(self, exc: BaseException) -> str:
        if isinstance(exc, updater.UpdateError):
            return self._format_update_error(exc.code, exc.detail)
        return self._format_update_error("unknown", f"{type(exc).__name__}: {exc}")

    def _block_reason_text(self, reason: str) -> str:
        key = f"maint.block.{reason or ''}"
        return t(key) if key in i18n.TEXT else t("maint.block.generic")

    def _build_maintenance_page(self, page: tk.Frame):
        card = tk.Frame(page, bg=CARD)
        card.pack(fill="x")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=20, pady=(14, 12))

        try:
            info = updater.current_build_info()
        except Exception as e:
            error_log.swallow("harness_gui._build_maintenance_page.info", e)
            info = {"version": app_meta.APP_VERSION, "channel": app_meta.APP_CHANNEL,
                    "frozen": app_paths.is_frozen(), "updatable": False,
                    "update_block_reason": "", "mode": "source"}
        self._update_info = info
        tk.Label(inner, text=t("maint.title"), bg=CARD, fg=CYAN_DARK,
                 font=(UI_FONT, 11, "bold")).pack(anchor="w")
        ch = str(info.get("channel") or app_meta.APP_CHANNEL or "beta")
        cur_line = t(
            "maint.current",
            version=app_meta.display_version(str(info.get("version") or app_meta.APP_VERSION)),
            channel=self._channel_label(ch),
            runtime=t("maint.runtime.app" if info.get("frozen") else "maint.runtime.source"))
        self._update_current_lbl = tk.Label(
            inner, text=cur_line, bg=CARD, fg=TEXT, font=(UI_FONT, 11),
            anchor="w", justify="left", wraplength=780)
        self._update_current_lbl.pack(fill="x", pady=(6, 2))
        if not info.get("updatable"):
            tk.Label(inner, text=self._block_reason_text(str(info.get("update_block_reason") or "")),
                     bg=CARD, fg=WARN_FG, font=(UI_FONT, 10), anchor="w",
                     justify="left", wraplength=780).pack(fill="x", pady=(2, 2))
        tk.Label(inner, text=t("maint.hint"), bg=CARD, fg=MUTED, font=(UI_FONT, 9),
                 anchor="w", justify="left", wraplength=780).pack(fill="x", pady=(4, 10))

        # 更新目标：stable main / beta（检查时两个分支都会看，安装用选中的分支）
        ch_row = tk.Frame(inner, bg=CARD)
        ch_row.pack(fill="x", pady=(0, 8))
        tk.Label(ch_row, text=t("maint.channel_row"), bg=CARD, fg=TEXT,
                 font=(UI_FONT, 10)).pack(side="left")
        initial = getattr(self, "_update_channel_choice", None)
        if initial not in app_meta.BRANCHES:
            initial = ch if ch in app_meta.BRANCHES else "beta"
        self._update_channel_var = tk.StringVar(value=initial)
        for val, label_key in (("main", "maint.channel.stable"),
                               ("beta", "maint.channel.beta")):
            tk.Radiobutton(ch_row, text=t(label_key), variable=self._update_channel_var,
                           value=val, command=self._on_update_channel_change,
                           bg=CARD, fg=TEXT, selectcolor=CARD, activebackground=CARD,
                           activeforeground=TEXT, highlightthickness=0, bd=0,
                           font=(UI_FONT, 10)).pack(side="left", padx=(12, 0))

        btn_row = tk.Frame(inner, bg=CARD)
        btn_row.pack(fill="x", pady=(0, 8))
        updatable = bool(info.get("updatable"))
        self._update_check_btn = self._btn(
            btn_row, t("update.check"), self._check_updates,
            parent_bg=CARD, radius=9, padx=12, pady=6)
        self._update_check_btn.pack(side="left")
        self._update_install_btn = self._btn(
            btn_row, t("update.install"), self._install_update, kind="accent",
            parent_bg=CARD, radius=9, padx=12, pady=6)
        self._update_install_btn.pack(side="left", padx=(8, 0))
        self._btn(btn_row, t("update.release_page"),
                  lambda: webbrowser.open(app_meta.RELEASES_URL),
                  parent_bg=CARD, radius=9, padx=12, pady=6).pack(side="left", padx=(8, 0))

        self._update_status_lbl = tk.Label(
            inner, text="", bg=CARD, fg=TEXT, font=(UI_FONT, 10),
            anchor="w", justify="left", wraplength=780)
        self._update_status_lbl.pack(fill="x", pady=(2, 2))
        self._update_last_lbl = tk.Label(
            inner, text="", bg=CARD, fg=MUTED, font=(UI_FONT, 9),
            anchor="w", justify="left", wraplength=780)
        self._update_last_lbl.pack(fill="x", pady=(2, 0))
        self._render_update_status()

        tk.Frame(inner, bg=LINE, height=1).pack(fill="x", pady=(14, 10))
        tk.Label(inner, text=t("maint.clean_section"), bg=CARD, fg=CYAN_DARK,
                 font=(UI_FONT, 11, "bold")).pack(anchor="w")
        tk.Label(inner, text=t("maint.clean_hint"), bg=CARD, fg=MUTED, font=(UI_FONT, 9),
                 anchor="w", justify="left", wraplength=780).pack(fill="x", pady=(6, 8))
        junk_row = tk.Frame(inner, bg=CARD)
        junk_row.pack(fill="x")
        self._junk_btn = self._btn(junk_row, t("maint.clean_btn"), self._clean_app_junk,
                                   parent_bg=CARD, radius=9, padx=12, pady=6)
        self._junk_btn.pack(side="left")
        self._junk_status_lbl = tk.Label(junk_row, text="", bg=CARD, fg=MUTED,
                                         font=(UI_FONT, 9), anchor="w")
        self._junk_status_lbl.pack(side="left", padx=(10, 0))
        if getattr(self, "_junk_busy", False):
            try:
                self._junk_btn.set_enabled(False)
            except Exception as e:
                error_log.swallow("harness_gui._build_maintenance_page.junk_btn", e)

    def _can_install_update(self, channel: str, status: dict | None) -> bool:
        if not isinstance(status, dict) or status.get("error"):
            return False
        rel = str(status.get("relation") or "")
        current_ch = str((getattr(self, "_update_info", {}) or {}).get("channel") or "")
        if rel == "newer":
            return True
        # 跨通道切换允许（包括显式回退到更低的稳定版）；当前通道内只有更新才可安装
        if channel != current_ch and rel in ("older", "same", "local_newer", "unknown"):
            return True
        return False

    def _on_update_channel_change(self):
        try:
            self._update_channel_choice = self._update_channel_var.get()
        except Exception as e:
            error_log.swallow("harness_gui._on_update_channel_change", e)
        self._render_update_status()

    def _render_update_status(self):
        lbl = getattr(self, "_update_status_lbl", None)
        if lbl is None:
            return
        try:
            if not lbl.winfo_exists():
                return
        except Exception as e:
            error_log.swallow("harness_gui._render_update_status.exists", e)
            return
        checking = bool(getattr(self, "_update_checking", False))
        statuses = getattr(self, "_update_statuses", None) or {}
        if checking:
            text = t("update.checking")
            fg = MUTED
        elif statuses:
            lines = []
            for branch in app_meta.BRANCHES:
                st = statuses.get(branch) or {}
                label = self._channel_label(branch)
                if st.get("error"):
                    lines.append(t("update.branch_err", label=label,
                                   err=self._format_update_error(st.get("error"),
                                                                 st.get("error_detail", ""))))
                    continue
                ver = st.get("display_version") or (
                    app_meta.display_version(st.get("version")) if st.get("version") else "—")
                rel_key = str(st.get("relation") or "unknown")
                rel_key = rel_key if f"update.rel.{rel_key}" in i18n.TEXT else "unknown"
                lines.append(t(
                    "update.branch_item", label=label, version=ver,
                    sha=st.get("short_sha") or "—",
                    date=(st.get("date") or "")[:10] or "—",
                    relation=t(f"update.rel.{rel_key}")))
                if st.get("message"):
                    lines.append("    " + t("update.branch_msg", msg=str(st["message"])[:110]))
            text = "\n".join(lines)
            fg = TEXT
        else:
            text = ""
            fg = TEXT
        try:
            lbl.configure(text=text, fg=fg)
        except Exception as e:
            error_log.swallow("harness_gui._render_update_status.label", e)

        # 上次更新结果
        last_lbl = getattr(self, "_update_last_lbl", None)
        if last_lbl is not None:
            try:
                last = updater.last_update_info(self._updates_dir())
                if not isinstance(last, dict):
                    last_text = t("update.last_none")
                else:
                    raw_when = str(last.get("finished_at") or "")
                    when = raw_when[:16].replace("T", " ")
                    try:
                        import datetime as _dt
                        when = _dt.datetime.fromisoformat(
                            raw_when.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
                    except (ValueError, TypeError, OSError) as e:
                        error_log.swallow("harness_gui._render_update_status.time", e)
                    if last.get("ok"):
                        last_text = t("update.last_ok", time=when,
                                      version=last.get("to_version") or "—",
                                      sha=str(last.get("to_commit") or "")[:7] or "—")
                    else:
                        last_text = t("update.last_fail", time=when,
                                      err=self._format_update_error(
                                          str(last.get("error") or "unknown"),
                                          str(last.get("error_detail") or "")))
                last_lbl.configure(text=last_text)
            except Exception as e:
                error_log.swallow("harness_gui._render_update_status.last", e)

        install_btn = getattr(self, "_update_install_btn", None)
        if install_btn is not None:
            info = getattr(self, "_update_info", {}) or {}
            sel = ""
            try:
                sel = self._update_channel_var.get()
            except Exception as e:
                error_log.swallow("harness_gui._render_update_status.channel", e)
            ok = (not checking and bool(info.get("updatable"))
                  and self._can_install_update(sel, statuses.get(sel)))
            try:
                install_btn.set_enabled(bool(ok))
            except Exception as e:
                error_log.swallow("harness_gui._render_update_status.install", e)

    def _check_updates(self, then_install: bool = False):
        if getattr(self, "_update_checking", False):
            return
        if getattr(self, "_update_progress_win", None) is not None:
            return
        info = getattr(self, "_update_info", None) or updater.current_build_info()
        self._update_info = info
        self._update_checking = True
        self._update_then_install = bool(then_install)
        self._render_update_status()

        def worker():
            try:
                res = updater.check_all(info)
            except Exception as e:
                res = {"current": info, "channels": {}, "error": f"{type(e).__name__}: {e}"}
            try:
                self.q.put(("update_checked", res))
            except Exception as e:
                error_log.swallow("harness_gui._check_updates.worker.put", e)

        threading.Thread(target=worker, daemon=True).start()

    def _install_update(self):
        statuses = getattr(self, "_update_statuses", None) or {}
        if getattr(self, "_update_checking", False):
            return
        try:
            ch = self._update_channel_var.get()
        except Exception as e:
            error_log.swallow("harness_gui._install_update.channel", e)
            return
        if not statuses:
            self._toast(t("update.need_check"))
            self._check_updates(then_install=True)
            return
        st = statuses.get(ch) or {}
        if st.get("error"):
            messagebox.showerror(
                t("update.error_title"),
                self._format_update_error(str(st.get("error")), str(st.get("error_detail") or "")),
                parent=self.root)
            return
        if not self._can_install_update(ch, st):
            messagebox.showinfo(t("update.uptodate_title"),
                                t("update.uptodate", channel=self._channel_label(ch)),
                                parent=self.root)
            return
        info = getattr(self, "_update_info", None) or updater.current_build_info()
        if not info.get("updatable"):
            messagebox.showerror(
                t("update.error_title"),
                self._block_reason_text(str(info.get("update_block_reason") or "")),
                parent=self.root)
            return
        if self._busy_guard():
            return
        active, _n = self._has_active_work()
        method = t("update.confirm_method.frozen" if info.get("mode") == "frozen_source"
                   else "update.confirm_method.source")
        if info.get("dirty"):
            method += "\n" + t("update.confirm_dirty")
        ver = st.get("display_version") or app_meta.display_version(str(st.get("version") or ""))
        body = t("update.confirm_body",
                 channel=self._channel_label(ch), version=ver or "—",
                 sha=st.get("short_sha") or "—", method=method,
                 active=t("update.confirm_active") if active else t("update.confirm_active_none"))
        if getattr(self, "_update_progress_win", None) is not None:
            return
        if not messagebox.askyesno(t("update.confirm_title"), body, parent=self.root):
            return
        self._open_update_progress(ch, st, info)

    def _close_update_progress(self):
        win = getattr(self, "_update_progress_win", None)
        self._update_progress_win = None
        self._update_progress_lbl = None
        self._update_progress_bar = None
        self._update_cancel_btn = None
        self._update_launched = False
        if win is not None:
            try:
                win.destroy()
            except Exception as e:
                error_log.swallow("harness_gui._close_update_progress", e)

    def _cancel_update_progress(self):
        if getattr(self, "_update_launched", False):
            return
        ev = getattr(self, "_update_cancel", None)
        if ev is not None:
            ev.set()
        self._close_update_progress()
        self._toast(t("update.err.cancelled"))

    def _open_update_progress(self, channel: str, status: dict, info: dict):
        win = tk.Toplevel(self.root)
        win.title(t("update.window_title"))
        win.transient(self.root)
        win.resizable(False, False)
        frame = tk.Frame(win, bg=CARD)
        frame.pack(fill="both", expand=True, padx=18, pady=16)
        lbl = tk.Label(frame, text=t("update.preparing"), bg=CARD, fg=TEXT,
                       font=(UI_FONT, 11), justify="left", wraplength=420)
        lbl.pack(anchor="w")
        bar = ttk.Progressbar(frame, maximum=100, length=420, mode="determinate")
        bar.pack(fill="x", pady=(10, 8))
        cancel_btn = self._btn(frame, t("cancel"), self._cancel_update_progress,
                               parent_bg=CARD, radius=8, padx=12, pady=5)
        cancel_btn.pack(side="right")
        self._update_progress_win = win
        self._update_progress_lbl = lbl
        self._update_progress_bar = bar
        self._update_cancel_btn = cancel_btn
        self._update_launched = False
        cancel = threading.Event()
        self._update_cancel = cancel
        win.protocol("WM_DELETE_WINDOW", self._cancel_update_progress)

        def progress_cb(pct):
            try:
                self.q.put(("update_progress", int(pct)))
            except Exception as e:
                error_log.swallow("harness_gui._open_update_progress.progress", e)

        def worker():
            try:
                plan = updater.prepare_update(
                    channel, status, info, updates_dir=self._updates_dir(),
                    progress=progress_cb, cancel=cancel)
                if cancel.is_set():
                    raise updater.UpdateError("cancelled", "")
                self.q.put(("update_phase", "launching"))
                handle = updater.start_updater(plan, info, updates_dir=self._updates_dir())
                ok, err = updater.wait_updater_ready(handle, timeout=15.0)
                if cancel.is_set():
                    raise updater.UpdateError("cancelled", "")
                if not ok:
                    raise updater.UpdateError("worker_failed", err)
                self.q.put(("update_ready", handle))
            except Exception as e:
                try:
                    self.q.put(("update_error", e))
                except Exception as e2:
                    error_log.swallow("harness_gui._open_update_progress.worker", e2)

        threading.Thread(target=worker, daemon=True).start()

    def _clean_app_junk(self):
        if getattr(self, "_junk_busy", False):
            return
        self._junk_busy = True
        btn = getattr(self, "_junk_btn", None)
        if btn is not None:
            try:
                btn.set_enabled(False)
            except Exception as e:
                error_log.swallow("harness_gui._clean_app_junk.btn", e)
        lbl = getattr(self, "_junk_status_lbl", None)
        if lbl is not None:
            try:
                lbl.configure(text=t("maint.clean_scanning"))
            except Exception as e:
                error_log.swallow("harness_gui._clean_app_junk.lbl", e)

        def worker():
            try:
                info = getattr(self, "_update_info", None) or updater.current_build_info()
                items = app_cleanup.scan(
                    root=info.get("source_root") or None,
                    user_dir=app_paths.user_dir(),
                    app_path=(info.get("app_path") or None))
                self.q.put(("junk_scanned", items))
            except Exception as e:
                self.q.put(("junk_error", f"{type(e).__name__}: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_junk_ui(self):
        self._junk_busy = False
        btn = getattr(self, "_junk_btn", None)
        if btn is not None:
            try:
                if btn.winfo_exists():
                    btn.set_enabled(True)
            except Exception as e:
                error_log.swallow("harness_gui._finish_junk_ui", e)

    def _handle_junk_scanned(self, items):
        lbl = getattr(self, "_junk_status_lbl", None)
        if lbl is not None:
            try:
                lbl.configure(text="")
            except Exception as e:
                error_log.swallow("harness_gui._handle_junk_scanned.lbl", e)
        if not items:
            self._finish_junk_ui()
            messagebox.showinfo(t("maint.clean_confirm_title"), t("maint.clean_none"),
                                parent=self.root)
            return
        total = app_cleanup.total_size(items)
        details = []
        for it in items:
            key = f"junk.{it.key}"
            label = t(key) if key in i18n.TEXT else it.key
            details.append(t("maint.clean_item", label=label, n=it.entries,
                             size=app_cleanup.format_bytes(it.bytes)))
        body = t("maint.clean_confirm", size=app_cleanup.format_bytes(total),
                 details="\n".join(details))
        if not messagebox.askyesno(t("maint.clean_confirm_title"), body, parent=self.root):
            self._finish_junk_ui()
            return
        if lbl is not None:
            try:
                lbl.configure(text=t("maint.clean_scanning"))
            except Exception as e:
                error_log.swallow("harness_gui._handle_junk_scanned.cleaning", e)

        def worker():
            try:
                res = app_cleanup.clean(items)
                self.q.put(("junk_cleaned", res))
            except Exception as e:
                self.q.put(("junk_error", f"{type(e).__name__}: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_show_update_notice(self):
        if getattr(self, "_update_notice_checked", False):
            return
        self._update_notice_checked = True
        try:
            notice = updater.consume_update_notice(self._updates_dir())
        except Exception as e:
            error_log.swallow("harness_gui._maybe_show_update_notice", e)
            return
        if not notice:
            return
        if notice.get("ok"):
            self._toast(t("update.done_toast",
                          version=app_meta.display_version(str(notice.get("to_version") or ""))))
        else:
            err = self._format_update_error(str(notice.get("error") or "unknown"),
                                            str(notice.get("error_detail") or ""))
            self._toast(t("update.failed_toast", err=err), error=True, ms=9000)

    # ---------------- 后端控制台（设置 → 后端） ----------------
    def _build_backend_page(self, page: tk.Frame):
        """本机后端：探活状态 + 模型库存 + 启停 / 释放内存 / 看日志。

        内容高度随模型数量变化，整页放进 Canvas 滚动，避免撑出窗口被保存条挡住。
        「本机后端」与「获取本地后端」分成两张卡片（与模型页的本地/云卡片一致）。
        """
        shell = tk.Frame(page, bg=BG)
        shell.pack(fill="both", expand=True)
        # 与对话区/TTS 页同款：原生 tk.Scrollbar（macOS 上是细条、无箭头），
        # 内容不超长时自动隐藏。
        canvas = tk.Canvas(shell, bg=BG, highlightthickness=0, bd=0)
        vsb = tk.Scrollbar(shell, orient="vertical", command=canvas.yview,
                           width=10, bg=BG, troughcolor=BG, relief="flat",
                           bd=0, highlightthickness=0)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        outer = tk.Frame(canvas, bg=BG)
        win = canvas.create_window((0, 0), window=outer, anchor="nw")
        self._backend_canvas = canvas
        if hasattr(self, "_settings_canvases"):
            self._settings_canvases["backend"] = canvas

        def _wheel(e):
            step = -1 if getattr(e, "delta", 0) > 0 else 1
            canvas.yview_scroll(step, "units")   # 与对话区一致：一次一格
            return "break"

        self._backend_wheel = _wheel

        def _update_sb(*_):
            try:
                bbox = canvas.bbox("all")
                need = bool(bbox and bbox[3] > canvas.winfo_height() + 1)
                if need and not vsb.winfo_manager():
                    vsb.pack(side="right", fill="y", before=canvas)
                elif not need and vsb.winfo_manager():
                    vsb.pack_forget()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._build_backend_page._update_sb", e)

        def _card_cfg(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            _update_sb()

        canvas.bind("<Configure>",
                    lambda e: (canvas.itemconfigure(win, width=max(1, e.width)),
                               _update_sb()))
        outer.bind("<Configure>", _card_cfg)
        canvas.bind("<MouseWheel>", _wheel)
        outer.bind("<MouseWheel>", _wheel)
        vsb.bind("<MouseWheel>", _wheel)

        # ---- 卡片 1：本机后端状态 / 启停选项 ----
        card = tk.Frame(outer, bg=CARD)
        card.pack(fill="x", pady=(0, 8))
        head = tk.Frame(card, bg=CARD)
        head.pack(fill="x", padx=18, pady=(14, 4))
        tk.Label(head, text=t("backend.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 13, "bold")).pack(side="left")
        self._btn(head, t("backend.refresh"), lambda: self._refresh_backends(),
                  parent_bg=CARD, radius=9, padx=12).pack(side="right")
        self._backend_list = tk.Frame(card, bg=CARD)
        self._backend_list.pack(fill="x", padx=18, pady=(8, 4))
        # 行容器与页脚分开：刷新时只重建变化的行，页脚不动
        self._backend_rows_frame = tk.Frame(self._backend_list, bg=CARD)
        self._backend_rows_frame.pack(fill="x", anchor="n")
        self._backend_rows = {}
        self._backend_sigs = {}
        self._backend_order = []
        opt = tk.Frame(card, bg=CARD)
        opt.pack(fill="x", padx=18, pady=(8, 12))
        for key, label, hint in (
                ("MEDIA_SLEEP_LLM", t("backend.sleep.label"), t("backend.sleep.hint")),
                ("HARNESS_ALLOW_BACKEND", t("backend.allow.label"),
                 t("backend.allow.hint"))):
            row = tk.Frame(opt, bg=CARD)
            row.pack(fill="x", pady=3)
            var = tk.StringVar(value=config_store.DEFAULTS.get(key, "0"))
            self.setting_vars[key] = var
            ttk.Checkbutton(row, style="Settings.TCheckbutton", text=label,
                            variable=var, onvalue="1",
                            offvalue="0").pack(side="left")
            tk.Label(row, text=hint, bg=CARD, fg=MUTED, font=(UI_FONT, 9),
                     anchor="w", justify="left",
                     wraplength=680).pack(side="left", padx=(10, 0))
        card.bind("<MouseWheel>", _wheel)
        self._bind_backend_wheel(head)
        self._bind_backend_wheel(opt)

        # ---- 卡片 2：获取本地后端 ----
        guide = tk.Frame(outer, bg=CARD)
        guide.pack(fill="x")
        guide.bind("<MouseWheel>", _wheel, add="+")
        gbox = tk.Frame(guide, bg=CARD)
        gbox.pack(fill="x", padx=18, pady=(12, 10))
        tk.Label(gbox, text=t("guide.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 13, "bold")).pack(anchor="w")
        tk.Label(gbox, text=t("guide.hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), anchor="w", justify="left",
                 wraplength=680).pack(anchor="w", pady=(2, 6))
        self._guide_rows_frame = tk.Frame(gbox, bg=CARD)
        self._guide_rows_frame.pack(fill="x", anchor="n")
        self._guide_sig_value = None
        tk.Label(self._guide_rows_frame, text=t("guide.checking"), bg=CARD,
                 fg=MUTED, font=(UI_FONT, 9)).pack(anchor="w")
        self._bind_backend_wheel(guide)
        # 可选命令等配置不在界面里改（.env 手填），但必须有变量供保存遍历
        for _k in ("BACKEND_COMFY_ROOT", "BACKEND_COMFY_START", "BACKEND_COMFY_STOP",
                   "BACKEND_LLM_START", "BACKEND_LLM_STOP",
                   "BACKEND_LLM_UNLOAD_CMD", "BACKEND_LLM_WAKE_CMD",
                   "BACKEND_TTS_START", "BACKEND_TTS_STOP"):
            if _k not in self.setting_vars:
                self.setting_vars[_k] = tk.StringVar(value=config_store.DEFAULTS[_k])

    def _bind_backend_wheel(self, widget):
        """把滚轮绑到滚动区里的每个子控件：鼠标停在任意一行都能滚。"""
        try:
            widget.bind("<MouseWheel>", self._backend_wheel, add="+")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._bind_backend_wheel", e)
        for c in widget.winfo_children():
            self._bind_backend_wheel(c)

    # ---------------- 获取本地后端（设置 → 后端 下方） ----------------
    @staticmethod
    def _guide_sig_of(items: list, can_ask: bool = False) -> str:
        keys = ("id", "state", "endpoint", "found_at", "command")
        data = [[i.get(k) for k in keys] for i in items]
        return json.dumps([data, bool(can_ask)], ensure_ascii=False)

    def _guide_assistant_available(self, items: list) -> bool:
        """有正在运行的本地模型服务才谈得上「让助手帮我装」（云端模型仅用于搜索）。"""
        for x in items:
            if x.get("group") == "llm" and x.get("state") == "running":
                return True
        for b in getattr(self, "_backend_items", []) or []:
            if b.get("name") == "llm" and b.get("running"):
                return True
        return False

    def _render_guide(self, items: list):
        frame = getattr(self, "_guide_rows_frame", None)
        if frame is None:
            return
        items = list(items or [])
        can_ask = self._guide_assistant_available(items)
        sig = self._guide_sig_of(items, can_ask)
        if sig == getattr(self, "_guide_sig_value", None):
            return
        self._guide_sig_value = sig
        for w in list(frame.winfo_children()):
            try:
                w.destroy()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._render_guide", e)
        if not items:
            tk.Label(frame, text=t("guide.checking"), bg=CARD, fg=MUTED,
                     font=(UI_FONT, 9)).pack(anchor="w")
            return
        last_group = None
        for info in items:
            grp = str(info.get("group") or "")
            if grp and grp != last_group:
                tk.Label(frame, text=t("guide.group." + grp), bg=CARD, fg=MUTED,
                         font=(UI_FONT, 9, "bold")).pack(anchor="w", pady=(4, 2))
                last_group = grp
            self._build_guide_row(frame, info, can_ask).pack(fill="x", pady=(0, 8))
        self._bind_backend_wheel(frame)

    def _build_guide_row(self, parent: tk.Frame, info: dict,
                         can_ask: bool = False) -> tk.Frame:
        eid = str(info.get("id") or "")
        state = str(info.get("state") or "missing")
        endpoint = str(info.get("endpoint") or "")
        found_at = str(info.get("found_at") or "")
        command = str(info.get("command") or "")
        url = str(info.get("url") or "")
        repo = str(info.get("repo") or "")
        row = tk.Frame(parent, bg=CARD)
        head = tk.Frame(row, bg=CARD)
        head.pack(fill="x")
        title = tk.Frame(head, bg=CARD)
        title.pack(side="left", anchor="w")
        tk.Label(title, text=str(info.get("name") or eid), bg=CARD, fg=TEXT,
                 font=(UI_FONT, 11, "bold")).pack(side="left")
        if state == "running":
            st, fg = t("guide.state.running"), CYAN_DARK
        elif state == "installed":
            st, fg = t("guide.state.installed"), MUTED
        else:
            st, fg = t("guide.state.missing"), MUTED
        tk.Label(title, text="● " + st, bg=CARD, fg=fg,
                 font=(UI_FONT, 9, "bold")).pack(side="left", padx=(8, 0))
        if state == "running":
            self._btn(head, t("guide.fill"),
                      lambda i=info: self._guide_fill(i),
                      parent_bg=CARD, radius=8, padx=10,
                      pady=4).pack(side="right", padx=(6, 0))
        else:
            if state == "missing" and can_ask:
                self._btn(head, t("guide.ask"),
                          lambda i=info: self._guide_ask(i),
                          parent_bg=CARD, radius=8, padx=10,
                          pady=4).pack(side="right", padx=(6, 0))
            if command and state == "missing":
                self._btn(head, t("guide.copy_cmd"),
                          lambda c=command: self._guide_copy_cmd(c),
                          parent_bg=CARD, radius=8, padx=10,
                          pady=4).pack(side="right", padx=(6, 0))
            if repo and repo != url:
                self._btn(head, "GitHub",
                          lambda u=repo: self._guide_open(u),
                          parent_bg=CARD, radius=8, padx=10,
                          pady=4).pack(side="right", padx=(6, 0))
            if url:
                self._btn(head, t("guide.open"),
                          lambda u=url: self._guide_open(u),
                          parent_bg=CARD, radius=8, padx=10,
                          pady=4).pack(side="right", padx=(6, 0))
        tk.Label(row, text=t("guide.desc." + eid), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), anchor="w", justify="left",
                 wraplength=700).pack(anchor="w", pady=(1, 0))
        if state == "running" and endpoint:
            tk.Label(row, text=t("guide.endpoint", url=endpoint), bg=CARD,
                     fg=CYAN_DARK, font=(UI_FONT, 9),
                     anchor="w").pack(anchor="w", pady=(1, 0))
        elif state == "installed" and found_at:
            line = t("guide.installed_at", path=found_at)
            hint = t("guide.start." + eid)
            if hint:
                line += " · " + hint
            tk.Label(row, text=line, bg=CARD, fg=MUTED, font=(UI_FONT, 9),
                     anchor="w", justify="left",
                     wraplength=700).pack(anchor="w", pady=(1, 0))
        return row

    def _guide_fill(self, info: dict):
        field = str(info.get("fill_field") or "")
        url = str(info.get("endpoint") or "")
        var = self.setting_vars.get(field) if field else None
        if var is None or not url:
            return
        var.set(url)
        self._toast(t("guide.filled", url=url))

    def _guide_open(self, url: str):
        try:
            if re.match(r"^https?://", str(url or ""), re.I):
                webbrowser.open(url)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._guide_open", e)

    def _guide_copy_cmd(self, command: str):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(command)
            self._toast(t("guide.copied_cmd"))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._guide_copy_cmd", e)

    def _guide_ask(self, info: dict):
        """把安装请求预填到对话框，由用户检查后自己发送。"""
        entry = getattr(self, "entry", None)
        if entry is None:
            return
        name = str(info.get("name") or info.get("id") or "")
        prompt = t("guide.ask_prompt", name=name, url=str(info.get("url") or ""))
        try:
            self._show_tab("chat")
            cur = entry.get("1.0", "end").strip()
            if cur == t("entry.placeholder"):
                cur = ""
            if cur:
                entry.insert("end", "\n" + prompt)
            else:
                entry.delete("1.0", "end")
                entry.insert("1.0", prompt)
            entry.configure(fg=TEXT)
            self._entry_render_links()
            entry.focus_set()
            self._toast(t("guide.asked"))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._guide_ask", e)

    def _refresh_backends(self, silent: bool = False):
        # 防重入：上一次探测还没回来就跳过这次，避免后台线程堆积
        if getattr(self, "_backend_probing", False):
            return
        self._backend_probing = True

        def _run():
            guide = []
            try:
                import backends
                vals = config_store.read_values(self.env_path)
                st = backends.status_all(vals, self.ws)
                try:
                    guide = backend_guide.scan(vals)
                except Exception as e:
                    error_log.swallow("harness_gui._refresh_backends.guide", e)
                    guide = []
                # 上次为媒体休眠、现在 LLM 服务已在跑：补一次唤醒并清状态
                try:
                    llm_up = any(x.get("name") == "llm" and x.get("running")
                                 for x in (st or []))
                    if llm_up and backends.read_state(self.ws):
                        res = backends.wake_llm(self.ws, vals)
                        try:
                            self.agent.audit.log(
                                "backend.wake", actor="system",
                                data={"reason": "panel_retry",
                                      "ok": bool(res.get("ok"))})
                        except Exception as e:
                            error_log.swallow("harness_gui.HarnessGUI._refresh_backends._run", e)
                        if res.get("ok"):
                            self.q.put(("backend", {
                                "action": "wake", "reason": "panel_retry",
                                "ok": True, "early": False, "freed": False,
                                "error": ""}))
                except Exception as e:
                    error_log.swallow("harness_gui._refresh_backends", e)
            except Exception as e:
                st = [{"name": "error", "running": False,
                       "error": f"{type(e).__name__}: {str(e)[:160]}"}]
            self.q.put(("backend_ui", ("probe", st, guide)))

        threading.Thread(target=_run, daemon=True, name="backend-probe").start()

    def _media_target(self, folder: str, name: str) -> str:
        """告诉用户这个文件该复制到「媒体」的哪个字段。"""
        low = str(name).lower()
        f = str(folder or "")
        if f == "checkpoints":
            return t("backend.target.chroma" if "chroma" in low
                     else "backend.target.image")
        if f == "diffusion_models":
            if "vace" in low:
                return t("backend.target.i2v")
            if "t2v" in low or "wan" in low:
                return t("backend.target.video")
            if "chroma" in low:
                return t("backend.target.chroma")
            return t("backend.target.diffusion")
        if f == "vae":
            return t("backend.target.vae" if "wan" in low
                     else "backend.target.auto")
        if f == "text_encoders":
            return t("backend.target.clip" if "umt5" in low
                     else "backend.target.auto")
        if "wan" in low:
            return t("backend.target.video")
        return t("backend.target.auto")

    def _open_model_dialog(self, name: str, info: dict):
        """模型清单：名字 + 该填到哪个媒体字段；双击一行复制名字。"""
        win = tk.Toplevel(self.root)
        disp = self._backend_display_name(name)
        win.title(t("backend.dialog.title", name=disp))
        win.configure(bg=CARD)
        win.transient(self.root)
        win.geometry("780x470")
        top = tk.Frame(win, bg=CARD)
        top.pack(fill="x", padx=14, pady=10)
        tk.Label(top, text=t("backend.dialog.title", name=disp), bg=CARD,
                 fg=HEADING_FG, font=(UI_FONT, 12, "bold")).pack(side="left")
        self._btn(top, t("close"), win.destroy, parent_bg=CARD,
                  radius=8, padx=12).pack(side="right")
        tk.Label(win, text=t("backend.dialog.copy_hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), anchor="w").pack(fill="x", padx=14)
        if name == "tts":
            tk.Label(win, text=t("tts.catalog_hint"), bg=CARD, fg=MUTED,
                     font=(UI_FONT, 9), anchor="w", justify="left",
                     wraplength=700).pack(fill="x", padx=14)
        wrap = tk.Frame(win, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=14, pady=(6, 12))
        tv = ttk.Treeview(wrap, columns=("model", "target"),
                          show="headings", height=14)
        tv.heading("model", text=t("backend.dialog.model"))
        tv.heading("target", text=t("backend.dialog.target"))
        tv.column("model", width=430, anchor="w")
        tv.column("target", width=210, anchor="w")
        sb = tk.Scrollbar(wrap, orient="vertical", command=tv.yview,
                          width=10, bg=CARD, troughcolor=CARD, relief="flat",
                          bd=0, highlightthickness=0)
        tv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tv.pack(side="left", fill="both", expand=True)

        current = str(info.get("current_model") or "")
        engine = str(info.get("engine") or "off")
        groups = info.get("model_groups") or {}
        rows: list[tuple[str, str]] = []
        if name == "tts":
            if engine == "say":
                cur_voice = str(info.get("model") or "")
                for v in _backends.say_voices():
                    note = f"{v['locale']} · {t('backend.target.tts_voice')}"
                    if v["name"] == cur_voice:
                        note += " · " + t("backend.current_short")
                    rows.append((v["name"], note))
            elif engine == "openai":
                for m in info.get("models") or []:
                    rows.append((str(m), t("backend.target.tts_model")))
            else:
                # speech / off：只列本机真正可用的模型（bundle + CLI 缓存），
                # 空目录与 speaker 编码器之类的组件会被过滤掉
                vals = config_store.read_values(self.env_path)
                for m in _backends.speech_models(vals):
                    fmt = str(m.get("fmt") or "mlx")
                    if fmt == "onnx":
                        # Piper 的 TTS_PIPER_MODEL 要完整 .onnx 路径，显示/复制 path
                        target = t("backend.target.tts_onnx")
                        disp = m["path"]
                    else:
                        target = (t("backend.target.tts_model")
                                  if m.get("engine") == "qwen3"
                                  else t("backend.target.tts_bundle"))
                        disp = m["name"]
                    rows.append((disp, target))
        elif groups:
            for folder in sorted(groups):
                for n in groups[folder]:
                    rows.append((str(n), self._media_target(folder, n)))
        else:
            for n in info.get("models") or []:
                n = str(n)
                if name == "llm":
                    rows.append((n, t("backend.target.llm_current" if n == current
                                      else "backend.target.llm")))
                elif name == "tts":
                    rows.append((n, t("backend.target.tts")))
                else:
                    rows.append((n, t("backend.target.auto")))
        shown = 0
        for model, target in rows:
            if not target:          # 自动使用、无需填写的组件不显示
                continue
            tv.insert("", "end", values=(model, target))
            shown += 1
        if not shown:
            tv.insert("", "end", values=(t("backend.no_fillable"), ""))

        def _copy(_e=None):
            sel = tv.selection()
            if not sel:
                return
            model = str(tv.item(sel[0], "values")[0])
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(model)
                self._toast(t("backend.copied", name=model))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._open_model_dialog._copy", e)

        tv.bind("<Double-1>", _copy)

    @staticmethod
    def _backend_display_name(name: str) -> str:
        return {"llm": "LLM", "comfyui": "ComfyUI", "acestep": "ACE-Step",
                "tts": "TTS"}.get(str(name or ""), str(name or ""))

    @staticmethod
    def _backend_sorted(items: list) -> list:
        """后端卡片显示顺序：LLM → ComfyUI → ACE-Step → TTS（其余按原顺序排在后面）。"""
        order = {"llm": 0, "comfyui": 1, "acestep": 2, "tts": 3}
        return sorted(list(items or []),
                      key=lambda x: order.get(str((x or {}).get("name") or ""), 99))

    @staticmethod
    def _backend_sig(info: dict) -> str:
        """只把会影响显示结果的字段算进签名，用来判断某一行要不要重画。"""
        import json as _json
        ram = info.get("ram_free")
        try:
            ram_gb = int(ram) // (1024 ** 3) if ram else None
        except Exception:
            ram_gb = None
        keys = ("running", "error", "queue_running", "queue_pending",
                "pid", "models", "loaded", "mode", "ready", "ondemand",
                "not_ready_reason")
        payload = {k: info.get(k) for k in keys}
        payload["ram_gb"] = ram_gb      # 只按 GB 比较，避免每次探活都重画
        return _json.dumps(payload, sort_keys=True, ensure_ascii=False,
                           default=str)

    def _build_backend_card(self, info: dict) -> tk.Frame:
        name = str(info.get("name") or "")
        running = bool(info.get("running"))
        err = info.get("error")
        card = tk.Frame(self._backend_rows_frame, bg=CARD)
        head = tk.Frame(card, bg=CARD)
        head.pack(fill="x")

        if name in ("comfyui", "tts", "llm", "acestep"):
            controllable = (name != "tts") or str(info.get("mode")) == "process"
        else:
            controllable = False
        if controllable:
            if info.get("can_stop"):
                self._btn(head, t("backend.stop"),
                          lambda n=name: self._backend_action("stop", n),
                          parent_bg=CARD, radius=8, padx=10,
                          pady=4).pack(side="right", padx=(6, 0))
            if info.get("can_start") and not running:
                self._btn(head, t("backend.start"),
                          lambda n=name: self._backend_action("start", n),
                          parent_bg=CARD, radius=8, padx=10,
                          pady=4).pack(side="right", padx=(6, 0))
        if name == "comfyui" and running:
            self._btn(head, t("backend.open"),
                      lambda: self._open_backend_ui("comfyui"),
                      parent_bg=CARD, radius=8, padx=10,
                      pady=4).pack(side="right", padx=(6, 0))
        if running and info.get("can_free"):
            self._btn(head, t("backend.free"),
                      lambda n=name: self._backend_action("free", n),
                      parent_bg=CARD, radius=8, padx=10,
                      pady=4).pack(side="right", padx=(6, 0))
        if name == "comfyui":
            self._btn(head, t("backend.log"),
                      lambda n=name: self._open_backend_log(n),
                      parent_bg=CARD, radius=8, padx=10,
                      pady=4).pack(side="right", padx=(6, 0))

        title = tk.Frame(head, bg=CARD)
        title.pack(side="left", anchor="w")
        tk.Label(title, text=self._backend_display_name(name), bg=CARD, fg=TEXT,
                 font=(UI_FONT, 12, "bold")).pack(side="left")
        mode = str(info.get("mode") or "process")
        if err:
            state, fg = t("backend.status.unknown"), MUTED
        elif name == "tts" and mode == "ondemand":
            state, fg = "● " + t("backend.status.ondemand"), CYAN_DARK
        elif name == "tts" and mode == "off":
            state, fg = "● " + t("backend.status.off"), MUTED
        elif running:
            state, fg = "● " + t("backend.status.running"), CYAN_DARK
        else:
            state, fg = "● " + t("backend.status.stopped"), MUTED
        tk.Label(title, text=state, bg=CARD, fg=fg,
                 font=(UI_FONT, 10, "bold")).pack(side="left", padx=(10, 0))

        roles = {"comfyui": t("backend.role.comfyui"),
                 "acestep": t("backend.role.acestep"),
                 "llm": t("backend.role.llm"),
                 "tts": t("backend.role.tts")}
        if roles.get(name):
            tk.Label(card, text=roles[name], bg=CARD, fg=MUTED,
                     font=(UI_FONT, 9)).pack(anchor="w", pady=(1, 0))

        bits = []
        if running and (info.get("queue_running") or info.get("queue_pending")):
            bits.append(t("backend.queue", r=info.get("queue_running") or 0,
                          p=info.get("queue_pending") or 0))
        loaded = info.get("loaded") or []
        if info.get("ram_free"):
            try:
                bits.append(t("backend.ram_free",
                              g=int(info["ram_free"]) // (1024 ** 3)))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._build_backend_card", e)
        if info.get("pid"):
            bits.append(f"pid {info['pid']}")
        if bits:
            tk.Label(card, text=" · ".join(bits), bg=CARD, fg=MUTED,
                     font=(UI_FONT, 9)).pack(anchor="w", pady=(1, 0))

        groups = info.get("model_groups") or {}
        names = info.get("models") or []
        summary = ""
        if name == "comfyui":
            if groups:
                summary = t("backend.models_summary", x=" · ".join(
                    f"{k} {len(v)}" for k, v in sorted(groups.items())))
            else:
                summary = t("backend.no_models")
        elif name == "tts":
            if names:
                summary = t("backend.models_summary",
                            x=", ".join(str(n) for n in names))
            elif str(info.get("engine") or "off") == "off":
                try:
                    _n = len(_backends.speech_models(
                        config_store.read_values(self.env_path)))
                except Exception:
                    _n = 0
                summary = t("backend.tts_available", n=_n)
        elif name == "llm":
            if names:
                summary = t("backend.models_n", n=len(names))
                summary += " · " + (
                    t("backend.loaded",
                      x=", ".join(str(x) for x in loaded)[:50])
                    if loaded else t("backend.loaded_none_short"))
            else:
                summary = t("backend.no_models")
        if summary:
            line = tk.Frame(card, bg=CARD)
            line.pack(fill="x", pady=(4, 0))
            tk.Label(line, text=summary, bg=CARD, fg=MUTED,
                     font=(UI_FONT, 9), anchor="w").pack(side="left")
            show_btn = bool(groups or names)
            if name == "tts":
                show_btn = True     # 未启用时也要能看到「有什么可选」
            if show_btn:
                self._btn(line, t("backend.view_models"),
                          lambda n=name, i=info: self._open_model_dialog(n, i),
                          parent_bg=CARD, radius=7, padx=8,
                          pady=2).pack(side="right")
        return card

    def _render_backends(self, items: list):
        if not hasattr(self, "_backend_rows_frame"):
            return
        items = self._backend_sorted(list(items or []))
        self._backend_items = items
        names = [str(i.get("name") or "") for i in items]
        if names != getattr(self, "_backend_order", None):
            # 后端集合变了：整页重建一次
            for w in list(self._backend_rows_frame.winfo_children()):
                try:
                    w.destroy()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._render_backends", e)
            self._backend_rows = {}
            self._backend_sigs = {}
            self._backend_order = names
            if not items:
                tk.Label(self._backend_rows_frame,
                         text=t("backend.status.unknown"), bg=CARD, fg=MUTED,
                         font=(UI_FONT, 9)).pack(anchor="w")
                return
            for info in items:
                card = self._build_backend_card(info)
                card.pack(fill="x", pady=(0, 12))
                n = str(info.get("name") or "")
                self._backend_rows[n] = card
                self._backend_sigs[n] = self._backend_sig(info)
            self._bind_backend_wheel(self._backend_list)
            return
        # 结构没变：只重画状态有变化的那一行，其余不动
        changed = False
        for i, info in enumerate(items):
            name = names[i]
            sig = self._backend_sig(info)
            if sig == self._backend_sigs.get(name):
                continue
            anchor = (self._backend_rows.get(names[i + 1])
                      if i + 1 < len(names) else None)
            old = self._backend_rows.get(name)
            if old is not None:
                try:
                    old.destroy()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._render_backends", e)
            card = self._build_backend_card(info)
            if anchor is not None and anchor.winfo_exists():
                card.pack(fill="x", pady=(0, 12), before=anchor)
            else:
                card.pack(fill="x", pady=(0, 12))
            self._backend_rows[name] = card
            self._backend_sigs[name] = sig
            changed = True
        if changed:
            self._bind_backend_wheel(self._backend_list)

    def _backend_action(self, action: str, name: str):
        if name == "llm" and action in ("start", "stop") and self.busy:
            self._toast(t("busy"), error=True)
            return
        self._toast(t("backend.status.starting") if action == "start"
                    else t("backend.status.stopping") if action == "stop"
                    else t("backend.freed"))

        def _run():
            import backends
            res: dict = {"ok": False, "error": "unknown"}
            try:
                vals = config_store.read_values(self.env_path)
                if action == "free":
                    res = backends.free_backend(vals, name)
                else:
                    b = backends.get(name, vals)
                    if b is None:
                        res = {"ok": False, "error": f"unknown backend {name}"}
                    elif action == "start":
                        res = backends.start(b, self.ws)
                    else:
                        res = backends.stop(b, self.ws)
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
            try:
                self.agent.audit.log(f"backend.{action}", actor="user",
                                     data={"name": name, "ok": bool(res.get("ok"))})
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._backend_action._run", e)
            self.q.put(("backend_ui", ("done", action, name, res)))

        threading.Thread(target=_run, daemon=True, name="backend-action").start()

    def _open_backend_ui(self, name: str):
        """在系统浏览器打开支持 Web UI 的本机后端（如 ComfyUI）。"""
        try:
            import backends
            vals = config_store.read_values(self.env_path)
            b = backends.get(name, vals)
            base = str(getattr(b, "base", "") or "").strip()
            if not base:
                return False
            webbrowser.open(base)
            return True
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._open_backend_ui", e)
            return False

    def _open_backend_log(self, name: str):
        try:
            import backends
            vals = config_store.read_values(self.env_path)
            b = backends.get(name, vals)
            path = b.log if b is not None else ""
            if not path or not Path(path).exists():
                self._toast(t("backend.fail", e="no log file"), error=True)
                return
            if sys.platform == "darwin":
                subprocess.Popen(["open", path])
            elif os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            self._toast(t("backend.fail", e=f"{type(e).__name__}: {str(e)[:120]}"),
                        error=True)

    # ---------------- 安全（日志 / 监控） ----------------
    def _build_audit_tab(self, tab: tk.Frame):
        bar = tk.Frame(tab, bg=CARD)
        bar.pack(side="top", fill="x", pady=(12, 8))
        tk.Label(bar, text=t("logs.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 15, "bold")).pack(side="left", padx=14, pady=10)
        self.chain_lbl = RoundWidget(bar, "", fill=OK_BG, fg=CYAN_DARK,
                                     parent_bg=CARD, radius=12, padx=12, pady=7,
                                     font=(UI_FONT, 9, "bold"))
        self.chain_lbl.pack(side="left", padx=10)
        self.chain_accept_btn = self._btn(
            bar, t("chain.accept_btn"), self._confirm_accept_audit,
            parent_bg=CARD, radius=10, padx=12)
        self._btn(bar, t("refresh"), lambda: self._render_audit_async(force=True),
                  parent_bg=CARD, radius=10, padx=14).pack(side="right", padx=(4, 12), pady=8)
        self._btn(bar, t("export"), self._export_log, parent_bg=CARD,
                  radius=10, padx=14).pack(side="right", padx=4, pady=8)

        sub_bar = tk.Frame(tab, bg=BG)
        sub_bar.pack(side="top", fill="x", padx=14, pady=(0, 6))
        body = tk.Frame(tab, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 6))
        perm_page = tk.Frame(body, bg=BG)
        logs_page = tk.Frame(body, bg=BG)
        plugins_page = tk.Frame(body, bg=BG)
        hooks_page = tk.Frame(body, bg=BG)
        monitor_page = tk.Frame(body, bg=BG)
        maint_page = tk.Frame(body, bg=BG)
        for p in (perm_page, logs_page, plugins_page, hooks_page, monitor_page, maint_page):
            p.place(relx=0, rely=0, relwidth=1, relheight=1)

        # ---- 子页 1：权限 ----
        perm_canvas = tk.Canvas(perm_page, bg=BG, highlightthickness=0, bd=0)
        perm_sb = tk.Scrollbar(perm_page, orient="vertical", command=perm_canvas.yview,
                               width=10, bg=BG, troughcolor=BG, relief="flat",
                               bd=0, highlightthickness=0)
        perm_canvas.configure(yscrollcommand=perm_sb.set)
        perm_sb.pack(side="right", fill="y")
        perm_canvas.pack(side="left", fill="both", expand=True)
        perm_content = tk.Frame(perm_canvas, bg=BG)
        perm_win = perm_canvas.create_window((0, 0), window=perm_content, anchor="nw")
        perm_content.bind("<Configure>",
                          lambda e: perm_canvas.configure(scrollregion=perm_canvas.bbox("all")))
        perm_canvas.bind("<Configure>", lambda e: perm_canvas.itemconfigure(perm_win, width=e.width))

        def _perm_wheel(e):
            perm_canvas.yview_scroll(-1 if getattr(e, "delta", 0) > 0 else 1, "units")
            return "break"
        perm_canvas.bind("<MouseWheel>", _perm_wheel)
        perm_content.bind("<MouseWheel>", _perm_wheel)
        perm_sb.bind("<MouseWheel>", _perm_wheel)
        self._build_permissions_page(perm_content)

        # ---- 子页 2：日志 ----
        filt = tk.Frame(logs_page, bg=CARD)
        filt.pack(side="top", fill="x")
        tk.Label(filt, text=t("filter"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9)).pack(side="left", padx=(0, 8))
        self.log_filter = "all"
        self.log_filter_btns: dict[str, RoundWidget] = {}
        for key in ("all", *LOG_CATEGORY_COLORS):
            name = t("all") if key == "all" else log_category_name(key)
            self.log_filter_btns[key] = self._btn(
                filt, name, lambda k=key: self._set_log_filter(k),
                parent_bg=CARD, radius=9, padx=11, pady=5,
                font=(UI_FONT, 9), width=54)
            self.log_filter_btns[key].pack(side="left", padx=2, pady=(0, 6))
        self._set_log_filter("all", render=False)

        card = tk.Frame(logs_page, bg=CARD)
        card.pack(fill="both", expand=True, pady=(2, 0))
        self.audit_view = scrolledtext.ScrolledText(
            card, wrap="word", font=(UI_FONT, 11), bg=CARD, fg=TEXT,
            relief="flat", borderwidth=0, padx=6, pady=6, spacing1=1, spacing3=3,
            takefocus=0)
        self.audit_view.pack(fill="both", expand=True)
        # 可选中复制但不承接焦点（同 skill_view）
        self.audit_view.configure(selectbackground=SELECT_BG, selectforeground=SELECT_FG,
                                  inactiveselectbackground=SELECT_BG)
        self.audit_view.bind("<KeyPress>", self._readonly_key, add="+")
        self.audit_view.bind("<Button-1>", self._no_focus, add="+")
        # 事件徽标（彩色小标签）+ 正文 + 时间 + 交替行底色
        for key, (fg, bg) in LOG_CATEGORY_COLORS.items():
            self.audit_view.tag_configure(
                f"badge_{key}", foreground=fg, background=bg,
                font=(UI_FONT, 9, "bold"), borderwidth=0,
                lmargin1=14, lmargin2=14, rmargin=10)
        self.audit_view.tag_configure("log_time", foreground=MUTED,
                                      font=("Menlo", 9))
        self.audit_view.tag_configure("log_detail", foreground=TEXT,
                                      lmargin1=42, lmargin2=42, rmargin=14)
        self.audit_view.tag_configure("log_odd", background=CARD_ALT)
        self.audit_view.tag_configure("log_even", background=CARD)
        self.audit_view.configure(state="disabled")

        # ---- 子页 3：插件（MCP / DSH 开关、管理入口与读写范围，独立保存）----
        plug_canvas = tk.Canvas(plugins_page, bg=BG, highlightthickness=0, bd=0)
        plug_sb = tk.Scrollbar(plugins_page, orient="vertical", command=plug_canvas.yview,
                               width=10, bg=BG, troughcolor=BG, relief="flat",
                               bd=0, highlightthickness=0)
        plug_canvas.configure(yscrollcommand=plug_sb.set)
        plug_sb.pack(side="right", fill="y")
        plug_canvas.pack(side="left", fill="both", expand=True)
        plug_content = tk.Frame(plug_canvas, bg=BG)
        plug_win = plug_canvas.create_window((0, 0), window=plug_content, anchor="nw")
        plug_content.bind("<Configure>",
                          lambda e: plug_canvas.configure(scrollregion=plug_canvas.bbox("all")))
        plug_canvas.bind("<Configure>", lambda e: plug_canvas.itemconfigure(plug_win, width=e.width))

        def _plug_wheel(e):
            plug_canvas.yview_scroll(-1 if getattr(e, "delta", 0) > 0 else 1, "units")
            return "break"
        plug_canvas.bind("<MouseWheel>", _plug_wheel)
        plug_content.bind("<MouseWheel>", _plug_wheel)
        plug_sb.bind("<MouseWheel>", _plug_wheel)
        self._build_plugins_page(plug_content)

        # ---- 子页 4：钩子（生命周期提醒，独立管理）----
        hooks_page_wrap = tk.Frame(hooks_page, bg=BG)
        hooks_page_wrap.pack(fill="both", expand=True)
        self._build_hooks_page(hooks_page_wrap)

        # ---- 子页 5：监控（观察员 + 蜜罐诱饵，独立保存）----
        self._build_monitor_page(monitor_page)

        # ---- 子页 5：更新与维护（检查更新 + 清理应用垃圾）----
        maint_canvas = tk.Canvas(maint_page, bg=BG, highlightthickness=0, bd=0)
        maint_sb = tk.Scrollbar(maint_page, orient="vertical", command=maint_canvas.yview,
                                width=10, bg=BG, troughcolor=BG, relief="flat",
                                bd=0, highlightthickness=0)
        maint_canvas.configure(yscrollcommand=maint_sb.set)
        maint_sb.pack(side="right", fill="y")
        maint_canvas.pack(side="left", fill="both", expand=True)
        maint_content = tk.Frame(maint_canvas, bg=BG)
        maint_win = maint_canvas.create_window((0, 0), window=maint_content, anchor="nw")
        maint_content.bind("<Configure>",
                           lambda e: maint_canvas.configure(scrollregion=maint_canvas.bbox("all")))
        maint_canvas.bind("<Configure>", lambda e: maint_canvas.itemconfigure(maint_win, width=e.width))

        def _maint_wheel(e):
            maint_canvas.yview_scroll(-1 if getattr(e, "delta", 0) > 0 else 1, "units")
            return "break"
        maint_canvas.bind("<MouseWheel>", _maint_wheel)
        maint_content.bind("<MouseWheel>", _maint_wheel)
        maint_sb.bind("<MouseWheel>", _maint_wheel)
        self._build_maintenance_page(maint_content)

        sec_pages = {"perm": perm_page, "plugins": plugins_page, "hooks": hooks_page,
                     "monitor": monitor_page, "logs": logs_page, "maint": maint_page}
        sub_buttons = {}
        def show_sec_sub(key):
            if key not in sec_pages:
                key = "perm"
            sec_pages[key].tkraise()
            self._security_sub = key
            for k, b in sub_buttons.items():
                b.configure(style=("Settings.SubActive.TButton" if k == key
                                   else "Settings.Sub.TButton"))
            if key == "hooks":
                try:
                    self._refresh_hooks_page()
                except Exception as e:
                    error_log.swallow("harness_gui.show_sec_sub.hooks", e)
        for i, (key, label) in enumerate((("perm", t("security.sub.perm")),
                                          ("plugins", t("security.sub.plugins")),
                                          ("hooks", t("security.sub.hooks")),
                                          ("monitor", t("security.sub.monitor")),
                                          ("logs", t("security.sub.logs")),
                                          ("maint", t("security.sub.maint")))):
            b = ttk.Button(sub_bar, text=label, style="Settings.Sub.TButton",
                           command=lambda k=key: show_sec_sub(k), takefocus=0)
            b.grid(row=0, column=i, sticky="ew", padx=(0, 6))
            sub_bar.columnconfigure(i, weight=1, uniform="security-sub")
            sub_buttons[key] = b
        self._security_pages = sec_pages
        self._show_security_sub = show_sec_sub
        show_sec_sub(getattr(self, "_security_sub", "perm"))

    def _build_permissions_page(self, page: tk.Frame):
        """安全 → 权限：权限开关、沙箱模式、关键词与文件夹限制。"""
        if not hasattr(self, "setting_vars"):
            self.setting_vars = {}
        if not hasattr(self, "setting_entries"):
            self.setting_entries = {}
        card = tk.Frame(page, bg=CARD)
        card.pack(side="top", fill="x")
        card.columnconfigure(1, weight=1)
        r = [0]

        def _var(key):
            var = self.setting_vars.get(key)
            if var is None:
                var = tk.StringVar(value=config_store.DEFAULTS[key])
                self.setting_vars[key] = var
            return var

        def _section(title):
            ttk.Label(card, text=title, style="Settings.Section.TLabel").grid(
                row=r[0], column=0, columnspan=2, sticky="w", padx=20, pady=(16, 4))
            tk.Frame(card, bg=LINE, height=1).grid(
                row=r[0] + 1, column=0, columnspan=2, sticky="ew", padx=20, pady=(0, 6))
            r[0] += 2

        def _row(widget, pady=5):
            widget.grid(row=r[0], column=0, columnspan=2, sticky="ew",
                        padx=20, pady=pady)
            r[0] += 1

        def _hint(widget, pady=(2, 4)):
            widget.grid(row=r[0], column=0, columnspan=2, sticky="w",
                        padx=20, pady=pady)
            r[0] += 1

        _section(t("section.advanced"))
        # 权限开关：全访问一行同时放「禁止访问的文件夹」；bash 单独换行。
        # 禁止访问文件夹独立于执行沙箱模式，始终显示并生效。
        if "HARNESS_DENY_DIRS" not in self.setting_vars:
            self.setting_vars["HARNESS_DENY_DIRS"] = tk.StringVar(
                value=config_store.DEFAULTS["HARNESS_DENY_DIRS"])
        if "HARNESS_SANDBOX_EXTRA_DIRS" not in self.setting_vars:
            self.setting_vars["HARNESS_SANDBOX_EXTRA_DIRS"] = tk.StringVar(
                value=config_store.DEFAULTS["HARNESS_SANDBOX_EXTRA_DIRS"])
        perm_row = tk.Frame(card, bg=CARD)
        _row(perm_row)
        ttk.Checkbutton(perm_row, style="Settings.TCheckbutton",
                        text=t("perm.full_access"),
                        variable=_var("HARNESS_FULL_ACCESS"),
                        onvalue="1", offvalue="0").pack(side="left")
        deny_inline = tk.Frame(perm_row, bg=CARD)
        deny_inline.pack(side="left", padx=(24, 0))
        ttk.Label(deny_inline, text=t("perm.deny_dirs"),
                  style="Settings.Field.TLabel").pack(side="left")
        self._btn(deny_inline, t("deny.manage"), self._open_deny_dirs,
                  parent_bg=CARD, radius=8, padx=10, pady=3).pack(
                      side="left", padx=(8, 0))
        deny_hint = tk.Label(card, text=t("perm.deny_dirs_hint"), bg=CARD, fg=MUTED,
                             font=(UI_FONT, 9), wraplength=860, justify="left",
                             anchor="w")
        _hint(deny_hint)
        self._deny_dir_widgets = [deny_inline, deny_hint]

        exec_row = tk.Frame(card, bg=CARD)
        _row(exec_row)
        ttk.Checkbutton(exec_row, style="Settings.TCheckbutton",
                        text=t("perm.allow_exec"),
                        variable=_var("HARNESS_ALLOW_EXEC"),
                        onvalue="1", offvalue="0").pack(side="left")
        for key, label in (("HARNESS_ALLOW_SKILL_WRITE", t("perm.allow_skill_write")),
                           ("HARNESS_ALLOW_WEB_FETCH", t("perm.allow_web_fetch"))):
            row = tk.Frame(card, bg=CARD)
            _row(row)
            ttk.Checkbutton(row, style="Settings.TCheckbutton", text=label,
                            variable=_var(key), onvalue="1", offvalue="0").pack(side="left")
        media_row = tk.Frame(card, bg=CARD)
        _row(media_row)
        ttk.Checkbutton(media_row, style="Settings.TCheckbutton",
                        text=t("perm.allow_media"),
                        variable=_var("HARNESS_ALLOW_MEDIA"),
                        onvalue="1", offvalue="0").pack(side="left")
        _hint(tk.Label(card, text=t("perm.allow_media_hint"), bg=CARD,
                       fg=MUTED, font=(UI_FONT, 9), justify="left", wraplength=860,
                       anchor="w"))
        speech_row = tk.Frame(card, bg=CARD)
        _row(speech_row)
        ttk.Checkbutton(speech_row, style="Settings.TCheckbutton",
                        text=t("perm.allow_speech"),
                        variable=_var("HARNESS_ALLOW_SPEECH"),
                        onvalue="1", offvalue="0").pack(side="left")
        _hint(tk.Label(card, text=t("perm.allow_speech_hint"), bg=CARD,
                       fg=MUTED, font=(UI_FONT, 9), justify="left", wraplength=860,
                       anchor="w"))
        # 只读命令自动放行（默认关）
        auto_row = tk.Frame(card, bg=CARD)
        _row(auto_row)
        ttk.Checkbutton(auto_row, style="Settings.TCheckbutton",
                        text=t("perm.auto_readonly"),
                        variable=_var("HARNESS_AUTO_APPROVE_READONLY"),
                        onvalue="1", offvalue="0").pack(side="left")
        _hint(tk.Label(card, text=t("perm.auto_readonly_hint"), bg=CARD,
                       fg=MUTED, font=(UI_FONT, 9), justify="left", wraplength=860,
                       anchor="w"))

        # 执行沙箱模式（Unix 可选；Windows AppContainer 始终允许列表）
        self._extra_dir_widgets = []
        self._sandbox_mode_radios = []
        if os.name != "nt":
            mode_row = tk.Frame(card, bg=CARD)
            _row(mode_row)
            ttk.Label(mode_row, text=t("perm.sandbox_mode"),
                      style="Settings.Field.TLabel").pack(side="left")
            mode_var = _var("HARNESS_EXEC_SANDBOX")
            for _val, _key in (("strict", "sandbox.opt.strict"),
                               ("narrow", "sandbox.opt.narrow"),
                               ("off", "sandbox.opt.off")):
                rb = tk.Radiobutton(mode_row, text=t(_key), variable=mode_var, value=_val,
                                    command=self._update_sandbox_rows, bg=CARD, fg=TEXT,
                                    selectcolor=CARD, activebackground=CARD,
                                    activeforeground=TEXT, highlightthickness=0, bd=0,
                                    font=(UI_FONT, 10))
                rb.pack(side="left", padx=(12, 0))
                self._sandbox_mode_radios.append((_val, rb))
        try:
            _mode, _sfg = self._sandbox_status_display()
            self._sandbox_status_lbl = tk.Label(
                card, text=t("perm.sandbox_status", mode=_mode),
                bg=CARD, fg=_sfg, font=(UI_FONT, 9), justify="left", wraplength=860,
                anchor="w")
            _hint(self._sandbox_status_lbl)
            _hint(tk.Label(card, text=t("perm.sandbox_hint"), bg=CARD, fg=MUTED,
                           font=(UI_FONT, 9), justify="left", wraplength=860,
                           anchor="w"))
        except Exception as e:
            error_log.swallow("harness_gui._build_permissions_page.sandbox", e)

        # 沙箱额外授权文件夹：由执行沙箱模式控制显隐（strict 显示；narrow/off 隐藏）
        extra_row = tk.Frame(card, bg=CARD)
        _row(extra_row)
        ttk.Label(extra_row, text=t("perm.sandbox_extra_dirs"),
                  style="Settings.Field.TLabel").pack(side="left")
        self._btn(extra_row, t("deny.manage"), self._open_sandbox_extra_dirs,
                  parent_bg=CARD, radius=8, padx=10, pady=4).pack(side="left", padx=(10, 0))
        extra_hint = tk.Label(card, text=t("perm.sandbox_extra_dirs_hint"), bg=CARD,
                              fg=MUTED, font=(UI_FONT, 9), wraplength=860, justify="left",
                              anchor="w")
        _hint(extra_hint)
        self._extra_dir_widgets = [extra_row, extra_hint]
        self._update_sandbox_rows()

        # 拦截关键词
        kw_row = tk.Frame(card, bg=CARD)
        _row(kw_row)
        ttk.Label(kw_row, text=t("perm.keywords"),
                  style="Settings.Field.TLabel").pack(side="left")
        kw_ent = ttk.Entry(kw_row, textvariable=_var("HARNESS_BLOCK_KEYWORDS"),
                           width=40, style="Settings.TEntry")
        kw_ent.pack(side="left", padx=(10, 0))
        kw_ent.bind("<FocusOut>", self._setting_entry_focus_out, add="+")
        self.setting_entries["HARNESS_BLOCK_KEYWORDS"] = kw_ent
        _hint(tk.Label(card, text=t("perm.keywords_hint"), bg=CARD, fg=MUTED,
                       font=(UI_FONT, 9), wraplength=860, justify="left", anchor="w"))
        _hint(tk.Label(card, text=t("perm.warning"), bg=CARD, fg=WARN_FG,
                       font=(UI_FONT, 9), wraplength=860, justify="left", anchor="w"),
              pady=(3, 12))

        save_row = tk.Frame(card, bg=CARD)
        _row(save_row, pady=(4, 14))
        self._btn(save_row, t("perm.save"), self._save_permissions_settings,
                  kind="accent", parent_bg=CARD, radius=10, padx=16, pady=7,
                  font=(UI_FONT, 10, "bold")).pack(side="right")

    def _build_plugins_page(self, page: tk.Frame):
        """安全 → 插件：MCP / DSH 开关、管理入口与读写范围（独立保存）。"""
        if not hasattr(self, "setting_vars"):
            self.setting_vars = {}
        if not hasattr(self, "setting_entries"):
            self.setting_entries = {}
        card = tk.Frame(page, bg=CARD)
        card.pack(side="top", fill="x")
        card.columnconfigure(1, weight=1)
        r = [0]

        def _var(key):
            var = self.setting_vars.get(key)
            if var is None:
                var = tk.StringVar(value=config_store.DEFAULTS[key])
                self.setting_vars[key] = var
            return var

        def _section(title):
            ttk.Label(card, text=title, style="Settings.Section.TLabel").grid(
                row=r[0], column=0, columnspan=2, sticky="w", padx=20, pady=(16, 4))
            tk.Frame(card, bg=LINE, height=1).grid(
                row=r[0] + 1, column=0, columnspan=2, sticky="ew", padx=20, pady=(0, 6))
            r[0] += 2

        def _row(widget, pady=5):
            widget.grid(row=r[0], column=0, columnspan=2, sticky="ew",
                        padx=20, pady=pady)
            r[0] += 1

        def _hint(widget, pady=(2, 4)):
            widget.grid(row=r[0], column=0, columnspan=2, sticky="w",
                        padx=20, pady=pady)
            r[0] += 1

        _section(t("plugins.section"))
        # MCP 总开关 + 管理入口
        mcp_row = tk.Frame(card, bg=CARD)
        _row(mcp_row)
        ttk.Checkbutton(mcp_row, style="Settings.TCheckbutton", text=t("perm.allow_mcp"),
                        variable=_var("HARNESS_ALLOW_MCP"),
                        onvalue="1", offvalue="0").pack(side="left")
        self._btn(mcp_row, t("mcp.manage"), self._open_mcp_window,
                  parent_bg=CARD, radius=8, padx=10, pady=4).pack(side="left", padx=(10, 0))
        _hint(tk.Label(card, text=t("perm.allow_mcp_hint"), bg=CARD,
                       fg=MUTED, font=(UI_FONT, 9), justify="left", wraplength=860,
                       anchor="w"))
        # DSH/Cordis 插件兼容层（BETA，实验性，默认关）
        dsh_row = tk.Frame(card, bg=CARD)
        _row(dsh_row)
        ttk.Checkbutton(dsh_row, style="Settings.TCheckbutton",
                        text=t("perm.allow_dsh_plugins"),
                        variable=_var("HARNESS_ALLOW_DSH_PLUGINS"),
                        onvalue="1", offvalue="0").pack(side="left")
        self._btn(dsh_row, t("dsh.manage"), self._open_dsh_window,
                  parent_bg=CARD, radius=8, padx=10, pady=4).pack(side="left", padx=(10, 0))
        _hint(tk.Label(card, text=t("perm.allow_dsh_plugins_hint"), bg=CARD,
                       fg=MUTED, font=(UI_FONT, 9), justify="left", wraplength=860,
                       anchor="w"))
        # MCP / DSH 读写范围：跟随主 agent / strict / narrow / off
        ext_row = tk.Frame(card, bg=CARD)
        _row(ext_row)
        self._ext_mode_buttons = {}
        for _key, _label_key in (("HARNESS_MCP_FS_MODE", "perm.ext_mode_mcp"),
                                 ("HARNESS_DSH_FS_MODE", "perm.ext_mode_dsh")):
            ttk.Label(ext_row, text=t(_label_key),
                      style="Settings.Field.TLabel").pack(side="left")
            _var(_key)
            menu = tk.Menu(ext_row, tearoff=0, bg=ENTRY_BG, fg=TEXT,
                           activebackground=CYAN_DARK, activeforeground="#FFFFFF",
                           bd=0, relief="flat")
            holder: dict = {}

            def _pick(v, k=_key):
                self.setting_vars[k].set(v)
                self._refresh_ext_mode_buttons()
                try:
                    self.root.focus_set()
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._build_plugins_page.ext_mode", e)

            for _v in ("follow", "strict", "narrow", "off"):
                _menu_label = (t("ext.fs.mode.follow_menu") if _v == "follow"
                               else t(f"ext.fs.mode.{_v}"))
                menu.add_command(label=_menu_label,
                                 command=lambda v=_v, pk=_pick: pk(v))

            def _popup(m=menu, h=holder):
                btn = h.get("btn")
                if btn is None:
                    return
                try:
                    m.tk_popup(btn.winfo_rootx(),
                               btn.winfo_rooty() + btn.winfo_height())
                finally:
                    m.grab_release()

            btn = self._btn(ext_row, "", _popup, parent_bg=CARD,
                            radius=8, padx=10, pady=4, font=(UI_FONT, 10))
            try:
                btn.configure(takefocus=0)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._build_plugins_page.ext_mode_btn", e)
            holder["btn"] = btn
            btn.pack(side="left", padx=(6, 18))
            self._ext_mode_buttons[_key] = btn
        self._refresh_ext_mode_buttons()
        _hint(tk.Label(card, text=t("perm.ext_fs_mode_hint"), bg=CARD,
                       fg=MUTED, font=(UI_FONT, 9), justify="left", wraplength=860,
                       anchor="w"))
        _hint(tk.Label(card, text=t("plugins.warning"), bg=CARD, fg=WARN_FG,
                       font=(UI_FONT, 9), justify="left", wraplength=860, anchor="w"),
              pady=(3, 12))

        save_row = tk.Frame(card, bg=CARD)
        _row(save_row, pady=(4, 14))
        self._btn(save_row, t("plugins.save"), self._save_plugins_settings,
                  kind="accent", parent_bg=CARD, radius=10, padx=16, pady=7,
                  font=(UI_FONT, 10, "bold")).pack(side="right")

    def _build_hooks_page(self, page: tk.Frame):
        """安全 → 钩子：仿技能页的上表格 / 下预览布局。"""
        card = tk.Frame(page, bg=CARD)
        card.pack(fill="both", expand=True)
        bar = tk.Frame(card, bg=CARD)
        bar.pack(side="top", fill="x", pady=(10, 4))
        tk.Label(bar, text=t("hooks.title"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 15, "bold")).pack(side="left", padx=14, pady=8)
        self._hooks_count_lbl = tk.Label(bar, text="", bg=CARD_ALT, fg=MUTED,
                                         font=(UI_FONT, 8), padx=8, pady=2)
        self._hooks_count_lbl.pack(side="left", padx=(0, 8))
        self._btn(bar, t("hooks.add"), self._open_hook_dialog,
                  kind="accent", parent_bg=CARD, radius=10, padx=14, pady=6,
                  font=(UI_FONT, 10, "bold")).pack(side="right", padx=12, pady=8)

        tk.Label(card, text=t("hooks.hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", anchor="w",
                 wraplength=900).pack(fill="x", padx=14, pady=(0, 6))

        pane = tk.PanedWindow(card, orient="vertical", bg=BG, sashwidth=6)
        pane.pack(fill="both", expand=True)
        top = tk.Frame(pane, bg=CARD)
        bottom = tk.Frame(pane, bg=CARD)
        pane.add(top, minsize=70)
        pane.add(bottom, minsize=130)
        self._hooks_pane = pane
        self._hooks_sash_init = False
        top.columnconfigure(0, weight=1)
        top.rowconfigure(0, weight=1)

        self._hooks_tree = ttk.Treeview(
            top, columns=("state", "kind", "event", "name", "summary"),
            show="headings", height=7, takefocus=0, style="Skill.Treeview",
            selectmode="browse")
        for col, key, width in (
                ("state", "hooks.col.state", 70),
                ("kind", "hooks.col.kind", 78),
                ("event", "hooks.col.event", 150),
                ("name", "hooks.col.name", 190),
                ("summary", "hooks.col.summary", 360)):
            self._hooks_tree.heading(col, text=t(key))
            self._hooks_tree.column(col, width=width, anchor="w",
                                    stretch=(col == "summary"))
        self._hooks_tree.grid(row=0, column=0, sticky="nsew", padx=(10, 0), pady=10)
        sb = tk.Scrollbar(top, orient="vertical", command=self._hooks_tree.yview,
                          bg=CARD, troughcolor=CARD, bd=0, highlightthickness=0)
        sb.grid(row=0, column=1, sticky="ns", pady=10, padx=(0, 2))
        sb.grid_remove()
        self._hooks_tree_sb = sb
        self._hooks_tree.configure(yscrollcommand=sb.set)
        self._hooks_tree.tag_configure("odd", background=CARD_ALT)
        self._hooks_tree.tag_configure("even", background=CARD)
        self._hooks_tree.bind("<<TreeviewSelect>>", self._hook_selected)
        self._hooks_tree.bind("<Button-1>", self._no_focus, add="+")
        self._hooks_tree_map: dict[str, tuple[str, dict]] = {}
        self._hooks_list_frame = self._hooks_tree

        prev_head = tk.Frame(bottom, bg=CARD)
        prev_head.pack(side="top", fill="x", padx=14, pady=(8, 2))
        tk.Label(prev_head, text=t("hooks.preview"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 10)).pack(side="left")
        self._hook_actions = tk.Frame(prev_head, bg=CARD)
        self._hook_actions.pack(side="right")
        self._hook_view = scrolledtext.ScrolledText(
            bottom, wrap="word", font=(UI_FONT, 9), bg=CARD, fg=TEXT,
            relief="flat", borderwidth=0, padx=14, pady=2, takefocus=0)
        self._hook_view.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self._hook_view.configure(selectbackground=SELECT_BG,
                                  selectforeground=SELECT_FG,
                                  inactiveselectbackground=SELECT_BG)
        self._hook_view.bind("<KeyPress>", self._readonly_key, add="+")
        self._hook_view.bind("<Button-1>", self._no_focus, add="+")
        pane.bind("<Configure>", self._init_hooks_sash)
        # 列表与预览改由 show_sec_sub("hooks") 首次切入时刷新，启动时不在隐藏页重排。

    def _init_hooks_sash(self, event=None):
        """首次布局时把上方列表压到约 38%，保证下方详情预览可见。"""
        if getattr(self, "_hooks_sash_init", False) or \
                getattr(self, "_hooks_sash_busy", False):
            return
        try:
            pane = getattr(self, "_hooks_pane", None)
            if pane is None:
                return
            h = int(getattr(event, "height", 0) or 0) or pane.winfo_height()
            if h > 120:
                self._hooks_sash_busy = True
                try:
                    top_min, bottom_min = 70, 130
                    # 矮窗口（如 1280x720 下的 600 高）优先保证下方详情预览可见
                    ratio = 0.38 if h >= 360 else 0.31
                    target = max(top_min, min(int(h * ratio),
                                              max(top_min, h - bottom_min - 6)))
                    pane.sash_place(0, 0, target)
                    self._hooks_sash_init = True
                finally:
                    self._hooks_sash_busy = False
        except Exception as e:
            error_log.swallow("harness_gui._init_hooks_sash", e)

    @staticmethod
    def _hook_row_summary(h: dict) -> str:
        txt = " ".join(str(h.get("text") or "").split())
        refs: list[str] = []
        ev = str(h.get("event") or "")
        if ev in ("PreToolUse", "PostToolUse"):
            matcher = str(h.get("tool") or "*")
            if matcher not in ("", "*"):
                refs.append("tool:" + matcher)
        if h.get("skills"):
            refs.append("skill:" + ",".join(str(x) for x in h["skills"]))
        if h.get("memories"):
            refs.append("memory:" + ",".join(str(x) for x in h["memories"]))
        if txt and refs:
            s = txt[:70] + "  ·  " + "  ".join(refs)
        elif txt:
            s = txt
        else:
            s = "  ".join(refs)
        return s[:100]

    def _refresh_hooks_page(self):
        tree = getattr(self, "_hooks_tree", None)
        if tree is None:
            return
        try:
            hooks = self.agent.hooks.list_hooks()
        except Exception as e:
            hooks = []
            self._toast(t("hooks.fail", e=f"{type(e).__name__}: {str(e)[:120]}"),
                        error=True)
        try:
            builtins = self.agent.hooks.list_builtin_hooks()
        except Exception as e:
            error_log.swallow("harness_gui._refresh_hooks_page.builtins", e)
            builtins = []
        total = len(hooks)
        enabled = sum(1 for h in hooks if h.get("enabled", True))
        try:
            self._hooks_count_lbl.configure(
                text=t("hooks.count", total=total, enabled=enabled))
        except Exception as e:
            error_log.swallow("harness_gui._refresh_hooks_page.count", e)
        try:
            current = tree.selection()[0] if tree.selection() else ""
        except Exception:
            current = ""
        prefer = str(getattr(self, "_hooks_prefer_iid", "") or "")
        self._hooks_prefer_iid = ""
        for iid in tree.get_children():
            tree.delete(iid)
        self._hooks_tree_map = {}
        rows: list[tuple[str, dict, str]] = []
        for b in builtins:
            rows.append(("builtin", b, f"builtin:{b.get('key', '')}"))
        for h in hooks:
            rows.append(("user", h, f"user:{h.get('id', '')}"))
        for idx, (kind, obj, iid) in enumerate(rows):
            on = bool(obj.get("enabled", True))
            state = t("hooks.state.enabled" if on else "hooks.state.disabled")
            if kind == "builtin":
                values = (state, t("hooks.kind.builtin"),
                          str(obj.get("event_label") or ""),
                          str(obj.get("name") or ""),
                          " ".join(str(obj.get("desc") or "").split())[:100])
            else:
                ev = str(obj.get("event") or "")
                values = (state, t("hooks.kind.custom"),
                          self.agent.hooks.event_label(ev),
                          str(obj.get("id") or ""),
                          self._hook_row_summary(obj))
            tree.insert("", "end", iid=iid, values=values,
                        tags=("odd" if idx % 2 else "even",))
            self._hooks_tree_map[iid] = (kind, obj)
        children = tree.get_children()
        target = prefer if prefer in self._hooks_tree_map else current
        if target not in self._hooks_tree_map:
            target = children[0] if children else ""
        try:
            tsb = getattr(self, "_hooks_tree_sb", None)
            if tsb is not None:
                if len(rows) > 7:
                    tsb.grid()
                else:
                    tsb.grid_remove()
        except Exception as e:
            error_log.swallow("harness_gui._refresh_hooks_page.sb", e)
        if target:
            tree.selection_set(target)
            tree.focus(target)
        self._hook_selected()

    def _set_hook_view(self, text: str):
        view = getattr(self, "_hook_view", None)
        if view is None:
            return
        try:
            view.delete("1.0", "end")
            view.insert("1.0", str(text))
            view.update_idletasks()
            vbar = getattr(view, "vbar", None)
            if vbar is not None:
                first, last = view.yview()
                if first <= 0.0 and last >= 0.999:
                    if vbar.winfo_manager():
                        vbar.pack_forget()
                else:
                    if not vbar.winfo_manager():
                        vbar.pack(side="right", fill="y")
        except Exception as e:
            error_log.swallow("harness_gui._set_hook_view", e)

    def _hook_selected(self, _event=None):
        tree = getattr(self, "_hooks_tree", None)
        if tree is None:
            return
        for w in list(getattr(self, "_hook_actions", []).winfo_children() if
                      getattr(self, "_hook_actions", None) is not None else []):
            try:
                w.destroy()
            except Exception as e:
                error_log.swallow("harness_gui._hook_selected.actions", e)
        sel = tree.selection()
        if not sel:
            self._set_hook_view(t("hooks.preview.none"))
            return
        kind, obj = self._hooks_tree_map.get(sel[0], ("", {}))
        if not obj:
            self._set_hook_view(t("hooks.preview.none"))
            return
        on = bool(obj.get("enabled", True))
        act = self._hook_actions
        if kind == "builtin":
            self._btn(act, t("hooks.disable" if on else "hooks.enable"),
                      lambda x=obj, want=not on: self._toggle_builtin_hook(x, want),
                      parent_bg=CARD, radius=8, padx=10, pady=3,
                      font=(UI_FONT, 9)).pack(side="left")
            lines = [
                f"{t('hooks.builtin.badge')} · {obj.get('name', '')}",
                t("hooks.desc.event", event=obj.get("event_label", "")),
                t("hooks.desc.state", state=t(
                    "hooks.state.enabled" if on else "hooks.state.disabled")),
                "",
                str(obj.get("desc") or ""),
                "",
                t("hooks.preview.raw"),
                str(obj.get("text") or ""),
            ]
            self._set_hook_view("\n".join(lines))
            return
        hid = str(obj.get("id") or "")
        self._btn(act, t("hooks.edit"),
                  lambda x=obj: self._open_hook_dialog(x),
                  parent_bg=CARD, radius=8, padx=10, pady=3,
                  font=(UI_FONT, 9)).pack(side="left", padx=(0, 4))
        self._btn(act, t("hooks.disable" if on else "hooks.enable"),
                  lambda x=obj, want=not on: self._toggle_hook(x, want),
                  parent_bg=CARD, radius=8, padx=10, pady=3,
                  font=(UI_FONT, 9)).pack(side="left", padx=(0, 4))
        self._btn(act, t("hooks.delete"),
                  lambda x=obj: self._confirm(
                      t("hooks.confirm_delete", id=str(x.get("id") or "")),
                      lambda i=str(x.get("id") or ""): self._delete_hook(i)),
                  parent_bg=CARD, radius=8, padx=10, pady=3,
                  font=(UI_FONT, 9)).pack(side="left")
        try:
            desc = self.agent.hooks.describe(obj, include_state=True)
        except Exception as e:
            error_log.swallow("harness_gui._hook_selected.desc", e)
            desc = ""
        self._set_hook_view(f"ID: {hid}\n{desc}")

    def _toggle_builtin_hook(self, hook: dict, enabled: bool):
        try:
            self.agent.hooks.set_builtin_enabled(str(hook.get("key") or ""),
                                                 bool(enabled), actor="user")
        except Exception as e:
            self._toast(t("hooks.fail", e=f"{type(e).__name__}: {str(e)[:120]}"),
                        error=True)
            return
        self._render_audit()
        self._refresh_hooks_page()
        self._toast(t("hooks.saved"))

    def _toggle_hook(self, hook: dict, enabled: bool):
        try:
            self.agent.hooks.set_enabled(str(hook.get("id") or ""), bool(enabled),
                                         actor="user")
        except Exception as e:
            self._toast(t("hooks.fail", e=f"{type(e).__name__}: {str(e)[:120]}"),
                        error=True)
            return
        self._render_audit()
        self._refresh_hooks_page()
        self._toast(t("hooks.saved"))

    def _delete_hook(self, hook_id: str):
        try:
            self.agent.hooks.delete_hook(hook_id, actor="user")
        except Exception as e:
            self._toast(t("hooks.fail", e=f"{type(e).__name__}: {str(e)[:120]}"),
                        error=True)
            return
        self._render_audit()
        self._refresh_hooks_page()
        self._toast(t("hooks.deleted"))

    def _open_hook_dialog(self, hook: dict | None = None):
        """手动新增/编辑提醒钩子（用户直接保存，不需要再走 agent 确认弹窗）。"""
        import hooks as hooks_mod
        editing = isinstance(hook, dict) and bool(hook.get("id"))
        hid = str(hook.get("id") or "") if editing else ""
        win = tk.Toplevel(self.root)
        win.title(t("hooks.dialog.edit", id=hid) if editing else t("hooks.dialog.add"))
        win.geometry("700x640")
        win.transient(self.root)
        win.configure(bg=CARD)
        body = tk.Frame(win, bg=CARD)
        body.pack(fill="both", expand=True, padx=18, pady=(14, 8))

        tk.Label(body, text=t("hooks.field.event"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 10, "bold"), anchor="w").pack(fill="x", pady=(0, 3))
        event_values = list(hooks_mod.EVENTS)
        event_labels = [f"{self.agent.hooks.event_label(ev)}  ({ev})"
                        for ev in event_values]
        event_cb = ttk.Combobox(body, values=event_labels, state="readonly",
                                style="Media.TCombobox")
        event_cb.pack(fill="x")
        cur_event = str(hook.get("event") or "UserPromptSubmit") if editing \
            else "UserPromptSubmit"
        try:
            event_cb.current(event_values.index(cur_event))
        except Exception:
            event_cb.current(0)

        tk.Label(body, text=t("hooks.field.tool"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 10, "bold"), anchor="w").pack(fill="x", pady=(10, 3))
        tool_var = tk.StringVar(value=str((hook or {}).get("tool") or "*")
                                if editing else "*")
        ttk.Entry(body, textvariable=tool_var, style="Settings.TEntry").pack(fill="x")
        tk.Label(body, text=t("hooks.tool_hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", anchor="w", wraplength=650).pack(
            fill="x", pady=(2, 0))

        tk.Label(body, text=t("hooks.field.text"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 10, "bold"), anchor="w").pack(fill="x", pady=(10, 3))
        text_box = tk.Text(body, height=5, wrap="word", bg=ENTRY_BG, fg=TEXT,
                           insertbackground=TEXT, relief="flat",
                           highlightthickness=1, highlightbackground=ENTRY_BORDER,
                           highlightcolor=ENTRY_BORDER, font=(UI_FONT, 10),
                           padx=8, pady=6)
        text_box.pack(fill="x")
        if editing:
            text_box.insert("1.0", str(hook.get("text") or ""))

        tk.Label(body, text=t("hooks.field.skills"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 10, "bold"), anchor="w").pack(fill="x", pady=(10, 3))
        skills_var = tk.StringVar(value=", ".join(hook.get("skills") or [])
                                  if editing else "")
        ttk.Entry(body, textvariable=skills_var, style="Settings.TEntry").pack(fill="x")
        try:
            avail = [s.get("name") for s in skill_manager.list_skills(self.ws)]
        except Exception:
            avail = []
        names = ", ".join(str(x) for x in avail if x)[:300] if avail else t("hooks.skills_none")
        tk.Label(body, text=t("hooks.skills_hint", names=names), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", anchor="w", wraplength=650).pack(
            fill="x", pady=(2, 0))

        tk.Label(body, text=t("hooks.field.memories"), bg=CARD, fg=HEADING_FG,
                 font=(UI_FONT, 10, "bold"), anchor="w").pack(fill="x", pady=(10, 3))
        mem_var = tk.StringVar(value=", ".join(hook.get("memories") or [])
                               if editing else "")
        ttk.Entry(body, textvariable=mem_var, style="Settings.TEntry").pack(fill="x")
        tk.Label(body, text=t("hooks.memories_hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", anchor="w", wraplength=650).pack(
            fill="x", pady=(2, 0))

        enabled_var = tk.BooleanVar(
            value=bool(hook.get("enabled", True)) if editing else True)
        ttk.Checkbutton(body, text=t("hooks.field.enabled"), variable=enabled_var,
                        style="Settings.TCheckbutton").pack(anchor="w", pady=(10, 2))
        err_lbl = tk.Label(body, text="", bg=CARD, fg=WARN_FG, font=(UI_FONT, 9),
                           justify="left", anchor="w", wraplength=650)
        err_lbl.pack(fill="x", pady=(4, 0))
        footer = tk.Frame(body, bg=CARD)
        footer.pack(fill="x", side="bottom", pady=(10, 0))

        def _save():
            try:
                idx = int(event_cb.current())
            except Exception:
                idx = 0
            ev = event_values[idx] if 0 <= idx < len(event_values) else event_values[0]
            txt = text_box.get("1.0", "end").strip()
            try:
                rec = self.agent.hooks.save_hook(
                    hid, event=ev, tool=tool_var.get(), text=txt,
                    skills=skills_var.get(), memories=mem_var.get(),
                    enabled=bool(enabled_var.get()), actor="user")
            except Exception as e:
                err_lbl.configure(text=f"{type(e).__name__}: {str(e)[:240]}")
                return
            self._hooks_prefer_iid = f"user:{rec.get('id', '')}"
            self._render_audit()
            self._refresh_hooks_page()
            self._toast(t("hooks.saved"))
            try:
                win.grab_release()
            except Exception as e:
                error_log.swallow("harness_gui._open_hook_dialog.grab_release", e)
            win.destroy()

        self._btn(footer, t("cancel"), win.destroy, parent_bg=CARD, radius=9,
                  padx=12, pady=6).pack(side="right", padx=(8, 0))
        self._btn(footer, t("confirm"), _save, kind="accent", parent_bg=CARD,
                  radius=9, padx=14, pady=6,
                  font=(UI_FONT, 10, "bold")).pack(side="right")
        win.bind("<Escape>", lambda e: win.destroy())
        try:
            win.grab_set()
            win.focus_force()
        except Exception as e:
            error_log.swallow("harness_gui._open_hook_dialog.grab", e)

    def _build_monitor_page(self, page: tk.Frame):
        """安全 → 监控：疑似被投毒警告、独立观察员与蜜罐诱饵设置。"""
        if not hasattr(self, "setting_vars"):
            self.setting_vars = {}
        if not hasattr(self, "setting_entries"):
            self.setting_entries = {}

        canvas = tk.Canvas(page, bg=BG, highlightthickness=0, bd=0)
        sb = tk.Scrollbar(page, orient="vertical", command=canvas.yview,
                          width=10, bg=BG, troughcolor=BG, relief="flat",
                          bd=0, highlightthickness=0)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        card = tk.Frame(canvas, bg=CARD)
        win = canvas.create_window((0, 0), window=card, anchor="nw")
        card.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))

        def _wheel(e):
            canvas.yview_scroll(-1 if getattr(e, "delta", 0) > 0 else 1, "units")
            return "break"
        canvas.bind("<MouseWheel>", _wheel)
        card.bind("<MouseWheel>", _wheel)
        sb.bind("<MouseWheel>", _wheel)

        def _var(key):
            var = self.setting_vars.get(key)
            if var is None:
                var = tk.StringVar(value=config_store.DEFAULTS[key])
                self.setting_vars[key] = var
            return var

        def _section(title):
            tk.Label(card, text=title, bg=CARD, fg=HEADING_FG,
                     font=(UI_FONT, 11, "bold")).pack(anchor="w", padx=20, pady=(16, 4))
            tk.Frame(card, bg=LINE, height=1).pack(fill="x", padx=20, pady=(0, 6))

        # 总开关
        guard_row = tk.Frame(card, bg=CARD)
        guard_row.pack(fill="x", padx=20, pady=(14, 2))
        ttk.Checkbutton(guard_row, style="Settings.TCheckbutton",
                        text=t("perm.poison_guard"),
                        variable=_var("HARNESS_POISON_GUARD"),
                        onvalue="1", offvalue="0").pack(side="left")
        tk.Label(card, text=t("perm.poison_guard_hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", wraplength=860,
                 anchor="w").pack(fill="x", padx=20, pady=(0, 4))

        # ---- 独立观察员 ----
        _section(t("monitor.section.observer"))
        obs_opts = tk.Frame(card, bg=CARD)
        obs_opts.pack(fill="x", padx=20, pady=5)
        ttk.Label(obs_opts, text=t("field.poison_reviewer"),
                  style="Settings.Field.TLabel").pack(side="left")
        rev_var = _var("HARNESS_POISON_REVIEWER")
        rev_menu = tk.Menu(obs_opts, tearoff=0, bg=ENTRY_BG, fg=TEXT,
                           activebackground=CYAN_DARK, activeforeground="#FFFFFF",
                           bd=0, relief="flat")

        def _pick_reviewer(v):
            rev_var.set(v)
            rev_btn.set_text(f"{v}  ▾")
            try:
                self.root.focus_set()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._pick_reviewer", e)

        for _v in ("auto", "off", "local", "dedicated", "cloud"):
            rev_menu.add_command(label=_v, command=lambda v=_v: _pick_reviewer(v))

        def _popup_reviewer():
            try:
                rev_menu.tk_popup(rev_btn.winfo_rootx(),
                                  rev_btn.winfo_rooty() + rev_btn.winfo_height())
            finally:
                rev_menu.grab_release()

        # 用按钮 + 原生菜单，避免 ttk.Combobox 抢焦点
        rev_btn = self._btn(obs_opts, f"{rev_var.get() or 'auto'}  ▾",
                            _popup_reviewer, parent_bg=CARD, radius=8,
                            padx=10, pady=4, font=(UI_FONT, 10))
        rev_btn.configure(takefocus=0)
        rev_btn.pack(side="left", padx=(6, 16))
        self._monitor_reviewer_btn = rev_btn
        rev_var.trace_add("write", lambda *_: rev_btn.set_text(
            f"{rev_var.get() or 'auto'}  ▾"))

        ttk.Label(obs_opts, text=t("field.poison_timeout"),
                  style="Settings.Field.TLabel").pack(side="left")
        tmo_var = _var("HARNESS_POISON_REVIEW_TIMEOUT")
        tmo_ent = ttk.Entry(obs_opts, textvariable=tmo_var, width=5,
                            style="Settings.TEntry")
        tmo_ent.pack(side="left", padx=(6, 0))
        tmo_ent.bind("<FocusOut>", self._setting_entry_focus_out, add="+")
        self.setting_entries["HARNESS_POISON_REVIEW_TIMEOUT"] = tmo_ent
        self._monitor_timeout_entry = tmo_ent

        cloud_row = tk.Frame(card, bg=CARD)
        cloud_row.pack(fill="x", padx=20, pady=4)
        ttk.Checkbutton(cloud_row, style="Settings.TCheckbutton",
                        text=t("perm.poison_allow_cloud"),
                        variable=_var("HARNESS_POISON_ALLOW_CLOUD"),
                        onvalue="1", offvalue="0").pack(side="left")

        poison_adv = tk.Frame(card, bg=CARD)
        poison_adv.pack(fill="x", padx=20, pady=5)
        for key, label, width in (
                ("HARNESS_POISON_REVIEW_BASE_URL", t("field.poison_base_url"), 22),
                ("HARNESS_POISON_REVIEW_MODEL", t("field.poison_model"), 14),
                ("HARNESS_POISON_REVIEW_API_KEY", t("field.poison_api_key"), 12)):
            ttk.Label(poison_adv, text=label, style="Settings.Field.TLabel").pack(side="left")
            pv = _var(key)
            ent = ttk.Entry(poison_adv, textvariable=pv, width=width,
                            style="Settings.TEntry")
            ent.pack(side="left", padx=(6, 14))
            ent.bind("<FocusOut>", self._setting_entry_focus_out, add="+")
            self.setting_entries[key] = ent

        tk.Label(card, text=t("monitor.observer_hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", wraplength=860,
                 anchor="w").pack(fill="x", padx=20, pady=(2, 4))

        # ---- 蜜罐诱饵 ----
        _section(t("monitor.section.canary"))
        canary_row = tk.Frame(card, bg=CARD)
        canary_row.pack(fill="x", padx=20, pady=5)
        ttk.Checkbutton(canary_row, style="Settings.TCheckbutton",
                        text=t("perm.poison_canary"),
                        variable=_var("HARNESS_POISON_CANARY"),
                        onvalue="1", offvalue="0").pack(side="left")
        self._btn(canary_row, t("poison.rotate"), self._rotate_poison_canaries,
                  parent_bg=CARD, radius=8, padx=10, pady=4).pack(side="left", padx=(10, 0))
        tk.Label(card, text=t("monitor.canary_hint"), bg=CARD, fg=MUTED,
                 font=(UI_FONT, 9), justify="left", wraplength=860,
                 anchor="w").pack(fill="x", padx=20, pady=(2, 2))
        tk.Label(card, text=t("monitor.canary_depends"), bg=CARD, fg=WARN_FG,
                 font=(UI_FONT, 9), justify="left", wraplength=860,
                 anchor="w").pack(fill="x", padx=20, pady=(0, 8))

        save_row = tk.Frame(card, bg=CARD)
        save_row.pack(fill="x", padx=20, pady=(4, 14))
        self._btn(save_row, t("monitor.save"), self._save_monitor_settings,
                  kind="accent", parent_bg=CARD, radius=10, padx=16, pady=7,
                  font=(UI_FONT, 10, "bold")).pack(side="right")

    # ---------------- 提示 / 确认 ----------------
    def _toast(self, text, error=False, ms=5000):
        self._toast_seq += 1
        seq = self._toast_seq
        if not isinstance(getattr(self, "_toast_jobs", None), dict):
            self._toast_jobs = {}
        self.toast_lbl.configure(text=text, fg=WARN_FG if error else MUTED)
        try:
            self._toast_jobs[seq] = self.root.after(ms, lambda: self._clear_toast(seq))
        except Exception as e:
            error_log.swallow("harness_gui._toast", e)

    def _security_warning(self, text: str):
        """被拦截的可疑操作：给用户一个明显的红色警告（比普通提示停留更久）。"""
        self._toast(str(text)[:240], error=True, ms=9000)

    def _on_log_line(self, s: str):
        s = str(s or "")
        if s.startswith("[hooks_changed]"):
            try:
                self._refresh_hooks_page()
            except Exception as e:
                error_log.swallow("harness_gui._on_log_line.hooks", e)
            return
        if s.startswith("[builtin_hook_blocked]"):
            self._security_warning(t("hooks.builtin.blocked", detail=s[:200]))
            return
        if s.startswith("[hook_config_blocked]"):
            self._security_warning(t("hooks.config_blocked", detail=s[:200]))
            return
        if s.startswith("[keyword_blocked]"):
            self._security_warning(t("security.blocked_keyword", detail=s[:160]))
        elif s.startswith("[source_blocked]"):
            self._security_warning(t("security.blocked_source", detail=s[:160]))
        elif s.startswith("[sandbox_blocked]"):
            self._security_warning(t("security.blocked_sandbox", detail=s[:160]))
        elif s.startswith("[protected_blocked]"):
            self._security_warning(t("security.blocked_protected", detail=s[:160]))

    def _clear_toast(self, seq):
        jobs = getattr(self, "_toast_jobs", None)
        if isinstance(jobs, dict):
            jobs.pop(seq, None)
        if seq == self._toast_seq:
            try:
                self.toast_lbl.configure(text="", fg=MUTED)
            except Exception as e:
                error_log.swallow("harness_gui._clear_toast", e)

    def _close_confirm_dialog(self):
        """关闭确认弹窗（若存在），释放 grab。"""
        dlg = getattr(self, "_confirm_dialog", None)
        self._confirm_dialog = None
        self._confirm_msg_lbl = None
        self._confirm_yes_btn = None
        self._confirm_cancel_btn = None
        if dlg is None:
            return
        try:
            if dlg.winfo_exists():
                try:
                    dlg.grab_release()
                except Exception as e:
                    error_log.swallow(
                        "harness_gui.HarnessGUI._close_confirm_dialog.grab", e)
                dlg.destroy()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._close_confirm_dialog", e)

    def _open_confirm_dialog(self, message, *, yes_text, danger=False,
                             yes_cmd=None, cancel_cmd=None, scroll=False):
        """弹出模态确认窗：文字按宽度换行，按钮固定在底部，长文案不会把按钮挤出可视区。
        scroll=True 用只读滚动文本框展示长详情（如钩子变更的完整文本/差异）。"""
        self._close_confirm_dialog()
        root = self.root
        win = tk.Toplevel(root)
        win.withdraw()
        win.title(t("confirm.dialog_title"))
        win.transient(root)
        win.resizable(False, False)
        win.configure(bg=CARD)
        cancel_cmd = cancel_cmd or self._hide_confirm
        yes_cmd = yes_cmd or self._confirm_yes
        win.protocol("WM_DELETE_WINDOW", cancel_cmd)
        try:
            root.update_idletasks()
            root_w = root.winfo_width()
            root_h = root.winfo_height()
            rx, ry = root.winfo_rootx(), root.winfo_rooty()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._open_confirm_dialog.geom", e)
            root_w, root_h, rx, ry = 1320, 820, 0, 0
        if root_w <= 100:
            root_w = 1320
        if root_h <= 100:
            root_h = 820
        width = max(420, min(640, root_w - 120))
        pad = 22
        wrap = width - pad * 2
        outer = tk.Frame(win, bg=CARD)
        outer.pack(fill="both", expand=True, padx=pad, pady=(18, 14))
        lbl = None
        if scroll:
            box = scrolledtext.ScrolledText(
                outer, height=14, wrap="word", font=(UI_FONT, 10),
                bg=CARD, fg=WARN_FG if danger else TEXT, relief="flat",
                borderwidth=0, highlightthickness=1, highlightbackground=LINE,
                padx=4, pady=4, takefocus=0)
            box.insert("1.0", str(message))
            box.configure(state="disabled")
            box.pack(side="top", fill="both", expand=True)
        else:
            lbl = ttk.Label(
                outer, text=message,
                style="Danger.TLabel" if danger else "Field.TLabel",
                wraplength=wrap, justify="left", anchor="w")
            lbl.pack(side="top", fill="x", anchor="w")
        footer = tk.Frame(outer, bg=CARD)
        footer.pack(side="bottom", fill="x", pady=(16, 0))
        cancel_btn = self._btn(footer, t("cancel"), cancel_cmd, parent_bg=CARD)
        cancel_btn.pack(side="right", padx=(8, 0))
        yes_btn = self._btn(footer, yes_text, yes_cmd, kind="accent",
                            parent_bg=CARD, radius=10)
        if danger:
            yes_btn.set_colors(fill=WARN_FG, fg="white")
        yes_btn.pack(side="right")
        # 键盘：Esc 取消，Enter 确认（默认焦点在弹窗上）
        win.bind("<Escape>", lambda e: cancel_cmd())
        win.bind("<Return>", lambda e: yes_cmd())
        win.bind("<KP_Enter>", lambda e: yes_cmd())
        win.update_idletasks()
        h = max(140, win.winfo_reqheight())
        x = rx + max(0, (root_w - width) // 2)
        y = ry + max(0, (root_h - h) // 2)
        win.geometry(f"{width}x{h}+{int(x)}+{int(y)}")
        self._confirm_dialog = win
        self._confirm_msg_lbl = lbl
        self._confirm_yes_btn = yes_btn
        self._confirm_cancel_btn = cancel_btn
        win.deiconify()
        win.lift()
        try:
            win.grab_set()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._open_confirm_dialog.grab", e)
        try:
            win.focus_force()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._open_confirm_dialog.focus", e)
        return win

    def _confirm(self, text, action):
        """本地确认（删除/清空等）：进入当前会话的确认队列，避免顶掉正在等待的确认。"""
        self._enqueue_confirm({"type": "local", "message": text, "action": action})

    def _confirm_queue_for(self, sid: str) -> deque:
        key = str(sid or "")
        q = self._confirm_queues.get(key)
        if q is None:
            q = self._confirm_queues[key] = deque()
        return q

    def _enqueue_confirm(self, req: dict):
        sid = str(req.get("session_id") or self._viewed_sid() or "")
        req["session_id"] = sid
        self._confirm_queue_for(sid).append(req)
        if self._confirm_active is None:
            self._show_next_confirm()

    def _cancel_pending_confirms(self, sid: str) -> None:
        """取消某会话尚未弹出的确认，避免后台线程永远等一个已删除会话。"""
        q = self._confirm_queues.pop(str(sid or ""), None)
        if not q:
            return
        for req in q:
            if req.get("type") != "exec":
                continue
            box = req.get("box")
            if isinstance(box, dict):
                box["ok"] = False
            ev = req.get("event")
            if ev is not None:
                try:
                    ev.set()
                except Exception as e:
                    error_log.swallow(
                        "harness_gui.HarnessGUI._cancel_pending_confirms", e)

    def _session_title_for(self, sid: str) -> str:
        sid = str(sid or "")
        if not sid:
            return ""
        try:
            for m in self.agent.list_sessions():
                if m.get("id") == sid:
                    return str(m.get("title") or "")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._session_title_for", e)
        return ""

    def _show_next_confirm(self):
        """显示当前查看会话队列里的下一个确认；没有时再放选择卡。

        后台会话的确认留在自己的队列里，等用户切到该会话时再弹出，
        避免一个后台确认的模态框把当前会话和其它后台会话全部卡住。
        """
        if getattr(self, "_confirm_active", None) is not None:
            return
        viewed = str(self._viewed_sid() or "")
        q = self._confirm_queues.get(viewed)
        while q:
            req = q.popleft()
            rtype = req.get("type")
            if rtype == "exec":
                self._confirm_active = req
                kind = str(req.get("kind") or "")
                detail = str(req.get("detail") or "")
                label = t(f"confirm.kind.{kind}") if kind in (
                    "bash", "cmd", "python", "memory", "mcp", "dsh_plugin",
                    "poison", "hook", "media", "speech") else kind
                high = _is_high_risk(kind, detail)
                if kind == "hook":
                    preview = str(detail)
                elif kind == "poison":
                    preview = detail.replace("\n", " ")[:420]
                else:
                    preview = detail.replace("\n", " ")[:(300 if high else 180)]
                if kind == "poison":
                    tpl = "confirm.poison_warning"
                elif kind == "hook":
                    tpl = "confirm.hook"
                elif kind == "history":
                    tpl = "confirm.history"
                elif high:
                    tpl = "confirm.exec_danger"
                else:
                    tpl = "confirm.exec"
                body = t(tpl, label=label, preview=preview)
                title = self._session_title_for(req.get("session_id") or "")
                if title:
                    body = t("confirm.from_session", title=title) + "\n" + body
                self._pending_action = None
                self._open_confirm_dialog(
                    body,
                    yes_text=t("confirm.allow_anyway") if high else t("confirm"),
                    danger=high, yes_cmd=self._confirm_yes,
                    cancel_cmd=self._hide_confirm,
                    scroll=(kind == "hook"))
                return
            if rtype == "local":
                self._confirm_active = req
                self._pending_action = req.get("action")
                self._open_confirm_dialog(
                    str(req.get("message") or ""),
                    yes_text=req.get("yes_text") or t("confirm"),
                    danger=bool(req.get("danger")),
                    yes_cmd=self._confirm_yes,
                    cancel_cmd=self._hide_confirm)
                return
        if q is not None and not q:
            self._confirm_queues.pop(viewed, None)
        self._confirm_active = None
        self._show_next_choice()

    def _resolve_confirm(self, allowed: bool):
        """用户对当前弹窗做了选择（或显式取消）：只结算当前这一个，再弹下一个。"""
        req = getattr(self, "_confirm_active", None)
        self._confirm_active = None
        self._pending_action = None
        self._close_confirm_dialog()
        if req is not None:
            if req.get("type") == "exec":
                box = req.get("box")
                if isinstance(box, dict):
                    box["ok"] = bool(allowed)
                self._exec_confirm_result = bool(allowed)
                ev = req.get("event")
                if ev is not None:
                    try:
                        ev.set()
                    except Exception as e:
                        error_log.swallow(
                            "harness_gui.HarnessGUI._resolve_confirm", e)
            elif req.get("type") == "local":
                action = req.get("action")
                if allowed and action:
                    try:
                        action()
                    except Exception as e:
                        error_log.swallow(
                            "harness_gui.HarnessGUI._resolve_confirm.action", e)
        self._show_next_confirm()

    def _hide_confirm(self):
        self._resolve_confirm(False)

    def _confirm_yes(self):
        self._resolve_confirm(True)

    def _show_exec_confirm(self, kind: str, detail: str, event,
                           session_id: str = "", box: dict | None = None):
        """GUI 线程：把后台执行确认请求排入确认队列（一次只弹一个，不顶掉前面的）。"""
        self._enqueue_confirm({"type": "exec", "kind": kind, "detail": detail,
                               "event": event, "box": box,
                               "session_id": session_id})

    def _request_exec_confirm(self, kind: str, detail: str,
                              session_id: str = "") -> bool:
        """后台线程调用：把确认请求交给 GUI 主线程，阻塞等待用户决定。
        无超时——等待直到用户明确选择；结果按请求独立保存（并发请求互不覆盖）。"""
        import threading
        ev = threading.Event()
        box = {"ok": False}
        self.q.put(("confirm_exec", (kind, detail, ev, box, session_id)))
        ev.wait()
        return bool(box.get("ok"))

    # ---------- 决策卡（ask_user，多选一） ----------
    def _show_choice(self, question: str, options: list[str], event,
                     box: dict | None = None):
        """GUI 线程：显示多选一卡片；弹窗打开或已有选择卡时排队，不覆盖前一个。"""
        if (getattr(self, "_confirm_active", None) is not None
                or getattr(self, "_confirm_dialog", None) is not None
                or getattr(self, "_choice_event", None) is not None):
            self._pending_choices.append((question, options, event, box))
            return
        self._show_choice_now(question, options, event, box)

    def _show_choice_now(self, question: str, options: list[str], event,
                         box: dict | None = None):
        self._choice_event = event
        self._choice_box = box
        self._choice_answer = ""
        # 销毁旧按钮
        for w in getattr(self, "_choice_btns", []):
            try:
                w.destroy()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._show_choice", e)
        self._choice_btns = []
        self.choice_lbl.configure(text=f"? {question[:160]}")
        for opt in options:
            b = self._btn(self.choice_bar, opt[:40],
                          lambda o=opt: self._pick_choice(o),
                          parent_bg=CARD, radius=8, padx=10, pady=4)
            b.pack(side="left", padx=(4, 0), pady=6)
            self._choice_btns.append(b)
        self.choice_bar.pack(side="bottom", fill="x", before=self.toast_lbl)

    def _show_next_choice(self):
        if (getattr(self, "_confirm_active", None) is not None
                or getattr(self, "_confirm_dialog", None) is not None
                or getattr(self, "_choice_event", None) is not None):
            return
        if self._pending_choices:
            q, opts, ev, box = self._pending_choices.popleft()
            self._show_choice(q, opts, ev, box=box)

    def _pick_choice(self, value: str):
        ev = getattr(self, "_choice_event", None)
        if ev is None:
            return
        self._choice_answer = value
        box = getattr(self, "_choice_box", None)
        if isinstance(box, dict):
            box["answer"] = value
        self._choice_event = None
        self._choice_box = None
        for w in getattr(self, "_choice_btns", []):
            try:
                w.destroy()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._pick_choice", e)
        self._choice_btns = []
        self.choice_bar.pack_forget()
        ev.set()
        self._show_next_choice()

    def _request_choice(self, question: str, options: list[str]) -> str:
        """后台线程调用：弹决策卡，阻塞等用户选（无超时）；结果按请求独立保存。"""
        import threading
        ev = threading.Event()
        box = {"answer": ""}
        self.q.put(("choice", (question, options, ev, box)))
        ev.wait()
        return str(box.get("answer", "") or getattr(self, "_choice_answer", ""))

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
        self.cloud_status.set_colors(fg=CYAN if ok else SIDE_MUTED)

    def _ctx_chat_status(self, key: str):
        try:
            self._ensure_chat_visible()
            self.chat.configure(state="normal")
            if self._ctx_status_tag:
                r = self.chat.tag_ranges(self._ctx_status_tag)
                if r:
                    self.chat.delete(r[0], r[-1])
            self._ctx_status_seq = getattr(self, "_ctx_status_seq", 0) + 1
            tag = f"ctxstatus_{self._ctx_status_seq}"
            self._ctx_status_tag = tag
            label = t(key)
            try:
                width = max(300, self.chat.winfo_width() - 8)
                f = tkfont.Font(font=(UI_FONT, 10, "bold"))
                dash_w = max(1, f.measure("—"))
                label_w = f.measure(label)
                n = max(2, int((width - label_w - 16) / (2 * dash_w)))
                line = "—" * n + f" {label} " + "—" * n
            except Exception:
                line = f"—— {label} ——"
            try:
                if self.chat.get("end-2c", "end-1c") != "\n":
                    self.chat.insert("end", "\n")
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._ctx_chat_status", e)
            self.chat.insert("end", line + "\n",
                             (tag, "ctxstatus", "bubble_sys", "system"))
            self._chat_see_end()
            self.chat.configure(state="disabled")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._ctx_chat_status", e)

    def _maybe_auto_compress(self, sid=None) -> bool:
        """只在“用户刚发消息 / 后台任务回来”时调用；回合中间绝不触发。按会话判断。"""
        if self._ui_no_session:
            return False
        sid = str(sid or self._viewed_sid())
        if not sid or sid in self.running_sids or sid in self._compressing_sids:
            return False
        if str(getattr(self, "setting_vars", {}).get(
                "HARNESS_CTX_COMPACT", "auto")).strip().lower() in (
                "off", "0", "false", "no"):
            return False
        try:
            st = self.agent.context_usage(sid)
        except Exception:
            return False
        pct = int(st.get("pct", 0) or 0)
        trigger = float(st.get("trigger", 0.80) or 0.80)
        if pct < int(trigger * 100):
            return False
        try:
            hist = self.agent.snapshot_history(sid)
        except Exception:
            hist = []
        key = (sid, len(hist), int(st.get("folded", 0) or 0))
        if self._auto_ctx_keys.get(sid) == key:
            return False
        self._auto_ctx_keys[sid] = key
        return self._compress_context(auto=True, sid=sid)

    def _compress_context(self, auto: bool = False, sid=None) -> bool:
        sid = str(sid or self._viewed_sid())
        if not sid:
            if not auto:
                self._toast(t("toast.pick_session"))
            return False
        if sid in self._compressing_sids:
            if not auto:
                self._toast(t("ctx.compressing"))
            return False
        if sid in self.running_sids:
            if not auto:
                self._toast(t("busy"))
            return False
        try:
            st = self.agent.context_usage(sid)
        except Exception:
            st = {}
        if int(st.get("pct", 0) or 0) <= 0:
            if not auto:
                self._toast(t("ctx.nothing"))
            return False
        self._compressing_sids.add(sid)
        self._sync_busy_flag()
        if sid == self._viewed_sid():
            self._ctx_chat_status("ctx.chat_compressing")
            try:
                self.ctx_compress_btn.set_enabled(False)
                self.ctx_compress_btn.set_text(t("ctx.compressing"))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._compress_context", e)
            self._toast(t("ctx.compressing"))
        target = float(st.get("target", 0.20) or 0.20)
        threading.Thread(target=self._compress_worker, args=(target, sid),
                         daemon=True).start()
        return True

    def _compress_worker(self, target_ratio=0.20, sid=None):
        sid = str(sid or self._viewed_sid())
        def progress(i, n):
            self.q.put(("ctx_progress", (sid, i, n)))
        try:
            res = self.agent.compress_session_context(
                target_ratio=target_ratio, on_progress=progress, session_id=sid)
        except Exception as e:
            error_log.report_error(
                "context", "compress", e, level="error",
                session_id=sid, user_visible=True)
            res = {"ok": False, "reason": f"{type(e).__name__}: {str(e)[:200]}"}
        self.q.put(("ctx_done", (sid, res)))

    def _update_ctx_status(self):
        """侧栏显示当前查看会话的上下文占用估算百分比（含 system/tools 固定开销）。"""
        w = getattr(self, "ctx_status", None)
        if w is None:
            return
        sid = self._viewed_sid()
        if self._ui_no_session or not sid:
            w.set_text(t("ctx.usage", pct=0))
            w.set_colors(fg=SIDE_TEXT)
            try:
                self._update_ctx_window_hint()
            except Exception as e:
                error_log.swallow("harness_gui._update_ctx_status.hint", e)
            return
        try:
            st = self.agent.context_usage(sid)
        except Exception:
            st = {}
        used = int(st.get("used", 0) or 0)
        window = int(st.get("window", 0) or 0)
        pct = int(st.get("pct", 0) or 0)
        folded = int(st.get("folded", 0) or 0)
        # 百分比为主；绝对 token 用折叠后的实际发送量（估算，不是服务端 usage）
        txt = t("ctx.usage", pct=pct)
        if used:
            txt += f" · {used / 1000:.1f}k/{window / 1000:.0f}k" if window else f" · {used / 1000:.1f}k"
        w.set_text(txt)
        w.set_colors(fg=WARN_FG if pct >= 90 else SIDE_TEXT)
        try:
            self._update_ctx_window_hint()
        except Exception as e:
            error_log.swallow("harness_gui._update_ctx_status.hint", e)

    def _update_ctx_window_hint(self):
        """上下文窗口生效值提示（自动检测/手动回退/自动关闭）。"""
        lbl = getattr(self, "_ctx_window_hint", None)
        if lbl is None:
            return
        try:
            info = self.agent.context_window_info()
        except Exception:
            info = {}
        try:
            n = int(info.get("window", 0) or 0)
        except (TypeError, ValueError):
            n = 0
        auto = bool(info.get("auto", True))
        src = str(info.get("source") or "manual")
        model = str(info.get("model") or "-")
        if not auto:
            head = t("ctx.window_auto_off", n=n)
        elif src == "detected":
            head = t("ctx.window_detected", n=n, model=model)
        else:
            head = t("ctx.window_manual", n=n)
        try:
            lbl.configure(text=head + "\n" + t("ctx.window_hint"))
        except Exception as e:
            error_log.swallow("harness_gui._update_ctx_window_hint", e)

    def _apply_ctx_detection(self, info, clear: bool = True):
        """应用一次服务端上下文探测结果到 Agent 与界面提示。"""
        ok = False
        if isinstance(info, dict) and info.get("ok"):
            try:
                n = int(info.get("context") or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                self.agent.apply_detected_context_window(
                    n, model=str(info.get("model") or ""),
                    base=str(info.get("base") or ""))
                self._local_ctx_info = dict(info)
                try:
                    self._update_max_tokens_hint(info)
                except Exception as e:
                    error_log.swallow("harness_gui._apply_ctx_detection.max_hint", e)
                ok = True
        if not ok and clear:
            self.agent.apply_detected_context_window(0)
        try:
            self._update_ctx_window_hint()
            self._update_ctx_status()
        except Exception as e:
            error_log.swallow("harness_gui._apply_ctx_detection", e)

    def _refresh_ctx_detection_async(self):
        """后台只读探测当前本地模型加载上下文；结果走队列由主线程应用。"""
        if not getattr(self, "_auto_ctx_probe", False):
            return
        try:
            def gv(k):
                var = self.setting_vars.get(k)
                if var is None:
                    return str(config_store.DEFAULTS.get(k, "") or "")
                return str(var.get() or "").strip()
            if gv("HARNESS_CTX_AUTO_WINDOW").strip().lower() in (
                    "0", "off", "false", "no"):
                return
            base = gv("LOCAL_BASE_URL") or config_store.DEFAULTS["LOCAL_BASE_URL"]
            model = gv("LOCAL_MODEL") or config_store.DEFAULTS["LOCAL_MODEL"]
            key = gv("LOCAL_API_KEY") or config_store.DEFAULTS["LOCAL_API_KEY"]
        except Exception as e:
            error_log.swallow("harness_gui._refresh_ctx_detection_async.read", e)
            return

        def _bg():
            try:
                res = _backends.probe_local_context(base, model, key)
            except Exception as e:
                res = {"ok": False, "detail": f"{type(e).__name__}: {str(e)[:120]}"}
            try:
                self.q.put(("ctx_detected", res if isinstance(res, dict) else {}))
            except Exception as e:
                error_log.swallow("harness_gui._refresh_ctx_detection_async.q", e)

        threading.Thread(target=_bg, daemon=True).start()

    def _on_chat_click(self, event=None):
        """点对话区：若焦点在主输入框，自动取消其焦点。"""
        try:
            entry = getattr(self, "entry", None)
            if entry is not None and entry.winfo_exists() and \
                    self.root.focus_get() == entry:
                self.root.focus_set()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_chat_click", e)

    def _chat_wheel_scroll(self, event):
        try:
            delta = int(getattr(event, "delta", 0) or 0)
        except Exception:
            delta = 0
        if delta:
            self.chat.yview_scroll(-1 if delta > 0 else 1, "units")
            # 对话是自动换行，任何滚轮都不应该产生横向位移。
            try:
                self.chat.xview_moveto(0.0)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._chat_wheel_scroll", e)
            # 用户主动往上翻后，流式输出不再把视口拽回底部；
            # 往下滚到接近底部时才重新跟随。
            if delta > 0:
                self._chat_follow = False
            else:
                self._chat_follow = self._chat_at_bottom()

    def _on_chat_wheel(self, event):
        """对话区自身收到滚轮：滚动并阻止 class 绑定重复处理。"""
        self._chat_wheel_scroll(event)
        return "break"

    def _inside_chat(self, w):
        chat = getattr(self, "chat", None)
        targets = (chat, getattr(self, "chat_wrap", None),
                   getattr(chat, "frame", None) if chat is not None else None)
        node = w
        while node is not None and node is not self.root:
            if node in targets:
                return True
            node = getattr(node, "master", None)
        return False

    def _wheel_over_chat(self, event=None):
        """用对话区矩形判断指针位置，避免每次滚轮都做 winfo_containing。"""
        # 不是对话页时直接否掉：对话 Text 可能仍被上层页签盖着（mapped=True），
        # 只按矩形判断会把设置页里的滚轮全部劫走。
        if getattr(self, "current_tab", "chat") != "chat":
            return False
        x = y = 0
        if event is not None:
            x = int(getattr(event, "x_root", 0) or 0)
            y = int(getattr(event, "y_root", 0) or 0)
        if not x and not y:
            try:
                x, y = self.root.winfo_pointerxy()
            except Exception:
                return False
        chat = getattr(self, "chat", None)
        if chat is None:
            return False
        # 对话页不在前台时几何是陈旧的，不能拿它判断指针位置——否则会把
        # 设置页里的滚轮全部劫持走（后端页滚不动就是这个原因）。
        try:
            if not chat.winfo_exists() or not chat.winfo_ismapped():
                return False
        except Exception:
            return False
        try:
            cx, cy = chat.winfo_rootx(), chat.winfo_rooty()
            cw, ch = chat.winfo_width(), chat.winfo_height()
        except Exception:
            return False
        return cx <= x < cx + cw and cy <= y < cy + ch

    def _on_focus_wheel(self, event):
        """焦点控件（Treeview/Text 等）先于 class 绑定截获滚轮。

        macOS 上滚轮有时发给焦点控件；class 绑定一旦处理（Treeview 会滚动自己
        并 break），bind_all 就轮不到。所以这里先按指针位置判断：在对话区滚对话，
        在后端页滚后端页，然后 break。
        """
        if self._wheel_over_chat(event):
            self._chat_wheel_scroll(event)
            return "break"
        c = self._settings_canvas_at(event)
        if c is not None:
            try:
                delta = int(getattr(event, "delta", 0) or 0)
            except Exception:
                delta = 0
            if delta:
                c.yview_scroll(-1 if delta > 0 else 1, "units")
            return "break"
        return None

    def _settings_canvas_at(self, event=None):
        """当前设置子页的滚动 Canvas（指针落在其中才返回）。"""
        if getattr(self, "current_tab", "") != "settings":
            return None
        key = getattr(self, "_settings_sub", "")
        c = getattr(self, "_settings_canvases", {}).get(key)
        if c is None and key == "backend":
            c = getattr(self, "_backend_canvas", None)
        if c is None:
            return None
        try:
            if not c.winfo_exists() or not c.winfo_ismapped():
                return None
        except Exception:
            return None
        x = y = 0
        if event is not None:
            x = int(getattr(event, "x_root", 0) or 0)
            y = int(getattr(event, "y_root", 0) or 0)
        if not x and not y:
            try:
                x, y = self.root.winfo_pointerxy()
            except Exception:
                return None
        try:
            w = self.root.winfo_containing(x, y)
            if w is not None and w.winfo_toplevel() is not self.root:
                return None
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._settings_canvas_at", e)
        try:
            cx, cy = c.winfo_rootx(), c.winfo_rooty()
            cw, ch = c.winfo_width(), c.winfo_height()
        except Exception:
            return None
        return c if (cx <= x < cx + cw and cy <= y < cy + ch) else None

    def _wheel_over_backend(self, event=None):
        """指针是否落在后端页的滚动区里（决定滚轮要不要接管）。"""
        if getattr(self, "current_tab", "") != "settings":
            return False
        # 设置页的子页是叠放切换的，所有子页都 mapped；必须用当前子页判断，
        # 否则在「媒体/任务」页滚轮会去滚动看不见的后端页。
        if getattr(self, "_settings_sub", "") != "backend":
            return False
        c = getattr(self, "_backend_canvas", None)
        if c is None:
            return False
        try:
            if not c.winfo_exists() or not c.winfo_ismapped():
                return False
        except Exception:
            return False
        x = y = 0
        if event is not None:
            x = int(getattr(event, "x_root", 0) or 0)
            y = int(getattr(event, "y_root", 0) or 0)
        if not x and not y:
            try:
                x, y = self.root.winfo_pointerxy()
            except Exception:
                return False
        # 指针在弹出窗口（模型清单等）里时不要接管：Treeview 自己有原生滚轮
        try:
            w = self.root.winfo_containing(x, y)
            if w is not None and w.winfo_toplevel() is not self.root:
                return False
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._wheel_over_backend", e)
        try:
            cx, cy = c.winfo_rootx(), c.winfo_rooty()
            cw, ch = c.winfo_width(), c.winfo_height()
        except Exception:
            return False
        return cx <= x < cx + cw and cy <= y < cy + ch

    def _on_global_wheel(self, event):
        """按指针位置路由滚轮，解决点过侧栏后焦点不在对话区的问题。"""
        if self._on_focus_wheel(event) == "break":
            return "break"
        return None

    def _draw_search_pill(self, width: int):
        """Canvas 画圆角胶囊搜索框：柔和底 + 内嵌 Entry + 右侧放大镜。"""
        c = self.search_pill
        if width < 40:
            return
        h, r = 26, 9   # 高、圆角半径
        c.delete("all")
        # 圆角胶囊（两个半圆弧 + 两个矩形，避免多边形锯齿）
        fill = SIDE_LIST_BG
        c.create_arc(0, 0, 2*r, h, start=90, extent=180, fill=fill, outline="")
        c.create_arc(width-2*r, 0, width, h, start=270, extent=180, fill=fill, outline="")
        c.create_rectangle(r, 0, width-r, h, fill=fill, outline="")
        # 聚焦时底色略微提亮（不画描边，保持参考图那种无边框的柔和感）
        try:
            focused = self.root.focus_get() == self.session_search
        except Exception:
            focused = False
        if focused:
            bright = NAVY_LIGHT
            c.create_arc(0, 0, 2*r, h, start=90, extent=180, fill=bright, outline="")
            c.create_arc(width-2*r, 0, width, h, start=270, extent=180,
                         fill=bright, outline="")
            c.create_rectangle(r, 0, width-r, h, fill=bright, outline="")
            self.session_search.configure(bg=bright)
        else:
            self.session_search.configure(bg=SIDE_LIST_BG)
        # Entry 放在胶囊左侧，留出右侧放大镜空间
        self.session_search.place(x=11, y=3, width=max(40, width-42), height=20)
        # 右侧放大镜（圆 + 柄）
        cx = width - 18
        c.create_oval(cx-4, h//2-5, cx+4, h//2+3, outline=SIDE_MUTED, width=1.5)
        c.create_line(cx+2, h//2+1, cx+7, h//2+6, fill=SIDE_MUTED, width=1.8)

    def _on_global_click(self, event=None):
        """全局点击：焦点在某个输入 widget（侧栏搜索框 / 设置输入框），
        但点的是它外面 → 让它失焦。"""
        try:
            focused = self.root.focus_get()
            if focused is None:
                return
            focused_s = str(focused)
            target = str(event.widget) if event else ""

            # 侧栏搜索框：点到 Entry 本身或承载它的 Canvas（放大镜区）都算内部
            w = getattr(self, "session_search", None)
            if w is not None and w.winfo_exists() and focused_s == str(w):
                inside = target == str(w) or target == str(w.winfo_parent())
                if not inside:
                    self.root.focus_set()   # 触发 FocusOut → 恢复 placeholder
                return

            # 主输入框：点它外面就失焦（欢迎页、侧栏、tab 都算外面）
            entry = getattr(self, "entry", None)
            if entry is not None and entry.winfo_exists() and focused_s == str(entry):
                if target != str(entry):
                    self.root.focus_set()
                return

            # 设置 tab 的各输入框：点到别的输入框/自身算内部，其它地方一律失焦
            entries = [e for e in getattr(self, "setting_entries", {}).values()
                       if e.winfo_exists()]
            if focused_s in [str(e) for e in entries]:
                if target != focused_s:
                    self.root.focus_set()
                return
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_global_click", e)

    def _readonly_key(self, event):
        """只读展示区：拦截一切键盘编辑，仅放行复制/全选与浏览键。
        state 保持 normal（disabled 的 Text 鼠标拖选无效），靠本方法防编辑。"""
        if event.keysym in ("c", "a") and (event.state & 0x4):   # Cmd/Ctrl+C / A
            return
        if event.keysym in ("Left", "Right", "Up", "Down", "Home", "End",
                            "Prior", "Next", "Shift_L", "Shift_R", "Control_L",
                            "Control_R", "Command_L", "Command_R"):
            return
        return "break"

    def _no_focus(self, event=None):
        """只读展示区（技能列表 / 预览 / 日志）被点击时，把键盘焦点交还窗口，
        避免这些区域抢焦点或留下焦点框。用 add='+' 绑定，不影响组件自身选中/滚动。
        延迟到 idle 执行，确保 Tk 的默认焦点处理完成后再覆盖。"""
        try:
            self.root.after_idle(self.root.focus_set)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._no_focus", e)

    def _on_window_resize(self, event=None):
        """窗口尺寸变化后延迟重算；全屏切换会有多次过渡 Configure。"""
        if event is not None and event.widget != self.root:
            return
        if getattr(self, "_resize_job", None):
            try:
                self.root.after_cancel(self._resize_job)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._on_window_resize", e)
        self._resize_job = self.root.after(
            120, lambda: self._apply_responsive_sizes(settle=True))

    def _apply_responsive_sizes(self, settle=False):
        try:
            w, h = self.root.winfo_width(), self.root.winfo_height()
            if w < 100 or h < 100:
                return
            side = getattr(self, "sidebar", None)
            if side is not None and side.winfo_exists():
                # 侧栏宽度按窗口 21% 自适应，但设上下限，避免窄窗口被压到看不见。
                new_w = max(getattr(self, "_sidebar_min_w", 300),
                            min(getattr(self, "_sidebar_max_w", 380), int(w * 0.21)))
                if getattr(self, "_sidebar_w", None) != new_w:
                    side.configure(width=new_w)
                    self._sidebar_w = new_w
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._apply_responsive_sizes", e)
        if settle:
            # macOS 全屏/退出全屏的 Configure 可能只发一次中间值，再兜底算一次。
            self._resize_job = self.root.after(
                260, lambda: self._apply_responsive_sizes(settle=False))

    def _search_focus_in(self, event=None):
        """聚焦搜索框：清掉 placeholder，切成正常文字色，画青色描边。"""
        if self.search_var.get() == self.SEARCH_HINT:
            self.search_var.set("")
        self.session_search.configure(fg=SIDE_TEXT, insertbackground=CYAN)
        self._draw_search_pill(self.search_pill.winfo_width())

    def _search_focus_out(self, event=None):
        """失焦搜索框：空则恢复 placeholder（灰色提示字），去掉描边。"""
        if not self.search_var.get().strip():
            self.session_search.configure(fg=SIDE_MUTED, insertbackground=SIDE_MUTED)
            # 直接设变量，避免 trace 里再触发一次刷新
            self.search_var.set(self.SEARCH_HINT)
        self._draw_search_pill(self.search_pill.winfo_width())

    def _on_search_changed(self):
        """搜索框输入变化：实时重新渲染会话列表（placeholder 视为空）。"""
        try:
            q = self.search_var.get()
            if q == self.SEARCH_HINT:
                return   # placeholder 不当作搜索词
            self._refresh_sessions()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_search_changed", e)

    def _refresh_sessions(self):
        self._setting_sessions = True
        try:
            metas = sorted(self.agent.list_sessions(),
                           key=lambda s: s.get("created_at", ""))
            active = self.agent.active_session_id()
            viewed = self._view_sid_current()
            readonly = False
            running = tuple(sorted(self.running_sids))
            # 按会话名过滤（大小写不敏感）
            query = (self.search_var.get().strip().lower()
                     if hasattr(self, "search_var") else "")
            if query == getattr(self, "SEARCH_HINT", "").lower():
                query = ""   # placeholder 不当作搜索词
            if query:
                metas = [m for m in metas
                         if query in m.get("title", "").lower()]
            # 数据/搜索词没变就别重建 Listbox：delete+insert+selection_set 会让
            # 选中项短暂消失又重现，看起来像会话蓝底在闪
            sig = tuple((m.get("id"), m.get("title"), m.get("message_count"))
                        for m in metas) + (active, viewed, query, self._ui_no_session,
                                           tuple(sorted(self._unread_sids)), running)
            if getattr(self, "_session_sig", None) == sig:
                return
            self._session_sig = sig
            self.session_sids = [m["id"] for m in metas]
            # Treeview 两列：名称/消息数，消息数列由 anchor=e 自动右对齐
            tv = self.session_list
            for iid in tv.get_children():
                tv.delete(iid)
            active_iid = None
            for m in metas:
                title = m.get('title', t('session.default'))
                if m["id"] in self.running_sids:
                    title = "▶ " + title
                if m["id"] in self._unread_sids and m["id"] != viewed:
                    title = "● " + title
                count = t('session.msg_count', n=m.get('message_count', 0))
                tv.insert("", "end", iid=m["id"], values=(title, count))
                if m["id"] == viewed:
                    active_iid = m["id"]
            # 无条件先清空旧选中：搜索后若当前激活会话不在结果里，旧高亮会残留。
            tv.selection_remove(tv.get_children())
            if self._ui_no_session:
                active_iid = None
            if active_iid is not None:
                tv.selection_set(active_iid)
                tv.see(active_iid)   # 当前查看的会话滚动到可见
            title = (t("session.none") if self._ui_no_session else
                     next((m.get("title", t("session.default")) for m in metas
                           if m["id"] == viewed), t("session.default")))
            if readonly:
                title += t("session.readonly_suffix")
            self.session_count.configure(text=t("session.count", n=len(metas)))
            self.header_session.configure(text=title)
        finally:
            self._setting_sessions = False

    def _ensure_chat_visible(self):
        self.welcome.place_forget()
        self.chat_wrap.place(relx=0, rely=0, relwidth=1, relheight=1)

    def _clear_chat_chips(self):
        """清空对话区内联图片引用（重建消息前调用；缓存保留复用）。"""
        self._chip_img_refs = []
        self._math_img_refs = {}
        self._math_waiters = {}
        self._math_seq = 0
        # 旧对话的缩略图占位回调作废（进行中的后台任务结果仍会进缓存）
        self._thumb_gen = getattr(self, "_thumb_gen", 0) + 1
        self._thumb_inflight = {}
        self._table_img_cache = {}

    def _show_welcome_home(self):
        """启动时没有打开会话：只显示欢迎页，不渲染任何历史。"""
        self._chat_cancel_render()
        self._chat_msgs = []
        self._chat_start = 0
        self._chat_render_anchor = None
        self._ensure_chat_visible()
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        self._chat_tables = []
        self._tool_blocks = {}
        self._tool_group = None
        self._math_img_refs = {}
        self._math_waiters = {}
        self.chat.configure(state="disabled")
        self._nav_reset()
        self.chat_wrap.place_forget()
        self.welcome.place(relx=0, rely=0, relwidth=1, relheight=1)

    def _set_session_controls(self, enabled: bool):
        if not enabled:
            for name in ("send_btn", "ctx_compress_btn", "upload_btn"):
                w = getattr(self, name, None)
                if w is not None:
                    try:
                        w.set_enabled(False)
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._set_session_controls", e)
            try:
                self._hide_stop()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._set_session_controls", e)
            return
        for name in ("send_btn", "upload_btn"):
            w = getattr(self, name, None)
            if w is not None:
                try:
                    w.set_enabled(True)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._set_session_controls", e)
        self._update_turn_controls()

    # ---------------- 多会话并发：按会话的视图/运行状态 ----------------
    def _viewed_sid(self) -> str:
        if getattr(self, "_ui_no_session", False):
            return ""
        return self.agent.active_session_id() or ""

    def _view_running(self) -> bool:
        sid = self._viewed_sid()
        return bool(sid) and sid in self.running_sids

    def _sid_busy(self, sid: str) -> bool:
        """会话是否在跑/压缩中（内核运行态 + GUI 侧排队/启动窗口都算）。"""
        sid = str(sid or "")
        return bool(sid) and (self.agent.is_session_running(sid)
                              or sid in self.running_sids
                              or sid in self._compressing_sids)

    def _sync_busy_flag(self):
        # self.busy 保留为“是否有任意会话在跑”（设置/后端等全局操作据此拦截）
        self.busy = bool(self.running_sids) or bool(getattr(self, "_compressing_sids", None))

    def _update_turn_controls(self):
        """按当前查看会话是否在跑，更新停止按钮 / 压缩按钮 / 发送按钮状态。"""
        try:
            sid = self._viewed_sid()
            running = bool(sid) and sid in self.running_sids
            if running:
                self._show_stop()
            else:
                self._hide_stop()
            if getattr(self, "send_btn", None) is not None:
                self.send_btn.set_enabled(bool(sid))
            if getattr(self, "ctx_compress_btn", None) is not None:
                comp = bool(sid) and sid in self._compressing_sids
                self.ctx_compress_btn.set_enabled(bool(sid) and not running and not comp)
                self.ctx_compress_btn.set_text(
                    t("ctx.compressing") if comp else t("ctx.compress"))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._update_turn_controls", e)

    def _readonly_viewing(self) -> bool:
        """多会话并发后不再有只读查看：任何会话都可查看/发送/停止。"""
        return False

    def _view_sid_current(self):
        """当前界面显示的会话（始终是 agent 的活动会话）。"""
        return self.agent.active_session_id()

    def _messages_for_view(self) -> list:
        """对话区应渲染的消息：取当前查看会话 runtime 的快照（线程安全）。"""
        try:
            sid = self._view_sid_current()
            if sid and hasattr(self.agent, "snapshot_history"):
                return list(self.agent.snapshot_history(sid))
        except Exception as e:
            error_log.swallow("harness_gui._messages_for_view", e)
        return list(getattr(self.agent, "history", []))

    def _reset_stream_state(self):
        try:
            self._clear_thinking_placeholder()
        except Exception as e:
            error_log.swallow("harness_gui._reset_stream_state.thinking", e)
        self._stream_tags = []
        self._stream_tag = None
        self._stream_pending = ""
        self._stream_cur = None
        self._stream_states = []
        self._empty_tokens = {}
        self._empty_block_keys = {}
        self._retry_notice_keys = {}

    def _return_to_live_view(self, toast: bool = False):
        """兼容保留：不再有只读查看模式。"""
        self._view_sid = None

    def _chat_cancel_render(self):
        """取消正在进行的窗口化渲染。"""
        self._chat_render_gen = getattr(self, "_chat_render_gen", 0) + 1
        job = getattr(self, "_chat_render_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._chat_cancel_render", e)
        self._chat_render_job = None
        self._chat_loading = False

    def _chat_at_bottom(self, tol: float = 0.02) -> bool:
        try:
            _first, last = self.chat.yview()
            return last >= 1.0 - tol
        except Exception:
            return True

    def _chat_see_end(self):
        """只有用户仍在底部时才跟随；用户往上翻时不抢滚动位置。"""
        if getattr(self, "_chat_loading", False):
            return
        if not getattr(self, "_chat_follow", True):
            return
        try:
            self.chat.see("end")
            self.chat.xview_moveto(0.0)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._chat_see_end", e)

    @staticmethod
    def _align_turn_start(msgs, start):
        """把窗口起点退到最近的用户消息，避免从工具调用中间开始。"""
        n = len(msgs)
        try:
            start = max(0, min(int(start), n))
        except Exception:
            start = 0
        while start > 0 and getattr(msgs[start], "type", "") != "human":
            start -= 1
        return start

    def _reload_chat(self, start=None, anchor_idx=None):
        """只渲染最近一页历史；更早的内容通过顶部入口按需加载。"""
        self._chat_cancel_render()
        self._reset_stream_state()
        msgs = self._messages_for_view()
        self._clear_chat_chips()
        self._chat_msgs = msgs
        if not msgs:
            self._chat_start = 0
            self._ensure_chat_visible()
            self.chat.configure(state="normal")
            self.chat.delete("1.0", "end")
            self._chat_tables = []
            self.chat.configure(state="disabled")
            self._nav_reset()
            self.chat_wrap.place_forget()
            self.welcome.place(relx=0, rely=0, relwidth=1, relheight=1)
            self._replay_live_for_view()
            return
        self._ensure_chat_visible()
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        self._nav_reset()
        self._tool_blocks = {}
        self._tool_seq = 0
        self._tool_result_pending = {}
        self._tool_group = None
        self._chat_tables = []
        if start is None:
            start = max(0, len(msgs) - CHAT_PAGE_SIZE)
        start = self._align_turn_start(msgs, start)
        self._chat_start = start
        if start > 0:
            self.chat.insert("end", t("history.load_earlier", n=start) + "\n",
                             ("loadearlier", "bubble_sys", "msg_gap"))
            self.chat.tag_configure("loadearlier", foreground=CYAN_DARK,
                                    font=(UI_FONT, 11, "bold"))
            self.chat.tag_bind("loadearlier", "<Button-1>",
                               lambda e: self._load_earlier())
            self.chat.tag_bind("loadearlier", "<Enter>",
                               lambda e: self.chat.configure(cursor="hand2"))
            self.chat.tag_bind("loadearlier", "<Leave>",
                               lambda e: self.chat.configure(cursor=""))
        try:
            self.chat.mark_set("chat_anchor", "end")
            self.chat.mark_gravity("chat_anchor", "left")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._reload_chat", e)
        self._chat_render_anchor = (anchor_idx if anchor_idx is not None and
                                    start <= anchor_idx < len(msgs) else None)
        self._chat_render_pending = {}
        self._chat_render_index = start
        self._chat_loading = True
        gen = self._chat_render_gen
        self.chat.configure(state="disabled")
        self._chat_render_job = self.root.after(
            1, lambda g=gen: self._render_chat_batch(g))

    def _load_earlier(self):
        if getattr(self, "_chat_loading", False):
            return
        cur = int(getattr(self, "_chat_start", 0) or 0)
        if cur <= 0:
            return
        self._reload_chat(start=max(0, cur - CHAT_PAGE_SIZE), anchor_idx=cur)

    def _render_chat_batch(self, gen):
        if gen != self._chat_render_gen or not self._chat_loading:
            return
        msgs = self._chat_msgs
        end = len(msgs)
        n = 0
        try:
            while self._chat_render_index < end and n < CHAT_RENDER_BATCH:
                i = self._chat_render_index
                if i == self._chat_render_anchor:
                    try:
                        self.chat.configure(state="normal")
                        self.chat.mark_set("chat_anchor", "end")
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._render_chat_batch", e)
                self._render_history_message(msgs[i], self._chat_render_pending)
                self._chat_render_index = i + 1
                n += 1
        except Exception:
            self._chat_loading = False
            self._chat_render_job = None
            try:
                self.chat.configure(state="disabled")
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._render_chat_batch", e)
            return
        if self._chat_render_index < end:
            self._chat_render_job = self.root.after(
                1, lambda g=gen: self._render_chat_batch(g))
            return
        # 渲染完成：有锚点就停在锚点，否则贴底。
        self._chat_loading = False
        self._chat_render_job = None
        try:
            if self._chat_render_anchor is not None:
                self.chat.yview("chat_anchor")
                self.chat.mark_unset("chat_anchor")
                self._chat_follow = False
            else:
                self.chat.see("end")
                self._chat_follow = True
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._render_chat_batch", e)
        self._chat_render_anchor = None
        self.chat.configure(state="disabled")
        self._replay_live_for_view()

    def _render_history_message(self, m, pending_calls: dict[str, str]):
        ts = (getattr(m, "additional_kwargs", {}) or {}).get("ts", "")
        role = {"human": t("you"), "ai": t("agent"), "tool": "tool",
                "system": "system"}.get(getattr(m, "type", ""),
                                        getattr(m, "type", "?"))
        raw_type = getattr(m, "type", "")
        text = _content_text(m)
        if raw_type == "tool":
            cid = str(getattr(m, "tool_call_id", "") or "")
            if cid and cid in pending_calls:
                self._update_tool_block(pending_calls[cid], text)
            else:
                self._append_tool_block(
                    str(getattr(m, "name", "") or "tool"), {}, text,
                    call_id=cid or f"hist_{len(self._tool_blocks)}", live=False)
            return
        calls = getattr(m, "tool_calls", None) or []
        if text.strip():
            self._append_chat_msg(role, text[:4000], ts, lazy_media=True)
        for call in calls:
            if not isinstance(call, dict):
                continue
            cid = str(call.get("id") or "")
            key = self._append_tool_block(
                str(call.get("name") or "?"), call.get("args") or {},
                call_id=cid or f"hist_{len(self._tool_blocks)}", live=False)
            if cid:
                pending_calls[cid] = key

    def _append_text(self, widget, text):
        widget.configure(state="normal")
        widget.insert("end", text)
        widget.see("end")
        widget.configure(state="disabled")

    def _link_click(self, event, url: str, tag: str):
        """只在点击真正落在链接文字像素上时才打开。
        Tk 会把右对齐行左侧空白的点击也算到行尾 tag 上，必须用像素坐标复核，
        否则点用户消息左边的空白会误打开链接文件。"""
        try:
            ranges = self.chat.tag_ranges(tag)
            for i in range(0, len(ranges), 2):
                start, end = ranges[i], ranges[i + 1]
                # 逐字符取 bbox 求并集（Tk 的 bbox 只接受单个 index）
                n = int(self.chat.count(start, end, "chars")[0])
                xs, ys, xe, ye = None, None, None, None
                for k in range(n):
                    bb = self.chat.bbox(f"{start} +{k}c")
                    if not bb:
                        continue
                    bx, by, bw, bh = bb
                    xs = bx if xs is None else min(xs, bx)
                    ys = by if ys is None else min(ys, by)
                    xe = bx + bw if xe is None else max(xe, bx + bw)
                    ye = by + bh if ye is None else max(ye, by + bh)
                if xs is None:
                    continue
                # event.x/y 相对 Text widget；留 2px 容差
                if xs - 2 <= event.x <= xe + 2 and ys - 2 <= event.y <= ye + 2:
                    self._open_link(url)
                    return
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._link_click", e)

    def _open_link(self, url: str):
        """Markdown 链接点击：网址用浏览器，本地路径用系统默认程序打开。"""
        url = (url or "").strip()
        if not url:
            return
        if re.match(r"^(https?|file|mailto):", url, re.I):
            webbrowser.open(url)
            return
        # workspace/... 等相对路径：拼到工作区；绝对路径直接用
        p = Path(url)
        if not p.is_absolute():
            p = self.ws / p
        if p.exists():
            _open_path(p)
        else:
            self._toast(t("file.not_found", path=url), error=True)

    def _table_spans(self):
        """把所有表格（数据行 + 1px 横线行）合并成文本区间 [(start, end), ...]。"""
        spans = []
        try:
            for tg in self.chat.tag_names():
                sx = str(tg)
                if not (sx.startswith("tbl_") or sx.startswith("tblhl_")):
                    continue
                rng = self.chat.tag_ranges(sx)
                for i in range(0, len(rng) - 1, 2):
                    spans.append((str(rng[i]), str(rng[i + 1])))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._table_spans", e)
            return []
        if not spans:
            return []

        def _pos(idx: str):
            try:
                a, b = str(idx).split(".")
                return int(a), int(b)
            except Exception:
                return (0, 0)

        spans.sort(key=lambda ab: _pos(ab[0]))
        merged = []
        for a, b in spans:
            if not merged:
                merged.append([a, b])
                continue
            pa, pb = merged[-1]
            try:
                adj = bool(self.chat.compare(a, "<=", pb))
            except Exception:
                adj = False
            if adj:
                try:
                    if self.chat.compare(b, ">", pb):
                        merged[-1][1] = b
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._table_spans", e)
            else:
                merged.append([a, b])
        return [(a, b) for a, b in merged]

    @staticmethod
    def _clean_table_fragment(raw: str) -> str:
        """清洗表格片段：去掉网格图留下的成对结构 Tab，保留空单元格与单元格内空行。"""
        out_lines = []
        for ln in str(raw).split("\n"):
            if "\t" in ln:
                lead_m = re.match(r"\t*", ln)
                lead = len(lead_m.group(0)) if lead_m else 0
                trail_m = re.search(r"\t*$", ln)
                trail = len(trail_m.group(0)) if trail_m else 0
                if lead == len(ln):
                    # 整行都是 Tab：ncols 列全空 → 输出 ncols-1 个分隔 Tab
                    tabs = len(ln)
                    out_lines.append("\t" * max(0, tabs // 2 - 1))
                    continue
                core = ln[lead:(len(ln) - trail if trail else len(ln))]
                lead_empty = max(0, (lead - 1) // 2)
                trail_empty = max(0, (trail - 1) // 2)
                core = re.sub(r"\t{2,}",
                              lambda m: "\t" * max(1, len(m.group(0)) // 2),
                              core)
                out_lines.append("\t" * lead_empty + core + "\t" * trail_empty)
            else:
                if ln.strip() == "":
                    continue          # 横线行（图被 Tk 自动省略）产生的空行
                out_lines.append(ln)
        return "\n".join(out_lines)

    def _on_chat_copy(self, event=None):
        """对话区复制：选区碰表格时清洗掉网格图留下的多余 Tab/空行，其余原样复制。"""
        try:
            rng = self.chat.tag_ranges("sel")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_chat_copy", e)
            return None
        if not rng:
            return None
        s, e = str(rng[0]), str(rng[-1])
        spans = self._table_spans()
        if not spans:
            return None
        overlapped = []
        for a, b in spans:
            try:
                if self.chat.compare(s, "<", b) and self.chat.compare(e, ">", a):
                    overlapped.append((a, b))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._on_chat_copy", e)
        if not overlapped:
            return None
        try:
            parts = []
            pos = s
            for a, b in overlapped:
                xs = s if self.chat.compare(s, ">", a) else a
                xe = e if self.chat.compare(e, "<", b) else b
                if self.chat.compare(pos, "<", xs):
                    parts.append(self.chat.get(pos, xs))
                raw = self.chat.get(xs, xe)
                cleaned = self._clean_table_fragment(raw)
                if cleaned:
                    parts.append(cleaned)
                    if self.chat.compare(xe, "<", e):
                        try:
                            nxt = self.chat.get(xe, f"{xe}+1c")
                        except Exception:
                            nxt = ""
                        if nxt and nxt != "\n":
                            parts.append("\n")
                pos = xe
            if self.chat.compare(pos, "<", e):
                parts.append(self.chat.get(pos, e))
            text = "".join(parts)
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            return "break"
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_chat_copy", e)
            return None

    def _table_rule_ppm(self, w: int, h: int) -> bytes:
        """生成 1px 网格线用的纯色 PPM 数据（颜色 LINE）。"""
        w, h = max(1, int(w)), max(1, int(h))
        rgb = rich_render.hex_rgb(globals().get("LINE", "#E2EAF3"))
        return b"P6\n%d %d\n255\n" % (w, h) + bytes(rgb) * (w * h)

    def _table_canvas_font(self, bold: bool = False):
        try:
            from tkinter import font as tkfont
            cache = getattr(self, "_table_font_cache", None)
            if cache is None:
                cache = self._table_font_cache = {}
            key = (UI_FONT, 10, bool(bold))
            f = cache.get(key)
            if f is None:
                f = tkfont.Font(root=self.root, family=UI_FONT, size=10,
                                weight=("bold" if bold else "normal"))
                cache[key] = f
            return f
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._table_canvas_font", e)
            return None

    def _table_native_plan(self, rows: list[list[str]]):
        """原生文本表格的像素布局：列宽/折行/制表位（在主 Text 内直接渲染）。"""
        font_r = self._table_canvas_font(False)
        font_b = self._table_canvas_font(True) or font_r
        if font_r is None or font_b is None:
            return None
        pad_x = 10
        ncols = max(len(r) for r in rows)
        if ncols <= 0:
            return None
        norm: list[list[str]] = []
        for r in rows:
            cells = [_table_cell_text(c if c is not None else "") for c in r]
            cells += [""] * (ncols - len(cells))
            norm.append(cells)
        sep = 1
        # 总宽上限：不超过 820，也不超过当前对话区可用宽度（防止超宽后被横向裁剪）
        avail = 820
        try:
            vw = int(self.chat.winfo_width())
            if vw > 1:
                avail = max(240, min(820, vw - 60))
        except Exception:
            avail = 820
        per_col = max(1, (avail - sep * (ncols + 1)) // max(1, ncols))
        if per_col < 2 * pad_x + 16:
            pad_x = max(2, (per_col - 12) // 2)
        cell_budget = max(12, per_col - 2 * pad_x)
        wrap_w = max(12, min(max(80, int(820 / max(1, ncols)) - 24), cell_budget))
        try:
            line_h = max(int(font_r.metrics("linespace")),
                         int(font_b.metrics("linespace")), 12)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._table_native_plan.metrics", e)
            line_h = 18
        cell_lines: list[list[list[str]]] = []
        col_w = [0] * ncols
        for r_i, row in enumerate(norm):
            f = font_b if r_i == 0 else font_r
            rl: list[list[str]] = []
            for c in range(ncols):
                lines = rich_render.wrap_cell(row[c], f.measure, wrap_w)
                rl.append(lines)
                for ln in lines:
                    try:
                        col_w[c] = max(col_w[c], int(f.measure(ln)))
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._table_native_plan.measure", e)
            cell_lines.append(rl)
        col_w = [w + 2 * pad_x for w in col_w]
        row_ml = [max(len(cl) for cl in rl) for rl in cell_lines]
        # 表格总宽对齐到 8px 倍数（最后一列补 Δ），横向网格线图片可按宽度复用、缓存有界
        base_w = sum(col_w) + sep * (ncols + 1)
        rem = base_w % 8
        if rem:
            col_w[-1] += 8 - rem
        W = sum(col_w) + sep * (ncols + 1)
        stops: list[int] = []
        x = sep
        for c in range(ncols):
            stops.append(x + pad_x)
            x += col_w[c]
            stops.append(x)          # 单元格右边界（放竖向网格线）
            x += sep
        return {"W": W, "nrows": len(rows), "ncols": ncols,
                "cell_lines": cell_lines, "row_ml": row_ml, "stops": stops,
                "line_h": line_h, "v_h": line_h + 10}

    def _table_insert_native(self, rows, plan, at=None):
        """把表格作为原生文本行 + 内联 1px 网格线图片插入主对话 Text。

        不创建任何子窗口：文字可原生选中/复制、矢量锐利，滚动与正文完全同步。
        行高由行内竖线图片撑起（文字垂直居中，上下各留 5px），新行分隔线是
        1px 高的纯色图片行（tag 用 1pt 字体把行高压成 1px），横竖线严丝合缝。
        """
        chat = self.chat
        self._table_seq = getattr(self, "_table_seq", 0) + 1
        n = self._table_seq
        tbl = f"tbl_{n}"        # 制表位 + 10pt 字体（整行含换行）
        hdrf = f"tblhf_{n}"     # 表头粗体（整行含换行）
        hdrb = f"tblh_{n}"      # 表头底色/字色（仅内容，不含换行）
        body = f"tblb_{n}"      # 正文颜色
        hline = f"tblhl_{n}"    # 1px 分隔线（1pt 字体压行高）
        try:
            chat.tag_configure(tbl, tabs=tuple(plan["stops"]),
                               font=(UI_FONT, 10))
            chat.tag_configure(hdrf, font=(UI_FONT, 10, "bold"))
            chat.tag_configure(hdrb, background=TAB_BG, foreground=HEADING_FG)
            chat.tag_configure(body, foreground=TEXT)
            chat.tag_configure(hline, font=(UI_FONT, 1))
            chat.tag_bind(tbl, "<Button-3>",
                          lambda e, rs=rows: (self._copy_table_md(rs), "break")[1])
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._table_insert_native.tags", e)
        # 按尺寸复用网格线 PhotoImage（横线宽度已对齐 8px 倍数，缓存项有限）
        cache = getattr(self, "_table_img_cache", None)
        if cache is None:
            cache = self._table_img_cache = {}
        line_color = str(globals().get("LINE", ""))
        vkey = ("v", int(plan["v_h"]), line_color)
        hkey = ("h", int(plan["W"]), line_color)
        vimg = cache.get(vkey)
        himg = cache.get(hkey)
        try:
            if vimg is None:
                vimg = tk.PhotoImage(data=self._table_rule_ppm(1, plan["v_h"]))
                cache[vkey] = vimg
            if himg is None:
                himg = tk.PhotoImage(data=self._table_rule_ppm(plan["W"], 1))
                cache[hkey] = himg
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._table_insert_native.img", e)
            return
        pos = "end"
        if at is not None:
            try:
                chat.mark_set("tbl_ins", at)
                chat.mark_gravity("tbl_ins", "right")
                pos = "tbl_ins"
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._table_insert_native.mark", e)
                pos = "end"
        # Tk 在未指定标签插入时会继承插入点前一个字符的标签（如 bubble_agent 的
        # lmargin=16/rmargin=48）；历史懒展开时会让整张表向右错位、制表位对不上。
        # 记录插入点周边已有标签，插完每行后从表格行上摘掉。
        own_tags = {tbl, hdrf, hdrb, body, hline}
        inherit: set[str] = set()
        try:
            cands = []
            if pos == "end":
                e1 = chat.index("end-1c")
                cands = [e1, chat.index(f"{e1}-1c")]
            else:
                cands = [chat.index(pos), chat.index(f"{pos}-1c")]
            for c_i in cands:
                for tgx in chat.tag_names(c_i):
                    sx = str(tgx)
                    if sx not in own_tags:
                        inherit.add(sx)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._table_insert_native.inherit", e)

        def _strip_inherited(a, b):
            for tgx in inherit:
                try:
                    chat.tag_remove(tgx, a, b)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._table_insert_native.strip", e)

        def _idx_at_pos():
            return chat.index("end-1c") if pos == "end" else chat.index(pos)

        def add_hline():
            st_i = _idx_at_pos()
            chat.image_create(pos, image=himg)
            ec_i = _idx_at_pos()          # 图片之后（不含换行）
            chat.insert(pos, "\n")
            end_i = chat.index(f"{ec_i}+1c")   # 含换行，用 1pt 字体把行高压成 1px
            chat.tag_add(hline, st_i, end_i)
            _strip_inherited(st_i, end_i)

        def add_row(r_i: int):
            ml = plan["row_ml"][r_i]
            for li in range(ml):
                st_i = _idx_at_pos()
                chat.image_create(pos, image=vimg)
                for c in range(plan["ncols"]):
                    chat.insert(pos, "\t")
                    cl = plan["cell_lines"][r_i][c]
                    txt = cl[li] if li < len(cl) else ""
                    if txt:
                        chat.insert(pos, txt)
                    chat.insert(pos, "\t")
                    chat.image_create(pos, image=vimg)
                ec_i = _idx_at_pos()      # 内容之后（不含换行）
                chat.insert(pos, "\n")
                end_i = chat.index(f"{ec_i}+1c")   # 含换行：字体/制表位作用于整行
                chat.tag_add(tbl, st_i, end_i)
                if r_i == 0:
                    chat.tag_add(hdrf, st_i, end_i)
                    chat.tag_add(hdrb, st_i, ec_i)   # 底色只覆盖内容，止于表宽
                else:
                    chat.tag_add(body, st_i, ec_i)
                _strip_inherited(st_i, end_i)

        add_hline()
        for r_i in range(plan["nrows"]):
            add_row(r_i)
            add_hline()
        if at is not None:
            try:
                chat.mark_unset("tbl_ins")
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._table_insert_native.unset", e)

    def _copy_table_md(self, rows: list[list[str]]):
        """右键复制表格：还原为 Markdown 文本进剪贴板。"""
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(rich_render.markdown_table(rows))
            self._toast(t("toast.table_copied"))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._copy_table_md", e)

    def _expand_lazy_table(self, tag: str, rows: list[list[str]]):
        ranges = self.chat.tag_ranges(tag)
        if not ranges:
            return
        at = ranges[0]
        self.chat.configure(state="normal")
        self.chat.delete(ranges[0], ranges[-1])
        self._insert_table(rows, at=at)
        self.chat.configure(state="disabled")

    def _insert_table(self, rows: list[list[str]], lazy: bool = False, at=None):
        """把 GFM 表格渲染成网格样式；历史里先放占位符，点击再展开。

        采用「主 Text 原生文本 + 内联 1px 网格线图片」：无子窗口，滚动与正文同步，
        文字原生可选可复制，右键复制 Markdown。
        """
        if not rows:
            return
        ncols = max(len(r) for r in rows)
        if lazy:
            self._table_ph_seq = getattr(self, "_table_ph_seq", 0) + 1
            tag = f"tableph_{self._table_ph_seq}"
            self.chat.insert(at or "end",
                             t("table.lazy", rows=len(rows), cols=ncols) + "\n",
                             (tag, "bubble_sys", "md_tool"))
            self.chat.tag_configure(tag, foreground=MUTED,
                                    font=(UI_FONT, 10, "bold"))
            self.chat.tag_bind(tag, "<Button-1>",
                               lambda e, tg=tag, rs=rows:
                               self._expand_lazy_table(tg, rs))
            self.chat.tag_bind(tag, "<Enter>",
                               lambda e: self.chat.configure(cursor="hand2"))
            self.chat.tag_bind(tag, "<Leave>",
                               lambda e: self.chat.configure(cursor=""))
            return
        plan = self._table_native_plan(rows)
        if plan is not None:
            self._table_insert_native(rows, plan, at=at)
            return
        # 兜底（字体测量不可用时）：旧的每格一个 Label 的网格
        wrap = max(80, int(820 / max(1, ncols)) - 24)
        frame = tk.Frame(self.chat, bg=LINE, bd=0, highlightthickness=0)
        frame.bind("<Button-3>",
                   lambda e, rs=rows: (self._copy_table_md(rs), "break")[1])
        for r, row in enumerate(rows):
            header = r == 0
            for c in range(ncols):
                cell = row[c] if c < len(row) else ""
                lbl = tk.Label(
                    frame, text=_table_cell_text(cell) or " ",
                    bg=(TAB_BG if header else CHAT_BG),
                    fg=(HEADING_FG if header else TEXT),
                    font=(UI_FONT, 10, "bold" if header else "normal"),
                    anchor="w", justify="left", padx=10, pady=5,
                    wraplength=wrap)
                lbl.grid(row=r, column=c, sticky="nsew",
                         padx=(1 if c else 0), pady=(1 if r else 0))
                lbl.bind("<Button-3>",
                         lambda e, rs=rows: (self._copy_table_md(rs), "break")[1])
        if at is None:
            self.chat.window_create("end", window=frame, padx=16, pady=4)
            self.chat.insert("end", "\n")
        else:
            self.chat.window_create(at, window=frame, padx=16, pady=4)
            self.chat.insert(f"{at}+1c", "\n")
        self._chat_tables.append(frame)

    def _insert_md(self, text: str, bubble_tag: str, base_font_tag: str,
                   bg_tag: str = "", lazy_media: bool = False):
        """把 markdown 片段渲染进 chat，应用文字级底色与内联样式。"""
        # 只渲染标准 Markdown 链接 [文字](目标)；反引号里的路径保留为行内代码，
        # 不做“看到 /xxx 或 workspace/xxx 就当本地文件”的强行转换。
        # 裸 URL（如 http://127.0.0.1:8000/xxx.html）缩短成 [域名/文件名](url)，
        # 避免长 URL 在对话区按字符折行显示成一坨
        def _shorten_bare_url(m):
            url = m.group(0)
            try:
                from urllib.parse import urlparse
                p = urlparse(url)
                host = p.netloc
                tail = Path(p.path).name or p.path.rstrip("/")
                label = f"{host}/{tail}" if tail else host
                if len(label) > 40:
                    label = label[:37] + "…"
            except Exception:
                label = url[:40] + "…" if len(url) > 40 else url
            return f"[{label}]({url})"
        # 保护行内代码 `...`：里面的 URL（如 `curl http://...`）不该被转成
        # markdown 链接，否则反引号内的 [label](url) 不被解析→裸语法显示+换行
        code_snips = []
        def _stash_code(m):
            code_snips.append(m.group(0))
            return f"\x00CODE{len(code_snips)-1}\x00"
        text = re.sub(r"`[^`\n]+`", _stash_code, text)
        # (?<!\() 排除 markdown 链接 [name](URL) 里的 URL
        text = re.sub(r"(?<!\()https?://[^\s<>\)\]】]+", _shorten_bare_url, text)
        # 还原行内代码
        for i, snip in enumerate(code_snips):
            text = text.replace(f"\x00CODE{i}\x00", snip)
        for seg, style in md_render.parse(text):
            if isinstance(style, tuple) and style:
                if style[0] == "table":
                    self._insert_table(style[1], lazy=lazy_media)
                    continue
                if style[0] in ("math_inline", "math_block"):
                    self._insert_math(str(style[1]), style[0] == "math_block",
                                      bubble_tag, base_font_tag, bg_tag)
                    continue
            if not seg:
                continue
            tags = [bubble_tag, base_font_tag]
            if bg_tag:
                tags.append(bg_tag)
            url = None
            if isinstance(style, tuple) and style[0] == "link":
                url = style[1]
                # 本地文件/图片链接：自绘圆角胶囊 PNG，用 image_create 内联进文字流
                # （像字符一样占位、不换行、前后文字紧贴，且右对齐消息不错位）
                is_file = not re.match(r"^(https?|file|mailto):", url.strip(), re.I)
                if is_file:
                    suffix = Path(url).suffix.lower()
                    kind = "image" if suffix in {".png", ".jpg", ".jpeg", ".gif",
                                                  ".webp", ".bmp"} else "file"
                    chip_img = self._file_chip_image(seg, kind)
                    if chip_img:
                        itag = "chipimg_" + str(abs(hash(url)))
                        # image_create 不支持 tags 参数：先插入，再把当前段 tags
                        # （含 bubble_you 的 justify=right）打到图片位置，否则掉到左边
                        self.chat.image_create("end", image=chip_img, padx=0, pady=0)
                        for t in tags:
                            self.chat.tag_add(t, "end-2c", "end-1c")
                        self.chat.tag_add(itag, "end-2c", "end-1c")
                        self.chat.tag_bind(itag, "<Button-1>",
                                           lambda e, u=url: self._open_link(u))
                        self.chat.tag_bind(itag, "<Button-3>",
                                           lambda e, u=url: self._save_media(
                                               self.ws / u if not Path(u).is_absolute() else Path(u)))
                        self._chip_img_refs.append(chip_img)   # 保活
                    else:
                        self.chat.insert("end", seg, tuple(tags + ["md_link"]))
                    continue   # 胶囊已插入，不走下面的文字插入
                else:
                    tags.append("md_link")
                # 动态 tag：同一 URL 复用，便于绑定点击
                ltag = "link_" + str(abs(hash(url)))
                if ltag not in self._link_tags:
                    self._link_tags[ltag] = url
                    if is_file:
                        # 文件胶囊（用户消息文字版）：深色字无下划线，保持胶囊观感
                        self.chat.tag_configure(ltag, foreground=NAVY_DEEP,
                                                underline=False)
                    else:
                        self.chat.tag_configure(ltag, foreground=CHAT_LINK,
                                                underline=True)
                    self.chat.tag_bind(ltag, "<Button-1>",
                                       lambda e, u=url, g=ltag: self._link_click(e, u, g))
                tags.append(ltag)
            elif isinstance(style, str):
                mapping = {
                    "bold": "md_bold", "italic": "md_italic",
                    "bolditalic": "md_bolditalic", "strike": "md_strike",
                    "code": "md_code", "codeblock": "md_codeblock",
                    "h1": "md_h1", "h2": "md_h2", "h3": "md_h3",
                    "bullet_mark": "md_bullet", "quote": "md_quote",
                }
                if style in mapping:
                    tags.append(mapping[style])
            self.chat.insert("end", seg, tuple(tags))

    _MATH_IMG_REF_CAP = 200

    def _ensure_math_worker(self):
        """启动后台数学渲染线程（首次会预热 matplotlib 字体缓存）。"""
        t = getattr(self, "_math_worker_thread", None)
        if t is not None and t.is_alive():
            return
        def _worker():
            try:
                import math_render
                math_render.warmup()
            except Exception as e:
                error_log.swallow("harness_gui.math_worker.warmup", e)
            while True:
                try:
                    item = self._math_jobs.get()
                except Exception:
                    return
                if item is None:
                    return
                key, params = item
                try:
                    import math_render
                    res = math_render.render(**params)
                except Exception as e:
                    try:
                        import math_render
                        res = math_render.MathRender(
                            error=f"{type(e).__name__}: {str(e)[:120]}")
                    except Exception:
                        res = None
                try:
                    self._math_results.put((key, res))
                except Exception as e:
                    error_log.swallow("harness_gui.math_worker.result", e)
        t = threading.Thread(target=_worker, name="math-render", daemon=True)
        self._math_worker_thread = t
        t.start()

    def _schedule_math_poll(self):
        if getattr(self, "_math_poll_job", None) is not None:
            return
        try:
            self._math_poll_job = self.root.after(80, self._poll_math_results)
        except Exception as e:
            error_log.swallow("harness_gui._schedule_math_poll", e)

    def _keep_math_ref(self, photo):
        refs = getattr(self, "_math_img_refs", None)
        if not isinstance(refs, dict):
            refs = self._math_img_refs = {}
        refs[id(photo)] = photo
        while len(refs) > self._MATH_IMG_REF_CAP:
            refs.pop(next(iter(refs)))

    def _insert_math_photo(self, photo, tex: str, display: bool, tags: list[str]):
        self.chat.image_create(
            "end", image=photo,
            align=("center" if display else "baseline"),
            padx=0, pady=(4 if display else 0))
        for tg in tags:
            self.chat.tag_add(tg, "end-2c", "end-1c")
        self._math_seq = getattr(self, "_math_seq", 0) + 1
        mtag = f"mathimg_{self._math_seq}"
        self.chat.tag_add(mtag, "end-2c", "end-1c")
        self.chat.tag_bind(mtag, "<Button-3>",
                           lambda e, raw=tex: self._copy_math_tex(raw))
        self._keep_math_ref(photo)

    def _insert_math_fallback(self, tex: str, display: bool, tags: list[str]):
        raw = f"$${tex}$$" if display else f"${tex}$"
        fb_tags = list(tags)
        fb_tags.append("md_codeblock" if display else "md_code")
        self.chat.insert("end", raw, tuple(fb_tags))

    def _math_key_params(self, tex: str, display: bool):
        try:
            dpi = float(self.root.winfo_fpixels("1i") or 96.0)
        except Exception:
            dpi = 96.0
        try:
            rgb16 = self.root.winfo_rgb(TEXT)
            rgb = tuple(max(0, min(255, int(c) >> 8)) for c in rgb16)
        except Exception:
            rgb = (30, 30, 30)
        key = (str(tex), bool(display), theme.is_dark(), round(dpi, 1), str(TEXT))
        params = {
            "tex": str(tex),
            "font_size": (14.0 if display else 12.0),
            "color": rgb,
            "dpi": dpi,
            "max_width": (760 if display else 680),
            "max_height": 420,
        }
        return key, params

    def _copy_math_tex(self, tex: str):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(tex))
            self._toast(t("toast.math_copied"))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._copy_math_tex", e)

    def _replace_math_placeholder(self, tag: str, info: dict, photo):
        if photo is None:
            return
        try:
            ranges = self.chat.tag_ranges(tag)
        except Exception:
            return
        if not ranges:
            return
        prev_state = "disabled"
        try:
            prev_state = self.chat.cget("state")
        except Exception as e:
            error_log.swallow("harness_gui._replace_math_placeholder.state", e)
        try:
            at = ranges[0]
            end_range = ranges[1] if len(ranges) > 1 else ranges[-1]
            self.chat.configure(state="normal")
            self.chat.delete(ranges[0], end_range)
            display = bool(info.get("display"))
            tex = str(info.get("tex") or "")
            tags = list(info.get("tags") or [])
            self.chat.image_create(
                at, image=photo,
                align=("center" if display else "baseline"),
                padx=0, pady=(4 if display else 0))
            end_idx = f"{at}+1c"
            for tg in tags:
                self.chat.tag_add(tg, at, end_idx)
            self._math_seq = getattr(self, "_math_seq", 0) + 1
            mtag = f"mathimg_{self._math_seq}"
            self.chat.tag_add(mtag, at, end_idx)
            self.chat.tag_bind(mtag, "<Button-3>",
                               lambda e, raw=tex: self._copy_math_tex(raw))
            self._keep_math_ref(photo)
        except Exception as e:
            error_log.swallow("harness_gui._replace_math_placeholder", e)
        finally:
            try:
                self.chat.configure(state=prev_state)
            except Exception as e:
                error_log.swallow("harness_gui._replace_math_placeholder.state", e)

    def _poll_math_results(self):
        self._math_poll_job = None
        try:
            while True:
                try:
                    key, res = self._math_results.get_nowait()
                except queue.Empty:
                    break
                self._math_pending_keys.discard(key)
                try:
                    self._handle_math_result(key, res)
                except Exception as e:
                    error_log.swallow("harness_gui._poll_math_results.item", e)
        except Exception as e:
            error_log.swallow("harness_gui._poll_math_results", e)
        finally:
            if getattr(self, "_math_pending_keys", None):
                self._schedule_math_poll()

    def _handle_math_result(self, key, res):
        photo = None
        err = ""
        if res is None:
            err = "render failed"
        elif getattr(res, "error", ""):
            err = str(getattr(res, "error"))
        elif getattr(res, "png", b""):
            try:
                photo = tk.PhotoImage(data=res.png)
            except Exception as e:
                err = str(e)[:120]
        else:
            err = "render failed"
        cache = getattr(self, "_math_cache", None)
        if cache is None:
            cache = self._math_cache = {}
        self._cache_put(cache, key, (photo, err))
        waiters = getattr(self, "_math_waiters", {}) or {}
        for tag, info in list(waiters.items()):
            if info.get("key") != key:
                continue
            waiters.pop(tag, None)
            if photo is not None:
                self._replace_math_placeholder(tag, info, photo)
            else:
                # 渲染失败：保留原文占位，只清掉临时占位 tag
                try:
                    self.chat.tag_remove(tag, "1.0", "end")
                except Exception as e:
                    error_log.swallow("harness_gui._handle_math_result.tag_remove", e)

    def _insert_math(self, tex: str, display: bool, bubble_tag: str,
                     base_font_tag: str, bg_tag: str = ""):
        """把行内/块级公式渲染成内联图片；首次冷启动先显示原文并在后台替换。"""
        tex = str(tex or "").strip()
        tags = [bubble_tag, base_font_tag]
        if bg_tag:
            tags.append(bg_tag)
        try:
            import math_render
        except Exception as e:
            error_log.swallow("harness_gui._insert_math.import", e)
            self._insert_math_fallback(tex, display, tags)
            return
        key, params = self._math_key_params(tex, display)
        cache = getattr(self, "_math_cache", None)
        if cache is None:
            cache = self._math_cache = {}
        if key in cache:
            photo, _err = cache[key]
            if photo is not None:
                self._insert_math_photo(photo, tex, display, tags)
            else:
                self._insert_math_fallback(tex, display, tags)
            return
        if math_render.is_ready():
            try:
                res = math_render.render(**params)
            except Exception as e:
                res = math_render.MathRender(
                    error=f"{type(e).__name__}: {str(e)[:120]}")
            photo = None
            err = getattr(res, "error", "") or ""
            if not err and getattr(res, "png", b""):
                try:
                    photo = tk.PhotoImage(data=res.png)
                except Exception as e:
                    err = str(e)[:120]
            self._cache_put(cache, key, (photo, err))
            if photo is not None:
                self._insert_math_photo(photo, tex, display, tags)
            else:
                self._insert_math_fallback(tex, display, tags)
            return
        # 后台预热/渲染尚未完成：先插入原文占位，完成后由 poll 替换成图片
        self._ensure_math_worker()
        pending = getattr(self, "_math_pending_keys", None)
        if pending is None:
            pending = self._math_pending_keys = set()
        if key not in pending:
            pending.add(key)
            self._math_jobs.put((key, params))
        raw = f"$${tex}$$" if display else f"${tex}$"
        fb_tags = list(tags)
        fb_tags.append("md_codeblock" if display else "md_code")
        self._math_seq = getattr(self, "_math_seq", 0) + 1
        tag = f"mathph_{id(self)}_{self._math_seq}"
        self.chat.insert("end", raw, tuple(fb_tags + [tag]))
        waiters = getattr(self, "_math_waiters", None)
        if waiters is None:
            waiters = self._math_waiters = {}
        waiters[tag] = {"key": key, "tex": tex, "display": display,
                        "tags": list(tags)}
        self._schedule_math_poll()

    def _file_chip_image(self, name: str, kind: str = "file"):
        """自绘整张附件胶囊 PNG：圆角浅灰底 + 蓝色方形图标 + 文件名。
        返回 PhotoImage（缓存）。用 image_create 内联进 Text，像字符一样
        占位、不换行，使前后文字与胶囊紧贴。"""
        key = f"chip_{kind}_{name}"
        cache = getattr(self, "_chip_img_cache", None)
        if cache is None:
            cache = self._chip_img_cache = {}
        if key in cache:
            return cache[key]
        try:
            from PIL import Image, ImageDraw, ImageFont
            import io
            SCALE = 3   # 3x 超采样后 LANCZOS 缩小，Retina 下文字/边缘更锐利
            fs = 12
            font_big = None
            font_path = None
            for fp in ("/System/Library/Fonts/PingFang.ttc",
                       "/System/Library/Fonts/STHeiti Medium.ttc",
                       "/System/Library/Fonts/Hiragino Sans GB.ttc"):
                try:
                    ImageFont.truetype(fp, fs)   # 探测可用性
                    font_path = fp
                    break
                except Exception:
                    continue
            if font_path:
                font_big = ImageFont.truetype(font_path, fs * SCALE)
            else:
                font_big = ImageFont.load_default()
            text = str(name)
            tb = font_big.getbbox(text)
            tw = (tb[2] - tb[0]) / SCALE
            pad_x, icon_box, gap = 9, 16, 5
            W = pad_x + icon_box + gap + tw + pad_x
            H = 24
            bg = (232, 236, 241, 255) if not theme.is_dark() else (42, 45, 49, 255)
            fg = (16, 30, 54, 255) if not theme.is_dark() else (220, 233, 245, 255)
            blue = (59, 130, 246, 255)
            white = (255, 255, 255, 255)
            # 在 SCALE 倍画布上画
            img = Image.new("RGBA", (int(W*SCALE), int(H*SCALE)), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((0, 0, int(W*SCALE)-1, int(H*SCALE)-1),
                                radius=11*SCALE, fill=bg)
            ix, iy = pad_x*SCALE, ((H - icon_box)//2)*SCALE
            ib = icon_box*SCALE
            d.rounded_rectangle((ix, iy, ix+ib-1, iy+ib-1),
                                radius=4*SCALE, fill=blue)
            if kind == "image":
                d.ellipse((ix+4*SCALE, iy+3*SCALE, ix+8*SCALE, iy+7*SCALE), fill=white)
                d.polygon([(ix+2*SCALE, iy+13*SCALE), (ix+7*SCALE, iy+8*SCALE),
                           (ix+10*SCALE, iy+11*SCALE), (ix+13*SCALE, iy+6*SCALE),
                           (ix+14*SCALE, iy+13*SCALE)], fill=white)
            else:
                d.polygon([(ix+4*SCALE, iy+3*SCALE), (ix+11*SCALE, iy+3*SCALE),
                           (ix+13*SCALE, iy+6*SCALE), (ix+13*SCALE, iy+13*SCALE),
                           (ix+4*SCALE, iy+13*SCALE)],
                          outline=white, width=1*SCALE)
                d.line((ix+11*SCALE, iy+3*SCALE, ix+11*SCALE, iy+6*SCALE,
                        ix+13*SCALE, iy+6*SCALE), fill=white, width=1*SCALE)
            d.text(((pad_x+icon_box+gap)*SCALE, ((H-fs)//2-2)*SCALE), text,
                   font=font_big, fill=fg)
            # LANCZOS 缩回目标尺寸，边缘抗锯齿、文字锐利
            img = img.resize((int(W), int(H)), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            photo = tk.PhotoImage(data=buf.getvalue())
            self._cache_put(cache, key, photo)
            return photo
        except Exception:
            return None

    # 内存缓存上限（PhotoImage 占内存，只增不淘汰会缓慢膨胀）
    _CACHE_CAP = 100

    @staticmethod
    def _cache_put(cache: dict, key: str, value):
        """带上限的 LRU-ish 缓存写入：满了先丢最早插入的项（dict 保序）。"""
        if key in cache:
            del cache[key]
        cache[key] = value
        if len(cache) > HarnessGUI._CACHE_CAP:
            oldest = next(iter(cache))
            cache.pop(oldest, None)

    def _ensure_thumb_worker(self):
        """启动后台缩略图线程：PIL 解码/缩放 + PPM 编码都在后台做，不卡界面。"""
        t = getattr(self, "_thumb_worker_thread", None)
        if t is not None and t.is_alive():
            return
        def _worker():
            while True:
                try:
                    item = self._thumb_jobs.get()
                except Exception:
                    return
                if item is None:
                    return
                key, path_str, bg = item
                try:
                    ppm = rich_render.thumbnail_ppm(path_str, (360, 240), bg)
                except Exception as e:
                    error_log.swallow("harness_gui.thumb_worker.render", e)
                    ppm = None
                try:
                    self._thumb_results.put((key, ppm))
                except Exception as e:
                    error_log.swallow("harness_gui.thumb_worker.result", e)
        t = threading.Thread(target=_worker, name="thumb-render", daemon=True)
        self._thumb_worker_thread = t
        t.start()

    def _schedule_thumb_poll(self):
        if getattr(self, "_thumb_poll_job", None) is not None:
            return
        try:
            self._thumb_poll_job = self.root.after(40, self._poll_thumb_results)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._schedule_thumb_poll", e)

    def _poll_thumb_results(self):
        self._thumb_poll_job = None
        try:
            while True:
                try:
                    key, ppm = self._thumb_results.get_nowait()
                except queue.Empty:
                    break
                photo = None
                if ppm:
                    try:
                        photo = tk.PhotoImage(data=ppm)   # PPM 无压缩，解析极快
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._poll_thumb_results.photo", e)
                        photo = None
                if photo is not None:
                    self._cache_put(self._thumb_cache, key, photo)
                for cb in self._thumb_inflight.pop(key, []) or []:
                    try:
                        cb(photo)
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._poll_thumb_results.cb", e)
        finally:
            try:
                more = bool(self._thumb_inflight)
                if not more:
                    more = not self._thumb_results.empty()
                if more:
                    self._schedule_thumb_poll()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._poll_thumb_results", e)

    def _thumb_async(self, path: Path, cb):
        """异步取缩略图 PhotoImage：命中缓存立刻回调，否则后台生成后主线程回调。"""
        try:
            key = f"{path}|{path.stat().st_mtime_ns}"
        except Exception:
            cb(None)
            return
        cached = self._thumb_cache.get(key)
        if cached is not None:
            cb(cached)
            return
        waiters = self._thumb_inflight.get(key)
        if waiters is not None:
            waiters.append(cb)
            return
        self._thumb_inflight[key] = [cb]
        self._ensure_thumb_worker()
        bg = rich_render.hex_rgb(globals().get("CHAT_BG", "#FFFFFF"))
        try:
            self._thumb_jobs.put((key, str(path), bg))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._thumb_async.put", e)
            self._thumb_inflight.pop(key, None)
            cb(None)
            return
        self._schedule_thumb_poll()

    def _thumb_ready(self, tag: str, p: Path, photo):
        """缩略图就绪：把占位文字就地换成图片；失败给可读提示。"""
        try:
            ranges = self.chat.tag_ranges(tag)
        except Exception:
            return
        if not ranges:
            return
        prev = "disabled"
        try:
            prev = self.chat.cget("state")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._thumb_ready.state", e)
        try:
            at = ranges[0]
            self.chat.configure(state="normal")
            self.chat.delete(ranges[0], ranges[-1])
            if photo is None:
                self.chat.insert(at, t("media.preview_fail", name=p.name), ("system",))
            else:
                self.chat.image_create(at, image=photo, padx=14, pady=4)
                self.chat.tag_add(tag, at, f"{at}+1c")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._thumb_ready", e)
        finally:
            try:
                self.chat.configure(state=prev)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._thumb_ready.state", e)

    def _load_thumb(self, tag: str, p: Path):
        """占位文字（tag）留在原位，后台生成缩略图后替换成图片。"""
        gen = getattr(self, "_thumb_gen", 0)
        def _cb(photo, tg=tag, path=p, g=gen):
            if g != getattr(self, "_thumb_gen", 0):
                return          # 对话区已重建，占位符属于旧消息
            self._thumb_ready(tg, path, photo)
        self._thumb_async(p, _cb)

    # ---------------- 右侧消息导航 ----------------
    def _nav_register(self, text: str):
        """登记一条用户指令的位置（Tk mark 会随文本增删自动跟随）。"""
        if not hasattr(self, "_nav_items"):
            return
        mark = f"usermsg_{len(self._nav_items)}"
        try:
            self.chat.mark_set(mark, "end-1c")
            self.chat.mark_gravity(mark, "left")
        except tk.TclError:
            return
        summary = _nav_summary_text(str(text))
        self._nav_items.append((mark, summary))

    def _nav_reset(self):
        """切换/清空会话时重置导航。"""
        if not hasattr(self, "_nav_items"):
            return
        for mark, _ in self._nav_items:
            try:
                self.chat.mark_unset(mark)
            except tk.TclError:
                pass
        self._nav_items = []
        self._nav_close_popup()

    def _nav_close_popup(self):
        if self._nav_popup is not None:
            try:
                self._nav_popup.destroy()
            except tk.TclError:
                pass
            self._nav_popup = None
        if self._nav_hide_job:
            try:
                self.root.after_cancel(self._nav_hide_job)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._nav_close_popup", e)
            self._nav_hide_job = None

    def _nav_cancel_hide(self, event=None):
        if self._nav_hide_job:
            try:
                self.root.after_cancel(self._nav_hide_job)
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._nav_cancel_hide", e)
            self._nav_hide_job = None

    def _nav_schedule_hide(self, event=None):
        self._nav_cancel_hide()
        # 短延迟：够鼠标从滚动条移进浮层（Enter 取消关闭），
        # 又不会让浮层在鼠标移到对话区后长时间残留导致误触
        self._nav_hide_job = self.root.after(120, self._nav_close_popup)

    def _nav_show_popup(self, event=None):
        """滑过滚动条：在右侧弹出圆角浮层，列出历史指令。"""
        if getattr(self, "_nav_popup", None) is not None:
            self._nav_cancel_hide()
            return
        items = getattr(self, "_nav_items", [])
        if not items:
            return
        self._nav_offset = 0
        row_h, foot = 26, 34
        visible = min(len(items), 12)
        # 卡片宽度按最长指令自适应，文字左对齐 → 消除右对齐造成的大片空白
        fnt = tkfont.Font(family=UI_FONT, size=11)
        max_w = max((fnt.measure(s) for _, s in items[:visible]), default=80)
        bw = min(max(max_w + 40, 120), 260)
        bh = foot + visible * row_h + 10
        self._nav_bw, self._nav_bh = bw, bh
        popup = tk.Toplevel(self.root)
        popup.overrideredirect(True)
        popup.configure(bg=NAVY_DEEP)
        # 先定尺寸再放内容，避免 Canvas 拿到 1x1 导致条目不绘制
        popup.geometry(f"{bw}x{bh}")
        rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
        try:
            sx = self.chat.vbar.winfo_rootx()
        except Exception:
            sx = rx + self.root.winfo_width() - 20
        x = sx - bw + 6
        y_root = getattr(event, "y_root", ry + self.root.winfo_height() / 2) if event else \
                 ry + self.root.winfo_height() / 2
        y = y_root - bh / 2
        x = max(rx + 4, min(x, rx + self.root.winfo_width() - bw - 4))
        y = max(ry + 4, min(y, ry + self.root.winfo_height() - bh - 4))
        popup.geometry(f"{bw}x{bh}+{int(x)}+{int(y)}")
        self._nav_popup = popup
        card = tk.Canvas(popup, bg=NAVY_DEEP, highlightthickness=0, bd=0)
        card.place(x=0, y=0, width=bw, height=bh)
        self._nav_card = card
        self._nav_draw_card(card, items)
        card.bind("<Button-1>", self._nav_pick)
        card.bind("<Motion>", self._nav_motion)
        card.bind("<MouseWheel>", self._nav_wheel)
        for w in (popup, card):
            w.bind("<Enter>", self._nav_cancel_hide)
            w.bind("<Leave>", self._nav_schedule_hide)
        popup.lift()
        # 不用 grab_set：它会残留导致整个界面点不动。
        # 点击穿透已由链接的像素级 bbox 判断(_link_click)解决。

    def _nav_draw_card(self, card: tk.Canvas, items: list):
        """自绘圆角卡片：指令左对齐、整行命中、分隔线贯通，底部标题栏。"""
        w = getattr(self, "_nav_bw", 200)
        h = getattr(self, "_nav_bh", 100)
        card.delete("all")
        card.create_polygon(_round_points(2, 2, w - 2, h - 2, 12), smooth=True,
                            fill=NAVY_LIGHT, outline=NAVY_LIGHT)
        row_h, foot = 26, 34
        visible = max(1, (h - foot - 10) // row_h)
        off = getattr(self, "_nav_offset", 0)
        off = min(max(off, 0), max(0, len(items) - visible))
        self._nav_offset = off
        self._nav_visible = visible
        # 指令左对齐，整行打 tag 命中（左对齐后整行视觉上就是一条指令，无空白区）
        for row in range(visible):
            idx = off + row
            if idx >= len(items):
                break
            y = 4 + row * row_h
            card.create_text(14, y + row_h / 2, text=items[idx][1],
                             fill=SIDE_TEXT if 'SIDE_TEXT' in globals() else TEXT,
                             font=(UI_FONT, 11), anchor="w",
                             tags=(f"navrow_{row}",))
            if row < visible - 1 and idx + 1 < len(items):
                card.create_line(12, y + row_h - 1, w - 12, y + row_h - 1, fill=MUTED)
        # 底部标题栏
        card.create_line(12, h - foot, w - 12, h - foot, fill=MUTED)
        card.create_text(w - 12, h - foot / 2, text=t("nav.title"),
                         fill=MUTED, font=(UI_FONT, 9), anchor="e")
        try:
            top, bottom = self.chat.yview()
            frac = (top + bottom) / 2
        except Exception:
            frac = 1.0
        card.create_line(12, h - foot / 2, 12 + max(12, int(frac * (w - 80))),
                         h - foot / 2, fill=CYAN, width=2)

    def _nav_wheel(self, event):
        items = getattr(self, "_nav_items", [])
        visible = getattr(self, "_nav_visible", 1)
        step = -1 if event.delta > 0 else 1
        self._nav_offset = min(max(self._nav_offset + step, 0),
                               max(0, len(items) - visible))
        if self._nav_popup is not None:
            self._nav_draw_card(self._nav_card, items)
        return "break"

    def _nav_hit_test(self, x, y, card=None) -> int:
        """返回光标下文字条目的行号（相对可见页），未命中返回 -1。
        用 Canvas.find_overlapping 检测真实文字 item，不再靠坐标硬算。"""
        card = card or getattr(self, "_nav_card", None)
        if card is None:
            return -1
        hits = card.find_overlapping(x - 1, y - 1, x + 1, y + 1)
        for item in reversed(hits):          # 后画的（文字）优先
            for tag in card.gettags(item):
                if tag.startswith("navrow_"):
                    try:
                        return int(tag.split("_", 1)[1])
                    except ValueError:
                        pass
        return -1

    def _nav_motion(self, event):
        """鼠标在条目上显示手型，空白处保持箭头。"""
        card = event.widget
        card.configure(cursor="hand2" if self._nav_hit_test(event.x, event.y, card) >= 0
                       else "arrow")

    def _nav_pick(self, event):
        row = self._nav_hit_test(event.x, event.y, event.widget)
        if row < 0:
            # 点在标题栏/空白：不跳转，但关闭浮层（grab 状态需释放）
            self._nav_close_popup()
            return
        items = getattr(self, "_nav_items", [])
        idx = self._nav_offset + row
        if 0 <= idx < len(items):
            self._nav_goto(items[idx][0])
        self._nav_close_popup()

    def _nav_goto(self, mark: str):
        """滚动到该指令：先定位到略靠上，再确保可见。"""
        try:
            pos = float(self.chat.index(mark))
            total = max(float(self.chat.index("end-1c")), 1)
            self.chat.yview_moveto(max(0.0, pos / total - 0.08))
            self.chat.see(mark)
        except (tk.TclError, ValueError):
            pass

    def _expand_lazy_image(self, tag: str, p: Path):
        """点击历史占位胶囊：就地换成缩略图（后台解码，完成后再替换）。"""
        ranges = self.chat.tag_ranges(tag)
        if not ranges:
            return
        # 展开后点击行为改为打开原图（覆盖占位胶囊的「展开」绑定）
        self.chat.tag_bind(tag, "<Button-1>",
                           lambda e, path=p: _open_path(path))
        self._load_thumb(tag, p)

    def _render_image_previews(self, text: str, lazy: bool = False):
        """在对话里内联显示媒体；历史里先放占位符，点击才解码缩略图。"""
        for p in file_bridge.find_media_paths(self.ws, text):
            self._media_ph_seq = getattr(self, "_media_ph_seq", 0) + 1
            tag = f"img_{self._media_ph_seq}"
            ext = p.suffix.lower()
            is_image = ext in file_bridge.IMAGE_EXT
            is_audio = ext in file_bridge.AUDIO_EXT
            chip_key = ("audio.chip" if is_audio else
                        "video.chip" if ext in file_bridge.VIDEO_EXT else
                        "media.image_chip")
            self.chat.insert("end", "\n", "system")
            if lazy:
                label = t(chip_key, name=p.name)
                self.chat.insert("end", "  " + label + "  ", tag)
                self.chat.insert("end", "\n")
                self.chat.tag_configure(tag, foreground=CHIP_FG,
                                        background=CHIP_BG,
                                        font=(UI_FONT, 10, "bold"))
                if is_image:
                    self.chat.tag_bind(tag, "<Button-1>",
                                       lambda e, tg=tag, path=p:
                                       self._expand_lazy_image(tg, path))
                else:
                    # 视频/音频用系统播放器打开
                    self.chat.tag_bind(tag, "<Button-1>",
                                       lambda e, path=p: _open_path(path))
                self.chat.tag_bind(tag, "<Button-3>",
                                   lambda e, path=p: self._save_media(path))
                continue
            if not is_image:
                # 视频/音频无法用 PIL 抽帧，显示可点击的文件标签
                self.chat.insert("end", "  " + t(chip_key, name=p.name) + "  ", tag)
                self.chat.tag_configure(tag, foreground=CHIP_FG,
                                        background=CHIP_BG,
                                        font=(UI_FONT, 10, "bold"))
                self.chat.tag_add(tag, "end-2c", "end-1c")
                self.chat.tag_bind(tag, "<Button-1>",
                                   lambda e, path=p: _open_path(path))
                self.chat.tag_bind(tag, "<Button-3>",
                                   lambda e, path=p: self._save_media(path))
                continue
            # 图片：先用占位标签，后台解码成缩略图后再替换（不阻塞主线程）
            label = t(chip_key, name=p.name)
            self.chat.insert("end", "  " + label + "  ", tag)
            self.chat.tag_configure(tag, foreground=CHIP_FG,
                                    background=CHIP_BG,
                                    font=(UI_FONT, 10, "bold"))
            self.chat.tag_bind(tag, "<Button-1>",
                               lambda e, path=p: _open_path(path))
            # 右键直接另存这个媒体到本机，不必去「产物另存为」里翻找
            self.chat.tag_bind(tag, "<Button-3>",
                               lambda e, path=p: self._save_media(path))
            self._load_thumb(tag, p)

    def _append_chat_msg(self, role, text, ts="", lazy_media=False):
        self._ensure_chat_visible()
        # 新的用户/助手正文意味着上一轮的工具组结束；下一批工具重新开组。
        if role in (t("you"), t("agent")):
            self._tool_group = None
        # LLM 常在正文首尾带 \n\n；这些空行会被当成独立空段落渲染，
        # 在角色行与正文之间撑出一大片空白。渲染前统一剥掉首尾空白。
        if role == t("agent"):
            text = strip_timeline_prefix(str(text or ""))
        text = str(text).strip() if text is not None else ""
        # 空正文（例如工具调用前的 AI 中间消息）不渲染角色行，
        # 否则会留下一行"● agent 时间"配一大片空白。
        if not text:
            return
        is_you = role == t("you")
        is_agent = role == t("agent")
        role_key = getattr(self, "_last_role_key", "ai")
        # 判断真实角色：tool 角色的消息折叠显示
        raw_role = {"你": "human", "You": "human", "agent": "ai",
                    "tool": "tool", "system": "system"}.get(role, role)
        is_tool = raw_role == "tool" or role == "tool" or "tool" in str(role).lower()
        meta = "meta_you" if is_you else ("meta_agent" if is_agent else "system")
        self.chat.configure(state="normal")

        if is_tool:
            # 工具调用：一行极淡摘要，绝不铺开原始 JSON，也不额外加空行
            summary = _tool_summary(str(text))
            self.chat.insert("end", "  " + summary + "\n", ("bubble_tool", "md_tool", "msg_gap"))
            self._chat_see_end()
            self.chat.configure(state="disabled")
            return

        # 角色行：小圆点 + 角色名 + 时间；用户靠右、助手靠左。
        # msg_gap 只挂在角色行上提供消息间隔，正文行不受影响（避免逐行撑开）。
        dot = "● "
        label = f"{dot}{role}"
        if ts:
            label += f"  {ts}"
        label_tag = "meta_you" if is_you else "meta_agent"
        bubble = "bubble_you" if is_you else ("bubble_agent" if is_agent else "bubble_sys")
        if is_you:
            # 在插入前登记位置：mark 会随后续文本自动跟随
            self._nav_register(text)
        self.chat.insert("end", label + "\n", (label_tag, bubble, "msg_gap"))
        # 正文：markdown 渲染（纯文本，无背景色块）
        base_font = "you" if is_you else ("agent" if is_agent else "system")
        self._insert_md(str(text), bubble, base_font, lazy_media=lazy_media)
        self.chat.insert("end", "\n", ())
        if is_agent:
            self._append_agent_tail(str(text), lazy=lazy_media)
        else:
            # 复用的媒体预览逻辑（图片缩略图 / 视频标签）
            self._render_image_previews(str(text), lazy=lazy_media)
        self._chat_see_end()
        self.chat.configure(state="disabled")

    def _append_agent_tail(self, text: str, lazy: bool = False):
        """助手消息尾部：朗读链接 + 媒体预览（整条重绘与流式原地定稿共用）。
        调用时 chat 需处于 normal 状态，返回后仍是 normal。"""
        # 每条助手回复后面挂一个「朗读」链接；点击即本地合成并播放
        self._chat_seq = getattr(self, "_chat_seq", 0) + 1
        tag = f"ttslink_{self._chat_seq}"
        self.chat.insert("end", "  " + t("tts.link") + "\n", (tag,))
        self.chat.tag_configure(tag, foreground=CYAN_DARK,
                                font=(UI_FONT, 9, "bold"))
        self.chat.tag_bind(tag, "<Button-1>",
                           lambda e, s=str(text): self._speak_async(s))
        self._render_image_previews(str(text), lazy=lazy)

    # ---------------- 流式增量渲染 ----------------
    @staticmethod
    def _md_block_boundary(raw: str, start: int) -> int:
        """返回 raw[start:] 中「已完结 markdown 块」的结束位置（不含未完结尾块）。

        完结条件：代码块围栏闭合，或（围栏外）遇到空行。未闭合的表格/段落留在
        尾块里保持纯文本，等下一块开始或整条结束时再一次性渲染。
        """
        pos = start
        last = start
        in_code = False
        fence = ""
        while True:
            nl = raw.find("\n", pos)
            if nl < 0:
                break
            s = raw[pos:nl].strip()
            if not in_code:
                if s.startswith("```") or s.startswith("~~~"):
                    in_code = True
                    fence = s[:3]
                elif not s:
                    last = nl + 1
            else:
                if (s.startswith("```") or s.startswith("~~~")) and s[:3] == fence:
                    in_code = False
                    last = nl + 1
            pos = nl + 1
        return last

    def _show_thinking_placeholder(self, sid=None):
        """等待首个正文/工具/答复时，在对话末尾占一行“agent：思考中”。"""
        sid = str(sid or self._viewed_sid())
        if not sid or sid != self._viewed_sid():
            return
        if (getattr(self, "_thinking_sid", None) == sid
                and self.chat.tag_ranges("thinking_ph")):
            return
        self._clear_thinking_placeholder()
        try:
            self._ensure_chat_visible()
            self.chat.configure(state="normal")
            try:
                if self.chat.get("end-2c", "end-1c") != "\n":
                    self.chat.insert("end", "\n")
                self.chat.insert("end", t("chat.thinking") + "\n",
                                 ("thinking_ph", "bubble_sys", "system", "msg_gap"))
                self.chat.tag_configure("thinking_ph", foreground=MUTED,
                                        font=(UI_FONT, 10, "italic"))
            finally:
                self.chat.configure(state="disabled")
            self._thinking_sid = sid
            self._chat_see_end()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._show_thinking_placeholder", e)

    def _clear_thinking_placeholder(self):
        if getattr(self, "_thinking_sid", None) is None:
            return
        self._thinking_sid = None
        try:
            rng = self.chat.tag_ranges("thinking_ph")
            if not rng:
                return
            self.chat.configure(state="normal")
            try:
                self.chat.delete(rng[0], rng[-1])
            finally:
                self.chat.configure(state="disabled")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._clear_thinking_placeholder", e)

    def _format_empty_reason(self, info: dict | None) -> str:
        info = info if isinstance(info, dict) else {}
        finish = str(info.get("finish_reason") or "").strip()
        if finish == "length":
            why = t("chat.no_content.reason_length")
        elif finish:
            why = t("chat.no_content.reason_finish", finish=finish)
        else:
            why = t("chat.no_content.reason_unknown")
        lines = [f"{t('chat.no_content.reason_label')} {why}"]
        if info.get("reasoning"):
            lines.append(t("chat.no_content.reason_reasoning",
                           chars=int(info.get("reasoning_chars") or 0)))
        model = str(info.get("model") or "").strip()
        if model:
            lines.append(t("chat.no_content.reason_model", model=model))
        return "\n".join(lines)

    def _show_empty_answer_block(self, sid, info: dict | None = None):
        """模型未返回正文：保留已有流式内容，给出默认折叠原因与重试按钮。"""
        sid = str(sid or self._viewed_sid())
        self._clear_thinking_placeholder()
        # 已流出的正文不静默丢弃：定稿保留，并让 done 清理不再删除它
        states = list(getattr(self, "_stream_states", []) or [])
        last = states[-1] if states else None
        if last is not None and last["raw"].strip():
            self._stream_finish()
            old_tags = list(self._stream_tags)
            self.chat.configure(state="normal")
            try:
                for tag in old_tags:
                    if tag == last["tag"]:
                        continue
                    rng = self.chat.tag_ranges(tag)
                    if rng:
                        self.chat.delete(rng[0], rng[-1])
                self.chat.insert("end", "\n", ())
                self._tool_group = None
                self._append_agent_tail(last["raw"])
                self._chat_see_end()
            except Exception as e:
                error_log.swallow("harness_gui._show_empty_answer_block.keep", e)
            finally:
                self.chat.configure(state="disabled")
            self._stream_tags = []
            self._stream_tag = None
            self._stream_cur = None
            self._stream_states = []
            self._stream_pending = ""
        else:
            self._clear_stream_bubbles()
        if not sid:
            return
        self._empty_retry_seq = getattr(self, "_empty_retry_seq", 0) + 1
        token = self._empty_retry_seq
        self._empty_tokens[sid] = token
        old_key = self._empty_block_keys.pop(sid, None)
        if old_key:
            self._delete_notice_block(old_key)

        def _retry():
            self._retry_empty_turn(sid, token)

        key = self._append_notice_block(
            t("chat.no_content.title"),
            self._format_empty_reason(info),
            action_text=t("chat.retry"),
            action_cb=_retry,
        )
        self._empty_block_keys[sid] = key

    def _clear_retry_notices(self, sid):
        keys = self._retry_notice_keys.pop(str(sid or ""), []) or []
        for key in keys:
            self._delete_notice_block(key)

    def _delete_notice_block(self, key: str):
        info = self._tool_blocks.get(key)
        if not info:
            return
        self.chat.configure(state="normal")
        try:
            for tag in (info.get("action_tag"), info.get("hdr"), info.get("det")):
                if not tag:
                    continue
                rng = self.chat.tag_ranges(tag)
                if rng:
                    self.chat.delete(rng[0], rng[-1])
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._delete_notice_block", e)
        finally:
            self.chat.configure(state="disabled")
        frame = info.get("action_frame")
        if frame is not None:
            try:
                frame.destroy()
            except Exception as e:
                error_log.swallow("harness_gui._delete_notice_block.destroy", e)
        self._tool_blocks.pop(key, None)

    def _retry_empty_turn(self, sid, token):
        sid = str(sid or "")
        if not sid or self._empty_tokens.get(sid) != token:
            return
        if sid != self._viewed_sid():
            return
        if sid in self.running_sids or sid in self._compressing_sids:
            self._toast(t("busy"))
            return
        key = self._empty_block_keys.pop(sid, None)
        self._empty_tokens.pop(sid, None)
        if key:
            self._delete_notice_block(key)
        self._begin_retry(sid)

    def _begin_retry(self, sid):
        sid = str(sid or "")
        if (not sid or sid in self.running_sids
                or not self.agent.sessions.known(sid)):
            return False
        self.running_sids.add(sid)
        self._stopping_sids.discard(sid)
        self._live_buf[sid] = []
        self._live_base.pop(sid, None)
        self._sync_busy_flag()
        if sid == self._viewed_sid():
            self._show_thinking_placeholder(sid)
            self._update_turn_controls()
        self._refresh_sessions()
        threading.Thread(target=self._retry_worker, args=(sid,), daemon=True).start()
        return True

    def _stream_new_bubble(self):
        self._clear_thinking_placeholder()
        self._stream_seq = getattr(self, "_stream_seq", 0) + 1
        n = self._stream_seq
        tag = f"streambub_{n}"
        self._stream_tags.append(tag)
        self._stream_tag = tag
        self._stream_cur = {
            "tag": tag, "raw": "", "done": 0, "finalized": False,
            "tail_tag": f"streamtail_{n}", "seq": n,
        }
        self._stream_states.append(self._stream_cur)
        self.chat.configure(state="normal")
        try:
            self.chat.insert("end", "● " + t("agent") + "\n",
                             (tag, "meta_agent", "bubble_agent", "msg_gap"))
        finally:
            self.chat.configure(state="disabled")

    def _stream_clear_tail(self, st: dict):
        rng = self.chat.tag_ranges(st["tail_tag"])
        if rng:
            self.chat.delete(rng[0], rng[-1])

    def _stream_insert_tail(self, st: dict, tail: str):
        if not tail:
            return
        self.chat.insert("end", tail, (st["tag"], "bubble_agent", "agent",
                                       st["tail_tag"]))

    def _stream_render_md(self, st: dict, seg: str):
        """渲染一个 markdown 块，并把范围挂上气泡 tag（便于整条精确删除）。"""
        if not seg:
            return
        before = self.chat.index("end-1c")
        trail = len(seg) - len(seg.rstrip("\n"))
        self._insert_md(seg, "bubble_agent", "agent")
        after = self.chat.index("end-1c")
        # md_render.parse 会去掉块尾换行；流式分块渲染必须补回原块的尾部换行，
        # 否则相邻已完结块会首尾粘连成一大段（代码块/表格自带行尾换行不重复补）。
        if trail > 0:
            existing = 0
            while existing < trail:
                try:
                    ch = self.chat.get(f"{after}-{existing + 1}c",
                                       f"{after}-{existing}c")
                except Exception:
                    ch = ""
                if ch != "\n":
                    break
                existing += 1
            if existing < trail:
                self.chat.insert("end", "\n" * (trail - existing),
                                 (st["tag"], "bubble_agent", "agent"))
                after = self.chat.index("end-1c")
        if before != after:
            self.chat.tag_add(st["tag"], before, after)

    def _stream_commit_blocks(self, st: dict) -> bool:
        """把已完结的块从纯文本尾块转成正式 markdown（每块只渲染一次）。"""
        b = self._md_block_boundary(st["raw"], st["done"])
        if b <= st["done"]:
            return False
        self.chat.configure(state="normal")
        try:
            self._stream_clear_tail(st)
            self._stream_render_md(st, st["raw"][st["done"]:b])
            st["done"] = b
            self._stream_insert_tail(st, st["raw"][b:])
        finally:
            self.chat.configure(state="disabled")
        return True

    def _stream_finalize_bubble(self, st: dict):
        """把尾块也定稿渲染成 markdown（工具块前 / 答复结束时调用）。"""
        if st.get("finalized"):
            return
        self.chat.configure(state="normal")
        try:
            self._stream_clear_tail(st)
            seg = st["raw"][st["done"]:]
            st["done"] = len(st["raw"])
            self._stream_render_md(st, seg.strip())
            st["finalized"] = True
        finally:
            self.chat.configure(state="disabled")

    def _stream_finish(self):
        """收尾当前流式气泡（保留已渲染内容），下一段文字另起新气泡。"""
        self._flush_stream_pending()
        st = self._stream_cur
        if st is not None:
            self._stream_finalize_bubble(st)
        self._stream_cur = None
        self._stream_tag = None

    def _append_stream_text(self, text: str):
        """流式正文：已完结的块即时定稿为 markdown，未完结尾块保持纯文本。"""
        if not text:
            return
        self._ensure_chat_visible()
        if not self._stream_tag or self._stream_cur is None:
            self._stream_new_bubble()
        st = self._stream_cur
        st["raw"] += text
        committed = self._stream_commit_blocks(st)
        if not committed:
            self.chat.configure(state="normal")
            try:
                self._stream_insert_tail(st, text)
            finally:
                self.chat.configure(state="disabled")
        self._chat_see_end()

    def _flush_stream_pending(self):
        pending = strip_timeline_prefix(self._stream_pending)
        self._stream_pending = ""
        st = self._stream_cur
        if st is None or not st["raw"]:
            pending = pending.lstrip()
        if pending and (pending.strip() or st is not None):
            self._append_stream_text(pending)

    def _stream_append(self, text: str):
        """流式正文入口：先扣住可能被拆开的时间线前缀/开头空白。"""
        if not text:
            return
        self._stream_pending += text
        pending = strip_timeline_prefix(self._stream_pending)
        # 可能是被拆开的 "[2026-...]assistant:" 前缀：先扣住，别急着显示。
        if pending.startswith("[") and len(pending) < 36:
            self._stream_pending = pending
            return
        self._stream_pending = ""
        st = self._stream_cur
        if st is None or not st["raw"]:
            pending = pending.lstrip()
        if (pending.strip() or (st is not None and pending)):
            self._append_stream_text(pending)

    def _stream_answer(self, ans: str):
        """收到最终答复：流式气泡与答复一致时原地定稿（不重建），否则回退重绘。"""
        self._clear_thinking_placeholder()
        self._stream_finish()
        if not str(ans or "").strip():
            self._show_empty_answer_block(self._viewed_sid(), {})
            return
        states = list(getattr(self, "_stream_states", []) or [])
        last = states[-1] if states else None
        old_tags = list(self._stream_tags)
        if (last is not None and ans.strip()
                and last["raw"].strip() == ans.strip()):
            # 快速路径：删除本轮工具调用前的临时流式气泡，保留最后一条原地定稿
            self.chat.configure(state="normal")
            try:
                for tag in old_tags:
                    if tag == last["tag"]:
                        continue
                    rng = self.chat.tag_ranges(tag)
                    if rng:
                        self.chat.delete(rng[0], rng[-1])
                self.chat.insert("end", "\n", ())
                self._tool_group = None
                self._append_agent_tail(ans)
                self._chat_see_end()
            finally:
                self.chat.configure(state="disabled")
            self._stream_tags = []
            self._stream_tag = None
            self._stream_cur = None
            self._stream_states = []
            self._stream_pending = ""
            return
        self._clear_stream_bubbles()
        self._append_chat_msg("agent", ans)

    def _ensure_tool_group(self):
        """一轮对话只建一个工具调用组：默认折叠，展开后才是单个工具块。"""
        if self._tool_group is not None:
            return
        self._tool_seq += 1
        n = self._tool_seq
        hdr, det = f"toolgrp_hdr_{n}", f"toolgrp_det_{n}"
        pos = f"toolgrp_pos_{n}"
        self._ensure_chat_visible()
        self._stream_tag = None
        self.chat.configure(state="normal")
        try:
            if self.chat.get("end-2c", "end-1c") != "\n":
                self.chat.insert("end", "\n")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._ensure_tool_group", e)
        self.chat.insert("end", f"{TOOL_ARROW_CLOSED} ⚙ {t('tool.group', n=0)}\n",
                         (hdr, "bubble_tool", "md_tool", "msg_gap"))
        try:
            self.chat.mark_set(pos, "end")
            self.chat.mark_gravity(pos, "right")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._ensure_tool_group", e)
        self.chat.tag_configure(det, elide=True)
        info = {"hdr": hdr, "det": det, "pos": pos, "open": False,
                "count": 0, "last": ""}
        self._tool_group = info
        self.chat.tag_bind(hdr, "<Button-1>",
                           lambda e, g=info: self._toggle_tool_group(g))
        self.chat.tag_bind(hdr, "<Enter>",
                           lambda e: self.chat.configure(cursor="hand2"))
        self.chat.tag_bind(hdr, "<Leave>",
                           lambda e: self.chat.configure(cursor=""))
        self.chat.configure(state="disabled")

    def _refresh_tool_group(self, info=None):
        info = info or self._tool_group
        if not info:
            return
        arrow = TOOL_ARROW_OPEN if info["open"] else TOOL_ARROW_CLOSED
        text = f"{arrow} ⚙ {t('tool.group', n=info['count'])}"
        if info.get("last"):
            text += " · " + t("tool.group.last", name=info["last"])
        text += "\n"
        self.chat.configure(state="normal")
        ranges = self.chat.tag_ranges(info["hdr"])
        if ranges:
            start = ranges[0]
            self.chat.delete(start, ranges[-1])
            self.chat.insert(start, text,
                             (info["hdr"], "bubble_tool", "md_tool", "msg_gap"))
            if not info.get("open"):
                # 收起时子块不存在，插入点紧跟在组标题之后。
                try:
                    self.chat.mark_set(info["pos"], f"{start}+{len(text)}c")
                    self.chat.mark_gravity(info["pos"], "right")
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._refresh_tool_group", e)
        self.chat.configure(state="disabled")

    def _insert_tool_child_header(self, key: str, child: dict, group: dict):
        """把某个子工具标题插入到组标题之后；组收起时完全不创建。"""
        if child.get("hdr_inserted"):
            return
        pos = group.get("pos", "end")
        text = self._tool_header_text(child)
        tags = (child["hdr"], "bubble_tool", "md_tool", "msg_gap",
                group["det"], "tool_child")
        try:
            at = self.chat.index(pos)
        except Exception:
            at = "end"
        self.chat.insert(at, text, tags)
        child["hdr_inserted"] = True
        try:
            self.chat.mark_set(pos, f"{at}+{len(text)}c")
            self.chat.mark_gravity(pos, "right")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._insert_tool_child_header", e)
        self.chat.tag_bind(child["hdr"], "<Button-1>",
                           lambda e, k=key: self._toggle_tool_block(k))
        self.chat.tag_bind(child["hdr"], "<Enter>",
                           lambda e: self.chat.configure(cursor="hand2"))
        self.chat.tag_bind(child["hdr"], "<Leave>",
                           lambda e: self.chat.configure(cursor=""))

    def _materialize_group(self, group):
        ranges = self.chat.tag_ranges(group["hdr"])
        if ranges:
            try:
                self.chat.mark_set(group["pos"], ranges[-1])
                self.chat.mark_gravity(group["pos"], "right")
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._materialize_group", e)
        for ckey, child in list(self._tool_blocks.items()):
            if child.get("group_det") == group["det"]:
                self._insert_tool_child_header(ckey, child, group)

    def _dematerialize_group(self, group):
        for ckey, child in list(self._tool_blocks.items()):
            if child.get("group_det") != group["det"]:
                continue
            child["open"] = False
            self._delete_tool_detail(child)
            ranges = self.chat.tag_ranges(child["hdr"])
            if ranges:
                self.chat.delete(ranges[0], ranges[-1])
            child["hdr_inserted"] = False
        ranges = self.chat.tag_ranges(group["hdr"])
        if ranges:
            try:
                self.chat.mark_set(group["pos"], ranges[-1])
                self.chat.mark_gravity(group["pos"], "right")
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._dematerialize_group", e)

    def _chat_toggle_anchor(self):
        """展开/折叠前记住视口顶部，避免插入/删除详情时整段内容跳走。"""
        try:
            self.chat.mark_set("toggle_anchor", "@0,0")
            self.chat.mark_gravity("toggle_anchor", "left")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._chat_toggle_anchor", e)

    def _chat_toggle_restore(self):
        try:
            self.chat.yview("toggle_anchor")
            self.chat.mark_unset("toggle_anchor")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._chat_toggle_restore", e)
        # 长路径/长 token 可能把 Text 横向滚动；对话是自动换行，xview 应始终归零。
        try:
            self.chat.xview_moveto(0.0)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._chat_toggle_restore", e)

    def _toggle_tool_group(self, info=None):
        info = info or self._tool_group
        if not info:
            return
        self._chat_toggle_anchor()
        info["open"] = not info["open"]
        self.chat.configure(state="normal")
        if info["open"]:
            self._materialize_group(info)
        else:
            # 收起整组：删除所有子标题和展开详情，只保留组标题。
            self._dematerialize_group(info)
        self.chat.tag_configure(info["det"], elide=not info["open"])
        # 整行重写而不是只替换第一个字符，箭头/计数变化不会残留旧宽度。
        self._refresh_tool_group(info)
        self._chat_toggle_restore()
        self.chat.configure(state="disabled")

    def _append_tool_block(self, name: str, args, result: str | None = None,
                           call_id: str = "", live: bool = True) -> str:
        """插入可折叠工具块：标题一行，参数/结果默认折叠。"""
        self._clear_thinking_placeholder()
        key = str(call_id or f"tool_{self._tool_seq}_{name}")
        if key in self._tool_blocks:
            info = self._tool_blocks[key]
            if args:
                info["args"] = args
            if result is not None:
                self._update_tool_block(key, result)
            elif args:
                self.chat.configure(state="normal")
                self._refresh_tool_header(key)
                self.chat.configure(state="disabled")
            return key
        self._stream_finish()
        self._ensure_tool_group()
        group = self._tool_group
        self._tool_seq += 1
        n = self._tool_seq
        hdr, det = f"toolhdr_{n}", f"tooldetail_{n}"
        if result is not None:
            status = _tool_status(result)
        else:
            status = t("tool.waiting") if live else t("tool.not_recorded")
        info = {
            "hdr": hdr, "det": det, "open": False, "live": live,
            "group_det": group["det"] if group else "",
            "name": name, "args": args, "result": result,
            "status": status, "hdr_inserted": False,
        }
        self._tool_blocks[key] = info
        self._ensure_chat_visible()
        self._stream_tag = None
        # 组收起时只保留组标题，子工具标题也延迟到展开时再创建。
        if group and group.get("open"):
            self.chat.configure(state="normal")
            self._insert_tool_child_header(key, info, group)
            self.chat.configure(state="disabled")
        self._chat_see_end()
        if group:
            group["count"] += 1
            group["last"] = name
            self._refresh_tool_group()
        return key

    def _tool_header_text(self, info: dict) -> str:
        arrow = TOOL_ARROW_OPEN if info["open"] else TOOL_ARROW_CLOSED
        if info.get("notice_title"):
            return f"{arrow} {info['notice_title']}\n"
        preview = _tool_call_preview(info.get("args") or {})
        status = info.get("status")
        if status is None:
            if info.get("result") is not None:
                status = _tool_status(info["result"])
            else:
                status = (t("tool.waiting") if info.get("live", True)
                          else t("tool.not_recorded"))
            info["status"] = status
        return f"{arrow} ⚙ {info['name']}({preview}) · {status}\n"

    def _delete_tool_detail(self, info: dict):
        ranges = self.chat.tag_ranges(info["det"])
        if ranges:
            self.chat.delete(ranges[0], ranges[-1])

    def _insert_tool_detail(self, info: dict):
        if self.chat.tag_ranges(info["det"]):
            return
        hdr_ranges = self.chat.tag_ranges(info["hdr"])
        if not hdr_ranges:
            return
        if info.get("notice_title"):
            detail = str(info.get("notice_detail") or "") + "\n"
        else:
            detail = _tool_detail_text(info.get("args") or {},
                                       info.get("result")) + "\n"
        # 双保险：即使某个 Tk 主题/tag 优先级把 lmargin 覆盖，也保留可见缩进。
        detail = "\n".join(("  " + line) if line else line
                           for line in detail.splitlines()) + "\n"
        tags = (info["det"], "bubble_tool", "tool_detail", "tool_detail_indent")
        if info.get("group_det"):
            # group_det 只负责随组收起/展开；不要叠加 tool_child 的 34px 缩进，
            # 否则会覆盖 tool_detail_indent 的缩进（Tk tag 优先级问题）。
            tags += (info["group_det"],)
        self.chat.insert(hdr_ranges[-1], detail, tags)
        try:
            self.chat.tag_raise("tool_detail_indent")
            self.chat.xview_moveto(0.0)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._insert_tool_detail", e)

    def _append_notice_block(self, title: str, detail: str, *,
                             action_text: str = "", action_cb=None) -> str:
        """插入独立可折叠提示块（默认折叠）：标题一行，详情展开后才显示。"""
        self._clear_thinking_placeholder()
        self._stream_finish()
        self._ensure_chat_visible()
        self._stream_tag = None
        self._notice_seq = getattr(self, "_notice_seq", 0) + 1
        n = self._notice_seq
        key = f"notice_{n}"
        hdr, det = f"noticehdr_{n}", f"noticedetail_{n}"
        info = {
            "hdr": hdr, "det": det, "open": False, "live": False,
            "group_det": "", "name": "notice", "args": {}, "result": None,
            "status": "", "hdr_inserted": True,
            "notice_title": str(title or ""), "notice_detail": str(detail or ""),
        }
        self._tool_blocks[key] = info
        self.chat.configure(state="normal")
        try:
            if self.chat.get("end-2c", "end-1c") != "\n":
                self.chat.insert("end", "\n")
            self.chat.insert("end", self._tool_header_text(info),
                             (hdr, "bubble_tool", "md_tool", "msg_gap"))
            self.chat.tag_bind(hdr, "<Button-1>",
                               lambda e, k=key: self._toggle_tool_block(k))
            self.chat.tag_bind(hdr, "<Enter>",
                               lambda e: self.chat.configure(cursor="hand2"))
            self.chat.tag_bind(hdr, "<Leave>",
                               lambda e: self.chat.configure(cursor=""))
            if action_cb is not None and action_text:
                action_tag = f"noticeact_{n}"
                frame = tk.Frame(self.chat, bg=CHAT_BG)
                btn = RoundWidget(
                    frame, action_text, fill=CYAN, fg=NAVY_DEEP,
                    active_fill=CYAN_DARK, active_fg="#FFFFFF",
                    parent_bg=CHAT_BG, radius=10, padx=12, pady=4,
                    font=(UI_FONT, 9, "bold"), command=action_cb)
                btn.pack(side="left")
                start = self.chat.index("end-1c")
                self.chat.window_create("end", window=frame, padx=16, pady=2)
                self.chat.insert("end", "\n", (action_tag,))
                end = self.chat.index("end-1c")
                self.chat.tag_add(action_tag, start, end)
                info["action_tag"] = action_tag
                info["action_frame"] = frame
                info["action_btn"] = btn
                self._chat_tables.append(frame)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._append_notice_block", e)
        self.chat.configure(state="disabled")
        self._chat_see_end()
        return key

    def _update_tool_block(self, key: str, result: str):
        info = self._tool_blocks.get(key)
        if not info:
            return
        info["result"] = result
        info["status"] = _tool_status(result)
        self.chat.configure(state="normal")
        self._refresh_tool_header(key)
        # 只有详情已经展开时才重绘；折叠状态不插入任何内容。
        if self.chat.tag_ranges(info["det"]):
            self._delete_tool_detail(info)
            self._insert_tool_detail(info)
        self._chat_see_end()
        self.chat.configure(state="disabled")

    def _refresh_tool_header(self, key: str):
        info = self._tool_blocks.get(key)
        if not info or not info.get("hdr_inserted", True):
            return
        self.chat.configure(state="normal")
        hdr_ranges = self.chat.tag_ranges(info["hdr"])
        if hdr_ranges:
            start = hdr_ranges[0]
            self.chat.delete(start, hdr_ranges[-1])
            tags = (info["hdr"], "bubble_tool", "md_tool", "msg_gap")
            if info.get("group_det"):
                tags += (info["group_det"], "tool_child")
            self.chat.insert(start, self._tool_header_text(info), tags)

    def _toggle_tool_block(self, key: str):
        info = self._tool_blocks.get(key)
        if not info:
            return
        self._chat_toggle_anchor()
        info["open"] = not info["open"]
        self.chat.configure(state="normal")
        if info["open"]:
            self._insert_tool_detail(info)
        else:
            self._delete_tool_detail(info)
        # 整行重写，避免 ▸/▾ 字宽差异让标题后面的文字左右微移。
        self._refresh_tool_header(key)
        self._chat_toggle_restore()
        self.chat.configure(state="disabled")

    def _clear_stream_bubbles(self):
        """删除流式临时气泡；工具块保留。"""
        self._clear_thinking_placeholder()
        if not self._stream_tags:
            self._stream_tag = None
            self._stream_cur = None
            self._stream_states = []
            return
        self.chat.configure(state="normal")
        for tag in list(self._stream_tags):
            try:
                ranges = self.chat.tag_ranges(tag)
                if ranges:
                    self.chat.delete(ranges[0], ranges[-1])
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._clear_stream_bubbles", e)
        self._stream_tags = []
        self._stream_tag = None
        self._stream_pending = ""
        self._stream_cur = None
        self._stream_states = []
        self.chat.configure(state="disabled")

    # ---------------- 文件桥 ----------------
    def _upload_files(self):
        if self._ui_no_session:
            self._toast(t("toast.pick_session"))
            return
        paths = filedialog.askopenfilenames(title=t("dlg.upload"),
                                            parent=self.root)
        if not paths:
            return
        self._upload_paths(list(paths))

    def _on_drop_enter(self, event):
        """拖文件进入对话区：整个对话卡片描青边，提示可释放。"""
        try:
            self._drop_card = event.widget
            event.widget.configure(highlightbackground=CYAN,
                                   highlightcolor=CYAN, highlightthickness=2)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_drop_enter", e)

    def _on_drop_leave(self, event):
        """拖文件离开对话区：恢复边框。"""
        try:
            event.widget.configure(highlightthickness=0)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_drop_leave", e)

    def _on_files_drop(self, event):
        """拖文件到对话区：解析拖放事件里的文件路径并上传。"""
        try:
            event.widget.configure(highlightthickness=0)   # 恢复边框
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_files_drop", e)
        try:
            # tkdnd 的 data 用空格分隔、带花括号包裹含空格的路径
            import re
            raw = event.data if hasattr(event, "data") else str(event)
            # tkdnd 用 {path with spaces} 包裹含空格路径，
            # 先提取 {..} 内的路径，再提取剩余的裸路径
            tokens = re.findall(r'\{([^}]*)\}|(\S+)', raw)
            candidates = [a or b for a, b in tokens]
            paths = [p for p in candidates if Path(p).is_file()]
        except Exception:
            paths = []
        if not paths:
            self._toast(t("toast.no_files"), error=True)
            return "break"
        self._upload_paths(paths)
        return "break"

    def _upload_paths(self, paths):
        """把给定本地文件路径上传并插入输入框引用（按钮/拖放共用）。
        默认落到当前会话的专属 uploads 目录（约定式，不隔离）。"""
        if self._ui_no_session:
            self._toast(t("toast.pick_session"))
            return
        try:
            import session_files
            subdir = session_files.uploads_rel(self.agent.active_session_id())
            items = file_bridge.upload_files(self.ws, list(paths),
                                             audit=self.agent.audit, subdir=subdir)
        except Exception as e:
            error_log.report_error(
                "files", "upload", e, level="error",
                session_id=(self.agent.active_session_id() or ""),
                user_visible=True)
            self._toast(t("toast.upload_fail", e=f"{type(e).__name__}: {str(e)[:120]}"), error=True)
            return
        if not items:
            self._toast(t("toast.no_files"), error=True)
            return
        # Markdown 链接格式：显示文件名，点击打开本地文件（渲染见 _insert_md）
        refs = " ".join(
            f"[{Path(i['path']).name}]({i['path']})" for i in items)
        cur = self.entry.get("1.0", "end").strip()
        if cur and cur != t("entry.placeholder"):
            self.entry.delete("1.0", "end")
            self.entry.insert("1.0", cur + " " + refs)   # 同一行，不强制换行
        else:
            self.entry.delete("1.0", "end")
            self.entry.insert("1.0", t("toast.files_insert") + " " + refs)
        self.entry.configure(fg=TEXT)
        self._entry_render_links()   # 立即渲染链接，输入框里不裸露 markdown
        # 文件引用已插入输入框，发送时作为用户消息显示一次即可；
        # 若在这里再插入一条，路径会在对话里出现两次。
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

    def _approval_label(self, code: str) -> str:
        code = code if code in config_store.APPROVAL_MODES else "manual"
        return t(f"approval.{code}")

    def _set_approval_mode(self, mode: str):
        """切换审批模式并立即写入 .env；不改变沙箱/关键词等其它安全措施。"""
        mode = str(mode or "").strip().lower()
        if mode not in config_store.APPROVAL_MODES:
            mode = "manual"
        old = ""
        try:
            old = str(self.approval_mode_var.get() or "")
        except Exception as e:
            error_log.swallow("harness_gui._set_approval_mode.old", e)
        try:
            vals = config_store.read_values(self.env_path)
            vals["HARNESS_APPROVAL_MODE"] = mode
            config_store.save_values(vals, self.env_path)
        except Exception as e:
            error_log.swallow("harness_gui._set_approval_mode.save", e)
            self._toast(t("approval.fail", e=f"{type(e).__name__}: {str(e)[:120]}"),
                        error=True)
            return
        try:
            self.approval_mode_var.set(mode)
            self.approval_btn.set_text(f"{self._approval_label(mode)}  ▾")
            self.root.focus_set()
        except Exception as e:
            error_log.swallow("harness_gui._set_approval_mode.ui", e)
        try:
            sid = ""
            try:
                sid = str(self.agent._current_session_id() or "")
            except Exception:
                sid = str(self.agent.sessions.active_id() or "")
            self.agent.audit.log("approval.mode", session_id=sid, actor="user",
                                 data={"from": old, "to": mode})
        except Exception as e:
            error_log.swallow("harness_gui._set_approval_mode.audit", e)
        self._toast(t("approval.saved", mode=self._approval_label(mode)))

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
            # 未选中字色用 TEXT：深色主题下 NAVY 近黑配深灰底看不清
            btn.set_colors(fill=CYAN if on else TOGGLE_OFF,
                           fg=NAVY_DEEP if on else TEXT)
        if render:
            self._render_audit()

    def _render_audit_events(self, events: list[dict]):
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

    def _apply_audit_verify(self, v: dict):
        ok = v.get("ok")
        err = str(v.get("error") or "")
        lb = v.get("legacy_backfill_now") if isinstance(v.get("legacy_backfill_now"), dict) else {}
        if not lb and int(v.get("hmac_backfilled", 0) or 0) > 0:
            lb = v.get("legacy_backfilled") if isinstance(v.get("legacy_backfilled"), dict) else {}
        try:
            lb_count = int(v.get("hmac_backfilled", 0) or lb.get("count", 0) or 0)
            lb_first = int(lb.get("seq_first", 0) or 0)
            lb_last = int(lb.get("seq_last", 0) or 0)
        except Exception:
            lb_count, lb_first, lb_last = 0, 0, 0
        # 历史锚点标记（legacy_backfilled）会永久存在；只有本次进程真的补签过
        # （hmac_backfilled > 0）才提示一次。
        backfilled_now = int(v.get("hmac_backfilled", 0) or 0) > 0
        accepted = v.get("accepted_issue") if isinstance(v.get("accepted_issue"), dict) else {}
        if ok:
            # 历史补签只保留在锚点/审计事件里，首次补签时已提示过；
            # 校验通过后恢复正常绿色徽标，不再永久标黄或展示“含补签”。
            if accepted:
                try:
                    acc_seq = int(accepted.get("seq", 0) or 0)
                except Exception:
                    acc_seq = 0
                self.chain_lbl.set_text(t("chain.ok_accepted",
                                          n=v.get("count", 0), seq=acc_seq))
            else:
                self.chain_lbl.set_text(t("chain.ok", n=v.get("count", 0)))
        else:
            self.chain_lbl.set_text(t("chain.fail_detail", e=err[:60])
                                    if err else t("chain.fail"))
        warn_chain = not ok
        self.chain_lbl.set_colors(fill=WARN_BG if warn_chain else OK_BG,
                                  fg=WARN_FG if warn_chain else CYAN_DARK)
        try:
            btn = getattr(self, "chain_accept_btn", None)
            if btn is not None:
                can_accept = False
                if warn_chain:
                    try:
                        pv = self.agent.audit_accept_preview()
                        can_accept = bool(isinstance(pv, dict) and pv.get("ok"))
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._apply_audit_verify.accept_preview", e)
                if can_accept:
                    if not btn.winfo_manager():
                        btn.pack(side="left", padx=(6, 0))
                elif btn.winfo_manager():
                    btn.pack_forget()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._apply_audit_verify.accept_btn", e)
        if ok and backfilled_now and lb_count > 0 and not getattr(self, "_audit_backfill_notified", False):
            self._audit_backfill_notified = True
            try:
                self._security_warning(t("chain.backfill_notice", m=lb_count,
                                         first=lb_first, last=lb_last))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._apply_audit_verify", e)
        if ok:
            self._audit_warn_sig = None
        elif getattr(self, "_audit_warn_sig", None) != err[:200]:
            self._audit_warn_sig = err[:200]
            try:
                self._security_warning(t("chain.startup_fail", e=err[:200]))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._apply_audit_verify", e)

    def _audit_verify_signature(self):
        """审计校验结果的缓存键：只看校验依赖的文件状态与内存降级状态。"""
        try:
            import audit_integrity
            import lh_db
            dbfile = lh_db.db_path(self.ws)
            paths = [self.ws / "audit" / "events.jsonl", dbfile,
                     Path(str(dbfile) + "-wal"),
                     audit_integrity.anchor_path(self.ws),
                     audit_integrity.key_file_path(self.ws)]
            parts = []
            for p in paths:
                try:
                    st = Path(p).stat()
                    parts.append((str(p), int(st.st_size), int(st.st_mtime_ns),
                                  int(st.st_ino)))
                except Exception:
                    parts.append((str(p), None))
            try:
                st_obj = self.agent.audit.integrity_status() or {}
                status = (bool(st_obj.get("degraded")),
                          str(st_obj.get("reason") or ""),
                          int(st_obj.get("hmac_backfilled", 0) or 0),
                          json.dumps(st_obj.get("legacy_backfill") or {},
                                     sort_keys=True))
            except Exception:
                status = None
            return (tuple(parts), status)
        except Exception:
            return None

    def _render_audit(self):
        # 让仍在后台跑的异步校验结果失效，避免旧结果覆盖本次同步校验。
        self._audit_verify_gen = getattr(self, "_audit_verify_gen", 0) + 1
        self._audit_verify_cache = None
        self._audit_verify_pending = None
        self._render_audit_events(self.agent.audit_events(300))
        self._apply_audit_verify(self.agent.verify_audit())

    def _render_audit_async(self, force: bool = False):
        """立即渲染最近日志；完整链校验在后台线程完成后经队列更新徽标。

        force=True 供手动刷新使用，跳过文件状态缓存做一次完整校验。
        """
        try:
            events = self.agent.audit_events(300)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._render_audit_async.events", e)
            events = []
        self._render_audit_events(events)
        sig = self._audit_verify_signature()
        cache = getattr(self, "_audit_verify_cache", None)
        if not force and sig is not None and isinstance(cache, tuple) and len(cache) == 2 \
                and cache[0] == sig and isinstance(cache[1], dict):
            # 文件与降级状态都没变：直接复用上次完整链校验结果，避免反复扫大日志。
            self._apply_audit_verify(cache[1])
            return
        q = getattr(self, "q", None)
        if q is None:
            # 主窗口初始化尚未绑定队列：退回同步校验，保证链状态不长期空白。
            try:
                v = self.agent.verify_audit()
                self._apply_audit_verify(v)
                if sig is not None:
                    self._audit_verify_cache = (sig, v if isinstance(v, dict) else {})
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._render_audit_async.sync", e)
            return
        gen = getattr(self, "_audit_verify_gen", 0) + 1
        self._audit_verify_gen = gen
        self._audit_verify_pending = (gen, sig)

        def _bg():
            try:
                v = self.agent.verify_audit()
                if not isinstance(v, dict):
                    v = {}
            except Exception as e:
                v = {"ok": False,
                     "error": f"{type(e).__name__}: {str(e)[:160]}"}
            try:
                q.put(("audit_verified", (gen, v)))
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._render_audit_async.q", e)

        threading.Thread(target=_bg, daemon=True, name="lh-audit-verify").start()

    def _confirm_accept_audit(self):
        """日志页“标为正常”：只确认当前历史异常，不跳过后续新记录校验。"""
        try:
            v = self.agent.verify_audit()
        except Exception as e:
            self._toast(t("chain.accept_fail",
                          e=f"{type(e).__name__}: {str(e)[:120]}"), error=True)
            return
        if v.get("ok"):
            self._render_audit()
            return
        err = str(v.get("error") or "")
        try:
            pv = self.agent.audit_accept_preview()
        except Exception as e:
            pv = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
        if not pv.get("ok"):
            self._render_audit()
            self._toast(t("chain.accept_fail",
                          e=str(pv.get("error") or "cannot establish trusted baseline")[:160]),
                        error=True)
            return
        base = dict(pv.get("baseline") or {})
        seq = int(base.get("seq", 0) or 0)
        n = int(base.get("count", 0) or 0)
        msg = t("chain.accept_confirm", e=err[:240], seq=seq, n=n)
        self._enqueue_confirm({
            "type": "local", "message": msg,
            "action": lambda exp=base: self._do_accept_audit(exp),
            "danger": True, "yes_text": t("chain.accept_yes")})

    def _do_accept_audit(self, expected=None):
        try:
            import audit_log
            if not isinstance(expected, dict):
                raise ValueError("missing expected baseline")
            token = audit_log.mint_accept_token(self.ws, expected)
            res = self.agent.accept_audit_issue(expected=expected, confirmation=token)
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
        if res.get("ok"):
            item = res.get("accepted_issue") if isinstance(res.get("accepted_issue"), dict) else {}
            self._render_audit()
            self._toast(t("chain.accepted_toast", seq=item.get("seq", 0)))
        else:
            self._render_audit()
            self._toast(t("chain.accept_fail", e=str(res.get("error") or "")[:160]),
                        error=True)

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
    def _tv_iid_at(self, y) -> str:
        """返回 y 坐标落在的 Treeview 行 iid；点空白返回空串。"""
        return self.session_list.identify_row(y) or ""

    def _on_tv_click(self, event):
        """单击 Treeview 会话：只在真正点到行时切换。
        之后校正选中态：Treeview 原生点击会选中被点行，但会话可能因
        busy/同一会话等原因没切换，选中态必须跟真实激活会话一致。"""
        iid = self._tv_iid_at(event.y)
        sids = getattr(self, "session_sids", [])
        if iid and iid in sids:
            self._on_session_click(sids.index(iid))
        self.root.after_idle(self._sync_session_selection)

    def _sync_session_selection(self):
        """让 Treeview 选中态与实际查看的会话一致（搜索过滤后可能无匹配）。"""
        try:
            tv = self.session_list
            viewed = self._view_sid_current()
            tv.selection_remove(tv.get_children())
            if viewed in tv.get_children():
                tv.selection_set(viewed)
                tv.see(viewed)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._sync_session_selection", e)

    def _on_tv_dblclick(self, event):
        """双击 Treeview 会话：改名（运行中也可改名，不影响回合）。"""
        iid = self._tv_iid_at(event.y)
        sids = getattr(self, "session_sids", [])
        if iid and iid in sids:
            self._session_rename(sids.index(iid))

    def _on_session_click(self, idx: int):
        """切换当前查看会话：多会话并发下随时可切（运行中的会话照常在后台跑）。"""
        if self._setting_sessions:
            return
        sid = self.session_sids[idx] if idx < len(self.session_sids) else None
        if not sid:
            return
        active = self.agent.active_session_id()
        self._view_sid = None
        if not self._ui_no_session and sid == active:
            self._unread_sids.discard(sid)
            self._update_turn_controls()
            self._refresh_sessions()
            self._show_next_confirm()
            self.root.after_idle(self._sync_session_selection)
            return
        self.agent.switch_session(sid)
        self._unread_sids.discard(sid)
        self._ui_no_session = False
        self._set_session_controls(True)
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._update_ctx_status()
        self._update_turn_controls()
        self._show_next_confirm()
        self.root.after_idle(self._sync_session_selection)

    def _session_rename(self, idx: int):
        """双击某会话改名：先切到它，再进入改名输入框。"""
        self._on_session_click(idx)
        self._start_rename()

    def _save_chat_selection(self):
        """记住对话区当前选中范围，供改名等操作结束后恢复。"""
        try:
            first = self.chat.index("sel.first")
            last = self.chat.index("sel.last")
            self._saved_sel = (first, last)
        except Exception:
            self._saved_sel = None

    def _restore_chat_selection(self):
        """恢复对话区选中（前提是 widget 未被重建）。"""
        sel = getattr(self, "_saved_sel", None)
        if not sel:
            return
        try:
            self.chat.focus_set()
            self.chat.tag_add("sel", sel[0], sel[1])
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._restore_chat_selection", e)

    def _start_rename(self):
        """用 Tk 原生模态对话框改名：确定/取消/关闭按钮都是系统级处理，可靠。"""
        if self._ui_no_session:
            self._toast(t("toast.pick_session"))
            return
        if self._view_running():
            self._toast(t("busy"), error=True)
            return
        sid = self.agent.active_session_id()
        if not sid:
            return
        meta = next((m for m in self.agent.list_sessions() if m["id"] == sid), None)
        old = meta.get("title", t("session.default")) if meta else t("session.default")
        title = simpledialog.askstring(
            t("rename"), f"{t('rename')}：", initialvalue=old, parent=self.root)
        # 返回 None = 用户取消/关闭对话框
        if title is None:
            return
        title = title.strip()
        if not title or title == old:
            return
        if self.agent.rename_session(title):
            self._refresh_sessions()
            self._render_audit()
            self._toast(t("toast.renamed", t=title[:20]))

    def _new_session(self):
        # 多会话并发：其它会话在跑时也能新建会话继续聊
        self.agent.new_session()
        self._ui_no_session = False
        self._set_session_controls(True)
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._update_ctx_status()
        self._update_turn_controls()
        self._show_next_confirm()
        self._toast(t("toast.created"))

    def _delete_session(self):
        if self._ui_no_session:
            self._toast(t("toast.pick_session"))
            return
        sid = self.agent.active_session_id()
        if not sid:
            return
        if self._sid_busy(sid):
            self._toast(t("session.running_block"), error=True)
            return
        self._confirm(t("confirm.delete_session", t=self.header_session.cget("text")),
                      lambda: self._do_delete(sid))

    def _do_delete(self, sid):
        if self._sid_busy(sid):
            self._toast(t("session.running_block"), error=True)
            return
        ok = self.agent.delete_session(sid)
        if ok is False:
            self._toast(t("session.running_block"), error=True)
            return
        # 删会话后清掉它的任务/闹钟记录与界面缓存；任务页立即刷新
        self._cancel_pending_confirms(sid)
        self._live_buf.pop(sid, None)
        self._live_base.pop(sid, None)
        self._unread_sids.discard(sid)
        self._pending_sends.pop(sid, None)
        self._pending_auto_sids.discard(sid)
        self._compressing_sids.discard(sid)
        self._stopping_sids.discard(sid)
        self._wake_pending_sids.discard(sid)
        self._wake_alarm_sids.discard(sid)
        self._auto_ctx_keys.pop(sid, None)
        self._view_sid = None
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._update_ctx_status()
        self._update_turn_controls()
        try:
            self._refresh_tasks(force=True)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._do_delete", e)
        self._toast(t("toast.deleted"))

    def _clear(self):
        if self._ui_no_session:
            self._toast(t("toast.pick_session"))
            return
        sid = self.agent.active_session_id()
        if not sid:
            return
        if self._sid_busy(sid):
            self._toast(t("session.running_block"), error=True)
            return
        self._confirm(t("confirm.clear"), lambda: self._do_clear(sid))

    def _do_clear(self, sid):
        if self._sid_busy(sid):
            self._toast(t("session.running_block"), error=True)
            return
        self.agent.clear_history(sid)
        self._live_buf.pop(sid, None)
        self._live_base.pop(sid, None)
        self._reload_chat()
        self._refresh_sessions()
        self._render_audit()
        self._update_ctx_status()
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
        # 隔行 tag(odd/even) 会盖掉 selected 的青色；给选中行换用专用 tag，
        # 其余行恢复隔行底色，保证选中态始终是青色、失焦也不褪
        for iid in self.skill_tree.get_children():
            row = self.skill_tree.index(iid)
            self.skill_tree.item(iid, tags=("active" if iid == sel[0]
                                            else ("odd" if row % 2 else "even"),))
        text = skill_manager.read_skill(self.ws, sel[0]) or t("skill.read_fail")
        self.skill_view.delete("1.0", "end")
        self.skill_view.insert("end", text[:40000])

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
        # 上下文参数展示规范化后的生效值（例如旧配置 0.75 / 8 回合实际会钳到 0.80 / 3）
        try:
            _ctx_eff = context_settings(vals)
            for _k, _v in (
                    ("HARNESS_CONTEXT_WINDOW", str(_ctx_eff["window"])),
                    ("HARNESS_CTX_TRIGGER", f"{_ctx_eff['trigger']:.2f}"),
                    ("HARNESS_CTX_TARGET", f"{_ctx_eff['target']:.2f}"),
                    ("HARNESS_CTX_KEEP_TURNS", str(_ctx_eff["keep_turns"]))):
                _var = self.setting_vars.get(_k)
                if _var is not None:
                    _var.set(_v)
        except Exception as e:
            error_log.swallow("harness_gui._load_settings.context_norm", e)
        # 关窗行为留空 = 按平台默认；界面显示实际生效值，保存时写明确的 1/0
        cb = self.setting_vars.get("CLOSE_TO_BACKGROUND")
        if cb is not None:
            raw = str(vals.get("CLOSE_TO_BACKGROUND", "")).strip().lower()
            if raw not in ("0", "1", "true", "false", "yes", "no", "on", "off"):
                cb.set("1" if config_store.close_to_background(vals) else "0")
        sbx = self.setting_vars.get("HARNESS_EXEC_SANDBOX")
        if sbx is not None and str(sbx.get()).strip().lower() not in ("off", "narrow", "strict"):
            sbx.set("strict")
        for _k in ("HARNESS_MCP_FS_MODE", "HARNESS_DSH_FS_MODE"):
            _v = self.setting_vars.get(_k)
            if _v is not None and str(_v.get()).strip().lower() not in sandbox.EXT_FS_MODES:
                _v.set("follow")
        try:
            self._update_sandbox_rows()
            self._refresh_sandbox_status()
            self._refresh_ext_mode_buttons()
        except Exception as e:
            error_log.swallow("harness_gui._load_settings", e)
        # 首选后端按钮文字跟着已加载值走（_load_settings 只更新 StringVar）
        try:
            self._update_max_tokens_hint()
        except Exception as e:
            error_log.swallow("harness_gui._load_settings.max_tokens_hint", e)
        try:
            _btn = getattr(self, "_tts_pref_btn", None)
            if _btn is not None:
                _codes = self._tts_prefer_codes
                _labels = self._tts_prefer_labels
                _cur = str(self.setting_vars["TTS_AUTO_PREFER"].get())
                _i = _codes.index(_cur) if _cur in _codes else 0
                _btn.set_text(_labels[_i] + "  ▾")
                if hasattr(self, "_refresh_tts_probe") and \
                        getattr(self, "current_tab", "") == "settings" and \
                        getattr(self, "_settings_sub", "") == "tts":
                    self._refresh_tts_probe()
        except Exception as e:
            error_log.swallow("harness_gui._load_settings.tts_pref", e)

    def _rotate_poison_canaries(self):
        g = getattr(self.agent, "poison_guard", None)
        if g is None:
            self._toast(t("poison.rotate_fail"), error=True)
            return
        try:
            ok = g.rotate_canary()
        except Exception as e:
            error_log.swallow("harness_gui._rotate_poison_canaries", e)
            ok = False
        if ok:
            self._toast(t("poison.rotated"))
        else:
            self._toast(t("poison.rotate_fail"), error=True)

    def _save_settings(self):
        if self._busy_guard():
            return
        try:
            current_vals = config_store.read_values(self.env_path)
        except Exception:
            current_vals = {}
        # 安全页（权限/监控）的控件由各自页面的保存按钮落盘；设置页保存时
        # 保留文件里的当前值，避免把安全页未保存的改动跨页串写。
        security_keys = {
            "HARNESS_FULL_ACCESS", "HARNESS_ALLOW_EXEC", "HARNESS_ALLOW_SKILL_WRITE",
            "HARNESS_ALLOW_WEB_FETCH", "HARNESS_ALLOW_MCP", "HARNESS_ALLOW_DSH_PLUGINS",
            "HARNESS_ALLOW_MEDIA", "HARNESS_ALLOW_SPEECH",
            "HARNESS_MCP_FS_MODE", "HARNESS_DSH_FS_MODE", "HARNESS_EXT_ENV_ALLOW",
            "HARNESS_AUTO_APPROVE_READONLY", "HARNESS_EXEC_SANDBOX",
            "HARNESS_BLOCK_KEYWORDS", "HARNESS_DENY_DIRS", "HARNESS_SANDBOX_EXTRA_DIRS",
            "HARNESS_POISON_GUARD", "HARNESS_POISON_REVIEWER",
            "HARNESS_POISON_REVIEW_TIMEOUT", "HARNESS_POISON_ALLOW_CLOUD",
            "HARNESS_POISON_REVIEW_BASE_URL", "HARNESS_POISON_REVIEW_MODEL",
            "HARNESS_POISON_REVIEW_API_KEY", "HARNESS_POISON_CANARY",
        }
        # 界面未注册的键（如 .env 手填的沙箱选项）保留当前值，不覆盖成默认
        new = {}
        for k in config_store.DEFAULTS:
            var = self.setting_vars.get(k)
            if k in security_keys:
                new[k] = str(current_vals.get(k, config_store.DEFAULTS[k]))
            elif var is not None:
                new[k] = var.get().strip()
            else:
                new[k] = str(current_vals.get(k, config_store.DEFAULTS[k]))
        if not new["LOCAL_BASE_URL"] or not new["LOCAL_MODEL"]:
            self._toast(t("toast.config_empty"), error=True)
            return
        raw_mt = str(new.get("LOCAL_MAX_TOKENS", "") or "").strip()
        if raw_mt:
            try:
                _mt_n = int(raw_mt)
            except (TypeError, ValueError):
                self._toast(t("toast.max_tokens_invalid"), error=True)
                return
            if _mt_n < 0:
                self._toast(t("toast.max_tokens_invalid"), error=True)
                return
            new["LOCAL_MAX_TOKENS"] = "" if _mt_n == 0 else str(_mt_n)
        new["HARNESS_CLOUD_QUERY_LIMIT"] = str(
            config_store.cloud_query_limit(new))
        new["CLOUD_TIMEOUT"] = str(config_store.cloud_timeout(new))
        # 上下文参数落盘前规范化到实际生效范围，界面也同步显示真实生效值
        try:
            _ctx_eff = context_settings(new)
            new["HARNESS_CONTEXT_WINDOW"] = str(_ctx_eff["window"])
            new["HARNESS_CTX_TRIGGER"] = f"{_ctx_eff['trigger']:.2f}"
            new["HARNESS_CTX_TARGET"] = f"{_ctx_eff['target']:.2f}"
            new["HARNESS_CTX_KEEP_TURNS"] = str(_ctx_eff["keep_turns"])
            for _k in ("HARNESS_CONTEXT_WINDOW", "HARNESS_CTX_TRIGGER",
                       "HARNESS_CTX_TARGET", "HARNESS_CTX_KEEP_TURNS"):
                _var = self.setting_vars.get(_k)
                if _var is not None:
                    _var.set(new[_k])
        except Exception as e:
            error_log.swallow("harness_gui._save_settings.context_norm", e)
        try:
            path = config_store.save_values(new, self.env_path)
            self.agent.apply_local_config(config_store.local_config(new))
            self.agent.apply_cloud_config(config_store.build_cloud(new),
                                          config_store.cloud_query_limit(new))
            # 权限开关热更新（全访问切模块开关；执行开关会重建 tool 列表和 graph）
            self.agent.set_permissions(
                config_store.enabled(new, "HARNESS_FULL_ACCESS"),
                config_store.enabled(new, "HARNESS_ALLOW_EXEC"),
                allow_skill_write=config_store.enabled(new, "HARNESS_ALLOW_SKILL_WRITE"),
                allow_web_fetch=config_store.enabled(new, "HARNESS_ALLOW_WEB_FETCH"),
                allow_mcp=config_store.enabled(new, "HARNESS_ALLOW_MCP"),
                allow_dsh_plugins=config_store.enabled(new, "HARNESS_ALLOW_DSH_PLUGINS"),
                allow_backend=config_store.enabled(new, "HARNESS_ALLOW_BACKEND"),
                allow_media=config_store.enabled(new, "HARNESS_ALLOW_MEDIA"),
                allow_speech=config_store.enabled(new, "HARNESS_ALLOW_SPEECH"),
                block_keywords=new.get("HARNESS_BLOCK_KEYWORDS", ".env,sk-"))
            # 上下文窗口 / 自动折叠 / 历史回查开关热更新
            self.agent.apply_context_settings(new)
            # 记忆写入门槛（always=确认 / pending=进队列）热更新
            self.agent.apply_memory_settings(new)
            # 疑似投毒警告：重新登记 MCP/DSH 工具描述（新开启时也能作为证据）
            try:
                self.agent.refresh_poison_sources()
            except Exception as e2:
                error_log.swallow("harness_gui._save_settings.poison_sources", e2)
        except Exception as e:
            self._toast(t("toast.config_fail", e=f"{type(e).__name__}: {str(e)[:160]}"), error=True)
            return
        self._update_model_status()
        self._update_ctx_status()
        self._render_audit()
        try:
            self._refresh_sandbox_status()
            self._update_sandbox_rows()
        except Exception as e:
            error_log.swallow("harness_gui._save_settings.sandbox_status", e)
        try:
            if getattr(self, "_auto_ctx_probe", False):
                self._refresh_ctx_detection_async()
        except Exception as e:
            error_log.swallow("harness_gui._save_settings.ctx_detect", e)
        toast_text = t("toast.config_ok", p=path)
        toast_err = False
        mt_n = config_store.local_max_tokens(new)
        if mt_n is None:
            toast_text += "\n" + t("local.max_tokens_following")
        else:
            ctx_info = getattr(self, "_local_ctx_info", None)
            if isinstance(ctx_info, dict) and ctx_info.get("ok"):
                same = (
                    str(ctx_info.get("base") or "").strip().rstrip("/")
                    == str(new.get("LOCAL_BASE_URL") or "").strip().rstrip("/")
                    and str(ctx_info.get("model") or "").strip()
                    == str(new.get("LOCAL_MODEL") or "").strip())
                try:
                    ctx_n = int(ctx_info.get("context") or 0)
                except (TypeError, ValueError):
                    ctx_n = 0
                if same and ctx_n > 0 and mt_n > ctx_n:
                    toast_text += "\n" + t("toast.max_tokens_over_ctx",
                                           n=mt_n, ctx=ctx_n)
                    toast_err = True
        self._toast(toast_text, error=toast_err, ms=7000 if "\n" in toast_text else 5000)

    def _save_permissions_settings(self):
        """安全 → 权限：只保存权限/沙箱/关键词/文件夹限制相关键。"""
        if self._busy_guard():
            return
        try:
            current_vals = config_store.read_values(self.env_path)
        except Exception:
            current_vals = {}
        new = {k: str(current_vals.get(k, config_store.DEFAULTS[k]))
               for k in config_store.DEFAULTS}
        for k in ("HARNESS_FULL_ACCESS", "HARNESS_ALLOW_EXEC",
                  "HARNESS_ALLOW_SKILL_WRITE", "HARNESS_ALLOW_WEB_FETCH",
                  "HARNESS_ALLOW_MEDIA", "HARNESS_ALLOW_SPEECH",
                  "HARNESS_AUTO_APPROVE_READONLY", "HARNESS_EXEC_SANDBOX",
                  "HARNESS_BLOCK_KEYWORDS", "HARNESS_DENY_DIRS",
                  "HARNESS_SANDBOX_EXTRA_DIRS"):
            var = self.setting_vars.get(k)
            if var is not None:
                new[k] = var.get().strip()
        if new.get("HARNESS_EXEC_SANDBOX") not in ("off", "narrow", "strict"):
            new["HARNESS_EXEC_SANDBOX"] = "strict"
        try:
            path = config_store.save_values(new, self.env_path)
            self.agent.set_permissions(
                config_store.enabled(new, "HARNESS_FULL_ACCESS"),
                config_store.enabled(new, "HARNESS_ALLOW_EXEC"),
                allow_skill_write=config_store.enabled(new, "HARNESS_ALLOW_SKILL_WRITE"),
                allow_web_fetch=config_store.enabled(new, "HARNESS_ALLOW_WEB_FETCH"),
                allow_mcp=config_store.enabled(new, "HARNESS_ALLOW_MCP"),
                allow_dsh_plugins=config_store.enabled(new, "HARNESS_ALLOW_DSH_PLUGINS"),
                allow_backend=config_store.enabled(new, "HARNESS_ALLOW_BACKEND"),
                allow_media=config_store.enabled(new, "HARNESS_ALLOW_MEDIA"),
                allow_speech=config_store.enabled(new, "HARNESS_ALLOW_SPEECH"),
                block_keywords=new.get("HARNESS_BLOCK_KEYWORDS", ".env,sk-"))
            try:
                self.agent.refresh_poison_sources()
            except Exception as e2:
                error_log.swallow("harness_gui._save_permissions_settings.poison_sources", e2)
        except Exception as e:
            self._toast(t("toast.config_fail", e=f"{type(e).__name__}: {str(e)[:160]}"),
                        error=True)
            return
        self._render_audit()
        try:
            self._refresh_sandbox_status()
            self._update_sandbox_rows()
            self._refresh_ext_mode_buttons()
        except Exception as e:
            error_log.swallow("harness_gui._save_permissions_settings.sandbox_status", e)
        self._toast(t("toast.config_ok", p=path))

    def _save_plugins_settings(self):
        """安全 → 插件：只保存 MCP/DSH 开关与读写范围，不覆盖其它设置。"""
        if self._busy_guard():
            return
        try:
            current_vals = config_store.read_values(self.env_path)
        except Exception:
            current_vals = {}
        new = {k: str(current_vals.get(k, config_store.DEFAULTS[k]))
               for k in config_store.DEFAULTS}
        for k in ("HARNESS_ALLOW_MCP", "HARNESS_ALLOW_DSH_PLUGINS",
                  "HARNESS_MCP_FS_MODE", "HARNESS_DSH_FS_MODE"):
            var = self.setting_vars.get(k)
            if var is not None:
                new[k] = var.get().strip()
        for _k in ("HARNESS_MCP_FS_MODE", "HARNESS_DSH_FS_MODE"):
            if str(new.get(_k) or "").strip().lower() not in sandbox.EXT_FS_MODES:
                new[_k] = "follow"
        try:
            path = config_store.save_values(new, self.env_path)
            self.agent.set_permissions(
                config_store.enabled(new, "HARNESS_FULL_ACCESS"),
                config_store.enabled(new, "HARNESS_ALLOW_EXEC"),
                allow_skill_write=config_store.enabled(new, "HARNESS_ALLOW_SKILL_WRITE"),
                allow_web_fetch=config_store.enabled(new, "HARNESS_ALLOW_WEB_FETCH"),
                allow_mcp=config_store.enabled(new, "HARNESS_ALLOW_MCP"),
                allow_dsh_plugins=config_store.enabled(new, "HARNESS_ALLOW_DSH_PLUGINS"),
                allow_backend=config_store.enabled(new, "HARNESS_ALLOW_BACKEND"),
                allow_media=config_store.enabled(new, "HARNESS_ALLOW_MEDIA"),
                allow_speech=config_store.enabled(new, "HARNESS_ALLOW_SPEECH"),
                block_keywords=new.get("HARNESS_BLOCK_KEYWORDS", ".env,sk-"))
            try:
                self.agent.refresh_poison_sources()
            except Exception as e2:
                error_log.swallow("harness_gui._save_plugins_settings.poison_sources", e2)
        except Exception as e:
            self._toast(t("toast.config_fail", e=f"{type(e).__name__}: {str(e)[:160]}"),
                        error=True)
            return
        self._render_audit()
        try:
            self._refresh_ext_mode_buttons()
        except Exception as e:
            error_log.swallow("harness_gui._save_plugins_settings.refresh", e)
        self._toast(t("toast.config_ok", p=path))

    def _save_monitor_settings(self):
        """安全 → 监控：只保存观察员/蜜罐相关键，不覆盖其它设置。"""
        if self._busy_guard():
            return
        try:
            current_vals = config_store.read_values(self.env_path)
        except Exception:
            current_vals = {}
        new = {k: str(current_vals.get(k, config_store.DEFAULTS[k]))
               for k in config_store.DEFAULTS}
        for k in ("HARNESS_POISON_GUARD", "HARNESS_POISON_REVIEWER",
                  "HARNESS_POISON_REVIEW_TIMEOUT", "HARNESS_POISON_ALLOW_CLOUD",
                  "HARNESS_POISON_REVIEW_BASE_URL", "HARNESS_POISON_REVIEW_MODEL",
                  "HARNESS_POISON_REVIEW_API_KEY", "HARNESS_POISON_CANARY"):
            var = self.setting_vars.get(k)
            if var is not None:
                new[k] = var.get().strip()
        if new.get("HARNESS_POISON_REVIEWER") not in (
                "auto", "off", "local", "dedicated", "cloud"):
            new["HARNESS_POISON_REVIEWER"] = "auto"
        try:
            path = config_store.save_values(new, self.env_path)
            try:
                self.agent.refresh_poison_sources()
            except Exception as e2:
                error_log.swallow("harness_gui._save_monitor_settings.poison_sources", e2)
        except Exception as e:
            self._toast(t("toast.config_fail", e=f"{type(e).__name__}: {str(e)[:160]}"),
                        error=True)
            return
        self._render_audit()
        self._toast(t("toast.config_ok", p=path))

    # ---------------- MCP 管理（默认关） ----------------
    def _mcp_mgr_for_ui(self):
        """返回 (manager, live)。live=False = 总开关关着：只能改配置，不能起进程。"""
        mgr = getattr(self.agent, "mcp", None)
        if mgr is not None:
            return mgr, True
        import mcp_manager
        return mcp_manager.MCPManager(self.ws, audit=None), False

    def _mcp_action(self, action: str, name: str):
        mgr = getattr(self.agent, "mcp", None)
        if mgr is None:
            return
        if action == "start":
            mgr.start(name)
        elif action == "stop":
            mgr.stop(name, reason="user")
        elif action == "restart":
            mgr.restart(name)
        elif action == "refresh":
            mgr.refresh_tools(name)

    def _after_mcp_change(self):
        """MCP 配置/状态变了 → 重建 agent 工具列表（不重启任何 server 进程）。
        agent 正在回复时不动 graph，记个脏标记等回复结束再重建。"""
        if self.busy:
            self._mcp_dirty = True
            self._toast(t("busy"), error=True)
            return
        try:
            self.agent.refresh_tools()
            self._mcp_dirty = False
        except Exception as e:
            self._toast(f"{type(e).__name__}: {str(e)[:120]}", error=True)

    def _open_mcp_window(self):
        win = tk.Toplevel(self.root)
        win.title(t("mcp.title"))
        win.geometry("940x640")
        win.transient(self.root)
        tk.Label(win, text=t("mcp.warn"), anchor="w", justify="left", wraplength=900,
                 fg=WARN_FG, font=(UI_FONT, 10)).pack(fill="x", padx=16, pady=(14, 6))
        import mcp_manager as _mm
        tk.Label(win, text=t("mcp.path_hint", p=str(_mm.config_path())), anchor="w",
                 fg=MUTED, font=(UI_FONT, 9)).pack(fill="x", padx=16, pady=(0, 8))
        wrap = tk.Frame(win, bg=BG)
        wrap.pack(fill="both", expand=True, padx=16, pady=4)
        canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        sb = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        body = tk.Frame(canvas, bg=BG)
        body.bind("<Configure>",
                  lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=16, pady=10)

        def run_bg(fn):
            """起停 server 会阻塞几秒，别卡住界面。"""
            def worker():
                try:
                    fn()
                except Exception as e:
                    self._toast(f"{type(e).__name__}: {str(e)[:120]}", error=True)
                try:
                    self.root.after(0, self._after_mcp_change)
                    self._ui_after(win, render)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._open_mcp_window.run_bg.worker", e)
            threading.Thread(target=worker, daemon=True).start()

        def render():
            for w in list(body.winfo_children()):
                w.destroy()
            mgr, live = self._mcp_mgr_for_ui()
            if not live:
                tk.Label(body, text=t("mcp.off"), bg=BG, fg=MUTED, anchor="w",
                         justify="left", wraplength=880,
                         font=(UI_FONT, 10)).pack(fill="x", pady=(0, 8))
            states = mgr.status_all()
            if not states:
                tk.Label(body, text=t("mcp.none"), bg=BG, fg=MUTED, anchor="w",
                         wraplength=880, font=(UI_FONT, 10)).pack(fill="x")
                return
            for st in states:
                name = st["name"]
                card = tk.Frame(body, bg=CARD, padx=12, pady=8)
                card.pack(fill="x", pady=(0, 8))
                head = tk.Frame(card, bg=CARD)
                head.pack(fill="x")
                en = tk.BooleanVar(value=bool(st.get("enabled")))

                def _toggle(n=name, var=en):
                    m2, _ = self._mcp_mgr_for_ui()
                    m2.set_server_enabled(n, bool(var.get()))
                    self._after_mcp_change()
                    render()

                ttk.Checkbutton(head, text=t("mcp.enabled"), variable=en,
                                command=_toggle).pack(side="left")
                st_txt = t(f"mcp.st.{st.get('state', 'stopped')}")
                tk.Label(head, text=f"{name}   [{st_txt}]", bg=CARD, fg=HEADING_FG,
                         font=(UI_FONT, 11, "bold")).pack(side="left", padx=(10, 0))
                tk.Label(card, text=st.get("command_line", ""), bg=CARD, fg=MUTED,
                         anchor="w", wraplength=860, justify="left",
                         font=(UI_FONT, 9)).pack(fill="x", pady=(2, 0))
                tk.Label(card, text=t("mcp.info", pid=st.get("pid") or "-",
                                      uptime=st.get("uptime", 0),
                                      calls=st.get("calls", 0),
                                      tools=len(st.get("tool_defs") or [])),
                         bg=CARD, fg=MUTED, anchor="w",
                         font=(UI_FONT, 9)).pack(fill="x")
                if st.get("last_error"):
                    tk.Label(card, text=str(st["last_error"])[:300], bg=CARD, fg=WARN_FG,
                             anchor="w", wraplength=860, justify="left",
                             font=(UI_FONT, 9)).pack(fill="x", pady=(2, 0))
                btns = tk.Frame(card, bg=CARD)
                btns.pack(anchor="w", pady=(6, 0))
                if live:
                    for label_key, action in (("mcp.start", "start"),
                                              ("mcp.stop", "stop"),
                                              ("mcp.restart", "restart"),
                                              ("mcp.refresh", "refresh")):
                        self._btn(btns, t(label_key),
                                  lambda a=action, n=name: run_bg(
                                      lambda: self._mcp_action(a, n)),
                                  parent_bg=CARD, radius=8, padx=10,
                                  pady=4).pack(side="left", padx=(0, 6))
                if st.get("log_path"):
                    self._btn(btns, t("mcp.log"),
                              lambda p=st["log_path"]: _open_path(Path(p)),
                              parent_bg=CARD, radius=8, padx=10,
                              pady=4).pack(side="left")
                tk.Label(card, text=t("mcp.tools"), bg=CARD, fg=MUTED, anchor="w",
                         font=(UI_FONT, 9)).pack(fill="x", pady=(8, 2))
                tdefs = st.get("tool_defs") or []
                allowed = st.get("allowed_tools") or {}
                if not tdefs:
                    tk.Label(card, text=t("mcp.notools"), bg=CARD, fg=MUTED, anchor="w",
                             font=(UI_FONT, 9)).pack(fill="x")
                for td in tdefs:
                    tname = str(td.get("name"))
                    v = tk.BooleanVar(value=bool(allowed.get(tname)))

                    def _tick(n=name, tn=tname, var=v):
                        m2, _ = self._mcp_mgr_for_ui()
                        m2.set_tool_enabled(n, tn, bool(var.get()))
                        self._after_mcp_change()
                        render()

                    row = tk.Frame(card, bg=CARD)
                    row.pack(fill="x")
                    ttk.Checkbutton(row, text=tname, variable=v,
                                    command=_tick).pack(side="left")
                    d = (td.get("description") or "").replace("\n", " ")[:110]
                    if d:
                        tk.Label(row, text=d, bg=CARD, fg=MUTED, anchor="w",
                                 font=(UI_FONT, 9)).pack(side="left", padx=(8, 0))
                ticked = sum(1 for td in tdefs if allowed.get(str(td.get("name"))))
                tk.Label(card, text=t("mcp.count", n=ticked), bg=CARD, fg=MUTED,
                         anchor="w", font=(UI_FONT, 9)).pack(fill="x", pady=(4, 0))

        render()
        self._btn(bar, t("cancel"), win.destroy, parent_bg=BG).pack(side="right")

    # ---------------- DSH 插件兼容层（BETA，默认关） ----------------
    def _dsh_mgr_for_ui(self):
        """返回 (manager, live)。live=False = 总开关关着：只能改配置，不能起 sidecar。"""
        mgr = getattr(self.agent, "dsh_plugins", None)
        if mgr is not None:
            return mgr, True
        import dsh_plugin_manager
        return dsh_plugin_manager.DSHPluginManager(self.ws, audit=None), False

    def _after_dsh_change(self):
        if self.busy:
            self._dsh_dirty = True
            self._toast(t("dsh.busy"), error=True)
            return
        try:
            self.agent.refresh_tools()
            self._dsh_dirty = False
        except Exception as e:
            self._toast(f"{type(e).__name__}: {str(e)[:120]}", error=True)

    def _open_dsh_window(self):
        win = tk.Toplevel(self.root)
        win.title(t("dsh.title"))
        win.geometry("940x640")
        win.transient(self.root)
        tk.Label(win, text=t("dsh.warn"), anchor="w", justify="left", wraplength=900,
                 fg=WARN_FG, font=(UI_FONT, 10)).pack(fill="x", padx=16, pady=(14, 6))
        import dsh_plugin_manager as _dm
        tk.Label(win, text=t("dsh.path_hint", p=str(_dm.config_path())), anchor="w",
                 fg=MUTED, font=(UI_FONT, 9)).pack(fill="x", padx=16, pady=(0, 8))
        wrap = tk.Frame(win, bg=BG)
        wrap.pack(fill="both", expand=True, padx=16, pady=4)
        canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        sb = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        body = tk.Frame(canvas, bg=BG)
        body.bind("<Configure>",
                  lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=16, pady=10)

        def render():
            for w in list(body.winfo_children()):
                w.destroy()
            mgr, live = self._dsh_mgr_for_ui()
            if not live:
                tk.Label(body, text=t("dsh.off"), bg=BG, fg=MUTED, anchor="w",
                         justify="left", wraplength=880,
                         font=(UI_FONT, 10)).pack(fill="x", pady=(0, 8))
            states = mgr.status_all()
            if not states:
                tk.Label(body, text=t("dsh.none"), bg=BG, fg=MUTED, anchor="w",
                         wraplength=880, font=(UI_FONT, 10)).pack(fill="x")
                return
            for st in states:
                pid = st["id"]
                d = mgr.plugin_def(pid)
                card = tk.Frame(body, bg=CARD, padx=12, pady=8)
                card.pack(fill="x", pady=(0, 8))
                head = tk.Frame(card, bg=CARD)
                head.pack(fill="x")
                en = tk.BooleanVar(value=bool(d.get("enabled")))

                def _toggle(p=pid, var=en):
                    def work():
                        m2, _ = self._dsh_mgr_for_ui()
                        m2.set_enabled(p, bool(var.get()))
                    try:
                        work()
                    except Exception as e:
                        self._toast(f"{type(e).__name__}: {str(e)[:120]}", error=True)
                    try:
                        self.root.after(0, self._after_dsh_change)
                        self._ui_after(win, render)
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._open_dsh_window.toggle", e)

                ttk.Checkbutton(head, text=t("dsh.enabled"), variable=en,
                                command=_toggle).pack(side="left")
                st_txt = t(f"dsh.state.{st.get('state', 'stopped')}")
                tk.Label(head, text=f"{st.get('name') or pid}   [{st_txt}]", bg=CARD,
                         fg=HEADING_FG, font=(UI_FONT, 11, "bold")).pack(side="left", padx=(10, 0))
                tk.Label(card, text=f"{pid} · {st.get('path', '')}", bg=CARD, fg=MUTED,
                         anchor="w", wraplength=860, justify="left",
                         font=(UI_FONT, 9)).pack(fill="x", pady=(2, 0))
                if st.get("error"):
                    tk.Label(card, text=str(st["error"])[:300], bg=CARD, fg=WARN_FG,
                             anchor="w", wraplength=860, justify="left",
                             font=(UI_FONT, 9)).pack(fill="x", pady=(2, 0))
                tools = st.get("tools") or []
                tk.Label(card, text=t("dsh.tools"), bg=CARD, fg=MUTED, anchor="w",
                         font=(UI_FONT, 9)).pack(fill="x", pady=(6, 2))
                if not tools:
                    tk.Label(card, text=t("dsh.no_tools"), bg=CARD, fg=MUTED, anchor="w",
                             font=(UI_FONT, 9)).pack(fill="x")
                for td in tools:
                    desc = (td.get("description") or "").replace("\n", " ")[:110]
                    txt = f"{td.get('exposed', td.get('name'))}" + (f" — {desc}" if desc else "")
                    tk.Label(card, text=txt, bg=CARD, fg=MUTED, anchor="w",
                             wraplength=860, justify="left",
                             font=(UI_FONT, 9)).pack(fill="x")
                if tools:
                    tk.Label(card, text=t("dsh.loaded_n", n=len(tools)), bg=CARD, fg=MUTED,
                             anchor="w", font=(UI_FONT, 9)).pack(fill="x", pady=(4, 0))

        def run_bg(fn):
            def worker():
                try:
                    fn()
                except Exception as e:
                    self._toast(f"{type(e).__name__}: {str(e)[:120]}", error=True)
                try:
                    self.root.after(0, self._after_dsh_change)
                    self._ui_after(win, render)
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._open_dsh_window.run_bg", e)
            threading.Thread(target=worker, daemon=True).start()

        def add_plugin():
            p = filedialog.askdirectory(parent=win, title=t("dsh.add_title"))
            if not p:
                return
            def work():
                m2, _ = self._dsh_mgr_for_ui()
                try:
                    pid = m2.add_plugin(p)
                    self._toast(t("dsh.added", id=pid))
                except Exception as e:
                    self._toast(t("dsh.add_fail", e=f"{type(e).__name__}: {str(e)[:120]}"),
                                error=True)
            run_bg(work)

        def do_reload():
            m2, live = self._dsh_mgr_for_ui()
            if live:
                m2.reload()
            else:
                m2.reload_config()

        render()
        self._btn(bar, t("dsh.add"), add_plugin, parent_bg=BG).pack(side="left")
        self._btn(bar, t("dsh.reload"), lambda: run_bg(do_reload),
                  parent_bg=BG).pack(side="left", padx=(6, 0))
        self._btn(bar, t("cancel"), win.destroy, parent_bg=BG).pack(side="right")

    # ---------------- 输入 / 聊天 ----------------
    def _clear_entry_chip_images(self):
        """删除输入框里所有内联胶囊图。Tkinter Text 没有 image_delete，
        image 占一个字符位，用 chipimg tag 定位后反向 delete。"""
        try:
            ranges = self.entry.tag_ranges("chipimg")
            for i in range(len(ranges) - 2, -1, -2):
                self.entry.delete(ranges[i], ranges[i + 1])
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._clear_entry_chip_images", e)

    def _entry_clear_link_render(self):
        """清除输入框链接渲染 tag / 边界 mark / 嵌入胶囊图（重新渲染前调用）。"""
        try:
            self._clear_entry_chip_images()
            for tag in ("link_hide", "link_name"):
                self.entry.tag_remove(tag, "1.0", "end")
            for m in list(self.entry.mark_names()):
                if m.startswith("link_blk_"):
                    self.entry.mark_unset(m)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._entry_clear_link_render", e)

    def _entry_render_links(self):
        """输入框：把 [name](url) 渲染成内联圆角胶囊（原文 elide 隐藏，
        get() 仍返回完整 markdown 供发送）。图片占 1 字符位、不换行。

        只在显式插入/失焦/发送前调用；不做逐键渲染，避免干扰 macOS 输入法组字。"""
        try:
            txt = self.entry.get("1.0", "end")
            # URL 支持含一层括号（如 报告 (1).pdf），否则截断后剩余部分裸露换行
            link_pat = r"\[([^\]\n]+)\]\(([^()\n]*(?:\([^()\n]*\)[^()\n]*)*)\)"
            matches = list(re.finditer(link_pat, txt))
            has_state = bool(getattr(self, "_entry_has_links", False)
                             or self.entry.tag_ranges("chipimg")
                             or self.entry.tag_ranges("link_hide"))
            if not matches and not has_state:
                return
            self._entry_clear_link_render()
            self._entry_has_links = bool(matches)
            if not matches:
                return
            self.entry.tag_configure("link_hide", elide=True)
            # 先设 mark（基于原始字符位置），再从后往前插图片，避免 index 漂移
            for i, m in enumerate(matches):
                start = f"1.0+{m.start()}c"
                end = f"1.0+{m.end()}c"
                self.entry.mark_set(f"link_blk_{i}_s", start)
                self.entry.mark_set(f"link_blk_{i}_e", end)
                self.entry.mark_gravity(f"link_blk_{i}_s", "left")
                self.entry.mark_gravity(f"link_blk_{i}_e", "right")
            # 隐藏整段 markdown 原文（图片会显示在块起点）
            for i, m in enumerate(matches):
                self.entry.tag_add("link_hide", f"link_blk_{i}_s", f"link_blk_{i}_e")
            # 从后往前在每块起点插圆角胶囊图
            for i in range(len(matches) - 1, -1, -1):
                name = matches[i].group(1)
                url = matches[i].group(2)
                suffix = Path(url).suffix.lower()
                kind = "image" if suffix in {".png", ".jpg", ".jpeg", ".gif",
                                              ".webp", ".bmp"} else "file"
                chip = self._file_chip_image(name, kind)
                if chip:
                    self.entry.image_create(f"link_blk_{i}_s", image=chip, padx=0, pady=0)
                    # 给 image 占位字符打 tag，供后续删除（Text 无 image_delete）
                    s_idx = self.entry.index(f"link_blk_{i}_s")
                    self.entry.tag_add("chipimg", s_idx, f"{s_idx}+1c")
                    self._chip_img_refs.append(chip)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._entry_render_links", e)

    def _setting_entry_focus_out(self, event=None):
        """设置 tab 的 ttk.Entry 失焦时取消文字选中，避免留下高亮块。
        ttk.Entry 没有 tk.Entry 的 selection_clear 包装，用底层 tk call。"""
        try:
            w = event.widget
            w.tk.call(w._w, "selection", "clear")
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._setting_entry_focus_out", e)

    def _entry_focus_in(self, event=None):
        # 链接渲染始终保留（用户无需编辑原始 markdown）
        self._entry_render_links()   # 聚焦时也确保渲染（如刚输入完链接）
        if self.entry.get("1.0", "end").strip() == t("entry.placeholder"):
            self.entry.delete("1.0", "end")
            self.entry.configure(fg=TEXT)

    def _entry_on_paste(self, event=None):
        """粘贴：超长文本落盘为链接；普通粘贴后空闲时渲染链接胶囊。"""
        res = self._entry_paste_long(event)
        if res == "break":
            return res
        self.root.after_idle(self._entry_render_links)
        return res

    def _entry_paste_long(self, event=None):
        """一次粘贴超过 200 字：写成当前会话 uploads/ 下的 txt，输入框只留链接。"""
        try:
            text = self.root.clipboard_get()
        except Exception:
            return None
        if not isinstance(text, str) or len(text) <= 200:
            return None
        if self._ui_no_session:
            return None
        try:
            import datetime
            import session_files
            sid = self.agent.active_session_id()
            if not sid:
                return None
            rel_dir = session_files.uploads_rel(sid)
            dest_dir = (self.ws / "workspace" / rel_dir).resolve()
            dest_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            p = dest_dir / f"paste_{stamp}.txt"
            i = 2
            while p.exists():
                p = dest_dir / f"paste_{stamp}_{i}.txt"
                i += 1
            p.write_text(text, encoding="utf-8")
            rel = str(p.relative_to(self.ws.resolve()))
            try:
                self.agent.audit.log("file.upload", actor="user",
                                     data={"name": p.name, "path": rel,
                                           "bytes": len(text.encode("utf-8")),
                                           "source": "paste"})
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._entry_paste_long", e)
        except Exception as e:
            self._toast(t("toast.upload_fail",
                          e=f"{type(e).__name__}: {str(e)[:120]}"), error=True)
            return None

        # 替换选区/占位符，然后在光标处插入文件链接。
        try:
            if self.entry.get("1.0", "end").strip() == t("entry.placeholder"):
                self.entry.delete("1.0", "end")
            sel = self.entry.tag_ranges("sel")
            if sel:
                self.entry.delete(sel[0], sel[-1])
                self.entry.mark_set("insert", sel[0])
            self.entry.insert("insert", f"[{p.name}]({rel})")
            self.entry.configure(fg=TEXT)
            self._entry_render_links()
            self._toast(t("toast.paste_file"))
        except Exception:
            return None
        return "break"

    def _entry_focus_out(self, event=None):
        # 失焦时取消文字选中，避免回到输入框还残留一块高亮
        self.entry.tag_remove("sel", "1.0", "end")
        if not self.entry.get("1.0", "end").strip():
            self.entry.insert("1.0", t("entry.placeholder"))
            self.entry.configure(fg=MUTED)
        else:
            self._entry_render_links()   # 失焦：渲染链接

    def _on_return(self, event):
        if event.state & 0x1:
            return None
        self._send()
        return "break"

    # ---------------- 多会话并发：实时事件缓冲与重放 ----------------
    def _live_record(self, sid, kind, data):
        try:
            self._live_buf.setdefault(str(sid), []).append((kind, data))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._live_record", e)

    def _apply_view_event(self, sid, kind, data):
        """把某会话的实时事件画到当前对话区（仅当 sid 就是当前查看会话时调用）。"""
        if str(sid) != self._viewed_sid():
            return
        try:
            if kind == "stream":
                self._stream_append(str(data or ""))
            elif kind == "tool_call":
                name, args, call_id = data
                self._append_tool_block(str(name), args,
                                        call_id=str(call_id or ""))
            elif kind == "tool_result":
                name, content, call_id = data
                key = str(call_id or "")
                if key and key in self._tool_blocks:
                    self._update_tool_block(key, content)
                else:
                    self._append_tool_block(str(name or "tool"), {}, content,
                                            call_id=key, live=False)
            elif kind == "backend_retry":
                info = data if isinstance(data, dict) else {}
                lines = []
                if info.get("attempt") and info.get("max_attempts"):
                    lines.append(t("retry.backend.attempt",
                                   attempt=info.get("attempt"),
                                   max_attempts=info.get("max_attempts")))
                lines.append(t("retry.backend.detail_label"))
                lines.append(str(info.get("error") or "")[:2000])
                key = self._append_notice_block(t("retry.backend.title"),
                                                "\n".join(lines))
                self._retry_notice_keys.setdefault(str(sid), []).append(key)
            elif kind == "you":
                self._append_chat_msg(t("you"), str(data or ""))
            elif kind == "answer":
                self._stream_answer(str(data or ""))
                try:
                    vals = config_store.read_values(self.env_path)
                    if (str(vals.get("TTS_AUTO_READ") or "0") == "1"
                            and not str(data).startswith(t("media.done"))):
                        self._speak_async(str(data))
                except Exception as e:
                    error_log.swallow("harness_gui.HarnessGUI._apply_view_event", e)
            elif kind == "empty_answer":
                self._show_empty_answer_block(sid, data if isinstance(data, dict) else {})
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._apply_view_event", e)

    def _replay_live_for_view(self):
        """切回仍在运行的会话后，补画本轮已发生但尚未落盘的实时事件。"""
        try:
            sid = self._viewed_sid()
            buf = self._live_buf.get(sid) or []
            if not sid or not buf:
                return
            ans = ""
            for k, d in buf:
                if k == "answer":
                    ans = str(d or "")
            if any(k == "answer" for k, _ in buf):
                # 已收到最终答复：若历史快照里还没有它（如分批渲染期间到达），补画一次
                if ans:
                    msgs = getattr(self, "_chat_msgs", []) or []
                    last = msgs[-1] if msgs else None
                    last_text = str(getattr(last, "content", "") or "").strip()
                    if not (getattr(last, "type", "") == "ai"
                            and (last_text == ans.strip()
                                 or last_text.endswith(ans.strip()))):
                        self._clear_stream_bubbles()
                        self._append_chat_msg("agent", ans)
                        try:
                            vals = config_store.read_values(self.env_path)
                            if (str(vals.get("TTS_AUTO_READ") or "0") == "1"
                                    and not ans.startswith(t("media.done"))):
                                self._speak_async(ans)
                        except Exception as e:
                            error_log.swallow(
                                "harness_gui.HarnessGUI._replay_live_for_view", e)
                return
            empty_info = None
            for k, d in buf:
                if k == "empty_answer":
                    empty_info = d if isinstance(d, dict) else {}
            if empty_info is not None:
                for k, d in list(buf):
                    if k in ("stream", "tool_call", "tool_result"):
                        self._apply_view_event(sid, k, d)
                self._apply_view_event(sid, "empty_answer", empty_info)
                return
            base = self._live_base.get(sid)
            msgs = getattr(self, "_chat_msgs", []) or []
            if base is not None and len(msgs) > int(base):
                return           # 本轮已落盘进历史，重放会重复
            for k, d in list(buf):
                if k in ("stream", "tool_call", "tool_result", "you"):
                    self._apply_view_event(sid, k, d)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._replay_live_for_view", e)

    def _begin_turn(self, sid, text, images=None):
        """在指定会话启动一个用户回合（不要求它就是当前查看会话）。"""
        sid = str(sid or "")
        if not sid or sid in self.running_sids or not self.agent.sessions.known(sid):
            return False
        self.running_sids.add(sid)
        self._stopping_sids.discard(sid)
        self._live_buf[sid] = []
        self._live_base.pop(sid, None)
        # 新回合开始：上一轮“未返回正文”的重试按钮失效并收起
        self._empty_tokens.pop(sid, None)
        old_key = self._empty_block_keys.pop(sid, None)
        if old_key:
            self._delete_notice_block(old_key)
        if sid == self._viewed_sid():
            self._chat_follow = True
            self._append_chat_msg(t("you"), text)
            self._show_thinking_placeholder(sid)
        else:
            self._live_record(sid, "you", text)
        self._sync_busy_flag()
        if sid == self._viewed_sid():
            self._update_turn_controls()
        self._refresh_sessions()
        threading.Thread(target=self._worker,
                         args=(text, images or [], sid), daemon=True).start()
        return True

    def _send(self):
        text = self.entry.get("1.0", "end").strip()
        if not text or text == t("entry.placeholder"):
            return
        if self._ui_no_session:
            self._toast(t("toast.pick_session"))
            return
        sid = self._viewed_sid()
        if not sid:
            self._toast(t("toast.pick_session"))
            return
        if getattr(self, "media_var", None) is not None and self.media_var.get():
            self._send_media(text)
            return
        if sid in self._compressing_sids:
            self._toast(t("ctx.compressing"))
            return
        if sid in self.running_sids:
            # 本会话编排进行中：用户指示不打断，排队注入 inbox，下一轮生效
            runner = getattr(self.agent, "runner", None)
            if runner is not None:
                runner.inject_user(text, session_id=sid)
                if sid == self._viewed_sid():
                    self._append_chat_msg(t("you"), text)
                else:
                    self._live_record(sid, "you", text)
                self._toast(t("task.queued"))
            else:
                self._toast(t("busy"), error=True)
            self.entry.delete("1.0", "end")
            return
        if self._maybe_auto_compress(sid):
            # 先整理本会话记忆，完成后再真正发出这条消息
            self._pending_sends[sid] = text
            self.entry.delete("1.0", "end")
            return
        self.entry.delete("1.0", "end")
        # 只把图片作为多模态附件送模型；视频/音频交给媒体芯片展示
        images = [p for p in file_bridge.find_media_paths(self.ws, text)
                  if p.suffix.lower() in file_bridge.IMAGE_EXT]
        self._begin_turn(sid, text, images)

    def _show_stop(self):
        sid = self._viewed_sid()
        stopping = bool(sid) and sid in self._stopping_sids
        try:
            self.stop_btn.set_text(t("chat.stopping") if stopping else t("chat.stop"))
            self.stop_btn.set_enabled(not stopping)
            self.stop_btn.pack(side="right", padx=(0, 6), pady=8)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._show_stop", e)

    def _hide_stop(self):
        try:
            self.stop_btn.pack_forget()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._hide_stop", e)

    def _stop_agent(self):
        sid = self._viewed_sid()
        if not sid or sid not in self.running_sids or sid in self._stopping_sids:
            return
        self._stopping_sids.add(sid)
        # 用户明确停止：丢弃该会话挂起的唤醒，避免收尾后又自动起回合抢跑
        self._wake_pending_sids.discard(sid)
        self._wake_alarm_sids.discard(sid)
        self._pending_auto_sids.discard(sid)
        self.agent.request_stop(sid)
        try:
            self._clear_retry_notices(sid)
            self.stop_btn.set_text(t("chat.stopping"))
            self.stop_btn.set_enabled(False)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._stop_agent", e)
        self._toast(t("chat.stopping"))

    def _toggle_media_mode(self):
        try:
            if self.media_var.get():
                self.media_row.pack(side="top", fill="x",
                                    after=self._tools_frame)
            else:
                self.media_row.pack_forget()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._toggle_media_mode", e)

    # 各类型的推荐步数：图 = SDXL Lightning 的 4 步；视频 = Wan 的 12 步
    MEDIA_DEFAULT_STEPS = {"image": 4, "i2i": 26, "video": 12, "i2v": 12, "audio": 8}

    def _on_media_kind_change(self, event=None):
        """切换图片/视频时把步数带到该类默认值；用户手填过就保持不动。"""
        try:
            kind = self.media_kind.get() or "image"
            cur = self.media_steps.get().strip()
            if cur in ("", "4", "12", "26"):
                self.media_steps.delete(0, "end")
                self.media_steps.insert(0, str(self.MEDIA_DEFAULT_STEPS.get(kind, 4)))
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._on_media_kind_change", e)

    def _send_media(self, text):
        """直接生成：提交一个后台媒体任务（任务页可取消），不经过语言模型。"""
        if self._ui_no_session:
            self._toast(t("toast.pick_session"))
            return
        text = (text or "").strip()
        if not text:
            self._toast(t("media.need_prompt"), error=True)
            return
        kind = self.media_kind.get() or "image"
        try:
            steps = int(self.media_steps.get().strip() or
                        self.MEDIA_DEFAULT_STEPS.get(kind, 4))
        except ValueError:
            steps = self.MEDIA_DEFAULT_STEPS.get(kind, 4)
        try:
            seed = int(self.media_seed.get().strip() or "0") or None
        except ValueError:
            seed = None
        # find_media_paths 图片/视频都会返回；图生视频只认图片
        image = next((p for p in file_bridge.find_media_paths(self.ws, text)
                      if p.suffix.lower() in file_bridge.IMAGE_EXT), None)
        if kind in ("i2v", "i2i") and image is None:
            self._toast(t("media.need_image"), error=True)
            return
        # 生成超时取用户配置（任务页同样可取消）
        try:
            vals = config_store.read_values(self.env_path)
        except Exception:
            vals = {}
        if not media_gen.media_kind_available(kind, str(vals.get("MEDIA_MODEL") or "")):
            self._toast(t("media.need_chroma"), error=True)
            return
        if kind in ("image", "i2i") and "chroma" in str(vals.get("MEDIA_MODEL") or "").lower() and steps < 10:
            steps = 26
        tkey = ("MEDIA_IMAGE_TIMEOUT" if kind in ("image", "i2i")
                else "MEDIA_AUDIO_TIMEOUT" if kind == "audio"
                else "MEDIA_VIDEO_TIMEOUT")
        try:
            timeout = int(vals.get(tkey) or 0)
        except Exception:
            timeout = 0
        try:
            rec = self.agent.submit_media(text, kind=kind, steps=steps, seed=seed,
                                          image=str(image or ""), timeout=timeout,
                                          sleep=not self.running_sids)
        except Exception as e:
            self._toast(f"{type(e).__name__}: {str(e)[:120]}", error=True)
            return
        self.entry.delete("1.0", "end")
        self._append_chat_msg(t("you"), t("media.prefix") + text)
        note = t("media.submitted", id=rec.get("id", ""))
        self._append_chat_msg(t("media.notice_role"), note)
        self._toast(note)
        if rec.get("sleep_skipped"):
            self._toast(t("media.sleep_skipped"))
        elif rec.get("sleep_failed"):
            _e = str(rec.get("sleep_failed") or "")
            if _e == "no_unload_command":
                _e = t("backend.err.no_unload_command")
            self._toast(t("media.sleep_failed", e=_e[:160]), error=True, ms=9000)
        if getattr(self, "_current_tab_key", "") == "tasks":
            self._refresh_tasks()

    def _on_media_event(self, info):
        """媒体任务收尾回调（任务线程）：只投队列，上屏留在主线程。"""
        self.q.put(("media_done", info or {}))

    def _on_backend_event(self, info):
        """后端休眠 / 唤醒回调（后台线程）：投队列，主线程刷新面板。"""
        self.q.put(("backend", info or {}))

    def _update_max_tokens_hint(self, info=None):
        """刷新 Max tokens 下方说明；有服务端上下文数据时一并展示。"""
        lbl = getattr(self, "_max_tokens_hint", None)
        if lbl is None:
            return
        text = t("local.max_tokens_hint")
        ci = info if isinstance(info, dict) else getattr(self, "_local_ctx_info", None)
        if isinstance(ci, dict) and ci.get("ok"):
            try:
                n = int(ci.get("context") or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                text = t("local.max_tokens_ctx", n=n,
                         model=str(ci.get("model") or "-")) + "\n" + text
        try:
            lbl.configure(text=text)
        except Exception as e:
            error_log.swallow("harness_gui._update_max_tokens_hint", e)

    def _media_probe_async(self, which: str):
        """设置页「检测」按钮：主线程读取当前输入，后台探测，结果走队列。

        which: media / video / audio / local / cloud / tts
        """
        _keys = {
            "media": "MEDIA_BASE_URL", "video": "MEDIA_VIDEO_BASE_URL",
            "audio": "MEDIA_AUDIO_BASE_URL", "local": "LOCAL_BASE_URL",
            "cloud": "DATA_BASE_URL", "tts": "TTS_BASE_URL",
        }
        _key_keys = {"local": "LOCAL_API_KEY", "cloud": "DASHSCOPE_API_KEY",
                     "tts": "TTS_API_KEY"}
        key = _keys.get(which, "MEDIA_BASE_URL")
        form = {}
        try:
            for k, v in self.setting_vars.items():
                if (k in _keys.values() or k in _key_keys.values()
                        or (which == "local" and k == "LOCAL_MODEL")):
                    form[k] = str(v.get()).strip() if hasattr(v, "get") else ""
            base = form.get(key, "")
            if not base:
                try:
                    saved = config_store.read_values(self.env_path)
                    base = str(saved.get(key) or "").strip()
                    if not form.get(_key_keys.get(which, ""), "") and which in _key_keys:
                        form[_key_keys[which]] = str(saved.get(_key_keys[which]) or "").strip()
                except Exception as e:
                    error_log.swallow("harness_gui._media_probe_async.saved", e)
            if which == "video" and not base:
                base = form.get("MEDIA_BASE_URL") or ""
            if which == "audio" and not base:
                base = media_gen.ACESTEP_DEFAULT_BASE
        except Exception as e:
            error_log.swallow("harness_gui._media_probe_async.read", e)
            base = ""
        lbl = getattr(self, "_media_probe_labels", {}).get(which)
        if lbl is not None:
            try:
                lbl.configure(text=t("media.probe.running"), fg=MUTED)
            except Exception as e:
                error_log.swallow("harness_gui._media_probe_async.ui", e)
        api_key = form.get(_key_keys.get(which, ""), "") if which in _key_keys else ""

        def _bg():
            try:
                if which == "audio":
                    res = media_gen.probe_acestep(base)
                elif which in ("local", "cloud", "tts"):
                    res = _backends.probe_openai(
                        base, api_key,
                        need_models=(which == "local"),
                        chat_only=(which in ("local", "cloud")))
                    if which == "local" and isinstance(res, dict) and res.get("ok"):
                        try:
                            _ci = _backends.probe_local_context(
                                base, str(form.get("LOCAL_MODEL") or ""), api_key)
                            if isinstance(_ci, dict) and _ci.get("ok"):
                                res = dict(res)
                                res["context"] = _ci
                        except Exception as e:
                            error_log.swallow(
                                "harness_gui._media_probe_async.local_context", e)
                else:
                    res = media_gen.probe_media(base)
            except Exception as e:
                res = {"ok": False, "kind": "", "detail": f"{type(e).__name__}: {str(e)[:120]}"}
            try:
                self.q.put(("media_probe", (which, res if isinstance(res, dict) else {})))
            except Exception as e:
                error_log.swallow("harness_gui._media_probe_async.q", e)

        threading.Thread(target=_bg, daemon=True).start()

    def _refresh_combo_async(self, key: str):
        """可编辑下拉的候选异步刷新（ComfyUI 模型/嗓音/服务端模型列表/官方视频模型名）。"""
        def _bg():
            try:
                vals = {}
                try:
                    vals = config_store.read_values(self.env_path)
                except Exception as e:
                    error_log.swallow("harness_gui._refresh_combo_async.read", e)
                if key == "MEDIA_MODEL":
                    names = _backends.comfy_model_names(vals)
                elif key == "MEDIA_VIDEO_MODEL" or key == "MEDIA_I2V_MODEL":
                    names = list(media_gen._VIDEO_MODEL_FILES.keys())
                elif key == "MEDIA_VIDEO_CLIP":
                    names = _backends.comfy_dir_names(vals, ("text_encoders",))
                elif key == "MEDIA_VIDEO_VAE":
                    names = _backends.comfy_dir_names(vals, ("vae",))
                elif key == "LOCAL_MODEL":
                    res = _backends.probe_openai(
                        vals.get("LOCAL_BASE_URL") or "",
                        vals.get("LOCAL_API_KEY") or "", need_models=True, chat_only=True)
                    names = list(res.get("models") or [])
                elif key == "DATA_MODEL":
                    res = _backends.probe_openai(
                        vals.get("DATA_BASE_URL") or "",
                        vals.get("DASHSCOPE_API_KEY") or "", need_models=False,
                        chat_only=True)
                    names = list(res.get("models") or [])
                elif key == "TTS_MODEL":
                    res = _backends.probe_openai(
                        vals.get("TTS_BASE_URL") or "",
                        vals.get("TTS_API_KEY") or "", need_models=False)
                    names = list(res.get("models") or [])
                elif key == "TTS_SPEECH_MODEL":
                    eng = str(vals.get("TTS_SPEECH_ENGINE") or "").strip().lower()
                    names = [str(m.get("name") or "") for m in _backends.speech_models(vals)
                             if m.get("name") and (not eng or
                                                   str(m.get("engine") or "").lower() == eng
                                                   or not m.get("engine"))]
                elif key == "TTS_PIPER_MODEL":
                    names = [str(m.get("path") or "") for m in _backends.speech_models(vals)
                             if m.get("fmt") == "onnx" and m.get("path")]
                elif key == "TTS_SAY_VOICE":
                    names = [str(v.get("name")) for v in _backends.say_voices()
                             if v.get("name")]
                else:
                    names = []
                names = [x for x in names if x]
                self.q.put(("combo_values", (key, list(names or []))))
            except Exception as e:
                error_log.swallow("harness_gui._refresh_combo_async", e)
        threading.Thread(target=_bg, daemon=True).start()

    def _refresh_tts_probe_async(self):
        """后台探测语音后端：auto 首选/可用 + 各显式引擎就绪状态，结果走主线程队列。"""
        # 表单里未保存的 TTS_* 值在主线程先收集（候选探测/试听都用它覆盖已保存配置）
        try:
            form = {k: str(v.get()) for k, v in self.setting_vars.items()
                    if k.startswith("TTS_") and hasattr(v, "get")}
        except Exception as e:
            error_log.swallow("harness_gui._refresh_tts_probe_async.form", e)
            form = {}

        def _probe_bg():
            try:
                import tts as _tts
                _vals = config_store.read_values(self.env_path)
                _eff = _tts.merge_form_cfg(_vals, form)
                _primary, _avail = _tts.resolve_backend(_eff, refresh=True)
                _txt = t("tts.auto_probe_ready", primary=_primary or "-",
                         avail=", ".join(_avail) or "-")
                if not _avail:
                    _txt += "\n" + t("tts.auto_probe_none")
                _engines = {}
                for _name in ("openai", "speech", "piper", "say", "sapi", "espeak"):
                    _ok, _reason = _tts.probe_engine(_name, _eff)
                    _engines[_name] = {"ok": bool(_ok), "reason": str(_reason or "")}
            except Exception as e:
                error_log.swallow("harness_gui._tts_probe", e)
                return
            try:
                self.q.put(("tts_probe", _txt))
                self.q.put(("tts_engine_probe", _engines))
            except Exception as e:
                error_log.swallow("harness_gui._tts_probe_q", e)
        threading.Thread(target=_probe_bg, daemon=True).start()

    def _tts_preview_toggle(self):
        """设置 → 语音「试听」：用当前表单值合成一句示例并播放；再点即停止。"""
        if getattr(self, "_tts_previewing", False):
            self._tts_previewing = False
            self._stop_tts(quiet=True)
            try:
                self._tts_preview_btn.set_text(t("tts.preview"))
                self._tts_preview_label.configure(text=t("tts.preview.stopped"), fg=MUTED)
            except Exception as e:
                error_log.swallow("harness_gui._tts_preview_toggle.stop", e)
            return
        try:
            saved = config_store.read_values(self.env_path)
        except Exception:
            saved = {}
        form = {k: str(v.get()) for k, v in self.setting_vars.items()
                if k.startswith("TTS_") and hasattr(v, "get")}
        cfg = tts.merge_form_cfg(saved, form)
        eng = str(cfg.get("TTS_ENGINE") or "auto").strip().lower()
        if eng == "cosyvoice":
            eng = "speech"
            cfg["TTS_ENGINE"] = "speech"
        if eng == "off":
            self._toast(t("tts.disabled"), error=True)
            return
        text = t("tts.preview_text")
        try:
            self._tts_preview_btn.set_text(t("tts.preview_stop"))
            self._tts_preview_label.configure(text=t("tts.speaking"), fg=MUTED)
        except Exception as e:
            error_log.swallow("harness_gui._tts_preview_toggle.start", e)
        self._stop_tts(quiet=True)
        self._tts_gen = getattr(self, "_tts_gen", 0) + 1
        gen = self._tts_gen
        self._tts_previewing = True
        cache = self.ws.parent / "tts_cache"

        def worker():
            try:
                path, used = tts.synthesize_with_backend(text, cfg, cache)
                if gen != self._tts_gen:
                    return
                proc = tts.play_audio(path)
                self._tts_proc = proc
                self.q.put(("tts_preview", ("playing", gen, used)))
                rc = proc.wait()
                if gen != self._tts_gen:
                    return
                if rc == 0:
                    self.q.put(("tts_preview", ("done", gen, used)))
                else:
                    self.q.put(("tts_preview", ("error", gen, f"player rc={rc}")))
            except Exception as e:
                if gen == self._tts_gen:
                    self.q.put(("tts_preview", ("error", gen, str(e))))

        threading.Thread(target=worker, daemon=True).start()

    def _speak_async(self, text):
        """点击「朗读」/ 自动朗读：后台合成，主线程播放；可随时停止。"""
        try:
            vals = config_store.read_values(self.env_path)
        except Exception:
            vals = {}
        eng_now = str(vals.get("TTS_ENGINE") or "auto").lower()
        if eng_now == "cosyvoice":     # 旧配置兼容
            eng_now = "speech"
        if eng_now not in ("auto", "speech", "openai", "piper", "say", "sapi", "espeak"):
            self._toast(t("tts.disabled"), error=True)
            return
        if not tts.clean_text(text, 10):
            return
        self._stop_tts(quiet=True)
        self._tts_gen = getattr(self, "_tts_gen", 0) + 1
        gen = self._tts_gen
        cache = self.ws.parent / "tts_cache"
        self._toast(t("tts.speaking"))
        try:
            self.tts_stop_btn.set_enabled(True)
            self.tts_stop_btn.pack(side="right", padx=(0, 8), pady=8)
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._speak_async", e)

        def worker():
            try:
                path = tts.synthesize(text, vals, cache)
                if gen != self._tts_gen:
                    return
                proc = tts.play_audio(path)
                self._tts_proc = proc
                self.q.put(("tts_state", ("playing", gen)))
                rc = proc.wait()
                if rc == 0:
                    self.q.put(("tts_state", ("done", gen)))
                else:
                    self.q.put(("tts_error", (f"player rc={rc}", gen)))
            except Exception as e:
                self.q.put(("tts_error", (str(e), gen)))

        threading.Thread(target=worker, daemon=True).start()

    def _stop_tts(self, quiet=False):
        """打断当前合成/播放；quiet=True 用于开始新一段前静默切换。"""
        self._tts_gen = getattr(self, "_tts_gen", 0) + 1
        proc = getattr(self, "_tts_proc", None)
        if proc is not None:
            try:
                proc.terminate()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._stop_tts", e)
            self._tts_proc = None
        try:
            self.tts_stop_btn.pack_forget()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._stop_tts", e)
        if not quiet:
            self._toast(t("tts.stop"))

    def _worker(self, text, images=None, sid=None):
        sid = str(sid or self._viewed_sid())
        def progress(s):
            self.q.put(("log", s))
        def put(kind, data):
            self.q.put((kind, (sid, data)))
        def on_token(s):
            put("stream", s)
        def on_tool(name, args, call_id=""):
            put("tool_call", (name, args, call_id))
        def on_tool_result(name, content, call_id=""):
            put("tool_result", (name, content, call_id))
        def on_round(base=None):
            self.q.put(("round", (sid, int(base) if base is not None else 0)))
        def on_retry(info):
            put("backend_retry", info or {})
        empty_info = {}
        def on_empty_response(info):
            empty_info.clear()
            empty_info.update(info or {})
        try:
            ans = self.agent.chat(text, on_progress=progress, images=images,
                                  on_token=on_token, on_tool=on_tool,
                                  on_tool_result=on_tool_result,
                                  session_id=sid, on_round=on_round,
                                  on_retry=on_retry,
                                  on_empty_response=on_empty_response)
            if str(ans or "").strip():
                put("answer", ans)
            else:
                put("empty_answer", dict(empty_info))
        except ChatCancelled:
            put("answer", t("chat.stopped"))
        except Exception as e:
            error_log.report_error(
                "chat", "run", e, level="error",
                session_id=sid,
                user_visible=True)
            put("answer", f"[error] {type(e).__name__}: {str(e)[:200]}")
        finally:
            self.q.put(("done", sid))

    def _retry_worker(self, sid=None):
        sid = str(sid or self._viewed_sid())
        def progress(s):
            self.q.put(("log", s))
        def put(kind, data):
            self.q.put((kind, (sid, data)))
        def on_token(s):
            put("stream", s)
        def on_tool(name, args, call_id=""):
            put("tool_call", (name, args, call_id))
        def on_tool_result(name, content, call_id=""):
            put("tool_result", (name, content, call_id))
        def on_round(base=None):
            self.q.put(("round", (sid, int(base) if base is not None else 0)))
        def on_retry(info):
            put("backend_retry", info or {})
        empty_info = {}
        def on_empty_response(info):
            empty_info.clear()
            empty_info.update(info or {})
        try:
            retry_fn = getattr(self.agent, "retry_last", None)
            if retry_fn is None:
                raise RuntimeError("retry_last unavailable")
            ans = retry_fn(on_progress=progress, on_token=on_token,
                           on_tool=on_tool, on_tool_result=on_tool_result,
                           session_id=sid, on_round=on_round,
                           on_retry=on_retry,
                           on_empty_response=on_empty_response)
            if str(ans or "").strip():
                put("answer", ans)
            else:
                put("empty_answer", dict(empty_info))
        except ChatCancelled:
            put("answer", t("chat.stopped"))
        except Exception as e:
            error_log.report_error(
                "chat", "retry", e, level="error",
                session_id=sid,
                user_visible=True)
            put("answer", f"[error] {type(e).__name__}: {str(e)[:200]}")
        finally:
            self.q.put(("done", sid))

    def _on_agent_wake(self, run_id):
        """TaskRunner 在任务线程回调：只投队列，处理留在主线程。"""
        self.q.put(("wake", run_id))

    def _start_auto_turn(self, sid=None):
        """指定会话（默认当前查看会话）有后台结果且空闲：自动起一轮汇总。"""
        sid = str(sid or self._viewed_sid())
        if not sid or not self.agent.sessions.known(sid):
            sid = self._viewed_sid()
        if not sid:
            return
        runner = getattr(self.agent, "runner", None)
        if runner is None or not runner.has_inbox_for(sid):
            self._wake_pending_sids.discard(sid)
            self._wake_alarm_sids.discard(sid)
            return
        if sid in self.running_sids:
            self._wake_pending_sids.add(sid)
            return
        # 本地模型正为媒体任务休眠：先延后汇总，等媒体收尾唤醒后再补跑
        try:
            if getattr(self.agent, "is_llm_sleeping", lambda: False)():
                self._wake_pending_sids.add(sid)
                return
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._start_auto_turn", e)
        if self._maybe_auto_compress(sid):
            self._pending_auto_sids.add(sid)
            return
        self.running_sids.add(sid)
        self._stopping_sids.discard(sid)
        self._live_buf[sid] = []
        self._live_base.pop(sid, None)
        self._sync_busy_flag()
        is_alarm = sid in self._wake_alarm_sids
        self._wake_alarm_sids.discard(sid)
        self._wake_pending_sids.discard(sid)
        if sid == self._viewed_sid():
            self._update_turn_controls()
            self._toast(t("alarm.wake") if is_alarm else t("task.auto_wake"))
        self._refresh_sessions()
        threading.Thread(target=self._auto_worker, args=(sid,), daemon=True).start()

    def _auto_worker(self, sid=None):
        sid = str(sid or self._viewed_sid())
        def progress(s):
            self.q.put(("log", s))
        def put(kind, data):
            self.q.put((kind, (sid, data)))
        def on_token(s):
            put("stream", s)
        def on_tool(name, args, call_id=""):
            put("tool_call", (name, args, call_id))
        def on_tool_result(name, content, call_id=""):
            put("tool_result", (name, content, call_id))
        def on_round(base=None):
            self.q.put(("round", (sid, int(base) if base is not None else 0)))
        empty_info = {}
        def on_empty_response(info):
            empty_info.clear()
            empty_info.update(info or {})
        try:
            ans = self.agent.resume_from_inbox(
                on_progress=progress, on_token=on_token, on_tool=on_tool,
                on_tool_result=on_tool_result, session_id=sid,
                on_round=on_round,
                on_empty_response=on_empty_response)
            if str(ans or "").strip():
                put("answer", ans)
            elif empty_info:
                put("empty_answer", dict(empty_info))
        except ChatCancelled:
            put("answer", t("chat.stopped"))
        except Exception as e:
            error_log.report_error(
                "chat", "auto_turn", e, level="error",
                session_id=sid,
                user_visible=True)
            put("answer", f"[error] {type(e).__name__}: {str(e)[:200]}")
        finally:
            self.q.put(("done", sid))

    # ---------------- 关窗 / 转后台 / 真正退出 ----------------
    def _close_to_background_enabled(self) -> bool:
        try:
            vals = config_store.read_values(self.env_path)
        except Exception:
            vals = {}
        return config_store.close_to_background(vals)

    def enter_background(self):
        """关窗但进程留在后台：隐藏窗口，后台任务/自动唤醒/看门狗继续工作。"""
        if getattr(self, "_background", False) or getattr(self, "_quitting", False):
            return
        self._background = True
        try:
            self.root.withdraw()
        except Exception as e:
            error_log.swallow("harness_gui.enter_background", e)
        try:
            self.agent.audit.log("app.background", actor="user", data={})
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI.enter_background", e)

    def reopen_from_background(self):
        """从后台恢复窗口（点 Dock 图标 / 再次启动应用触发）。"""
        if getattr(self, "_quitting", False):
            return
        self._background = False
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self._refresh_sessions()
            self._render_audit()
            self._update_ctx_status()
        except Exception as e:
            error_log.swallow("harness_gui.reopen_from_background", e)

    def on_window_close(self):
        """关闭窗口（红叉 / Cmd+W）：按设置转后台或真正退出。"""
        if getattr(self, "_quitting", False):
            return
        if self._close_to_background_enabled():
            self.enter_background()
        else:
            self.request_quit(ask=True)

    def _has_active_work(self) -> tuple[bool, int]:
        """是否还有进行中的对话/后台任务（退出前确认用）。"""
        n = 0
        try:
            runner = getattr(self.agent, "runner", None)
            if runner is not None:
                # 待触发闹钟不算「进行中的工作」：退出确认不该因为它弹窗
                n = sum(1 for r in runner.list_runs(limit=200)
                        if r.get("status") in ("pending", "running")
                        and r.get("kind") != "alarm")
        except Exception:
            n = 0
        return (bool(self.running_sids) or bool(self.busy) or n > 0), n

    def request_quit(self, ask: bool = True):
        """真正退出（Cmd+Q / 菜单退出 / 关闭且未开转后台）。"""
        if getattr(self, "_quitting", False):
            return
        if ask:
            active, n = self._has_active_work()
            if active:
                try:
                    ok = messagebox.askyesno(
                        t("app.quit_confirm_title"),
                        t("app.quit_confirm_body", n=n),
                        parent=self.root)
                except Exception:
                    ok = False
                if not ok:
                    return
        self._quitting = True
        self._background = False
        try:
            self.root.withdraw()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI.request_quit", e)
        self._teardown_and_destroy()

    def _teardown_and_destroy(self):
        # 退出前：停朗读、杀 MCP 进程组、取消/杀后台任务、冲刷日志与锁
        try:
            self._stop_tts(quiet=True)
        except Exception as e:
            error_log.swallow("harness_gui.quit", e)
        try:
            self.agent.audit.log("app.quit", actor="user", data={})
        except Exception as e:
            error_log.swallow("harness_gui.quit", e)
        try:
            self.agent.shutdown()
        except Exception as e:
            error_log.swallow("harness_gui.quit", e)
        try:
            error_log.flush_swallowed()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._teardown_and_destroy", e)
        lock = getattr(self, "instance_lock", None)
        if lock is not None:
            try:
                lock.release()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._teardown_and_destroy", e)
        try:
            self._cancel_after_jobs()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._teardown_and_destroy.jobs", e)
        try:
            self.root.destroy()
        except Exception as e:
            error_log.swallow("harness_gui.HarnessGUI._teardown_and_destroy", e)

    def _poll(self, once: bool = False):
        self._poll_job = None
        if getattr(self, "_quitting", False):
            return
        self._poll_tick = getattr(self, "_poll_tick", 0) + 1
        bg = bool(getattr(self, "_background", False))
        # 单实例：后启动的实例留下「显示窗口」请求 → 隐藏中的实例自己回来（约 0.5s 内）
        if self._poll_tick % 5 == 0:
            lock = getattr(self, "instance_lock", None)
            if lock is not None and lock.consume_show_request():
                self.reopen_from_background()
                bg = False
        # 每 5 秒检查系统深浅色（约 50 次 × 100ms），未手动覆盖时自动跟随
        if not bg and not self.busy and self._poll_tick % 50 == 0:
            self._check_system_theme()
        if not bg and self._poll_tick % 20 == 0:
            self._refresh_sessions()
        # 「任务」页自动轮询（约 1s 一次，内容没变不重建）——不需要手动点刷新
        if not bg and self._poll_tick % 10 == 0 and \
                getattr(self, "_current_tab_key", "") == "tasks":
            try:
                self._refresh_tasks()
            except Exception as e:
                error_log.swallow("harness_gui.HarnessGUI._poll", e)
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._on_log_line(str(payload or ""))
                elif kind in ("stream", "tool_call", "tool_result", "answer",
                              "empty_answer", "backend_retry"):
                    # 多会话并发：事件带会话 id；当前查看的会话实时上屏，其它会话进缓冲
                    try:
                        sid, data = payload
                    except Exception:
                        sid, data = self._viewed_sid(), payload
                    sid = str(sid or self._viewed_sid())
                    self._live_record(sid, kind, data)
                    if sid == self._viewed_sid():
                        # 历史分批渲染期间先缓冲，渲染完成由 _replay_live_for_view 统一补画
                        if not getattr(self, "_chat_loading", False):
                            self._apply_view_event(sid, kind, data)
                    elif kind in ("answer", "empty_answer"):
                        self._unread_sids.add(sid)
                elif kind == "round":
                    try:
                        sid, base = payload
                    except Exception:
                        sid, base = self._viewed_sid(), 0
                    sid = str(sid or self._viewed_sid())
                    self._live_buf[sid] = []
                    self._live_base[sid] = int(base or 0)
                elif kind == "ctx_progress":
                    try:
                        sid, i, n = payload
                    except Exception:
                        sid, i, n = self._viewed_sid(), 0, 0
                    if sid == self._viewed_sid():
                        try:
                            self.ctx_compress_btn.set_text(t("ctx.progress", i=i, n=n))
                        except Exception as e:
                            error_log.swallow("harness_gui.HarnessGUI._poll", e)
                elif kind == "ctx_done":
                    try:
                        sid, res = payload
                    except Exception:
                        sid, res = self._viewed_sid(), payload
                    sid = str(sid or self._viewed_sid())
                    res = res or {}
                    self._compressing_sids.discard(sid)
                    self._sync_busy_flag()
                    viewed_now = self._viewed_sid()
                    if sid == viewed_now:
                        try:
                            self.ctx_compress_btn.set_enabled(True)
                            self.ctx_compress_btn.set_text(t("ctx.compress"))
                        except Exception as e:
                            error_log.swallow("harness_gui.HarnessGUI._poll", e)
                    if res.get("ok"):
                        if sid == viewed_now:
                            self._ctx_chat_status("ctx.chat_done")
                            self._toast(t("ctx.compress_done", n=res.get("folded", 0)))
                            self._update_ctx_status()
                    elif res.get("reason") == "nothing_to_compress":
                        if sid == viewed_now:
                            self._ctx_chat_status("ctx.chat_nothing")
                            self._toast(t("ctx.nothing"))
                    else:
                        if sid == viewed_now:
                            self._ctx_chat_status("ctx.chat_failed")
                            self._toast(t("ctx.fail", e=str(res.get("reason", ""))[:120]),
                                        error=True)
                    if sid in self._pending_sends:
                        pending = self._pending_sends.pop(sid)
                        if pending:
                            if sid == self._viewed_sid():
                                self.entry.delete("1.0", "end")
                                self.entry.insert("1.0", pending)
                                self._send()
                            else:
                                images = file_bridge.find_media_paths(self.ws, pending)
                                self._begin_turn(sid, pending, images)
                    elif sid in self._pending_auto_sids:
                        self._pending_auto_sids.discard(sid)
                        self._start_auto_turn(sid)
                    if sid == viewed_now:
                        self._update_turn_controls()
                elif kind == "audit_verified":
                    try:
                        payload = payload if isinstance(payload, tuple) and len(payload) == 2 else (None, {})
                        gen, v = payload
                        if gen == getattr(self, "_audit_verify_gen", None):
                            self._apply_audit_verify(v if isinstance(v, dict) else {})
                            pending = getattr(self, "_audit_verify_pending", None)
                            if pending and pending[0] == gen and pending[1] is not None:
                                self._audit_verify_cache = (pending[1], v if isinstance(v, dict) else {})
                                self._audit_verify_pending = None
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.audit_verified", e)
                elif kind == "ctx_detected":
                    try:
                        self._apply_ctx_detection(payload or {})
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.ctx_detected", e)
                elif kind == "tts_probe":
                    try:
                        self._tts_probe_label.configure(text=str(payload or ""))
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.tts_probe", e)
                elif kind == "tts_engine_probe":
                    labels = getattr(self, "_tts_engine_labels", {})
                    for _name, _info in (payload or {}).items():
                        _lbl = labels.get(_name)
                        if _lbl is None:
                            continue
                        try:
                            _info = _info or {}
                            if _info.get("ok"):
                                _lbl.configure(text=t("tts.probe.ready"), fg=CYAN_DARK)
                            else:
                                _key = str(_info.get("reason") or "tts.probe.reason.unknown")
                                _lbl.configure(text=t("tts.probe.not_ready",
                                                      reason=t(_key)), fg=WARN_FG)
                        except Exception as e:
                            error_log.swallow("harness_gui._poll.tts_engine_probe", e)
                elif kind == "media_probe":
                    try:
                        _which, _res = payload
                        _lbl = getattr(self, "_media_probe_labels", {}).get(_which)
                        if _lbl is not None:
                            _res = _res or {}
                            if _res.get("ok"):
                                if _which == "audio":
                                    _txt = t("media.probe.ok.acestep")
                                elif _which in ("local", "cloud", "tts"):
                                    _models = list(_res.get("models") or [])
                                    _detail = str(_res.get("detail") or "")
                                    if _models:
                                        _txt = t("model.probe.ok.models", n=len(_models))
                                        _tk = {"local": "LOCAL_MODEL", "cloud": "DATA_MODEL",
                                               "tts": "TTS_MODEL"}.get(_which)
                                        _w = self.setting_entries.get(_tk or "")
                                        if _w is not None and hasattr(_w, "configure"):
                                            _w.configure(values=_models)
                                    elif _detail == "auth":
                                        _txt = t("model.probe.ok.auth")
                                    else:
                                        _txt = t("model.probe.ok.http")
                                elif _res.get("kind") == "comfyui":
                                    _ver = str(_res.get("detail") or "")
                                    _txt = t("media.probe.ok.comfyui")
                                    if _ver:
                                        _txt += f" ({_ver})"
                                else:
                                    _txt = t("media.probe.ok.openai")
                                _lbl.configure(text=_txt, fg=CYAN_DARK)
                                if _which == "local":
                                    _ci = _res.get("context")
                                    if isinstance(_ci, dict) and _ci.get("ok"):
                                        self._apply_ctx_detection(_ci)
                                    else:
                                        self._local_ctx_info = None
                                        self._update_max_tokens_hint()
                                        self._apply_ctx_detection({}, clear=True)
                            else:
                                _lbl.configure(text=t("media.probe.fail",
                                                      detail=str(_res.get("detail") or "")[:120]),
                                               fg=WARN_FG)
                                if _which == "local":
                                    self._local_ctx_info = None
                                    self._update_max_tokens_hint()
                                    self._apply_ctx_detection({}, clear=True)
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.media_probe", e)
                elif kind == "combo_values":
                    try:
                        _key, _values = payload
                        _w = self.setting_entries.get(str(_key))
                        if _w is not None and hasattr(_w, "configure") and _values:
                            _w.configure(values=list(_values))
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.combo_values", e)
                elif kind == "tts_state":
                    state, gen = payload
                    if gen == getattr(self, "_tts_gen", 0):
                        if state == "playing":
                            self._toast(t("tts.playing"))
                        else:
                            self._tts_proc = None
                            try:
                                self.tts_stop_btn.pack_forget()
                            except Exception as e:
                                error_log.swallow("harness_gui.HarnessGUI._poll", e)
                elif kind == "tts_error":
                    msg, gen = payload
                    if gen == getattr(self, "_tts_gen", 0):
                        try:
                            self.tts_stop_btn.pack_forget()
                        except Exception as e:
                            error_log.swallow("harness_gui.HarnessGUI._poll", e)
                        self._toast(f"{t('tts.failed')}: {str(msg)[:160]}", error=True)
                elif kind == "tts_preview":
                    try:
                        state, gen, extra = payload
                    except Exception:
                        state, gen, extra = "", -1, ""
                    if gen == getattr(self, "_tts_gen", 0):
                        if state == "playing":
                            try:
                                self._tts_preview_label.configure(
                                    text=t("tts.preview.playing", backend=extra),
                                    fg=CYAN_DARK)
                            except Exception as e:
                                error_log.swallow("harness_gui._poll.tts_preview", e)
                        else:
                            self._tts_previewing = False
                            try:
                                self._tts_preview_btn.set_text(t("tts.preview"))
                                self._tts_proc = None
                            except Exception as e:
                                error_log.swallow("harness_gui._poll.tts_preview", e)
                            try:
                                if state == "done":
                                    self._tts_preview_label.configure(
                                        text=t("tts.preview.done", backend=extra), fg=MUTED)
                                else:
                                    self._tts_preview_label.configure(
                                        text=f"{t('tts.failed')}: {str(extra)[:120]}",
                                        fg=WARN_FG)
                            except Exception as e:
                                error_log.swallow("harness_gui._poll.tts_preview", e)
                elif kind == "backend_ui":
                    payload = payload or ()
                    act = payload[0] if payload else ""
                    if act == "probe":
                        self._backend_probing = False
                        self._render_backends(payload[1] if len(payload) > 1 else [])
                        self._render_guide(payload[2] if len(payload) > 2 else [])
                    elif act == "done":
                        _, action, name, res = payload
                        res = res or {}
                        if not res.get("ok"):
                            err = str(res.get("error", ""))
                            if err in ("no_stop_command", "no_start_command",
                                       "start_timeout", "stop_timeout",
                                       "pid_identity_unknown"):
                                err = t(f"backend.err.{err}")
                            self._toast(t("backend.fail", e=err[:160]),
                                        error=True)
                        elif action == "start":
                            self._toast(t("backend.started"))
                            if name == "comfyui":
                                self._open_backend_ui("comfyui")
                        elif action == "stop":
                            self._toast(t("backend.stopped"))
                        else:
                            self._toast(t("backend.freed_llm") if name == "llm"
                                        else t("backend.freed"))
                        self._refresh_backends(silent=True)
                elif kind == "backend":
                    info = payload or {}
                    if info.get("action") == "sleep":
                        if not info.get("ok"):
                            _e = str(info.get("error") or "")
                            if _e == "no_unload_command":
                                _e = t("backend.err.no_unload_command")
                            self._toast(t("media.sleep_failed", e=_e[:160]),
                                        error=True, ms=9000)
                    elif info.get("action") == "wake":
                        early = bool(info.get("early"))
                        if early:
                            self._toast(t("backend.wake.early"))
                        elif info.get("ok"):
                            self._toast(t("backend.wake.ok"))
                        else:
                            e = str(info.get("error") or "")
                            if e == "backends.wake.llm_not_running":
                                self._toast(t("backend.wake.llm_off"), error=True)
                            else:
                                self._toast(t("backend.wake.fail", e=e[:120]),
                                            error=True)
                        # 唤醒完成：若收件箱有被延后的后台结果，按会话补跑自动汇总
                        if early or info.get("ok"):
                            try:
                                runner = getattr(self.agent, "runner", None)
                                todo = set(self._wake_pending_sids)
                                if runner is not None and runner.has_inbox():
                                    for rid, s in runner.inbox_run_sessions():
                                        if rid == "user":
                                            continue
                                        if s and self.agent.sessions.known(s):
                                            todo.add(s)
                                self._wake_pending_sids.clear()
                                for s in todo:
                                    self._start_auto_turn(s)
                            except Exception as e:
                                error_log.swallow("harness_gui._poll.backend", e)
                    self._refresh_backends(silent=True)
                elif kind == "media_done":
                    info = payload or {}
                    m_sid = str(info.get("session") or "")
                    viewed = self._viewed_sid() or ""
                    if m_sid in ("", viewed):
                        role = "agent" if info.get("ok") else t("media.notice_role")
                        self._append_chat_msg(role, info.get("text", ""))
                    else:
                        if self.agent.sessions.known(m_sid):
                            self._unread_sids.add(m_sid)
                        self._toast(t("media.done_other"))
                    if getattr(self, "_current_tab_key", "") == "tasks":
                        self._refresh_tasks()
                elif kind == "confirm_exec":
                    try:
                        ck, cdetail, cev, cbox, csid = payload
                    except Exception:
                        ck, cdetail, cev = payload[:3]
                        cbox, csid = None, ""
                    self._show_exec_confirm(ck, cdetail, cev,
                                            session_id=csid, box=cbox)
                elif kind == "choice":
                    try:
                        cq, copts, cev, cbox = payload
                    except Exception:
                        cq, copts, cev = payload[:3]
                        cbox = None
                    self._show_choice(cq, copts, cev, box=cbox)
                elif kind == "wake":
                    # 后台任务完成/闹钟到点：按发起会话唤醒自动回合（可后台并发）
                    sid = self._viewed_sid()
                    try:
                        rec = (self.agent.runner.detail(payload)
                               if payload else None)
                        if rec:
                            sid = str(rec.get("session_id") or sid)
                            if rec.get("kind") == "alarm":
                                self._wake_alarm_sids.add(sid)
                    except Exception as e:
                        error_log.swallow("harness_gui.HarnessGUI._poll.wake", e)
                    if sid and not self.agent.sessions.known(sid):
                        sid = self._viewed_sid()
                        self._wake_alarm_sids.discard(sid)
                    if sid in self.running_sids:
                        self._wake_pending_sids.add(sid)
                    else:
                        self._start_auto_turn(sid)
                elif kind == "done":
                    sid = str(payload or "") or self._viewed_sid()
                    was_stopping = sid in self._stopping_sids
                    self.running_sids.discard(sid)
                    self._stopping_sids.discard(sid)
                    self._live_buf.pop(sid, None)
                    self._live_base.pop(sid, None)
                    viewed = self._viewed_sid()
                    if sid and sid == viewed:
                        self._clear_stream_bubbles()
                        self._unread_sids.discard(sid)
                        self._render_audit()
                        self._update_ctx_status()
                        self._update_turn_controls()
                        if getattr(self, "_current_tab_key", "") == "tasks":
                            self._refresh_tasks()
                    elif sid:
                        self._unread_sids.add(sid)
                    self._sync_busy_flag()
                    self._refresh_sessions()
                    if getattr(self, "_mcp_dirty", False) and not self.running_sids:
                        self._after_mcp_change()   # 都结束后再重建工具
                    if getattr(self, "_dsh_dirty", False) and not self.running_sids:
                        self._after_dsh_change()
                    if sid in self._wake_pending_sids:
                        self._wake_pending_sids.discard(sid)
                        if was_stopping:
                            self._wake_alarm_sids.discard(sid)
                        else:
                            self._start_auto_turn(sid)
                    elif not was_stopping:
                        # 回合刚结束时的收件箱兜底（如注入的用户指示/结果恰好在收口瞬间到达）
                        try:
                            runner = getattr(self.agent, "runner", None)
                            if (runner is not None and sid
                                    and runner.has_inbox_for(sid)):
                                self._start_auto_turn(sid)
                        except Exception as e:
                            error_log.swallow("harness_gui.HarnessGUI._poll.done", e)
                elif kind == "update_checked":
                    try:
                        self._update_checking = False
                        res = payload if isinstance(payload, dict) else {}
                        info = res.get("current")
                        if isinstance(info, dict):
                            self._update_info = info
                        self._update_statuses = res.get("channels") or {}
                        self._render_update_status()
                        then_install = bool(getattr(self, "_update_then_install", False))
                        self._update_then_install = False
                        fatal = str(res.get("error") or "")
                        # 整体检查失败（没有拿到任何分支结果）时绝不再次触发安装检查，
                        # 避免 then_install 在持续异常时形成重试循环。
                        if then_install and self._update_statuses and not fatal:
                            self._install_update()
                        elif fatal:
                            self._toast(t("update.err.with_detail",
                                          base=t("update.err.unknown"),
                                          detail=fatal[:160]), error=True)
                        elif any(not (st or {}).get("error")
                                 for st in self._update_statuses.values()):
                            self._toast(t("update.checked"))
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.update_checked", e)
                elif kind == "update_progress":
                    try:
                        if getattr(self, "_update_progress_win", None) is not None:
                            pct = int(payload)
                            lbl = getattr(self, "_update_progress_lbl", None)
                            bar = getattr(self, "_update_progress_bar", None)
                            if pct == -2:
                                if lbl is not None:
                                    lbl.configure(text=t("update.verifying"))
                            elif pct >= 0:
                                if bar is not None:
                                    bar["value"] = max(0, min(100, pct))
                                if lbl is not None:
                                    lbl.configure(text=t("update.downloading", pct=pct)
                                                  if pct < 100 else t("update.verifying"))
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.update_progress", e)
                elif kind == "update_phase":
                    try:
                        if payload == "launching" and getattr(self, "_update_progress_win", None) is not None:
                            self._update_launched = True
                            lbl = getattr(self, "_update_progress_lbl", None)
                            bar = getattr(self, "_update_progress_bar", None)
                            btn = getattr(self, "_update_cancel_btn", None)
                            if lbl is not None:
                                lbl.configure(text=t("update.launching"))
                            if bar is not None:
                                bar["value"] = 100
                            if btn is not None:
                                btn.set_enabled(False)
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.update_phase", e)
                elif kind == "update_ready":
                    try:
                        self._update_launched = True
                        self._close_update_progress()
                        self.request_quit(ask=False)
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.update_ready", e)
                elif kind == "update_error":
                    try:
                        exc = payload
                        was_cancelled = bool(getattr(self, "_update_cancel", None) is not None
                                             and self._update_cancel.is_set())
                        if not (getattr(self, "_update_progress_win", None) is None and was_cancelled):
                            self._close_update_progress()
                            if isinstance(exc, updater.UpdateError) and exc.code == "cancelled":
                                self._toast(t("update.err.cancelled"))
                            else:
                                messagebox.showerror(t("update.error_title"),
                                                     self._format_update_exception(exc),
                                                     parent=self.root)
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.update_error", e)
                elif kind == "junk_scanned":
                    try:
                        self._handle_junk_scanned(payload or [])
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.junk_scanned", e)
                        self._finish_junk_ui()
                elif kind == "junk_cleaned":
                    try:
                        res = payload
                        self._finish_junk_ui()
                        lbl = getattr(self, "_junk_status_lbl", None)
                        summary = t("maint.clean_done",
                                    size=app_cleanup.format_bytes(res.bytes_freed),
                                    n=res.removed)
                        if res.errors:
                            summary = t("maint.clean_partial",
                                        size=app_cleanup.format_bytes(res.bytes_freed),
                                        n=res.removed, e=len(res.errors))
                            self._toast(summary, error=True)
                        else:
                            self._toast(summary)
                        if lbl is not None:
                            lbl.configure(text="")
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.junk_cleaned", e)
                elif kind == "junk_error":
                    try:
                        self._finish_junk_ui()
                        lbl = getattr(self, "_junk_status_lbl", None)
                        if lbl is not None:
                            lbl.configure(text="")
                        self._toast(t("cache.fail", err=str(payload)[:160]), error=True)
                    except Exception as e:
                        error_log.swallow("harness_gui._poll.junk_error", e)
        except queue.Empty:
            pass
        if once or getattr(self, "_quitting", False):
            return
        try:
            self._poll_job = self.root.after(100, self._poll)
        except Exception as e:
            error_log.swallow("harness_gui._poll.reschedule", e)


def main(splash=None):
    ap = argparse.ArgumentParser(description="Local Harness GUI")
    ap.add_argument("--workspace", default=str(default_workspace()))
    ap.add_argument("--model", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--env", default=None)
    args = ap.parse_args()

    # 单实例：同一用户数据目录只跑一个 GUI；后启动的实例请已有实例显示窗口后退出
    from single_instance import InstanceLock
    inst_lock = InstanceLock()
    if not inst_lock.acquire():
        if getattr(inst_lock, "last_error", ""):
            msg = f"Local Harness: single-instance lock failed: {inst_lock.last_error}"
            try:
                print(msg, file=sys.stderr)
            except Exception as e:
                error_log.swallow("harness_gui.main", e)
            # 启动早期 error_log 尚未初始化；把原因同时写到 launcher_error.log，
            # 避免 Finder/快捷方式双击时只表现为“闪退、没反应”。
            for lp in (Path(__file__).resolve().parent / "launcher_error.log",
                       app_paths.user_dir() / "launcher_error.log"):
                try:
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    lp.write_text(
                        time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg + "\n",
                        encoding="utf-8")
                    break
                except Exception:
                    continue
        else:
            try:
                inst_lock.request_show()
            except Exception as e:
                error_log.swallow("harness_gui.main", e)
        if splash is not None:
            try:
                splash.destroy()
            except Exception as e:
                error_log.swallow("harness_gui.main", e)
        return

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
            except Exception as e:
                error_log.swallow("harness_gui.main", e)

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
    # 权限开关：从 .env 读（agent 无法写 .env，见 harness_core 禁区）
    vals = config_store.read_values(args.env)
    full_access = config_store.enabled(vals, "HARNESS_FULL_ACCESS")
    allow_exec = config_store.enabled(vals, "HARNESS_ALLOW_EXEC")
    allow_skill_write = config_store.enabled(vals, "HARNESS_ALLOW_SKILL_WRITE")
    allow_web_fetch = config_store.enabled(vals, "HARNESS_ALLOW_WEB_FETCH")
    allow_mcp = config_store.enabled(vals, "HARNESS_ALLOW_MCP")
    allow_dsh_plugins = config_store.enabled(vals, "HARNESS_ALLOW_DSH_PLUGINS")
    allow_backend = config_store.enabled(vals, "HARNESS_ALLOW_BACKEND")
    allow_media = config_store.enabled(vals, "HARNESS_ALLOW_MEDIA")
    allow_speech = config_store.enabled(vals, "HARNESS_ALLOW_SPEECH")
    app_holder: dict = {}
    def _confirm_from_agent(kind, detail):
        app = app_holder.get("app")
        if not app:
            return False
        sid = ""
        try:
            sid = agent._current_session_id()
        except Exception as e:
            error_log.swallow("harness_gui.main.confirm_session", e)
        return app._request_exec_confirm(kind, detail, session_id=sid)
    def _ask_from_agent(question, options):
        app = app_holder.get("app")
        answer = app._request_choice(question, options) if app else ""
        if app is not None:
            app.audit.log("task.decision", session_id=app.agent.sessions.active_id() or "",
                          actor="user", data={"question": question[:200], "options": options,
                                              "chosen": answer[:100]})
        return answer
    agent = Agent(ws, cfg, cloud_llm=cloud, on_log=lambda s: q.put(("log", s)),
                  full_access=full_access, allow_exec=allow_exec,
                  allow_skill_write=allow_skill_write,
                  allow_web_fetch=allow_web_fetch,
                  allow_mcp=allow_mcp,
                  allow_dsh_plugins=allow_dsh_plugins,
                  allow_backend=allow_backend,
                  allow_media=allow_media,
                  allow_speech=allow_speech,
                  confirm_fn=_confirm_from_agent,
                  ask_fn=_ask_from_agent,
                  block_keywords=vals.get("HARNESS_BLOCK_KEYWORDS", ".env,sk-"))
    # splash 是一个 overrideredirect 的小窗（420x260）；X11 下把它改回普通窗口
    # 会被窗口管理器继续按 420x260 的 override-redirect 窗口处理，主界面只露出
    # 一窄条。这里销毁 splash，重新创建普通主窗口，让 1320x820 与标题栏生效。
    if splash is not None:
        try:
            splash.destroy()
        except Exception as e:
            error_log.swallow("harness_gui.main", e)
        splash = None
    root = tk.Tk()
    app = HarnessGUI(root, agent, ws, env_path=args.env)
    app.q = q
    app.instance_lock = inst_lock
    app._auto_ctx_probe = True
    app_holder["app"] = app
    try:
        app._refresh_ctx_detection_async()
    except Exception as e:
        error_log.swallow("harness_gui.main.ctx_detect", e)

    # 关窗默认（macOS）：退到后台继续运行；显式退出走 request_quit
    root.protocol("WM_DELETE_WINDOW", app.on_window_close)
    try:
        root.bind_all("<Command-w>",
                      lambda e: (app.on_window_close(), "break")[1])
    except Exception as e:
        error_log.swallow("harness_gui.main", e)
    if sys.platform == "darwin":
        # Cmd+Q / 菜单「退出 Local Harness」/ Dock 退出：必须走统一清理流程，
        # 否则 Tk 默认终止会绕过 MCP 子进程回收与后台任务收尾
        try:
            root.createcommand("::tk::mac::Quit",
                               lambda: app.request_quit(ask=True))
        except Exception as e:
            error_log.swallow("harness_gui.main", e)
        # 点 Dock 图标：把后台隐藏的窗口叫回来
        try:
            root.createcommand("::tk::mac::ReopenApplication",
                               lambda: app.reopen_from_background())
        except Exception as e:
            error_log.swallow("harness_gui.main", e)
    root.lift()
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.mainloop()
    # mainloop 返回后的兜底收尾
    try:
        error_log.flush_swallowed()
    except Exception as e:
        error_log.swallow("harness_gui.main", e)
    try:
        inst_lock.release()
    except Exception as e:
        error_log.swallow("harness_gui.main", e)
    try:
        alive = [t for t in threading.enumerate()
                 if t is not threading.current_thread() and not t.daemon]
        if alive:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception as e:
                error_log.swallow("harness_gui.main", e)
            import logging as _logging
            _logging.shutdown()
            # 还有阻塞中的非守护线程（如卡在模型 HTTP 调用的子任务）→ 直接退出，
            # 不让解释器在 atexit 里无限等 join
            os._exit(0)
    except Exception as e:
        error_log.swallow("harness_gui.main", e)


if __name__ == "__main__":
    main()
