"""Task-local PDF page data and exact, occurrence-aware checks against physical rows."""
from collections import defaultdict, deque
from dataclasses import dataclass, field

from backend.pdf_tables import PAGE_FIELDS, header_key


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

        # A missing occurrence is not interchangeable with a conflicting
        # model value. Rebuild only if every candidate has a physical match.
        if (not eligible or not allow_repair or not base or not self.missing
                or len(schemas) != 1 or any(occurrences.values())):
            return
        schema = next(iter(schemas))
        if not set(template).issubset(schema) or any(set(row) != schema for row in base):
            return
        from backend.structured_input import can_extract_locally
        if not can_extract_locally(requirement, template, list(ordered[0])):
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
