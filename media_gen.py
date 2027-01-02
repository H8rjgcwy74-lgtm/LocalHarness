"""媒体生成后端：ComfyUI 协议（本地工作流）与 OpenAI 兼容图片协议。

被 GUI「直接生成」和 agent 原生工具共用；不依赖第三方库。
"""
from __future__ import annotations
import error_log

import base64
import ipaddress
import json
import threading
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
DEFAULT_IMAGE_TIMEOUT = 600
DEFAULT_VIDEO_TIMEOUT = 3600
DEFAULT_AUDIO_TIMEOUT = 1200
VIDEO_FPS = 16


def video_frames_for_duration(seconds: float, default_frames: int = 33) -> int:
    """把视频时长（秒）换算为 ComfyUI Wan 需要的 4n+1 帧数（16fps）。"""
    try:
        sec = float(seconds or 0)
    except (TypeError, ValueError):
        sec = 0.0
    if sec <= 0:
        return int(default_frames)
    frames = int(round(sec * VIDEO_FPS / 4.0)) * 4 + 1
    return max(5, frames)


class MediaError(RuntimeError):
    """带文案 key 的错误：GUI/CLI 用自己的语言表翻译，不在后端写死中文。"""

    def __init__(self, key: str, **params):
        self.key = key
        self.params = params
        super().__init__(key)


def _cancel_comfy(base: str, pid: str) -> None:
    """取消：先从队列删（还没轮到时），再按 prompt_id 精确打断当前执行。

    只传 prompt_id，避免旧版全局 `/interrupt` 误伤用户在 ComfyUI 网页里同时跑的其它任务。
    """
    for path, payload in (("/queue", {"delete": [pid]}),
                          ("/interrupt", {"prompt_id": pid})):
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


def _sleep_cancel(seconds: float, cancel=None) -> None:
    """可取消等待：分片睡眠，取消事件置位立即抛 media.err.cancelled。"""
    secs = max(0.0, float(seconds or 0))
    if cancel is None:
        time.sleep(secs)
        return
    end = time.monotonic() + secs
    while True:
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            raise MediaError("media.err.cancelled")
        rem = end - time.monotonic()
        if rem <= 0:
            return
        time.sleep(min(0.1, rem))


def _req_retry(url: str, payload: dict | None = None, headers: dict | None = None,
               raw: bytes | None = None, timeout: float = 60,
               retries: int = 2, retry_5xx: bool = True,
               cancel=None) -> bytes:
    """OpenAI 兼容媒体请求重试：429（及可选 5xx）按 Retry-After/指数退避。"""
    statuses = {429, 502, 503, 504} if retry_5xx else {429}
    last = None
    for attempt in range(retries + 1):
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            raise MediaError("media.err.cancelled")
        try:
            return _req(url, payload, headers=headers, raw=raw, timeout=timeout)
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in statuses or attempt >= retries:
                raise
            wait = 0.0
            try:
                ra = (e.headers or {}).get("Retry-After") if e.headers else None
                if ra is not None:
                    wait = float(str(ra).strip())
            except Exception:
                wait = 0.0
            if wait <= 0:
                wait = min(8.0, 1.5 * (attempt + 1))
            error_log.swallow("media_gen._req_retry", RuntimeError(
                f"HTTP {e.code}; retry in {wait:.1f}s"))
            _sleep_cancel(min(wait, 30.0), cancel)
    if last is not None:
        raise last
    raise MediaError("media.err.no_data")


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


def _prompt_error_text(resp: dict) -> str:
    """把 ComfyUI /prompt 的 error + node_errors 压成人能看懂的文案。"""
    if not isinstance(resp, dict):
        return str(resp)[:400]
    parts: list[str] = []
    err = resp.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or err.get("type") or "").strip()
        det = str(err.get("details") or "").strip()
        if msg or det:
            parts.append(f"{msg}: {det}" if msg and det else (msg or det))
    elif err:
        parts.append(str(err))
    node_errors = resp.get("node_errors")
    if isinstance(node_errors, dict):
        for nid, ne in list(node_errors.items())[:8]:
            if not isinstance(ne, dict):
                continue
            cls = str(ne.get("class_type") or nid)
            for e in (ne.get("errors") or [])[:4]:
                if not isinstance(e, dict):
                    continue
                m = str(e.get("message") or e.get("type") or "").strip()
                det = str(e.get("details") or "").strip()
                if m or det:
                    parts.append(f"{cls}: {m}" + (f" ({det})" if det else ""))
    return "；".join(parts)[:600] if parts else json.dumps(resp, ensure_ascii=False)[:400]


