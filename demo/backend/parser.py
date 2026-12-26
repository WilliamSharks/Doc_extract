
import codecs
from contextlib import closing, contextmanager
import csv
from itertools import chain, groupby, islice
import os
import re
from io import StringIO
from pathlib import Path
from typing import List

from openpyxl import load_workbook
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from backend.layout import notice


TEXT_EXTENSIONS = frozenset({".txt", ".md", ".csv", ".json", ".html", ".htm"})
TEXT_ENCODINGS = ("utf-8", "gb18030", "gbk", "big5")
READ_ERROR = "[Document read error]"
SENTENCE_SPLIT_RE = re.compile(r'(?<=[。！？!?；;])')
PROVINCE_KEYWORDS = [
    "湖北", "广东", "河南", "四川", "江苏", "河北", "湖南", "安徽", "广西", "云南", "江西",
    "辽宁", "福建", "山西", "贵州", "重庆", "吉林", "甘肃", "内蒙古", "黑龙江", "新疆", "上海",
    "北京", "天津", "海南", "宁夏", "青海", "西藏", "陕西", "山东", "浙江"
]


def _clean_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\u3000", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split_sentences(text: str) -> List[str]:
    parts = SENTENCE_SPLIT_RE.split(text)
    return [p.strip() for p in parts if p and p.strip()]


def _is_country_level_sentence(sentence: str) -> bool:
    if not sentence:
        return False
    has_country = ("中国" in sentence) or ("全国" in sentence)
    if not has_country:
        return False
    province_hits = sum(1 for p in PROVINCE_KEYWORDS if p in sentence)
    return province_hits <= 1


def _build_country_first_view(title: str, body_text: str) -> str:
    body_text = _clean_text(body_text)
    sentences = _split_sentences(body_text)
    country_sentences = []
    seen = set()

    for s in sentences:
        if _is_country_level_sentence(s):
            key = re.sub(r"\s+", "", s)
            if key not in seen:
                seen.add(key)
                country_sentences.append(s)

    sections = []
    if title:
        sections.append(f"【文档标题】\n{title.strip()}")

    if country_sentences:
        sections.append("【全国级信息优先阅读】\n" + "\n".join(country_sentences))

    sections.append("【完整正文】\n" + body_text)
    return "\n\n".join(sections).strip()


class DocumentReadError(RuntimeError):
    """A document cannot supply usable input to the model."""


def read_text_file(file_path: str | Path, *, preserve_newlines=False) -> str:
    """Decode strictly. A BOM is authoritative even if the content is damaged."""
    try:
        raw = Path(file_path).read_bytes()
    except OSError as exc:
        raise DocumentReadError("Could not read the source file. Check the file and upload it again.") from exc

    encodings = TEXT_ENCODINGS
    if raw.startswith(codecs.BOM_UTF8):
        encodings = ("utf-8-sig",)
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ("utf-16",)
    for encoding in encodings:
        try:
            text = raw.decode(encoding)
        except UnicodeError:
            continue
        return text if preserve_newlines else text.replace("\r\n", "\n").replace("\r", "\n")
    raise DocumentReadError("Could not decode the text file. Save it as UTF-8 and upload it again.")


def require_document_text(text: str) -> str:
    if not text.strip():
        raise DocumentReadError("No readable text found. Upload a document with selectable text.")
    return text


def parse_text_file(file_path: str) -> str:
    try:
        return read_text_file(file_path)
    except DocumentReadError as exc:
        return f"{READ_ERROR} {exc}"


MAX_WORD_TABLE_DEPTH = 8
_WORD_LIMIT = "The expanded Office document exceeds the safety limit."
_COMMENT_MARKS = tuple(qn("w:" + tag) for tag in ("commentReference", "commentRangeStart", "commentRangeEnd"))
_NOTE_MARKS = (qn("w:footnoteReference"), qn("w:endnoteReference"))
_MARK_PREFIX = re.compile(r"(?:[*＊]{1,3}|[¹²³⁰⁴-⁹]{1,3}|[†‡※⁎①-⑳]|\[\d{1,3}\]|【\d{1,3}】)")
_ON = {"1", "true", "on"}
_MAX_HEADER_ROWS = 8
_WORD_WRAPPERS = tuple(qn("w:" + tag) for tag in ("ins", "moveTo", "del", "moveFrom", "cellDel", "sdt"))


