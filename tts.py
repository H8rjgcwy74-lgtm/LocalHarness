"""tts.py — 本地语音朗读（多引擎）

支持三种引擎，用户在「设置 → 语音」里自己选：
  * speech  —— speech-swift CLI + CosyVoice3 MLX（本地克隆音色，零样本）
  * openai —— OpenAI 兼容的 /v1/audio/speech（本地或自建 TTS 服务）
  * say     —— macOS 内置 say（零依赖，最快）

只做两件事：把文字合成为音频文件、（可选）用系统播放器播放。
不依赖 Python 第三方库；文本与音频都留在本机；结果按内容哈希缓存。
"""
from __future__ import annotations
import error_log
from atomic_write import replace_with_retry

import hashlib
import os
import json
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path


class TTSError(RuntimeError):
    """朗读失败：消息可直接展示给用户（已是本地化前的纯文本原因）。"""


_DEFAULT_REF_TEXT = {
    "chinese": "你好，我是本地语音助手，很高兴认识你。",
    "english": "Hello, I am your local voice assistant.",
    "japanese": "こんにちは、ローカル音声アシスタントです。",
    "korean": "안녕하세요, 로컬 음성 비서입니다.",
}
_DEFAULT_REF_VOICE = {
    "chinese": "Tingting",
    "english": "Samantha",
    "japanese": "Kyoko",
    "korean": "Yuna",
}