_OBJECT_INFO_CACHE: dict[str, tuple[float, dict]] = {}
_OBJECT_INFO_LOCK = threading.Lock()


def _comfy_object_info(base: str, ttl: float = 30.0) -> dict:
    """读取 ComfyUI /object_info（缓存 30 秒）；失败返回空 dict 不阻塞提交。"""
    key = base.rstrip("/")
    now = time.time()
    with _OBJECT_INFO_LOCK:
        hit = _OBJECT_INFO_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    try:
        raw = _get_json(key + "/object_info")
        obj = raw if isinstance(raw, dict) else {}
    except Exception as e:
        error_log.swallow("media_gen._comfy_object_info", e)
        obj = {}
    with _OBJECT_INFO_LOCK:
        if len(_OBJECT_INFO_CACHE) > 8:
            _OBJECT_INFO_CACHE.clear()
        _OBJECT_INFO_CACHE[key] = (now, obj)
    return obj


def _preflight_graph(base: str, graph: dict) -> None:
    """用 /object_info 做提交前校验：缺节点/模型文件时给出可读错误，而不是等 ComfyUI 拒绝。"""
    info = _comfy_object_info(base)
    if not info:
        return
    missing = sorted({str(n.get("class_type") or "") for n in graph.values()
                      if isinstance(n, dict)
                      and str(n.get("class_type") or "") not in info})
    if missing:
        raise MediaError("media.err.node_missing", nodes=", ".join(missing))
    bad: list[str] = []
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "")
        spec = info.get(cls) or {}
        inputs_spec = spec.get("input") if isinstance(spec, dict) else {}
        if not isinstance(inputs_spec, dict):
            continue
        req = inputs_spec.get("required") if isinstance(inputs_spec.get("required"), dict) else {}
        opt = inputs_spec.get("optional") if isinstance(inputs_spec.get("optional"), dict) else {}
        vals = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        for field, val in vals.items():
            if field not in req and field not in opt:
                continue
            if not isinstance(val, str):
                continue
            fs = req.get(field) if field in req else opt.get(field)
            if not isinstance(fs, (list, tuple)) or not fs:
                continue
            choices = fs[0]
            if isinstance(choices, list) and choices and all(isinstance(x, str) for x in choices):
                if val not in choices:
                    bad.append(f"{cls}.{field}={val!r}")
            elif isinstance(choices, list) and not choices:
                # 例如 ComfyUI 里没有任何 checkpoint / VAE
                bad.append(f"{cls}.{field}={val!r} (无可选项)")
    if bad:
        raise MediaError("media.err.model_invalid", items=", ".join(bad[:6]))


