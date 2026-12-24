"""math_render.py — 把 LaTeX 数学公式渲染成透明 PNG（离线、无外部进程）。

供聊天区 Markdown 公式使用：

  * 只用 matplotlib.mathtext 的 Agg 栅格器，不启用 usetex，不启动 LaTeX，
    不联网，不执行任何外部命令；
  * matplotlib 懒加载：首次使用在后台线程 warmup()，避免阻塞 Tk 主线程；
  * 输出 RGBA PNG 字节与逻辑像素尺寸，GUI 负责按主题/DPI 缓存 PhotoImage；
  * 公式错误、缺字形、过长或过大时返回 MathRender.error，由 GUI 回退为原始文本。

matplotlib 是可选渲染依赖：本模块导入阶段只做轻量初始化，不导入 matplotlib。
"""
from __future__ import annotations

import atexit
import io
import logging
import os
import re
import shutil
import tempfile
import threading
import warnings
from dataclasses import dataclass
from pathlib import Path

import error_log

MAX_TEX_CHARS = 2000
MAX_CANVAS_WIDTH = 1600
MAX_CANVAS_HEIGHT = 900
_SUPERSAMPLE = 3

_INIT_LOCK = threading.Lock()
_PARSE_LOCK = threading.Lock()
_PARSER = None
_FONT_PROPERTIES = None
_PIL_IMAGE = None
_BACKEND_ERROR = ""
_READY = False

# 常见简写归一化；mathtext 支持 \leq/\geq/\neq 但不认识 \le/\ge/\ne。
_NORMALIZE_RE = [
    (re.compile(r"\\le(?![A-Za-z])"), r"\\leq"),
    (re.compile(r"\\ge(?![A-Za-z])"), r"\\geq"),
    (re.compile(r"\\ne(?![A-Za-z])"), r"\\neq"),
]
# 允许 ASCII 与常用欧洲/希腊/数学符号区（U+00A0..U+2E7F）；CJK、全角、emoji、
# 变体选择符等一律回退原始 LaTeX，避免 mathtext 画出方框。
_UNSUPPORTED_UNICODE_RE = re.compile(r"[^\x00-\x7f\u00a0-\u2e7f]")


@dataclass(frozen=True)
class MathRender:
    """渲染结果。error 非空表示失败，png 为空。"""
    png: bytes = b""
    width: int = 0
    height: int = 0
    depth: float = 0.0
    error: str = ""


def _normalize(tex: str) -> str:
    s = str(tex or "").strip()
    # 多行块公式的换行对 mathtext 没意义；保留空格避免把两个 token 粘在一起。
    s = re.sub(r"\s+", " ", s)
    for pat, repl in _NORMALIZE_RE:
        s = pat.sub(repl, s)
    return s.strip()


_FALLBACK_CACHES: list[Path] = []


def _cache_candidates() -> list[Path]:
    """首选的持久缓存目录（用户数据区）；不可写时由 _prepare_mpl_cache 回退临时目录。"""
    try:
        import app_paths
        return [app_paths.user_dir() / "cache" / "matplotlib"]
    except Exception as e:
        error_log.swallow("math_render._cache_candidates", e)
        return []


