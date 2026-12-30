"""Read ruled PDF tables in page order, without changing physical row addresses."""
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
import re
import unicodedata

from backend.layout import notice
from backend.pdf_layout import PageLayout, body_layout
from backend.pdf_margins import Margins


def header_key(value):
    return "".join(value.split()).casefold()


def _labels(cells):
    return tuple(header_key(value) for value in cells)


def drop_header_echoes(result, repeated_headers):
    """Discard only full column-name echoes verified on the physical pages."""
    if not repeated_headers or result.get("mode") != "rows" or not result.get("rows"):
        return

    def echoed(row):
        if not isinstance(row, dict) or not all(isinstance(value, str) for value in row.values()):
            return False
        labels = _labels(row.keys())
        return (len(set(labels)) == len(labels) and labels == _labels(row.values())
                and frozenset(labels) in repeated_headers)

    rows = [row for row in result["rows"] if not echoed(row)]
    if rows and len(rows) < len(result["rows"]):
        result["rows"] = rows
        if "row_count" in result:
            result["row_count"] = len(rows)
        if isinstance(result.get("preview_rows"), list):
            result["preview_rows"] = rows[:len(result["preview_rows"])]


def _trace_key(items):
    return frozenset((k, str(v).strip()) for k, v in items if v is not None and str(v).strip())


def trace_index(source_trace):
    """Resolve exact business rows in physical order before fuzzy matching."""
    index = defaultdict(OrderedDict)
    for page in source_trace.get("pages", []):
        # Each page uses small stacks, including the common single-row match.
        # Push in reverse order so pop() yields the first physical row.
        for table in reversed(page.get("tables", [])):
            headers = table.get("headers")
            if not headers or len(set(headers)) != len(headers):
                continue
            labels = _labels(headers)
            physical = None
            for row in reversed(table["rows"]):
                if (row["row_index"] <= table["header_row"] or row.get("repeated_header")
                        or _labels(row["cells"]) == labels):
                    continue
                values = row["cells"]
                if row.get("inherited"):
                    if physical is None:
                        physical = {r["row_index"]: r for r in table["rows"]}
                    meta = row["cell_meta"].copy()
                    for col, origin in row["inherited"]:
                        meta[col] = physical[origin]["cell_meta"][col]
                    row = dict(row, cell_meta=meta)
                    values = [cell["text"] for cell in meta]
                pages = index[_trace_key(zip(headers, values))]
                pages.setdefault(row["page"], []).append((headers, row))
    return index


PAGE_FIELDS = ("来源页码", "Source page", "source_page", "页码")


def take_trace(index, result_row):
    """Consume each physical match once. A real column outranks a page annotation."""
    pages = index.get(_trace_key(result_row.items()))
    if pages:
        page = next(iter(pages))
    else:
        for name in PAGE_FIELDS:
            match = re.fullmatch(r"([1-9]\d{0,8})(?:-\1)?", str(result_row.get(name, "")).strip())
            if match:
                page = int(match[1])
                pages = index.get(_trace_key((k, v) for k, v in result_row.items() if k != name))
                if pages and page in pages:
                    break
        else:
            return None
    physical = pages[page].pop()
    if not pages[page]:
        del pages[page]
    return physical


def _kind(value):
    if re.fullmatch(r"\d{1,4}[-/.年]\d{1,2}[-/.月]\d{1,4}日?", value):
        return "date"
    if re.fullmatch(r"[$€￥¥]?[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?%?", value):
        return "number"
    if re.fullmatch(r"[A-Za-z]+[-_]?\d+", value):
        return "code"
    return "text"


def _consecutive(before, after):
    # Only use a short leading counter or prefixed identifier as sequence evidence.
    left, right = (re.fullmatch(r"([A-Za-z]*[-_]?)(\d{1,15})", s) for s in (before, after))
    return left and right and left[1] == right[1] and int(left[2]) + 1 == int(right[2])


