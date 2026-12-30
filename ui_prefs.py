"""ui_prefs.py — 界面偏好的小型持久化（`ui_prefs.json`，0600，与 `.env` 同级）。

只存界面状态（例如直接生成面板上次选择的媒体类型），不写入 `.env`、
不参与会话/记忆/审计，也不参与同步或备份；文件损坏或不可写时退回默认值。
"""
from __future__ import annotations

import json
from pathlib import Path

import error_log
from atomic_write import atomic_write

NAME = "ui_prefs.json"
_ALLOWED = {"media_kind"}


def _path(ws) -> Path:
    return Path(ws) / NAME


def load(ws) -> dict:
    """读取界面偏好；任何异常都返回空字典。"""
    try:
        p = _path(ws)
        if not p.is_file():
            return {}
        obj = json.loads(p.read_text(encoding="utf-8") or "{}")
        if not isinstance(obj, dict):
            return {}
        return {k: v for k, v in obj.items()
                if k in _ALLOWED and isinstance(v, str) and v}
    except Exception as e:
        error_log.swallow("ui_prefs.load", e)
        return {}


def save(ws, patch: dict) -> bool:
    """把允许的键合并写入；返回是否成功。写入使用 0600 原子写。"""
    try:
        cur = load(ws)
        for k, v in (patch or {}).items():
            if k in _ALLOWED and isinstance(v, str) and v:
                cur[k] = v
        atomic_write(_path(ws), json.dumps(cur, ensure_ascii=False, indent=2),
                     mode=0o600)
        return True
    except Exception as e:
        error_log.swallow("ui_prefs.save", e)
        return False