def _dir_writable(path: Path) -> bool:
    """实际试写探针文件，避免 Windows 上 os.access 与实际 ACL 不一致。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            return False
        fd, probe = tempfile.mkstemp(prefix=".lh_write_", dir=str(path))
        os.close(fd)
        try:
            os.unlink(probe)
        except OSError as e:
            error_log.swallow("math_render._dir_writable.unlink", e)
        return True
    except Exception as e:
        error_log.swallow("math_render._dir_writable", e)
        return False


def _prepare_mpl_cache() -> Path:
    """选择可写的 MPLCONFIGDIR：首选用户数据区，其次专用临时目录。

    默认数据目录不可写（受限 Windows 账户/重定向 APPDATA）时不再直接让公式渲染
    失败；临时目录随进程退出清理，不会回落到 ~/.matplotlib。
    """
    for cand in _cache_candidates():
        if _dir_writable(cand):
            return cand
    tmp = Path(tempfile.mkdtemp(prefix="lh_mpl_cache_"))
    _FALLBACK_CACHES.append(tmp)
    atexit.register(lambda p=tmp: shutil.rmtree(p, ignore_errors=True))
    return tmp


def _ensure_backend() -> bool:
    """懒加载 matplotlib；失败时记录错误，绝不回落到 ~/.matplotlib。"""
    global _PARSER, _FONT_PROPERTIES, _PIL_IMAGE, _BACKEND_ERROR, _READY
    with _INIT_LOCK:
        if _READY:
            return True
        if _BACKEND_ERROR:
            return False
        try:
            cache = _prepare_mpl_cache()
            # 显式覆盖外部 MPLCONFIGDIR；创建失败时不会落入默认 ~/.matplotlib。
            os.environ["MPLCONFIGDIR"] = str(cache)
        except Exception as e:
            _BACKEND_ERROR = (f"matplotlib cache unavailable: "
                              f"{type(e).__name__}: {str(e)[:120]}")
            return False
        try:
            import matplotlib
            matplotlib.use("Agg")
            from matplotlib import rcParams
            rcParams["text.usetex"] = False
            rcParams["mathtext.fontset"] = "dejavusans"
            from matplotlib.font_manager import FontProperties
            from matplotlib.mathtext import MathTextParser
            from PIL import Image
            _FONT_PROPERTIES = FontProperties
            _PIL_IMAGE = Image
            _PARSER = MathTextParser("agg")
        except Exception as e:
            _BACKEND_ERROR = (f"math renderer unavailable: "
                              f"{type(e).__name__}: {str(e)[:120]}")
            return False
        _READY = True
        return True


def is_ready() -> bool:
    """matplotlib/mathtext 是否已完成初始化（供 GUI 判断是否走同步快路径）。"""
    return bool(_READY)


def backend_error() -> str:
    return _BACKEND_ERROR


def warmup() -> bool:
    """后台预热：初始化 matplotlib 并触发字体缓存，不抛异常。"""
    if not _ensure_backend():
        return False
    try:
        render(r"x^2", font_size=12, color=(0, 0, 0), dpi=96,
               max_width=64, max_height=64)
    except Exception as e:
        error_log.swallow("math_render.warmup", e)
    return True


class _GlyphLogHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record):
        try:
            self.messages.append(record.getMessage())
        except Exception as e:
            error_log.swallow("math_render.glyph_log_handler", e)


def render(tex: str, *, font_size: float = 12.0,
           color: tuple[int, int, int] = (30, 30, 30),
           dpi: float = 96.0, max_width: int = 760,
           max_height: int = 420) -> MathRender:
    """把一条公式（不含 $ 定界符）渲染成透明 PNG。

    坐标为逻辑像素（按 dpi + 字体磅值换算；内部 3x 超采样后 LANCZOS 缩小）。
    超过 max_width/max_height 时等比缩小；过宽/过高导致缩得过小时返回错误。
    """
    expr = _normalize(tex)
    if not expr:
        return MathRender(error="empty formula")
    if len(expr) > MAX_TEX_CHARS:
        return MathRender(error="formula too long")
    # 允许公式内出现转义的 \$（mathtext 支持），但未转义的 $ 会破坏外层定界。
    if "$" in expr.replace("\\$", ""):
        return MathRender(error="nested dollar delimiter")
    # mathtext 的 DejaVu 数学字体没有 CJK/全角/emoji 字形；与其画出方框，不如回退。
    if _UNSUPPORTED_UNICODE_RE.search(expr):
        return MathRender(error="unsupported unicode glyph")
    try:
        r = int(color[0]); g = int(color[1]); b = int(color[2])
    except Exception:
        r, g, b = 30, 30, 30
    r = max(0, min(255, r)); g = max(0, min(255, g)); b = max(0, min(255, b))
    if not _ensure_backend():
        return MathRender(error=_BACKEND_ERROR or "math renderer unavailable")
    try:
        wrapped = "$" + expr + "$"
        glyph_logger = logging.getLogger("matplotlib.mathtext")
        glyph_handler = _GlyphLogHandler()
        with _PARSE_LOCK:
            # 清掉 matplotlib 的 LRU 缓存：否则重复输入只读缓存，不再触发缺字形日志。
            try:
                _PARSER._parse_cached.cache_clear()
            except Exception as e:
                error_log.swallow("math_render.cache_clear", e)
            prev_prop = glyph_logger.propagate
            glyph_logger.addHandler(glyph_handler)
            glyph_logger.propagate = False
            try:
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    parsed = _PARSER.parse(
                        wrapped, dpi=float(dpi) * _SUPERSAMPLE,
                        prop=_FONT_PROPERTIES(size=float(font_size)))
            finally:
                glyph_logger.removeHandler(glyph_handler)
                glyph_logger.propagate = prev_prop
        msgs = list(glyph_handler.messages) + [str(w.message) for w in caught]
        if any("glyph" in m.lower() or "missing from font" in m.lower()
               for m in msgs):
            return MathRender(error="unsupported glyph")
        alpha = parsed.image
        if alpha is None or getattr(alpha, "size", 0) == 0:
            return MathRender(error="empty image")
        h_raw, w_raw = alpha.shape[:2]
        if h_raw <= 0 or w_raw <= 0:
            return MathRender(error="empty image")
        logical_w = max(1, int(round(w_raw / _SUPERSAMPLE)))
        logical_h = max(1, int(round(h_raw / _SUPERSAMPLE)))
        depth = max(0.0, float(parsed.depth) / _SUPERSAMPLE)
        if logical_w > MAX_CANVAS_WIDTH or logical_h > MAX_CANVAS_HEIGHT:
            return MathRender(error="formula too large")
        fit = 1.0
        if max_width > 0 and logical_w > max_width:
            fit = min(fit, max_width / logical_w)
        if max_height > 0 and logical_h > max_height:
            fit = min(fit, max_height / logical_h)
        if fit < 0.35:
            return MathRender(error="formula too wide")
        final_w = max(1, int(round(logical_w * fit)))
        final_h = max(1, int(round(logical_h * fit)))
        final_depth = depth * fit
        # RasterParse.image 是 alpha 掩码（uint8），用 PIL 缩小并着色成 RGBA。
        mask = _PIL_IMAGE.fromarray(alpha, mode="L").resize(
            (final_w, final_h), _PIL_IMAGE.LANCZOS)
        out = _PIL_IMAGE.new("RGBA", (final_w, final_h), (r, g, b, 0))
        out.putalpha(mask)
        buf = io.BytesIO()
        out.save(buf, format="PNG")
        return MathRender(png=buf.getvalue(), width=final_w,
                          height=final_h, depth=final_depth)
    except Exception as e:
        msg = str(e).strip().splitlines()
        return MathRender(error=(msg[-1] if msg else type(e).__name__)[:200])


if __name__ == "__main__":
    res = warmup() and render(r"\int_0^1 x^2 \, dx = \frac{1}{3}", font_size=14)
    print(res)