@dataclass
class Fragment:
    rows: list
    header: list
    header_index: int
    header_page: int
    continued: bool = False
    rotated: bool = False
    multilevel: bool = False
    uncertain_header: bool = False
    changed_header: bool = False
    leaves: tuple = ()
    repeated: set = field(default_factory=set)
    inherited: dict = field(default_factory=dict)

    def values(self, index):
        """Resolve validated spans only for extraction. Keep physical cells intact."""
        cells = self.rows[index]
        if index in self.inherited:
            cells = cells.copy()
            for col, origin in self.inherited[index]:
                cells[col] = self.rows[origin][col]
        return cells

    def header_labels(self):
        """Do not suppress equal data rows mistaken for an independent header."""
        labels = _labels(self.header)
        if not all(labels) or len(set(labels)) != len(labels) or any(_kind(s) != "text" for s in labels):
            return ()
        return labels

    def records(self, *, start=None):
        """Yield original one-based row numbers. Keep repeated business records."""
        labels = self.header_labels()
        for index, cells in enumerate(self.rows, 1):
            if index <= (self.header_index + 1 if start is None else start):
                continue
            if index - 1 not in self.repeated and any(cells) and _labels(cells) != labels:
                yield index, self.values(index - 1)

    def model_lines(self):
        """Expose column context to isolated chunks without inventing a physical row."""
        lines = []
        if self.continued:
            lines.append(f"[续表，列名承自第 {self.header_page} 页：" + "、".join(self.header) + "]")
        elif self.multilevel:
            lines.append(" | ".join(self.header))
        labels = self.header_labels()
        for index, cells in enumerate(self.rows):
            if index in self.repeated or (self.multilevel and index <= self.header_index):
                continue
            if not any(cells):
                continue
            if _labels(cells) == labels and (self.continued or index > self.header_index):
                continue
            lines.append(" | ".join(self.values(index)))
        return lines


def _edges(physical):
    """One complete row anchors all vertical grid lines, even if the last row is merged."""
    for row in physical:
        if row.cells and None not in row.cells:
            return tuple(cell[0] for cell in row.cells) + (row.cells[-1][2],)
    return ()


def _merged_header(physical, rows):
    """Return None for ordinary tables, () for an unsafe hierarchy, or a verified header.

    A missing physical cell is only a span if an actual bounding box covers it.
    Blank text alone never supplies evidence for a parent or child column.
    """
    if len(physical) < 2 or None not in physical[0].cells:
        return None
    top = physical[0].cells
    if sum(cell is not None for cell in top) < 2:
        # A standalone title above ordinary labels isn't a parent field.
        # Nested spans below a spanning title need manual inspection.
        return () if None in physical[1].cells else None
    if len(rows) != len(physical):
        return ()
    vertical = any(cell and cell[3] > physical[1].bbox[1] for cell in top)
    if not vertical and any(_kind(v) != "text" for v in rows[1] if v):
        return None  # A single damaged ruling directly above data is not a tier.
    width = len(top)
    edges = _edges(physical)
    if width > 128 or len(edges) != width + 1:
        return ()
    boundaries = {x: col for col, x in enumerate(edges)}
    paths = [[] for _ in top]
    active = [None] * width
    shape = []
    for depth in range(1, min(4, len(physical))):
        band = physical[depth - 1]
        y, next_y = band.bbox[1], physical[depth].bbox[1]
        if len(band.cells) != width or len(rows[depth - 1]) != width:
            return ()
        layer = []
        for start, box in enumerate(band.cells):
            parent = active[start]
            if box is None:
                if not parent or parent[2] < next_y:
                    return ()
                continue
            left, upper, right, lower = box
            end = boundaries.get(right, -1)
            if left != edges[start] or end <= start or upper != y or lower < next_y:
                return ()
            if parent and (parent[2] != upper or end > parent[1]):
                return ()  # The child would cut across an earlier group boundary.
            label = " ".join(rows[depth - 1][start].split())
            if not label or len(label) > 80 or _kind(label) != "text":
                return ()
            # Keep physical boundaries separate from display paths. A literal
            # slash in one label can render just like two different levels.
            layer.append((start, end, header_key(label)))
            for col in range(start, end):
                if active[col] != parent:
                    return ()
                paths[col].append(label)
                active[col] = (start, end, lower)
        shape.append(tuple(layer))
        if any(end - start > 1 for start, end, _ in active):
            continue
        if depth < 2 or any(bottom != next_y for _, _, bottom in active):
            return ()
        fields = [" / ".join(path) for path in paths]
        if len(set(_labels(fields))) != width:
            return ()
        if not vertical and not any(_kind(v) != "text" for row in rows[depth:depth + 2] for v in row if v):
            return ()  # Without a vertical span, all-text data can resemble a second tier.
        return fields, depth - 1, edges, tuple(shape)
    return ()


