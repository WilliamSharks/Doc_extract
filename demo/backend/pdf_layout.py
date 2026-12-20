"""Physical PDF page checks. Only verified two-column prose changes reading order."""
from bisect import bisect_right
from dataclasses import dataclass, field
from itertools import groupby
import re
from statistics import median

from backend.pdf_margins import cell_text, inside, inspectable, lines_by_baseline, tilted


@dataclass
class PageLayout:
    suppressed: set[int] = field(default_factory=set)
    notices: list[str] = field(default_factory=list)
    rotated_tables: set[int] = field(default_factory=set)
    first: str = ""
    last: str = ""
    ordered_text: str = ""

    @property
    def dense(self):
        return "pdf_dense_table" in self.notices


def _dense_table(rows, height):
    """Require an actual grid or aligned columns, never just two writing systems."""
    if len(rows) < 4 or len(rows[0]) < 3:
        return False
    if len(rows) < 10 and len(rows[0]) < 5 and height > 16 * len(rows):
        return False
    chinese = latin = False
    for row in rows:
        for cell in row:
            chinese |= bool(re.search(r"[\u3400-\u9fff]", cell or ""))
            latin |= bool(re.search(r"[A-Za-z]", cell or ""))
        if chinese and latin:
            return True
    return False


def _unruled(lines, layout):
    """Find successive aligned rows, resetting at a title or column change."""
    start, previous = 0, ()
    for i, cells in enumerate(lines):
        starts = tuple(cell[0]["x0"] for cell in cells)
        if len(starts) < 3 or len(starts) != len(previous) or any(
                abs(a - b) > 4 for a, b in zip(starts, previous)):
            start = i
        previous = starts
        if i - start < 2:
            continue
        if "pdf_borderless" not in layout.notices:
            layout.notices.append("pdf_borderless")
        # Bound work for long runs. A sliding sample is enough for a warning.
        sample = lines[max(start, i - 9):i + 1]
        height = sample[-1][0][0]["bottom"] - sample[0][0][0]["top"]
        if _dense_table([[cell_text(c) for c in row] for row in sample], height):
            layout.notices.append("pdf_dense_table")
            break


_CAPTION = re.compile(
    r"(?P<label>图|表|fig(?:ure)?\.?|table)\s*"
    r"(?:(?:注|notes?)\s*[:：]|(?:\d{1,4}(?:[.-]\d{1,3}){0,2}|[一二三四五六七八九十]{1,4})"
    r"(?:\s*[:：、—–]|\s*[.-](?!\d)|\s+))\s*(?P<description>\S.*)", re.I)
_NOTE = re.compile(r"(?:注|notes?)\s*[:：]\s*\S", re.I)


def _captions(lines, boxes):
    """Report standalone labels once per page. Never remove text or change a grid."""
    if len(boxes) * len(lines) > 40_000:
        return []
    found = set()
    for cells in lines:
        if len(cells) != 1 or len(cells[0]) > 200:
            continue
        cell = cells[0]
        text = cell_text(cell)
        match = _CAPTION.fullmatch(text)
        if not match and not (boxes and _NOTE.match(text)):
            continue
        left, right = cell[0]["x0"], cell[-1]["x1"]
        top, bottom = min(c["top"] for c in cell), max(c["bottom"] for c in cell)
        if any(left < x1 and right > x0 and top < y1 and bottom > y0 for x0, y0, x1, y1 in boxes):
            continue
        if match:
            # A sentence referring to a figure is not itself a caption.
            if re.match(r"(?:shows?|lists?|gives?|contains?|illustrates?|describes?|is|was)\b|所示|显示|列出",
                        match["description"], re.I):
                continue
            figure = match["label"].casefold().startswith(("图", "fig"))
            found.add("pdf_figure_caption" if figure else "pdf_table_caption")
        elif any(0 <= top - y1 <= 2 * (bottom - top) and x0 <= left < x1 for x0, _, x1, y1 in boxes):
            # A generic "Note:" needs a nearby table directly above it.
            found.add("pdf_table_caption")
    return sorted(found)


def _prose(column, width):
    # A two-column invoice, dictionary or list of values must stay row-wise.
    texts = [cell_text(cell) for cell in column]
    if any(re.search(r"[\d:：|=$¥￥%€@]|\.\.\.", text) for text in texts):
        return False
    if not any(re.search(r"[。！？.!?]", text) for text in texts):
        return False
    starts = [cell[0]["x0"] for cell in column]
    return (max(starts) - min(starts) <= width * .025
            and sum(cell[-1]["x1"] - cell[0]["x0"] >= width * .18 for cell in column) >= 3)


def _verified_text(chars, cells):
    """Only accept a lossless, line-for-line extraction from each block."""
    from pdfplumber.utils import extract_text

    try:
        text = extract_text(chars).strip()
    except Exception:
        return ""
    expected = ["".join(cell_text(cell).split()) for cell in cells]
    actual = ["".join(s.split()) for s in text.splitlines() if s.strip()]
    return text if actual == expected else ""


