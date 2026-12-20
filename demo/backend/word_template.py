"""Conservative Word template filling. Never infer a column from its position."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
from tempfile import mkstemp
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.table import _Cell, _Row
from docx.text.paragraph import Paragraph
from fastapi import HTTPException

from backend.template_matching import detail_rows, is_blank, match_headers


MAX_ROWS = 10_000
MAX_CELLS = 200_000
MAX_BYTES = 64 * 1024 * 1024
INVALID_DATA = "The saved result is missing or damaged. Retry extraction for this file."
UNREADABLE = "The Word template is damaged or cannot be read. Save a new .docx copy and try again."
LIMIT = "The Word template or the results exceed the filling limit. Use a smaller document or fewer rows."
NO_MATCH = "No matching fields or writable rows were found in the Word template."
SAVE_ERROR = "The filled Word document could not be saved. Check disk space and try again."
MERGE_CONFLICT = "The template has merged cells in the data area. Unmerge them and try again."
FORMULA_CONFLICT = "The template contains a formula that cannot be extended safely. Check the formulas and try again."
REPEAT_CONFLICT = ("This Word form cannot be repeated safely. Use a single-section form with body "
                   "placeholders or a detail table.")
SECTION_CONFLICT = "This Word template has multiple sections. Use a single-section template and try again."
HEADER_CONFLICT = ("The Word header or footer contains dynamic content. Move record fields into "
                   "the body or use a static header and footer.")
LAYOUT_CONFLICT = "The Word template layout is ambiguous. Use one detail table or a separate form with body placeholders."
ROW_REPEAT_CONFLICT = ("A Word detail row cannot be repeated safely. Add blank rows or remove embedded "
                       "objects and bookmarks from the row.")
_UNSAFE_COPY = (".//w:drawing|.//w:object|.//w:pict|.//w:bookmarkStart|.//w:bookmarkEnd|.//w:sdt"
                "|.//w:commentReference|.//w:commentRangeStart|.//w:commentRangeEnd"
                "|.//w:footnoteReference|.//w:endnoteReference|.//w:ins|.//w:del")
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_TOKEN = re.compile(r"\$?(?:(\{\{)|\{)([^{}\r\n]+)(?(1)\}\}|\})")
_BRACES = str.maketrans("｛｝", "{}")
_TOTAL = re.compile(
    r"^(?:合计|小计|总计|汇总|备注|说明|附注|注|制表人?|审核人?|签名|数据来源|"
    r"(?:grand\s*)?total|sub[- ]?total|notes?|remarks?|source)(?:$|[\s：:])", re.I
)
_CELL_REFERENCE = re.compile(r"\b[A-Z]{1,3}\$?[1-9]\d*\b", re.I)


def read_data(raw, full_rows, apply_filters, *, allow_empty=False):
    """Reject invalid saved payloads before opening or writing a template."""
    try:
        data = raw if isinstance(raw, dict) else json.loads(raw)
        if not isinstance(data, dict) or data.get("mode", "fields") not in ("rows", "fields"):
            raise ValueError
        rows_mode = data.get("mode") == "rows"
        if rows_mode:
            rows = detail_rows(data.get("rows", []))
            if rows is None:
                raise ValueError
            if not rows and data.get("preview_rows"):
                if not isinstance(data["preview_rows"], list):
                    raise ValueError
                full_rows(data)  # Keep the standard preview-only 409 response.
        else:
            fields = data.get("fields")
            if not isinstance(fields, dict):
                raise ValueError
            rows = [{k: v["value"] if isinstance(v, dict) else v for k, v in fields.items()}]
        if len(rows) > MAX_ROWS or sum(len(row) for row in rows) > MAX_CELLS:
            raise HTTPException(413, LIMIT)
        # Batch payloads are already decoded. Do not change the task's values
        # when unwrapping nested fields for a preview or an export retry.
        if isinstance(raw, dict) and rows_mode:
            rows = [dict(row) for row in rows]
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError
            for name, value in row.items():
                if isinstance(value, dict):
                    value = row[name] = value["value"]
                if (not name.strip() or _INVALID_XML.search(name) or isinstance(value, (dict, list))
                        or isinstance(value, str) and _INVALID_XML.search(value)
                        or isinstance(value, float) and not math.isfinite(value)):
                    raise ValueError
        count = len(rows)
        if rows_mode:
            rows, _ = apply_filters(rows, data.get("user_requirement", ""))
        if not allow_empty and not any(not is_blank(value) for row in rows for value in row.values()):
            raise HTTPException(404, "No data available for export.")
        return rows_mode, rows, count
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        raise HTTPException(409, INVALID_DATA) from None


def batch_rows(records, full_rows, apply_filters):
    """Keep the owner of every filtered row, including blanks and unmatched records."""
    rows, owners = [], []
    count = cells = omitted = 0
    for index, data in enumerate(records):
        _, group, total = read_data(data, full_rows, apply_filters, allow_empty=True)
        count += total
        cells += sum(len(row) for row in group)
        if count > MAX_ROWS or cells > MAX_CELLS:
            raise HTTPException(413, LIMIT)
        skipped = data.get("template_skipped_rows")
        if isinstance(skipped, int) and skipped > 0:
            omitted += skipped
        rows.extend(group)
        owners.extend([index] * len(group))
    if not any(not is_blank(v) for row in rows for v in row.values()):
        raise HTTPException(404, "No data available for export.")
    return rows, owners, count + omitted


def load_template(source):
    try:
        with ZipFile(source) as archive:
            if sum(part.file_size for part in archive.infolist()) > MAX_BYTES:
                raise HTTPException(413, LIMIT)
        doc = Document(source)
        if len(doc.tables) > 512 or sum(1 for _ in doc.element.iter(qn("w:tc"))) > MAX_CELLS:
            raise HTTPException(413, LIMIT)
        body = doc.element.body
        if body.xpath(".//w:pPr/w:sectPr") or len(body.xpath("./w:sectPr")) > 1:
            raise HTTPException(400, SECTION_CONFLICT)
        return doc
    except HTTPException:
        raise
    except Exception:
        # ZIP members, relationships and XML can each fail in different readers.
        raise HTTPException(422, UNREADABLE) from None


def save_template(doc, output_path):
    target = Path(output_path)
    try:
        fd, temp = mkstemp(dir=target.parent, prefix=".word-")
        try:
            with os.fdopen(fd, "wb") as stream:
                doc.save(stream)
            os.replace(temp, target)
        finally:
            Path(temp).unlink(missing_ok=True)
    except Exception:
        raise HTTPException(500, SAVE_ERROR) from None


@dataclass
class FillStats:
    rows: int = 0
    hits: int = 0
    protected: int = 0
    blocked_values: int = 0
    incomplete: int = 0
    misses: int = 0
    expected: dict = field(default_factory=dict)
    filled: set = field(default_factory=set)
    overrides: dict = field(default_factory=dict)
    bytes_written: int = 0
    _schema: tuple = field(default=(), init=False, repr=False)
    _token_keys: dict = field(default_factory=dict, init=False, repr=False)

    def token_key(self, name, record):
        # Repeated rows share field names, never values. A new schema can turn
        # a unique alias into an ambiguous one, so drop all previous decisions.
        schema = tuple(record)
        if schema != self._schema:
            self._schema = schema
            self._token_keys.clear()
        if name not in self._token_keys:
            self._token_keys[name] = match_headers([name], schema).get(name)
        return self._token_keys[name]

    def reserve(self, size):
        self.bytes_written += size
        if self.bytes_written > MAX_BYTES:
            raise HTTPException(413, LIMIT)

    def value(self, name, record, key):
        self.expected[name] = None
        value = record.get(key)
        if is_blank(value):
            self.misses += 1
            return None
        self.hits += 1
        self.filled.add(name)
        # Word stores manual breaks as individual XML nodes. A Windows CRLF
        # is one logical break, including when the value contains blank lines.
        text = str(value).replace("\r\n", "\n").replace("\r", "\n")
        self.reserve(len(text.encode("utf-8")) + 20 * (text.count("\n") + text.count("\t")))
        return text

    def summary(self, count):
        return {"written_rows": self.rows, "skipped_rows": count - self.rows,
                "incomplete_rows": self.incomplete, "protected_cells": self.protected,
                "blocked_values": self.blocked_values,
                "missing_fields": [name for name in self.expected if name not in self.filled]}


def _protected(element):
    return bool(element.xpath(".//w:fldSimple|.//w:instrText|.//w:fldChar|.//w:drawing|.//w:object|.//w:pict"))


def _tokens(text):
    return _TOKEN.finditer(text.translate(_BRACES))


def _text_map(p):
    """Map token offsets to direct w:t children without flattening XML runs."""
    pieces, nodes = [], []
    offset = 0
    for run in p:
        if run.tag != qn("w:r"):
            if run.tag != qn("w:pPr") and len(run):
                # A hyperlink or other container owns its own runs.
                pieces.append("\n")
                offset += 1
            continue
        for node in run:
            if node.tag in (qn("w:rPr"), qn("w:lastRenderedPageBreak")):
                continue
            if node.tag == qn("w:t"):
                text = node.text or ""
                if not text:
                    continue
                nodes.append((node, offset, offset + len(text)))
            else:
                # Do not join tokens across breaks, tabs, symbols or note markers.
                text = "\n"
            pieces.append(text)
            offset += len(text)
    return "".join(pieces), nodes


def _split_token(visible, editable):
    return [m[0] for m in _tokens(visible)] != [m[0] for m in _tokens(editable)]


def _write_text(node, value):
    """Change only the text slot, retaining the run's style and sibling elements."""
    node.text = ""
    current = node
    for part in re.finditer(r"[^\n\t]+|[\n\t]", value):
        text = part[0]
        tag = "w:br" if text == "\n" else "w:tab" if text == "\t" else "w:t"
        if part.start() or tag != "w:t":
            child = OxmlElement(tag)
            current.addnext(child)
            current = child
        if tag == "w:t":
            current.text = text
            if text[0].isspace() or text[-1].isspace():
                current.set(qn("xml:space"), "preserve")