class _ComfyProgressWatcher:
    """可选 /ws 进度监听：记录当前节点、步骤和节点异常，不阻塞主轮询。"""

    def __init__(self, base: str, client_id: str):
        self.base = base.rstrip("/")
        self.client_id = client_id
        self.stop = threading.Event()
        self._conn = None
        self._lock = threading.Lock()
        self.state: dict = {"progress": None, "node": "", "error": None,
                            "prompt_id": "", "done": False}
        self.thread = None

    def start(self) -> None:
        if not self.base.startswith(("http://", "https://")):
            return
        try:
            import websockets  # noqa: F401
        except Exception:
            return
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="comfy-ws-progress")
        self.thread.start()

    def _ws_url(self) -> str:
        u = urllib.parse.urlsplit(self.base)
        scheme = "wss" if u.scheme == "https" else "ws"
        host = u.hostname or "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if u.port:
            host = f"{host}:{u.port}"
        return f"{scheme}://{host}/ws?clientId={self.client_id}"

    def _run(self) -> None:
        try:
            from websockets.sync.client import connect
            with connect(self._ws_url(), open_timeout=2.0, close_timeout=1.0,
                         max_size=None) as ws:
                self._conn = ws
                while not self.stop.is_set():
                    try:
                        raw = ws.recv(timeout=0.5)
                    except TimeoutError:
                        continue
                    except Exception as e:
                        error_log.swallow("media_gen._ComfyProgressWatcher.recv", e)
                        break
                    if isinstance(raw, (bytes, bytearray)):
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    self._handle(msg)
        except Exception as e:
            error_log.swallow("media_gen._ComfyProgressWatcher", e)
        finally:
            self._conn = None

    def _handle(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        typ = str(msg.get("type") or "")
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        mid = str(data.get("prompt_id") or msg.get("prompt_id") or "")
        with self._lock:
            cur_pid = str(self.state.get("prompt_id") or "")

            def _ours() -> bool:
                # 同实例可能并行其他任务：带不匹配 prompt_id 的事件（包括错误/中断）一律忽略；
                # 当前 prompt_id 尚未由 execution_start 确定时，也不采纳带 id 的事件。
                if not mid:
                    return True
                return bool(cur_pid) and mid == cur_pid

            if typ == "execution_start" and mid:
                self.state["prompt_id"] = mid
            elif typ == "progress":
                if _ours():
                    self.state["progress"] = (data.get("value"), data.get("max"))
                    self.state["node"] = str(data.get("node") or "")
            elif typ == "executing":
                if _ours():
                    node = data.get("node")
                    self.state["node"] = str(node or "")
                    if node in (None, ""):
                        self.state["done"] = True
            elif typ == "execution_error":
                if _ours():
                    self.state["error"] = {
                        "node": str(data.get("node_type") or data.get("node_id") or ""),
                        "message": str(data.get("exception_message")
                                       or data.get("exception_type") or "").strip(),
                    }
            elif typ == "execution_interrupted":
                if _ours():
                    self.state["interrupted"] = True

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self.state)

    def expect(self, prompt_id: str) -> None:
        """POST /prompt 成功后就锁定目标任务，避免其他并发任务的 WS 事件干扰。"""
        pid = str(prompt_id or "")
        if not pid:
            return
        with self._lock:
            self.state["prompt_id"] = pid

    def close(self) -> None:
        """幂等关闭：通知线程退出、关闭连接并短暂等待线程收尾。"""
        self.stop.set()
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception as e:
                error_log.swallow("media_gen._ComfyProgressWatcher.close", e)
        t = self.thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=2.0)
            except Exception as e:
                error_log.swallow("media_gen._ComfyProgressWatcher.close.join", e)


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
    base = base.rstrip("/")
    try:
        _get_json(base + "/system_stats")
    except Exception as e:
        raise MediaError("media.err.unreachable", base=base, detail=str(e)[:300]) from e
    _preflight_graph(base, graph)
    client_id = uuid.uuid4().hex
    watcher = _ComfyProgressWatcher(base, client_id)
    watcher.start()
    try:
        resp = json.loads(_req(base + "/prompt",
                               {"prompt": graph, "client_id": client_id}
                               ).decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
            obj = json.loads(raw or "{}")
            detail = _prompt_error_text(obj) if isinstance(obj, dict) else raw[:400]
        except Exception:
            detail = f"HTTP {e.code}"
        watcher.close()
        raise MediaError("media.err.prompt", detail=detail)
    pid = resp.get("prompt_id")
    if not pid:
        # 节点类型缺失、模型名不存在等提交期错误都在这里
        watcher.close()
        detail = _prompt_error_text(resp)
        raise MediaError("media.err.prompt", detail=detail)
    watcher.expect(pid)
    t0 = time.time()
    last = 0
    last_prog = None
    last_node = ""
    try:
        while time.time() - t0 < timeout:
            if cancel is not None and cancel.is_set():
                _cancel_comfy(base, pid)
                raise MediaError("media.err.cancelled")
            snap = watcher.snapshot()
            if snap.get("error"):
                errinfo = snap["error"]
                raise MediaError("media.err.node",
                                 node=str(errinfo.get("node") or "?"),
                                 error=str(errinfo.get("message") or "")[:500])
            if snap.get("interrupted"):
                raise MediaError("media.err.cancelled")
            now = time.time()
            prog = snap.get("progress")
            node_now = str(snap.get("node") or "")
            if on_progress:
                if prog and prog != last_prog:
                    val, mx = prog
                    try:
                        pct = f" {int(val)}/{int(mx)} 步" if mx else ""
                    except Exception:
                        pct = ""
                    on_progress(f"生成中…{pct}（{int(now - t0)}s）")
                    last_prog = prog
                    last = now
                elif node_now and node_now != last_node and node_now not in ("", "None"):
                    on_progress(f"生成中… 执行节点 {node_now}（{int(now - t0)}s）")
                    last = now
                elif now - last > 10:
                    on_progress(f"生成中… {int(now - t0)}s")
                    last = now
            last_node = node_now
            time.sleep(1.5)
            entry = _get_json(f"{base}/history/{pid}").get(pid)
            if not entry:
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
    finally:
        watcher.close()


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
               "inputs": {"images": ["9", 0], "fps": float(VIDEO_FPS)}},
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
               "inputs": {"images": ["10", 0], "fps": float(VIDEO_FPS)}},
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
                  on_progress, cancel=None) -> Path:
    body = {"model": model, "prompt": prompt, "size": f"{width}x{height}",
            "n": 1, "response_format": "b64_json"}
    h = _openai_headers(key)
    h["Content-Type"] = "application/json"
    raw = _req_retry(base.rstrip("/") + "/images/generations", body, headers=h,
                     timeout=300, retry_5xx=False, cancel=cancel)
    obj = json.loads(raw.decode() or "{}")
    dest = _save_media(obj, out_dir, "media", ".png")
    if on_progress:
        on_progress(f"已保存 {dest.name}")
    return dest


