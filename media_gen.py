"""媒体生成后端：ComfyUI 协议（本地工作流）与 OpenAI 兼容图片协议。

被 GUI「直接生成」和 agent 原生工具共用；不依赖第三方库。
"""
from __future__ import annotations
import error_log

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

NEG_T2I = "blurry, low quality, deformed, watermark, text"
NEG_VIDEO = (
    "色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止，整体发灰，"
    "最差质量，低质量，JPEG压缩残留，丑陋的，残缺的，多余的手指，画得不好的手部，"
    "画得不好的脸部，畸形的，毁容的，形态畸形的肢体，手指融合，静止不动的画面，"
    "杂乱的背景，三条腿，背景人很多，倒着走"
)

# 默认模型名（都可被配置覆盖）
DEFAULT_T2V_MODEL = "Wan2.1-T2V-1.3B"
DEFAULT_I2V_MODEL = "Wan2.1-VACE-1.3B"
# 官方模型名 → ComfyUI 里的单文件权重名（用户也可以直接填文件名）
_VIDEO_MODEL_FILES = {
    "Wan2.1-T2V-1.3B": "wan2.1_t2v_1.3B_bf16.safetensors",
    "Wan2.1-VACE-1.3B": "wan2.1_vace_1.3B_fp16.safetensors",
}
DEFAULT_VIDEO_CLIP = "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
DEFAULT_VIDEO_VAE = "wan_2.1_vae.safetensors"


class MediaError(RuntimeError):
    """带文案 key 的错误：GUI/CLI 用自己的语言表翻译，不在后端写死中文。"""

    def __init__(self, key: str, **params):
        self.key = key
        self.params = params
        super().__init__(key)


def _cancel_comfy(base: str, pid: str) -> None:
    """取消：先从队列删（还没轮到时），再打断当前执行（已经跑起来时）。"""
    for path, payload in (("/queue", {"delete": [pid]}), ("/interrupt", {})):
        try:
            _req(base.rstrip("/") + path, payload, timeout=10)
        except Exception as e:
            error_log.swallow("media_gen._cancel_comfy", e)


def _req(url: str, payload: dict | None = None, headers: dict | None = None,
         raw: bytes | None = None, timeout: float = 60) -> bytes:
    h = {"User-Agent": "localharness-media"}
    if headers:
        h.update(headers)
    data = raw
    if payload is not None:
        data = json.dumps(payload).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=h,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _get_json(url: str, key: str = "") -> dict:
    h = {"Authorization": f"Bearer {key}"} if key else None
    return json.loads(_req(url, headers=h).decode() or "{}")


def _upload_comfy(base: str, image: Path) -> str:
    """Multipart 上传到 ComfyUI 的 input 目录，返回 LoadImage 名称。"""
    boundary = uuid.uuid4().hex
    head = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="{image.name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode()
    tail = (f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="type"\r\n\r\ninput\r\n'
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'
            f"--{boundary}--\r\n").encode()
    body = head + image.read_bytes() + tail
    r = _req(base.rstrip("/") + "/upload/image", raw=body, timeout=120,
             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    obj = json.loads(r.decode() or "{}")
    name = obj.get("name") or image.name
    sub = obj.get("subfolder") or ""
    return f"{sub}/{name}" if sub else name


def _fetch_output(base: str, item: dict, out_dir: Path) -> Path:
    q = urllib.parse.urlencode({
        "filename": item.get("filename", ""),
        "subfolder": item.get("subfolder", ""),
        "type": item.get("type", "output"),
    })
    data = _req(base.rstrip("/") + "/view?" + q, timeout=300)
    dest = out_dir / item["filename"]
    # ComfyUI 重启后计数可能回到 00001，加后缀避免覆盖本机已有产物
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}_{uuid.uuid4().hex[:6]}{dest.suffix}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def _comfy_error_text(st: dict) -> str:
    """从 /history 的 status 里抽出人能看懂的错误（节点 + 异常信息）。"""
    for item in st.get("messages") or []:
        try:
            kind, payload = item[0], item[1]
        except Exception:
            continue
        if kind == "execution_error" and isinstance(payload, dict):
            node = payload.get("node_type") or payload.get("node_id") or ""
            err = payload.get("exception_message") or payload.get("exception_type") or ""
            if node or err:
                return f"{node}: {str(err).strip()}"[:600]
    return json.dumps(st, ensure_ascii=False)[:600]


