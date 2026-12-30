"""Visible cell geometry and solid colors for editable PDF tables."""
from bisect import bisect_left

from backend.pdf_tool_common import checkpoint


def grid_ink(edges, xs, ys, style):
    """Estimate the common printed rule color from actual strokes, ignoring fills."""
    weights = {}
    axes = [set(), set()]
    for edge in edges:
        if not edge.get("stroke") or edge.get("orientation") not in ("h", "v"):
            continue
        horizontal = edge["orientation"] == "h"
        if horizontal:
            cuts, limits, pos, lo, hi = ys, xs, edge["top"], edge["x0"], edge["x1"]
        else:
            cuts, limits, pos, lo, hi = xs, ys, edge["x0"], edge["top"], edge["bottom"]
        i = bisect_left(cuts, pos-1.5)
        length = min(hi, limits[-1]) - max(lo, limits[0])
        if i == len(cuts) or cuts[i] > pos+1.5 or length < 4:
            continue
        axes[int(horizontal)].add(i)
        color = edge.get("stroking_color")
        if isinstance(color, (int, float)):
            color = (color,)
        rgb = style({"size": 12, "non_stroking_color": color}).color
        weights[rgb] = weights.get(rgb, 0) + length
    if min(map(len, axes)) >= 2:
        return max(weights, key=weights.get)


def ink_color(ink, fill=None):
    """Keep light text on dark fills, with a visible fallback for lost backgrounds."""
    text, paper = bytes.fromhex(ink), bytes.fromhex(fill or "FFFFFF")
    if max(abs(a - b) for a, b in zip(text, paper)) < 32:
        return "000000" if sum(c * w for c, w in zip(paper, (3, 6, 1))) >= 1280 else "FFFFFF"
    return ink


def _upright(box, turns):
    x, top, right, bottom = box
    if turns == 1:
        return top, -right, bottom, -x
    if turns == 2:
        return -right, -bottom, -x, -top
    if turns == 3:
        return -bottom, x, -top, right
    return box


def cell_content(chars, cell, turns):
    """Read in the table's writing direction, including spaces and line breaks."""
    from pdfplumber.utils import extract_text

    if turns:
        upright = []
        for char in chars:
            original = (char["x0"], char["top"], char["x1"], char["bottom"])
            x, top, right, bottom = _upright(original, turns)
            # On sideways pages pdfminer reports glyph advance as font size.
            upright.append(dict(char, x0=x, top=top, x1=right, bottom=bottom,
                                doctop=char["doctop"]-char["top"]+top, width=right-x, height=bottom-top,
                                upright=bool(char["upright"]) != bool(turns % 2),
                                size=bottom-top if turns % 2 else char["size"]))
        chars = upright
    text = extract_text(chars)
    visible = [char for char in chars if char["text"].strip()]
    if not visible:
        return text, None, None
    left, _, right, _ = _upright(cell, turns)
    before = max(0, min(c["x0"] for c in visible) - left)
    after = max(0, right - max(c["x1"] for c in visible))
    tolerance = max(1.5, min(5, .05 * (right - left)))
    if min(before, after) >= 1 and abs(before - after) <= tolerance:
        align = "center"
    else:
        align = "right" if before > after else "left"
    return text, visible[0], align


def cell_fills(rects, rows, xs, ys, style):
    """Use the last solid rectangle covering a whole cell, never a thin rule or a local highlight."""
    fills = {}
    for rect in rects:
        if not rect.get("fill"):
            continue
        color = rect.get("non_stroking_color")
        if not isinstance(color, (tuple, list)) or len(color) not in (1, 3, 4) or not all(
                isinstance(v, (float, int)) and 0 <= v <= 1 for v in color):
            continue
        checkpoint()
        ink = style({"size": 12, "non_stroking_color": color}).color
        x, y, right, bottom = (rect[key] for key in ("x0", "top", "x1", "bottom"))
        # Restrict the scan to overlapping anchors. Snapped grid lines can
        # differ from the actual fill boundary by a fraction of a point.
        start = bisect_left(xs, x-1.5)
        stop = bisect_left(xs, right, hi=len(xs)-1)
        for i in range(bisect_left(ys, y-1.5), bisect_left(ys, bottom, hi=len(ys)-1)):
            for j in range(start, stop):
                cell = rows[i].cells[j]
                if cell is None:
                    continue
                a, b, c, d = cell
                dx, dy = min(1.5, .05*(c-a)), min(1.5, .05*(d-b))
                if x <= a+dx and right >= c-dx and y <= b+dy and bottom >= d-dy:
                    fills[i, j] = ink
    return fills