def _marked_header(item):
    row, _ = item
    marker = row._tr.find(qn("w:trPr") + "/" + qn("w:tblHeader"))
    return marker is not None and marker.get(qn("w:val"), "1") in _ON


def _header_key(rows):
    """Require a complete, bounded group of text labels and the same physical grid."""
    if len(rows) > _MAX_HEADER_ROWS:
        return None
    key = []
    distinct = False
    for row, values in rows:
        labels = [text for text in values if text]
        if (not labels or any(len(s) > 120 or "\n" in s or not any(c.isalpha() for c in s) for s in labels)
                or next(row._tr.iter(qn("w:tbl")), None) is not None):
            return None
        distinct |= len(set(labels)) >= 2
        shape = tuple((tc.grid_span, tc.vMerge) for tc in row._tr.tc_lst)
        key.append((row.grid_cols_before, row.grid_cols_after, shape, tuple(values)))
    return key if distinct else None


def _remove_custom_mark(ref):
    # An automatic reference has no literal text. Only a custom reference
    # explicitly designates a following marker. Never strip ordinary superscripts.
    if ref.get(qn("w:customMarkFollows")) not in _ON or ref.getparent().tag != qn("w:r"):
        return
    marker = ref.getnext()
    if marker is None:
        # Some writers put the mark in its own dedicated reference run.
        run = ref.getparent().getnext()
        if run is None or run.tag != qn("w:r"):
            return
        style = run.find(qn("w:rPr") + "/" + qn("w:rStyle"))
        expected = "FootnoteReference" if ref.tag == _NOTE_MARKS[0] else "EndnoteReference"
        if style is None or style.get(qn("w:val")) != expected:
            return
        marker = next((child for child in run if child.tag != qn("w:rPr")), None)
    if marker is None or marker.tag != qn("w:t"):
        return
    # Writers can coalesce a marker and ordinary text in one w:t. A plain
    # digit must stand alone; trimming a numeric prefix could change an amount.
    text = marker.text or ""
    match = _MARK_PREFIX.match(text)
    if match:
        marker.text = text[match.end():]
    elif len(text) == 1 and text.isdecimal():
        marker.getparent().remove(marker)
    else:
        return
    del ref.attrib[qn("w:customMarkFollows")]