def _column_text(page, lines, chars):
    """Return None for ordinary layouts, an empty string for an uncertain split."""
    width = page.width
    left, right = [], []
    obstacle = False
    for cells in lines:
        if len(cells) > 2:
            obstacle = True
            continue
        for cell in cells:
            if cell[0]["x0"] < .34 * width and cell[-1]["x1"] <= .54 * width:
                left.append(cell)
            elif .44 * width <= cell[0]["x0"] < .76 * width:
                right.append(cell)
            else:
                obstacle = True
    if min(len(left), len(right)) < 3:
        return
    overlap = min(col[-1][0]["bottom"] for col in (left, right)) - max(col[0][0]["top"] for col in (left, right))
    gap = min(cell[0]["x0"] for cell in right) - max(cell[-1]["x1"] for cell in left)
    if overlap < page.height * .08:
        return
    if gap < width * .04:
        # A cross-column heading may intrude into a real gutter. In that case
        # report the repeated split below it without moving any text.
        pairs = sum(len(row) == 2 and row[0][-1]["x1"] <= .52 * width
                    and row[1][0]["x0"] >= .48 * width for row in lines)
        if pairs < 3:
            return
        obstacle = True
    # Obvious key/value pairs are not prose columns.
    if any(all(not re.search(r"[A-Za-z\u3400-\u9fff]", cell_text(cell)) for cell in col)
           for col in (left, right)):
        return
    if not obstacle and _prose(left, width) and _prose(right, width):
        seam = (max(cell[-1]["x1"] for cell in left) + min(cell[0]["x0"] for cell in right)) / 2
        parts = [_verified_text([c for c in chars if (c["x0"] < seam) == is_left], column)
                 for column, is_left in ((left, True), (right, False))]
        if all(parts):
            return "\n\n".join(parts)
    return ""


def _section_text(page, sections, chars, size):
    """Separate titles before splitting columns. Reject the whole rewrite on ambiguity."""
    if sections[-1][0]:
        return ""
    cuts = []
    for (_, before), (_, after) in zip(sections, sections[1:]):
        bottom = max(c["bottom"] for cell in before[-1] for c in cell)
        top = min(c["top"] for cell in after[0] for c in cell)
        if top - bottom < size / 2:
            return ""
        cuts.append((top + bottom) / 2)
    # Keep explicit spaces and the original glyph order within each block.
    blocks = [[] for _ in sections]
    for c in chars:
        blocks[bisect_right(cuts, c["bottom"])].append(c)
    parts = []
    for (title, lines), block in zip(sections, blocks):
        part = (_verified_text(block, [line[0] for line in lines]) if title
                else _column_text(page, lines, block))
        if not part:
            return ""
        parts.append(part)
    return "\n\n".join(parts)


def _columns(page, lines, chars, layout):
    if len(lines) < 3:
        return
    size = median(cell[0]["size"] for row in lines for cell in row)

    def heading(cells):
        cell = cells[0]
        return (len(cells) == 1 and cell[0]["x0"] <= page.width * .46
                and cell[-1]["x1"] >= page.width * .54
                and min(c["size"] for c in cell) >= size * 1.25
                and any(c["text"].isalpha() for c in cell)
                and not _CAPTION.fullmatch(cell_text(cell)))

    sections = [(title, list(rows)) for title, rows in groupby(lines, heading)]
    if len(sections) > 1:
        layout.ordered_text = _section_text(page, sections, chars, size)
        if layout.ordered_text:
            layout.notices.extend(("pdf_spanning_title", "pdf_columns"))
            return
    text = _column_text(page, lines, chars)
    if text is not None:
        layout.ordered_text = text if len(sections) == 1 else ""
        layout.notices.append("pdf_columns" if layout.ordered_text else "pdf_columns_uncertain")


def body_layout(page, number, tables, margins):
    layout = PageLayout()
    if not hasattr(type(page), "filter"):
        return layout
    if page.rotation:
        layout.rotated_tables.update(range(len(tables)))
        layout.notices.append("pdf_rotation")
        return layout
    if not inspectable(page):
        return layout
    turned = [c for c in page.chars if tilted(c)]
    if turned:
        # A rotated side note must not disable an unrelated upright table.
        layout.notices.append("pdf_rotation")
        for i, (table, _) in enumerate(tables):
            if (table is None or len(turned) * len(tables) > 40_000
                    or any(inside(c, [table.bbox]) for c in turned)):
                layout.rotated_tables.add(i)
    else:
        boxes = [table.bbox for table, _ in tables if table is not None]
        layout.suppressed = margins.suppress(page, number, boxes)
        chars = [c for c in page.chars if id(c) not in layout.suppressed]
        lines = list(lines_by_baseline(chars))
        layout.notices.extend(_captions(lines, boxes))
    if tables or turned:
        if any(i not in layout.rotated_tables and table is not None
               and _dense_table(rows, table.bbox[3] - table.bbox[1])
               for i, (table, rows) in enumerate(tables)):
            layout.notices.append("pdf_dense_table")
        return layout
    _unruled(lines, layout)
    if "pdf_borderless" not in layout.notices:
        _columns(page, lines, chars, layout)
    # A standalone line at either edge can still break across pages when
    # an unruled table occupies the middle of the page.
    if not layout.ordered_text:
        for cells in lines:
            first = cells[0][0]
            if len(cells) == 1:
                if first["top"] <= page.height * .15 and not layout.first:
                    layout.first = cell_text(cells[0])
                if first["bottom"] >= page.height * .85:
                    layout.last = cell_text(cells[0])
    return layout
