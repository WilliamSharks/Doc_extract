"""Geometry shared by editable Office tables with inset and adjacent grids."""
from bisect import bisect_right

from backend.pdf_tool_common import checkpoint


def _host(grid, box):
    """A child must be strictly contained by one empty parent cell."""
    x, y, right, bottom = box
    if not (grid.xs[0] < x < right < grid.xs[-1] and grid.ys[0] < y < bottom < grid.ys[-1]):
        return None
    i, j = bisect_right(grid.ys, y) - 1, bisect_right(grid.xs, x) - 1
    if not (0 <= i < len(grid.values) and 0 <= j < len(grid.values[0])):
        return None
    span = next(((a, b, c, d) for a, b, c, d in grid.merges if a <= i <= c and b <= j <= d),
                (i, j, i, j))
    i, j, k, c = span
    # Small insets can share their parent with another table or drawing.
    if (grid.xs[j] < x < right < grid.xs[c+1] and grid.ys[i] < y < bottom < grid.ys[k+1]
            and 2*(right-x) > grid.xs[c+1]-grid.xs[j] and 2*(bottom-y) > grid.ys[k+1]-grid.ys[i]
            and not grid.values[i][j].strip() and (i, j) not in grid.nested):
        return span
    return None


def _expand(edges, start, end, inner):
    """Use existing matching tracks, or split a single track proportionally."""
    if end-start+2 == len(inner):
        # Do not move a child divider far from its normalized source position.
        for a, b in zip(edges[start+1:end+1], inner[1:-1]):
            outer = (a-edges[start])/(edges[end+1]-edges[start])
            if abs(outer-(b-inner[0])/(inner[-1]-inner[0])) > .1:
                return None
        return edges
    if start != end:
        return None
    scale = (edges[start+1]-edges[start])/(inner[-1]-inner[0])
    cuts = [edges[start] + (value-inner[0])*scale for value in inner[1:-1]]
    return edges[:start+1] + cuts + edges[start+1:]


def inset(parent, child, budget):
    """Flatten a nested grid without repeating text or moving neighbouring data."""
    if parent.source_turns != child.source_turns:
        return None
    host = _host(parent, child.box)
    if host is None:
        return None
    i, j, k, c = host
    xs, ys = _expand(parent.xs, j, c, child.xs), _expand(parent.ys, i, k, child.ys)
    if xs is None or ys is None:
        return None
    height, width = len(ys)-1, len(xs)-1
    if width > 64 or (parent.source_turns % 2 and height > 64) or height*width > 20000:
        return None
    added = height*width - len(parent.values)*len(parent.values[0])
    for index in range(added):
        if index % 512 == 0:
            checkpoint()
        budget.text("")
    result = type(parent)([[""] * width for _ in range(height)], xs, ys,
                          source_turns=parent.source_turns, ruled=True, rule_color=parent.rule_color)

    def transfer(grid, rows, cols):
        spans = {(a, b): (e, f) for a, b, e, f in grid.merges}
        covered = {(r, t) for a, b, e, f in grid.merges
                   for r in range(a, e+1) for t in range(b, f+1) if (r, t) != (a, b)}
        for a, row in enumerate(grid.values):
            checkpoint()
            for b, value in enumerate(row):
                old, new = (a, b), (rows[a], cols[b])
                if old in covered or (grid is parent and old == (i, j)):
                    continue
                r, t = new
                result.values[r][t] = value
                for source, target in ((grid.styles, result.styles), (grid.fills, result.fills),
                                       (grid.alignments, result.alignments)):
                    if old in source:
                        target[new] = source[old]
                if old in grid.uncertain:
                    result.uncertain.add(new)
                if grid is child or old in grid.nested:
                    result.nested.add(new)
                e, f = spans.get(old, old)
                end_row, end_col = rows[e+1]-1, cols[f+1]-1
                if (end_row, end_col) != new:
                    result.merges.append((r, t, end_row, end_col))

    transfer(parent, [a if a <= k else a+len(ys)-len(parent.ys) for a in range(len(parent.ys))],
             [b if b <= c else b+len(xs)-len(parent.xs) for b in range(len(parent.xs))])
    transfer(child, range(i, i+len(child.ys)), range(j, j+len(child.xs)))
    result.merges.sort()
    return result


def _axes(grid):
    x, y, right, bottom = grid.box
    if grid.source_turns == 1:
        return y, -right, bottom, -x
    if grid.source_turns == 2:
        return -right, -bottom, -x, -y
    if grid.source_turns == 3:
        return -bottom, x, -y, right
    return grid.box


def adjacent(grids):
    """Place tables side by side only when their upright row edges coincide."""
    if len(grids) < 2 or not all(getattr(g, "ruled", False) for g in grids):
        return {}
    turns = grids[0].source_turns
    if any(g.source_turns != turns or len(g.ys) != len(grids[0].ys) for g in grids):
        return {}
    if sum(len(g.xs) for g in grids)-1 > 64:
        return {}
    result, edges, end, col = {}, None, None, 0
    for grid in sorted(grids, key=_axes):
        x, top, right, bottom = _axes(grid)
        rows = [top+(bottom-top)*(v-grid.ys[0])/(grid.ys[-1]-grid.ys[0]) for v in grid.ys]
        if edges and (x <= end or any(abs(a-b) > 1 for a, b in zip(rows, edges))):
            return {}
        result[id(grid)] = (col, x-end if end is not None else 0)
        edges, end, col = rows, right, col+len(grid.xs)
    return result


def fit_adjacent_slides(grids, box):
    """Fit a rotated row of tables as a group, respecting the source gaps."""
    if not adjacent(grids):
        return False
    grids.sort(key=_axes)
    boxes = [_axes(grid) for grid in grids]
    left, top = boxes[0][0], min(b[1] for b in boxes)
    width, height = boxes[-1][2]-left, max(b[3] for b in boxes)-top
    x, y, right, bottom = box
    scale = min(1, (right-x)/width, (bottom-y)/height)
    start = (x+right-width*scale)/2
    head = (y+bottom-height*scale)/2
    for grid, (a, b, c, d) in zip(grids, boxes):
        grid.slide_box = (start+(a-left)*scale, head+(b-top)*scale, (c-a)*scale, (d-b)*scale, scale)
    return True