def clean_text(text: str, max_chars: int = 1500) -> str:
    """把 markdown / 代码 / 路径去掉，只留下适合朗读的正文。"""
    s = str(text or "")
    s = re.sub(r"```.*?```", " ", s, flags=re.S)
    s = re.sub(r"`[^`\n]*`", " ", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"<[^>\n]{0,300}>", " ", s)
    s = re.sub(r"^\s{0,3}#{1,6}\s*", "", s, flags=re.M)
    s = re.sub(r"(^|\n)\s*[-*+]\s+", r"\1", s)
    s = re.sub(r"[*_~>|]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_chars and len(s) > max_chars:
        s = s[:max_chars].rstrip() + "…"
    return s


def resolve_cli(cfg: dict) -> str:
    """找 speech CLI：配置路径 → PATH → 常见 Homebrew 位置。"""
    raw = str(cfg.get("TTS_CLI") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if p.is_file():
            return str(p)
        found = shutil.which(raw)
        if found:
            return found
        raise TTSError(f"找不到 speech CLI：{raw}")
    found = shutil.which("speech")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/speech", "/usr/local/bin/speech",
                 str(Path.home() / "hb/bin/speech"),
                 str(Path.home() / ".homebrew/bin/speech")):
        if Path(cand).is_file():
            return cand
    raise TTSError("未安装 speech CLI（brew install speech）")


def _ensure_default_ref(language: str, cache_dir: Path) -> tuple[Path, str]:
    """speech 引擎没有参考音色时，用系统 say 生成一段默认音色（仅首次）。"""
    text = _DEFAULT_REF_TEXT.get(language, _DEFAULT_REF_TEXT["chinese"])
    voice = _DEFAULT_REF_VOICE.get(language, "Tingting")
    out = cache_dir / f"default_ref_{language}.wav"
    if out.is_file() and out.stat().st_size > 1000:
        return out, text
    say = shutil.which("say")
    afconvert = shutil.which("afconvert")
    if not say or not afconvert:
        raise TTSError("没有参考音色，且系统缺少 say/afconvert 无法自动生成；请指定参考 wav 和文字")
    cache_dir.mkdir(parents=True, exist_ok=True)
    aiff = cache_dir / f"default_ref_{language}.aiff"
    try:
        r = subprocess.run([say, "-v", voice, "-o", str(aiff), text],
                           capture_output=True, timeout=30)
        if r.returncode != 0 or not aiff.is_file():
            subprocess.run([say, "-o", str(aiff), text],
                           capture_output=True, timeout=30)
        subprocess.run([afconvert, "-f", "WAVE", "-d", "LEI16@16000",
                        str(aiff), str(out)], capture_output=True, timeout=30)
    finally:
        try:
            aiff.unlink()
        except Exception as e:
            error_log.swallow("tts._ensure_default_ref", e)
    if not out.is_file() or out.stat().st_size < 1000:
        raise TTSError("参考音色生成失败；请指定参考 wav 和文字")
    return out, text


def _find_tokenizer(cfg: dict, bundle: Path) -> str:
    raw = str(cfg.get("TTS_TOKENIZER") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if not p.is_file():
            raise TTSError(f"找不到 speech_tokenizer：{raw}")
        return str(p)
    local = bundle / "speech_tokenizer.safetensors"
    if local.is_file():
        return str(local)
    cand = Path.home() / ".lmstudio/models/snapshots/CosyVoice3-0.5B-MLX-4bit/speech_tokenizer.safetensors"
    if cand.is_file():
        return str(cand)
    return ""


def _split_extra_args(extra: str) -> list[str]:
    """解析 TTS_SPEECH_ARGS；Windows 保留路径反斜杠。"""
    extra = str(extra or "").strip()
    if not extra:
        return []
    import shlex
    if os.name == "nt":
        parts = shlex.split(extra, posix=False)
        return [p[1:-1] if len(p) >= 2 and p[0] == p[-1]
                and p[0] in ("'", '"') else p for p in parts]
    return shlex.split(extra)


def _synth_speech(spoken: str, cfg: dict, cache_dir: Path, tmp: Path) -> Path:
    cli = resolve_cli(cfg)
    engine = str(cfg.get("TTS_SPEECH_ENGINE") or "cosyvoice").strip().lower()
    language = str(cfg.get("TTS_LANGUAGE") or "chinese").strip().lower() or "chinese"
    cmd = [cli, "speak", spoken, "--engine", engine, "--language", language, "-o", str(tmp)]

    model = str(cfg.get("TTS_SPEECH_MODEL") or "").strip()
    if model and engine == "qwen3":
        cmd += ["--model", model]

    ref_raw = str(cfg.get("TTS_REF_AUDIO") or "").strip()
    if engine == "cosyvoice":
        bundle_raw = str(cfg.get("TTS_BUNDLE_DIR") or "").strip()
        if not bundle_raw:
            for cand in (Path.home() / "ai-models/CosyVoice3-0.5B-MLX-8bit",
                         Path.home() / "ai-models/CosyVoice3-0.5B-MLX-16bit"):
                if (cand / "llm.safetensors").is_file():
                    bundle_raw = str(cand)
                    break
        if not bundle_raw:
            raise TTSError("未设置 CosyVoice3 模型目录，且没有找到默认位置")
        bundle = Path(bundle_raw).expanduser()
        if not (bundle / "llm.safetensors").is_file():
            raise TTSError(f"模型目录不完整（缺 llm.safetensors）：{bundle}")
        if ref_raw:
            ref = Path(ref_raw).expanduser()
            if not ref.is_file():
                raise TTSError(f"找不到参考音色：{ref_raw}")
            ref_text = str(cfg.get("TTS_REF_TEXT") or "").strip()
            if not ref_text:
                raise TTSError("设置了参考音色，但没填参考文字（参考音频里说了什么）")
        else:
            ref, ref_text = _ensure_default_ref(language, cache_dir)
        tokenizer = _find_tokenizer(cfg, bundle)
        cmd += ["--cosy-bundle-dir", str(bundle),
                "--voice-sample", str(ref),
                "--cosy-reference-transcript", ref_text]
        if tokenizer:
            cmd += ["--cosy-speech-tokenizer", tokenizer]
    else:
        if ref_raw:
            ref = Path(ref_raw).expanduser()
            if ref.is_file():
                cmd += ["--voice-sample", str(ref)]

    cmd += _split_extra_args(cfg.get("TTS_SPEECH_ARGS") or "")

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                           errors="replace")
    except subprocess.TimeoutExpired:
        raise TTSError("朗读合成超时（300s）")
    if r.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1000:
        err = (r.stderr or "") + (r.stdout or "")
        lines = [ln.strip() for ln in err.splitlines()
                 if ln.strip() and "Downloading" not in ln and "[" not in ln[:6]]
        raise TTSError("合成失败：" + (" / ".join(lines[-3:])[:300] or f"rc={r.returncode}"))
    return tmp


def _synth_openai(spoken: str, cfg: dict, cache_dir: Path, tmp: Path) -> Path:
    base = str(cfg.get("TTS_BASE_URL") or "").strip().rstrip("/")
    if not base:
        raise TTSError("未设置 OpenAI 兼容 TTS 的 Base URL")
    body = {
        "model": str(cfg.get("TTS_MODEL") or "tts-1"),
        "input": spoken,
        "voice": str(cfg.get("TTS_VOICE") or "alloy"),
        "response_format": "wav",
    }
    headers = {"Content-Type": "application/json", "User-Agent": "localharness-tts"}
    key = str(cfg.get("TTS_API_KEY") or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base + "/audio/speech",
                                 data=json.dumps(body).encode(),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
            ctype = (r.headers.get("Content-Type") or "").lower()
    except Exception as e:
        raise TTSError(f"TTS 接口调用失败：{type(e).__name__}: {str(e)[:200]}")
    if len(data) < 1000:
        raise TTSError("TTS 接口返回的音频为空")
    if "mpeg" in ctype or "mp3" in ctype:
        alt = tmp.with_suffix(".mp3")
        alt.write_bytes(data)
        return alt
    tmp.write_bytes(data)
    return tmp


def _synth_say(spoken: str, cfg: dict, cache_dir: Path, tmp: Path) -> Path:
    say = shutil.which("say")
    afconvert = shutil.which("afconvert")
    if not say or not afconvert:
        raise TTSError("系统缺少 say/afconvert（仅 macOS 支持该引擎）")
    voice = str(cfg.get("TTS_SAY_VOICE") or "").strip()
    aiff = tmp.with_suffix(".aiff")
    cmd = [say]
    if voice:
        cmd += ["-v", voice]
    cmd += ["-o", str(aiff), spoken]
    r = subprocess.run(cmd, capture_output=True, timeout=120)
    if r.returncode != 0 or not aiff.is_file():
        # 指定的嗓音不存在时退回系统默认
        r = subprocess.run([say, "-o", str(aiff), spoken],
                           capture_output=True, timeout=120)
    if r.returncode != 0 or not aiff.is_file():
        raise TTSError("say 合成失败")
    subprocess.run([afconvert, "-f", "WAVE", "-d", "LEI16@22050",
                    str(aiff), str(tmp)], capture_output=True, timeout=60)
    try:
        aiff.unlink()
    except Exception as e:
        error_log.swallow("tts._synth_say", e)
    if not tmp.is_file() or tmp.stat().st_size < 1000:
        raise TTSError("say 合成失败（音频为空）")
    return tmp


def _cache_key(spoken: str, cfg: dict) -> str:
    engine = str(cfg.get("TTS_ENGINE") or "off").lower()
    parts = [engine, spoken]
    if engine == "speech":
        parts += [str(cfg.get("TTS_SPEECH_ENGINE") or "cosyvoice"),
                  str(cfg.get("TTS_SPEECH_MODEL") or ""),
                  str(cfg.get("TTS_SPEECH_ARGS") or ""),
                  str(cfg.get("TTS_BUNDLE_DIR") or ""),
                  str(cfg.get("TTS_REF_AUDIO") or ""),
                  str(cfg.get("TTS_REF_TEXT") or ""),
                  str(cfg.get("TTS_LANGUAGE") or ""),
                  str(cfg.get("TTS_TOKENIZER") or "")]
    elif engine == "openai":
        parts += [str(cfg.get("TTS_BASE_URL") or ""),
                  str(cfg.get("TTS_MODEL") or ""),
                  str(cfg.get("TTS_VOICE") or "")]
    elif engine == "say":
        parts += [str(cfg.get("TTS_SAY_VOICE") or "")]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:24]


def synthesize(text: str, cfg: dict, cache_dir: Path) -> Path:
    """合成一段文字，返回音频路径（带缓存）。失败抛 TTSError。"""
    engine = str(cfg.get("TTS_ENGINE") or "off").lower()
    if engine == "cosyvoice":      # 旧配置兼容
        engine = "speech"
    if engine not in ("speech", "openai", "say"):
        raise TTSError("朗读未启用（设置 → 语音）")
    spoken = clean_text(text, int(cfg.get("TTS_MAX_CHARS") or 1500))
    if not spoken:
        raise TTSError("没有可朗读的文字")

    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _cache_key(spoken, cfg)
    for ext in (".wav", ".mp3"):
        dest = cache_dir / f"{key}{ext}"
        if dest.is_file() and dest.stat().st_size > 1000:
            return dest

    tmp = cache_dir / f".{key}.{int(time.time())}.wav"
    if engine == "speech":
        out = _synth_speech(spoken, cfg, cache_dir, tmp)
    elif engine == "openai":
        out = _synth_openai(spoken, cfg, cache_dir, tmp)
    else:
        out = _synth_say(spoken, cfg, cache_dir, tmp)
    if out != tmp:
        # openai 返回 mp3 时：out 已有正确后缀
        replace_with_retry(out, cache_dir / f"{key}{out.suffix}")
        dest = cache_dir / f"{key}{out.suffix}"
    else:
        replace_with_retry(tmp, cache_dir / f"{key}.wav")
        dest = cache_dir / f"{key}.wav"
    try:
        files = sorted(cache_dir.glob("*.*"), key=lambda p: p.stat().st_mtime,
                       reverse=True)
        for old in files[40:]:
            old.unlink()
    except Exception as e:
        error_log.swallow("tts.synthesize", e)
    return dest


def play_wav(path: Path) -> subprocess.Popen:
    """用系统播放器播放音频（wav/mp3），返回进程句柄（可 terminate 停止）。"""
    player = shutil.which("afplay")
    if not player:
        raise TTSError("找不到 afplay，无法播放")
    return subprocess.Popen([player, str(path)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
