"""
minicpm_compat.py — LangChain 工具调用兼容层（防炸版）

解决的问题
----------
MiniCPM5-15B-A2.5B-MLX 在 Bionic(LM Studio) 1.2.5 的 MLX 后端上，
输出的工具调用是 MiniCPM 原生 XML：

    <function name="send_message"><param name="content">...</param></function>

但 OpenAI 兼容层的工具解析器不认这个格式，返回 tool_calls=[]、
finish_reason=stop，于是 LangChain 的 create_agent 收不到工具调用，
工具永远不触发。本模块在响应返回给 agent 之前，把这种 XML 补全成
标准的 tool_calls。Qwen 等模型的标准 tool_calls 原样透传，不受影响。

设计原则：绝不炸
----------------
1. 所有解析逻辑都包在 try/except 里，异常时降级并留下可观测日志，不中断响应。
2. 不修改模型请求，不修改工具定义，只在响应对象上补字段。
3. 覆盖 _generate / _stream / _astream / _agenerate 四条路径；流式路径统一做
   跨 chunk 缓冲，兼容大小写变体并保留 XML 前后的普通正文。
4. 若 LangChain 版本/结构变化导致兼容层失效，行为等同于没装本模块，但会留下降级日志。

用法（两个脚本各改 1 行）
------------------------
    - from langchain_openai import ChatOpenAI
    + from minicpm_compat import ChatOpenAI

需要把本文件放到脚本同目录（或与脚本同在 sys.path 里）。
其余代码完全不动。
"""

from __future__ import annotations
import error_log

import asyncio
import json
import re
import threading
import time
import uuid
from typing import Any, Optional

try:
    from pydantic import PrivateAttr
except Exception:  # pragma: no cover
    PrivateAttr = None

# --------------------------------------------------------------------------
# 导入父类：如果环境异常导致导入失败，提供一个"透明直通"的占位，绝不 import 失败
# --------------------------------------------------------------------------
try:
    from langchain_openai import ChatOpenAI as _BaseChatOpenAI
    from langchain_core.messages import AIMessage, AIMessageChunk
    from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
    _BASE_OK = True
except Exception:  # pragma: no cover - 极端环境兜底
    _BaseChatOpenAI = object
    AIMessage = AIMessageChunk = object  # type: ignore
    ChatGeneration = ChatGenerationChunk = ChatResult = object  # type: ignore
    _BASE_OK = False


# --------------------------------------------------------------------------
# 解析 MiniCPM 原生 <function name=".."><param name="..">..</param></function>
# --------------------------------------------------------------------------
_FUNC_RE = re.compile(
    r"<function\s+name\s*=\s*[\"'](?P<name>[^\"']+)[\"']\s*>"
    r"(?P<body>.*?)"
    r"</function\s*>",
    re.DOTALL | re.IGNORECASE,
)
_PARAM_RE = re.compile(
    r"<param\s+name\s*=\s*[\"'](?P<key>[^\"']+)[\"']\s*>"
    r"(?P<value>.*?)"
    r"</param\s*>",
    re.DOTALL | re.IGNORECASE,
)
_CDATA_RE = re.compile(r"^\s*<!\[CDATA\[(?P<inner>.*?)\]\]>\s*$", re.DOTALL)
_FUNC_OPEN = "<function"
_FUNC_OPEN_LEN = len(_FUNC_OPEN)

_WARN_LOCK = threading.Lock()
_WARN_LAST: dict[str, float] = {}


def _has_function_tag(content: str) -> bool:
    return isinstance(content, str) and _FUNC_OPEN in content.lower()


def _report_compat_issue(operation: str, detail: str) -> None:
    """Record a degraded compatibility parse once per minute per operation."""
    try:
        now = time.monotonic()
        with _WARN_LOCK:
            if now - _WARN_LAST.get(operation, 0.0) < 60.0:
                return
            _WARN_LAST[operation] = now
        error_log.report_error(
            "minicpm_compat", operation,
            ValueError(str(detail or "degraded")[:240]),
            level="warning",
        )
    except Exception as e:
        error_log.swallow("minicpm_compat._report_compat_issue", e)


# 小模型经常把工具名写成无下划线/空格形式；只映射常见别名，未知名字保持原样。
_TOOL_ALIASES = {
    "listdir": "list_dir", "readfile": "read_file", "writefile": "write_file",
    "appendtofile": "append_to_file", "editfile": "edit_file",
    "searchfiles": "search_files", "searchfile": "search_files",
    "deletefile": "delete_file", "readdocument": "read_document",
    "writedocument": "write_document", "readspreadsheet": "read_spreadsheet",
    "loadskill": "load_skill", "askcloud": "ask_cloud",
    "spawnchild": "spawn_child", "spawnjob": "spawn_job",
    "runbash": "run_bash", "runcmd": "run_cmd", "runpython": "run_python",
    "statememory": "save_memory", "savememory": "save_memory",
}


