"""tts.py — 本地语音朗读（多引擎 + auto 自动探测后端）

引擎由用户在「设置 → 语音」里选，可选 auto 自动按本机可用性挑后端：
  * auto    —— 按 TTS_AUTO_ORDER 依次探测已就绪后端，失败时有限回退下一个
  * speech  —— speech-swift CLI + MLX 模型（macOS Apple Silicon，本地克隆音色）
  * openai  —— OpenAI 兼容的 /v1/audio/speech（本地或自建服务，跨平台）
  * piper   —— Piper / ONNX 本地语音模型（跨平台，需 CLI + .onnx 模型）
  * say     —— macOS 内置 say（零依赖，最快）

只做两件事：把文字合成为音频文件、（可选）用系统播放器播放。
不依赖 Python 第三方库；文本与音频都留在本机；结果按内容哈希缓存（含实际后端）。
"""
from __future__ import annotations
import error_log
from atomic_write import replace_with_retry
from win_text import decode_output

import hashlib
import os
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

IS_WINDOWS = (os.name == "nt")


def _platform() -> str:
    """当前平台标识（小写）；独立成函数便于测试注入。"""
    return (sys.platform or "").lower()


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
        r = subprocess.run(cmd, capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise TTSError("朗读合成超时（300s）")
    if r.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1000:
        err = decode_output(r.stderr) + decode_output(r.stdout)
        lines = [ln.strip() for ln in err.splitlines()
                 if ln.strip() and "Downloading" not in ln and "[" not in ln[:6]]
        raise TTSError("合成失败：" + (" / ".join(lines[-3:])[:300] or f"rc={r.returncode}"))
    return tmp


def _synth_piper(spoken: str, cfg: dict, cache_dir: Path, tmp: Path) -> Path:
    """跨平台本地 ONNX 引擎：piper --model <onnx> --output_file <tmp>，文本经 stdin 传入。"""
    raw = str(cfg.get("TTS_PIPER_CLI") or "").strip()
    cli = ""
    if raw:
        p = Path(raw).expanduser()
        if p.is_file():
            cli = str(p)
        else:
            cli = shutil.which(raw) or ""
    if not cli:
        cli = shutil.which("piper") or ""
    if not cli:
        raise TTSError("未找到 piper CLI（设置 TTS_PIPER_CLI 或安装到 PATH）")
    model = str(cfg.get("TTS_PIPER_MODEL") or "").strip()
    if not model:
        raise TTSError("未设置 Piper ONNX 模型路径（TTS_PIPER_MODEL）")
    mp = Path(model).expanduser()
    if not mp.is_file():
        raise TTSError(f"找不到 Piper ONNX 模型：{model}")
    cmd = [cli, "--model", str(mp), "--output_file", str(tmp)]
    cmd += _split_extra_args(cfg.get("TTS_PIPER_ARGS") or "")
    try:
        # 标准 piper CLI 从 stdin 读文本（不接位置参数）
        r = subprocess.run(cmd, input=spoken.encode("utf-8"),
                           capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise TTSError("Piper 合成超时（300s）")
    if r.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1000:
        err = decode_output(r.stderr) + decode_output(r.stdout)
        lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
        raise TTSError("Piper 合成失败：" + (" / ".join(lines[-3:])[:300] or f"rc={r.returncode}"))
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
    try:
        spd = float(str(cfg.get("TTS_SPEED") or "").strip())
        if 0.25 <= spd <= 4.0:
            body["speed"] = spd
    except (TypeError, ValueError):
        pass
    instr = str(cfg.get("TTS_INSTRUCTIONS") or "").strip()
    if instr:
        body["instructions"] = instr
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
    try:
        rate = int(str(cfg.get("TTS_SAY_RATE") or "").strip())
        if rate > 0:
            cmd += ["-r", str(rate)]
    except (TypeError, ValueError):
        rate = 0
    cmd += ["-o", str(aiff), spoken]
    r = subprocess.run(cmd, capture_output=True, timeout=120)
    if r.returncode != 0 or not aiff.is_file():
        # 指定的嗓音不存在时退回系统默认（保留语速）
        fb = [say] + (["-r", str(rate)] if rate > 0 else [])
        r = subprocess.run(fb + ["-o", str(aiff), spoken],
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


def _synth_sapi(spoken: str, cfg: dict, cache_dir: Path, tmp: Path) -> Path:
    """Windows 系统语音（System.Speech）：零依赖合成 WAV，走现有 WAV 播放路径。"""
    if not IS_WINDOWS:
        raise TTSError("Windows SAPI 仅支持 Windows")
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        raise TTSError("未找到 PowerShell（Windows SAPI 需要它）")
    txt = tmp.with_suffix(".txt")
    wav = tmp  # tmp 本身以 .wav 结尾
    txt.write_text(spoken, encoding="utf-8")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "if ($env:TTS_SAPI_VOICE) { try { $s.SelectVoice($env:TTS_SAPI_VOICE) } catch {} }; "
        "if ($env:TTS_SAPI_RATE) { try { $s.Rate = [int]$env.TTS_SAPI_RATE } catch {} }; "
        "$t = [IO.File]::ReadAllText($env:TTS_SAPI_TEXT, [Text.Encoding]::UTF8); "
        "$s.SetOutputToWaveFile($env:TTS_SAPI_OUT); $s.Speak($t); $s.Dispose()"
    )
    env = dict(os.environ)
    env["TTS_SAPI_VOICE"] = str(cfg.get("TTS_SAPI_VOICE") or "").strip()
    try:
        _raw_sr = str(cfg.get("TTS_SAPI_RATE") or "").strip()
        env["TTS_SAPI_RATE"] = (str(max(-10, min(10, int(_raw_sr))))
                                if _raw_sr else "")
    except (TypeError, ValueError):
        env["TTS_SAPI_RATE"] = ""
    env["TTS_SAPI_TEXT"] = str(txt)
    env["TTS_SAPI_OUT"] = str(wav)
    r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                        "Bypass", "-Command", script],
                       capture_output=True, timeout=120, env=env)
    try:
        txt.unlink()
    except Exception as e:
        error_log.swallow("tts._synth_sapi", e)
    if r.returncode != 0 or not wav.is_file() or wav.stat().st_size < 100:
        err = (decode_output(r.stderr) if r.stderr else "").strip()[:160]
        raise TTSError(f"Windows SAPI 合成失败：{err or r.returncode}")
    return wav


