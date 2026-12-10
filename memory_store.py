"""memory_store.py — 跨会话长期记忆（BETA）

存 data/memory/MEMORY.md：纯 Markdown，用户可直接用文本编辑器查看/修改。
agent 通过 save_memory 工具追加；写入前过关键词闸门、GUI 确认。
读：MemoryMiddleware 每次模型调用前注入 system prompt（带签名缓存）。
"""
from __future__ import annotations

import hashlib
import re
import threading
from datetime import datetime
from pathlib import Path

HEADER = """# Local Harness 长期记忆

> 由 agent 通过 save_memory 追加，用户可随时编辑或删除。
> 这里的内容会在每次对话时注入给 agent 作为背景参考。

"""


class MemoryStore:
    def __init__(self, ws: Path):
        self.dir = Path(ws).resolve() / "memory"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "MEMORY.md"
        self._lock = threading.RLock()
        if not self.path.exists():
            self.path.write_text(HEADER, encoding="utf-8")

    def read(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8")
        except Exception:
            return ""

    def write(self, content: str) -> bool:
        """整体替换（GUI 直接编辑用）。"""
        try:
            tmp = self.path.with_suffix(".md.tmp")
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(self.path)
            return True
        except Exception:
            return False

    def append(self, text: str, *, source: str = "agent") -> bool:
        """追加一条带时间戳的记忆。source=agent|user。"""
        clean = str(text).strip()
        if not clean or len(clean) > 2000:
            return False
        # 去掉可能被用来伪造 Markdown 标题/分隔线的行首标记（防结构注入）
        # 多行内容压成单行，避免条目结构被 injection 破坏
        clean = " ".join(ln.strip().lstrip("-*# ") for ln in clean.splitlines()
                         if ln.strip())
        stamp = datetime.now().strftime("%Y-%m-%d")
        tag = "agent" if source == "agent" else "user"
        with self._lock:
            cur = self.read()
            if clean in cur:      # 去重：完全相同的不再写
                return False
            addition = f"- [{stamp}][{tag}] {clean}\n"
            return self.write(cur.rstrip() + "\n" + addition)

    def stats(self) -> dict:
        txt = self.read()
        lines = [ln for ln in txt.splitlines()
                 if ln.strip().startswith("- [") and len(ln.strip()) > 12]
        return {"chars": len(txt), "entries": len(lines),
                "sha256": hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]}

    def signature(self) -> str:
        """内容签名（供 middleware 判断是否变化）。"""
        return hashlib.sha256(self.read().encode("utf-8")).hexdigest()