def _allow_wrapping(p, length, multiline):
    """Keep the designed minimum height, but allow long text to use more lines."""
    if not multiline and length < 32:
        return
    cell = next(p.iterancestors(qn("w:tc")), None)
    if cell is None:
        return
    for flag in cell.xpath("./w:tcPr/w:noWrap|./w:tcPr/w:tcFitText"):
        flag.set(qn("w:val"), "0")
    for height in cell.xpath("../w:trPr/w:trHeight"):
        if height.get(qn("w:hRule")) == "exact":
            height.set(qn("w:hRule"), "atLeast")


def _shared_parts(doc):
    # Inspect existing relationships, including first/even pages, without
    # creating any new headers or footers through the section properties.
    seen = set()
    for rel in doc.part.rels.values():
        if rel.reltype in (RT.HEADER, RT.FOOTER):
            if rel.is_external:
                raise HTTPException(400, HEADER_CONFLICT)
            part = rel.target_part
            if part.partname not in seen:
                seen.add(part.partname)
                yield part


def _check_page_field(instruction):
    parts = instruction.strip().split(maxsplit=1)
    if not parts or parts[0].upper() not in {"PAGE", "NUMPAGES", "SECTIONPAGES"}:
        raise HTTPException(400, HEADER_CONFLICT)


