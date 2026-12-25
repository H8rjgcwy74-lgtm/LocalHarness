"""
frame_sampler.py — 把视频均匀抽帧成 JPEG，供多模态模型输入。

为什么抽帧
----------
视频以 base64 原样塞进请求有两个硬伤：一是 20MB 上限，二是很多端点根本不认
video_url。抽帧后只发几张 JPEG（几十 KB），任何支持图片的模型都能"看"视频内容，
且不受文件大小限制。ffmpeg 来自 imageio-ffmpeg 的静态二进制（pip 自带，跨平台，
无需管理员权限、无需系统安装），缺失时本模块安全返回空列表，调用方降级为路径文字。
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger("harness")

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):([\d.]+)")


def ffmpeg_exe() -> str | None:
    """返回随 pip 安装的静态 ffmpeg 路径；未安装返回 None。"""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def available() -> bool:
    return ffmpeg_exe() is not None


def _duration(path: Path, ffmpeg: str) -> float | None:
    """用 ffmpeg -i 的 stderr 解析时长（秒），失败返回 None。"""
    from win_text import decode_output
    try:
        p = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=30)
        m = _DURATION_RE.search(decode_output(p.stderr) or "")
        if not m:
            return None
        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
        return h * 3600 + mi * 60 + s
    except Exception:
        return None


def _cache_dir(ws: Path | None) -> Path:
    if ws is not None:
        return Path(ws) / "doc_cache" / "frames"
    return Path(tempfile.gettempdir()) / "local_harness_frames"


def sample(video: Path, ws: Path | None = None, max_frames: int = 8,
           max_edge: int = 768) -> list[Path]:
    """从视频均匀抽取最多 max_frames 帧 JPEG，返回文件路径列表。

    同一视频（按 路径+大小+mtime+参数 做 key）抽过的帧会缓存到
    ws/doc_cache/frames/，重复发送不再解码。任何失败返回空列表，
    由调用方降级为纯文本路径，绝不抛异常打断对话。
    """
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        log.info("ffmpeg unavailable; video frames cannot be extracted")
        return []
    try:
        video = Path(video).resolve()
        if not video.is_file():
            return []
        st = video.stat()
        key = hashlib.sha256(
            f"{video}|{st.st_size}|{st.st_mtime_ns}|{max_frames}|{max_edge}"
            .encode("utf-8")
        ).hexdigest()[:20]
        out_dir = _cache_dir(ws) / key
        cached = sorted(out_dir.glob("f_*.jpg"))
        if cached:
            return cached[:max_frames]

        out_dir.mkdir(parents=True, exist_ok=True)
        dur = _duration(video, ffmpeg)
        # 均匀覆盖整段视频：每 interval 秒取一帧
        interval = max((dur or float(max_frames)) / max_frames, 0.05)
        vf = (f"fps=1/{interval:.5f},"
              f"scale={max_edge}:{max_edge}:force_original_aspect_ratio=decrease")
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
               "-i", str(video), "-vf", vf,
               "-frames:v", str(max_frames), "-q:v", "5",
               str(out_dir / "f_%03d.jpg")]
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, timeout=180)
        frames = sorted(out_dir.glob("f_*.jpg"))
        if not frames:
            from win_text import decode_output
            log.warning("frame extraction failed for %s: %s",
                        video.name, decode_output(r.stderr)[:200])
            return []
        return frames[:max_frames]
    except Exception as e:
        log.warning("frame extraction failed for %s: %s: %s",
                    video, type(e).__name__, str(e)[:120])
        return []
