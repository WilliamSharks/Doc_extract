
import os
import re
from io import StringIO
from typing import List

import pandas as pd
from docx import Document


TEXT_ENCODINGS = ["utf-8", "utf-8-sig", "gb18030", "gbk", "big5"]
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


def _table_to_lines(table) -> List[str]:
    lines = []
    for row in table.rows:
        cells = []
        for cell in row.cells:
            cell_text = _clean_text("\n".join(p.text for p in cell.paragraphs))
            cells.append(cell_text)
        if any(cells):
            lines.append(" | ".join(cells))
    return lines


def parse_text_file(file_path: str) -> str:
    last_error = None
    for enc in TEXT_ENCODINGS:
        try:
            with open(file_path, "r", encoding=enc) as f:
                return f.read()
        except Exception as e:
            last_error = e
    return f"{READ_ERROR} Could not read the text file: {last_error}"


def parse_docx_file(file_path: str) -> str:
    try:
        doc = Document(file_path)

        paragraphs = []
        for para in doc.paragraphs:
            text = _clean_text(para.text)
            if text:
                paragraphs.append(text)

        tables = []
        for idx, table in enumerate(doc.tables, start=1):
            lines = _table_to_lines(table)
            if lines:
                tables.append(f"【表格 {idx}】\n" + "\n".join(lines))

        headers = []
        footers = []
        for sec_idx, section in enumerate(doc.sections, start=1):
            header_lines = []
            for para in section.header.paragraphs:
                t = _clean_text(para.text)
                if t:
                    header_lines.append(t)
            if header_lines:
                headers.append(f"【页眉 {sec_idx}】\n" + "\n".join(header_lines))

            footer_lines = []
            for para in section.footer.paragraphs:
                t = _clean_text(para.text)
                if t:
                    footer_lines.append(t)
            if footer_lines:
                footers.append(f"【页脚 {sec_idx}】\n" + "\n".join(footer_lines))

        title = paragraphs[0] if paragraphs else ""
        body_parts = []
        if headers:
            body_parts.extend(headers)
        if paragraphs:
            body_parts.append("【段落】\n" + "\n".join(paragraphs))
        if tables:
            body_parts.extend(tables)
        if footers:
            body_parts.extend(footers)

        full_body = "\n\n".join(body_parts).strip()
        if not full_body:
            return "[Notice] The Word document has no readable content."

        return _build_country_first_view(title=title, body_text=full_body)

    except Exception as e:
        return f"{READ_ERROR} Could not read the Word document: {e}"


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
                return "[Notice] The Excel workbook is empty."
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

        return "\n\n".join(parts) if parts else "[Notice] The Excel workbook has no readable sheets."

    except Exception as e:
        return f"{READ_ERROR} Could not read the Excel workbook: {e}"


def extract_all_text(file_path: str) -> str:
    if not os.path.exists(file_path):
        return f"{READ_ERROR} File not found: {file_path}"

    _, extension = os.path.splitext(file_path)
    extension = extension.lower()

    if extension in [".txt", ".md"]:
        return parse_text_file(file_path)
    elif extension == ".docx":
        return parse_docx_file(file_path)
    elif extension == ".xlsx":
        return parse_xlsx_file(file_path)
    else:
        return f"[Notice] Unsupported file format: {extension}"


if __name__ == "__main__":
    test_file_path = "../test_files/sample.docx"
    print(f"Testing document reader with {test_file_path}")
    print("-" * 50)
    result = extract_all_text(test_file_path)
    print(result[:2000])
    print("\n" + "-" * 50)
    print("Test complete.")
