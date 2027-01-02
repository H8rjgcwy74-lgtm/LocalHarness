"""
config_store.py — 本地 / 云模型配置统一读写 .env

目标：GUI 里改 URL、model、API key，不再手改文件或碰终端。
  * .env 在脚本同级目录（跟随文件夹搬走），含 key，已 gitignore
  * 保存时原子写 + 权限收紧（Unix 0600），并同步 os.environ → 立即生效
  * 审计只记"哪些键变了 + key 的哈希",绝不记 key 明文
"""

from __future__ import annotations
import error_log

import os
import sys
import json
import hashlib
import logging
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("harness")
_CONFIG_LOCK = threading.RLock()

import app_paths
from atomic_write import atomic_write

# 打包后 .env 不能放 bundle（可能只读/每次重置），统一写到用户数据目录
ENV_PATH = app_paths.env_path()

DEFAULTS = {
    # 配置格式版本：2 起 LOCAL_MAX_TOKENS 默认留空（跟随服务端上限）；
    # 3 起 HARNESS_POISON_REVIEW_TIMEOUT 默认 120 秒。
    # 读旧 .env 时把旧默认迁移成新默认；保存后写入当前版本，之后显式填旧值仍生效。
    "CONFIG_SCHEMA_VERSION": "3",
    "LOCAL_BASE_URL": "http://127.0.0.1:1235/v1",
    "LOCAL_MODEL": "minicpm5-15b-a2.5b-mlx",
    "LOCAL_API_KEY": "local",
    "LOCAL_TEMPERATURE": "0.3",
    "LOCAL_MAX_TOKENS": "",
    "LOCAL_TIMEOUT": "240",
    "DATA_BASE_URL": "",
    "DATA_MODEL": "",
    "DASHSCOPE_API_KEY": "",
    "CLOUD_TIMEOUT": "120",
    # ask_cloud 查询上限：达到该长度即拒绝；默认 20（即最多 19 字符）
    "HARNESS_CLOUD_QUERY_LIMIT": "20",
    # 高级权限开关（默认关闭；agent 无法修改本文件，见 harness_core 禁区）
    "HARNESS_FULL_ACCESS": "0",   # 1 = agent 可读写账户权限范围内的任意文件
    "HARNESS_ALLOW_EXEC": "0",    # 1 = 注册 run_bash/run_python（每条仍需 GUI 确认）
    "HARNESS_ALLOW_SKILL_WRITE": "0",  # 1 = 注册 create_skill（只能新建、禁覆盖、禁 .trusted，每条需 GUI 确认）
    "HARNESS_ALLOW_WEB_FETCH": "0",   # 1 = 注册 web_fetch（公网 http(s)，禁内网/元数据/重定向，每条需 GUI 确认）
    "HARNESS_ALLOW_MCP": "0",         # 1 = 启用 MCP 工具（只注册 mcp.json 里勾选过的工具，每条仍需 GUI 确认）
    "HARNESS_ALLOW_DSH_PLUGINS": "0", # 1 = 启用 DSH/Cordis 插件兼容层（实验性；按 plugins.json 加载，需 Node.js）
    "HARNESS_ALLOW_MEDIA": "0",       # 1 = 注册 generate_media（后台提交图片/视频生成，每条仍需 GUI 确认）
    "HARNESS_ALLOW_SPEECH": "0",      # 1 = 注册 speak_text（按次语音合成，每条仍需 GUI 确认）
    # 疑似 AI 被投毒警告：独立观察员模型 + 蜜罐诱饵（默认开启；云端观察员仍默认禁止）
    "HARNESS_POISON_GUARD": "1",          # 1 = 开启（只在有不可信来源 + 受守卫动作时触发观察员）
    "HARNESS_POISON_REVIEWER": "auto",    # auto | off | local | dedicated | cloud
    "HARNESS_POISON_REVIEW_TIMEOUT": "120", # 秒（1–600）
    "HARNESS_POISON_ALLOW_CLOUD": "0",    # 1 = 允许把截断片段发给云端模型评审（默认禁止）
    "HARNESS_POISON_REVIEW_BASE_URL": "", # 专用评审端点（OpenAI 兼容，可选）
    "HARNESS_POISON_REVIEW_MODEL": "",    # 专用评审模型名（可选）
    "HARNESS_POISON_REVIEW_API_KEY": "",  # 专用/云端评审 API key（按 secret 掩码，不记日志）
    "HARNESS_POISON_CANARY": "1",         # 1 = 启用蜜罐诱饵文件（默认开启，跟随总开关）
    "HARNESS_AUTO_APPROVE_READONLY": "0",  # 1 = 自动放行只读 bash（ls/cat/grep 等，仅 workspace）
    # 审批模式：manual = 每次 GUI 确认；observer = 观察员低风险自动放行（中/高/不可用回退手动）；
    # allow_all = 跳过普通确认（不推荐；沙箱/关键词等闸门仍生效，观察员高危/蜜罐仍弹窗暂停）
    "HARNESS_APPROVAL_MODE": "manual",
    # 上下文压缩（发送侧折叠旧消息；会话记录与 self.history 永不改动）+ 历史回查（只读）
    "HARNESS_CONTEXT_WINDOW": "16384",  # 手动回退值；自动跟随时以检测到的服务端上下文为准
    "HARNESS_CTX_AUTO_WINDOW": "1",     # 1 = 自动跟随检测到的模型上下文；0 = 只用手动值
    "HARNESS_CTX_COMPACT": "auto",      # auto = 超阈值自动折叠；off = 关闭
    "HARNESS_CTX_TRIGGER": "0.80",      # 达到窗口该比例才允许自动压缩
    "HARNESS_CTX_TARGET": "0.20",       # 压缩目标：占窗口比例
    "HARNESS_CTX_KEEP_TURNS": "3",      # 最少保留的最近用户回合数
    "HARNESS_HISTORY_TOOLS": "1",       # 1 = 注册 search_history / read_history（只读、默认只限当前会话）
    "HARNESS_HISTORY_TOOL_MAX": "2000", # 历史检索时单条工具结果最多显示多少字符；0 = 不截断
    # 长期记忆写入门槛：always = 主 agent 弹确认后直接落盘；pending = 一律进待批准队列
    "HARNESS_MEMORY_CONFIRM": "always",
    # 任务与超时（用户可调；秒）
    "HARNESS_JOB_TIMEOUT": "600",       # run_bash/run_python/spawn_job 的单次上限（也是默认值）
    "HARNESS_TASK_WAIT": "3600",        # 同一回合最多等后台结果多久，超出后由自动唤醒续跑
    "HARNESS_CHILD_TIMEOUT": "1800",    # 后台子代理（spawn_child）单任务墙钟上限（秒）
    # 关窗行为：空 = 按平台默认（macOS 转后台继续运行；Windows/Linux 直接退出）
    # 1 = 关闭窗口后留在后台；0 = 关闭窗口即退出。任何平台都可显式设置。
    "CLOSE_TO_BACKGROUND": "",
    # 执行前硬拦截关键词（逗号分隔，大小写不敏感，命中直接拒绝不弹确认）
    "HARNESS_BLOCK_KEYWORDS": ".env,sk-",
    # 用户自定义的“禁止 agent 访问”文件夹：JSON 列表
    # [{"path": "/abs/path", "recursive": true}]
    "HARNESS_DENY_DIRS": "[]",
    # 沙箱额外授权文件夹：JSON 列表（Windows 始终生效；macOS/Linux 仅 strict 模式）
    # [{"path": "D:\\work", "read_only": false}]
    "HARNESS_SANDBOX_EXTRA_DIRS": "[]",
    # MCP / DSH 外部扩展进程的读写范围：follow=跟随主 agent 执行沙箱（默认）；
    # strict=仅工作区/临时目录/额外授权文件夹/运行时；narrow=普通用户文件可读写，只拒绝
    # .env、审计/会话/日志、配置、程序源码写入等敏感路径（仅 macOS/Linux；Windows 与 strict
    # 等效）；off=全放开。修改后对之后启动或重启的 MCP server / DSH sidecar 生效。
    "HARNESS_MCP_FS_MODE": "follow",
    "HARNESS_DSH_FS_MODE": "follow",
    # MCP / DSH 子进程默认剔除密钥类环境变量；这里用逗号/分号/空白分隔列出显式保留的变量名。
    "HARNESS_EXT_ENV_ALLOW": "",
    # 执行沙箱：off = 关闭；narrow = 默认放行、只拒绝读/写关键路径；
    # strict = 仅允许工作区、专用临时目录与额外授权文件夹（默认；macOS seatbelt / Linux bwrap；
    # Windows AppContainer 始终为允许列表模式，narrow/strict 等效）
    # 沙箱不可用时：confirm = 退回逐条确认；fail = 直接拒绝执行
    "HARNESS_EXEC_SANDBOX": "strict",
    "HARNESS_SANDBOX_FALLBACK": "confirm",
    "HARNESS_SANDBOX_BWRAP": "",      # 手动指定 bwrap 路径
    # L0：执行类子进程的环境清洗（剔除 key/token/secret 等变量）
    "HARNESS_EXEC_ENV_CLEAN": "1",
    "HARNESS_EXEC_ENV_ALLOW": "",     # 逗号分隔，显式保留的变量名
    # 媒体生成（直接生成 / 原生工具）：用户自己填接口地址与模型
    "MEDIA_PROTOCOL": "auto",                         # auto | comfyui | openai | acestep
    "MEDIA_BASE_URL": "http://127.0.0.1:8188",
    "MEDIA_MODEL": "sdxl_lightning_4step.safetensors",  # ComfyUI checkpoint / OpenAI 模型名
    "MEDIA_IMAGE_WIDTH": "1024",        # 图片 / 图生图宽度（像素）
    "MEDIA_IMAGE_HEIGHT": "1024",       # 图片 / 图生图高度（像素）
    "MEDIA_API_KEY": "local",
    # 音乐生成（ACE-Step 1.5 REST API，acestep-api 默认 8001；也复用 MEDIA_API_KEY 作可选 Bearer）
    "MEDIA_AUDIO_BASE_URL": "http://127.0.0.1:8001",
    "MEDIA_AUDIO_MODEL": "acestep-v15-turbo",
    "MEDIA_AUDIO_DURATION": "",        # 可选，秒；留空由模型决定
    "MEDIA_AUDIO_LYRICS": "",          # 可选：歌词（留空由模型按提示生成）
    "MEDIA_AUDIO_GUIDANCE": "",        # 可选：guidance_scale（ACE-Step，默认由服务决定）
    "MEDIA_AUDIO_BPM": "",             # 可选：BPM
    "MEDIA_AUDIO_KEY_SCALE": "",       # 可选：调性（如 C major）
    "MEDIA_AUDIO_TIME_SIGNATURE": "",  # 可选：拍号（如 4/4）
    "MEDIA_AUDIO_LANGUAGE": "",        # 可选：vocal_language（如 zh / en）
    "MEDIA_AUDIO_THINKING": "",        # 可选：1 = 让 5Hz LM 生成 audio codes
    "MEDIA_AUDIO_TASK_TYPE": "",       # 可选：text2music | cover | repaint | ...
    "MEDIA_AUDIO_SHIFT": "",           # 可选：base 模型的 timestep shift
    "MEDIA_AUDIO_FORMAT": "wav",       # wav | mp3 | flac | opus | aac | wav32
    # 视频工作流（ComfyUI）：URL 留空表示沿用 MEDIA_BASE_URL，模型名都按 ComfyUI 里的文件名填
    "MEDIA_VIDEO_BASE_URL": "http://127.0.0.1:8188",
    "MEDIA_VIDEO_MODEL": "Wan2.1-T2V-1.3B",                 # 官方名；保存时映射到 ComfyUI 文件名
    "MEDIA_I2V_MODEL": "Wan2.1-VACE-1.3B",                # 官方名；保存时映射到 ComfyUI 文件名
    "MEDIA_VIDEO_CLIP": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
    "MEDIA_VIDEO_VAE": "wan_2.1_vae.safetensors",
    "MEDIA_VIDEO_WIDTH": "832",         # 视频 / 图生视频宽度（像素）
    "MEDIA_VIDEO_HEIGHT": "480",        # 视频 / 图生视频高度（像素）
    "MEDIA_VIDEO_DURATION": "2",        # 视频时长（秒，16fps；帧数自动按 4n+1 换算）
    # OpenAI 兼容协议的可选路径（服务商不一致时可改 .env）
    "MEDIA_OPENAI_EDIT_PATH": "/images/edits",
    "MEDIA_OPENAI_VIDEO_PATH": "/videos/generations",
    "MEDIA_OPENAI_STATUS_PATH": "/videos",
    "MEDIA_IMAGE_TIMEOUT": "600",       # 图片生成超时（秒）
    "MEDIA_VIDEO_TIMEOUT": "3600",      # 视频生成超时（秒）
    "MEDIA_AUDIO_TIMEOUT": "1200",      # 音乐生成超时（秒）
    # 后端控制台（设置 → 后端）：只按声明好的命令启停，不内置任何服务
    "MEDIA_SLEEP_LLM": "0",             # 1 = 提交媒体任务前卸载本地模型，任务结束（含失败/取消）后唤醒
    "HARNESS_ALLOW_BACKEND": "0",       # 1 = 注册 backend_control（启停 ComfyUI 等，每条需 GUI 确认）
    "BACKEND_COMFY_ROOT": "",           # ComfyUI 目录；留空自动探测 ~/ComfyUI 等
    "BACKEND_COMFY_START": "",          # 可选：自定义启动命令（空格分隔，不经 shell）
    "BACKEND_COMFY_STOP": "",           # 可选：自定义停止命令
    "BACKEND_ACESTEP_ROOT": "",         # ACE-Step 1.5 目录；留空自动探测 ~/ACE-Step-1.5 等
    "BACKEND_ACESTEP_START": "",        # 可选：自定义启动命令（空格分隔，不经 shell）
    "BACKEND_ACESTEP_STOP": "",         # 可选：自定义停止命令
    "BACKEND_LLM_PROVIDER": "auto",      # auto | lmstudio | ollama | llamacpp | vllm | openai
    "BACKEND_LLM_START": "",            # 可选：默认 lms server start
    "BACKEND_LLM_STOP": "",             # 可选：默认 lms server stop
    "BACKEND_LLM_UNLOAD_CMD": "",       # 可选：默认 lms unload --all
    "BACKEND_LLM_WAKE_CMD": "",         # 可选：默认不执行（LM Studio 按需加载）
    "BACKEND_TTS_START": "",            # 可选：仅 TTS_ENGINE=openai 时生效
    "BACKEND_TTS_STOP": "",
    # 语音合成（朗读）：auto 自动探测后端，或手动指定 speech/openai/piper/say
    "TTS_ENGINE": "auto",               # auto | off | speech | openai | piper | say | sapi | espeak
    "TTS_AUTO_PREFER": "auto",          # auto 首选后端（auto/speech/openai/piper/say/sapi/espeak）
    "TTS_AUTO_ORDER": "",               # auto 探测顺序（逗号分隔，留空用默认）
    "TTS_CLI": "speech",                # speech 引擎：speech-swift CLI（PATH 或绝对路径）
    "TTS_SPEECH_ENGINE": "cosyvoice",   # speech-swift 内部引擎：cosyvoice/qwen3/kokoro/...
    "TTS_SPEECH_MODEL": "",             # speech 引擎的模型（可选，qwen3 用 --model）
    "TTS_SPEECH_ARGS": "",              # speech 引擎的额外参数（原样传给 speech）
    "TTS_BUNDLE_DIR": "",               # CosyVoice3 目录（仅 cosyvoice 引擎）
    "TTS_TOKENIZER": "",                # speech 引擎：speech_tokenizer.safetensors（可选）
    "TTS_REF_AUDIO": "",                # speech 引擎：参考音色 wav；留空自动生成默认音色
    "TTS_REF_TEXT": "",                 # speech 引擎：参考音色对应的文字
    "TTS_LANGUAGE": "chinese",          # speech 引擎：合成语言
    "TTS_BASE_URL": "http://127.0.0.1:8880/v1",  # openai 引擎：OpenAI 兼容 TTS 地址
    "TTS_MODEL": "tts-1",               # openai 引擎：模型名
    "TTS_VOICE": "alloy",               # openai 引擎：声音
    "TTS_SPEED": "",                    # openai 引擎：语速（0.25–4.0，留空默认）
    "TTS_INSTRUCTIONS": "",             # openai 引擎：可选风格/语气说明
    "TTS_API_KEY": "local",             # openai 引擎：API key（本地服务可随便填）
    "TTS_PIPER_CLI": "",                # piper 引擎：CLI 命令或绝对路径（留空找 PATH）
    "TTS_PIPER_MODEL": "",              # piper 引擎：.onnx 模型路径（必填）
    "TTS_PIPER_ARGS": "",               # piper 引擎：额外参数（原样传给 piper）
    "TTS_SAY_VOICE": "Tingting",        # say 引擎：系统嗓音名
    "TTS_SAY_RATE": "",                 # say 引擎：语速（词/分钟，留空默认）
    "TTS_SAPI_VOICE": "",               # Windows SAPI 引擎：嗓音名（留空=系统默认）
    "TTS_SAPI_RATE": "",                # SAPI 语速（-10..10，留空默认）
    "TTS_ESPEAK_VOICE": "",             # espeak-ng 引擎：嗓音/语言（如 cmn / en-us，留空=默认）
    "TTS_ESPEAK_SPEED": "",             # espeak 语速（词/分钟，留空默认）
    "TTS_AUTO_READ": "0",               # 1 = 自动朗读新回复
    "TTS_MAX_CHARS": "1500",            # 单次朗读的最大字符数
}
SECRET_KEYS = {"LOCAL_API_KEY", "DASHSCOPE_API_KEY", "MEDIA_API_KEY", "TTS_API_KEY",
               "HARNESS_POISON_REVIEW_API_KEY"}