class WordLayout:
    """Read one private, unsaved document. Never modify a template or the source file."""

    def __init__(self, document):
        self.truncated = self.revisions = self.comments = self.notes = False
        self.remaining_cells = 1_000_000
        self.remaining_repeats = 16 * 1024 * 1024
        self._final_view(document.element)
        for rel in document.part.rels.values():
            if rel.reltype == RT.COMMENTS:
                self.comments = True  # Never include annotations or author names in the model input.
            elif rel.reltype in (RT.HEADER, RT.FOOTER) and not rel.is_external:
                self._final_view(rel.target_part.element)
        if self.comments:
            notice("word_comments")
        if self.notes:
            notice("word_notes")
        if self.revisions:
            notice("word_revisions")

    def _final_view(self, root):
        # python-docx omits entire revision wrappers, including accepted text.
        # Work inside out to retain the order of nested insertions and moves.
        if next(root.iter(*_COMMENT_MARKS), None) is not None:
            self.comments = True
        for change in reversed(list(root.iter(*_WORD_WRAPPERS))):
            parent = change.getparent()
            content = None
            if change.tag == qn("w:sdt"):
                # Only the displayed part of a content control can supply
                # paragraphs or nested tables. Ignore properties and bindings.
                content = change.find(qn("w:sdtContent"))
            else:
                self.revisions = True
            if change.tag in (qn("w:ins"), qn("w:moveTo")):
                content = change
            elif ((change.tag == qn("w:del") and parent.tag == qn("w:trPr"))
                  or (change.tag == qn("w:cellDel") and parent.tag == qn("w:tcPr"))):
                # Structural deletions are property markers, not wrappers.
                unit = parent.getparent()
                if unit.tag in (qn("w:tr"), qn("w:tc")) and unit.getparent() is not None:
                    unit.getparent().remove(unit)
            if content is not None:
                for child in list(content):
                    change.addprevious(child)
            parent.remove(change)
        # Never follow the relationship to an annotation story. Read only
        # references surviving the revision pass, including those in tables.
        for ref in list(root.iter(*_NOTE_MARKS)):
            self.notes = True
            _remove_custom_mark(ref)

    def paragraphs(self, part):
        lines = [_clean_text(para.text) for para in part.paragraphs]
        # Text boxes are separate stories. Do not flatten descendant paragraphs
        # through nested tables, which would bypass the same depth limit.
        for box in part._element.xpath(".//w:txbxContent"):
            depth = sum(1 for _ in box.iterancestors(qn("w:tbl")))
            if depth > MAX_WORD_TABLE_DEPTH:
                continue
            for child in box:
                if child.tag == qn("w:p"):
                    lines.append(_clean_text(Paragraph(child, part).text))
                elif child.tag == qn("w:tbl"):
                    lines.extend(self.table_lines(Table(child, part), depth + 1))
        return [line for line in lines if line]

    def table_lines(self, table, depth=1):
        return [" | ".join(row) for row in self.logical_rows(table, depth) if row]

    def logical_rows(self, table, depth=1):
        """A rendered page break never creates a row. Only omit proven physical copies."""
        header, detail = None, False
        groups = groupby(self._rows(table, depth, logical=True), _marked_header)
        for index, (marked, group) in enumerate(groups):
            if marked and (index == 0 or (header and detail)):
                # A partial or oversized group stays intact, as does any
                # unmarked row, even when its values equal the heading.
                sample = list(islice(group, _MAX_HEADER_ROWS + 1))
                key = _header_key(sample)
                if index == 0:
                    header = key
                elif key == header:
                    notice("word_repeated_header")
                    detail = False
                    continue
                group = chain(sample, group)
            for _, values in group:
                if not marked and values:
                    detail = True
                yield values

    def table_rows(self, table, depth=1):
        """Keep all source rows in the preview, with their original coordinates."""
        for _, values in self._rows(table, depth, logical=False):
            yield values

    def _rows(self, table, depth, *, logical):
        """Visit each physical XML cell once and carry only plain vertical labels."""
        if depth > MAX_WORD_TABLE_DEPTH:
            self.truncated = True
            notice("word_depth")
            return
        previous = {}
        for row in table.rows:
            values, continued = [], {}
            first = row.grid_cols_before
            has_own_text = False
            # row.cells expands gridSpan and recursively follows vMerge before
            # callers can validate either. Keep a bounded map for the prior row.
            for tc in row._tr.tc_lst:
                span, merge = tc.grid_span, tc.vMerge
                column = first + len(values)
                self.remaining_cells -= span
                if span < 1 or column < 0 or column + span > 1024 or self.remaining_cells < 0:
                    raise DocumentReadError(_WORD_LIMIT)
                lines, labels = [], []
                for block in _Cell(tc, table).iter_inner_content():
                    if isinstance(block, Table):
                        nested = self.logical_rows if logical else self.table_rows
                        lines.extend(" | ".join(row) for row in nested(block, depth + 1) if row)
                    else:
                        text = block.text
                        lines.append(text)
                        if merge:
                            labels.append(text)
                text = "\n".join(lines).strip()
                if text:
                    has_own_text = True
                if merge == "continue" and not text:
                    text = previous.get(column, "")
                    self.remaining_repeats -= len(text)
                    if self.remaining_repeats < 0:
                        raise DocumentReadError(_WORD_LIMIT)
                    continued[column] = text
                elif merge:
                    continued[column] = "\n".join(labels).strip()
                values.append(text)
                values.extend([""] * (span - 1))
            previous = continued
            # Preserve row numbers in trace previews without inventing records.
            yield row, values if has_own_text else []


@contextmanager
def office_source(source):
    """Own files opened from a path, but leave caller-supplied streams open."""
    if hasattr(source, 'read'):
        yield source
    else:
        with open(source, 'rb') as stream:
            yield stream


