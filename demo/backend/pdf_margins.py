"""Conservative, read-only PDF page furniture and unruled layout checks."""
from collections import Counter
from contextlib import closing, contextmanager
import re


# Never classify against a partial row or an incomplete page. Dense and rotated
# pages keep their text intact, even if another page supplied an apparent match.
_MAX_CHARS = 40_000
_SAMPLE_SIZE = 9
# Only keep simple text pages between the margin scan and the main pass.
# Count glyphs across the whole pass, not per page.
_SAMPLE_GLYPHS = 10_000
_PAGE = re.compile(
    r"(?:page|第)?\s*(\d{1,6})\s*页?(?:\s*(?:/\s*共?|of|共)\s*(\d{1,6})\s*页?)?", re.I)
_BUSINESS = re.compile(
    r"[\d:：|=<>$€¥￥%#@/]|(?:^|\s)(?:total|subtotal|balance|amount|account|invoice|order|quantity)\b"
    r"|合计|小计|总计|金额|账号|数量|单价|订单|发票|编号", re.I)


def lines_by_baseline(chars):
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


def cell_text(cell):
    text = []
    for i, char in enumerate(cell):
        if i and char["x0"] - cell[i - 1]["x1"] > 2:
            text.append(" ")
        text.append(char["text"])
    return "".join(text)


def _key(cell, number, total, width):
    text = cell_text(cell)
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


def inspectable(page):
    return hasattr(type(page), "filter") and 0 < len(page.chars) <= _MAX_CHARS


def tilted(char):
    # pdfplumber can report upside-down text as upright. Inspect the
    # horizontal scale in the text matrix in addition to the axis swap.
    return char["text"].strip() and (not char["upright"] or char.get("matrix", (1,))[0] < 0)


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
        lines = list(lines_by_baseline(edge))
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


def inside(char, boxes):
    return any(char["x0"] < right and char["x1"] > left and char["top"] < bottom and char["bottom"] > top
               for left, top, right, bottom in boxes)


@contextmanager
def sampled_pages():
    """Close any pending pages even when parsing fails or is cancelled early."""
    pending = {}
    try:
        yield pending
    finally:
        for page in pending.values():
            page.close()
        pending.clear()


class Margins:
    """Keep a small set of signatures, never pages, images or full document text."""

    def __init__(self, pages, *, pending=None):
        self.total = len(pages)
        self.keys = set()
        sample = min(_SAMPLE_SIZE, self.total)
        if sample < 3:
            return
        counts = Counter()
        alongside_body = set()
        remaining = _SAMPLE_GLYPHS if pending is not None and self.total == sample else 0
        for i in range(sample):
            pos = i * (self.total - 1) // (sample - 1)
            page = pages[pos]
            if not hasattr(type(page), "filter"):
                continue
            keep = False
            try:
                if inspectable(page) and not page.rotation and not any(map(tilted, page.chars)):
                    keys = {key for key, _ in _candidates(page, pos + 1, self.total)}
                    if keys and _has_body(page):
                        alongside_body.update(keys)
                    counts.update(keys)
                    # pdfplumber already holds parsed objects on this page.
                    # Avoid a second parse; never retain images or drawings.
                    if len(page.chars) <= remaining and page.objects.keys() == {"char"}:
                        remaining -= len(page.chars)
                        pending[pos + 1] = page
                        keep = True
            except Exception:
                # A damaged sample must not prevent the normal per-page diagnosis.
                continue
            finally:
                if not keep:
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
                if key in self.keys and not any(inside(char, boxes) for char in cell) for c in cell}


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