def check_headers(doc, *, allow_placeholders):
    """Word can refresh field codes on open. Only page counts are record-independent."""
    for part in _shared_parts(doc):
        root = part.element
        if root.xpath(".//w:dataBinding"):
            raise HTTPException(400, HEADER_CONFLICT)
        instruction = None
        # Complex field instructions can span several runs. Inspect the whole
        # instruction, never just its cached result or the first visible run.
        for node in root.iter(qn("w:fldSimple"), qn("w:fldChar"), qn("w:instrText"), qn("w:t")):
            if node.tag == qn("w:t"):
                # A complex field's cached result may span several paragraphs.
                if instruction is not None and any(c in (node.text or "") for c in "{｛"):
                    raise HTTPException(400, HEADER_CONFLICT)
            elif node.tag == qn("w:fldSimple"):
                _check_page_field(node.get(qn("w:instr"), ""))
            elif node.tag == qn("w:instrText"):
                if instruction is None:
                    raise HTTPException(400, HEADER_CONFLICT)
                instruction.append(node.text or "")
            else:
                kind = node.get(qn("w:fldCharType"))
                if kind == "begin" and instruction is None:
                    instruction = []
                elif kind == "end" and instruction is not None:
                    _check_page_field("".join(instruction))
                    instruction = None
                elif kind != "separate" or instruction is None:
                    raise HTTPException(400, HEADER_CONFLICT)
        if instruction is not None:
            raise HTTPException(400, HEADER_CONFLICT)
        for p in root.iter(qn("w:p")):
            # Include text in hyperlinks, controls and text boxes that the
            # ordinary run writer cannot replace safely.
            text = "".join(p.xpath(".//w:t/text()"))
            if not any(_tokens(text)):
                continue
            if (not allow_placeholders or _protected(p) or text.lstrip().startswith(("=", "＝"))
                    or _split_token(text, _text_map(p)[0])
                    or p.xpath("ancestor::w:sdt|ancestor::w:txbxContent|.//w:sdt|.//w:hyperlink|.//w:ins|.//w:del")):
                raise HTTPException(400, HEADER_CONFLICT)