def _run_graph(base: str, graph: dict, out_dir: Path, timeout: float,
               on_progress: Callable[[str], None] | None,
               cancel=None) -> Path:
    try:
        _get_json(base.rstrip("/") + "/system_stats")
    except Exception as e:
        raise MediaError("media.err.unreachable", base=base, detail=str(e)[:300]) from e
    resp = json.loads(_req(base.rstrip("/") + "/prompt",
                           {"prompt": graph, "client_id": uuid.uuid4().hex}
                           ).decode() or "{}")
    pid = resp.get("prompt_id")
    if not pid:
        # 节点类型缺失、模型名不存在等提交期错误都在这里
        raise MediaError("media.err.generic",
                         detail=json.dumps(resp, ensure_ascii=False)[:400])
    t0 = time.time()
    last = 0
    while time.time() - t0 < timeout:
        if cancel is not None and cancel.is_set():
            _cancel_comfy(base, pid)
            raise MediaError("media.err.cancelled")
        time.sleep(1.5)
        entry = _get_json(f"{base.rstrip('/')}/history/{pid}").get(pid)
        if not entry:
            if on_progress and time.time() - last > 10:
                on_progress(f"生成中… {int(time.time() - t0)}s")
                last = time.time()
            continue
        st = entry.get("status") or {}
        if st.get("status_str") == "error":
            node, err = _comfy_error(st)
            if node or err:
                raise MediaError("media.err.node", node=node or "?", error=err)
            raise MediaError("media.err.generic", detail=json.dumps(st, ensure_ascii=False)[:400])
        for node in (entry.get("outputs") or {}).values():
            for key in ("images", "videos", "gifs"):
                for item in node.get(key) or []:
                    if isinstance(item, dict) and item.get("filename"):
                        return _fetch_output(base, item, out_dir)
        if st.get("completed"):
            raise MediaError("media.err.completed")
    raise MediaError("media.err.timeout", seconds=int(timeout))


def _comfy_error(st: dict) -> tuple[str, str]:
    """从 /history 的 status 里抽出（节点, 异常信息）。"""
    for item in st.get("messages") or []:
        try:
            kind, payload = item[0], item[1]
        except Exception:
            continue
        if kind == "execution_error" and isinstance(payload, dict):
            node = str(payload.get("node_type") or payload.get("node_id") or "")
            err = str(payload.get("exception_message")
                      or payload.get("exception_type") or "").strip()
            if node or err:
                return node, err[:500]
    return "", ""


def _comfy_t2i(base, model, prompt, *, width, height, steps, seed, out_dir,
               on_progress, cancel=None, timeout=600) -> Path:
    graph = {
        "1": {"class_type": "CheckpointLoaderSimple",
              "inputs": {"ckpt_name": model}},
        "2": {"class_type": "CLIPTextEncode",
              "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode",
              "inputs": {"text": NEG_T2I, "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage",
              "inputs": {"width": width, "height": height, "batch_size": 1}},
        "5": {"class_type": "KSampler",
              "inputs": {"seed": seed, "steps": steps, "cfg": 1.5,
                         "sampler_name": "dpmpp_sde", "scheduler": "karras",
                         "denoise": 1.0, "model": ["1", 0],
                         "positive": ["2", 0], "negative": ["3", 0],
                         "latent_image": ["4", 0]}},
        "6": {"class_type": "VAEDecode",
              "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage",
              "inputs": {"filename_prefix": "generated/sdxl", "images": ["6", 0]}},
    }
    return _run_graph(base, graph, out_dir, timeout, on_progress, cancel)


CHROMA_CLIP = "t5xxl_fp8_e4m3fn_scaled.safetensors"
CHROMA_VAE = "ae.safetensors"


def _is_chroma(model: str) -> bool:
    return "chroma" in str(model or "").lower()


def _comfy_chroma(base, model, prompt, *, width, height, steps, seed, out_dir,
                  on_progress, cancel=None, timeout=900, image=None,
                  denoise: float = 1.0) -> Path:
    """Chroma1-HD：UNET + T5 + Flux VAE；image 非空时走图生图。"""
    graph = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": model, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": CHROMA_CLIP, "type": "chroma",
                         "device": "default"}},
        "3": {"class_type": "VAELoader",
              "inputs": {"vae_name": CHROMA_VAE}},
        "13": {"class_type": "T5TokenizerOptions",
               "inputs": {"clip": ["2", 0], "min_padding": 1, "min_length": 0}},
        "4": {"class_type": "CLIPTextEncode",
              "inputs": {"text": prompt, "clip": ["13", 0]}},
        "5": {"class_type": "CLIPTextEncode",
              "inputs": {"text": NEG_T2I, "clip": ["13", 0]}},
        "6": {"class_type": "ModelSamplingAuraFlow",
              "inputs": {"model": ["1", 0], "shift": 1.0}},
        "7": {"class_type": "KSampler",
              "inputs": {"seed": seed, "steps": steps, "cfg": 3.5,
                         "sampler_name": "euler", "scheduler": "beta",
                         "denoise": denoise, "model": ["6", 0],
                         "positive": ["4", 0], "negative": ["5", 0],
                         "latent_image": None}},
        "8": {"class_type": "VAEDecode",
              "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "SaveImage",
              "inputs": {"filename_prefix": "generated/chroma", "images": ["8", 0]}},
    }
    if image is not None:
        name = _upload_comfy(base, Path(image))
        graph["10"] = {"class_type": "LoadImage", "inputs": {"image": name}}
        graph["11"] = {"class_type": "VAEEncode",
                       "inputs": {"pixels": ["10", 0], "vae": ["3", 0]}}
        graph["7"]["inputs"]["latent_image"] = ["11", 0]
        graph["7"]["inputs"]["denoise"] = denoise
    else:
        graph["12"] = {"class_type": "EmptySD3LatentImage",
                       "inputs": {"width": width, "height": height,
                                  "batch_size": 1}}
        graph["7"]["inputs"]["latent_image"] = ["12", 0]
    return _run_graph(base, graph, out_dir, timeout, on_progress, cancel)


