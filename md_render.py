"""md_render.py — 轻量 Markdown → tkinter Text 片段渲染器。

不依赖第三方库（本机无 markdown/mistune）。把一段 markdown 文本解析成
[(文本片段, 样式名), ...] 的列表，调用方按样式名映射到已配置的 Text tag。

支持的语法：
  # / ## / ### 标题        → h1 / h2 / h3
  **粗体**                → bold
  *斜体* / _斜体_          → italic
  ***粗斜体***             → bolditalic
  ~~删除线~~              → strike
  HTML 实体 &amp; &#x4E2D;  → 自动解码为文字
  - [ ] / - [x] 任务列表   → ☐ / ☑
  `行内代码`               → code
  ``` 代码块 ```           → codeblock（整块等宽）
  - / * / + 列表，1. 有序   → bullet（符号单独着色）
  > 引用                  → quote
  [文字](链接)             → link（样式名附带 URL：("link", url)）

样式名约定（调用方需在 Text 里 tag_configure 同名 tag）：
  plain, bold, italic, bolditalic, strike, code, codeblock, h1, h2, h3, bullet, bullet_mark, quote, link
"""
from __future__ import annotations

import html
import re

# 行内 token：长的放前面，避免 *** 被 ** 先吃掉
_INLINE = re.compile(
    r'(`[^`\n]+`'                       # 行内代码
    r'|\*\*\*[^*\n]+\*\*\*'             # 粗斜体
    r'|___[^_\n]+___'                   # 粗斜体（下划线式）
    r'|\*\*[^*\n]+\*\*'                 # 粗体
    r'|__(?!\s)[^_\n]+__'               # 粗体（下划线式）
    r'|~~[^~\n]+~~'                     # 删除线
    r'|\*[^*\n]+\*'                     # 斜体
    r'|(?!\s)_[^_\n]+_'                 # 斜体（下划线式）
    r'|\[[^\]\n]+\]\([^)\n]+\))'        # 链接
)

# 任务列表：- [ ] / - [x]，也兼容 * / +
_TASK = re.compile(r'^(\s*)([-*+])\s+\[([ xX])\]\s+(.*)$')

_HEAD = re.compile(r'^(#{1,6})\s+(.*)$')
_BULLET = re.compile(r'^(\s*)([-*+]|\d+\.)\s+(.*)$')
_QUOTE = re.compile(r'^\s*>\s?(.*)$')


def _inline(text: str):
    """把一行普通文本切成 (片段, 样式) 序列。链接样式为 ('link', url)。"""
    out = []
    pos = 0
    for m in _INLINE.finditer(text):
        if m.start() > pos:
            out.append((html.unescape(text[pos:m.start()]), "plain"))
        tok = m.group(0)
        if tok.startswith('`') and tok.endswith('`'):
            out.append((html.unescape(tok[1:-1]), "code"))
        elif (tok.startswith('***') and tok.endswith('***')) or (tok.startswith('___') and tok.endswith('___')):
            out.append((html.unescape(tok[3:-3]), "bolditalic"))
        elif (tok.startswith('**') and tok.endswith('**')) or (tok.startswith('__') and tok.endswith('__')):
            out.append((html.unescape(tok[2:-2]), "bold"))
        elif tok.startswith('~~') and tok.endswith('~~'):
            out.append((html.unescape(tok[2:-2]), "strike"))
        elif (tok.startswith('*') and tok.endswith('*')) or (tok.startswith('_') and tok.endswith('_')):
            out.append((html.unescape(tok[1:-1]), "italic"))
        elif tok.startswith('['):
            mm = re.match(r'\[([^\]]+)\]\(([^)]+)\)', tok)
            if mm:
                out.append((html.unescape(mm.group(1)), ("link", mm.group(2))))
            else:
                out.append((html.unescape(tok), "plain"))
        else:
            out.append((html.unescape(tok), "plain"))
        pos = m.end()
    if pos < len(text):
        out.append((html.unescape(text[pos:]), "plain"))
    if not out:
        out.append(("", "plain"))
    return out


def parse(text: str) -> list[tuple[str, object]]:
    """把 markdown 文本解析成 [(片段, 样式), ...]。"""
    text = str(text or "").replace('\r\n', '\n').replace('\r', '\n')
    lines = text.split('\n')
    out: list[tuple[str, object]] = []
    in_code = False
    code_fence = ""

    for line in lines:
        stripped = line.strip()

        # 代码块围栏 ``` 或 ~~~
        if stripped.startswith('```') or stripped.startswith('~~~'):
            fence = stripped[:3]
            if not in_code:
                in_code = True
                code_fence = fence
                # 确保代码块从新行开始（codeblock tag 自带 spacing 形成块间距）
                if out and out[-1][0] and not out[-1][0].endswith("\n"):
                    out.append(("\n", "plain"))
            elif fence == code_fence:
                in_code = False
            else:
                out.append((line + "\n", "codeblock"))
            continue
        if in_code:
            out.append((line + "\n", "codeblock"))
            continue

        # 空行：段落间距
        if not stripped:
            out.append(("\n", "plain"))
            continue

        # 标题
        m = _HEAD.match(line)
        if m:
            level = min(len(m.group(1)), 3)
            out.append((m.group(2), f"h{level}"))
            out.append(("\n", "plain"))
            continue

        # 引用
        m = _QUOTE.match(line)
        if m:
            out.append(("▎ ", "bullet_mark"))
            out.extend(_inline(m.group(1)))
            out.append(("\n", "plain"))
            continue

        # 任务列表：- [ ] / - [x]
        m = _TASK.match(line)
        if m:
            indent, mark, checked, rest = m.group(1), m.group(2), m.group(3), m.group(4)
            box = "☑ " if checked.lower() == 'x' else "☐ "
            out.append((("  " * (len(indent) // 2)) + box, "bullet_mark"))
            out.extend(_inline(rest))
            out.append(("\n", "plain"))
            continue

        # 列表
        m = _BULLET.match(line)
        if m:
            indent, mark, rest = m.group(1), m.group(2), m.group(3)
            out.append((("  " * (len(indent) // 2)) + mark + " ", "bullet_mark"))
            out.extend(_inline(rest))
            out.append(("\n", "plain"))
            continue

        # 普通段落：行内解析
        out.extend(_inline(line))
        out.append(("\n", "plain"))

    # 去掉末尾多余的一个换行（插入函数会自行处理）
    while out and out[-1][0] == "\n" and out[-1][1] == "plain":
        out.pop()
    return out


if __name__ == "__main__":
    # 自测：打印解析结果
    sample = """**故事梗概：**
- 主角苏醒：13 岁穿越到修仙世界，已摸索系统 5 年
  使用 `sudo` 修改本体信息
> 这是一条引用
### 小节标题
```python
print("hello")
```
访问 [GitHub](https://github.com) 查看。"""
    for seg, style in parse(sample):
        print(repr(seg), "->", style)