def _synth_espeak(spoken: str, cfg: dict, cache_dir: Path, tmp: Path) -> Path:
    """Linux espeak-ng 零依赖合成 WAV。"""
    if not _platform().startswith("linux"):
        raise TTSError("espeak 引擎仅支持 Linux")
    cli = _espeak_cli()
    if not cli:
        raise TTSError("未找到 espeak-ng / espeak")
    txt = tmp.with_suffix(".txt")
    wav = tmp
    txt.write_text(spoken, encoding="utf-8")
    cmd = [cli]
    voice = str(cfg.get("TTS_ESPEAK_VOICE") or "").strip()
    if voice:
        cmd += ["-v", voice]
    try:
        espd = int(str(cfg.get("TTS_ESPEAK_SPEED") or "").strip())
        if espd > 0:
            cmd += ["-s", str(espd)]
    except (TypeError, ValueError):
        pass
    cmd += ["-f", str(txt), "-w", str(wav)]
    r = subprocess.run(cmd, capture_output=True, timeout=120)
    try:
        txt.unlink()
    except Exception as e:
        error_log.swallow("tts._synth_espeak", e)
    if r.returncode != 0 or not wav.is_file() or wav.stat().st_size < 100:
        err = (decode_output(r.stderr) if r.stderr else "").strip()[:160]
        raise TTSError(f"espeak 合成失败：{err or r.returncode}")
    return wav


# auto 探测顺序：TTS_AUTO_ORDER 可覆盖（逗号分隔）；TTS_AUTO_PREFER 可把某后端提到首位
AUTO_ORDER = ("openai", "speech", "piper", "say", "sapi", "espeak")


def engine_choices(platform: str | None = None) -> tuple[str, ...]:
    """设置页可选引擎（按平台过滤）：say 仅 macOS，sapi 仅 Windows，espeak 仅 Linux。"""
    plat = (platform if platform is not None else _platform())
    if plat.startswith("win"):
        return ("auto", "off", "openai", "piper", "sapi")
    if plat == "darwin":
        return ("auto", "off", "speech", "openai", "piper", "say")
    return ("auto", "off", "openai", "piper", "espeak")
_PROBE_TTL = 60.0
_PROBE_CACHE: dict = {}