def _detail_grid(physical, rows, start, edges, hierarchy):
    """Prove each missing cell is covered by an earlier box in exactly one column.

    Complete repeated tiers are allowed only if the resulting paths and physical
    boundaries agree. No vertical span may cross a repeated header.
    """
    active, spans, repeated = {}, [], set()
    if not edges or len(physical) != len(rows):
        return None
    for index in range(start, len(physical)):
        if index in repeated:
            continue
        row = physical[index]
        if len(row.cells) != len(edges) - 1 or len(rows[index]) != len(row.cells):
            return None
        if hierarchy and not active and None in row.cells:
            # Three tiers plus two candidate records suffice to validate a repeat.
            again = _merged_header(physical[index:index + 5], rows[index:index + 5])
            if again and again[2] == edges and again[3] == hierarchy:
                repeated.update(range(index, index + again[1] + 1))
                continue
        top = row.bbox[1]
        bottom = physical[index + 1].bbox[1] if index + 1 < len(physical) else row.bbox[3]
        for col, cell in enumerate(row.cells):
            if cell is None:
                if col not in active or rows[index][col]:
                    return None
                origin, lower = active[col]
                if lower < bottom:
                    return None
                if lower == bottom:
                    spans.append((col, origin, index))
                    del active[col]
            elif (col in active or cell[0] != edges[col] or cell[2] != edges[col + 1]
                  or cell[1] != top or cell[3] < bottom):
                return None
            elif cell[3] > bottom:
                active[col] = (index, cell[3])
    return None if active else (spans, repeated)


_GROUP_FIELDS = frozenset((
    "region", "area", "group", "department", "division", "category", "city", "province",
    "country", "branch", "district", "team", "地区", "区域", "分组", "组别", "部门", "类别",
    "分类", "品类", "城市", "省份", "国家", "分公司", "网点", "团队",
))
_TRADITIONAL = str.maketrans("總計匯彙", "总计汇汇")
_CHINESE_TOTAL = re.compile(r"[合总小累共分]计|汇总|合共|总共|总和|加总")
_ENGLISH_TOTAL = re.compile(
    r"\b(?:(?:grand(?:sub)?|sub|group|section|department|running|overall|cumulative|net) ?)?"
    r"(?:t ?o ?t ?a ?l|s ?u ?m(?: ?m ?a ?r ?(?:y|i ?e ?s))?|roll ?up|aggregate)s?\b")


def _has_total(cells):
    # PDF layout can put spaces, punctuation or even cell boundaries inside
    # a summary label. Treat digits and level prefixes as word boundaries.
    text = unicodedata.normalize("NFKC", " ".join(cells)).translate(_TRADITIONAL)
    if _CHINESE_TOTAL.search(re.sub(r"[\W_]+", "", text)):
        return True
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    return bool(_ENGLISH_TOTAL.search(re.sub("[^a-z]+", " ", text.casefold())))


def _physical_leaves(hierarchy, width):
    # A literal slash inside a cell is not a parent/child delimiter.
    leaves = [""] * width
    for layer in hierarchy:
        for start, end, label in layer:
            if end == start + 1:
                leaves[start] = label
    return tuple(leaves)


def _leaf_match(labels, fields):
    return len(labels) == len(fields) and all(not v or v == f for v, f in zip(labels, fields))


