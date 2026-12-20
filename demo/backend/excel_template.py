"""Read the physical Excel template layout and write records without replacing formulas."""

from collections import defaultdict
from copy import copy
import re
from typing import NamedTuple

from fastapi import HTTPException
from openpyxl.cell.cell import MergedCell
from openpyxl.formula.tokenizer import Tokenizer, TokenizerError
from openpyxl.formula.translate import Translator
from openpyxl.utils import column_index_from_string, range_boundaries

from backend import finance
from backend.template_matching import formula_value, is_blank, match_headers


MAX_ROW = 1_048_576
ROW_LIMIT = "The Excel template exceeds the 1,048,576-row limit. Reduce the number of rows and try again."
CELL_LIMIT = "An Excel cell exceeds the 32,767-character limit. Shorten the value and try again."
MERGE_CONFLICT = "The template has merged cells in the data area. Unmerge them and try again."
FORMULA_CONFLICT = "The template contains a formula that cannot be extended safely. Check the formulas and try again."
NAME_CONFLICT = ("A named range in the Excel template cannot be adjusted safely. "
                 "Use a fixed cell range or add blank data rows before the totals.")
LAYOUT_CONFLICT = "The Excel template cannot be expanded safely. Add blank data rows above the totals or notes and try again."
_FOOTER = re.compile(
    r"^(?:合计|总计|小计|汇总|说明|备注|制表人?|审核人?|签名|附注|注|数据来源|"
    r"(?:grand[- ]*|sub[- ]*)?totals?|summary|notes?|remarks?|source)(?:$|[\s：:（(])",
    re.I,
)
_AGGREGATES = {"SUM", "AVERAGE", "COUNT", "COUNTA", "COUNTBLANK", "MAX", "MIN"}
_PAIRED = {"SUMIF", "AVERAGEIF", "SUMIFS", "AVERAGEIFS", "COUNTIFS", "MAXIFS", "MINIFS", "SUMPRODUCT"}


def _summary_operands(tokens, paired=None):
    """Only direct aggregate arguments, never literals, criteria or arbitrary arithmetic."""
    parts = [token for token in tokens if token.type != "WHITE-SPACE"]
    stack = []
    for i, token in enumerate(parts):
        if token.subtype == "OPEN":
            stack.append((token.value[:-1].upper().removeprefix("_XLFN."), 0, []))
        elif not stack:
            continue
        elif token.subtype == "CLOSE":
            name, last, operands = stack.pop()
            if paired is not None and name in _PAIRED and operands:
                # Each criteria range must grow with the sum range. Count
                # non-literal arguments too, so an opaque range fails closed.
                expected = last + 1 if name == "SUMPRODUCT" else last // 2 + 1
                paired.append((operands, expected))
        elif token.subtype == "ARG":
            name, arg, operands = stack[-1]
            stack[-1] = (name, arg + 1, operands)
        elif (token.subtype == "RANGE" and parts[i - 1].subtype in {"OPEN", "ARG"}
              and i + 1 < len(parts) and parts[i + 1].subtype in {"CLOSE", "ARG"}):
            name, arg, operands = stack[-1]
            if (name in _AGGREGATES or name == "SUMPRODUCT"
                    or (name == "SUBTOTAL" and arg > 0) or (name == "AGGREGATE" and arg == 2)
                    or (name in {"SUMIF", "AVERAGEIF", "COUNTIF"} and arg in {0, 2})
                    or (name == "COUNTIFS" and arg % 2 == 0)
                    or (name in {"SUMIFS", "AVERAGEIFS", "MAXIFS", "MINIFS"} and (arg == 0 or arg % 2))):
                operands.append(token)
                yield token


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
    names = None
    for span in ws.merged_cells.ranges:
        if span.min_row > first and span.min_col != span.max_col and not is_blank(span.start_cell.value):
            boundary = min(boundary, span.min_row)
    for (row, _), cell in ws._cells.items():
        if row < first or row >= boundary or not isinstance(cell.value, str):
            continue
        if _FOOTER.match(cell.value.strip()):
            boundary = row
            continue
        if cell.data_type != "f" or row == first or "(" not in cell.value:
            continue
        try:
            tokens = Tokenizer(cell.value).items
        except (TokenizerError, IndexError):
            continue
        for token in _summary_operands(tokens):
            parts = _RANGE.fullmatch(token.value)
            if not parts:
                continue
            owner = _range_sheet(parts[1]) if parts[1] else ws.title.casefold()
            last = _A1.fullmatch(parts[4] or parts[2])
            if last and _A1.fullmatch(parts[2]) and owner == ws.title.casefold() and int(last[2]) == row - 1:
                boundary = row
            elif not parts[4] and not last:
                if names is None:
                    names = _name_targets(ws.parent)
                named = _resolve_name(names, owner, parts[2])
                if named and named.sheet == ws.title.casefold() and named.end_row == row - 1:
                    boundary = row
    return boundary