def _cfg_probe_key(cfg: dict) -> str:
    keys = ("TTS_ENGINE", "TTS_AUTO_PREFER", "TTS_AUTO_ORDER",
            "TTS_BASE_URL", "TTS_CLI", "TTS_SPEECH_ENGINE", "TTS_SPEECH_MODEL",
            "TTS_SPEECH_ARGS", "TTS_LANGUAGE", "TTS_BUNDLE_DIR",
            "TTS_TOKENIZER", "TTS_PIPER_CLI", "TTS_PIPER_MODEL",
            "TTS_REF_AUDIO", "TTS_SAY_VOICE", "TTS_SAPI_VOICE",
            "TTS_ESPEAK_VOICE", "TTS_MODEL", "TTS_VOICE",
            "TTS_API_KEY", "TTS_MAX_CHARS")
    return "\x1f".join(f"{k}={cfg.get(k, '')}" for k in keys)


def _probe_openai(cfg: dict) -> bool:
    """默认 TTS_BASE_URL 探活：只认真正在监听的 HTTP 服务，不发音频、不下载。"""
    base = str(cfg.get("TTS_BASE_URL") or "").strip().rstrip("/")
    if not base:
        return False
    try:
        u = urllib.parse.urlparse(base)
        host = u.hostname or ""
        if not host:
            return False
        port = u.port or (443 if u.scheme == "https" else 80)
        req = urllib.request.Request(base + "/models", method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=1.5) as r:
            r.read(2048)
        return True
    except urllib.error.HTTPError:
        # 服务在监听但 /models 未实现（部分 TTS 服务只提供 /audio/speech），仍算可达
        return True
    except Exception as e:
        error_log.swallow("tts.probe_openai", e)
        return False


def _probe_speech(cfg: dict) -> bool:
    """CLI 存在且本机已有可用模型才算就绪（不触发首次下载）。"""
    try:
        resolve_cli(cfg)
    except TTSError:
        return False
    eng = str(cfg.get("TTS_SPEECH_ENGINE") or "cosyvoice").strip().lower()
    if eng == "cosyvoice":
        bundle = str(cfg.get("TTS_BUNDLE_DIR") or "").strip()
        if not bundle:
            for cand in (Path.home() / "ai-models/CosyVoice3-0.5B-MLX-8bit",
                         Path.home() / "ai-models/CosyVoice3-0.5B-MLX-16bit"):
                if (cand / "llm.safetensors").is_file():
                    bundle = str(cand)
                    break
        if not bundle:
            return False
        if not (Path(bundle).expanduser() / "llm.safetensors").is_file():
            return False
        return True
    # qwen3 / voxcpm2 等：按 engine 匹配当前 TTS_SPEECH_ENGINE（避免有
    # CosyVoice 就把默认 qwen3 判为就绪而触发首次下载），且只认 speech CLI 来源
    model = str(cfg.get("TTS_SPEECH_MODEL") or "").strip().lower()
    try:
        import backends
        for m in backends.speech_models(cfg):
            if m.get("kind") not in ("bundle", "cache", "hf"):
                continue
            if str(m.get("engine") or "").strip().lower() != eng:
                continue
            if model and model not in str(m.get("name") or "").lower():
                continue
            return True
        return False
    except Exception as e:
        error_log.swallow("tts.probe_speech", e)
        return False


def _piper_cli(cfg: dict) -> str:
    raw = str(cfg.get("TTS_PIPER_CLI") or "").strip()
    cli = ""
    if raw:
        p = Path(raw).expanduser()
        cli = str(p) if p.is_file() else (shutil.which(raw) or "")
    if not cli:
        cli = shutil.which("piper") or ""
    return cli or ""


def _probe_piper(cfg: dict) -> bool:
    cli = _piper_cli(cfg)
    model = str(cfg.get("TTS_PIPER_MODEL") or "").strip()
    return bool(cli and model and Path(model).expanduser().is_file())


def _probe_say(cfg: dict) -> bool:
    return bool(shutil.which("say") and shutil.which("afconvert"))


def _probe_sapi(cfg: dict) -> bool:
    if not IS_WINDOWS:
        return False
    return bool(shutil.which("powershell") or shutil.which("pwsh"))


def _espeak_cli() -> str:
    return shutil.which("espeak-ng") or shutil.which("espeak") or ""


def _probe_espeak(cfg: dict) -> bool:
    if not _platform().startswith("linux"):
        return False
    return bool(_espeak_cli())


_ENGINE_PROBES = {
    "openai": _probe_openai, "speech": _probe_speech, "piper": _probe_piper,
    "say": _probe_say, "sapi": _probe_sapi, "espeak": _probe_espeak,
}