def _normalize_tool_name(name: str) -> str:
    key = re.sub(r"[^a-z0-9_]+", "", str(name or "").lower())
    return _TOOL_ALIASES.get(key, str(name or "").strip())


def _safe_coerce(raw: str) -> Any:
    """把参数文本尽量还原成 JSON 类型；任何失败都退回原字符串。"""
    try:
        m = _CDATA_RE.match(raw)
        v = (m.group("inner") if m else raw).strip()
        lowered = v.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        if lowered in ("null", "none"):
            return None
        # 数字
        if re.fullmatch(r"-?\d+", v):
            return int(v)
        if re.fullmatch(r"-?\d+\.\d+", v):
            return float(v)
        # JSON 对象/数组
        if v[:1] in ("{", "["):
            return json.loads(v)
        return v
    except Exception:
        return raw


def parse_minicpm_tool_calls(content: str) -> list[dict]:
    """从文本里解析出 MiniCPM 原生格式的工具调用。绝不抛异常。"""
    calls: list[dict] = []
    if not _has_function_tag(content):
        return calls
    try:
        for fn in _FUNC_RE.finditer(content):
            try:
                name = _normalize_tool_name(fn.group("name"))
                if not name:
                    continue
                args: dict[str, Any] = {}
                for p in _PARAM_RE.finditer(fn.group("body")):
                    try:
                        args[p.group("key").strip()] = _safe_coerce(p.group("value"))
                    except Exception:
                        continue
                calls.append({
                    "name": name,
                    "args": args,
                    "id": "call_" + uuid.uuid4().hex[:8],
                    "type": "tool_call",
                })
            except Exception:
                continue
    except Exception:
        return []
    return calls


def _strip_xml(content: str) -> str:
    """把已解析的 <function>...</function> 从正文移除。失败则返回原文。"""
    try:
        return _FUNC_RE.sub("", content).strip()
    except Exception:
        return content


def _set(msg: Any, attr: str, value: Any) -> None:
    """安全地给消息对象设字段（兼容 pydantic / 不可变对象）。"""
    try:
        setattr(msg, attr, value)
    except Exception:
        try:
            object.__setattr__(msg, attr, value)
        except Exception as e:
            error_log.swallow("minicpm_compat._set", e)


def _patch_message(msg: Any) -> None:
    """给单条消息补 tool_calls；异常时降级并留痕。"""
    try:
        if msg is None:
            return
        # 已有标准 tool_calls（Qwen 等）→ 原样透传
        try:
            if getattr(msg, "tool_calls", None):
                return
        except Exception:
            return
        content = getattr(msg, "content", "")
        if not isinstance(content, str):
            return
        calls = parse_minicpm_tool_calls(content)
        if not calls:
            if _has_function_tag(content):
                _report_compat_issue(
                    "xml_parse_failed",
                    f"unparsed <function> block, chars={len(content)}",
                )
            return
        _set(msg, "tool_calls", calls)
        _set(msg, "content", _strip_xml(content))
        try:
            meta = dict(getattr(msg, "response_metadata", None) or {})
            meta["finish_reason"] = "tool_calls"
            _set(msg, "response_metadata", meta)
        except Exception as e:
            error_log.swallow("minicpm_compat._patch_message", e)
    except Exception as e:
        _report_compat_issue("patch_failed", f"{type(e).__name__}: {e}")
        error_log.swallow("minicpm_compat._patch_message", e)


def _patch_result(result: Any) -> Any:
    """补丁 ChatResult（非流式）。任何异常都返回原 result。"""
    try:
        gens = getattr(result, "generations", None) or []
        for gen in gens:
            _patch_message(getattr(gen, "message", None))
            try:
                if getattr(gen, "message", None) is not None and \
                   getattr(gen.message, "tool_calls", None):
                    gen.finish_reason = "tool_calls"
            except Exception as e:
                _report_compat_issue("result_patch_failed", f"{type(e).__name__}: {e}")
                error_log.swallow("minicpm_compat._patch_result", e)
    except Exception as e:
        _report_compat_issue("result_patch_failed", f"{type(e).__name__}: {e}")
        error_log.swallow("minicpm_compat._patch_result", e)
    return result


def _patch_chunk(chunk: Any) -> Any:
    """补丁流式 chunk。流式下 tool call 是累积的，这里只在 chunk 自带完整
    MiniCPM XML 时补一次；多数流式场景由 _stream 的聚合兜底处理。"""
    try:
        _patch_message(chunk)
    except Exception as e:
        _report_compat_issue("chunk_patch_failed", f"{type(e).__name__}: {e}")
        error_log.swallow("minicpm_compat._patch_chunk", e)
    return chunk