_SHEET_PREFIX = r"((?:'(?:[^']|'')+'|[^'!:\s]+)!)?"
_RANGE = re.compile(_SHEET_PREFIX + r"([^!:]+)(?::" + _SHEET_PREFIX + r"([^!:]+))?")
_A1 = re.compile(r"(\$?[A-Z]{1,3}\$?)([1-9]\d{0,6})", re.I | re.ASCII)
_COLUMN = re.compile(r"\$?[A-Z]{1,3}", re.I)


def _range_sheet(prefix):
    name = prefix[:-1]
    if name.startswith("'"):
        name = name[1:-1].replace("''", "'")
    return name.casefold()


def _definitions(workbook):
    for name in workbook.defined_names.values():
        yield "", name
    for ws in workbook.worksheets:
        for name in ws.defined_names.values():
            yield ws.title.casefold(), name


class _NameTarget(NamedTuple):
    sheet: str
    start_row: int | None
    end_row: int | None
    single_cell: bool


def _name_targets(workbook):
    """Index direct destinations by scope, keeping constants and shadowing names distinct."""
    targets = {}
    for scope, name in _definitions(workbook):
        parts = _RANGE.fullmatch((name.attr_text or "").removeprefix("="))
        target = ""
        start_row = end_row = None
        if parts and (_A1.fullmatch(parts[2]) or (parts[4] and _COLUMN.fullmatch(parts[2]))):
            target = _range_sheet(parts[1]) if parts[1] else scope
            if last := _A1.fullmatch(parts[4] or parts[2]):
                start_row = int(_A1.fullmatch(parts[2])[2])
                end_row = int(last[2])
        single_cell = end_row is not None and not parts[4]
        targets[scope, name.name.casefold()] = _NameTarget(target, start_row, end_row, single_cell)
    return targets


def _resolve_name(targets, scope, label):
    # Excel names are case-insensitive and a worksheet-local definition wins.
    key = label.casefold()
    return targets.get((scope, key), targets.get(("", key)))


def _validate_named_area(start, end):
    # Relative names depend on the active cell, so only rewrite fixed A1 areas.
    end = end or start
    columns = [column_index_from_string(cell[1].strip("$")) for cell in (start, end)]
    if (start[1].count("$") != 2 or end[1].count("$") != 2
            or not columns[0] <= columns[1] <= 16_384 or int(end[2]) < int(start[2])):
        raise HTTPException(400, NAME_CONFLICT)


def sheet_uses_formulas(ws):
    """Measures must be numeric when another tab totals this sheet's data."""
    if any(cell.data_type == "f" for cell in ws._cells.values()):
        return True
    title = ws.title.casefold()
    escaped_title = title.replace("'", "''")
    names = _name_targets(ws.parent)
    for other in ws.parent.worksheets:
        if other is ws:
            continue
        for cell in other._cells.values():
            if cell.data_type != "f" or not isinstance(cell.value, str):
                continue
            if not names and ("!" not in cell.value or escaped_title not in cell.value.casefold()):
                continue
            try:
                tokens = Tokenizer(cell.value).items
            except (TokenizerError, IndexError):
                # An unrecognized formula is not evidence for converting text to numbers.
                continue
            for token in tokens:
                parts = token.subtype == "RANGE" and _RANGE.fullmatch(token.value)
                if not parts:
                    continue
                owner = _range_sheet(parts[1]) if parts[1] else other.title.casefold()
                named = _resolve_name(names, owner, parts[2]) if not parts[4] else None
                if (named.sheet if named else owner) == title:
                    return True
    return False


def check_array_writes(ws, first, last, columns, *, extend=False):
    """An array's non-anchor cells may look blank to openpyxl. Never fill its spill range."""
    for cell in ws._cells.values():
        if cell.data_type != "f" or isinstance(cell.value, str):
            continue
        try:
            left, top, right, bottom = range_boundaries(cell.value.ref)
            if extend and top == first and bottom < last:
                raise HTTPException(400, FORMULA_CONFLICT)
            if top <= last and first <= bottom and any(left <= col <= right for col in columns):
                raise HTTPException(400, FORMULA_CONFLICT)
        except (AttributeError, TypeError, ValueError) as exc:
            raise HTTPException(400, FORMULA_CONFLICT) from exc