def _paragraphs(doc):
    # Visiting each XML paragraph once also covers nested tables and merged cells.
    for part in (doc.part, *_shared_parts(doc)):
        for p in part.element.iter(qn("w:p")):
            yield Paragraph(p, part)


def _protected_paragraph(paragraph, text):
    return _protected(paragraph._p) or text.lstrip().startswith(("=", "＝"))


def field_targets(doc, *, exclude_rows=()):
    names = {}
    for paragraph in _paragraphs(doc):
        if exclude_rows and next(paragraph._p.iterancestors(qn("w:tr")), None) in exclude_rows:
            continue
        visible = "".join(node.text or "" for node in paragraph._p.iter(qn("w:t")))
        if ("{" not in visible and "｛" not in visible) or visible.lstrip().startswith(("=", "＝")):
            continue
        text, _ = _text_map(paragraph._p)
        # Hyperlinks, revisions and controls can conceal or split runs. Never
        # join a token across one of them or leave a bound field behind.
        if (_split_token(visible, text)
                or paragraph._p.xpath("ancestor::w:sdt|ancestor::w:txbxContent|.//w:sdt|.//w:hyperlink|.//w:ins|.//w:del")):
            if any(_tokens(visible)) or any(_tokens(text)):
                raise HTTPException(400, LAYOUT_CONFLICT)
        if not _protected_paragraph(paragraph, text):
            for match in _tokens(text):
                if name := match[2].strip():
                    names[name] = None
    return list(names)


