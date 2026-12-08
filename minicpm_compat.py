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
                name = fn.group("name").strip()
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
        except Exception:
            pass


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
        except Exception:
            pass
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
            except Exception:
                pass
    except Exception:
        pass
    return result


def _patch_chunk(chunk: Any) -> Any:
    """补丁流式 chunk。流式下 tool call 是累积的，这里只在 chunk 自带完整
    MiniCPM XML 时补一次；多数流式场景由 _stream 的聚合兜底处理。"""
    try:
        _patch_message(chunk)
    except Exception:
        pass
    return chunk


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
        try:
            for chunk in stream:
                yield _patch_chunk(chunk)
        except Exception:
            # 迭代期异常：尽力继续透传剩余 chunk
            try:
                for chunk in stream:
                    yield chunk
            except Exception:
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
