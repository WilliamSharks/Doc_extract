"""Task-local PDF page data and exact, occurrence-aware checks against physical rows."""
from collections import defaultdict, deque
from dataclasses import dataclass, field
import re

from backend.pdf_tables import PAGE_FIELDS, header_key
from backend.structured_input import local_columns


_ID = re.compile(r"(?:(?:order|invoice|item|record|line|transaction|customer)?[ _-]?(?:id|code)|"
                 r"(?:订单|单据|商品|交易|项目|客户|记录)?(?:编号|编码|单号)|序号)", re.I)
_NUMBER = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?%?")


def _correct_numeric(physical, base):
    """One disagreeing numeric value needs an unambiguous ID and corroborating fields."""
    labels = [key for key in physical[0] if _ID.fullmatch(key)]
    if len(labels) != 1 or len(physical[0]) < 3:
        return 0
    label = labels[0]
    lookup = {str(row[label]).strip(): row for row in base}
    if ("" in lookup or len(lookup) != len(base) or
            len({str(row[label]).strip() for row in physical}) != len(physical)):
        return 0
    corrections = 0
    for source in physical:
        row = lookup.pop(str(source[label]).strip(), None)
        if row is None:
            continue
        different = [key for key in source if str(row[key]).strip() != str(source[key]).strip()]
        if not different:
            continue
        if len(different) != 1 or sum(bool(str(v).strip()) for v in source.values()) < 3:
            return 0
        field = different[0]
        if not _NUMBER.fullmatch(str(source[field])) or not _NUMBER.fullmatch(str(row[field])):
            return 0
        corrections += 1
    return 0 if lookup else corrections


def _key(row):
    # Keep signs, units, decimal precision, leading zeros and business keys.
    # The same row may be returned with a different column order.
    return frozenset((str(k).strip(), str(v).strip()) for k, v in row.items()
                     if k not in PAGE_FIELDS and v is not None and str(v).strip())


@dataclass
class PdfSnapshot:
    """Only plain text and table fragments survive page.close(). Never share across tasks."""
    grids: list = field(default_factory=list)
    pages: list = field(default_factory=list)
    columns: dict = field(default_factory=dict)
    repeated: set = field(default_factory=set)
    clean: set = field(default_factory=set)

    def remember(self, number, total, raw, tables, content, *, clean):
        self.grids.append((number, total, raw, tables))
        for table in tables:
            if table.header and (len(table.rows) > 1 or table.continued):
                self.columns.update(dict.fromkeys(h for h in table.header if h))
        if content:
            self.pages.append({"page": number, "text": content, "chars": len(content)})
        if clean and tables and content:
            self.clean.add(number)


def _records(table):
    headers = table.header
    if (table.rotated or table.uncertain_header or len(headers) < 2 or not all(headers)
            or len(set(map(header_key, headers))) != len(headers)
            or any(name in PAGE_FIELDS for name in headers)):
        return []
    rows = []
    for _, cells in table.records():
        if len(cells) != len(headers) or sum(bool(value.strip()) for value in cells) < 2:
            return []
        rows.append(dict(zip(headers, cells)))
    return rows


class GridReview:
    """A page can skip model review only with exact coverage of every grid and no prose."""

    def __init__(self, document, base, template, requirement, *, allow_repair):
        self.verified = set()
        self.positions = defaultdict(list)
        self.repaired = None
        self.missing = 0
        self.corrected = 0
        self.conflict = False
        self.can_check_missing = False
        occurrences = defaultdict(deque)
        for row in base:
            occurrences[_key(row)].append(row)
        ordered = []
        schemas = set()
        eligible = True
        candidates = set()
        for page, _, _, tables in document.grids:
            valid = page in document.clean
            missing = 0
            for table in tables:
                records = _records(table)
                if not records:
                    valid = False
                    continue
                schemas.add(frozenset(table.header))
                for row in records:
                    key = _key(row)
                    self.positions[key].append(len(ordered))
                    available = occurrences.get(key)
                    if available:
                        ordered.append(available.popleft())
                    else:
                        ordered.append(row)
                        missing += 1
            if valid:
                candidates.add(page)
                if not missing:
                    self.verified.add(page)
                self.missing += missing
            else:
                eligible = False

        # Only a homogeneous, fully scoped table can supply new records.
        if not eligible or not base or len(schemas) != 1:
            return
        schema = next(iter(schemas))
        if not set(template).issubset(schema) or any(set(row) != schema for row in base):
            return
        # Simple form filling alone does not authorize new PDF records.
        selected = local_columns(requirement, template, list(ordered[0]), allow_template_fill=False)
        if not selected or set(selected) != schema:
            return
        self.can_check_missing = bool(self.missing)
        if not allow_repair:
            return
        if any(occurrences.values()):
            self.corrected = _correct_numeric(ordered, base)
            if not self.corrected:
                self.conflict = True
                return
            self.missing -= self.corrected
        if not self.missing and not self.corrected:
            if ordered != base:
                self.repaired = ordered
            return
        self.repaired = ordered
        self.verified = candidates

    def restore_order(self, rows):
        """Sort only fully located results, preserving additional non-grid records in place."""
        positions = {key: iter(indices) for key, indices in self.positions.items()}
        placed = []
        for index, row in enumerate(rows):
            key = _key(row)
            if key not in positions:
                continue
            rank = next(positions[key], None)
            if rank is not None:
                placed.append((index, rank, row))
        for (index, _, _), (_, _, row) in zip(placed, sorted(placed, key=lambda item: item[1])):
            rows[index] = row