def probe_engine(name: str, cfg: dict) -> tuple[bool, str]:
    """单引擎就绪探测：返回 (ok, reason_key)。reason_key 是 i18n 键，ok 时为空串。"""
    n = (name or "").strip().lower()
    fn = _ENGINE_PROBES.get(n)
    if fn is None:
        return False, "tts.probe.reason.unknown"
    try:
        ok = bool(fn(cfg))
    except Exception as e:
        error_log.swallow("tts.probe_engine", e)
        ok = False
    if ok:
        return True, ""
    if n == "openai":
        return False, ("tts.probe.reason.no_url"
                       if not str(cfg.get("TTS_BASE_URL") or "").strip()
                       else "tts.probe.reason.unreachable")
    if n == "piper":
        return False, ("tts.probe.reason.no_model" if _piper_cli(cfg)
                       else "tts.probe.reason.no_piper_cli")
    return False, {
        "speech": "tts.probe.reason.no_speech",
        "say": "tts.probe.reason.no_say",
        "sapi": "tts.probe.reason.no_sapi",
        "espeak": "tts.probe.reason.no_espeak",
    }.get(n, "tts.probe.reason.unknown")


def no_backend_message(platform: str | None = None) -> str:
    """auto 没有任何可用后端时的报错文本（含平台化下一步）。"""
    plat = (platform if platform is not None else _platform())
    if plat.startswith("win"):
        extra = "Windows 可使用系统语音（引擎选 sapi）或安装 Piper（设置 → 语音）"
    elif plat == "darwin":
        extra = "请检查系统是否提供 say/afconvert，或改用 Piper / OpenAI 兼容 TTS（设置 → 语音）"
    else:
        extra = "可安装 espeak-ng，或配置 Piper / OpenAI 兼容 TTS（设置 → 语音）"
    return f"朗读未启用：没有找到可用的语音后端。{extra}"


def merge_form_cfg(saved: dict, form: dict) -> dict:
    """试听/探测用：把设置页表单里的 TTS_* 值覆盖到已保存配置上。"""
    out = dict(saved or {})
    for k, v in (form or {}).items():
        if str(k).startswith("TTS_"):
            out[k] = v
    return out


def resolve_backend(cfg: dict, *, refresh: bool = False) -> tuple[str, list[str]]:
    """返回 (首选后端, 可用后端有序列表)；auto 只探测已就绪后端，不下载。"""
    global _PROBE_CACHE
    key = _cfg_probe_key(cfg)
    now = time.time()
    if (not refresh and _PROBE_CACHE.get("key") == key
            and now - float(_PROBE_CACHE.get("ts", 0)) < _PROBE_TTL):
        return _PROBE_CACHE["primary"], list(_PROBE_CACHE["available"])
    probes = {"openai": _probe_openai, "speech": _probe_speech,
              "piper": _probe_piper, "say": _probe_say,
              "sapi": _probe_sapi, "espeak": _probe_espeak}
    order_raw = str(cfg.get("TTS_AUTO_ORDER") or "").strip()
    order = [x.strip().lower() for x in order_raw.split(",") if x.strip()] if order_raw else list(AUTO_ORDER)
    available: list[str] = []
    seen = set()
    for name in order:
        if name in probes and name not in seen:
            seen.add(name)
            if probes[name](cfg):
                available.append(name)
    prefer = str(cfg.get("TTS_AUTO_PREFER") or "auto").strip().lower()
    primary = prefer if prefer in available else (available[0] if available else "")
    _PROBE_CACHE = {"key": key, "ts": now, "primary": primary, "available": available}
    return primary, available


def _synth_for(engine: str, spoken: str, cfg: dict, cache_dir: Path, tmp: Path) -> Path:
    if engine == "speech":
        return _synth_speech(spoken, cfg, cache_dir, tmp)
    if engine == "openai":
        return _synth_openai(spoken, cfg, cache_dir, tmp)
    if engine == "piper":
        return _synth_piper(spoken, cfg, cache_dir, tmp)
    if engine == "say":
        return _synth_say(spoken, cfg, cache_dir, tmp)
    if engine == "sapi":
        return _synth_sapi(spoken, cfg, cache_dir, tmp)
    if engine == "espeak":
        return _synth_espeak(spoken, cfg, cache_dir, tmp)
    raise TTSError(f"未知语音引擎：{engine}")


