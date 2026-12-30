"""Recognize single-column PDF prose before compressing its model-only margin."""

import re

from backend.pdf_margins import inspectable, lines_by_baseline, tilted
from backend.pdf_prose import identity
from backend.template_hints import TemplateInstruction
from backend.template_normalization import measure


_INDENT = re.compile(r"^ +", re.M)
_END = re.compile(r"""(?:[。！？!?]|(?<!\d)\.)[”’"')）】》」』]*$""")
_STRUCTURED = re.compile(r"[|\t{}=<>;]|(?<!\d),|,(?!\d{3}(?!\d))")
_SINGLE = "【总页数：1】\n[--- 第 1 页 / 共 1 页 ---]\n【文本】\n"
_PADDING = re.compile(r"(?<=[\u3400-\u9fff]) {2,}(?=[a-zA-Z0-9])")


class PdfForm(TemplateInstruction):
    """Keep the PDF policy even when using the shorter form-filling prompt."""

    def __new__(cls, full, task, policy):
        obj = super().__new__(cls, full, full.headers, task=task)
        obj.policy = policy
        return obj


def single_page_records(text):
    """Reflow only a short, single-page form. Never concatenate adjacent digits."""
    if not text.startswith(_SINGLE) or len(text) > 1800:
        return None
    lines = text[len(_SINGLE):].splitlines()
    if not lines or not lines[-1].endswith("。"):
        return None
    result = []
    for line in lines:
        line = " ".join(line.split())
        if not line or "。" in line[:-1] or any(mark in line for mark in "！？"):
            return None
        result.append(line + ("\n" if line.endswith("。") else " "))
    return "".join(result).rstrip()


def numerical_report(text, headers):
    """Allow larger spans only for a long series of similarly labelled records."""
    if not 4 <= len(headers) <= 8 or identity(headers) != headers[0]:
        return None
    specs = [measure(h) for h in headers[1:]]
    if not all(specs) or len({s[0] for s in specs}) != len(specs):
        return None
    records = text.split("。\n")
    if len(records) < 16:
        return None
    matched = 0
    for record in records:
        body = "".join(record.split())
        counts = [body.count(label) for label, _ in specs]
        if sum(n > 1 for n in counts) > 1:
            return None
        if sum(n == 1 for n in counts) >= max(2, len(specs) - 1):
            matched += 1
    if 4 * matched < 3 * len(records):
        return None
    # Retain all physical wraps, indentation, page markers and numeric literals.
    return _PADDING.sub(" ", text)


class ProseFlow:
    """All pages must qualify. Retain counters only, never live page objects."""

    def __init__(self):
        self.safe = True
        self.widths = set()
        self.sentences = 0

    def observe(self, page, reader, tables, text, failures):
        if not self.safe:
            return
        layout = reader.layout
        if (tables or failures or not text or reader.warnings or layout.ordered_text
                or layout.notices or _STRUCTURED.search(text)):
            self.safe = False
            return
        try:
            self.safe = self._check_geometry(page, layout.suppressed, text)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, ArithmeticError):
            # A missing coordinate or line-count mismatch disables this optimization.
            self.safe = False

    def _check_geometry(self, page, suppressed, text):
        if not inspectable(page) or page.rotation:
            return False
        chars = [c for c in page.chars if id(c) not in suppressed]
        spaces = {}
        for c in chars:
            if tilted(c):
                return False
            if c["text"].isspace():
                y = int(c["bottom"])
                spaces[y] = min(c["x0"], spaces.get(y, c["x0"]))

        lines = (s.rstrip() for s in text.splitlines() if s.strip())
        count = visible = sentences = 0
        for line, cells in zip(lines, lines_by_baseline(chars), strict=True):
            if len(cells) != 1:
                return False
            first = cells[0][0]
            y, x = int(first["bottom"]), first["x0"]
            # Explicit leading space glyphs can carry meaning. Check the same
            # baseline tolerance as lines_by_baseline before removing padding.
            if any(spaces.get(row, x) < x for row in range(y - 3, y + 4)):
                return False
            content = "".join(line.split())
            if content != "".join(c["text"] for c in cells[0]):
                return False
            indent = _INDENT.match(line)
            # The reader strips the first line of each page. An unpadded
            # interior line means we cannot infer a common page margin.
            if count and not indent:
                return False
            if indent:
                self.widths.add(indent.end())
                if len(self.widths) > 3 or indent.end() < 4:
                    return False
            count += 1
            visible += len(content)
            sentences += bool(_END.search(line))
        self.sentences += sentences
        # Require positive evidence on each page. A long introduction must
        # not make a sparse list or an unruled ledger on a later page eligible.
        return count > 0 and sentences * 5 >= count and visible >= 20 * count

    def compact(self, text):
        if (not self.safe or not self.widths or len(text) <= 1800 or self.sentences < 3
                or max(self.widths) - min(self.widths) > 4):
            return None
        # Preserve indentation levels, line breaks, page labels and every
        # interior space. Only the positions synthesized by layout=True shrink.
        ranks = {width: " " * i for i, width in enumerate(sorted(self.widths))}
        return _INDENT.sub(lambda m: ranks.get(len(m[0]), m[0]), text)

    def form(self, original, full, policy):
        if (self.safe and self.widths and self.sentences >= 4
                and max(self.widths) - min(self.widths) <= 4
                and isinstance(original, TemplateInstruction) and original.fill_task):
            return PdfForm(full, original.fill_task, policy)
        return None