def _chunk_text(chunk: Any) -> str:
    try:
        c = getattr(getattr(chunk, "message", None), "content", "")
        return c if isinstance(c, str) else ""
    except Exception:
        return ""


def _clone_chunk(chunk: Any, text: str) -> Any:
    """复制一个 chunk，只替换正文；保留 tool_call_chunks 等字段。"""
    try:
        msg = getattr(chunk, "message", None)
        if msg is None:
            return chunk
        new_msg = msg.model_copy(update={"content": text})
        return ChatGenerationChunk(message=new_msg,
                                   generation_info=getattr(chunk, "generation_info", None))
    except Exception as e:
        try:
            return ChatGenerationChunk(message=AIMessageChunk(content=text))
        except Exception:
            _report_compat_issue("clone_chunk_failed", f"{type(e).__name__}: {e}")
            return chunk


def _tool_chunk(last_chunk: Any, calls: list[dict]) -> Any:
    """把解析出的 XML 工具调用变成标准流式 tool_call_chunks。"""
    chunks = []
    for i, call in enumerate(calls):
        chunks.append({
            "name": call.get("name") or "",
            "args": json.dumps(call.get("args") or {}, ensure_ascii=False),
            "id": call.get("id") or ("call_" + uuid.uuid4().hex[:8]),
            "index": i,
            "type": "tool_call_chunk",
        })
    try:
        msg = AIMessageChunk(content="", tool_call_chunks=chunks,
                             response_metadata={"finish_reason": "tool_calls"})
        return ChatGenerationChunk(message=msg,
                                   generation_info={"finish_reason": "tool_calls"})
    except Exception as e:
        _report_compat_issue("tool_chunk_failed", f"{type(e).__name__}: {e}")
        return last_chunk


class _StreamAccumulator:
    """Accumulate a MiniCPM XML tool call while keeping surrounding text.

    Text before the opening tag is released immediately (except for a possible
    partial tag suffix). Everything from the opening tag onward is held until
    the stream ends, where the XML is parsed and any non-XML text is preserved.
    """

    def __init__(self) -> None:
        self.hold = ""
        self.xml_started = False

    def feed(self, text: str) -> str:
        if self.xml_started:
            self.hold += text
            return ""
        combined = self.hold + text
        idx = combined.lower().find(_FUNC_OPEN)
        if idx >= 0:
            self.xml_started = True
            prefix = combined[:idx]
            self.hold = combined[idx:]
            return prefix
        keep = _FUNC_OPEN_LEN - 1
        if len(combined) > keep:
            safe, self.hold = combined[:-keep], combined[-keep:]
            return safe
        self.hold = combined
        return ""

    def finish(self) -> tuple[list[dict], str]:
        if self.xml_started:
            calls = parse_minicpm_tool_calls(self.hold)
            if calls:
                return calls, _strip_xml(self.hold)
            return [], self.hold
        tail, self.hold = self.hold, ""
        return [], tail


# 后端流式瞬时错误（LM Studio/MLX 500、连接中断、超时等）自动重试：
# 只有还没向调用方输出任何 chunk 时才重试；已经输出过则把真实错误抛给上层。
_STREAM_MAX_RETRIES = 2
_STREAM_RETRY_DELAY = 1.0
_NON_RETRYABLE_HINTS = (
    "authentication", "permissiondenied", "badrequest", "notfound",
    "unprocessable", "invalidrequest",
)


_NON_RETRYABLE_STATUS = {400, 401, 403, 404, 405, 406, 409, 422}


def _is_retryable_stream_error(e: BaseException) -> bool:
    status = None
    for attr in ("status_code", "http_status", "code"):
        v = getattr(e, attr, None)
        if isinstance(v, int) and 100 <= v < 600:
            status = v
            break
    if status is None:
        resp = getattr(e, "response", None)
        v = getattr(resp, "status_code", None) if resp is not None else None
        if isinstance(v, int) and 100 <= v < 600:
            status = v
    if status is not None:
        return status not in _NON_RETRYABLE_STATUS
    name = type(e).__name__.lower()
    if any(x in name for x in _NON_RETRYABLE_HINTS):
        return False
    return True