CLOUD_KEYS = ("DATA_BASE_URL", "DATA_MODEL", "DASHSCOPE_API_KEY")
DEFAULT_CLOUD_QUERY_LIMIT = 20


def env_path(path: str | None = None) -> Path:
    return Path(path).resolve() if path else ENV_PATH


def enabled(values: dict[str, str], key: str) -> bool:
    """开关配置：1/true/yes/on 视为开启（大小写不敏感）。"""
    return str(values.get(key, "")).strip().lower() in ("1", "true", "yes", "on")


APPROVAL_MODES = ("manual", "observer", "allow_all")


def approval_mode(values: dict[str, str] | None = None) -> str:
    """审批模式：manual（默认）/ observer（观察员审批）/ allow_all（放行所有）。"""
    vals = values if values is not None else read_values()
    mode = str(vals.get("HARNESS_APPROVAL_MODE", "manual") or "manual").strip().lower()
    return mode if mode in APPROVAL_MODES else "manual"




def deny_dirs(values: dict[str, str] | None = None) -> list[dict]:
    """解析 HARNESS_DENY_DIRS；容错：支持字符串列表或 {path, recursive} 列表。"""
    vals = values if values is not None else read_values()
    raw = str(vals.get("HARNESS_DENY_DIRS", "[]") or "[]").strip()
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, bool]] = set()
    for item in data:
        if isinstance(item, str):
            path, recursive = item, True
        elif isinstance(item, dict):
            path = str(item.get("path") or "").strip()
            recursive = bool(item.get("recursive", True))
        else:
            continue
        if not path:
            continue
        path = os.path.expanduser(path)
        key = (path, recursive)
        if key in seen:
            continue
        seen.add(key)
        out.append({"path": path, "recursive": recursive})
    return out