def _shift_formula(formula, sheet, first, boundary, count, *, origin, names, row=0, definition=False,
                   append_names=None):
    """Shift only A1 references to the sheet being extended, wherever they occur."""
    append_only = append_names is not None
    target = sheet.title.casefold()
    local = origin == target
    conflict = NAME_CONFLICT if definition else FORMULA_CONFLICT
    if not isinstance(formula, str):
        raise HTTPException(400, conflict)
    if not local and not definition and "!" not in formula and not names and "INDIRECT(" not in formula.upper():
        return formula
    try:
        tokens = Tokenizer(formula).items
    except Exception as exc:
        raise HTTPException(400, conflict) from exc
    changed = False
    in_data_row = local and first <= row < boundary
    paired, growth = [], {}
    summary = set(_summary_operands(tokens, paired)) if not definition and not in_data_row else set()
    last_row = boundary + count - 1
    uses_offset = any(token.type == "FUNC" and token.value.upper() == "OFFSET(" for token in tokens)
    for token in tokens:
        # Appending beyond the last template row moves no cells. Only a
        # direct aggregate over the original detail block can grow safely.
        if append_only and token not in summary:
            continue
        if token.type == "FUNC" and token.value.upper() == "INDIRECT(":
            raise HTTPException(400, conflict)
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        # Both ends may repeat the sheet name. Quoted titles can contain ! and ''.
        parts = _RANGE.fullmatch(token.value)
        if not parts:
            raise HTTPException(400, conflict)
        prefix, address, last_prefix, last_address = parts.groups()
        owner = _range_sheet(prefix) if prefix else origin
        # A 3-D range spans multiple sheets. Moving just one would change its meaning.
        if ":" in owner and "[" not in owner:
            raise HTTPException(400, conflict)
        if last_prefix and _range_sheet(last_prefix) != owner:
            raise HTTPException(400, conflict)
        named = _resolve_name(names, owner, address) if not last_address else None
        if named is not None:
            # A formula referencing a name needs no edit. Its definition is handled separately.
            if uses_offset and named.sheet in ("", target):
                raise HTTPException(400, conflict)
            # Turning a scalar name into a range could break other formulas using it.
            extends = (named.start_row == first and named.end_row is not None and boundary - 1 <= named.end_row < last_row
                       if append_only else named.end_row == boundary - 1)
            if named.sheet == target and extends and token in summary:
                if named.single_cell:
                    raise HTTPException(400, NAME_CONFLICT)
                growth[token] = last_row - named.end_row
                if append_only:
                    label = address.casefold()
                    append_names[(owner if (owner, label) in names else "", label)] = named.end_row + 1
            continue
        if not owner and _A1.fullmatch(address):
            # A workbook-level name without a sheet cannot be assigned to a tab safely.
            raise HTTPException(400, conflict)
        if owner != target:
            continue
        if uses_offset:
            raise HTTPException(400, conflict)
        if last_address and _COLUMN.fullmatch(address) and _COLUMN.fullmatch(last_address):
            continue
        match = _A1.fullmatch(address)
        last_match = _A1.fullmatch(last_address) if last_address else None
        if not match or (last_address and not last_match):
            raise HTTPException(400, conflict)
        if definition:
            if len(tokens) != 1:
                raise HTTPException(400, conflict)
            _validate_named_area(match, last_match)
        col, start = match.groups()
        start = int(start)
        if append_only and (start != first or not boundary - 1 <= int((last_match or match)[2]) < last_row):
            continue
        if start >= boundary:
            start += count
        reference = f"{prefix or ''}{col}{start}"
        end = None
        if last_match:
            end = int(last_match[2])
            # Extend a range anchored to the data area, never a per-row calculation.
            if append_only:
                growth[token] = last_row - end
                end = last_row
            elif end >= boundary or (not in_data_row and end == boundary - 1 and start >= first):
                if int(match[2]) < boundary:
                    growth[token] = count
                end += count
            reference += f":{last_prefix or ''}{last_match[1]}{end}"
        elif start == boundary - 1 and token in summary:
            growth[token] = count
            reference += f":{col}{start + count}"
        if start > MAX_ROW or (end and end > MAX_ROW):
            raise HTTPException(400, ROW_LIMIT)
        if token.value != reference:
            changed = True
            token.value = reference
    for operands, expected in paired:
        if any(token in growth for token in operands):
            if len(operands) != expected or len({growth.get(token, 0) for token in operands}) != 1:
                raise HTTPException(400, conflict)
    return "=" + "".join(token.value for token in tokens) if changed else formula


def _plan_names(ws, first, boundary, count, names, selected=None):
    definitions = []
    for scope, name in _definitions(ws.parent):
        start, extra = boundary, count
        if selected is not None:
            start = selected.get((scope, name.name.casefold()))
            if start is None:
                continue
            extra = boundary + count - start
        text = name.attr_text or ""
        formula = "=" + text.removeprefix("=")
        shifted = _shift_formula(formula, ws, first, start, extra, origin=scope, names=names, definition=True)
        if shifted != formula:
            definitions.append((name, shifted if text.startswith("=") else shifted[1:]))
    return definitions