def _openai_edit(base, key, model, prompt, *, image: Path, width, height,
                 out_dir, on_progress, path="/images/edits", cancel=None) -> Path:
    fields = {"model": model, "prompt": prompt,
              "size": f"{width}x{height}", "n": 1,
              "response_format": "b64_json"}
    body, ctype = _multipart(fields, "image", image)
    h = _openai_headers(key)
    h["Content-Type"] = ctype
    raw = _req_retry(base.rstrip("/") + path, raw=body, headers=h, timeout=300,
                     retry_5xx=False, cancel=cancel)
    obj = json.loads(raw.decode() or "{}")
    dest = _save_media(obj, out_dir, "edit", ".png")
    if on_progress:
        on_progress(f"已保存 {dest.name}")
    return dest


def _openai_video(base, key, model, prompt, *, image: Path | None,
                  width, height, length, out_dir, on_progress,
                  timeout: float = 1800, path="/videos/generations",
                  status_path="/videos", cancel=None) -> Path:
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
            raw = _req_retry(base + path, payload, headers=h_json, timeout=300,
                             retry_5xx=False, cancel=cancel)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                raise
            fields = {**body, "model": model}
            mp, ctype = _multipart(fields, "input_reference", Path(image))
            h_mp = dict(h, **{"Content-Type": ctype})
            raw = _req_retry(base + path, raw=mp, headers=h_mp, timeout=300,
                             retry_5xx=False, cancel=cancel)
    else:
        h_json = dict(h, **{"Content-Type": "application/json"})
        raw = _req_retry(base + path, body, headers=h_json, timeout=300,
                         retry_5xx=False, cancel=cancel)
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
    fails = 0
    while time.time() - t0 < timeout:
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            raise MediaError("media.err.cancelled")
        time.sleep(2)
        try:
            cur = _get_json(f"{base}{status_path}/{job}")
        except Exception as e:
            fails += 1
            if fails >= 8:
                raise MediaError("media.err.generic",
                                 detail=f"status query failed: {str(e)[:160]}")
            error_log.swallow("media_gen._openai_video.status", e)
            continue
        fails = 0
        inner = cur.get("data") if isinstance(cur.get("data"), dict) else cur
        status = str(inner.get("status") or cur.get("status") or "").lower()
        prog = (inner.get("progress") if isinstance(inner, dict) else None)
        if prog is None and isinstance(cur, dict):
            prog = cur.get("progress")
        if on_progress and prog is not None:
            try:
                on_progress(f"生成中… {float(prog):g}%")
            except (TypeError, ValueError):
                pass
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


_ACESTEP_AUDIO_EXT = {".mp3", ".wav", ".flac", ".ogg", ".opus", ".aac", ".m4a"}
ACESTEP_DEFAULT_BASE = "http://127.0.0.1:8001"


def _acestep_result_ref(item: dict) -> str:
    """从 /query_result 的单个任务对象里取音频引用。

    官方格式：item["result"] 是 JSON 字符串，解析后元素含
    ``{"file": "/v1/audio?path=...", "status": 1, ...}``。
    同时兼容历史/第三方响应里的 audio_paths、first_audio_path 与顶层 file。
    """
    candidates: list[str] = []
    try:
        res = json.loads(item.get("result") or "[]")
        if isinstance(res, dict):
            res = [res]
        if isinstance(res, list):
            for r in res:
                if not isinstance(r, dict):
                    continue
                for key in ("file", "first_audio_path"):
                    if r.get(key):
                        candidates.append(str(r[key]))
                paths = r.get("audio_paths") or []
                if paths:
                    candidates.append(str(paths[0]))
    except Exception as e:
        error_log.swallow("media_gen._acestep_audio.result", e)
    if item.get("file"):
        candidates.append(str(item["file"]))
    for c in candidates:
        if c.strip():
            return c.strip()
    return ""


