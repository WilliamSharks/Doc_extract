"""One extraction contract for native rows, model responses and optional supplements."""
import os
import re
from threading import Lock

from fastapi import HTTPException

from backend import extraction_cache, layout
from backend.file_storage import ensure_parse_active
from backend.parser import DocumentReadError
from backend.pdf_tables import drop_header_echoes
from backend.requirement_filters import apply_filters
from backend.structured_input import read_structured
from backend.template_hints import TemplateInstruction, template_hint, word_template_headers
from backend.template_matching import is_blank, match_headers
from backend.template_normalization import normalize_template_rows, separate_measure_notes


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
    text = (
        "【用户要求】\n" + task + "\n"
        "【逐条提取】\n"
        "表格逐行、列表逐项、并列对象逐一展开。提取全部候选供程序筛选，"
        "保留日期、地区、指标值等筛选依据，范围不明时保留。\n"
        + template_hint(headers)
    )
    return TemplateInstruction(text, headers, task=task) if headers else text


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
    normalization = result.get("template_normalization") or {}
    correction = normalization.get("excluded_other_count")
    if correction and len(rows) != len(kept):
        corrected_row = rows[correction["row_index"]]
        for i, row in enumerate(kept):
            if row is corrected_row:
                correction["row_index"] = i
                break
        else:
            del normalization["excluded_other_count"]
    result["rows"] = kept
    excel.excel__refresh_rows_metadata(result)


def _structured_result(records, filename, ext):
    """Retain a stable source index through filtering, even for equal records."""
    from backend.embedded import excel_backend as excel

    columns = list(records[0])
    rows, origins = [], {}
    for record in records:
        if not record.has_data:
            continue
        row = {key: value if isinstance(value, str) else excel.excel_model_cell(value)
               for key, value in record.items()}
        rows.append(row)
        origins[id(row)] = record
    result = dict(mode="rows", rows=rows, columns=columns,
                  source_file=filename, source_file_type="text_document", source_columns=columns,
                  extraction_method="native_" + ext[1:])
    return result, origins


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


def _check_coverage(result, headers, requirement, *, model_rows):
    """Flag possible gaps without claiming that optional blanks are extraction errors."""
    if result.get("mode") != "rows":
        return
    rows = result["rows"]
    check = result["parse_validation"]
    pending = result.get("pdf_completeness_diagnostics", {}).get("pending_fragments", 0)
    if pending:
        check["pending_fragments"] = pending
        layout.notice("pdf_pending_records", count=pending)
    expected = set(re.findall(r"(?:应有|应提取|要求提取|预期|应返回|应输出)\s*(\d{1,7})\s*(?:行|条(?:记录)?)", requirement or ""))
    if len(expected) == 1:
        check["expected_rows"] = int(expected.pop())
        if check["expected_rows"] != len(rows):
            layout.notice("row_count_mismatch", count=len(rows), expected=check["expected_rows"])
    if not headers:
        return
    mapping = result["template_header_map"]
    check["unmapped_fields"] = [h for h in headers if h not in mapping][:30]
    blanks = {h: sum(is_blank(row.get(k)) for row in rows) for h, k in mapping.items()}
    check["blank_cells"] = sum(blanks.values())
    check["blank_fields"] = dict([(h, n) for h, n in blanks.items() if n][:30])
    if not model_rows or not rows:
        return
    if check["blank_cells"] or len(mapping) < len(headers):
        layout.notice("template_blanks", count=check["blank_cells"], unmapped=len(headers) - len(mapping))
    # Include dates, IDs and other source dimensions. Identical detail rows
    # can be genuine, so preserve their multiplicity and original trace.
    columns = result["columns"]
    if len(columns) * len(rows) <= 500000:
        duplicates = len(rows) - len({tuple(str(row.get(k, "")).strip() for k in columns) for row in rows})
        check["repeated_rows"] = duplicates
        if duplicates:
            layout.notice("repeated_rows", count=duplicates)


def extract_source(path, filename, engine, instruction, template_path, sheet_name, analyze):
    """Read → extract → supplement/repair → filter → trace. Never filter preview rows."""
    # Adapters import this orchestrator and also expose legacy standalone routes.
    from backend.embedded import docx_backend as word, excel_backend as excel, pdf_backend as pdf

    ext = os.path.splitext(path)[1].lower()
    original = getattr(instruction, "original", instruction)
    ensure_parse_active()
    key = extraction_cache.make_key(path, filename, engine, instruction, template_path, sheet_name)
    cached = extraction_cache.get(key)
    if cached is not None:
        ensure_parse_active()
        return cached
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
                word.docx_repair_numbers(result, word_source)
            except Exception:
                word.docx_logger.warning("Word numeric source check unavailable.")
        normalize_template_rows(result, headers, original, source=word_source)

    ensure_parse_active()
    _filter_result(result, original)
    if headers:
        columns = result.get("columns") or list(result.get("fields", {}))
        result.update(template_headers=headers, template_header_row_index=header_index,
                      template_header_to_standard={h: h for h in headers},
                      template_header_map=match_headers(headers, columns))
        if ext == ".xlsx":
            result["excel_header_row_index"] = result.get("header_row_index")
        elif native is None:
            separate_measure_notes(result, original)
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
    _check_coverage(result, headers, original, model_rows=ext != ".xlsx" and native is None)
    ensure_parse_active()
    extraction_cache.put(key, result)
    return result
