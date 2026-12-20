"""Conservative, read-only PDF page furniture and unruled layout checks."""
from collections import Counter
from contextlib import closing, contextmanager
import re


# Never classify against a partial row or an incomplete page. Dense and rotated
# pages keep their text intact, even if another page supplied an apparent match.
_MAX_CHARS = 40_000
_SAMPLE_SIZE = 9
_PAGE = re.compile(
    r"(?:page|第)?\s*(\d{1,6})\s*页?(?:\s*(?:/\s*共?|of|共)\s*(\d{1,6})\s*页?)?", re.I)
_BUSINESS = re.compile(
    r"[\d:：|=<>$€¥￥%#@/]|(?:^|\s)(?:total|subtotal|balance|amount|account|invoice|order|quantity)\b"
    r"|合计|小计|总计|金额|账号|数量|单价|订单|发票|编号", re.I)


def _lines(chars):
    """Group upright visible glyphs by baseline, then separate widely spaced columns."""
    line = []
    for char in sorted(chars, key=lambda c: c["bottom"]):
        if not char["text"].strip():
            continue
        if line and char["bottom"] - line[0]["bottom"] > 3:
            yield _columns(line)
            line = []
        line.append(char)
    if line:
        yield _columns(line)


def _columns(line):
    cells = [[]]
    for char in sorted(line, key=lambda c: c["x0"]):
        if cells[-1] and char["x0"] - cells[-1][-1]["x1"] >= max(16, 1.6 * char["size"]):
            cells.append([])
        cells[-1].append(char)
    return cells


def _text(cell):
    text = []
    for i, char in enumerate(cell):
        if i and char["x0"] - cell[i - 1]["x1"] > 2:
            text.append(" ")
        text.append(char["text"])
    return "".join(text)


def _key(cell, number, total, width):
    text = _text(cell)
    if len(text) > 90:
        return None
    marker = re.fullmatch(r"[-–—]\s*(.+?)\s*[-–—]", text)
    page = _PAGE.fullmatch(marker[1] if marker else text)
    if page:
        if page[1] != str(number) or (page[2] and page[2] != str(total)):
            return None
        # Bare counters at the left edge can be record IDs.
        if text.isdecimal() and cell[0]["x0"] < width * .4:
            return None
        text = re.sub(r"\d+", "#", text.casefold())
    elif len(text) < 3 or text.endswith(("-", "‐", "\u00ad")) or _BUSINESS.search(text):
        return None
    return text


def _supported(page):
    return (hasattr(type(page), "filter") and not page.rotation and 0 < len(page.chars) <= _MAX_CHARS
            and all(c["upright"] for c in page.chars))


def _band(page):
    return min(54, page.height * .08)


def _has_body(page):
    band = _band(page)
    return (any(c["text"].strip() and c["top"] >= band and c["bottom"] <= page.height - band
                for c in page.chars)
            or any(im["width"] >= page.width / 2 and im["height"] >= page.height / 2 for im in page.images))


def _candidates(page, number, total):
    """Never match a line elsewhere on the page by string equality."""
    band = _band(page)
    for bottom in (False, True):
        def distance(c):
            return page.height - c["bottom"] if bottom else c["top"]

        # Include a small inner buffer. Never peel a line off an adjacent
        # paragraph, even if that paragraph straddles the edge of the band.
        edge = [c for c in page.chars if 0 <= distance(c) <= band + 14]
        lines = list(_lines(edge))
        if bottom:
            lines.reverse()
        for i, cells in enumerate(lines):
            if len(cells) != 1:
                continue
            cell = cells[0]
            if max(distance(c) + c["height"] for c in cell) > band:
                continue
            if i:
                outward = max(distance(c) + c["height"] for group in lines[i - 1] for c in group)
                if min(distance(c) for c in cell) - outward < 8:
                    continue
            if i + 1 < len(lines):
                inward = min(distance(c) for group in lines[i + 1] for c in group)
                if inward - max(distance(c) + c["height"] for c in cell) < 8:
                    continue
            label = _key(cell, number, total, page.width)
            if label:
                # Use the nearer alignment anchor so centered or right-aligned
                # counters still match across a change in digit count.
                left, right = cell[0]["x0"], cell[-1]["x1"]
                anchors = (left, (left + right - page.width) / 2, right - page.width)
                side = min(range(3), key=lambda i: abs(anchors[i]))
                offset = anchors[side]
                if "#" in label and side == 1 and abs(offset) <= 10:
                    offset = 0
                key = (bottom, round(distance(cell[0]) / 3), side, round(offset / 6),
                       round(cell[0]["size"]), label)
                yield key, cell


def _inside(char, boxes):
    return any(char["x0"] < right and char["x1"] > left and char["top"] < bottom and char["bottom"] > top
               for left, top, right, bottom in boxes)


class Margins:
    """Keep a small set of signatures, never pages, images or full document text."""

    def __init__(self, pages):
        self.total = len(pages)
        self.keys = set()
        sample = min(_SAMPLE_SIZE, self.total)
        if sample < 3:
            return
        counts = Counter()
        alongside_body = set()
        for i in range(sample):
            pos = i * (self.total - 1) // (sample - 1)
            page = pages[pos]
            if not hasattr(type(page), "filter"):
                continue
            try:
                if _supported(page):
                    keys = {key for key, _ in _candidates(page, pos + 1, self.total)}
                    if keys and _has_body(page):
                        alongside_body.update(keys)
                    counts.update(keys)
            except Exception:
                # A damaged sample must not prevent the normal per-page diagnosis.
                continue
            finally:
                page.close()
        self.keys = {key for key, count in counts.items() if count >= 3 and 3 * count >= 2 * sample}
        # A set of short records can consist solely of identical edge text.
        # Require independent evidence of a body or a verified counter pattern
        # ('#' is reserved for normalized page numbers) before discarding it.
        if not any("#" in key[-1] for key in self.keys):
            self.keys.intersection_update(alongside_body)

    def suppress(self, page, number, boxes):
        if not self.keys:
            return set()
        return {id(c) for key, cell in _candidates(page, number, self.total)
                if key in self.keys and not any(_inside(char, boxes) for char in cell) for c in cell}


@contextmanager
def body_page(page, suppressed):
    if not suppressed:
        yield page
        return
    try:
        filtered = page.filter(lambda obj: id(obj) not in suppressed)
    except Exception:
        yield page
        return
    with closing(filtered):
        yield filtered


def body_layout(page, number, tables, margins):
    """Return suppressed glyph identities, possible unruled columns, and edge text."""
    if not _supported(page):
        return set(), False, "", ""
    boxes = [table.bbox for table, _ in tables if table is not None]
    suppressed = margins.suppress(page, number, boxes)
    if tables:
        return suppressed, False, "", ""
    chars = (c for c in page.chars if id(c) not in suppressed)
    before = after = ""
    previous = ()
    aligned = 0
    borderless = False
    for cells in _lines(chars):
        first = cells[0][0]
        if len(cells) == 1:
            if first["top"] <= page.height * .15 and not before:
                before = _text(cells[0])
            if first["bottom"] >= page.height * .85:
                after = _text(cells[0])
        starts = tuple(cell[0]["x0"] for cell in cells)
        if len(starts) >= 3 and len(starts) == len(previous) and all(
                abs(a - b) <= 4 for a, b in zip(starts, previous)):
            aligned += 1
            if aligned >= 3:
                borderless = True
        else:
            aligned = 1
        previous = starts
    return suppressed, borderless, before, after