def deny_dirs_json(entries: list[dict]) -> str:
    return json.dumps(entries, ensure_ascii=False)


def sandbox_extra_dirs(values: dict[str, str] | None = None) -> list[dict]:
    """解析沙箱额外授权文件夹（HARNESS_SANDBOX_EXTRA_DIRS）。

    支持字符串路径或 {"path": ..., "read_only": bool}；默认可读写。
    Windows AppContainer 始终使用该列表；macOS/Linux 默认 strict 模式使用此列表
    （narrow 模式默认放行家目录，不使用此列表）。
    """
    vals = values if values is not None else read_values()
    raw = str(vals.get("HARNESS_SANDBOX_EXTRA_DIRS", "[]") or "[]").strip()
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in data:
        if isinstance(item, str):
            path, read_only = item, False
        elif isinstance(item, dict):
            path = str(item.get("path") or "").strip()
            read_only = bool(item.get("read_only", False))
        else:
            continue
        if not path:
            continue
        path = os.path.expanduser(path)
        if path in seen:
            continue
        seen.add(path)
        out.append({"path": path, "read_only": read_only})
    return out


def sandbox_extra_dirs_json(entries: list[dict]) -> str:
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        p = str(e.get("path") or "").strip()
        if not p:
            continue
        out.append({"path": p, "read_only": bool(e.get("read_only", False))})
    return json.dumps(out, ensure_ascii=False)