def read_docx_file(file_path: str, *, formatted: bool = False, extra_context: bool = True) -> str:
    """Share Word content between the primary parser and all model adapters."""
    try:
        with office_source(file_path) as stream:
            doc = Document(stream)
        layout = WordLayout(doc)
        paragraphs = layout.paragraphs(doc)

        tables = []
        for idx, table in enumerate(doc.tables, start=1):
            lines = layout.table_lines(table)
            if lines:
                tables.append((f"【表格 {idx}】\n" if formatted else "") + "\n".join(lines))

        headers = []
        footers = []
        seen_parts = set()
        for sec_idx, section in enumerate(doc.sections, start=1):
            for label, target, parts in (
                ("页眉", headers, (section.header, section.first_page_header, section.even_page_header)),
                ("页脚", footers, (section.footer, section.first_page_footer, section.even_page_footer)),
            ):
                for part in parts:
                    if part.is_linked_to_previous or part.part in seen_parts:
                        continue
                    seen_parts.add(part.part)
                    lines = layout.paragraphs(part)
                    for table in part.tables:
                        lines.extend(layout.table_lines(table))
                    if lines:
                        target.append((f"【{label} {sec_idx}】\n" if formatted else "") + "\n".join(lines))
    except DocumentReadError:
        raise
    except Exception as exc:
        raise DocumentReadError("Could not read the Word document. Check the file and upload it again.") from exc

    if not (paragraphs or tables or headers or footers):
        if layout.truncated:
            raise DocumentReadError("Word tables exceed 8 levels. Flatten the tables and upload the document again.")
        if layout.comments or layout.revisions:
            raise DocumentReadError("No readable Word content remains after excluding deleted text and comments. "
                                    "Check the revisions and upload the document again.")
        raise DocumentReadError("The Word document has no readable content.")
    if not formatted:
        return "\n".join([*paragraphs, *tables, *headers, *footers])
    body_parts = headers[:]
    if paragraphs:
        body_parts.append("【段落】\n" + "\n".join(paragraphs))
    body_parts.extend(tables)
    body_parts.extend(footers)
    if not extra_context:
        # Model input must contain each physical paragraph only once. The
        # legacy reading view below repeats the title and selected sentences.
        return "\n\n".join(body_parts)
    return _build_country_first_view(title=paragraphs[0] if paragraphs else "", body_text="\n\n".join(body_parts))


def parse_docx_file(file_path: str) -> str:
    try:
        return read_docx_file(file_path, formatted=True)
    except DocumentReadError as exc:
        return f"{READ_ERROR} {exc}"


def parse_xlsx_file(file_path: str) -> str:
    from backend.excel_layout import inspect_sheet, selected_sheets, source_value

    try:
        # Preserve formatted IDs, percentages and literal strings such as "NA".
        # Inferring a type for an entire column can silently change those values.
        parts = []
        with office_source(file_path) as stream, closing(load_workbook(
                stream, data_only=True, read_only=True, keep_links=False)) as workbook:
            if not workbook.worksheets:
                return f"{READ_ERROR} The Excel workbook is empty."
            for sheet in selected_sheets(workbook):
                inspect_sheet(sheet, include_merges=False)
                sheet.reset_dimensions()  # Ignore stale or inflated used ranges.
                with StringIO(newline="") as csv_buf:
                    writer = csv.writer(csv_buf)
                    for row in sheet.iter_rows():
                        if any(cell.value is not None for cell in row):
                            writer.writerow(source_value(cell) for cell in row)
                    if csv_buf.tell():
                        csv_text = csv_buf.getvalue().rstrip("\r\n")
                        parts.append(f"【工作表】{sheet.title}\n【表格内容（CSV）】\n{csv_text}")

        return "\n\n".join(parts) if parts else f"{READ_ERROR} The Excel workbook has no readable sheets."

    except DocumentReadError as exc:
        return f"{READ_ERROR} {exc}"
    except Exception:
        return f"{READ_ERROR} Could not read the Office document. Check the file and upload it again."


def extract_all_text(file_path: str) -> str:
    if not os.path.exists(file_path):
        return f"{READ_ERROR} Could not read the source file. Check the file and upload it again."

    _, extension = os.path.splitext(file_path)
    extension = extension.lower()

    if extension in TEXT_EXTENSIONS:
        return parse_text_file(file_path)
    elif extension == ".docx":
        return parse_docx_file(file_path)
    elif extension == ".xlsx":
        return parse_xlsx_file(file_path)
    else:
        return f"{READ_ERROR} Unsupported file format: {extension}"
