"""Read the physical Excel template layout and write records without replacing formulas."""

from collections import defaultdict
from copy import copy
import re

from fastapi import HTTPException
from openpyxl.cell.cell import MergedCell
from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.formula.translate import Translator

from backend.template_matching import is_blank, match_headers


MAX_ROW = 1_048_576
ROW_LIMIT = "The Excel template exceeds the 1,048,576-row limit. Reduce the number of rows and try again."
CELL_LIMIT = "An Excel cell exceeds the 32,767-character limit. Shorten the value and try again."
MERGE_CONFLICT = "The template has merged cells in the data area. Unmerge them and try again."
FORMULA_CONFLICT = "The template contains a formula that cannot be extended safely. Check the formulas and try again."
LAYOUT_CONFLICT = "The Excel template cannot be expanded safely. Add blank data rows above the totals or notes and try again."
_FOOTER = re.compile(
    r"^(?:合计|总计|小计|说明|备注|制表人?|审核人?|签名|附注|注|数据来源|(?:grand\s*)?total|sub[- ]?total|notes?|remarks?|source)(?:$|[\s：:])",
    re.I,
)
_SUMMARY = re.compile(
    r"^=(?:SUM|AVERAGE|COUNT|COUNTA|MAX|MIN)\(\s*(?:\$?[A-Z]{1,3}\$?\d+:)?\$?[A-Z]{1,3}\$?(\d+)\s*\)$", re.I
)


def _validate_value(value):
    if isinstance(value, str) and len(value) > 32767:
        raise HTTPException(400, CELL_LIMIT)
    if isinstance(value, str) and re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value):
        raise HTTPException(400, "A value contains characters Excel cannot store. Remove invalid control characters and try again.")


def write_value(cell, value):
    """Treat text from a document as literal input, even when it looks like a formula or error."""
    _validate_value(value)
    cell.value = value
    if isinstance(value, str) and cell.data_type in {"f", "e"}:
        cell.data_type = "s"


def _header_candidates(ws):
    # Avoid allocating a rectangular grid when a distant cell only has a style.
    rows = defaultdict(dict)
    textual = set()
    formulas = set()
    for (row, col), cell in ws._cells.items():
        if row > 30 or is_blank(cell.value):
            continue
        if cell.data_type == "f":
            formulas.add(row)
            continue
        text = str(cell.value).strip()
        if not re.search(r"[{｛][^{}｛｝]+[}｝]", text):
            rows[row][col] = text
            if isinstance(cell.value, str):
                textual.add(row)

    groups = defaultdict(list)
    vertical = {}
    for span in ws.merged_cells.ranges:
        if span.max_row > 30 or span.min_col not in rows.get(span.min_row, {}):
            continue
        if span.min_col == span.max_col:
            rows[span.max_row].setdefault(span.min_col, rows[span.min_row][span.min_col])
            vertical[span.min_row, span.min_col] = span.max_row
        else:
            groups[span.max_row].append(span)

    parents_used = set()
    candidates = []
    for row in sorted(rows):
        labels = rows[row].copy()
        if row not in textual or (len(labels) == 1 and row in groups):
            continue
        if row in formulas and _FOOTER.match(labels[min(labels)]):
            continue
        depth = 0
        for above in range(row - 1, 0, -1):
            parents = rows.get(above, {})
            joined = False
            for span in groups.get(above, ()):
                parent = rows[span.min_row][span.min_col]
                children = [col for col in labels if span.min_col <= col <= span.max_col]
                # A single merged caption across every column is a title.
                if len(children) < 2 or (len(children) == len(labels) and len(parents) == 1):
                    continue
                for col in children:
                    labels[col] = f"{parent} / {labels[col]}"
                joined = True
            if not joined:
                break
            parents_used.add(above)
            depth += 1
            for col, label in parents.items():
                labels.setdefault(col, label)
        # A row where every label spans two or more rows has no separate child labels.
        bottom = min(vertical.get((row, col), row) for col in labels)
        candidates.append((bottom, labels, depth))
    for row, labels, depth in candidates:
        if row not in parents_used:
            yield row, labels, depth