def replace_text_in_paragraph(paragraph, flat_data, stats=None):
    """Replace original tokens once, retaining the runs on both sides of each token."""
    stats = stats or FillStats()
    text, nodes = _text_map(paragraph._p)
    if not text or not any(c in text for c in "{｛"):
        return 0
    if _protected_paragraph(paragraph, text):
        stats.protected += 1
        stats.blocked_values += int(any(match_headers([m[2].strip()], flat_data) for m in _tokens(text)))
        return 0
    start_hits = stats.hits
    edits = []
    for match in _tokens(text):
        name = match[2].strip()
        if not name or stats.overrides.get(name) == "":
            continue
        # apply_mapping already resolved automatic aliases and reserved manual
        # sources. Matching the projected keys again could undo that decision.
        key = name if stats.overrides else stats.token_key(name, flat_data)
        value = stats.value(name, flat_data, key)
        if value is not None:
            edits.append((match.start(), match.end(), value))
    if not edits:
        return 0
    # Use original offsets throughout. Each edited XML node is written once,
    # and the first character of a placeholder determines its replacement style.
    index = 0
    for node, start, end in nodes:
        if index == len(edits):
            break
        if edits[index][0] >= end:
            continue
        cursor = start
        parts = []
        while index < len(edits) and edits[index][0] < end:
            left, right, value = edits[index]
            if left >= start:
                parts.extend((text[cursor:left], value))
            cursor = right
            if right > end:
                break
            index += 1
        parts.append(text[cursor:end])
        _write_text(node, "".join(parts))
    _allow_wrapping(paragraph._p, len(text) + sum(len(v) - (b - a) for a, b, v in edits),
                    "\n" in text or any("\n" in v for _, _, v in edits))
    return stats.hits - start_hits


def fill_fields(doc, flat_data, stats):
    for paragraph in _paragraphs(doc):
        replace_text_in_paragraph(paragraph, flat_data, stats)
    stats.rows = int(stats.hits > 0)
    stats.incomplete = int(bool(stats.expected.keys() - stats.filled))


def check_repeatable(doc, rows):
    """Repeated forms share headers, footers, relationships and one final section."""
    if len(rows) < 2:
        return
    body = doc.element.body
    if body.xpath(_UNSAFE_COPY):
        raise HTTPException(400, REPEAT_CONFLICT)
    if (len(body.xml.encode("utf-8")) * len(rows) > MAX_BYTES
            or len(body.xpath(".//w:tc")) * len(rows) > MAX_CELLS):
        raise HTTPException(413, LIMIT)


def _clear_paragraph_ids(element):
    # Optional edit IDs are unique within a document, including table cells.
    for p in element.iter(qn("w:p")):
        p.attrib.pop(qn("w14:paraId"), None)
        p.attrib.pop(qn("w14:textId"), None)


def fill_forms(doc, rows, stats):
    """Repeat a clean body for every contributing record. Never reuse filled XML."""
    if len(rows) == 1:
        fill_fields(doc, rows[0], stats)
        return [0] if stats.hits else []
    body = doc.element.body
    prototype = deepcopy(body)
    for section in prototype.xpath("./w:sectPr"):
        prototype.remove(section)
    body.clear_content()  # retains the original section and static header/footer links
    prototype_bytes = len(prototype.xml.encode("utf-8"))
    written = []
    for index, record in enumerate(rows):
        page = deepcopy(prototype)
        before, misses = stats.hits, stats.misses
        for p in page.iter(qn("w:p")):
            replace_text_in_paragraph(Paragraph(p, doc.part), record, stats)
        if stats.hits == before:
            continue
        stats.reserve(prototype_bytes)
        if written:
            doc.add_page_break()
            _clear_paragraph_ids(page)
        for child in list(page):
            body.insert_element_before(child, "w:sectPr")
        written.append(index)
        stats.rows += 1
        stats.incomplete += int(stats.misses > misses)
    return written


def _cells(row):
    """Physical cells by grid offset. row.cells repeats merged cells and resolves upwards."""
    col = row.grid_cols_before
    for tc in row._tr.tc_lst:
        if not 1 <= tc.grid_span <= 512 or not 0 <= col < 512:
            raise HTTPException(413, LIMIT)
        yield col, _Cell(tc, row.table)
        col += tc.grid_span


def _is_total(row):
    return (any(_TOTAL.match(cell.text.strip()) for _, cell in _cells(row))
            or any("ABOVE" in s.upper() for s in _formula_texts(row._tr)))


def _formula_texts(tr):
    yield from tr.xpath(".//w:fldSimple/@w:instr")
    yield "".join(tr.xpath(".//w:instrText/text()"))
    for p in tr.iter(qn("w:p")):
        texts = p.xpath(".//w:t/text()")
        if any(text.lstrip().startswith(("=", "＝")) for text in texts):
            yield "".join(texts)