def _acestep_loopback(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _url_port(u: urllib.parse.ParseResult) -> int:
    return u.port or (443 if u.scheme == "https" else 80)


def _acestep_download(base: str, ref: str) -> tuple[str, str, str]:
    """把官方音频引用解析成 (下载 URL, 允许的本地回退路径, 扩展名)。

    ref 可能是：
      * ``/v1/audio?path=%2Ftmp%2Fx.wav`` —— 官方相对 URL（最常见）
      * ``http://host:8001/v1/audio?path=...`` —— 完整 URL
      * ``/tmp/x.mp3`` / ``C:\\x.mp3`` —— 服务端本地路径

    安全边界（服务端响应不可信）：
      * 完整 URL 的 origin 必须与 base 一致，或指向回环地址，避免被当成 SSRF 跳板；
      * 仅在 base 为回环地址且路径为音频后缀时才允许本地直读回退，
        防止远程/恶意服务借 ``path`` 把本机任意文件拷进 workspace。
    """
    parsed = urllib.parse.urlparse(ref)
    base_u = urllib.parse.urlparse(base)
    qs = urllib.parse.parse_qs(parsed.query)
    qpath = urllib.parse.unquote((qs.get("path") or [""])[0])
    is_audio_endpoint = parsed.path.rstrip("/") in ("/v1/audio", "v1/audio")
    if parsed.scheme in ("http", "https"):
        same_origin = (parsed.scheme, parsed.netloc.lower()) == (
            base_u.scheme, base_u.netloc.lower())
        both_loopback_same_port = (
            parsed.scheme == base_u.scheme
            and _acestep_loopback(base_u.hostname or "")
            and _acestep_loopback(parsed.hostname or "")
            and _url_port(parsed) == _url_port(base_u))
        if not (same_origin or both_loopback_same_port):
            raise MediaError("media.err.acestep_failed",
                             detail="audio URL host not allowed")
        url = ref
    elif is_audio_endpoint or "path=" in parsed.query:
        url = base + (ref if ref.startswith("/") else "/" + ref)
    else:
        url = base + "/v1/audio?path=" + urllib.parse.quote(ref, safe="")
    local = qpath if qpath else ("" if is_audio_endpoint else ref)
    local = urllib.parse.unquote(local or "")
    ext = Path(local or parsed.path).suffix.lower()
    if ext not in _ACESTEP_AUDIO_EXT:
        ext = ".mp3"
    # 本地直读只在本机 ACE-Step + 音频路径下放行
    if not (_acestep_loopback(base_u.hostname or "")
            and Path(local).suffix.lower() in _ACESTEP_AUDIO_EXT):
        local = ""
    return url, local, ext


def _acestep_audio(base: str, api_key: str, model: str, prompt: str, *,
                   duration: float = 0, steps: int = 0, seed: int | None = None,
                   out_dir: Path,
                   on_progress: Callable[[str], None] | None = None,
                   cancel=None, timeout: float | None = None,
                   options: dict | None = None) -> Path:
    """ACE-Step 1.5 REST API（acestep-api）：/release_task → 轮询 /query_result → /v1/audio。"""
    base = (base or "").strip().rstrip("/")
    if not base:
        raise MediaError("media.err.no_base")
    key = (api_key or "").strip()
    auth = {"Authorization": f"Bearer {key}"} if key and key != "local" else {}
    if timeout is None:
        timeout = DEFAULT_AUDIO_TIMEOUT
    # WAV 由 soundfile 直接写出，不依赖系统 ffmpeg；可选其它格式
    opts = options if isinstance(options, dict) else {}
    fmt = str(opts.get("audio_format") or "wav").strip().lower() or "wav"
    if fmt not in ("wav", "wav32", "mp3", "flac", "opus", "aac"):
        fmt = "wav"
    payload = {"prompt": prompt, "audio_format": fmt}
    if model:
        payload["model"] = model
    if duration and duration > 0:
        payload["audio_duration"] = float(duration)
    if steps and steps > 0:
        payload["inference_steps"] = int(steps)
    if seed is not None and seed >= 0:
        payload["seed"] = int(seed)
        payload["use_random_seed"] = False
    else:
        payload["use_random_seed"] = True
    # 可选 ACE-Step 1.5 参数（仅用户显式配置/请求时携带，不改变默认请求）
    lyrics = str(opts.get("lyrics") or "").strip()
    if lyrics:
        payload["lyrics"] = lyrics
    for okey, pkey, conv in (
            ("guidance_scale", "guidance_scale", float),
            ("bpm", "bpm", int),
            ("key_scale", "key_scale", str),
            ("time_signature", "time_signature", str),
            ("vocal_language", "vocal_language", str),
            ("task_type", "task_type", str),
            ("shift", "shift", float)):
        val = opts.get(okey)
        if val is None or str(val).strip() == "":
            continue
        try:
            payload[pkey] = conv(val)
        except (TypeError, ValueError):
            continue
    if str(opts.get("thinking") or "").strip().lower() in ("1", "true", "yes", "on"):
        payload["thinking"] = True
    try:
        raw = _req(base + "/release_task", payload, headers=auth, timeout=30)
        resp = json.loads(raw.decode() or "{}")
    except urllib.error.HTTPError as e:
        # 服务可达但请求被拒（400/422 等），要把服务端错误显示出来，别报“连不上”
        try:
            body = e.read().decode(errors="replace").strip()[:200]
        except Exception:
            body = ""
        raise MediaError("media.err.acestep_failed",
                         detail=f"HTTP {e.code}: {body or e.reason}")
    except Exception as e:
        raise MediaError("media.err.acestep_unreachable", base=base,
                         detail=f"{type(e).__name__}: {str(e)[:160]}")
    if resp.get("error"):
        raise MediaError("media.err.acestep_failed", detail=str(resp["error"])[:200])
    task_id = str(((resp.get("data") or {}).get("task_id")) or "")
    if not task_id:
        raise MediaError("media.err.acestep_failed", detail="no task_id")
    if on_progress:
        on_progress(f"ACE-Step 已提交任务 {task_id[:10]}")

    deadline = time.monotonic() + float(timeout or DEFAULT_AUDIO_TIMEOUT)
    ref = ""
    fails = 0
    while True:
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            raise MediaError("media.err.cancelled")
        if time.monotonic() > deadline:
            raise MediaError("media.err.timeout", seconds=int(timeout or DEFAULT_AUDIO_TIMEOUT))
        try:
            raw = _req(base + "/query_result", {"task_id_list": [task_id]},
                       headers=auth, timeout=30)
            q = json.loads(raw.decode() or "{}")
        except Exception as e:
            fails += 1
            if fails >= 10:
                raise MediaError("media.err.acestep_failed",
                                 detail=f"query failed {fails} times: {str(e)[:120]}")
            error_log.swallow("media_gen._acestep_audio.query", e)
            time.sleep(1.5)
            continue
        fails = 0
        # 顶层错误 / 非 200 码要立即报出，别当成“排队中”一直轮询到超时
        if q.get("error"):
            raise MediaError("media.err.acestep_failed", detail=str(q["error"])[:200])
        code = q.get("code")
        if code is not None and str(code) not in ("200", "0"):
            raise MediaError("media.err.acestep_failed", detail=f"query code={code}")
        items = q.get("data") or []
        item = items[0] if items and isinstance(items[0], dict) else {}
        status = int(item.get("status") or 0)
        if status == 2:
            detail = str(item.get("error") or item.get("stage") or "failed")[:200]
            raise MediaError("media.err.acestep_failed", detail=detail)
        if status == 1:
            ref = _acestep_result_ref(item)
            if not ref:
                raise MediaError("media.err.acestep_failed", detail="completed without audio")
            break
        time.sleep(1.5)

    url, local, ext = _acestep_download(base, ref)
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        raise MediaError("media.err.cancelled")
    # 优先走官方 /v1/audio 下载（服务端路径，也可跨机），失败再试受限的本地直读。
    # 下载必须禁重定向：否则服务端可用 302 把请求引到校验过的 origin 之外（SSRF）。
    data = b""
    try:
        data = _req_noredirect(url, headers=auth, timeout=60)
    except urllib.error.HTTPError as e:
        code = int(e.code or 0)
        if 300 <= code < 400:
            raise MediaError("media.err.acestep_failed",
                             detail=f"audio download redirect not allowed (HTTP {code})")
        error_log.swallow("media_gen._acestep_audio.download", e)
        if local and not (cancel is not None
                          and getattr(cancel, "is_set", lambda: False)()):
            lp = Path(local)
            if lp.is_file():
                data = lp.read_bytes()
    except Exception as e:
        error_log.swallow("media_gen._acestep_audio.download", e)
        if local and not (cancel is not None
                          and getattr(cancel, "is_set", lambda: False)()):
            lp = Path(local)
            if lp.is_file():
                data = lp.read_bytes()
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        raise MediaError("media.err.cancelled")
    if len(data) < 1000:
        raise MediaError("media.err.acestep_failed", detail="audio download empty")
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"acestep_{int(time.time())}_{uuid.uuid4().hex[:6]}{ext}"
    dest.write_bytes(data)
    return dest


class _ProbeNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_PROBE_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _ProbeNoRedirect())
# 音频下载用：不跟随重定向（保留系统代理设置，与 _req 的默认行为一致）
_DL_OPENER = urllib.request.build_opener(_ProbeNoRedirect())


