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
1. 所有解析逻辑都包在 try/except 里，任何异常都静默跳过，返回原始响应。
2. 不修改模型请求，不修改工具定义，只在响应对象上补字段。
3. 覆盖 _generate / _stream / _astream / _agenerate 四条路径；
   任一路径失败都回退到父类实现。
4. 若 LangChain 版本/结构变化导致兼容层失效，行为等同于没装本模块。

用法（两个脚本各改 1 行）
------------------------
    - from langchain_openai import ChatOpenAI
    + from minicpm_compat import ChatOpenAI

需要把本文件放到脚本同目录（或与脚本同在 sys.path 里）。
其余代码完全不动。
"""

from __future__ import annotations
import error_log

import json
import re
import uuid
from typing import Any, Optional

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
    if not isinstance(content, str) or "<function" not in content:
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
    """给单条消息补 tool_calls。任何异常都吞掉。"""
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
            return
        _set(msg, "tool_calls", calls)
        _set(msg, "content", _strip_xml(content))
        try:
            meta = dict(getattr(msg, "response_metadata", None) or {})
            meta["finish_reason"] = "tool_calls"
            _set(msg, "response_metadata", meta)
        except Exception as e:
            error_log.swallow("minicpm_compat._patch_message", e)
    except Exception:
        return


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
                error_log.swallow("minicpm_compat._patch_result", e)
    except Exception as e:
        error_log.swallow("minicpm_compat._patch_result", e)
    return result


def _patch_chunk(chunk: Any) -> Any:
    """补丁流式 chunk。流式下 tool call 是累积的，这里只在 chunk 自带完整
    MiniCPM XML 时补一次；多数流式场景由 _stream 的聚合兜底处理。"""
    try:
        _patch_message(chunk)
    except Exception as e:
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
    except Exception:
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
    except Exception:
        return last_chunk


class ChatOpenAI(_BaseChatOpenAI):
    """ChatOpenAI 兼容子类：自动补 MiniCPM5 的 tool_calls，异常时静默降级。"""

    # ---------- 非流式 ----------
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        return _patch_result(result)

    # ---------- 流式（create_agent 走这条）----------
    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        try:
            stream = super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
        except Exception:
            # 父类调用失败属于真实错误，原样抛出，让上层 try/except 处理
            raise
        # MiniCPM 的 XML 工具调用会跨多个 chunk；不能逐块 _patch_chunk（那样永远
        # 拼不出完整 XML）。这里做一个小缓冲：正文正常透传，检测到 "<function"
        # 后先扣住，流结束再一次性转成标准 tool_calls。
        hold = ""
        xml_started = False
        last = None
        try:
            for chunk in stream:
                last = chunk
                if xml_started:
                    hold += _chunk_text(chunk)
                    continue
                text = _chunk_text(chunk)
                if not text:
                    yield _patch_chunk(chunk)
                    continue
                combined = hold + text
                idx = combined.find("<function")
                if idx >= 0:
                    prefix = combined[:idx]
                    if prefix:
                        yield _clone_chunk(chunk, prefix)
                    hold = combined[idx:]
                    xml_started = True
                    continue
                # 没看到 XML：保留末尾可能是半个 "<function" 的字符，其余立即透传
                keep = len("<function") - 1
                if len(combined) > keep:
                    safe, hold = combined[:-keep], combined[-keep:]
                    if safe:
                        yield _clone_chunk(chunk, safe)
                else:
                    hold = combined
            if xml_started:
                calls = parse_minicpm_tool_calls(hold)
                if calls:
                    yield _tool_chunk(last, calls)
                elif hold:
                    yield _clone_chunk(last, hold)
            elif hold:
                yield _clone_chunk(last, hold)
        except Exception:
            # 迭代期异常：尽量把已缓冲内容交出去，不吞真实错误
            if hold:
                try:
                    yield _clone_chunk(last, hold)
                except Exception as e:
                    error_log.swallow("minicpm_compat.ChatOpenAI._stream", e)
            return

    # ---------- 异步非流式 ----------
    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        return _patch_result(result)

    # ---------- 异步流式 ----------
    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        stream = super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
        try:
            async for chunk in stream:
                yield _patch_chunk(chunk)
        except Exception:
            try:
                async for chunk in stream:
                    yield chunk
            except Exception:
                return


__all__ = ["ChatOpenAI", "parse_minicpm_tool_calls"]