def _cache_key(spoken: str, cfg: dict, resolved: str = "") -> str:
    engine = str(resolved or cfg.get("TTS_ENGINE") or "off").lower()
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
                  str(cfg.get("TTS_VOICE") or ""),
                  str(cfg.get("TTS_SPEED") or ""),
                  str(cfg.get("TTS_INSTRUCTIONS") or "")]
    elif engine == "piper":
        parts += [str(cfg.get("TTS_PIPER_MODEL") or ""),
                  str(cfg.get("TTS_PIPER_ARGS") or "")]
    elif engine == "say":
        parts += [str(cfg.get("TTS_SAY_VOICE") or ""),
                  str(cfg.get("TTS_SAY_RATE") or "")]
    elif engine == "sapi":
        parts += [str(cfg.get("TTS_SAPI_VOICE") or ""),
                  str(cfg.get("TTS_SAPI_RATE") or "")]
    elif engine == "espeak":
        parts += [str(cfg.get("TTS_ESPEAK_VOICE") or ""),
                  str(cfg.get("TTS_ESPEAK_SPEED") or "")]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:24]


def synthesize_with_backend(text: str, cfg: dict, cache_dir: Path) -> tuple[Path, str]:
    """合成一段文字，返回 (音频路径, 实际使用的后端)。失败抛 TTSError。"""
    engine = str(cfg.get("TTS_ENGINE") or "off").lower()
    if engine == "cosyvoice":      # 旧配置兼容
        engine = "speech"
    if engine == "auto":
        primary, available = resolve_backend(cfg)
        if not available:
            raise TTSError(no_backend_message())
        candidates = [primary] + [x for x in available if x != primary]
    elif engine in ("speech", "openai", "piper", "say", "sapi", "espeak"):
        candidates = [engine]
    else:
        raise TTSError("朗读未启用（设置 → 语音）")
    spoken = clean_text(text, int(cfg.get("TTS_MAX_CHARS") or 1500))
    if not spoken:
        raise TTSError("没有可朗读的文字")

    cache_dir.mkdir(parents=True, exist_ok=True)
    last_err = ""
    for idx, eng in enumerate(candidates):
        key = _cache_key(spoken, cfg, resolved=eng)
        for ext in (".wav", ".mp3"):
            dest = cache_dir / f"{key}{ext}"
            if dest.is_file() and dest.stat().st_size > 1000:
                return dest, eng
        tmp = cache_dir / f".{key}.{int(time.time())}.wav"
        try:
            out = _synth_for(eng, spoken, cfg, cache_dir, tmp)
        except Exception as e:
            last_err = f"{eng}: {str(e)[:160]}"
            if engine == "auto" and idx + 1 < len(candidates):
                error_log.swallow("tts.synthesize.fallback", e)
                continue
            raise TTSError("合成失败：" + last_err) from e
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
        return dest, eng
    raise TTSError("合成失败：" + (last_err or "无可用后端"))


def synthesize(text: str, cfg: dict, cache_dir: Path) -> Path:
    """合成一段文字，返回音频路径（带缓存）。失败抛 TTSError。"""
    return synthesize_with_backend(text, cfg, cache_dir)[0]


def _player_cmd(path: Path) -> list[str]:
    """按平台挑播放器：macOS afplay → ffplay/aplay/paplay → Windows PowerShell。"""
    player = shutil.which("afplay")
    if player:
        return [player, str(path)]
    ffplay = shutil.which("ffplay")
    if ffplay:
        return [ffplay, "-nodisp", "-autoexit", "-loglevel", "error", str(path)]
    for name in ("aplay", "paplay"):
        p = shutil.which(name)
        if p:
            return [p, str(path)]
    if os.name == "nt" and path.suffix.lower() == ".wav":
        # SoundPlayer 只支持 WAV；mp3 需 ffplay（上面已优先尝试）
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            safe = str(path).replace("'", "''")
            return [ps, "-NoProfile", "-NonInteractive", "-Command",
                    f"(New-Object System.Media.SoundPlayer '{safe}').PlaySync()"]
    return []


def play_audio(path: Path) -> subprocess.Popen:
    """用系统播放器播放音频（wav/mp3），返回进程句柄（可 terminate 停止）。"""
    cmd = _player_cmd(Path(path))
    if not cmd:
        if os.name == "nt" and Path(path).suffix.lower() != ".wav":
            raise TTSError("Windows 下播放 mp3 需要 ffplay（或让 TTS 服务返回 wav）")
        raise TTSError("找不到可用的音频播放器（afplay / ffplay / aplay / paplay）")
    return subprocess.Popen(cmd,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def play_wav(path: Path) -> subprocess.Popen:
    """兼容旧调用名。"""
    return play_audio(path)