def _req_noredirect(url: str, headers: dict | None = None,
                    timeout: float = 60) -> bytes:
    h = {"User-Agent": "localharness-media"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h, method="GET")
    with _DL_OPENER.open(req, timeout=timeout) as r:
        return r.read()


def _valid_http_url(base: str) -> bool:
    try:
        u = urllib.parse.urlsplit(str(base or ""))
    except Exception:
        return False
    return u.scheme in ("http", "https") and bool(u.hostname)


def _probe_http(url: str, method: str = "GET", payload: dict | None = None,
                timeout: float = 1.5) -> tuple[int, bytes]:
    """只读 HTTP 探针：不走系统代理、不跟随重定向；HTTP 错误码也作为结果返回。"""
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "localharness-media-probe")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _PROBE_OPENER.open(req, timeout=timeout) as r:
            return int(getattr(r, "status", 200) or 200), r.read(65536)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(65536)
        except Exception:
            body = b""
        return int(e.code or 0), body


def probe_media(base: str, timeout: float = 1.5) -> dict:
    """探测图片/视频媒体接口（只读，不发送 API key）。

    返回 {"ok": bool, "kind": "comfyui"|"openai"|"", "detail": str}。
    """
    b = (base or "").strip().rstrip("/")
    if not _valid_http_url(b):
        return {"ok": False, "kind": "", "detail": "invalid url"}
    try:
        code, body = _probe_http(b + "/system_stats", timeout=timeout)
        if code == 200:
            try:
                obj = json.loads(body.decode("utf-8", "replace") or "{}")
            except Exception:
                obj = None
            if isinstance(obj, dict) and ("system" in obj or "devices" in obj):
                sysinfo = obj.get("system") if isinstance(obj.get("system"), dict) else {}
                return {"ok": True, "kind": "comfyui",
                        "detail": str(sysinfo.get("comfyui_version") or "")}
    except Exception as e:
        error_log.swallow("media_gen.probe_media.system_stats", e)
    try:
        code, body = _probe_http(b + "/models", timeout=timeout)
        if code in (401, 403):
            return {"ok": True, "kind": "openai", "detail": "auth"}
        if 200 <= code < 300:
            try:
                obj = json.loads(body.decode("utf-8", "replace") or "{}")
            except Exception:
                obj = None
            if isinstance(obj, dict) and isinstance(obj.get("data"), list):
                return {"ok": True, "kind": "openai", "detail": ""}
            return {"ok": True, "kind": "openai", "detail": "http"}
        return {"ok": False, "kind": "", "detail": f"HTTP {code}"}
    except Exception as e:
        return {"ok": False, "kind": "", "detail": f"{type(e).__name__}: {str(e)[:120]}"}