def _comfy_t2v(base, prompt, *, model, clip, vae, width, height, length,
               steps, seed, out_dir, on_progress, cancel=None, timeout=3600) -> Path:
    graph = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": model,
                         "weight_dtype": "default"}},
        "2": {"class_type": "ModelSamplingSD3",
              "inputs": {"model": ["1", 0], "shift": 8.0}},
        "3": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": clip,
                         "type": "wan", "device": "default"}},
        "4": {"class_type": "CLIPTextEncode",
              "inputs": {"text": prompt, "clip": ["3", 0]}},
        "5": {"class_type": "CLIPTextEncode",
              "inputs": {"text": NEG_VIDEO, "clip": ["3", 0]}},
        "6": {"class_type": "EmptyHunyuanLatentVideo",
              "inputs": {"width": width, "height": height,
                         "length": length, "batch_size": 1}},
        "7": {"class_type": "KSampler",
              "inputs": {"seed": seed, "steps": steps, "cfg": 5.0,
                         "sampler_name": "uni_pc", "scheduler": "simple",
                         "denoise": 1.0, "model": ["2", 0],
                         "positive": ["4", 0], "negative": ["5", 0],
                         "latent_image": ["6", 0]}},
        "8": {"class_type": "VAELoader",
              "inputs": {"vae_name": vae}},
        "9": {"class_type": "VAEDecode",
              "inputs": {"samples": ["7", 0], "vae": ["8", 0]}},
        "10": {"class_type": "CreateVideo",
               "inputs": {"images": ["9", 0], "fps": 16.0}},
        "11": {"class_type": "SaveVideo",
               "inputs": {"video": ["10", 0],
                          "filename_prefix": "generated/wan_t2v",
                          "format": "mp4"}},
    }
    return _run_graph(base, graph, out_dir, timeout, on_progress, cancel)