def template_headers(ws, sources=None):
    """Preserve physical column numbers even with spacer cells and grouped labels."""
    from backend.embedded.excel_backend import excel__unique_source_headers

    best = {"row_index": None, "headers": [], "column_indices": []}
    best_score = None
    for row, labels, depth in _header_candidates(ws):
        indices = sorted(labels)
        headers = excel__unique_source_headers([labels[col] for col in indices])
        hits = len(match_headers(headers, sources)) if sources else 0
        score = (hits, len(headers), depth)
        if best_score is None or score > best_score:
            best_score = score
            best = {"row_index": row, "headers": headers, "column_indices": indices}
    return best


def _find_footer(ws, first):
    """Recognize total and notes rows, not the per-record formulas above them."""
    boundary = MAX_ROW + 1
    for span in ws.merged_cells.ranges:
        if span.min_row > first and span.min_col != span.max_col and not is_blank(span.start_cell.value):
            boundary = min(boundary, span.min_row)
    for (row, _), cell in ws._cells.items():
        if row < first or row >= boundary or not isinstance(cell.value, str):
            continue
        summary = _SUMMARY.match(cell.value) if cell.data_type == "f" else None
        if _FOOTER.match(cell.value.strip()) or (summary and int(summary[1]) == row - 1):
            boundary = row
    return boundary


_A1 = re.compile(r"(\$?[A-Z]{1,3}\$?)([1-9]\d*)(?::(\$?[A-Z]{1,3}\$?)([1-9]\d*))?", re.I)


def _shift_formula(cell, sheet, first, boundary, count):
    """Adjust only real A1 references. Quoted strings and other sheets are not data ranges."""
    try:
        tokens = Tokenizer(cell.value).items
    except Exception as exc:
        raise HTTPException(400, FORMULA_CONFLICT) from exc
    changed = False
    for token in tokens:
        if token.type == "FUNC" and token.value.upper() in {"INDIRECT(", "OFFSET("}:
            raise HTTPException(400, FORMULA_CONFLICT)
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        name, separator, address = token.value.rpartition("!")
        owner = name.strip("'").replace("''", "'") if separator else cell.parent.title
        if owner.casefold() != sheet.title.casefold():
            continue
        match = _A1.fullmatch(address)
        if not match:
            raise HTTPException(400, FORMULA_CONFLICT)
        col, start, last_col, end = match.groups()
        start = int(start)
        if start >= boundary:
            start += count
        reference = f"{name}{separator}{col}{start}"
        if end:
            end = int(end)
            # Extend a range anchored to the data area, never a per-row calculation.
            in_data_row = cell.parent is sheet and first <= cell.row < boundary
            if end >= boundary or (not in_data_row and end == boundary - 1 and start >= first):
                end += count
            reference += f":{last_col}{end}"
        elif (cell.parent is sheet and cell.row == boundary and start == boundary - 1
              and _SUMMARY.match(cell.value)):
            reference += f":{col}{start + count}"
        if start > MAX_ROW or (end and end > MAX_ROW):
            raise HTTPException(400, ROW_LIMIT)
        if token.value != reference:
            changed = True
            token.value = reference
    return "=" + "".join(token.value for token in tokens) if changed else cell.value


def _move_footer(ws, first, boundary, count):
    """openpyxl's insert_rows does not update dependencies, merges or row heights."""
    if max(ws.max_row, max(ws.row_dimensions, default=0)) + count > MAX_ROW:
        raise HTTPException(400, ROW_LIMIT)
    if (ws.tables or ws._charts or ws._images or ws.data_validations.count or ws.conditional_formatting
            or any(span.min_row < boundary <= span.max_row for span in ws.merged_cells.ranges)):
        raise HTTPException(400, LAYOUT_CONFLICT)
    formulas = []
    for sheet in ws.parent.worksheets:
        for cell in sheet._cells.values():
            if cell.data_type == "f":
                formula = _shift_formula(cell, ws, first, boundary, count)
                if formula != cell.value:
                    formulas.append((cell, formula))
    # Move only materialized cells. insert_rows can expand a sparse worksheet to a huge matrix.
    for row, col in sorted((key for key in ws._cells if key[0] >= boundary), reverse=True):
        ws._move_cell(row, col, count, 0)
    for row in sorted((r for r in ws.row_dimensions if r >= boundary), reverse=True):
        dimension = ws.row_dimensions.pop(row)
        dimension.index = row + count
        ws.row_dimensions[row + count] = dimension
    for span in sorted(ws.merged_cells.ranges, key=lambda region: region.min_row, reverse=True):
        if span.min_row >= boundary:
            ws.merged_cells.remove(span)
            span.shift(row_shift=count)
            ws.merged_cells.add(span)
    for cell, formula in formulas:
        cell.value = formula