def probe_acestep(base: str, timeout: float = 1.5) -> dict:
    """探测 ACE-Step REST 服务：优先 /health、/v1/models，最后兼容旧版 /query_result。

    HTTP 有应答即视为服务在监听；返回 {"ok": bool, "detail": "acestep"|"HTTP n"|错误原因}。
    """
    b = (base or "").strip().rstrip("/")
    if not _valid_http_url(b):
        return {"ok": False, "detail": "invalid url"}
    last_err = ""
    for path, method, payload in (
            ("/health", "GET", None),
            ("/v1/models", "GET", None),
            ("/query_result", "POST", {"task_id": "probe"})):
        try:
            code, body = _probe_http(b + path, method=method,
                                     payload=payload, timeout=timeout)
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:120]}"
            continue
        looks = False
        try:
            obj = json.loads(body.decode("utf-8", "replace") or "{}")
            looks = isinstance(obj, dict) and any(
                k in obj for k in ("data", "code", "error", "status", "models"))
        except Exception:
            looks = False
        return {"ok": True, "detail": "acestep" if looks else f"HTTP {code}"}
    return {"ok": False, "detail": last_err or "no response"}


def media_kind_available(kind: str, model: str) -> bool:
    """直接生成面板的类型可用性：i2i 只有 Chroma 模型能用。"""
    k = (kind or "").strip().lower()
    if k == "i2i":
        return _is_chroma(model or "")
    return k in ("image", "video", "i2v", "audio")


