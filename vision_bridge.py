"""
vision_bridge.py — 多模态输入适配（图片 / 视频，模型无关 + 自动降级）

设计目标
--------
* 原生多模态模型（Qwen-VL、GPT-4o 兼容端点等）：图片以 image_url、视频以 video_url
  （base64 data URL）真正喂给模型。
* 纯文本模型：不塞媒体块，只把文件路径作为文字附上，绝不因为媒体而报错。
* 能力不按模型名硬编码，靠试探；**探测结果绑定到具体的 llm 实例**——
  用户换模型/改 URL 后 harness 重建 llm，实例 id 变了，缓存自然失效并重新探测。
* 图片用 1×1 png 预探测（极廉价）；视频代价大，改为**首次真发视频时用该文件本身探测**，
  支持则记住、不支持则降级，不预探测、不伪造视频字节。
* 视频过大（默认 >20MB）或模型不支持 video_url 时，自动均匀抽帧成 JPEG 发给模型：
  只要模型能看图就能"看"视频，请求体从几十 MB 降到几十 KB（见 frame_sampler.py）。
  抽帧不可用（未装 imageio-ffmpeg）或模型连图片都不支持时，才降级为路径文字。

只用标准库 + LangChain 消息类型；抽帧依赖随 pip 安装的 imageio-ffmpeg（可选，缺失时降级）。
"""

from __future__ import annotations
import error_log

import base64
import logging
import mimetypes
from pathlib import Path
from typing import Any

log = logging.getLogger("harness")

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".avi", ".webm", ".mkv", ".m4v"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT
MAX_MEDIA_BYTES = 20 * 1024 * 1024   # 超过则降级为路径文字

_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)

# 能力缓存：以 llm 实例 id 为键，实例换了自动作废（不按模型名硬编码）
# 结构: {instance_id: {"image": bool, "video": bool | None}}
_CAPABILITY_CACHE: dict[int, dict[str, Any]] = {}


def is_image(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXT and path.is_file()


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXT and path.is_file()


def media_kind(path: Path) -> str | None:
    s = path.suffix.lower()
    if s in IMAGE_EXT:
        return "image"
    if s in VIDEO_EXT:
        return "video"
    return None


def media_data_url(path: Path, max_bytes: int = MAX_MEDIA_BYTES) -> str | None:
    """把本地图片/视频转成 data URL；过大或失败返回 None（→ 降级为路径文字）。"""
    try:
        if path.stat().st_size > max_bytes:
            log.info("media too large for inline, will use path: %s", path.name)
            return None
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception as e:
        log.warning("media_data_url failed for %s: %s", path, e)
        return None


def _instance_key(llm: Any) -> int:
    return id(llm)


def get_capability(llm: Any, kind: str) -> bool | None:
    caps = _CAPABILITY_CACHE.get(_instance_key(llm))
    return (caps or {}).get(kind)


def set_capability(llm: Any, kind: str, ok: bool) -> None:
    _CAPABILITY_CACHE.setdefault(_instance_key(llm), {})[kind] = bool(ok)


def reset_capability(llm: Any | None = None) -> None:
    """显式重置能力缓存。llm=None 清空全部；换模型时传旧 llm 重置单个。"""
    if llm is None:
        _CAPABILITY_CACHE.clear()
    else:
        _CAPABILITY_CACHE.pop(_instance_key(llm), None)


def _block_for(path: Path, kind: str) -> dict | None:
    url = media_data_url(path)
    if not url:
        return None
    if kind == "image":
        return {"type": "image_url", "image_url": {"url": url}}
    return {"type": "video_url", "video_url": {"url": url}}


def _fallback_line(path: Path, kind: str) -> str:
    label = "图片" if kind == "image" else "视频"
    return (f"[{label}: {path.name}（路径 {path}，当前模型以纯文本模式运行，"
            f"无法直接查看内容）]")


SAMPLING_NOTE = "（以下 {n} 帧是视频 {name} 的均匀采样画面，用于理解视频内容）"
MAX_FRAMES = 8


def sample_video_frames(path: Path, ws: Path | None = None) -> list[Path]:
    """抽帧；抽帧组件缺失或失败时返回空列表（→ 调用方降级为路径文字）。"""
    try:
        from frame_sampler import sample
        return sample(path, ws=ws, max_frames=MAX_FRAMES)
    except Exception as e:
        log.info("frame sampling unavailable: %s: %s", type(e).__name__, str(e)[:100])
        return []


def build_content(text: str, media_paths: list[Path],
                  capability: dict[str, bool], ws: Path | None = None,
                  on_progress: Any = None) -> Any:
    """构造 HumanMessage 的 content。
    capability: {"image": bool, "video": bool} —— 由 Agent 按当前 llm 探测得到。
    图片 → image_url；视频优先 video_url，过大/不支持则抽帧成多张 image_url；
    都不行 → 路径文字降级。
    """
    blocks: list[dict] = [{"type": "text", "text": text}]
    has_media = False
    fallback_lines: list[str] = []
    for p in media_paths:
        if not p or not p.is_file():
            continue
        kind = media_kind(p)
        if not kind:
            continue

        # 图片：能看就发图，否则降级
        if kind == "image":
            if capability.get("image"):
                block = _block_for(p, "image")
                if block:
                    blocks.append(block)
                    has_media = True
                    continue
            fallback_lines.append(_fallback_line(p, kind))
            continue

        # 视频 1) 模型支持 video_url 且体积没超限 → 直接发整段视频（保留动态信息）
        if capability.get("video") and p.stat().st_size <= MAX_MEDIA_BYTES:
            block = _block_for(p, "video")
            if block:
                blocks.append(block)
                has_media = True
                continue

        # 视频 2) 过大或模型不支持 video_url → 抽帧，用图片能力理解视频
        if capability.get("image"):
            if on_progress:
                try:
                    on_progress(f"正在提取视频关键帧：{p.name} …")
                except Exception as e:
                    error_log.swallow("vision_bridge.build_content", e)
            frames = sample_video_frames(p, ws=ws)
            added = 0
            for f in frames:
                url = media_data_url(f)
                if url:
                    blocks.append({"type": "image_url", "image_url": {"url": url}})
                    added += 1
            if added:
                blocks[0]["text"] = (
                    text + "\n\n" + SAMPLING_NOTE.format(n=added, name=p.name))
                has_media = True
                continue

        # 视频 3) 抽帧不可用、或模型连图片都不支持 → 路径文字
        fallback_lines.append(_fallback_line(p, kind))
    if fallback_lines:
        extra = "\n\n" + "\n".join(fallback_lines)
        if has_media:
            blocks[0]["text"] += extra
            return blocks
        return text + extra
    return blocks if has_media else text


def probe_media(llm: Any, kind: str, sample: Path | None = None) -> bool:
    """试探当前 llm 是否接受某类媒体块。任何异常 → False（安全降级）。
    image: 用 1×1 png；video: 用 sample（首次真实视频文件），不伪造字节。
    """
    try:
        from langchain_core.messages import HumanMessage
        if kind == "image":
            block = {"type": "image_url",
                     "image_url": {"url": "data:image/png;base64," + _TINY_PNG_B64}}
        else:
            if sample is None or not sample.is_file():
                return False
            block = _block_for(sample, "video")
            if not block:
                return False
        msg = HumanMessage(content=[
            {"type": "text", "text": "reply OK"},
            block,
        ])
        # 不传额外 kwargs，避免端点拒绝覆盖而误判
        llm.invoke([msg])
        return True
    except Exception as e:
        log.info("%s probe failed, will use text-only: %s: %s",
                 kind, type(e).__name__, str(e)[:120])
        return False