def _header_mapping(labels, fields, *, projected=False):
    if not labels:
        return {}
    # Both sides of an exact duplicate heading are unsafe to fill.
    counts = Counter(labels.values())
    names = [s for s, count in counts.items() if count == 1]
    mapped = {k: k for k in names if k in fields} if projected else match_headers(names, fields)
    return {i: mapped[name] for i, name in labels.items() if name in mapped}


def detect_table(table, fields, *, allow_unmatched=False):
    """Find the header before matching so a detail value cannot become a header."""
    best = None
    parents = {}
    vertical = {}
    for index, row in enumerate(table.rows):
        if index >= 60:
            break
        labels, groups, tokens = {}, {}, {}
        for col, cell in _cells(row):
            tc = cell._tc
            label = cell.text.strip()
            if tc.vMerge == "continue":
                label = vertical.get(col, "")
            elif tc.vMerge == "restart":
                vertical[col] = label
            else:
                vertical.pop(col, None)
            if not label:
                continue
            if _protected(tc) or label.startswith(("=", "＝")):
                continue
            names = [m[2].strip() for m in _tokens(label) if m[2].strip()]
            if names:
                tokens[col] = names
            elif tc.grid_span > 1:
                groups.update(dict.fromkeys(range(col, col + tc.grid_span), label))
            else:
                labels[col] = label
        if tokens:
            if _is_total(row):
                break
            # Keep header-based columns alongside explicit templates in the same row.
            headers = {}
            if best and best["header_row_index"] == index - 1:
                headers.update(best["headers_by_column"])
            for col in tokens:
                headers.pop(col, None)
            mapping = _header_mapping(headers, fields)
            for col, names in tokens.items():
                matches = match_headers(names, fields)
                if matches:
                    mapping[col] = next(iter(matches.values()))
            if mapping or allow_unmatched:
                return _target(index, headers, mapping, "placeholder_row", tokens)
            return None
        if len(labels) <= 1 and _is_total(row):
            break
        # A title spanning the whole table is not part of the column names.
        if parents:
            labels = {col: f"{parents[col]} / {s}" if col in parents else s for col, s in labels.items()}
        parents = groups if len(set(groups.values())) > 1 or labels else {}
        if groups:
            continue
        if best and (len(best["headers"]) > 1 or best["score"] or len(labels) < 2):
            break
        if labels:
            mapping = _header_mapping(labels, fields)
            # A sparse heading may also be a caption. Only promote the next
            # row if all its labels are independently known source fields.
            if best and len(mapping) != len(labels):
                break
            best = _target(index, labels, mapping, "header")
    if best and (best["score"] or allow_unmatched):
        return best
    return None


def _target(index, labels, mapping, mode, tokens=None):
    return {"header_row_index": index, "headers_by_column": labels, "column_mapping": mapping,
            "tokens_by_column": tokens or {},
            "headers": list(labels.values()), "header_mapping": {labels[i]: key for i, key in mapping.items()
                                                               if i in labels},
            "score": len(mapping), "mode": mode}


def detect_best_target(doc, rows_data, *, allow_unmatched=False):
    fields = list(dict.fromkeys(k for row in rows_data for k in row))
    choices = []
    for i, table in enumerate(doc.tables):
        target = detect_table(table, fields, allow_unmatched=allow_unmatched)
        if target:
            choices.append(dict(target, table_index=i))
    choices.sort(key=lambda t: (t["score"], t["mode"] == "placeholder_row"), reverse=True)
    best = {"table_index": None, "column_mapping": {}, "headers": [], "header_mapping": {},
            "header_row_index": None, "mode": "", "score": 0}
    if choices and (len(choices) == 1 or choices[0]["score"] != choices[1]["score"]
                    or choices[0]["mode"] != choices[1]["mode"]):
        best = choices[0]
    return dict(best, field_names=fields, table_count=len(doc.tables),
                form_only=all(t["mode"] == "placeholder_row" and t["header_row_index"] == 0 for t in choices),
                ambiguous=bool(choices and best["table_index"] is None))