def _inherit_groups(fragment, spans):
    """Fill text groups only. Amounts, identifiers and totals must never be copied."""
    labels = fragment.header_labels()
    if not labels or len(labels) > 128:
        return True
    leaves = fragment.leaves or labels
    # A vertically merged summary may be empty on the physical rows below
    # its origin. Protect all those rows, including spans in other columns.
    totals = {}
    for col, first, last in spans:
        if _has_total([fragment.rows[first][col]]):
            totals.update(dict.fromkeys(range(first, last + 1), True))
    uncertain = False
    for col, first, last in spans:
        value = fragment.rows[first][col]
        field_name = leaves[col]
        safe = (first > fragment.header_index and last - first <= 512
                and field_name in _GROUP_FIELDS
                and 0 < len(value) <= 80 and any(ch.isalpha() for ch in value)
                and not re.search(r"[\r\n\d$€¥￥%]", value))
        if safe:
            for i in range(first, last + 1):
                row = fragment.rows[i]
                if i not in totals:
                    totals[i] = _has_total(row)
                if (totals[i] or not any(v for j, v in enumerate(row) if j != col)
                        or _leaf_match(_labels(row), leaves)):
                    safe = False
                    break
        if safe:
            for i in range(first + 1, last + 1):
                fragment.inherited.setdefault(i, []).append((col, first))
        else:
            uncertain = True
    return uncertain


@dataclass
class _Tail:
    width: int
    header: list
    header_page: int
    edges: tuple
    last: list
    near_bottom: bool
    clear: bool
    dense: bool
    hierarchy: tuple
    changed_header: bool


def _header_changed(previous, fragment, hierarchy, labels, prior):
    """Separate a new explicit header from plausible heading-free detail rows."""
    if not prior or not labels or len(labels) != len(prior):
        return False
    if labels == prior:
        return hierarchy != previous.hierarchy
    if hierarchy or (previous.hierarchy and fragment.header_labels()):
        return True
    if sorted(labels) == sorted(prior):
        return False  # The existing reordering path already keeps these tables separate.
    # Replacing a few key fields can leave a row looking like typed data,
    # especially in columns headed by years or short codes.
    shared = set(labels) & set(prior)
    return (len(shared) >= 2 or bool(fragment.header_labels())) and len(shared) * 2 >= len(prior)


def _aligned(tail, edges, page, table, suppressed):
    if not (tail.edges and edges and tail.last and tail.clear):
        return False
    if len(edges) != len(tail.edges) or any(abs(a - b) > 3 for a, b in zip(edges, tail.edges)):
        return False
    top = table.bbox[1]
    if top > page.height * 0.25 or any(c["text"].strip() and c["bottom"] < top
                                     for c in page.chars if id(c) not in suppressed):
        return False
    return True


def _split_word(left, right):
    return right[:1].islower() and bool(re.search(r"[^\W\d_][-\u2010\u00ad]$", left))


def _split_row(left, right):
    if not right or len(left) != len(right):
        return False
    return (any(_split_word(a, b) for a, b in zip(left, right))
            or (not right[0] and (sum(map(bool, right)) == 1
                                  or any(not a and b for a, b in zip(left, right)))))


def _can_continue(tail, fragment, *, start=0):
    labels = _labels(tail.header)
    if _has_total(tail.last):
        return False
    first = fragment.rows[start] if start else fragment.header
    if not tail.near_bottom and not _consecutive(tail.last[0], first[0]):
        return False
    for index, row in enumerate(fragment.rows):
        if index < start or index in fragment.repeated or not any(row):
            continue
        if _labels(row) == labels:
            if tail.hierarchy:
                return False  # A flat row cannot prove repetition of multiple tiers.
            continue
        # A row of labels or a change in a typed column is ambiguous, even
        # when the grids line up. Require two comparable values per row.
        if len(row) != len(tail.header):
            return False
        matches = 0
        typed = False
        for left, right in zip(tail.last, row):
            if not left or not right:
                continue
            kind = _kind(left)
            if _kind(right) != kind:
                return False
            matches += 1
            typed |= kind != "text"
        if matches < 2 or not typed:
            return False
    return True