def _comfy_i2v(base, image: Path, prompt, *, model, clip, vae, width, height,
               length, steps, seed, out_dir, on_progress, cancel=None,
               timeout=3600) -> Path:
    name = _upload_comfy(base, image)
    graph = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": model,
                         "weight_dtype": "default"}},
        "2": {"class_type": "ModelSamplingSD3",
              "inputs": {"model": ["1", 0], "shift": 8.0}},
        "3": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": clip,
                         "type": "wan", "device": "default"}},
        "4": {"class_type": "CLIPTextEncode",
              "inputs": {"text": prompt, "clip": ["3", 0]}},
        "5": {"class_type": "CLIPTextEncode",
              "inputs": {"text": NEG_VIDEO, "clip": ["3", 0]}},
        "6": {"class_type": "LoadImage", "inputs": {"image": name}},
        "7": {"class_type": "VAELoader",
              "inputs": {"vae_name": vae}},
        "8": {"class_type": "WanVaceToVideo",
              "inputs": {"positive": ["4", 0], "negative": ["5", 0],
                         "vae": ["7", 0], "width": width, "height": height,
                         "length": length, "batch_size": 1, "strength": 1.0,
                         "reference_image": ["6", 0]}},
        "9": {"class_type": "KSampler",
              "inputs": {"seed": seed, "steps": steps, "cfg": 5.0,
                         "sampler_name": "uni_pc", "scheduler": "simple",
                         "denoise": 1.0, "model": ["2", 0],
                         "positive": ["8", 0], "negative": ["8", 1],
                         "latent_image": ["8", 2]}},
        "10": {"class_type": "VAEDecode",
               "inputs": {"samples": ["9", 0], "vae": ["7", 0]}},
        "11": {"class_type": "CreateVideo",
               "inputs": {"images": ["10", 0], "fps": 16.0}},
        "12": {"class_type": "SaveVideo",
               "inputs": {"video": ["11", 0],
                          "filename_prefix": "generated/wan_i2v",
                          "format": "mp4"}},
    }
    return _run_graph(base, graph, out_dir, timeout, on_progress, cancel)


def _openai_headers(key: str) -> dict:
    h = {"User-Agent": "localharness-media"}
    if key:
        h["Authorization"] = f"Bearer {key}"
    return h


def _extract_media(obj: dict) -> tuple[str, str]:
    """从各种 OpenAI 兼容返回里找 b64 或 URL。"""
    if not isinstance(obj, dict):
        return "", ""
    item = obj
    data = obj.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        item = data[0]
    for k in ("b64_json", "b64", "base64"):
        if item.get(k):
            return str(item[k]), ""
    for k in ("url", "video_url", "output_url", "content_url"):
        if item.get(k):
            return "", str(item[k])
    out = item.get("output")
    if isinstance(out, dict):
        for k in ("url", "video_url", "content_url"):
            if out.get(k):
                return "", str(out[k])
    return "", ""


def _save_media(obj: dict, out_dir: Path, prefix: str, ext: str) -> Path:
    b64, url = _extract_media(obj)
    if b64:
        data = base64.b64decode(b64)
    elif url:
        data = _req(url, timeout=300)
        suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
        if suffix in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm", ".mov"):
            ext = suffix
    else:
        raise MediaError("media.err.no_data")
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:6]}{ext}"
    dest.write_bytes(data)
    return dest


