"""One extraction contract for native rows, model responses and optional supplements."""
import os
from threading import Lock

from fastapi import HTTPException

from backend import layout
from backend.file_storage import ensure_parse_active
from backend.parser import DocumentReadError
from backend.pdf_tables import drop_header_echoes
from backend.requirement_filters import apply_filters
from backend.structured_input import read_structured
from backend.template_hints import template_hint, word_template_headers
from backend.template_matching import match_headers


class _WithExamples(str):
    """Keep the queued string API, without parsing example values as filter expressions."""
    original: str


def with_examples(original, enhanced):
    if not enhanced or enhanced == original:
        return original
    instruction = _WithExamples(enhanced)
    instruction.original = original
    return instruction


def model_instruction(requirement, headers):
    task = str(requirement or "").strip() or "请智能提取文档中的核心实体要素"
    return (
        "【用户要求】\n" + task + "\n"
        "【逐条提取】\n"
        "按原文顺序提取全部候选。表格通常一行一条，编号列表一项一条，并列对象逐一展开。"
        "同一对象的字段放在一起，不拼接不同记录，不合并原文中重复出现的明细，不只返回示例。"
        "先完整读取候选，再由程序按条件筛选。即使用户只要求部分列，也保留用于筛选的原始字段"
        "（日期、地区、指标值及其单位等），不确定是否在范围内时保留候选。\n"
        "仅提取当前原文直接支持的内容。保留编号前导零、正负号、原始数值精度、单位和币种，"
        "不得估算、舍入或自行换算。无依据的字段留空，不得从其他记录或参考样本复制。"
        "字段名统一，多条记录输出 JSON 对象数组，无记录输出 []，只返回合法 JSON。\n"
        + template_hint(headers)
    )


class BatchTemplate(str):
    """Keep immutable header metadata for exactly the lifetime of one batch."""
    def __new__(cls, path):
        obj = super().__new__(cls, path)
        obj.lock = Lock()
        obj.sheets = {}
        return obj


def _template(path, sheet_name, source_type):
    if isinstance(path, BatchTemplate):
        with path.lock:
            if sheet_name not in path.sheets:
                headers, index = _read_template(str(path), sheet_name, "")
                path.sheets[sheet_name] = (tuple(headers), index)
            labels, index = path.sheets[sheet_name]
            headers = list(labels)
    else:
        headers, index = _read_template(path, sheet_name, source_type)
    if path and str(path).lower().endswith(".docx") and not headers:
        layout.notice("template_no_fields")
    return headers, index


def _read_template(path, sheet_name, source_type):
    from backend.embedded import docx_backend as word, excel_backend as excel, pdf_backend as pdf

    if not path:
        return [], None
    try:
        suffix = os.path.splitext(path)[1].lower()
        if suffix == ".docx":
            headers = word_template_headers(path)
            return headers, None
        if suffix == ".pdf":
            info = pdf.pdf_extract_template_headers_from_pdf(path)
        elif source_type == ".docx":
            info = word.docx_get_cached_template_metadata(path, "", sheet_name=sheet_name)
        else:
            info = excel.excel_extract_template_headers_from_workbook(path, sheet_name=sheet_name)
    except HTTPException as exc:
        raise DocumentReadError(str(exc.detail)) from exc
    headers = excel.excel_unique_non_empty(info.get("headers", []) + info.get("placeholder_names", []))
    return headers, info.get("row_index")


def model_result(parsed, filename):
    """Keep original labels and extra filter columns until the user confirms a mapping."""
    from backend.embedded import excel_backend as excel

    if isinstance(parsed, dict):
        for key in ("rows", "data", "records", "items", "result"):
            if isinstance(parsed.get(key), list):
                parsed = parsed[key]
                break
        else:
            # A single object may include source quotations. Do not guess row
            # boundaries from punctuation in names, amounts or descriptions.
            fields = {}
            for name, item in parsed.items():
                name = str(name).strip()
                if not name:
                    continue
                value, quote = item, ""
                if isinstance(item, dict) and "value" in item:
                    value, quote = item["value"], item.get("quote") or ""
                fields[name] = {"value": "" if value is None else str(value).strip(),
                                "quote": str(quote), "source_file": filename}
            return {"mode": "fields", "fields": fields, "source_file": filename}
    if not isinstance(parsed, list) or any(not isinstance(row, dict) for row in parsed):
        raise ValueError("Expected an array of records.")
    rows = [{key: val["value"] if isinstance(val, dict) and "value" in val else val
             for key, val in row.items()} for row in parsed]
    return excel.excel_detect_structured_rows(rows, filename)


