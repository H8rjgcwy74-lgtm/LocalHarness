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
  | 表格 | ... |          → ("table", rows)（由 GUI 用网格渲染）
  [文字](链接)             → link（样式名附带 URL：("link", url)）
  $$...$$ / \\[...\\]       → ("math_block", tex)（块级公式，由 GUI 渲染）
  $...$ / \\(...\\)         → ("math_inline", tex)（行内公式，由 GUI 渲染）

样式名约定（调用方需在 Text 里 tag_configure 同名 tag）：
  plain, bold, italic, bolditalic, strike, code, codeblock, h1, h2, h3, bullet, bullet_mark, quote, link
"""
from __future__ import annotations

import html
import re

# 行内强调（与旧版兼容；按优先级排列，长的放前面）
_EMPHASIS = (
    (re.compile(r'\*\*\*[^*\n]+\*\*\*'), "bolditalic", 3),
    (re.compile(r'___[^_\n]+___'), "bolditalic", 3),
    (re.compile(r'\*\*[^*\n]+\*\*'), "bold", 2),
    (re.compile(r'__(?!\s)[^_\n]+__'), "bold", 2),
    (re.compile(r'~~[^~\n]+~~'), "strike", 2),
    (re.compile(r'\*[^*\n]+\*'), "italic", 1),
    (re.compile(r'(?!\s)_[^_\n]+_'), "italic", 1),
)
_MAX_INLINE_SCAN = 64 * 1024


def _match_link(text: str, pos: int):
    """从 pos 匹配 [label](url)，限制单次扫描长度避免 O(n²)。"""
    n = len(text)
    if pos >= n or text[pos] != '[':
        return None
    rb = text.find(']', pos + 1, min(n, pos + 1 + _MAX_INLINE_SCAN))
    if rb < 0 or rb + 1 >= n or text[rb + 1] != '(':
        return None
    rp = text.find(')', rb + 2, min(n, rb + 2 + _MAX_INLINE_SCAN))
    if rp < 0:
        return None
    label = text[pos + 1:rb]
    url = text[rb + 2:rp]
    if not label or not url:
        return None
    return label, url, rp + 1


def _looks_like_math(inner: str) -> bool:
    """判断 $...$ 内容是否像数学公式，过滤货币/正文误配。"""
    s = inner.strip()
    if not s:
        return False
    if s[0].isalpha() or s[0] == '\\':
        return True
    if s[0].isdigit():
        if s[-1] in ",.;:+-*/^_=":
            return False
        if re.search(r"\s", s):
            # 数字开头且含空白：排除 "5 and" / 数字后接 Markdown 链接等正文片段；
            # 含显式数学运算符（2 + x）则保留。
            if re.search(r"\[[^\]]*\]\(", s):
                return False
            if not re.search(r"[=+\-*^_{}<>]", s):
                return False
        return True
    return s[-1] not in ",.;:+-*/^_=" and bool(
        re.search(r"[A-Za-z0-9\\]", s))


def _backtick_run_end(text: str, pos: int) -> int:
    n = pos
    while n < len(text) and text[n] == '`':
        n += 1
    return n


def _match_code(text: str, pos: int):
    """匹配行内代码（支持单个/多个反引号围栏），返回 (inner, end)。"""
    run_end = _backtick_run_end(text, pos)
    n = run_end - pos
    if n <= 0:
        return None
    close = text.find('`' * n, run_end)
    if close < 0:
        return None
    while close + n < len(text) and text[close + n] == '`':
        close = text.find('`' * n, close + n)
        if close < 0:
            return None
    return text[run_end:close], close + n


def _has_unescaped_dollar(text: str) -> bool:
    i = 0
    n = len(text)
    while i < n:
        if text[i] == '\\':
            i += 2
            continue
        if text[i] == '$':
            return True
        i += 1
    return False


def _has_markdown_link(text: str) -> bool:
    i = text.find('[')
    while i >= 0:
        if _match_link(text, i):
            return True
        i = text.find('[', i + 1)
    return False


def _find_math_close(text: str, start: int, close_token: str) -> int:
    """找公式闭合符；不跨代码，跳过转义字符，并拒绝货币误判。"""
    j = start
    n = len(text)
    limit = min(n, start + _MAX_INLINE_SCAN)
    while j < limit:
        if text.startswith(close_token, j):
            inner = text[start:j]
            if close_token in ("$", "$$"):
                if close_token == "$$" and _has_unescaped_dollar(inner):
                    return -1
                if not _looks_like_math(inner):
                    return -1
            if close_token == '\\]' and j + 2 < n and text[j + 2] == '(':
                # \[text\](url) 更像被转义的 Markdown 链接，不当作独立块公式
                return -1
            return j
        c = text[j]
        if c == '`':
            # 公式内出现反引号（代码）一律中止，避免吞代码；反引号串由主扫描器跳过
            return -1
        if c == '\\':
            j += 2 if j + 1 < n else 1
            continue
        j += 1
    return -1

# 任务列表：- [ ] / - [x]，也兼容 * / +
_TASK = re.compile(r'^(\s*)([-*+])\s+\[([ xX])\]\s+(.*)$')

_HEAD = re.compile(r'^(#{1,6})\s+(.*)$')
_BULLET = re.compile(r'^(\s*)([-*+]|\d+\.)\s+(.*)$')
_QUOTE = re.compile(r'^\s*>\s?(.*)$')
_TABLE_SEP_CELL = re.compile(r'^:?-{3,}:?$')


def _table_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith('|'):
        s = s[1:]
    if s.endswith('|'):
        s = s[:-1]
    return [c.strip().replace('\\|', '|') for c in s.split('|')]


def _is_table_sep(line: str) -> bool:
    if '|' not in line:
        return False
    cells = _table_cells(line)
    return bool(cells) and all(_TABLE_SEP_CELL.match(c) for c in cells)


def _math_block_at(lines: list[str], i: int):
    """识别多行块级公式围栏（$$ / \\[ 独占一行），返回 (tex, 结束行号)。

    单行 $$...$$ / \\[...\\] 交给 _inline 扫描器处理，保证代码/链接/转义一致；
    多行块遇到空行、代码/链接/未转义 $ 即停止，避免吞并正文或破坏保护规则。
    """
    stripped = lines[i].strip()
    for open_d, close_d in (("$$", "$$"), ("\\[", "\\]")):
        if stripped != open_d:
            continue
        parts: list[str] = []
        j = i + 1
        while j < len(lines):
            sline = lines[j].strip()
            if not sline:
                return None
            closing = sline == close_d
            head = ""
            if not closing and sline.endswith(close_d) \
                    and len(sline) > len(close_d):
                closing = True
                head = sline[:-len(close_d)].strip()
            if closing:
                if head:
                    if '`' in head or _has_unescaped_dollar(head) \
                            or _has_markdown_link(head):
                        return None
                    parts.append(head)
                tex = "\n".join(parts).strip()
                if not tex or not _looks_like_math(tex):
                    return None
                return html.unescape(tex), j
            if '`' in sline or _has_unescaped_dollar(sline) \
                    or _has_markdown_link(sline):
                return None
            parts.append(sline)
            j += 1
        return None
    return None

def _styled(text: str, parent: str):
    """解析强调内部的嵌套标记；链接保留为可点击样式，普通文字继承父样式。"""
    out = []
    for seg, st in _inline(text):
        if isinstance(st, tuple):
            out.append((seg, st))
        elif st == "plain":
            out.append((seg, parent))
        elif st == parent:
            out.append((seg, parent))
        elif {st, parent} <= {"bold", "italic"}:
            out.append((seg, "bolditalic"))
        else:
            out.append((seg, st))
    return out


def _inline(text: str):
    """把一行普通文本切成 (片段, 样式) 序列。

    扫描顺序保证代码/链接优先于公式，公式优先于强调；公式内的反引号/链接
    会让公式识别中止，避免吞掉代码或 URL 中的 $。
    """
    out = []
    i = 0
    n = len(text)
    plain_start = 0

    def flush(end: int):
        if end > plain_start:
            out.append((html.unescape(text[plain_start:end]), "plain"))

    while i < n:
        c = text[i]
        if c == '`':
            m = _match_code(text, i)
            if m is not None:
                flush(i)
                inner, end = m
                out.append((html.unescape(inner), "code"))
                i = plain_start = end
                continue
            # 未闭合的反引号串整体跳过，避免逐字符重复扫描导致 O(n²)
            i = _backtick_run_end(text, i)
            continue
        if c == '[':
            m = _match_link(text, i)
            if m:
                label, url, end = m
                flush(i)
                out.append((html.unescape(label), ("link", url)))
                i = plain_start = end
                continue
        if c == '$':
            if text.startswith('$$', i):
                close = _find_math_close(text, i + 2, '$$')
                if close != -1:
                    tex = html.unescape(text[i + 2:close].strip())
                    if tex:
                        flush(i)
                        out.append(("", ("math_block", tex)))
                        i = plain_start = close + 2
                        continue
            else:
                nxt = text[i + 1] if i + 1 < n else ''
                if nxt and nxt != '$':
                    close = _find_math_close(text, i + 1, '$')
                    if close != -1:
                        tex = html.unescape(text[i + 1:close].strip())
                        if tex:
                            flush(i)
                            out.append((tex, ("math_inline", tex)))
                            i = plain_start = close + 1
                            continue
        if c == '\\' and i + 1 < n:
            nxt = text[i + 1]
            if nxt == '\\':
                # 成对反斜杠直接跳过，避免每个 \ 都回看前面导致 O(n²)
                i += 2
                continue
            if nxt in '([':
                close = _find_math_close(text, i + 2, '\\)' if nxt == '(' else '\\]')
                if close != -1:
                    tex = html.unescape(text[i + 2:close].strip())
                    if tex:
                        flush(i)
                        if nxt == '(':
                            out.append((tex, ("math_inline", tex)))
                        else:
                            out.append(("", ("math_block", tex)))
                        i = plain_start = close + 2
                        continue
            if nxt in '[]$':
                # Markdown 转义括号/美元：跳过其后的字符，避免误判链接/公式
                i += 2
                continue
        matched = None
        for pat, style, trim in _EMPHASIS:
            m = pat.match(text, i)
            if m:
                matched = (m, style, trim)
                break
        if matched:
            m, style, trim = matched
            flush(i)
            inner = html.unescape(m.group(0)[trim:-trim])
            out.extend(_styled(inner, style))
            i = plain_start = m.end()
            continue
        i += 1
    flush(n)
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
    skip: set[int] = set()

    for i, line in enumerate(lines):
        if i in skip:
            continue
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

        # 块级公式：$$...$$ 或 \[...\]（单行/多行）
        mb = _math_block_at(lines, i)
        if mb is not None:
            tex, end_i = mb
            out.append(("", ("math_block", tex)))
            out.append(("\n", "plain"))
            skip.update(range(i + 1, end_i + 1))
            continue

        # GFM 表格：表头 + 分隔行 + 若干数据行
        if '|' in line and i + 1 < len(lines) and _is_table_sep(lines[i + 1]):
            header = _table_cells(line)
            if header:
                rows = [header]
                j = i + 2
                while j < len(lines):
                    nxt = lines[j]
                    if not nxt.strip() or '|' not in nxt:
                        break
                    cells = _table_cells(nxt)
                    if not cells:
                        break
                    rows.append(cells)
                    j += 1
                ncols = max(len(r) for r in rows)
                rows = [r + [""] * (ncols - len(r)) for r in rows]
                out.append(("", ("table", rows)))
                out.append(("\n", "plain"))
                skip.update(range(i + 1, j))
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