def generate(*, protocol: str, base: str, api_key: str, model: str, kind: str,
             prompt: str, image: Path | None = None, width: int = 0,
             height: int = 0, length: int = 33, steps: int = 0, seed: int | None = None,
             out_dir: Path, on_progress: Callable[[str], None] | None = None,
             video_base: str = "", video_model: str = "", i2v_model: str = "",
             video_clip: str = "", video_vae: str = "",
             openai_edit_path: str = "/images/edits",
             openai_video_path: str = "/videos/generations",
             openai_status_path: str = "/videos",
             audio_base: str = "", audio_model: str = "", audio_duration: float = 0,
             audio_options: dict | None = None,
             video_duration: float = 0,
             cancel=None, timeout: float | None = None) -> Path:
    """统一入口。kind ∈ image / i2i / video / i2v / audio；返回产出文件路径（在 out_dir 下）。

    video_base 留空表示沿用 base；音频固定走 ACE-Step 1.5，audio_base 留空用默认 8001；
    cancel 是 threading.Event，置位即中断。
    """
    protocol = (protocol or "auto").strip().lower()
    kind = (kind or "image").lower()
    base = (base or "").strip()
    if kind == "audio":
        # 音乐生成固定走 ACE-Step 1.5 REST API，不受 MEDIA_PROTOCOL 影响；
        # 绝不回退到 ComfyUI 的 base，避免误请求 8188。
        protocol = "acestep"
        audio_url = (audio_base or "").strip() or ACESTEP_DEFAULT_BASE
        return _acestep_audio(
            audio_url, api_key,
            (audio_model or "").strip() or model, prompt,
            duration=float(audio_duration or 0),
            steps=int(steps or 0), seed=seed,
            out_dir=out_dir, on_progress=on_progress,
            cancel=cancel,
            options=audio_options,
            timeout=timeout if timeout is not None else DEFAULT_AUDIO_TIMEOUT)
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
        if kind in ("video", "i2v"):
            timeout = DEFAULT_VIDEO_TIMEOUT
        elif kind == "audio":
            timeout = DEFAULT_AUDIO_TIMEOUT
        else:
            timeout = DEFAULT_IMAGE_TIMEOUT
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
        width = width or (832 if kind in ("video", "i2v") else 1024)
        height = height or (480 if kind in ("video", "i2v") else 1024)
        steps = steps or 12
        if kind in ("video", "i2v") and video_duration and video_duration > 0:
            length = video_frames_for_duration(video_duration)
        if kind in ("video", "i2v") and length < 5:
            length = 33
        if kind in ("video", "i2v") and length and (length - 1) % 4:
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
                                 on_progress=on_progress, cancel=cancel)
        if kind == "i2i":
            if image is None or not Path(image).is_file():
                raise MediaError("media.err.image_required")
            return _openai_edit(base, api_key, model, prompt, image=Path(image),
                                width=width, height=height, out_dir=out_dir,
                                on_progress=on_progress,
                                path=openai_edit_path or "/images/edits",
                                cancel=cancel)
        if kind in ("video", "i2v"):
            if kind == "i2v" and (image is None or not Path(image).is_file()):
                raise MediaError("media.err.image_required")
            return _openai_video(base, api_key, model, prompt, image=image,
                                 width=width, height=height, length=length,
                                 out_dir=out_dir, on_progress=on_progress,
                                 timeout=timeout,
                                 path=openai_video_path or "/videos/generations",
                                 status_path=openai_status_path or "/videos",
                                 cancel=cancel)
        raise MediaError("media.err.unknown_kind", kind=kind)
    raise MediaError("media.err.unknown_protocol", protocol=protocol)