def _filter_result(result, requirement):
    from backend.embedded import excel_backend as excel

    fields = result.get("fields") if result["mode"] == "fields" else None
    if fields is not None:
        columns = list(fields)
        rows = [{key: value["value"] for key, value in fields.items()}] if fields else []
    else:
        columns, rows = result["columns"], result["rows"]
    kept, diag = apply_filters(rows, requirement, columns)
    result["requirement_filter"] = diag
    result["date_filter"] = {key: diag[key] for key in (
        "applied", "start", "end", "date_columns", "before_count", "after_count", "reason") if key in diag}
    result["date_filter"]["applied"] = diag["date_filtered"]
    if diag.get("warnings"):
        layout.notice("filter_uncertain", count=len(diag["warnings"]))
    if fields is not None and kept:
        return
    if fields is not None:
        result.pop("fields")
        result.update(mode="rows", columns=columns)
    repairs = result.get("numeric_source_repair")
    if repairs and repairs.get("items") and len(rows) != len(kept):
        indices = {id(row): i for i, row in enumerate(kept)}
        repairs["items"] = [dict(item, row_index=indices[id(rows[item["row_index"]])])
                            for item in repairs["items"] if id(rows[item["row_index"]]) in indices]
    result["rows"] = kept
    excel.excel__refresh_rows_metadata(result)


def _structured_result(records, filename, ext):
    """Retain a stable source index through filtering, even for equal records."""
    from backend.embedded import excel_backend as excel

    columns = list(records[0])
    rows = []
    for record in records:
        row = {key: excel.excel_model_cell(value) for key, value in record.items()}
        if any(str(v).strip() for v in row.values()):
            rows.append((row, record))
    result = dict(mode="rows", rows=[row for row, _ in rows], columns=columns,
                  source_file=filename, source_file_type="text_document", source_columns=columns,
                  extraction_method="native_" + ext[1:])
    return result, {id(row): record for row, record in rows}


def _structured_trace(result, records, origin):
    """Address the parsed source record directly. Never search other rows for the same value."""
    from backend.embedded import excel_backend as excel

    name = result["source_file"]
    escape = excel.excel__trace_escape
    parts = [f'<div class="trace-source-document trace-source-text" data-source-file="{escape(name)}">',
             f'<div class="trace-source-title">{escape(name)}</div>']
    header = getattr(records[0], "source_header", "")
    if header:
        parts.append(f'<p>{escape(header)}</p>')
    size = sum(map(len, parts))
    cap = excel.excel_TRACE_DOCUMENT_HTML_LIMIT
    max_rows = excel.excel_TRACE_TEXT_MAX_LINES
    visible = 0
    for record in records:
        if (max_rows > 0 and visible >= max_rows) or (cap > 0 and size + len(record.source_text) > cap):
            break
        block = f'<p data-source-block="record-{record.source_index}">{escape(record.source_text)}</p>'
        if cap > 0 and size + len(block) > cap:
            break
        parts.append(block)
        size += len(block)
        visible += 1
    if visible < len(records):
        parts.append(excel._TRACE_TRUNCATED)
    parts.append("</div>")
    result["source_document"] = {"file_name": name, "file_type": "text", "html": "".join(parts)}
    items = result["trace_items"] = []
    for index, row in enumerate(result["rows"]):
        record = origin[id(row)]
        shown = record.source_index < visible
        for col, key in enumerate(result["columns"]):
            if excel.excel__trace_item_limit_reached(items) or len(items) >= excel._XLSX_TRACE_ITEMS:
                return
            if row[key] == "":
                continue
            excel.excel__trace_append_item(items, dict(
                id=f"r{index}-c{col}", field=key, value=row[key], source_file=name,
                source_block=f"record-{record.source_index}" if shown else "",
                source_context=record.source_text, source_block_confidence=1 if shown else 0,
                row_index=index, col_index=col, field_context=key))