def close_to_background(values: dict[str, str], platform: str | None = None) -> bool:
    """关窗行为：显式 1/0 优先；留空时 macOS 默认转后台，其它平台默认退出。"""
    raw = str(values.get("CLOSE_TO_BACKGROUND", "")).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    plat = sys.platform if platform is None else platform
    return str(plat) == "darwin"


def _parse_value(raw: str) -> str:
    """去行内注释（只认空白后的 `#`，引号内的 # 保留），并去外层引号。"""
    s = str(raw or "").strip()
    out: list[str] = []
    quote = ""
    for i, ch in enumerate(s):
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or s[i - 1].isspace()):
            break
        else:
            out.append(ch)
    return "".join(out).strip().strip('"\'')


def _parse(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        if k in DEFAULTS:
            out[k] = _parse_value(v)
    return out


def read_values(path: str | None = None) -> dict[str, str]:
    """读配置：.env 优先（override），没写的值用默认 / 进程环境。"""
    with _CONFIG_LOCK:
        p = env_path(path)
        file_vals: dict[str, str] = {}
        if p.is_file():
            try:
                file_vals = _parse(p.read_text(encoding="utf-8"))
            except Exception as e:
                log.warning("read .env failed: %s", e)
        # 旧版本把旧默认写进了 .env；升级后未保存过新配置且仍是旧默认时迁移。
        try:
            _schema = int(str(file_vals.get("CONFIG_SCHEMA_VERSION", "0")).strip())
        except (TypeError, ValueError):
            _schema = 0
        _migrated = False
        if _schema < 2 and str(file_vals.get("LOCAL_MAX_TOKENS", "")).strip() == "8192":
            file_vals["LOCAL_MAX_TOKENS"] = ""
            _migrated = True
        if (_schema < 3
                and str(file_vals.get("HARNESS_POISON_REVIEW_TIMEOUT", "")).strip() == "5"):
            file_vals["HARNESS_POISON_REVIEW_TIMEOUT"] = "120"
            _migrated = True
        try:
            _cur_schema = int(str(DEFAULTS["CONFIG_SCHEMA_VERSION"]).strip())
        except (TypeError, ValueError):
            _cur_schema = 3
        if _schema < _cur_schema:
            file_vals["CONFIG_SCHEMA_VERSION"] = DEFAULTS["CONFIG_SCHEMA_VERSION"]
            _migrated = True
        if _migrated:
            file_vals = dict(file_vals)
        # 与旧行为一致：.env 里的值覆盖进程环境
        for k, v in file_vals.items():
            os.environ[k] = v
        vals = dict(DEFAULTS)
        for k in vals:
            envv = os.environ.get(k)
            if envv is not None and envv != "":
                vals[k] = envv
        return vals


def save_values(values: dict[str, str], path: str | None = None) -> Path:
    """把配置写回 .env（保留未知键和注释），并让当前进程立即生效。

    读-改-写全程持锁，避免多个线程同时保存时互相覆盖（last-write-wins 丢更新）。
    """
    with _CONFIG_LOCK:
        p = env_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if p.is_file():
            try:
                lines = p.read_text(encoding="utf-8").splitlines()
            except Exception:
                lines = []
        known = set(DEFAULTS)
        out: list[str] = []
        seen: set[str] = set()
        for line in lines:
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k = s.split("=", 1)[0].strip()
                if k in known:
                    if k in seen:
                        continue
                    seen.add(k)
                    v = str(values.get(k, DEFAULTS[k]))
                    out.append(f"{k}={v}")
                    continue
            out.append(line)
        for k in DEFAULTS:
            if k not in seen:
                out.append(f"{k}={str(values.get(k, DEFAULTS[k]))}")
        atomic_write(p, "\n".join(out).rstrip() + "\n", mode=0o600, unique=False)
        for k in DEFAULTS:
            os.environ[k] = str(values.get(k, DEFAULTS[k]))
        return p


def local_max_tokens(values: dict[str, str]) -> int | None:
    """本地模型单次输出上限；留空 / 0 / 非法 = None（不发送 max_tokens，由服务端决定）。"""
    raw = str(values.get("LOCAL_MAX_TOKENS", "") or "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        log.warning("invalid LOCAL_MAX_TOKENS=%r; using server default", raw)
        return None
    if n <= 0:
        return None
    return n


def local_config(values: dict[str, str]):
    """转成 LocalConfig（延迟导入避免循环）。"""
    from harness_core import LocalConfig
    def num(name: str, cast, default):
        try:
            return cast(values.get(name, default))
        except Exception:
            return cast(default)
    return LocalConfig(
        model=values.get("LOCAL_MODEL") or DEFAULTS["LOCAL_MODEL"],
        base_url=values.get("LOCAL_BASE_URL") or DEFAULTS["LOCAL_BASE_URL"],
        api_key=values.get("LOCAL_API_KEY") or DEFAULTS["LOCAL_API_KEY"],
        temperature=num("LOCAL_TEMPERATURE", float, DEFAULTS["LOCAL_TEMPERATURE"]),
        max_tokens=local_max_tokens(values),
        timeout=num("LOCAL_TIMEOUT", int, DEFAULTS["LOCAL_TIMEOUT"]),
    )


def cloud_ready(values: dict[str, str]) -> bool:
    """模板里的占位 key 不算配置好，避免拿假 key 真发请求。"""
    def filled(k: str) -> bool:
        v = str(values.get(k, "")).strip()
        return bool(v) and "你的真实" not in v
    return all(filled(k) for k in CLOUD_KEYS)


def cloud_query_limit(values: dict[str, str] | None = None) -> int:
    """ask_cloud 的查询上限（达到即拒绝）。非法值回默认，限制在 1..100000。"""
    vals = values if values is not None else read_values()
    raw = str(vals.get("HARNESS_CLOUD_QUERY_LIMIT", "")).strip()
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = DEFAULT_CLOUD_QUERY_LIMIT
    return max(1, min(100_000, n))


def cloud_timeout(values: dict[str, str] | None = None) -> int:
    """云模型请求超时（秒）。非法值回默认，限制在 1..3600。"""
    vals = values if values is not None else read_values()
    raw = str(vals.get("CLOUD_TIMEOUT", "")).strip()
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = int(DEFAULTS["CLOUD_TIMEOUT"])
    return max(1, min(3600, n))


def build_cloud(values: dict[str, str]):
    """按当前配置构建云模型；缺字段/失败返回 None（ask_cloud 自动禁用）。"""
    if not cloud_ready(values):
        log.warning("cloud env incomplete; ask_cloud disabled")
        return None
    try:
        from langchain_openai import ChatOpenAI
        common = dict(
            model=values["DATA_MODEL"].strip(),
            api_key=values["DASHSCOPE_API_KEY"].strip(),
            base_url=values["DATA_BASE_URL"].strip(),
            temperature=0.7, timeout=cloud_timeout(values), max_tokens=600,
        )
        # 云端搜索始终开启（DashScope/Qwen 兼容参数；模型在云端自行联网）。
        # 同时准备一个不带动搜索参数的实例，仅在某端点拒绝该字段时降级重试。
        llm = ChatOpenAI(**common, extra_body={"enable_search": True})
        try:
            llm._lh_search_fallback = ChatOpenAI(**common)
        except Exception as e:
            log.warning("cloud fallback llm init failed: %s", e)
        return llm
    except Exception as e:
        log.warning("cloud llm init failed: %s", e)
        return None


def mask(values: dict[str, str]) -> dict[str, str]:
    """GUI 展示用：API key 只显示尾部 4 位。"""
    out = dict(values)
    for k in SECRET_KEYS:
        v = str(values.get(k, ""))
        out[k] = (f"（已配置 …{v[-4:]}）" if v else "（未配置）")
    return out


def audit_summary(values: dict[str, str]) -> dict[str, Any]:
    """审计用：key 只记哈希，URL/model 明文（非敏感）。"""
    out: dict[str, Any] = {k: values.get(k, "") for k in DEFAULTS if k not in SECRET_KEYS}
    for k in SECRET_KEYS:
        v = str(values.get(k, ""))
        out[k] = {
            "set": bool(v),
            "sha256": hashlib.sha256(v.encode()).hexdigest()[:16] if v else "",
        }
    return out