def _extend_totals_without_footer(ws, first, last):
    """An unlabelled data tab can have totals on another sheet or above its own headers."""
    # A distant style-only cell inflates max_row. Include real template
    # content and allow a summary to have reserved a few extra blank rows.
    populated = (cell.row for cell in ws._cells.values() if not is_blank(cell.value))
    boundary = max(first, max(populated, default=first)) + 1
    if last < boundary:
        return
    names = _name_targets(ws.parent)
    append_names = {}
    count = last - boundary + 1
    plans = []
    for sheet in ws.parent.worksheets:
        for cell in sheet._cells.values():
            if (cell.data_type != "f" or (sheet is ws and cell.row >= first)
                    or not isinstance(cell.value, str) or "(" not in cell.value):
                continue
            formula = _shift_formula(cell.value, ws, first, boundary, count, origin=sheet.title.casefold(),
                                     names=names, row=cell.row, append_names=append_names)
            if formula != cell.value:
                plans.append((cell, formula))
    for name, text in _plan_names(ws, first, boundary, count, names, selected=append_names):
        name.attr_text = text
    for cell, formula in plans:
        cell.value = formula


def _move_footer(ws, first, boundary, count):
    """openpyxl's insert_rows does not update dependencies, merges or row heights."""
    if max(ws.max_row, max(ws.row_dimensions, default=0)) + count > MAX_ROW:
        raise HTTPException(400, ROW_LIMIT)
    if (ws.tables or ws._charts or ws._images or ws.data_validations.count or ws.conditional_formatting
            or any(span.min_row < boundary <= span.max_row for span in ws.merged_cells.ranges)):
        raise HTTPException(400, LAYOUT_CONFLICT)
    # Plan names and cell formulas against the same original coordinates before any mutation.
    names = _name_targets(ws.parent)
    definitions = _plan_names(ws, first, boundary, count, names)
    # openpyxl keeps the built-in print area outside defined_names. It commonly
    # starts above the data, so include headers when extending the printed rows.
    print_area = ws.print_area
    if print_area:
        print_area = _shift_formula("=" + print_area, ws, 1, boundary, count,
                                    origin=ws.title.casefold(), names={})[1:]
    formulas = []
    for sheet in ws.parent.worksheets:
        for cell in sheet._cells.values():
            if cell.data_type == "f":
                formula = _shift_formula(cell.value, ws, first, boundary, count,
                                         origin=sheet.title.casefold(), names=names, row=cell.row)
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
    for name, text in definitions:
        name.attr_text = text
    if print_area and print_area != ws.print_area:
        ws.print_area = print_area


def _extend_row(ws, first, row, prototype):
    if row == first:
        return
    if first in ws.row_dimensions and row not in ws.row_dimensions:
        dimension = copy(ws.row_dimensions[first])
        dimension.index = row
        ws.row_dimensions[row] = dimension
    for source in prototype:
        target = ws.cell(row, source.column)
        if isinstance(target, MergedCell) or target.value is not None:
            continue
        if source.has_style and not target.has_style:
            target._style = copy(source._style)
        if source.data_type == "f" and isinstance(source.value, str):
            try:
                target.value = Translator(source.value, origin=source.coordinate).translate_formula(target.coordinate)
            except Exception as exc:
                raise HTTPException(400, FORMULA_CONFLICT) from exc


def fill_rows(ws, rows, headers, header_row, column_indices=None, *, currencies=None):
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
    uses_formulas = bool(plans) and sheet_uses_formulas(ws)
    if uses_formulas:
        writes = {columns[label] for _, _, mapping in plans for label in mapping}
        writes.update(c.column for c in prototype if c.data_type == "f" and isinstance(c.value, str))
        check_array_writes(ws, first, last, writes, extend=True)
    if last >= boundary:
        _move_footer(ws, first, boundary, last - boundary + 1)
    elif uses_formulas and boundary > MAX_ROW:
        _extend_totals_without_footer(ws, first, last)
    for index, target_row, mapping in plans:
        _extend_row(ws, first, target_row, prototype)
        currency = (currencies[index] if currencies is not None else
                    finance.row_currency(rows[index], finance.currency_columns(rows[index])))
        occupied = {label for label, col in columns.items()
                    if (cell := ws._cells.get((target_row, col))) and not is_blank(cell.value)}
        for label, key in mapping.items():
            cell = ws.cell(target_row, columns[label])
            value = rows[index][key]
            # Existing rows may have different currency or percent formats.
            # Resolve after copying only the missing styles, at the real destination.
            if uses_formulas:
                value = formula_value(label, value, cell.number_format, currency=currency)
            write_value(cell, value)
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