def extract_source(path, filename, engine, instruction, template_path, sheet_name, analyze):
    """Read → extract → supplement/repair → filter → trace. Never filter preview rows."""
    # Adapters import this orchestrator and also expose legacy standalone routes.
    from backend.embedded import docx_backend as word, excel_backend as excel, pdf_backend as pdf

    ext = os.path.splitext(path)[1].lower()
    original = getattr(instruction, "original", instruction)
    headers, header_index = _template(template_path, sheet_name, ext)
    ensure_parse_active()
    word_source = None
    native = read_structured(path, instruction, headers) if ext in (".csv", ".json") else None
    if ext == ".xlsx":
        result = excel.excel_extract_excel_rows(path)
        result.update(source_file=filename, source_columns=result["columns"])
        if result.get("truncated"):
            layout.notice("excel_row_limit")
    elif native is not None:
        result, origin = _structured_result(native, filename, ext)
    else:
        snapshot = pdf.PdfSnapshot() if ext == ".pdf" else None
        ensure_parse_active()
        raw = analyze(path, engine=engine, user_requirement=model_instruction(instruction, headers),
                      **({"snapshot": snapshot} if snapshot is not None else {}))
        ensure_parse_active()
        result = model_result(excel.excel_parse_llm_json(raw), filename)
        if ext == ".pdf":
            repeated_headers = snapshot.repeated
            result.update(source_columns=list(snapshot.columns), source_file_type="pdf")
            if result["mode"] == "rows":
                drop_header_echoes(result, repeated_headers)
                try:
                    result = pdf.pdf_maybe_improve_pdf_completeness(
                        path, filename, engine, instruction, headers, {h: h for h in headers}, result,
                        snapshot=snapshot)
                except Exception:
                    # This second pass is optional. Primary chunk failures above always propagate.
                    pdf.pdf_logger.warning("PDF supplement failed. Keeping the complete primary pass.")
                    layout.notice("pdf_supplement_incomplete")
                drop_header_echoes(result, repeated_headers)
                diag = result.get("pdf_completeness_diagnostics", {})
                if (diag.get("chunk_errors") or diag.get("skipped_chunks")
                        or diag.get("aligned_table", {}).get("error") or diag.get("reason") == "page extraction failed"):
                    layout.notice("pdf_supplement_incomplete")
        else:
            result["source_file_type"] = "text_document"
        if ext == ".docx":
            # Compare numeric conditions against the confirmed source value, not
            # a rounded model value. Trace row numbers are assigned after filtering.
            try:
                word_source = word.docx_build_source_trace_document(path, filename)
                word.docx__repair_rounded_numeric_values_from_source(result, word_source.get("cell_index") or {})
            except Exception:
                word.docx_logger.warning("Word numeric source check unavailable.")

    ensure_parse_active()
    _filter_result(result, original)
    if headers:
        columns = result.get("columns") or list(result.get("fields", {}))
        result.update(template_headers=headers, template_header_row_index=header_index,
                      template_header_to_standard={h: h for h in headers},
                      template_header_map=match_headers(headers, columns))
        if ext == ".xlsx":
            result["excel_header_row_index"] = result.get("header_row_index")
    result["user_requirement"] = original
    result["format_instructions"] = excel.excel_parse_table_format_instructions(original)
    ensure_parse_active()
    if ext == ".pdf":
        result = pdf.pdf_attach_pdf_trace_to_result(result, path, filename, snapshot)
    elif ext == ".docx":
        result["preprocess"] = {"requirement_filtering": result["requirement_filter"]}
        word.docx_attach_trace_bundle_to_result(result, path, filename, prepared=word_source, repair=False)
    elif native is not None:
        _structured_trace(result, native, origin)
    else:
        excel.excel_attach_trace_bundle_to_result(result, path, filename)
    result["parse_validation"] = word.docx_validate_parsed_result(result)
    return result