def table_targets(table, target):
    """Return names in physical column order, excluding duplicate headings and formulas."""
    headers = target["headers_by_column"]
    counts = Counter(headers.values())
    names = {i: [name] for i, name in headers.items() if counts[name] == 1}
    names.update(target["tokens_by_column"])
    first = target["header_row_index"] + int(target["mode"] == "header")
    if first < len(table.rows):
        row = table.rows[first]
        if not _is_total(row):
            for col, cell in _cells(row):
                if _locked(cell):
                    names.pop(col, None)
    return [name for col in sorted(names) for name in names[col]]


def _row_placeholders(row):
    found = {}
    for col, cell in _cells(row):
        names = [m[2].strip() for m in _tokens(cell.text) if m[2].strip()]
        if names:
            found[col] = names
    return found


def check_detail_placeholders(doc, tables):
    """Every editable placeholder must belong to a selected detail row."""
    allowed = set()
    for table, target, _ in tables:
        tokens = target["tokens_by_column"]
        if not tokens:
            continue
        for row in table.rows[target["header_row_index"]:]:
            if _is_total(row):
                break
            if _row_placeholders(row) != tokens:
                break
            allowed.add(row._tr)
    if field_targets(doc, exclude_rows=allowed):
        raise HTTPException(400, LAYOUT_CONFLICT)


def _editable_text(cell):
    if _protected(cell._tc) or cell._tc.vMerge is not None or cell.tables:
        return None
    text = cell.text
    return None if text.lstrip().startswith(("=", "＝")) else text


def _locked(cell):
    return _editable_text(cell) is None


def _fill_row(row, target, record, stats):
    misses = stats.misses
    before = stats.hits
    labels = {i: label for i, label in target["headers_by_column"].items() if stats.overrides.get(label) != ""}
    mapping = _header_mapping(labels, record, projected=bool(stats.overrides))
    for col, cell in _cells(row):
        if (cell._tc.vMerge is not None or cell._tc.grid_span > 1 and not any(_tokens(cell.text))):
            if any(i in mapping for i in range(col, col + cell._tc.grid_span)):
                raise HTTPException(400, MERGE_CONFLICT)
            stats.protected += 1
            continue
        text = _editable_text(cell)
        if text is None:
            stats.protected += 1
            stats.blocked_values += int(col in mapping and not is_blank(record.get(mapping[col])))
            continue
        if any(_tokens(text)):
            for para in cell.paragraphs:
                replace_text_in_paragraph(para, record, stats)
            continue
        label = labels.get(col)
        if not label or text.strip():
            continue
        value = stats.value(label, record, mapping.get(col))
        if value is None:
            continue
        paragraph = cell.paragraphs[0]
        runs = [r for r in paragraph.runs if all(n.tag in (qn("w:rPr"), qn("w:t")) for n in r._r)]
        run = next((r for r in runs if r._r.rPr is not None), None)
        if run is None:
            run = runs[0] if runs else paragraph.add_run()
        node = run._r.find(qn("w:t"))
        _write_text(node if node is not None else run._r.add_t(""), value)
        _allow_wrapping(paragraph._p, len(value), "\n" in value)
    if stats.hits == before:
        return False
    stats.rows += 1
    stats.incomplete += int(stats.misses > misses)
    return True


def _add_first_detail_row(table, header):
    """Without a detail prototype, inherit borders and alignment, never caption text or merges."""
    blank = table.add_row()
    header._tr.addnext(blank._tr)
    sources = {col: c for col, c in _cells(header) if c._tc.grid_span == 1 and c._tc.vMerge is None}
    for col, cell in _cells(blank):
        source = sources.get(col)
        if source is None:
            continue
        props = cell._tc.get_or_add_tcPr()
        for item in source._tc.xpath("./w:tcPr/w:tcBorders|./w:tcPr/w:tcMar|./w:tcPr/w:vAlign"):
            props.append(deepcopy(item))
        if source.paragraphs and source.paragraphs[0].alignment is not None:
            cell.paragraphs[0].alignment = source.paragraphs[0].alignment
    return blank


