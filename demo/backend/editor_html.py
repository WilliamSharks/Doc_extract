"""Rebuild passive document fragments from the editor's supported markup."""
from html import escape
from html.parser import HTMLParser
import re

from fastapi import HTTPException


_TAGS = frozenset("""
    p div span font strong em b i u s strike sub sup blockquote pre code br hr
    h1 h2 h3 h4 h5 h6 ul ol li table caption colgroup col thead tbody tfoot tr td th
""".split())
_OMIT = frozenset("head script style iframe object svg math template noscript title".split())
_VOID = {"hr", "br", "col"}
_CSS = frozenset("""
    font-weight font-family font-size font-style text-decoration text-align text-indent
    line-height white-space vertical-align color background-color background
    border border-top border-bottom border-left border-right border-color border-width
    border-style border-collapse border-radius border-spacing table-layout
    margin margin-left margin-right margin-top margin-bottom padding padding-top
    padding-bottom padding-left padding-right width height max-width min-width
    letter-spacing word-break overflow-wrap
""".split())
_VALUE = re.compile(r"""[\w\s#%.,"'-]+""")
_COLOR = re.compile(r"rgba?\([\d.,%\s]+\)", re.I)
_TABLE_LIMIT = 1_000_000


def check_size(rows, columns):
    # Bound the dense grid before expanding a sparse sheet or a ragged HTML table.
    if rows * columns > _TABLE_LIMIT:
        raise HTTPException(413, "The table is too large to edit safely. Use a smaller table or export the file.")


def style(value):
    declarations = []
    for part in value.split(";"):
        name, _, data = part.partition(":")
        name, data = name.strip().lower(), data.strip()
        if name not in _CSS or not data or len(data) > 256:
            continue
        important = data.lower().endswith("!important")
        if important:
            data = data[:-10].rstrip()
        # Only simple formatting tokens and RGB colors. In particular, no
        # resource references, CSS escapes, comments, variables or expressions.
        if _VALUE.fullmatch(data) or _COLOR.fullmatch(data):
            declarations.append(f"{name}:{data}" + (" !important" if important else ""))
    return ";".join(declarations)


def _attributes(tag, attrs):
    for name, value in attrs:
        if not value:
            continue
        if name == "style":
            value = style(value)
        elif name in {"colspan", "rowspan", "border", "cellspacing", "cellpadding", "width", "height", "size"}:
            if not re.fullmatch(r"[0-9]{1,4}%?", value):
                continue
        elif name in {"align", "valign", "color", "bgcolor", "face"}:
            if len(value) > 128 or not _VALUE.fullmatch(value):
                continue
        elif not (tag == "table" and name == "class" and value in {"docx-preview-table", "result-edit-table"}):
            continue
        if value:
            yield f' {name}="{escape(value, quote=True)}"'


class _Fragment(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.omit = None

    def handle_starttag(self, tag, attrs):
        if self.omit:
            return
        if tag in _OMIT:
            self.omit = tag
        elif tag in _TAGS:
            self.parts.append(f"<{tag}{''.join(_attributes(tag, attrs))}>")

    def handle_endtag(self, tag):
        if self.omit:
            if self.omit == tag:
                self.omit = None
        elif tag in _TAGS and tag not in _VOID:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.omit:
            self.parts.append(escape(data, quote=False))


def fragment(markup):
    parser = _Fragment()
    try:
        parser.feed(markup)
        parser.close()
    except (AssertionError, ValueError):
        raise HTTPException(400, "Cannot save an empty document.") from None
    return "".join(parser.parts)