def _extend_row(ws, first, row, prototype):
    if row == first:
        return
    if first in ws.row_dimensions and row not in ws.row_dimensions:
        dimension = copy(ws.row_dimensions[first])
        dimension.index = row
        ws.row_dimensions[row] = dimension
    for source in prototype:
        target = ws.cell(row, source.column)
        if isinstance(target, MergedCell):
            continue
        if source.has_style and not target.has_style:
            target._style = copy(source._style)
        if source.data_type == "f" and target.value is None:
            try:
                target.value = Translator(source.value, origin=source.coordinate).translate_formula(target.coordinate)
            except Exception as exc:
                raise HTTPException(400, FORMULA_CONFLICT) from exc


def fill_rows(ws, rows, headers, header_row, column_indices=None):
    """Plan all writes before touching the sheet so rejected records do not leave holes."""
    rows = rows or []
    result = {"header_hits": 0, "row_matches": [], "template_header_map": {},
              "written_rows": 0, "written_indices": [], "skipped_rows": len(rows),
              "incomplete_rows": 0, "missing_fields": [], "protected_cells": 0}
    if not headers or not header_row:
        return result
    if column_indices is None:
        layout = template_headers(ws)
        by_label = dict(zip(layout["headers"], layout["column_indices"]))
        column_indices = [by_label.get(header) for header in headers]
    columns = {header: col for header, col in zip(headers, column_indices) if col}
    first = header_row + 1
    boundary = _find_footer(ws, first)
    prototype = [cell for (row, _), cell in ws._cells.items()
                 if row == first and first < boundary and (cell.has_style or cell.data_type == "f")]
    protected = {key for key, col in columns.items() if first < boundary
                 and (cell := ws._cells.get((first, col))) and not is_blank(cell.value)}
    formulas = {key for key in protected if ws.cell(first, columns[key]).data_type == "f"}
    writable = [key for key in columns if key not in protected]
    plans = []
    mappings = {}
    for index, source in enumerate(rows):
        if not isinstance(source, dict):
            continue
        keys = tuple(source)
        if keys not in mappings:
            mappings[keys] = match_headers(headers, keys)
        target_row = first + len(plans)
        mapping = {}
        for label, key in mappings[keys].items():
            if label not in columns or is_blank(source[key]):
                continue
            target = ws._cells.get((target_row, columns[label])) if target_row < boundary else None
            if label in formulas or (target is not None and not is_blank(target.value)):
                result["protected_cells"] += 1
                continue
            if isinstance(target, MergedCell):
                raise HTTPException(400, MERGE_CONFLICT)
            if target_row > MAX_ROW:
                raise HTTPException(400, ROW_LIMIT)
            _validate_value(source[key])
            mapping[label] = key
        if mapping:
            plans.append((index, target_row, mapping))

    last = header_row + len(plans)
    if last >= boundary:
        _move_footer(ws, first, boundary, last - boundary + 1)
    for index, target_row, mapping in plans:
        _extend_row(ws, first, target_row, prototype)
        occupied = {label for label, col in columns.items()
                    if (cell := ws._cells.get((target_row, col))) and not is_blank(cell.value)}
        for label, key in mapping.items():
            write_value(ws.cell(target_row, columns[label]), rows[index][key])
        if len(result["row_matches"]) < 50:
            result["row_matches"].append({"target_row": target_row, "mapping": mapping, "hits": len(mapping)})
        result["header_hits"] += len(mapping)
        result["template_header_map"].update(mapping)
        result["written_indices"].append(index)
        result["incomplete_rows"] += int(any(label not in mapping and label not in occupied for label in writable))
    result["written_rows"] = len(plans)
    result["skipped_rows"] -= len(plans)
    result["missing_fields"] = [h for h in writable if h not in result["template_header_map"]]
    return result
