"""rich_render.py — 对话区富文本块的辅助渲染（不依赖 Tk 控件）。

* thumbnail_ppm(path, ...) -> ppm_bytes | None
    在后台线程里解码/缩放本地图片并编码成无压缩 PPM：Tk 读 PPM 无需
    zlib/PNG 解码，主线程只剩一次 PhotoImage 数据拷贝，肉眼无感。
* wrap_cell(text, measure, max_w) -> list[str]
    按像素宽度折行：CJK 逐字可断，ASCII 尽量在空格处断，超长串硬切。
    measure 由调用方提供（Tk 字体 measure）。
* markdown_table(rows) -> str
    表格还原为 Markdown 文本（表格右键复制用）。

PPM（P6）不压缩，头部由 Python 拼接、像素为原始 RGB 字节，Tk 原生支持。
"""
from __future__ import annotations

from pathlib import Path

import error_log


def hex_rgb(value: str, default: tuple[int, int, int] = (255, 255, 255)) -> tuple[int, int, int]:
    """'#RRGGBB' -> (r, g, b)；解析失败返回 default。"""
    try:
        s = str(value or "").strip()
        if s.startswith("#") and len(s) == 7:
            return (int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16))
    except (ValueError, TypeError):
        error_log.swallow("rich_render.hex_rgb", ValueError(value))
    return default


def _is_wide(ch: str) -> bool:
    """CJK / 全角字符：任意位置可断行。"""
    o = ord(ch)
    return (0x1100 <= o <= 0x115F or 0x2E80 <= o <= 0x9FFF
            or 0xAC00 <= o <= 0xD7A3 or 0xF900 <= o <= 0xFAFF
            or 0xFE30 <= o <= 0xFE4F or 0xFF00 <= o <= 0xFFEF
            or 0x20000 <= o <= 0x3FFFD)


def _wrap_line(line: str, measure, max_w: float) -> list[str]:
    """按像素宽度折行：CJK 逐字可断，ASCII 尽量在空格处断，超长串硬切。"""
    if max_w <= 1 or not line:
        return [line]

    def m(s: str) -> float:
        try:
            return float(measure(s))
        except Exception:
            error_log.swallow("rich_render._wrap_line.measure", ValueError(s[:20]))
            return float(len(s))

    if m(line) <= max_w:
        return [line]

    out: list[str] = []
    cur = ""
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == " ":
            unit, j = " ", i + 1
        elif _is_wide(ch):
            unit, j = ch, i + 1
        else:
            j = i
            while j < n and line[j] != " " and not _is_wide(line[j]):
                j += 1
            unit = line[i:j]
        if not cur or m(cur + unit) <= max_w:
            if cur == "" and m(unit) > max_w:
                piece = ""
                for c in unit:
                    if piece and m(piece + c) > max_w:
                        out.append(piece)
                        piece = c
                    else:
                        piece += c
                cur = piece
            else:
                cur += unit
        else:
            out.append(cur.rstrip())
            cur = "" if unit == " " else unit
            if m(cur) > max_w:
                piece = ""
                for c in cur:
                    if piece and m(piece + c) > max_w:
                        out.append(piece)
                        piece = c
                    else:
                        piece += c
                cur = piece
        i = j
    out.append(cur.rstrip() if cur else "")
    return out or [""]


def wrap_cell(text: str, measure, max_w: float) -> list[str]:
    """把一个表格单元格的文本（可能含换行）折成多行。"""
    parts = str(text).split("\n")
    lines: list[str] = []
    for part in parts:
        lines.extend(_wrap_line(part, measure, max_w))
    return lines or [""]


def markdown_table(rows: list[list[str]]) -> str:
    """把表格行还原为 Markdown 文本。"""
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    norm: list[list[str]] = []
    for r in rows:
        cells = [str(c if c is not None else "").replace("|", "\\|").replace("\n", " ")
                 for c in r]
        cells += [""] * (ncols - len(cells))
        norm.append(cells)

    def row_line(cells: list[str]) -> str:
        return "| " + " | ".join(cells) + " |"

    out = [row_line(norm[0]),
           "| " + " | ".join("---" for _ in range(ncols)) + " |"]
    for r in norm[1:]:
        out.append(row_line(r))
    return "\n".join(out)


def thumbnail_ppm(path, box: tuple[int, int] = (360, 240),
                  bg: tuple[int, int, int] = (255, 255, 255)) -> bytes | None:
    """解码本地图片 → 等比缩放到 box 内 → 编成 PPM P6；失败返回 None。

    可在后台线程调用（不碰 Tk）。JPEG 先用 draft 低分辨率解码提速；
    带透明通道的图合成到 bg 上（PPM 无 alpha）。
    """
    try:
        from PIL import Image, ImageOps
    except Exception:
        return None
    try:
        p = Path(path)
        with Image.open(p) as im:
            try:
                im.draft("RGB", (box[0] * 2, box[1] * 2))
            except Exception as e:
                error_log.swallow("rich_render.thumbnail_ppm.draft", e)
            try:
                im = ImageOps.exif_transpose(im)
            except Exception as e:
                error_log.swallow("rich_render.thumbnail_ppm.exif", e)
            im.thumbnail((int(box[0]), int(box[1])), Image.LANCZOS)
            has_alpha = (im.mode in ("RGBA", "LA")
                         or (im.mode == "P" and "transparency" in im.info))
            if has_alpha:
                rgba = im.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, tuple(bg))
                canvas.paste(rgba, mask=rgba.split()[-1])
                out = canvas
            else:
                out = im.convert("RGB")
            w, h = out.size
            if w <= 0 or h <= 0:
                return None
            return b"P6\n%d %d\n255\n" % (w, h) + out.tobytes()
    except Exception:
        return None