def _multipart(fields: dict, file_field: str, file_path: Path) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append((f"--{boundary}\r\n"
                      f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                      f"{v}\r\n").encode())
    parts.append((f"--{boundary}\r\n"
                  f'Content-Disposition: form-data; name="{file_field}"; '
                  f'filename="{file_path.name}"\r\n'
                  "Content-Type: application/octet-stream\r\n\r\n").encode())
    parts.append(file_path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _openai_image(base, key, model, prompt, *, width, height, out_dir,
                  on_progress) -> Path:
    body = {"model": model, "prompt": prompt, "size": f"{width}x{height}",
            "n": 1, "response_format": "b64_json"}
    h = _openai_headers(key)
    h["Content-Type"] = "application/json"
    raw = _req(base.rstrip("/") + "/images/generations", body, headers=h,
               timeout=300)
    obj = json.loads(raw.decode() or "{}")
    dest = _save_media(obj, out_dir, "media", ".png")
    if on_progress:
        on_progress(f"已保存 {dest.name}")
    return dest


def _openai_edit(base, key, model, prompt, *, image: Path, width, height,
                 out_dir, on_progress, path="/images/edits") -> Path:
    fields = {"model": model, "prompt": prompt,
              "size": f"{width}x{height}", "n": 1,
              "response_format": "b64_json"}
    body, ctype = _multipart(fields, "image", image)
    h = _openai_headers(key)
    h["Content-Type"] = ctype
    raw = _req(base.rstrip("/") + path, raw=body, headers=h, timeout=300)
    obj = json.loads(raw.decode() or "{}")
    dest = _save_media(obj, out_dir, "edit", ".png")
    if on_progress:
        on_progress(f"已保存 {dest.name}")
    return dest


def _openai_video(base, key, model, prompt, *, image: Path | None,
                  width, height, length, out_dir, on_progress,
                  timeout: float = 1800, path="/videos/generations",
                  status_path="/videos") -> Path:
    base = base.rstrip("/")
    seconds = max(1, round((length or 33) / 16))
    body = {"model": model, "prompt": prompt, "size": f"{width}x{height}",
            "seconds": seconds, "n": 1}
    h = _openai_headers(key)
    if image is not None:
        data_url = "data:image/png;base64," + base64.b64encode(
            Path(image).read_bytes()).decode()
        payload = dict(body, image=data_url, input_reference=data_url)
        h_json = dict(h, **{"Content-Type": "application/json"})
        try:
            raw = _req(base + path, payload, headers=h_json, timeout=300)
        except urllib.error.HTTPError:
            fields = {**body, "model": model}
            mp, ctype = _multipart(fields, "input_reference", Path(image))
            h_mp = dict(h, **{"Content-Type": ctype})
            raw = _req(base + path, raw=mp, headers=h_mp, timeout=300)
    else:
        h_json = dict(h, **{"Content-Type": "application/json"})
        raw = _req(base + path, body, headers=h_json, timeout=300)
    obj = json.loads(raw.decode() or "{}")
    b64, url = _extract_media(obj)
    if b64 or url:
        dest = _save_media(obj, out_dir, "video", ".mp4")
        if on_progress:
            on_progress(f"已保存 {dest.name}")
        return dest
    job = obj.get("id") or obj.get("task_id")
    data_obj = obj.get("data")
    if not job and isinstance(data_obj, dict):
        job = data_obj.get("id") or data_obj.get("task_id")
    if not job:
        raise MediaError("media.err.generic",
                         detail=json.dumps(obj, ensure_ascii=False)[:400])

    t0 = time.time()
    last = 0
    while time.time() - t0 < timeout:
        time.sleep(2)
        cur = _get_json(f"{base}{status_path}/{job}")
        inner = cur.get("data") if isinstance(cur.get("data"), dict) else cur
        status = str(inner.get("status") or cur.get("status") or "").lower()
        b64, url = _extract_media(cur)
        if b64 or url:
            dest = _save_media(cur, out_dir, "video", ".mp4")
            if on_progress:
                on_progress(f"已保存 {dest.name}")
            return dest
        if status in ("failed", "error", "cancelled", "canceled"):
            raise MediaError("media.err.generic",
                             detail=json.dumps(cur, ensure_ascii=False)[:400])
        if status in ("completed", "succeeded", "success", "done"):
            try:
                data = _req(f"{base}{status_path}/{job}/content", timeout=300)
                out_dir.mkdir(parents=True, exist_ok=True)
                dest = out_dir / f"video_{int(time.time())}_{uuid.uuid4().hex[:6]}.mp4"
                dest.write_bytes(data)
                return dest
            except Exception:
                raise MediaError("media.err.completed")
        if on_progress and time.time() - last > 10:
            on_progress(f"生成中… {int(time.time() - t0)}s")
            last = time.time()
    raise MediaError("media.err.timeout", seconds=int(timeout))


def generate(*, protocol: str, base: str, api_key: str, model: str, kind: str,
             prompt: str, image: Path | None = None, width: int = 0,
             height: int = 0, length: int = 33, steps: int = 0, seed: int | None = None,
             out_dir: Path, on_progress: Callable[[str], None] | None = None,
             video_base: str = "", video_model: str = "", i2v_model: str = "",
             video_clip: str = "", video_vae: str = "",
             openai_edit_path: str = "/images/edits",
             openai_video_path: str = "/videos/generations",
             openai_status_path: str = "/videos",
             cancel=None, timeout: float | None = None) -> Path:
    """统一入口。kind ∈ image / video / i2v；返回产出的文件路径（在 out_dir 下）。

    video_base 留空表示沿用 base；视频/图生视频的模型名、文本编码器、VAE
    都可由配置传入（ComfyUI 里的文件名）。cancel 是 threading.Event，置位即中断。
    """
    protocol = (protocol or "auto").strip().lower()
    kind = (kind or "image").lower()
    base = (base or "").strip()
    if kind in ("video", "i2v") and (video_base or "").strip():
        base = video_base.strip()
    if not base:
        raise MediaError("media.err.no_base")
    if protocol in ("", "auto"):
        # 自动识别：能应答 /system_stats 的就是 ComfyUI，否则按 OpenAI 兼容接口处理
        try:
            _get_json(base.rstrip("/") + "/system_stats")
            protocol = "comfyui"
        except Exception:
            host = urllib.parse.urlparse(base).hostname or ""
            # 本机地址默认按 ComfyUI 处理，好给出“服务没起”的明确错误，而不是误走 OpenAI
            protocol = "comfyui" if host in ("127.0.0.1", "localhost", "::1") else "openai"
    if seed is None:
        seed = int(time.time()) % 2_000_000_000
    if timeout is None:
        timeout = 3600 if kind in ("video", "i2v") else 600
    chroma = _is_chroma(model)
    if chroma:
        # Chroma 9B 未蒸馏，1024² 在 24G Mac 上要十几分钟，别被默认 600s 误杀
        timeout = max(float(timeout or 0), 1800.0)
    if kind in ("image", "i2i"):
        width = width or 1024
        height = height or 1024
        steps = steps or (26 if chroma else 4)
        if chroma and steps < 10:
            steps = 26          # Chroma 是未蒸馏模型，4 步会糊
    else:
        width = width or 832
        height = height or 480
        steps = steps or 12
        if kind in ("video", "i2v") and length < 5:
            length = 33
        if length and (length - 1) % 4:
            raise MediaError("media.err.frames")
    if on_progress:
        on_progress(f"提交 {kind} 任务：{prompt[:60]}")
    if protocol == "comfyui":
        if kind == "image":
            if chroma:
                return _comfy_chroma(base, model, prompt, width=width,
                                     height=height, steps=steps, seed=seed,
                                     out_dir=out_dir, on_progress=on_progress,
                                     cancel=cancel, timeout=timeout)
            return _comfy_t2i(base, model, prompt, width=width, height=height,
                              steps=steps, seed=seed, out_dir=out_dir,
                              on_progress=on_progress, cancel=cancel,
                              timeout=timeout)
        if kind == "i2i":
            if image is None or not Path(image).is_file():
                raise MediaError("media.err.image_required")
            if not chroma:
                raise MediaError("media.err.chroma_required")
            return _comfy_chroma(base, model, prompt, width=width,
                                 height=height, steps=steps, seed=seed,
                                 out_dir=out_dir, on_progress=on_progress,
                                 cancel=cancel, timeout=timeout,
                                 image=Path(image), denoise=0.6)
        clip = video_clip or DEFAULT_VIDEO_CLIP
        vae = video_vae or DEFAULT_VIDEO_VAE
        if kind == "video":
            return _comfy_t2v(base, prompt,
                              model=_VIDEO_MODEL_FILES.get(video_model or DEFAULT_T2V_MODEL,
                                                             video_model or DEFAULT_T2V_MODEL),
                              clip=clip, vae=vae,
                              width=width, height=height, length=length,
                              steps=steps, seed=seed, out_dir=out_dir,
                              on_progress=on_progress, cancel=cancel,
                              timeout=timeout)
        if kind == "i2v":
            if image is None or not Path(image).is_file():
                raise MediaError("media.err.image_required")
            return _comfy_i2v(base, Path(image), prompt,
                              model=_VIDEO_MODEL_FILES.get(i2v_model or DEFAULT_I2V_MODEL,
                                                             i2v_model or DEFAULT_I2V_MODEL),
                              clip=clip, vae=vae,
                              width=width, height=height, length=length,
                              steps=steps, seed=seed, out_dir=out_dir,
                              on_progress=on_progress, cancel=cancel,
                              timeout=timeout)
        raise MediaError("media.err.unknown_kind", kind=kind)
    if protocol == "openai":
        if kind == "image":
            return _openai_image(base, api_key, model, prompt, width=width,
                                 height=height, out_dir=out_dir,
                                 on_progress=on_progress)
        if kind == "i2i":
            if image is None or not Path(image).is_file():
                raise MediaError("media.err.image_required")
            return _openai_edit(base, api_key, model, prompt, image=Path(image),
                                width=width, height=height, out_dir=out_dir,
                                on_progress=on_progress,
                                path=openai_edit_path or "/images/edits")
        if kind in ("video", "i2v"):
            if kind == "i2v" and (image is None or not Path(image).is_file()):
                raise MediaError("media.err.image_required")
            return _openai_video(base, api_key, model, prompt, image=image,
                                 width=width, height=height, length=length,
                                 out_dir=out_dir, on_progress=on_progress,
                                 timeout=timeout,
                                 path=openai_video_path or "/videos/generations",
                                 status_path=openai_status_path or "/videos")
        raise MediaError("media.err.unknown_kind", kind=kind)
    raise MediaError("media.err.unknown_protocol", protocol=protocol)
