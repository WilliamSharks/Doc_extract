"""Read ruled PDF tables in page order, without changing physical row addresses."""
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
import re

from backend.layout import notice
from backend.pdf_layout import PageLayout, body_layout
from backend.pdf_margins import Margins


def _labels(cells):
    return tuple("".join(value.split()).casefold() for value in cells)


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
            for row in reversed(table["rows"]):
                if row["row_index"] > table["header_row"] and _labels(row["cells"]) != labels:
                    pages = index[_trace_key(zip(headers, row["cells"]))]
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
            if any(cells) and _labels(cells) != labels:
                yield index, cells

    def model_lines(self):
        """Expose column context to isolated chunks without inventing a physical row."""
        lines = []
        if self.continued:
            lines.append(f"[续表，列名承自第 {self.header_page} 页：" + "、".join(self.header) + "]")
        labels = self.header_labels()
        for index, cells in enumerate(self.rows):
            if not any(cells):
                continue
            if _labels(cells) == labels and (self.continued or index > self.header_index):
                continue
            lines.append(" | ".join(cells))
        return lines


def _grid(table):
    """Only rectangular, unmerged grids provide reliable physical column boundaries."""
    if table is None:
        return ()
    edges = ()
    for row in table.rows:
        if not row.cells or any(cell is None for cell in row.cells):
            return ()
        current = tuple(cell[0] for cell in row.cells) + (row.cells[-1][2],)
        if edges and edges != current:
            return ()
        edges = current
    return edges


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


def _can_continue(tail, fragment):
    labels = _labels(tail.header)
    if any(re.fullmatch(r"(?:grand\s*)?(?:sub)?total|[合总小]计", s, flags=re.I) for s in tail.last):
        return False
    if not tail.near_bottom and not _consecutive(tail.last[0], fragment.header[0]):
        return False
    for row in fragment.rows:
        if not any(row) or _labels(row) == labels:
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

    def __init__(self, repeated_headers=None, *, pages=()):
        self.tail = None
        self.margins = Margins(pages)
        self.layout = PageLayout()
        self.warnings = {}
        self.repeated_headers = repeated_headers

    def report(self, total):
        for code, group in self.warnings.items():
            notice(code, total=total, **group)

    def _warn(self, code, page_number):
        group = self.warnings.setdefault(code, dict(count=0, pages=[]))
        group["count"] += 1
        if len(group["pages"]) < 60:
            group["pages"].append(page_number)

    def read(self, page, number, failures=None):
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
            edges = _grid(table)
            if index == 0 and previous:
                labels, prior = _labels(fragment.header), _labels(previous.header)
                aligned = _aligned(previous, edges, page, table, self.layout.suppressed)
                repeated = bool(prior and labels == prior and leading is fragment.header)
                candidate = next((row for _, row in fragment.records()), []) if repeated else leading
                split = aligned and previous.near_bottom and _split_row(previous.last, candidate)
                if split:
                    self._warn("pdf_split_row", number)
                if len(leading) != previous.width:
                    self._warn("pdf_table_width", number)
                elif split and not repeated:
                    # Neither turn a fragment into a header nor stitch two rows.
                    # A later explicit header can independently anchor complete rows.
                    first_header = next((i for i, row in enumerate(rows) if prior and _labels(row) == prior), -1)
                    fragment.header = previous.header if first_header >= 0 else []
                    fragment.header_index = first_header
                elif not prior or not labels or leading is not fragment.header:
                    self._warn("pdf_table_uncertain", number)
                elif labels == prior:
                    # Avoid splitting the business columns on case or whitespace.
                    # A section title or changed grid can start an independent
                    # table with the same explicit header.
                    fragment.header = previous.header
                    if aligned:
                        fragment.continued = True
                        fragment.header_page = previous.header_page
                elif sorted(labels) == sorted(prior):
                    # Explicitly reordered labels supersede the old column order.
                    canonical = dict(zip(prior, previous.header))
                    fragment.header = [canonical[label] for label in labels]
                elif aligned and _can_continue(previous, fragment):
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
                else:
                    self._warn("pdf_table_uncertain", number)
                if (self.repeated_headers is not None and fragment.continued
                        and any(_labels(row) == prior for row in rows)):
                    self.repeated_headers.add(frozenset(prior))
            if index == len(tables) - 1:
                header = fragment.header
                labels = fragment.header_labels()
                last = next((row for row in reversed(rows) if any(row)), [])
                # Keep the width for warnings even if the header or grid
                # cannot safely be inherited on the next page.
                if not labels or _labels(last) == labels or len(last) != len(header):
                    header = []
                bottom = table.bbox[3] if table is not None else 0
                clear = bool(edges) and not any(c["text"].strip() and c["top"] > bottom
                                                for c in page.chars if id(c) not in self.layout.suppressed)
                self.tail = _Tail(len(leading), header, fragment.header_page, edges, last,
                                   bool(edges) and bottom >= page.height * 0.70, clear, self.layout.dense)
        return fragments