class ChatOpenAI(_BaseChatOpenAI):
    """ChatOpenAI 兼容子类：自动补 MiniCPM5 的 tool_calls，异常时降级并留痕。"""

    if PrivateAttr is not None:
        _retry_notify: Any = PrivateAttr(default=None)
    else:  # pragma: no cover
        _retry_notify: Any = None

    def _notify_retry(self, attempt: int, max_attempts: int, err: BaseException) -> None:
        cb = getattr(self, "_retry_notify", None)
        if cb is None:
            return
        try:
            cb({"attempt": attempt, "max_attempts": max_attempts,
                "error": f"{type(err).__name__}: {str(err)[:1000]}"})
        except Exception as e:
            error_log.swallow("minicpm_compat.retry_notify", e)

    # ---------- 非流式 ----------
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        return _patch_result(result)

    # ---------- 流式（create_agent 走这条）----------
    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        # MiniCPM 的 XML 工具调用会跨多个 chunk；不能逐块 _patch_chunk（那样永远
        # 拼不出完整 XML）。正文先透传，检测到大小写不敏感的 "<function" 后扣住，
        # 流结束再转成标准 tool_calls，并保留 XML 前后的普通文本。
        # 后端在输出任何内容前报错/返回空流时自动重试，并把原始错误通过回调上报。
        for attempt in range(_STREAM_MAX_RETRIES + 1):
            acc = _StreamAccumulator()
            last = None
            yielded = False
            saw_chunk = False
            try:
                stream = super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
                for chunk in stream:
                    saw_chunk = True
                    last = chunk
                    text = _chunk_text(chunk)
                    if acc.xml_started:
                        acc.hold += text
                        continue
                    if not text:
                        # 空的 role/usage 帧照常透传，但不算“已输出”，后续报错仍可重试
                        yield _patch_chunk(chunk)
                        continue
                    safe = acc.feed(text)
                    if safe:
                        yield _clone_chunk(chunk, safe)
                        yielded = True
                if not saw_chunk:
                    raise RuntimeError("backend stream returned no chunks")
                calls, tail = acc.finish()
                if calls:
                    if tail:
                        yield _clone_chunk(last, tail)
                        yielded = True
                    yield _tool_chunk(last, calls)
                elif tail:
                    if acc.xml_started:
                        _report_compat_issue(
                            "stream_xml_unparsed",
                            f"held {len(tail)} chars without a complete tool call",
                        )
                    yield _clone_chunk(last, tail)
                return
            except Exception as e:
                _report_compat_issue("stream_failed", f"{type(e).__name__}: {e}")
                if (not yielded) and attempt < _STREAM_MAX_RETRIES \
                        and _is_retryable_stream_error(e):
                    self._notify_retry(attempt + 2, _STREAM_MAX_RETRIES + 1, e)
                    _report_compat_issue(
                        "stream_retrying",
                        f"attempt {attempt + 2}: {type(e).__name__}",
                    )
                    time.sleep(min(4.0, _STREAM_RETRY_DELAY * (attempt + 1)))
                    continue
                if yielded and acc.hold:
                    # 已经输出过部分内容：把扣住的内容交出去，再把真实错误抛给上层
                    try:
                        yield _clone_chunk(last, acc.hold)
                    except Exception as e2:
                        error_log.swallow("minicpm_compat.ChatOpenAI._stream", e2)
                raise

    # ---------- 异步非流式 ----------
    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        return _patch_result(result)

    # ---------- 异步流式 ----------
    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        for attempt in range(_STREAM_MAX_RETRIES + 1):
            acc = _StreamAccumulator()
            last = None
            yielded = False
            saw_chunk = False
            try:
                stream = super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
                async for chunk in stream:
                    saw_chunk = True
                    last = chunk
                    text = _chunk_text(chunk)
                    if acc.xml_started:
                        acc.hold += text
                        continue
                    if not text:
                        # 空的 role/usage 帧照常透传，但不算“已输出”，后续报错仍可重试
                        yield _patch_chunk(chunk)
                        continue
                    safe = acc.feed(text)
                    if safe:
                        yield _clone_chunk(chunk, safe)
                        yielded = True
                if not saw_chunk:
                    raise RuntimeError("backend stream returned no chunks")
                calls, tail = acc.finish()
                if calls:
                    if tail:
                        yield _clone_chunk(last, tail)
                        yielded = True
                    yield _tool_chunk(last, calls)
                elif tail:
                    if acc.xml_started:
                        _report_compat_issue(
                            "astream_xml_unparsed",
                            f"held {len(tail)} chars without a complete tool call",
                        )
                    yield _clone_chunk(last, tail)
                return
            except Exception as e:
                _report_compat_issue("astream_failed", f"{type(e).__name__}: {e}")
                if (not yielded) and attempt < _STREAM_MAX_RETRIES \
                        and _is_retryable_stream_error(e):
                    self._notify_retry(attempt + 2, _STREAM_MAX_RETRIES + 1, e)
                    _report_compat_issue(
                        "astream_retrying",
                        f"attempt {attempt + 2}: {type(e).__name__}",
                    )
                    await asyncio.sleep(min(4.0, _STREAM_RETRY_DELAY * (attempt + 1)))
                    continue
                if yielded and acc.hold:
                    try:
                        yield _clone_chunk(last, acc.hold)
                    except Exception as e2:
                        error_log.swallow("minicpm_compat.ChatOpenAI._astream", e2)
                raise


__all__ = ["ChatOpenAI", "parse_minicpm_tool_calls"]