def write_rows(table, target, rows, stats):
    """Use each existing detail row once; grow by cloning the unfilled prototype."""
    # Manual bindings can rename an identity column after table selection.
    fields = dict.fromkeys(key for record in rows for key in record)
    columns = _header_mapping(target["headers_by_column"], fields, projected=bool(stats.overrides))
    first = target["header_row_index"] + int(target["mode"] == "header")
    original = list(table.rows)
    existing = []
    identity_rows = []
    tokens = target.get("tokens_by_column")
    for row in original[first:]:
        if _is_total(row):
            stats.protected += sum(_locked(cell) for _, cell in _cells(row))
            break
        # A plain spacer after a placeholder prototype cannot receive the
        # explicit fields. Insert full copies before it rather than losing values.
        if tokens and _row_placeholders(row) != tokens:
            break
        labels = {}
        for col, cell in _cells(row):
            text = _editable_text(cell)
            if not text or not text.strip() or any(_tokens(text)):
                continue
            labels[columns.get(col) or None] = text.strip()
        if labels:
            if existing or None in labels:
                break
            identity_rows.append((row, labels))
        elif not identity_rows:
            existing.append(row)
        else:
            break

    # Never reorder a template with pre-filled identifiers or append unrelated data.
    if identity_rows:
        return _fill_identities(identity_rows, target, rows, stats)
    if not existing:
        if first < len(original) and not _is_total(original[first]):
            return []
        existing = [_add_first_detail_row(table, original[first - 1])]

    if len(table.columns) * len(rows) > MAX_CELLS:
        raise HTTPException(413, LIMIT)
    prototype = deepcopy(existing[0]._tr)
    _clear_paragraph_ids(prototype)
    for flag in prototype.xpath("./w:trPr/w:tblHeader"):
        flag.getparent().remove(flag)
    fixed_references = any(_CELL_REFERENCE.search(s) for s in _formula_texts(prototype))
    unsafe_copy = bool(prototype.xpath(".//w:vMerge|" + _UNSAFE_COPY))
    next_index = 0
    previous = None
    prototype_size = len(prototype.xml.encode("utf-8"))
    written = []
    for index, record in enumerate(rows):
        if not any(not is_blank(value) for value in record.values()):
            continue
        if next_index < len(existing):
            row = existing[next_index]
        else:
            row = _Row(deepcopy(prototype), table)
        if not _fill_row(row, target, record, stats):
            continue
        if next_index >= len(existing):
            # Only reject rows that would actually be added. Unmatched records
            # never require copying a bookmark, embedded object or merge.
            if unsafe_copy:
                raise HTTPException(400, ROW_REPEAT_CONFLICT)
            if fixed_references:
                raise HTTPException(400, FORMULA_CONFLICT)
            stats.reserve(prototype_size)
            previous._tr.addnext(row._tr)
        previous = row
        written.append(index)
        next_index += 1
    return written


def _fill_identities(identity_rows, target, rows, stats):
    keys = tuple(identity_rows[0][1])
    if any(tuple(labels) != keys for _, labels in identity_rows):
        return []

    def identity(record):
        return tuple(str(record.get(k, "")).strip().casefold() for k in keys)

    destinations = Counter(identity(labels) for _, labels in identity_rows)
    counts = Counter(identity(record) for record in rows)
    unique = {identity(record): i for i, record in enumerate(rows) if counts[identity(record)] == 1}
    written = []
    for row, labels in identity_rows:
        key = identity(labels)
        if destinations[key] == 1 and key in unique and _fill_row(row, target, rows[unique[key]], stats):
            written.append(unique[key])
    return written
