"""安全富文本：Markdown 子集 → HTML（change storefront-media-rich-content）。

安全口径：**先整体 HTML 转义，再按白名单做有限的标签替换**。链接仅允许 http(s)；其它任何
HTML/脚本都只会作为转义后的文本显示。支持：粗体 `**x**`、斜体 `*x*`、行内码 `` `x` ``、
链接 `[t](https://…)`、无序 `- ` 与有序 `1. ` 列表、空行分段、段内换行。
"""
from __future__ import annotations

import html
import re

_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_ITAL = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")
_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_OL = re.compile(r"^\d+\.\s+")


def _inline(escaped: str) -> str:
    s = _CODE.sub(r"<code>\1</code>", escaped)
    s = _BOLD.sub(r"<strong>\1</strong>", s)
    s = _ITAL.sub(r"<em>\1</em>", s)
    s = _LINK.sub(r'<a href="\2" rel="noopener noreferrer" target="_blank">\1</a>', s)
    return s


def render(text: str) -> str:
    """返回安全的 HTML 片段（不含外层容器）。空文本返回空串。"""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return ""
    escaped = html.escape(raw, quote=True)
    out: list[str] = []
    para: list[str] = []
    lst: list[str] = []          # 当前列表项（ul/ol 由 saw_ol 决定）
    saw_ol = False

    def flush_para() -> None:
        nonlocal para
        if para:
            out.append("<p>" + _inline("<br>".join(para)) + "</p>")
            para = []

    def flush_list() -> None:
        nonlocal lst, saw_ol
        if lst:
            tag = "ol" if saw_ol else "ul"
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(x)}</li>" for x in lst)
                       + f"</{tag}>")
            lst = []
            saw_ol = False

    for line in escaped.split("\n"):
        stripped = line.strip()
        if not stripped:
            flush_para()
            flush_list()
            continue
        if stripped.startswith("- "):
            flush_para()
            if saw_ol:
                flush_list()
            lst.append(stripped[2:])
        elif _OL.match(stripped):
            flush_para()
            if lst and not saw_ol:
                flush_list()
            saw_ol = True
            lst.append(_OL.sub("", stripped, count=1))
        else:
            flush_list()
            para.append(stripped)
    flush_para()
    flush_list()
    return "".join(out)