class TableReader:
    """One per PDF pass. Carry only the prior page's last table, never a page object."""

    def __init__(self, repeated_headers=None, *, pages=(), pending=None):
        self.tail = None
        self.margins = Margins(pages, pending=pending)
        self.layout = PageLayout()
        self.warnings = {}
        self._page_warnings = set()
        self.repeated_headers = repeated_headers
        self._ambiguous_echoes = set()

    def _record_repeat(self, labels):
        if self.repeated_headers is not None:
            key = frozenset(labels)
            if key not in self._ambiguous_echoes:
                self.repeated_headers.add(key)

    def report(self, total):
        for code, group in self.warnings.items():
            notice(code, total=total, **group)

    def _warn(self, code, page_number):
        group = self.warnings.setdefault(code, dict(count=0, pages=[]))
        if code in self._page_warnings:
            return
        self._page_warnings.add(code)
        group["count"] += 1
        if len(group["pages"]) < 60:
            group["pages"].append(page_number)

    def _reject_header(self, fragment, number):
        fragment.header, fragment.header_index = [], -1
        fragment.repeated.clear()
        fragment.uncertain_header = True
        self._warn("pdf_header_uncertain", number)

    def read(self, page, number, failures=None):
        self._page_warnings.clear()
        previous, self.tail = self.tail, None
        previous_line, self.layout = self.layout.last, PageLayout()
        try:
            # find_tables() exposes ruled geometry. Text-only adapters with
            # extract_tables() cannot establish a headerless continuation.
            if hasattr(type(page), "find_tables"):
                tables = [(table, table.extract()) for table in page.find_tables()]
            else:
                tables = [(None, rows) for rows in (page.extract_tables() or [])]
        except Exception:
            if failures is not None:
                failures.append("tables")
            return []
        try:
            self.layout = body_layout(page, number, tables, self.margins)
        except Exception:
            # Unusable coordinates must not prevent extraction of the original text.
            pass
        for code in self.layout.notices:
            self._warn(code, number)
        if _split_word(previous_line, self.layout.first):
            self._warn("pdf_split_row", number)
        fragments = []
        for index, (table, raw) in enumerate(tables):
            rows = [[str(v).strip() if v is not None else "" for v in row or []] for row in raw or []]
            if index in self.layout.rotated_tables:
                # A rotated grid can be transposed. Keep it for review, without
                # interpreting a physical column as a row of field names.
                fragments.append(Fragment(rows, [], -1, number, rotated=True))
                continue
            leading = next((row for row in rows if any(row)), [])
            first = next((i for i, cells in enumerate(rows) if sum(bool(v) for v in cells) >= 2), -1)
            fragment = Fragment(rows, rows[first] if first >= 0 else [], first, number)
            fragments.append(fragment)
            if not leading:
                continue
            physical = table.rows if table is not None else []
            merged = _merged_header(physical, rows)
            edges = merged[2] if merged else _edges(physical)
            aligned = not index and previous and _aligned(previous, edges, page, table, self.layout.suppressed)
            shape = merged[3] if merged else ()
            hierarchy = shape or (previous.hierarchy if aligned else ())
            start = merged[1] + 1 if merged else 0
            detail = _detail_grid(physical, rows, start, edges, hierarchy)
            if (merged == () or (detail is None and hierarchy and (merged or not fragment.header_labels()))):
                self._reject_header(fragment, number)
                continue
            if merged:
                fragment.header, fragment.header_index = merged[:2]
                fragment.multilevel = True
                self._warn("pdf_multilevel_header", number)
            if detail is None:
                spans, edges = [], ()
                aligned = False
                if any(cell and cell[3] > physical[i + 1].bbox[1]
                       for i, band in enumerate(physical[:-1]) for cell in band.cells):
                    self._warn("pdf_rowspan_uncertain", number)
            else:
                spans, fragment.repeated = detail
            if index == 0 and previous:
                labels, prior = _labels(fragment.header), _labels(previous.header)
                starts_with_header = fragment.multilevel or leading is fragment.header
                leaf_only = (previous.hierarchy and not fragment.multilevel and prior and starts_with_header
                             and _leaf_match(labels, _physical_leaves(previous.hierarchy, len(prior))))
                changed = (starts_with_header and not leaf_only
                           and _header_changed(previous, fragment, shape, labels, prior))
                repeated = bool(prior and labels == prior and starts_with_header and not changed)
                candidate = next((row for _, row in fragment.records()), []) if repeated else leading
                split = (aligned and not changed and not leaf_only and previous.near_bottom
                         and (repeated or not fragment.multilevel)
                         and _split_row(previous.last, candidate))
                if split:
                    self._warn("pdf_split_row", number)
                if len(leading) != previous.width:
                    fragment.changed_header = True
                    self._warn("pdf_table_width", number)
                elif changed:
                    fragment.changed_header = True
                    self._warn("pdf_header_changed", number)
                    if self.repeated_headers is not None and frozenset(labels) == frozenset(prior):
                        # Model rows do not carry the physical header structure.
                        # Withdraw even earlier proof if two structures share one key.
                        key = frozenset(labels)
                        self._ambiguous_echoes.add(key)
                        self.repeated_headers.discard(key)
                elif split and not repeated:
                    # Neither turn a fragment into a header nor stitch two rows.
                    # A later explicit header can independently anchor complete rows.
                    first_header = next((i for i, row in enumerate(rows) if prior and _labels(row) == prior), -1)
                    fragment.header = previous.header if first_header >= 0 else []
                    fragment.header_index = first_header
                elif not prior or not labels or not starts_with_header:
                    self._warn("pdf_table_uncertain", number)
                elif labels == prior:
                    # Avoid splitting the business columns on case or whitespace.
                    # A section title or changed grid can start an independent
                    # table with the same explicit header.
                    fragment.header = previous.header
                    if aligned:
                        fragment.continued = True
                        fragment.header_page = previous.header_page
                        fragment.multilevel = bool(previous.hierarchy)
                elif leaf_only:
                    # Unqualified leaf names can occur in a different table.
                    # Demand a unique full match, geometry, sequence and types.
                    first_data = fragment.header_index + 1
                    if (aligned and all(labels) and len(set(labels)) == len(labels) and first_data < len(rows)
                            and _consecutive(previous.last[0], rows[first_data][0])
                            and _can_continue(previous, fragment, start=first_data)):
                        fragment.header = previous.header
                        fragment.header_page = previous.header_page
                        fragment.multilevel = fragment.continued = True
                        self._warn("pdf_header_inherited", number)
                    else:
                        self._reject_header(fragment, number)
                        continue
                elif sorted(labels) == sorted(prior):
                    # Explicitly reordered labels supersede the old column order.
                    canonical = dict(zip(prior, previous.header))
                    fragment.header = [canonical[label] for label in labels]
                elif aligned and not fragment.multilevel and _can_continue(previous, fragment):
                    if ((previous.dense or self.layout.dense)
                            and not _consecutive(previous.last[0], fragment.header[0])):
                        # A shared position alone is weak evidence in a crowded
                        # bilingual grid. Never promote a candidate record to a header.
                        fragment.header, fragment.header_index = [], -1
                        self._warn("pdf_table_uncertain", number)
                    else:
                        fragment.header, fragment.header_index = previous.header, -1
                        fragment.continued = True
                        fragment.header_page = previous.header_page
                        fragment.multilevel = bool(previous.hierarchy)
                else:
                    self._warn("pdf_table_uncertain", number)
                if fragment.continued:
                    fragment.changed_header = previous.changed_header
                    shape = previous.hierarchy
                if (self.repeated_headers is not None and fragment.continued
                        and (merged or any(_labels(row) == prior for row in rows))):
                    self._record_repeat(prior)
            if fragment.repeated:
                if not fragment.multilevel:
                    self._reject_header(fragment, number)
                    continue
                self._warn("pdf_header_inherited", number)
                self._record_repeat(_labels(fragment.header))
            if shape:
                fragment.leaves = _physical_leaves(shape, len(fragment.header))
            if spans:
                if _inherit_groups(fragment, spans):
                    self._warn("pdf_rowspan_uncertain", number)
                if fragment.inherited:
                    self._warn("pdf_rowspan", number)
            if index == len(tables) - 1:
                header = fragment.header
                labels = fragment.header_labels()
                last = next((fragment.values(i) for i in reversed(range(len(rows)))
                             if i not in fragment.repeated and any(rows[i])), [])
                # Keep the width for warnings even if the header or grid
                # cannot safely be inherited on the next page.
                if not labels or _labels(last) == labels or len(last) != len(header):
                    header = []
                bottom = table.bbox[3] if table is not None else 0
                clear = bool(edges) and not any(c["text"].strip() and c["top"] > bottom
                                                for c in page.chars if id(c) not in self.layout.suppressed)
                self.tail = _Tail(len(leading), header, fragment.header_page, edges, last,
                                   bool(edges) and bottom >= page.height * 0.70, clear, self.layout.dense,
                                   shape, fragment.changed_header)
        return fragments
