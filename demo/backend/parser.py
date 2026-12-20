
import codecs
from contextlib import contextmanager
import os
import re
from io import StringIO
from pathlib import Path
from typing import List

import pandas as pd
from docx import Document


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


def word_row_values(row) -> List[str]:
    """Keep grid positions and repeated records without copying horizontal spans."""
    values = []
    previous = None
    has_own_text = False
    for cell in row.cells:
        # python-docx repeats the same XML cell for each position in a merge.
        if cell._tc is previous:
            values.append("")
            continue
        previous = cell._tc
        text = cell.text.strip()
        values.append(text)
        if text and cell._tc.getparent() is row._tr:
            has_own_text = True
    # A vertical merge alone should not manufacture a new record.
    return values if has_own_text else []


def _table_to_lines(table) -> List[str]:
    lines = []
    for row in table.rows:
        cells = word_row_values(row)
        if cells:
            lines.append(" | ".join(cells))
    return lines


class DocumentReadError(RuntimeError):
    """A document cannot supply usable input to the model."""


def read_text_file(file_path: str | Path) -> str:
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
        return text.replace("\r\n", "\n").replace("\r", "\n")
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


def _word_paragraphs(part) -> List[str]:
    lines = [_clean_text(para.text) for para in part.paragraphs]
    # Text boxes are not exposed through the normal paragraph collection.
    for para in part._element.xpath(".//w:txbxContent//w:p"):
        lines.append(_clean_text("".join(para.xpath(".//w:t/text()"))))
    return [line for line in lines if line]


@contextmanager
def office_source(source):
    """Own files opened from a path, but leave caller-supplied streams open."""
    if hasattr(source, 'read'):
        yield source
    else:
        with open(source, 'rb') as stream:
            yield stream


def read_docx_file(file_path: str, *, formatted: bool = False) -> str:
    """Share Word content between the primary parser and all model adapters."""
    try:
        with office_source(file_path) as stream:
            doc = Document(stream)
        paragraphs = _word_paragraphs(doc)

        tables = []
        for idx, table in enumerate(doc.tables, start=1):
            lines = _table_to_lines(table)
            if lines:
                tables.append((f"【表格 {idx}】\n" if formatted else "") + "\n".join(lines))

        headers = []
        footers = []
        for sec_idx, section in enumerate(doc.sections, start=1):
            for label, target, parts in (
                ("页眉", headers, (section.header, section.first_page_header, section.even_page_header)),
                ("页脚", footers, (section.footer, section.first_page_footer, section.even_page_footer)),
            ):
                for part in parts:
                    if part.is_linked_to_previous:
                        continue
                    lines = _word_paragraphs(part)
                    for table in part.tables:
                        lines.extend(_table_to_lines(table))
                    if lines:
                        target.append((f"【{label} {sec_idx}】\n" if formatted else "") + "\n".join(lines))
    except Exception as exc:
        raise DocumentReadError("Could not read the Word document. Check the file and upload it again.") from exc

    if not (paragraphs or tables or headers or footers):
        raise DocumentReadError("The Word document has no readable content.")
    if not formatted:
        return "\n".join([*paragraphs, *tables, *headers, *footers])
    body_parts = headers[:]
    if paragraphs:
        body_parts.append("【段落】\n" + "\n".join(paragraphs))
    body_parts.extend(tables)
    body_parts.extend(footers)
    return _build_country_first_view(title=paragraphs[0] if paragraphs else "", body_text="\n\n".join(body_parts))


def parse_docx_file(file_path: str) -> str:
    try:
        return read_docx_file(file_path, formatted=True)
    except DocumentReadError as exc:
        return f"{READ_ERROR} {exc}"


def _normalize_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df = df.fillna("")
    df.columns = [str(c).strip() for c in df.columns]
    return df


def parse_xlsx_file(file_path: str) -> str:
    try:
        # ExcelFile 按工作表逐个解析，避免 ``sheet_name=None`` 一次性把所有
        # DataFrame 常驻内存；输出格式和原实现保持一致。
        parts = []
        with pd.ExcelFile(file_path) as workbook:
            if not workbook.sheet_names:
                return f"{READ_ERROR} The Excel workbook is empty."
            for sheet_name in workbook.sheet_names:
                df = workbook.parse(sheet_name=sheet_name)
                if df is None:
                    continue
                df = _normalize_dataframe(df)
                if df.empty and len(df.columns) == 0:
                    continue

                csv_buf = StringIO()
                df.to_csv(csv_buf, index=False)
                csv_text = csv_buf.getvalue().strip()

                part = [
                    f"【工作表】{sheet_name}",
                    "【表格内容（CSV）】",
                    csv_text if csv_text else "[空表]"
                ]
                parts.append("\n".join(part))

        return "\n\n".join(parts) if parts else f"{READ_ERROR} The Excel workbook has no readable sheets."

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
