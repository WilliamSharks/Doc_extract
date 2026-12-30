"""A strict paragraph-only HTML view for model input. Never used for rendering."""

from html.entities import html5
from io import StringIO
import re


# Recognize an explicit, balanced subset. An error-correcting HTML parser
# could silently skip a table, attribute, comment or malformed closing tag.
_FLAGS = re.ASCII | re.IGNORECASE
_OPEN = re.compile(r"""
    [\t\r\n ]*
    (?P<document>
        (?:<!doctype[ ]+html>[\t\r\n ]*)?
        <html(?:[ ]+lang=(?P<quote>["'])[a-z]{2,3}(?:-[a-z]{2,4})?(?P=quote))?>[\t\r\n ]*
        (?:<head>[\t\r\n ]*
            (?:<meta[ ]+charset=(?:"utf-8"|'utf-8')[ ]*/?>[\t\r\n ]*)?
        </head>[\t\r\n ]*)?
        <body>[\t\r\n ]*
    )?
    (?P<main><main>[\t\r\n ]*)?
""", _FLAGS | re.VERBOSE)
_PARAGRAPH = re.compile(r"<p>([^<]+)</p>[\t\r\n ]*", _FLAGS)
_MAIN_END = re.compile(r"</main>[\t\r\n ]*", _FLAGS)
_END = re.compile(r"</body>[\t\r\n ]*</html>[\t\r\n ]*", _FLAGS)
_REFERENCE = re.compile(r"&(?:#[xX][a-fA-F0-9]{1,6};|#[0-9]{1,7};|[a-zA-Z][a-zA-Z0-9]{0,31};)?")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]")


def _decode(match):
    # Require a complete entity. Never guess a prefix of an unknown name
    # or silently substitute a replacement character for a bad code point.
    ref = match[0][1:]
    if ref.startswith("#"):
        code = int(ref[2:-1], 16) if ref[1] in "xX" else int(ref[1:-1])
        value = chr(code)
    else:
        value = html5.get(ref, "")
    if not value or not (value.isprintable() or value == "\xa0"):
        raise ValueError("Ambiguous character reference")
    return value


def paragraph_view(text: str) -> str:
    """Return visible paragraphs in order, or the entire original on any doubt."""
    start = _OPEN.match(text)
    pos = start.end()
    output = StringIO()
    while paragraph := _PARAGRAPH.match(text, pos):
        value = paragraph[1]
        if "&" in value:
            try:
                value = _REFERENCE.sub(_decode, value)
            except ValueError:
                return text
        if not value.strip() or _CONTROL.search(value):
            return text
        if output.tell():
            output.write("\n\n")
        output.write(value)
        pos = paragraph.end()
    for wrapper, closing in (("main", _MAIN_END), ("document", _END)):
        if start[wrapper]:
            end = closing.match(text, pos)
            if not end:
                return text
            pos = end.end()
    if pos != len(text) or not output.tell():
        return text
    if text.endswith("\n"):
        output.write("\n")
    return output.getvalue()
