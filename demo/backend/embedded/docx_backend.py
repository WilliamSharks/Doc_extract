# -*- coding: utf-8 -*-
"""Word parsing functions and internal compatibility routes for the unified API."""
from backend.llm_gateway import (
    resolve_backend_engine as _a23_resolve_backend_engine,
    task_error_message,
)

# The legacy monolith intentionally shared a number of helpers by directly
# referring to ``excel_*`` globals. Import those prefixed names into this module
# so the extraction preserves that exact dependency without duplicating helpers.
from . import excel_backend as _excel_shared
for _shared_name in dir(_excel_shared):
    if _shared_name.startswith("excel_"):
        globals()[_shared_name] = getattr(_excel_shared, _shared_name)
del _shared_name

from fastapi import UploadFile as docx_UploadFile, File as docx_File, Form as docx_Form, Depends as docx_Depends, HTTPException as docx_HTTPException, BackgroundTasks as docx_BackgroundTasks
from backend.api_security import create_app
from backend import file_storage as storage
from backend.llm_gateway import public_task_result, redact_model_text, task_result_json
from backend.model_endpoint import MODEL_MAX_RETRIES, model_http_client, model_request_errors, model_request_timeout, validate_base_url
from fastapi.responses import FileResponse as docx_FileResponse, Response as docx_Response
from sqlalchemy.orm import Session as docx_Session
from typing import List as docx_List, Dict as docx_Dict, Any as docx_Any, Tuple as docx_Tuple, Union as docx_Union
import openpyxl as docx_openpyxl
import os as docx_os
import docx as docx_docx
import uuid as docx_uuid
import json as docx_json
import pandas as docx_pd
import re as docx_re
import time as docx_time
import html as docx_html
from copy import copy as docx_copy
import hashlib as docx_hashlib
from threading import Lock as docx_Lock
from datetime import datetime as docx_datetime
from sqlalchemy import update
from backend.database import write_with_retry
from backend.database import create_parse_tasks, update_task, get_db as docx_get_db, ParseTask as docx_ParseTask
from backend.llm_controller import analyze_document as docx__primary_analyze_document
import logging as docx_logging
docx_app = create_app(title='Smart Document Extraction - Template API')
docx_logger = docx_logging.getLogger(__name__)

docx__read_file_for_langchain = excel__read_file_for_langchain  # shared identical helper

docx__langchain_model_kwargs = excel__langchain_model_kwargs  # shared identical helper

def docx__analyze_document_with_langchain(file_path: str, engine_name: str, user_requirement: str) -> str:
    try:
        from langchain_core.prompts import ChatPromptTemplate
        from langchain_openai import ChatOpenAI
    except Exception as import_err:
        raise RuntimeError(f'The primary parser failed and LangChain is unavailable: {import_err}') from import_err
    model_kwargs = docx__langchain_model_kwargs(engine_name)
    if not model_kwargs.get('api_key'):
        raise RuntimeError('The primary parser failed and no API key is configured for LangChain.')
    document_text = docx__read_file_for_langchain(file_path)
    prompt = ChatPromptTemplate.from_messages([('system', '你是稳定、保守、可复现的文档结构化抽取助手。必须严格按用户要求和模板表头抽取；只输出合法 JSON；禁止解释、前言、备注、Markdown、代码块。不得凭空增删记录；同一输入重复运行时，记录粒度、字段名和记录数量应保持一致。'), ('human', '用户要求：\n{user_requirement}\n\n文件路径：{file_path}\n\n文档内容：\n{document_text}')])
    base_url = validate_base_url(model_kwargs['base_url'], model_kwargs['provider_type'])
    with model_http_client() as client, model_request_errors():
        llm = ChatOpenAI(model=model_kwargs['model'], base_url=base_url, api_key=model_kwargs['api_key'], temperature=0,
                         http_client=client, timeout=model_request_timeout(), max_retries=MODEL_MAX_RETRIES)
        chain = prompt | llm
        response = chain.invoke({'user_requirement': user_requirement, 'file_path': file_path, 'document_text': document_text[:120000]})
    return redact_model_text(str(getattr(response, 'content', response)), model_kwargs)

def docx_analyze_document(file_path: str, engine: str='DeepSeek', user_requirement: str='') -> str:
    try:
        return docx__primary_analyze_document(file_path, engine=engine, user_requirement=user_requirement)
    except TimeoutError:
        raise
    except Exception as primary_err:
        docx_logger.exception('Primary analyze_document failed, switching to LangChain fallback')
        try:
            return docx__analyze_document_with_langchain(file_path=file_path, engine_name=engine, user_requirement=user_requirement)
        except Exception as fallback_err:
            raise RuntimeError(f'Primary parser failed: {primary_err}. LangChain fallback failed: {fallback_err}') from fallback_err
docx__TEMPLATE_CACHE: docx_Dict[str, docx_Dict[str, docx_Any]] = {}
docx__TEMPLATE_CACHE_LOCK = docx_Lock()
docx_JsonType = docx_Union[dict, list]
docx_CANCELLED_STATUS = 'cancelled'

docx_is_task_cancelled = excel_is_task_cancelled  # shared identical helper

@docx_app.post('/task/{task_id}/cancel')
async def docx_cancel_task(task_id: str, db: docx_Session=docx_Depends(docx_get_db)):
    return await excel_cancel_task(task_id=task_id, db=db)


docx_BATCH_SUMMARY_DIR = storage.PROJECT_ROOT / 'batch_summaries'
docx_EXCEL_MAX_ROWS = int(docx_os.getenv('EXCEL_EXTRACT_MAX_ROWS', '0'))
docx_EXCEL_PREVIEW_ROWS = int(docx_os.getenv('EXCEL_PREVIEW_ROWS', '50'))
docx_EXCEL_HEADER_SCAN_LIMIT = int(docx_os.getenv('EXCEL_HEADER_SCAN_LIMIT', '200'))
docx_TEMPLATE_HEADER_SCAN_LIMIT = int(docx_os.getenv('TEMPLATE_HEADER_SCAN_LIMIT', '200'))

def docx__file_cache_key(path: str, engine_name: str='') -> str:
    try:
        st = docx_os.stat(path)
        base = f'{docx_os.path.abspath(path)}|{st.st_mtime_ns}|{st.st_size}|{engine_name}'
    except Exception:
        base = f'{docx_os.path.abspath(path)}|{engine_name}'
    return docx_hashlib.md5(base.encode('utf-8')).hexdigest()

docx__effective_scan_limit = excel__effective_scan_limit  # shared identical helper

docx__refresh_rows_metadata = excel__refresh_rows_metadata  # shared identical helper

docx__history_generated_file_name = excel__history_generated_file_name  # shared identical helper

docx__safe_history_path = excel__safe_history_path  # shared identical helper

docx_cleanup_uploaded_files_for_task = excel_cleanup_uploaded_files_for_task  # shared identical helper

docx_cleanup_uploaded_files_by_task_id = excel_cleanup_uploaded_files_by_task_id  # shared identical helper

docx_retain_success_history_files = excel_retain_success_history_files  # shared identical helper

docx_unique_non_empty = excel_unique_non_empty  # shared identical helper

def docx_normalize_task_ids(task_ids: docx_List[str]) -> docx_List[str]:
    out: docx_List[str] = []
    seen = set()
    for item in task_ids or []:
        val = str(item).strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out

def docx_build_batch_id(task_ids: docx_List[str]) -> str:
    normalized = sorted(docx_normalize_task_ids(task_ids))
    raw = '|'.join(normalized)
    return docx_hashlib.md5(raw.encode('utf-8')).hexdigest() if raw else ''

def docx_get_batch_summary_path(batch_id: str) -> str:
    safe_batch_id = docx_re.sub('[^A-Za-z0-9_-]', '_', str(batch_id).strip())
    docx_BATCH_SUMMARY_DIR.mkdir(exist_ok=True)
    return str(storage.anchored_path(docx_BATCH_SUMMARY_DIR, f'{safe_batch_id}.json'))

def docx_save_batch_summary(batch_id: str, payload: docx_Dict[str, docx_Any]) -> None:
    path = docx_get_batch_summary_path(batch_id)
    with open(path, 'w', encoding='utf-8') as f:
        docx_json.dump(payload, f, ensure_ascii=False)

def docx_load_batch_summary(batch_id: str) -> docx_Dict[str, docx_Any]:
    path = docx_get_batch_summary_path(batch_id)
    if not batch_id or not docx_os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = docx_json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def docx_result_payload_to_dataframe(saved_data: docx_Dict[str, docx_Any]) -> docx_pd.DataFrame:
    if saved_data.get('mode') == 'rows':
        return docx_pd.DataFrame(saved_data.get('rows', []))
    fields = saved_data.get('fields', {})
    flat_data = {key: info.get('value', '') for key, info in fields.items() if isinstance(info, dict)}
    return docx_pd.DataFrame([flat_data])

docx_get_full_rows_or_error = excel_get_full_rows_or_error  # shared identical helper

docx_normalize_label = excel_normalize_label  # shared identical helper
docx_TRACE_DOCUMENT_HTML_LIMIT = int(docx_os.getenv('TRACE_DOCUMENT_HTML_LIMIT', '700000'))
docx_TRACE_ITEM_LIMIT = int(docx_os.getenv('TRACE_ITEM_LIMIT', '800'))
docx_TRACE_XLSX_MAX_SHEETS = int(docx_os.getenv('TRACE_XLSX_MAX_SHEETS', '5'))
docx_TRACE_XLSX_MAX_ROWS = int(docx_os.getenv('TRACE_XLSX_MAX_ROWS', '240'))
docx_TRACE_XLSX_MAX_COLS = int(docx_os.getenv('TRACE_XLSX_MAX_COLS', '60'))
docx_TRACE_TEXT_MAX_LINES = int(docx_os.getenv('TRACE_TEXT_MAX_LINES', '4000'))

docx__trace_escape = excel__trace_escape  # shared identical helper

def docx__trace_norm(value: docx_Any) -> str:
    text = str(value if value is not None else '').strip()
    text = text.replace('，', ',')
    text = docx_re.sub('[\\s,]+', '', text)
    return text.lower()

def docx__trace_clip(value: docx_Any, limit: int=1200) -> str:
    text = str(value if value is not None else '').strip()
    return text[:limit]

docx__trace_effective_limit = excel__trace_effective_limit  # shared identical helper

docx__trace_item_limit_reached = excel__trace_item_limit_reached  # shared identical helper

docx__trace_append_limited = excel__trace_append_limited  # shared identical helper

def docx__build_xlsx_trace_source(file_path: str, source_filename: str) -> docx_Dict[str, docx_Any]:
    """Build an HTML preview plus a rich cell index for accurate provenance locating.

    The previous index kept only the first selector for a normalized value. That is
    unsafe for tables where values such as 0, 5, 7, city names, or dates repeat.
    This version stores every candidate cell with its row context, so selector
    resolution can score value + row context instead of returning the first match.
    """
    wb = docx_openpyxl.load_workbook(file_path, data_only=True, read_only=False)
    cell_index: docx_Dict[str, docx_Any] = {'__cells__': []}
    parts: docx_List[str] = [f'<div class="trace-source-document trace-source-xlsx" data-source-file="{docx__trace_escape(source_filename)}">', f'<div class="trace-source-title">{docx__trace_escape(source_filename)}</div>']
    try:
        for ws_idx, ws in enumerate(wb.worksheets[:docx__trace_effective_limit(len(wb.worksheets), docx_TRACE_XLSX_MAX_SHEETS)]):
            if not docx__trace_append_limited(parts, f'<section class="trace-source-sheet" data-source-sheet="{docx__trace_escape(ws.title)}"><h3>{docx__trace_escape(ws.title)}</h3><table class="trace-source-table"><tbody>'):
                break
            max_rows = docx__trace_effective_limit(ws.max_row or 0, docx_TRACE_XLSX_MAX_ROWS)
            max_cols = docx__trace_effective_limit(ws.max_column or 0, docx_TRACE_XLSX_MAX_COLS)
            header_by_col: docx_Dict[int, str] = {}
            for probe in ws.iter_rows(min_row=1, max_row=min(max_rows, 12), max_col=max_cols):
                values = ['' if c.value is None else str(c.value).strip() for c in probe]
                non_empty = [v for v in values if v]
                if len(non_empty) >= 2:
                    header_by_col = {idx + 1: value for idx, value in enumerate(values) if value}
                    break
            for row in ws.iter_rows(min_row=1, max_row=max_rows, max_col=max_cols):
                row_values = ['' if cell.value is None else str(cell.value) for cell in row]
                row_non_empty = [text.strip() for text in row_values if str(text).strip()]
                row_has_value = bool(row_non_empty)
                if not row_has_value:
                    continue
                row_text = ' '.join(row_non_empty)
                row_norm = docx__trace_norm(row_text)
                row_cells = []
                for cell, text in zip(row, row_values):
                    selector = f'{ws.title}!{cell.coordinate}'
                    norm = docx__trace_norm(text)
                    header_text = header_by_col.get(cell.column, '')
                    if norm:
                        if norm not in cell_index:
                            cell_index[norm] = selector
                        cell_index['__cells__'].append({'selector': selector, 'value': str(text), 'norm': norm, 'row_text': row_text, 'row_norm': row_norm, 'sheet': ws.title, 'row': cell.row, 'col': cell.column, 'header': header_text, 'header_norm': docx__trace_norm(header_text)})
                    tag = 'th' if cell.row == 1 else 'td'
                    row_cells.append(f'<{tag} data-source-cell="{docx__trace_escape(selector)}" data-source-sheet="{docx__trace_escape(ws.title)}" data-source-row="{cell.row}" data-source-col="{cell.column}" data-source-norm="{docx__trace_escape(norm)}">{docx__trace_escape(text)}</{tag}>')
                if not docx__trace_append_limited(parts, f'''<tr data-source-row="{docx__trace_escape(ws.title)}!{row[0].row}" data-source-row-norm="{docx__trace_escape(row_norm)}">{''.join(row_cells)}</tr>'''):
                    break
            if not docx__trace_append_limited(parts, '</tbody></table></section>'):
                break
    finally:
        wb.close()
    parts.append('</div>')
    return {'html': ''.join(parts), 'cell_index': cell_index, 'type': 'xlsx'}

def docx__build_docx_trace_source(file_path: str, source_filename: str) -> docx_Dict[str, docx_Any]:
    """Build DOCX preview with stable paragraph/block anchors plus table-cell indexes.

    Paragraphs are first-class provenance targets. This keeps natural-language DOCX
    locating deterministic instead of forcing the browser to rescan the whole preview.
    Existing table-cell indexing is preserved unchanged.
    """
    document = docx_docx.Document(file_path)
    cell_index: docx_Dict[str, docx_Any] = {'__cells__': [], '__blocks__': []}
    parts: docx_List[str] = [f'<div class="trace-source-document trace-source-docx" data-source-file="{docx__trace_escape(source_filename)}">', f'<div class="trace-source-title">{docx__trace_escape(source_filename)}</div>']
    for idx, para in enumerate(document.paragraphs):
        docx_text = str(para.text or '').strip()
        if not docx_text:
            continue
        selector = f'p{idx}'
        norm = docx__trace_norm(docx_text)
        cell_index['__blocks__'].append({'selector': selector, 'value': docx_text, 'text': docx_text, 'norm': norm, 'type': 'paragraph', 'index': idx})
        if not docx__trace_append_limited(parts, f'<p data-source-block="{docx__trace_escape(selector)}" data-source-norm="{docx__trace_escape(norm)}">{docx__trace_escape(docx_text)}</p>'):
            break
    for table_idx, table in enumerate(document.tables):
        if not docx__trace_append_limited(parts, f'<section class="trace-source-sheet" data-source-table="{table_idx}"><h3>Table {table_idx + 1}</h3><table class="trace-source-table"><tbody>'):
            break
        header_by_col: docx_Dict[int, str] = {}
        try:
            if table.rows:
                header_by_col = {idx: str(cell.text or '').strip() for idx, cell in enumerate(table.rows[0].cells)}
        except Exception:
            header_by_col = {}
        for row_idx, row in enumerate(table.rows):
            row_texts = [str(cell.text or '').strip() for cell in row.cells]
            row_non_empty = [docx_text for docx_text in row_texts if docx_text]
            if not row_non_empty:
                continue
            row_text = ' '.join(row_non_empty)
            row_norm = docx__trace_norm(row_text)
            cells = []
            for col_idx, cell in enumerate(row.cells):
                docx_text = str(cell.text or '').strip()
                selector = f't{table_idx}-r{row_idx}-c{col_idx}'
                norm = docx__trace_norm(docx_text)
                header_text = header_by_col.get(col_idx, '')
                if norm:
                    if norm not in cell_index:
                        cell_index[norm] = selector
                    cell_index['__cells__'].append({'selector': selector, 'value': docx_text, 'norm': norm, 'row_text': row_text, 'row_norm': row_norm, 'sheet': f'Table {table_idx + 1}', 'row': row_idx + 1, 'col': col_idx + 1, 'header': header_text, 'header_norm': docx__trace_norm(header_text)})
                tag = 'th' if row_idx == 0 else 'td'
                cells.append(f'<{tag} data-source-block="{docx__trace_escape(selector)}" data-source-cell="{docx__trace_escape(selector)}" data-source-row="{row_idx + 1}" data-source-col="{col_idx + 1}" data-source-norm="{docx__trace_escape(norm)}">{docx__trace_escape(docx_text)}</{tag}>')
            if not docx__trace_append_limited(parts, f'<tr data-source-row="t{table_idx}-r{row_idx}" data-source-row-norm="{docx__trace_escape(row_norm)}">{"".join(cells)}</tr>'):
                break
        if not docx__trace_append_limited(parts, '</tbody></table></section>'):
            break
    parts.append('</div>')
    return {'html': ''.join(parts), 'cell_index': cell_index, 'type': 'docx'}

def docx__build_text_trace_source(file_path: str, source_filename: str) -> docx_Dict[str, docx_Any]:
    try:
        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            raw_text = f.read()
    except Exception:
        raw_text = docx__read_file_for_langchain(file_path)
    cell_index: docx_Dict[str, docx_Any] = {'__cells__': [], '__blocks__': []}
    parts: docx_List[str] = [f'<div class="trace-source-document trace-source-text" data-source-file="{docx__trace_escape(source_filename)}">', f'<div class="trace-source-title">{docx__trace_escape(source_filename)}</div>']
    all_lines = str(raw_text or '').splitlines()
    for idx, line in enumerate(all_lines[:docx__trace_effective_limit(len(all_lines), docx_TRACE_TEXT_MAX_LINES)]):
        docx_text = line.strip()
        if not docx_text:
            continue
        selector = f'l{idx}'
        norm = docx__trace_norm(docx_text)
        cell_index['__blocks__'].append({'selector': selector, 'value': docx_text, 'text': docx_text, 'norm': norm, 'type': 'line', 'index': idx})
        if not docx__trace_append_limited(parts, f'<p data-source-block="{docx__trace_escape(selector)}" data-source-norm="{docx__trace_escape(norm)}">{docx__trace_escape(docx_text)}</p>'):
            break
    parts.append('</div>')
    return {'html': ''.join(parts), 'cell_index': cell_index, 'type': 'text'}

def docx_build_source_trace_document(file_path: str, source_filename: str) -> docx_Dict[str, docx_Any]:
    ext = docx_os.path.splitext(str(file_path).lower())[1]
    try:
        if ext == '.xlsx':
            return docx__build_xlsx_trace_source(file_path, source_filename)
        if ext == '.docx':
            return docx__build_docx_trace_source(file_path, source_filename)
        return docx__build_text_trace_source(file_path, source_filename)
    except Exception as exc:
        return {'html': f'<div class="trace-source-document" data-source-file="{docx__trace_escape(source_filename)}"><div class="trace-source-title">{docx__trace_escape(source_filename)}</div><p>Could not generate the source preview: {docx__trace_escape(exc)}</p></div>', 'cell_index': {}, 'type': ext.lstrip('.') or 'unknown'}

def docx__trace_is_numeric_like(value: docx_Any) -> bool:
    text = str(value if value is not None else '').strip().replace(',', '').replace('，', '')
    return bool(docx_re.fullmatch('[-+]?\\d+(?:\\.\\d+)?%?', text))

def docx__trace_is_weak_locator_value(value: docx_Any) -> bool:
    norm = docx__trace_norm(value)
    if not norm:
        return True
    if docx__trace_is_numeric_like(value) and len(norm.replace('%', '')) <= 2:
        return True
    return len(norm) <= 1

def docx__trace_context_tokens(*values: docx_Any) -> docx_List[str]:
    tokens: docx_List[str] = []
    seen = set()

    def add(token: docx_Any):
        text = str(token if token is not None else '').strip()
        if not text:
            return
        norm = docx__trace_norm(text)
        if not norm or norm in seen:
            return
        seen.add(norm)
        tokens.append(text)
    for value in values:
        text = str(value if value is not None else '').strip()
        if not text:
            continue
        if len(text) <= 120:
            add(text)
        for part in docx_re.split('[\\s,，、;；/|]+', text):
            add(part)
    return tokens

def docx__trace_token_weight(token: docx_Any) -> int:
    norm = docx__trace_norm(token)
    if not norm:
        return 0
    if docx__trace_is_numeric_like(token):
        return 3 if len(norm.replace('%', '')) <= 2 else 10
    if len(norm) >= 8:
        return 42
    if len(norm) >= 4:
        return 30
    if len(norm) >= 2:
        return 14
    return 3

def docx__trace_field_similarity_score(field_context: docx_Any, header: docx_Any) -> int:
    field_norm = docx__trace_norm(field_context)
    header_norm = docx__trace_norm(header)
    if not field_norm or not header_norm:
        return 0
    if field_norm == header_norm:
        return 50
    if field_norm in header_norm or header_norm in field_norm:
        return 28
    score = 0
    for token in docx__trace_context_tokens(field_context):
        token_norm = docx__trace_norm(token)
        if len(token_norm) >= 2 and token_norm in header_norm:
            score += 10
    return min(score, 30)

def docx__trace_numeric_canonical(value: docx_Any) -> str:
    text = str(value if value is not None else '').strip().replace('，', ',').replace(' ', '')
    if not docx_re.fullmatch(r'[-+]?\d[\d,]*(?:\.\d+)?%?', text):
        return ''
    return text.replace(',', '').lstrip('+')

def docx__trace_text_contains_value(source_text: docx_Any, value: docx_Any) -> bool:
    """Type-aware value matching; numeric values are matched as complete numbers."""
    value_text = str(value if value is not None else '').strip()
    if not value_text:
        return False
    canonical = docx__trace_numeric_canonical(value_text)
    if canonical:
        tokens = docx_re.findall(r'[-+]?\d[\d,，]*(?:\.\d+)?%?', str(source_text or ''))
        return any(docx__trace_numeric_canonical(token) == canonical for token in tokens)
    norm = docx__trace_norm(value_text)
    source_norm = docx__trace_norm(source_text)
    return bool(norm and source_norm and (norm == source_norm or norm in source_norm))

def docx__trace_blocks_from_index(cell_index: docx_Dict[str, docx_Any]) -> docx_List[docx_Dict[str, docx_Any]]:
    blocks = cell_index.get('__blocks__') if isinstance(cell_index, dict) else None
    return [b for b in (blocks or []) if isinstance(b, dict) and str(b.get('text') or b.get('value') or '').strip()]

def docx__trace_score_source_block_for_pairs(block: docx_Dict[str, docx_Any], pairs: docx_List[docx_Dict[str, docx_Any]]) -> docx_Tuple[int, docx_Dict[str, docx_Any]]:
    block_text = str(block.get('text') or block.get('value') or '')
    if not block_text or not pairs:
        return (-1, {})
    score = 0
    hit_count = 0
    identity_hit_count = 0
    strong_hit_count = 0
    numeric_hit_count = 0
    weak_hit_count = 0
    missing_identity_count = 0
    for pair in pairs:
        value = str(pair.get('value') or '').strip()
        if not value or value in {'—', '-'}:
            continue
        field = str(pair.get('field') or '')
        identity = docx__trace_is_identity_field_name(field)
        weak = docx__trace_is_weak_locator_value(value)
        if not docx__trace_text_contains_value(block_text, value):
            if identity and not weak:
                missing_identity_count += 1
            continue
        hit_count += 1
        if identity and not weak:
            identity_hit_count += 1
            score += 115 + docx__trace_row_value_weight(value)
        elif weak:
            weak_hit_count += 1
            score += 6
        elif docx__trace_is_numeric_like(value):
            numeric_hit_count += 1
            strong_hit_count += 1
            score += 34 + docx__trace_row_value_weight(value)
        else:
            strong_hit_count += 1
            score += 48 + docx__trace_row_value_weight(value)
        field_norm = docx__trace_norm(field)
        if field_norm and len(field_norm) >= 2 and field_norm in docx__trace_norm(block_text):
            score += 8
    identity_pairs = [p for p in pairs if docx__trace_is_identity_field_name(p.get('field')) and not docx__trace_is_weak_locator_value(p.get('value'))]
    strong_pairs = [p for p in pairs if not docx__trace_is_weak_locator_value(p.get('value'))]
    if hit_count == 0:
        return (-1, {'hit_count': 0})
    if identity_pairs and identity_hit_count == 0:
        return (-1, {'hit_count': hit_count, 'identity_hit_count': 0})
    if len(strong_pairs) >= 3 and strong_hit_count + identity_hit_count < 2:
        return (-1, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count})
    score += hit_count * 10 + identity_hit_count * 35 + min(strong_hit_count, 4) * 16 + min(numeric_hit_count, 4) * 5
    score -= missing_identity_count * 55
    return (score, {'hit_count': hit_count, 'identity_hit_count': identity_hit_count, 'strong_hit_count': strong_hit_count, 'numeric_hit_count': numeric_hit_count, 'weak_hit_count': weak_hit_count})

def docx__trace_find_block_for_result_row(cell_index: docx_Dict[str, docx_Any], row: docx_Dict[str, docx_Any], columns: docx_List[str]) -> docx_Dict[str, docx_Any]:
    if not isinstance(row, dict):
        return {'selector': '', 'confidence': 0}
    pairs = []
    for idx, col in enumerate(columns or list(row.keys())):
        value = row.get(col, '')
        if value is None or not str(value).strip() or str(value).strip() in {'—', '-'}:
            continue
        pairs.append({'field': str(col), 'value': str(value).strip(), 'col_index': idx})
    blocks = docx__trace_blocks_from_index(cell_index)
    if not pairs or not blocks:
        return {'selector': '', 'confidence': 0}
    ranked = []
    for block in blocks:
        score, details = docx__trace_score_source_block_for_pairs(block, pairs)
        if score >= 0:
            ranked.append((score, block, details))
    ranked.sort(key=lambda x: x[0], reverse=True)
    if not ranked:
        return {'selector': '', 'confidence': 0}
    best_score, best, details = ranked[0]
    second_score = ranked[1][0] if len(ranked) > 1 else -1
    strong_count = sum(1 for p in pairs if not docx__trace_is_weak_locator_value(p.get('value')))
    threshold = 105 if strong_count >= 2 else 82
    ambiguous = second_score >= 0 and best_score - second_score < 18
    selector = '' if best_score < threshold or ambiguous else str(best.get('selector') or '')
    return {'selector': selector, 'confidence': int(best_score), 'second_confidence': int(second_score), 'ambiguous': ambiguous, 'match_details': details, 'text': docx__trace_clip(best.get('text') or best.get('value') or '', 1500)}

def docx__trace_find_value_block_selector(cell_index: docx_Dict[str, docx_Any], value: docx_Any, row_context: docx_Any='', field_context: docx_Any='', row_label: docx_Any='') -> docx_Dict[str, docx_Any]:
    blocks = docx__trace_blocks_from_index(cell_index)
    if not blocks or not str(value or '').strip():
        return {'selector': '', 'confidence': 0}
    context_tokens = docx__trace_context_tokens(row_label, row_context)
    ranked = []
    for block in blocks:
        block_text = str(block.get('text') or block.get('value') or '')
        if not docx__trace_text_contains_value(block_text, value):
            continue
        score = 105 if not docx__trace_is_weak_locator_value(value) else 58
        block_norm = docx__trace_norm(block_text)
        for token in context_tokens:
            token_norm = docx__trace_norm(token)
            if not token_norm or docx__trace_is_weak_locator_value(token):
                continue
            if docx__trace_text_contains_value(block_text, token):
                score += min(42, docx__trace_token_weight(token))
        field_norm = docx__trace_norm(field_context)
        if field_norm and len(field_norm) >= 2 and field_norm in block_norm:
            score += 10
        ranked.append((score, block))
    ranked.sort(key=lambda x: x[0], reverse=True)
    if not ranked:
        return {'selector': '', 'confidence': 0}
    best_score, best = ranked[0]
    second_score = ranked[1][0] if len(ranked) > 1 else -1
    ambiguous = second_score >= 0 and best_score - second_score < (24 if docx__trace_is_weak_locator_value(value) else 14)
    selector = '' if ambiguous else str(best.get('selector') or '')
    return {'selector': selector, 'confidence': int(best_score), 'second_confidence': int(second_score), 'ambiguous': ambiguous, 'text': docx__trace_clip(best.get('text') or best.get('value') or '', 1500)}

def docx__trace_find_selector(cell_index: docx_Dict[str, docx_Any], value: docx_Any, row_context: docx_Any='', field_context: docx_Any='', row_label: docx_Any='', col_index: docx_Any=None) -> str:
    """Resolve a source selector using value plus row/field context.

    Repeated short numeric values are intentionally not resolved by value alone;
    returning an empty selector is safer than jumping to the wrong row. The
    front-end can then use row-level fuzzy scoring over the rendered source table.
    """
    if not cell_index:
        return ''
    norm = docx__trace_norm(value)
    if not norm:
        return ''
    rich_cells = cell_index.get('__cells__') if isinstance(cell_index, dict) else None
    if isinstance(rich_cells, list) and rich_cells:
        candidates = []
        for rec in rich_cells:
            key = str(rec.get('norm') or '')
            if not key:
                continue
            exact = key == norm
            partial = len(norm) >= 2 and (norm in key or key in norm)
            if exact or partial:
                candidates.append((rec, exact))
        if not candidates:
            return ''
        context_tokens = docx__trace_context_tokens(row_label, row_context)
        best_selector = ''
        best_score = -1
        for rec, exact in candidates:
            score = 220 if exact else 135
            row_norm = str(rec.get('row_norm') or '')
            cell_norm = str(rec.get('norm') or '')
            for token in context_tokens:
                token_norm = docx__trace_norm(token)
                if not token_norm:
                    continue
                if token_norm in row_norm:
                    score += docx__trace_token_weight(token)
                    if token_norm == cell_norm:
                        score += 10
            score += docx__trace_field_similarity_score(field_context, rec.get('header', ''))
            try:
                if col_index is not None and abs(int(rec.get('col', 0)) - int(col_index) - 1) <= 1:
                    score += 2
            except Exception:
                pass
            if score > best_score:
                best_score = score
                best_selector = str(rec.get('selector') or '')
        if len(candidates) > 1 and docx__trace_is_weak_locator_value(value):
            contextual_floor = 235
            if best_score < contextual_floor:
                return ''
        return best_selector
    if norm in cell_index:
        return str(cell_index[norm] or '')
    if len(norm) >= 2:
        for key, selector in cell_index.items():
            if str(key).startswith('__'):
                continue
            if norm in str(key) or str(key) in norm:
                if docx__trace_is_weak_locator_value(value):
                    return ''
                return str(selector or '')
    return ''

docx__trace_row_selector_from_cell_rec = excel__trace_row_selector_from_cell_rec  # shared identical helper

def docx__trace_source_rows_from_index(cell_index: docx_Dict[str, docx_Any]) -> docx_List[docx_Dict[str, docx_Any]]:
    """Return source rows reconstructed from the rich cell index.

    Row-level provenance is the only reliable locator for tabular data with many
    repeated values. This helper groups the already-built source cell index by
    physical source row, preserving workbook/table order.
    """
    rich_cells = cell_index.get('__cells__') if isinstance(cell_index, dict) else None
    if not isinstance(rich_cells, list) or not rich_cells:
        return []
    grouped: docx_Dict[str, docx_Dict[str, docx_Any]] = {}
    order: docx_List[str] = []
    for rec in rich_cells:
        if not isinstance(rec, dict):
            continue
        row_selector = docx__trace_row_selector_from_cell_rec(rec)
        if not row_selector:
            continue
        if row_selector not in grouped:
            grouped[row_selector] = {'selector': row_selector, 'sheet': str(rec.get('sheet') or ''), 'row': rec.get('row'), 'row_text': str(rec.get('row_text') or ''), 'row_norm': str(rec.get('row_norm') or ''), 'cells': []}
            order.append(row_selector)
        grouped[row_selector]['cells'].append(rec)
        if not grouped[row_selector].get('row_text') and rec.get('row_text'):
            grouped[row_selector]['row_text'] = str(rec.get('row_text') or '')
        if not grouped[row_selector].get('row_norm') and rec.get('row_norm'):
            grouped[row_selector]['row_norm'] = str(rec.get('row_norm') or '')
    rows = []
    for selector in order:
        row = grouped[selector]
        if not row.get('row_norm'):
            values = [str(c.get('value') or '') for c in row.get('cells', []) if str(c.get('value') or '').strip()]
            row['row_text'] = ' '.join(values)
            row['row_norm'] = docx__trace_norm(row['row_text'])
        rows.append(row)
    return rows

def docx__trace_is_identity_field_name(field: docx_Any) -> bool:
    text = str(field or '').strip().lower()
    return bool(docx_re.search('城市|市|区|地区|县|站点|站名|名称|姓名|公司|机构|单位|项目|对象|地址|国家|大洲|省份|日期|时间|country|region|continent|province|state|city|county|district|site|station|name|date|time|location', text, docx_re.I))

def docx__trace_row_value_weight(value: docx_Any) -> int:
    norm = docx__trace_norm(value)
    if not norm:
        return 0
    if docx__trace_is_weak_locator_value(value):
        return 4
    compact = str(value or '').strip().replace('，', ',')
    if docx_re.fullmatch('[-+]?\\d[\\d,]*(?:\\.\\d+)?%?', compact.replace(' ', '')):
        return 22 if len(norm.replace('%', '')) >= 4 else 10
    if len(norm) >= 8:
        return 42
    if len(norm) >= 4:
        return 30
    return 16

docx__trace_cell_value_matches = excel__trace_cell_value_matches  # shared identical helper

def docx__trace_score_source_row_for_result_row(source_row: docx_Dict[str, docx_Any], pairs: docx_List[docx_Dict[str, docx_Any]]) -> docx_Tuple[int, docx_Dict[str, docx_Any]]:
    row_norm = str(source_row.get('row_norm') or '')
    cells = source_row.get('cells') or []
    if not row_norm or not cells or (not pairs):
        return (-1, {})
    score = 0
    hit_count = 0
    strong_hit_count = 0
    identity_hit_count = 0
    weak_hit_count = 0
    field_header_hit_count = 0
    missing_identity_count = 0
    missing_strong_count = 0
    for pair in pairs:
        value = pair.get('value')
        value_norm = docx__trace_norm(value)
        if not value_norm or value_norm in {'—', '-', 'none', 'null'}:
            continue
        field = pair.get('field', '')
        is_identity = docx__trace_is_identity_field_name(field)
        is_weak = docx__trace_is_weak_locator_value(value)
        matched_cells = [c for c in cells if docx__trace_cell_value_matches(value_norm, str(c.get('norm') or ''))]
        if not matched_cells:
            if is_identity and (not is_weak):
                missing_identity_count += 1
            elif not is_weak:
                missing_strong_count += 1
            continue
        hit_count += 1
        if is_weak:
            weak_hit_count += 1
        else:
            strong_hit_count += 1
        if is_identity and (not is_weak):
            identity_hit_count += 1
        base = docx__trace_row_value_weight(value)
        best_cell_bonus = 0
        for cell in matched_cells:
            cell_score = base
            if docx__trace_norm(value) == str(cell.get('norm') or ''):
                cell_score += 12
            header_score = docx__trace_field_similarity_score(field, cell.get('header', ''))
            if header_score:
                cell_score += header_score
                field_header_hit_count += 1
            try:
                if pair.get('col_index') is not None and abs(int(cell.get('col', 0)) - int(pair.get('col_index')) - 1) <= 1:
                    cell_score += 2
            except Exception:
                pass
            best_cell_bonus = max(best_cell_bonus, cell_score)
        score += best_cell_bonus
    identity_pairs = [p for p in pairs if docx__trace_is_identity_field_name(p.get('field')) and (not docx__trace_is_weak_locator_value(p.get('value')))]
    strong_pairs = [p for p in pairs if not docx__trace_is_weak_locator_value(p.get('value'))]
    if hit_count == 0:
        return (-1, {'hit_count': hit_count})
    if identity_pairs and identity_hit_count == 0:
        return (-1, {'hit_count': hit_count, 'identity_hit_count': identity_hit_count})
    if len(identity_pairs) >= 2 and identity_hit_count < min(2, len(identity_pairs)) and (weak_hit_count < 3):
        return (-1, {'hit_count': hit_count, 'identity_hit_count': identity_hit_count})
    if strong_pairs and strong_hit_count == 0:
        return (-1, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count})
    if len(strong_pairs) >= 3 and strong_hit_count < 2:
        return (-1, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count})
    if not strong_pairs and hit_count < 3:
        return (-1, {'hit_count': hit_count})
    score += hit_count * 8
    score += strong_hit_count * 20
    score += identity_hit_count * 35
    score += min(field_header_hit_count, 3) * 8
    try:
        source_row_number = int(source_row.get('row') or 0)
        if source_row_number <= 1:
            score -= 120
    except Exception:
        pass
    header_norms = [str(c.get('header_norm') or '') for c in cells if c.get('header_norm')]
    cell_norms = [str(c.get('norm') or '') for c in cells if c.get('norm')]
    if header_norms and cell_norms and (sum((1 for n in cell_norms if n in set(header_norms))) >= max(2, len(cell_norms) // 2)):
        score -= 80
    score -= missing_identity_count * 45
    score -= max(0, missing_strong_count - 2) * 10
    return (score, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count, 'identity_hit_count': identity_hit_count, 'weak_hit_count': weak_hit_count})

def docx__trace_find_row_selector(cell_index: docx_Dict[str, docx_Any], row: docx_Dict[str, docx_Any], columns: docx_List[str]) -> docx_Dict[str, docx_Any]:
    """Find the physical source row for an extracted result row.

    This returns a row selector such as ``Sheet1!135`` or ``t0-r134``. The front
    end can use that selector directly instead of guessing from individual cell
    values. Low-confidence matches deliberately return an empty selector.
    """
    if not isinstance(row, dict):
        return {'selector': '', 'confidence': 0}
    pairs: docx_List[docx_Dict[str, docx_Any]] = []
    for idx, col in enumerate(columns or list(row.keys())):
        value = row.get(col, '')
        if value is None:
            continue
        text = str(value).strip()
        if not text or text in {'—', '-'}:
            continue
        pairs.append({'field': str(col), 'value': text, 'col_index': idx})
    if not pairs:
        return {'selector': '', 'confidence': 0}
    source_rows = docx__trace_source_rows_from_index(cell_index)
    if not source_rows:
        return {'selector': '', 'confidence': 0}
    best: docx_Dict[str, docx_Any] | None = None
    best_score = -1
    second_score = -1
    best_details: docx_Dict[str, docx_Any] = {}
    for source_row in source_rows:
        score, details = docx__trace_score_source_row_for_result_row(source_row, pairs)
        if score > best_score:
            second_score = best_score
            best_score = score
            best = source_row
            best_details = details
        elif score > second_score:
            second_score = score
    if not best:
        return {'selector': '', 'confidence': 0}
    strong_pair_count = sum((1 for p in pairs if not docx__trace_is_weak_locator_value(p.get('value'))))
    threshold = 95 if strong_pair_count >= 2 else 70
    if best_score < threshold:
        return {'selector': '', 'confidence': int(best_score)}
    if second_score >= 0 and best_score - second_score < 18:
        return {'selector': '', 'confidence': int(best_score), 'ambiguous': True}
    return {'selector': str(best.get('selector') or ''), 'confidence': int(best_score), 'match_details': best_details}

def docx__trace_append_item(items: docx_List[docx_Dict[str, docx_Any]], item: docx_Dict[str, docx_Any]) -> None:
    if docx__trace_item_limit_reached(items):
        return
    value = docx__trace_clip(item.get('value', ''), 1000)
    quote = docx__trace_clip(item.get('quote', ''), 1500)
    search_text = docx__trace_clip(item.get('search_text') or quote or value, 1500)
    if not value and (not search_text):
        return
    safe_item = {
        'id': item.get('id') or f'trace-{len(items)}',
        'field': docx__trace_clip(item.get('field', ''), 300),
        'value': value,
        'quote': quote,
        'search_text': search_text,
        'source_file': docx__trace_clip(item.get('source_file', ''), 500),
        'source_selector': docx__trace_clip(item.get('source_selector', ''), 500),
        'source_row_selector': docx__trace_clip(item.get('source_row_selector', ''), 500),
        'source_block': docx__trace_clip(item.get('source_block', ''), 500),
        'source_context': docx__trace_clip(item.get('source_context', ''), 1500),
    }
    for score_key in ['source_row_confidence', 'source_block_confidence']:
        if score_key in item:
            safe_item[score_key] = item.get(score_key)
    for optional_key in ['row_index', 'col_index', 'task_id', 'row_label', 'row_context', 'field_context']:
        if optional_key in item:
            safe_item[optional_key] = docx__trace_clip(item.get(optional_key, ''), 1000) if optional_key in {'row_label', 'row_context', 'field_context'} else item.get(optional_key)
    items.append(safe_item)

def docx_build_trace_items_for_result(result_data: docx_Dict[str, docx_Any], source_filename: str, cell_index: docx_Dict[str, str]) -> docx_List[docx_Dict[str, docx_Any]]:
    items: docx_List[docx_Dict[str, docx_Any]] = []
    if not isinstance(result_data, dict):
        return items
    if isinstance(result_data.get('fields'), dict):
        for field_name, info in result_data.get('fields', {}).items():
            if isinstance(info, dict):
                value = info.get('value', '')
                quote = info.get('quote', '')
                item_source = info.get('source_file') or source_filename
            else:
                value = info
                quote = ''
                item_source = source_filename
            source_selector = docx__trace_find_selector(cell_index, value, row_context=quote, field_context=field_name)
            block_match = docx__trace_find_value_block_selector(cell_index, value, row_context=quote, field_context=field_name)
            docx__trace_append_item(items, {
                'id': f'field-{len(items)}', 'field': field_name, 'value': value, 'quote': quote,
                'search_text': quote or value, 'source_file': item_source, 'source_selector': source_selector,
                'source_block': block_match.get('selector', ''), 'source_block_confidence': block_match.get('confidence', 0),
                'source_context': block_match.get('text', '')
            })
    rows = result_data.get('rows') or result_data.get('preview_rows') or []
    if isinstance(rows, list) and rows:
        columns = result_data.get('columns') or result_data.get('template_headers') or []
        if not columns:
            seen: docx_List[str] = []
            for row in rows:
                if isinstance(row, dict):
                    for key in row.keys():
                        if key not in seen:
                            seen.append(key)
            columns = seen
        for row_idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            row_match = docx__trace_find_row_selector(cell_index, row, columns)
            block_match = docx__trace_find_block_for_result_row(cell_index, row, columns)
            source_row_selector = str(row_match.get('selector') or '')
            source_row_confidence = row_match.get('confidence', 0)
            source_block = str(block_match.get('selector') or '')
            source_block_confidence = block_match.get('confidence', 0)
            source_context = block_match.get('text', '')
            row_label = ''
            for label_key in columns:
                if any((k in str(label_key) for k in ['城市', '地区', '名称', '姓名', '公司', '机构', '项目', '对象'])):
                    row_label = str(row.get(label_key, '') or '').strip()
                    if row_label:
                        break
            if not row_label and columns:
                row_label = str(row.get(columns[0], '') or '').strip()
            row_context_parts = []
            if row_label:
                row_context_parts.append(row_label)
            for context_col in columns[:8]:
                context_val = str(row.get(context_col, '') or '').strip()
                if context_val and context_val not in row_context_parts:
                    row_context_parts.append(context_val)
            row_context = ' '.join(row_context_parts[:8])
            for col_idx, col in enumerate(columns):
                value = row.get(col, '')
                if value is None or str(value).strip() == '':
                    continue
                source_selector = docx__trace_find_selector(cell_index, value, row_context=row_context, field_context=col, row_label=row_label, col_index=col_idx)
                item_block = block_match if source_block else docx__trace_find_value_block_selector(cell_index, value, row_context=row_context, field_context=col, row_label=row_label)
                docx__trace_append_item(items, {
                    'id': f'r{row_idx}-c{col_idx}', 'field': col, 'value': value, 'quote': '', 'search_text': value,
                    'source_file': source_filename, 'source_selector': source_selector,
                    'source_row_selector': source_row_selector, 'source_row_confidence': source_row_confidence,
                    'source_block': item_block.get('selector', ''), 'source_block_confidence': item_block.get('confidence', 0),
                    'source_context': item_block.get('text', source_context),
                    'row_index': row_idx, 'col_index': col_idx, 'row_label': row_label,
                    'row_context': row_context, 'field_context': col
                })
                if docx__trace_item_limit_reached(items):
                    break
            if docx__trace_item_limit_reached(items):
                break
    return items

def docx__repair_rounded_numeric_values_from_source(final_result: docx_Dict[str, docx_Any], cell_index: docx_Dict[str, docx_Any]) -> docx_Dict[str, docx_Any]:
    """Conservatively restore rounded numeric values from the matched source block.

    This does not invent missing fields and does not change identity/date/id fields.
    A value is repaired only when the current extracted number is absent from the
    matched source block and a unique source number is extremely close (<= 0.2%).
    The rule is intentionally narrow so existing extraction behavior is preserved.
    """
    if not isinstance(final_result, dict) or final_result.get('mode') != 'rows':
        return final_result
    rows = [row for row in (final_result.get('rows') or []) if isinstance(row, dict)]
    if not rows or not isinstance(cell_index, dict):
        return final_result
    columns = [str(x).strip() for x in (final_result.get('columns') or docx_union_row_columns(rows)) if str(x).strip()]
    if not columns:
        return final_result

    numeric_re = docx_re.compile(r'[-+]?\d[\d,，]*(?:\.\d+)?%?')
    skip_field_re = docx_re.compile(r'日期|时间|年份|年度|编码|编号|序号|ID|id|邮编|电话|手机|身份证|代码')
    repairs: docx_List[docx_Dict[str, docx_Any]] = []

    def parse_number(value: docx_Any):
        text = str(value if value is not None else '').strip().replace('，', ',').replace(' ', '')
        if not docx_re.fullmatch(r'[-+]?\d[\d,]*(?:\.\d+)?%?', text):
            return None
        is_percent = text.endswith('%')
        raw = text[:-1] if is_percent else text
        try:
            number = float(raw.replace(',', ''))
        except Exception:
            return None
        return {'number': number, 'percent': is_percent, 'text': text}

    for row_index, row in enumerate(rows):
        block = docx__trace_find_block_for_result_row(cell_index, row, columns)
        if not block or block.get('ambiguous') or int(block.get('confidence') or 0) < 82:
            continue
        source_text = str(block.get('text') or '')
        if not source_text:
            continue
        candidates = []
        for token in numeric_re.findall(source_text):
            parsed = parse_number(token)
            if parsed is not None:
                parsed['source_text'] = token
                candidates.append(parsed)
        if not candidates:
            continue

        for field in columns:
            if docx__trace_is_identity_field_name(field) or skip_field_re.search(str(field or '')):
                continue
            current_text = str(row.get(field, '') if row.get(field, '') is not None else '').strip()
            current = parse_number(current_text)
            if current is None:
                continue
            # Short small numbers are too ambiguous for automatic correction.
            digits_only = docx_re.sub(r'\D', '', current_text)
            if len(digits_only) < 3 and abs(current['number']) < 100:
                continue
            if docx__trace_text_contains_value(source_text, current_text):
                continue

            scored = []
            for candidate in candidates:
                # Do not silently turn a plain number into a percentage or vice versa.
                if bool(candidate['percent']) != bool(current['percent']):
                    continue
                denom = max(abs(current['number']), abs(candidate['number']), 1.0)
                rel_diff = abs(candidate['number'] - current['number']) / denom
                if rel_diff <= 0.002:
                    scored.append((rel_diff, candidate))
            if not scored:
                continue
            scored.sort(key=lambda x: x[0])
            best_diff, best = scored[0]
            if len(scored) > 1 and abs(scored[1][0] - best_diff) < 1e-9:
                continue
            replacement = str(best['source_text']).replace('，', ',').replace(',', '').strip()
            if replacement == current_text:
                continue
            row[field] = replacement
            repairs.append({
                'row_index': row_index,
                'field': field,
                'before': current_text,
                'after': replacement,
                'source_block': block.get('selector', ''),
                'confidence': int(block.get('confidence') or 0),
            })

    if repairs:
        final_result['rows'] = rows
        final_result['numeric_source_repair'] = {'applied': True, 'count': len(repairs), 'items': repairs[:100]}
        docx__refresh_rows_metadata(final_result)
    else:
        final_result.setdefault('numeric_source_repair', {'applied': False, 'count': 0})
    return final_result

def docx_attach_trace_bundle_to_result(final_result: docx_Dict[str, docx_Any], file_path: str, source_filename: str) -> docx_Dict[str, docx_Any]:
    if not isinstance(final_result, dict):
        return final_result
    try:
        source_doc = docx_build_source_trace_document(file_path, source_filename)
        cell_index = source_doc.get('cell_index', {}) or {}
        final_result = docx__repair_rounded_numeric_values_from_source(final_result, cell_index)
        final_result['source_document'] = {'file_name': source_filename, 'file_type': source_doc.get('type', ''), 'html': source_doc.get('html', '')}
        final_result['trace_items'] = docx_build_trace_items_for_result(final_result, source_filename, cell_index)
    except Exception as exc:
        final_result['source_document'] = {'file_name': source_filename, 'file_type': docx_os.path.splitext(str(file_path).lower())[1].lstrip('.'), 'html': f'<div class="trace-source-document"><p>Could not locate the source: {docx__trace_escape(exc)}</p></div>'}
        final_result['trace_items'] = []
    return final_result
docx_TABLE_FORMAT_FONT_NAMES = ['微软雅黑', 'Microsoft YaHei', '黑体', 'SimHei', '宋体', 'SimSun', '仿宋', 'FangSong', '楷体', 'KaiTi', '等线', 'Arial', 'Calibri', 'Times New Roman', '华文宋体', '华文黑体', '华文仿宋', '华文楷体']
docx_TABLE_FORMAT_CHINESE_SIZE_MAP = {'初号': 42, '小初': 36, '一号': 26, '小一': 24, '二号': 22, '小二': 18, '三号': 16, '小三': 15, '四号': 14, '小四': 12, '五号': 10.5, '小五': 9, '六号': 7.5, '小六': 6.5, '七号': 5.5, '八号': 5}

docx__contains_table_format_intent = excel__contains_table_format_intent  # shared identical helper

def docx__format_clause_targets_title_only(clause: str) -> bool:
    text = docx_re.sub('\\s+', '', str(clause or ''))
    if '标题' not in text:
        return False
    return not any((word in text for word in ['表头', '标题行', '首行', '字段名', '列名']))

docx__parse_table_style_clause = excel__parse_table_style_clause  # shared identical helper

docx__normalize_table_format_style_for_target = excel__normalize_table_format_style_for_target  # shared identical helper

def docx_parse_table_format_instructions(user_requirement: str) -> docx_Dict[str, docx_Any]:
    text = str(user_requirement or '').strip()
    config: docx_Dict[str, docx_Any] = {'enabled': False, 'rules': [], 'auto_fit': False, 'source': text}
    if not docx__contains_table_format_intent(text):
        return config
    clauses = [c.strip() for c in docx_re.split('[，,；;\\n]+', text) if c.strip()]
    if not clauses:
        clauses = [text]
    for clause in clauses:
        if not docx__contains_table_format_intent(clause):
            continue
        normalized_clause = clause.replace(' ', '')
        if docx__format_clause_targets_title_only(clause):
            target = 'title'
        elif any((k in normalized_clause for k in ['表头', '标题行', '首行', '字段名', '列名'])):
            target = 'header'
        elif any((k in normalized_clause for k in ['数字', '数值', '金额', '数量'])):
            target = 'numeric'
        elif any((k in normalized_clause for k in ['数据', '正文', '内容', '数据区'])):
            target = 'data'
        elif any((k in normalized_clause for k in ['全表', '全部', '所有', '整表'])):
            target = 'all'
        else:
            target = ''
        style = docx__parse_table_style_clause(clause)
        if target == 'title':
            if style:
                config.setdefault('title_style', {}).update(style)
                config['enabled'] = True
            continue
        if not target:
            continue
        style = docx__normalize_table_format_style_for_target(target, style, clause)
        if style:
            config['rules'].append({'target': target, 'style': style, 'text': clause})
            config['enabled'] = True
        if any((k in normalized_clause for k in ['自适应', '自动列宽', '列宽自适应', '适应列宽', '自适应列宽'])):
            config['auto_fit'] = True
            config['enabled'] = True
    return config

docx__is_effective_table_format_config = excel__is_effective_table_format_config  # shared identical helper

def docx__is_numeric_cell_value(value: docx_Any) -> bool:
    if isinstance(value, (int, float)) and (not isinstance(value, bool)):
        return True
    text = str(value or '').strip()
    if not text:
        return False
    text = text.replace(',', '').replace('，', '')
    return bool(docx_re.fullmatch('[-+]?\\d+(?:\\.\\d+)?%?', text))

docx__table_cell_has_value = excel__table_cell_has_value  # shared identical helper

docx__is_chinese_font_name = excel__is_chinese_font_name  # shared identical helper

docx__build_forced_openpyxl_font = excel__build_forced_openpyxl_font  # shared identical helper

docx__apply_openpyxl_style_to_cell = excel__apply_openpyxl_style_to_cell  # shared identical helper

def docx__iter_target_cells_for_table_format(ws, target: str, header_row_index: int):
    max_row = ws.max_row or 0
    max_col = ws.max_column or 0
    header_row = header_row_index if header_row_index and header_row_index > 0 else 1
    if target == 'header':
        rows = range(header_row, min(header_row, max_row) + 1)
    elif target == 'data':
        rows = range(min(header_row + 1, max_row + 1), max_row + 1)
    elif target == 'numeric':
        rows = range(min(header_row + 1, max_row + 1), max_row + 1)
    else:
        rows = range(1, max_row + 1)
    for row_idx in rows:
        for col_idx in range(1, max_col + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            if target == 'numeric' and (not docx__is_numeric_cell_value(cell.value)):
                continue
            if not docx__table_cell_has_value(cell):
                continue
            yield cell

def docx__auto_fit_worksheet_columns(ws) -> docx_Dict[str, docx_Any]:
    adjusted = 0
    try:
        from openpyxl.utils import get_column_letter
        max_row = ws.max_row or 0
        max_col = ws.max_column or 0
        for col_idx in range(1, max_col + 1):
            max_units = 0
            for row_idx in range(1, max_row + 1):
                value = ws.cell(row=row_idx, column=col_idx).value
                if value is None:
                    continue
                text = str(value)
                units = sum((2 if ord(ch) > 127 else 1 for ch in text))
                max_units = max(max_units, units)
            if max_units <= 0:
                continue
            letter = get_column_letter(col_idx)
            width = min(max(max_units + 3, 8), 60)
            ws.column_dimensions[letter].width = width
            ws.column_dimensions[letter].bestFit = True
            adjusted += 1
    except Exception as exc:
        return {'adjusted_columns': adjusted, 'error': str(exc)}
    return {'adjusted_columns': adjusted}

def docx_apply_table_format_instructions_to_workbook(wb, user_requirement: str='', format_config: docx_Dict[str, docx_Any]=None, header_row_index: int=None, sheet_name: str='') -> docx_Dict[str, docx_Any]:
    config = format_config if docx__is_effective_table_format_config(format_config) else docx_parse_table_format_instructions(user_requirement)
    if not docx__is_effective_table_format_config(config):
        return {'applied': False, 'reason': 'no table format instructions'}
    sheet_names = []
    if sheet_name and sheet_name in wb.sheetnames:
        sheet_names = [sheet_name]
    elif wb.sheetnames:
        sheet_names = [wb.sheetnames[0]]
    applied_cells = 0
    auto_fit_result = {}
    for current_sheet in sheet_names:
        ws = wb[current_sheet]
        header_row = header_row_index if isinstance(header_row_index, int) and header_row_index > 0 else 1
        for rule in config.get('rules', []):
            target = rule.get('target') or 'data'
            style = rule.get('style') or {}
            for cell in docx__iter_target_cells_for_table_format(ws, target, header_row):
                if docx__apply_openpyxl_style_to_cell(cell, style):
                    applied_cells += 1
        if config.get('auto_fit'):
            auto_fit_result[current_sheet] = docx__auto_fit_worksheet_columns(ws)
    return {'applied': True, 'applied_cells': applied_cells, 'auto_fit': bool(config.get('auto_fit')), 'auto_fit_result': auto_fit_result, 'rules': config.get('rules', [])}

def docx_save_dataframe_to_excel_with_format(df: docx_pd.DataFrame, output_path: str, user_requirement: str='', format_config: docx_Dict[str, docx_Any]=None) -> docx_Dict[str, docx_Any]:
    df.to_excel(output_path, index=False)
    wb = docx_openpyxl.load_workbook(output_path)
    try:
        result = docx_apply_table_format_instructions_to_workbook(wb, user_requirement=user_requirement, format_config=format_config, header_row_index=1, sheet_name=wb.sheetnames[0] if wb.sheetnames else '')
        wb.save(output_path)
        return result
    finally:
        wb.close()

def docx_parse_llm_json(raw_text: str) -> docx_JsonType:
    if raw_text is None:
        raise ValueError('The model returned no data.')
    text = str(raw_text).replace('\ufeff', '').replace('\u200b', '').strip()
    if not text:
        raise ValueError('The model returned an empty string.')

    def _cleanup(s: str) -> str:
        s = s.strip()
        s = docx_re.sub('^```json\\s*', '', s, flags=docx_re.I)
        s = docx_re.sub('^```\\s*', '', s, flags=docx_re.I)
        s = docx_re.sub('\\s*```$', '', s)
        s = s.replace('：', ':').replace('，', ',')
        s = s.replace('\ufeff', '').replace('\u200b', '')
        s = docx_re.sub(',(\\s*[}\\]])', '\\1', s)
        return s.strip()
    candidates: docx_List[str] = [text]
    fenced = docx_re.search('```json\\s*(.*?)\\s*```', text, flags=docx_re.S | docx_re.I)
    if fenced:
        candidates.append(_cleanup(fenced.group(1)))
    obj_start = text.find('{')
    if obj_start != -1:
        candidates.append(_cleanup(text[obj_start:]))
    arr_start = text.find('[')
    if arr_start != -1:
        candidates.append(_cleanup(text[arr_start:]))
    for candidate in candidates:
        try:
            data = docx_json.loads(_cleanup(candidate))
            if isinstance(data, (dict, list)):
                return data
        except Exception:
            continue
    raise ValueError('Could not parse JSON from the model response.')

def docx_build_enhanced_requirement(user_requirement: str) -> str:
    base_requirement = str(user_requirement or '').strip() or '请智能提取文档中的核心实体要素'
    return f'\n【用户要求】\n{base_requirement}\n\n【最高优先级：先满足用户要求，并保持稳定完整】\n1. 先根据用户要求在目标文件原文中做筛选，再从筛选后的内容里提取并输出。\n2. 如果用户要求包含日期、时间、期间、范围、地区、对象等过滤条件，必须先过滤，不允许输出不满足条件的内容。\n3. 同一份原文、同一份用户要求，重复运行时必须输出相同的记录粒度、字段名和记录数量。\n4. 凡是满足用户要求且属于同一类抽取对象的信息，都必须全部输出；不要有时多抽、有时少抽。\n5. 不要自由发挥、不要总结、不要推断原文没有明确写出的事实；只能抽取原文直接出现或可由同一段/同一表格行明确对应的信息。\n\n【先确定“记录单位”，再抽取】\n1. 记录单位必须稳定：优先按原文中可重复出现的最小对象拆行，例如“每个人/每个地区/每个日期/每个项目/每个机构/每个指标/每个表格数据行”。\n2. 一旦确定记录单位，必须遍历全文，把所有同类且满足用户要求的记录都输出；不要只输出样例、前几条、重点条目。\n3. 如果原文是 Word 表格，通常一行就是一条记录；若一行包含多个指标，可按“行对象 + 指标”拆成多条稳定记录。\n4. 如果原文是段落列表，按每个编号、项目符号、自然段中的独立对象拆成稳定记录。\n5. 除非全文确实只有一个对象，否则不要返回单个 JSON 对象。\n\n【字段稳定规则】\n1. 优先返回 JSON 数组，每条记录都是一个对象。\n2. 同一批记录必须使用完全一致的字段名；不要第一条叫“地区”、第二条叫“城市”。\n3. 字段必须原子化，不要把多个维度拼成一个长字段名。\n4. 每条记录尽量包含 quote 字段，quote 填与该记录直接对应的原文短句或表格行内容，便于定位核对。\n5. 缺失字段填空字符串；不要因为某字段缺失而省略该记录。\n\n【输出格式硬性要求】\n1. 只输出合法 JSON，不要解释文字、前言、备注、Markdown、代码块标记。\n2. 优先输出 JSON 数组；即使只有 1 条记录，也返回只含 1 个对象的数组。\n3. 如果文档天然就是单对象说明且无法拆成多条记录，才允许返回 JSON 对象；对象字段值必须形如 {{"value": "", "quote": ""}}。\n'

def docx_build_template_guided_requirement(user_requirement: str, template_headers: docx_List[str], template_header_to_standard: docx_Dict[str, str]=None) -> str:
    template_headers = [str(x).strip() for x in template_headers or [] if str(x).strip()]
    template_header_to_standard = template_header_to_standard or {}
    if not template_headers:
        return docx_build_enhanced_requirement(user_requirement)
    example_one = {h: '示例值' if i == 0 else '' for i, h in enumerate(template_headers[:min(6, len(template_headers))])}
    example_two = {h: '另一条示例值' if i == 0 else '' for i, h in enumerate(template_headers[:min(6, len(template_headers))])}
    base_requirement = str(user_requirement or '').strip() or '请智能提取文档中的核心实体要素'
    return f'\n【用户要求】\n{base_requirement}\n\n【最高优先级：先筛选，再按模板稳定填充】\n1. 先理解用户要求，再理解 Excel/Word 模板表头。\n2. 必须先根据用户要求在目标文件中筛选符合条件的内容，再把筛选后的内容映射到模板表头。\n3. 如果用户要求包含日期范围、时间条件、地区条件、对象条件等过滤要求，必须先过滤，后抽取，后写入。\n4. 模板只是输出结构，不得覆盖或放宽用户要求。\n5. 同一份原文、同一份模板、同一份用户要求，重复运行时必须输出相同的记录粒度和记录数量。\n\n【模板表头】\n{docx_json.dumps(template_headers, ensure_ascii=False)}\n\n【模板表头语义归一映射】\n{docx_json.dumps(template_header_to_standard, ensure_ascii=False)}\n\n【稳定抽取步骤】\n1. 先确定“记录单位”：优先按 Word 表格数据行、段落中的编号条目、项目、地区、日期、机构、人员、指标等重复对象拆行。\n2. 遍历全文/全部表格，输出所有满足用户要求且能映射到模板的记录；不要只输出样例、前几条、重点条目。\n3. 如果目标文件包含多个对象、多个地区、多个日期、多个项目、多个条目，必须拆成多行。\n4. 如果一条源记录能映射出多个模板字段，应放在同一个 JSON 对象中，不要拆散。\n5. 如果一个源行/段落包含多个并列指标，而模板是指标型结构，则按“源对象 + 指标”稳定拆成多条。\n\n【输出规则】\n1. 只能返回合法 JSON，不要解释文字，不要 Markdown，不要代码块。\n2. 必须优先输出 JSON 数组；数组中的每个对象代表模板中的一行记录。\n3. 每个对象的 key 必须尽量直接使用模板表头原名；不要新增无关字段、不要改名。\n4. 即使只提取到单条记录，也返回只含 1 个对象的 JSON 数组。\n5. 如果某个字段找不到，填空字符串；不要因为字段缺失删除整条记录。\n6. 如果某条记录不满足用户筛选条件，即使它能匹配模板，也禁止输出。\n7. 不要合并不同日期、不同地区、不同对象、不同项目的数据。\n\n【输出示例】\n{docx_json.dumps([example_one, example_two], ensure_ascii=False, indent=2)}\n'

def docx_build_text_document_extraction_requirement(user_requirement: str, template_headers: docx_List[str], template_header_to_standard: docx_Dict[str, str]=None) -> str:
    template_headers = [str(x).strip() for x in template_headers or [] if str(x).strip()]
    template_header_to_standard = template_header_to_standard or {}
    header_hint = docx_json.dumps(template_headers, ensure_ascii=False) if template_headers else '[]'
    header_map_hint = docx_json.dumps(template_header_to_standard, ensure_ascii=False) if template_header_to_standard else '{}'
    base_requirement = str(user_requirement or '').strip() or '请智能提取文档中的核心实体要素'
    return f'\n【用户要求】\n{base_requirement}\n\n【最高优先级：先完整抽取候选记录，再由程序做最终过滤】\n1. 本轮首要任务是尽量完整提取原文中所有可能相关的结构化候选记录，保持记录数量稳定。\n2. 不要因为日期范围、地区范围、关键词范围等筛选条件而提前丢弃边界不明确的记录；后续程序会统一过滤。\n3. 但如果某条内容明显与用户要求冲突，可以不输出。\n4. 同一份原文、同一份模板、同一份用户要求，重复运行时必须输出相同的记录粒度和候选记录数量。\n\n【稳定抽取策略】\n1. 先确定“记录单位”：Word 表格通常一行一条；列表通常一个编号/项目符号一条；段落中多个并列对象要拆成多条。\n2. 一旦确定记录单位，必须遍历全文和全部表格，把同类候选记录全部输出；不要只输出样例、前几条、重点条目。\n3. 如果原文存在日期、时间、地区、对象、指标等信息，请尽量显式拆成独立字段，尤其优先保留“日期”字段，即使模板里没有该列也尽量输出，便于后续程序过滤。\n4. 不要写总结性长段落，不要把多条记录揉成一条。\n5. 缺失字段填空字符串；不要因为某字段缺失而省略候选记录。\n\n【数值忠实规则】\n1. 数值必须逐字忠实于原文：保留原始小数精度，不得四舍五入、取整、估算、改写或自行换算单位。\n2. 原文是 53,926.71 就不得输出 53900；原文是 3,914.0 就不得自行改成其他近似值。\n3. 模板表头包含单位时，按原文对应单位提取数值；除非用户明确要求换算，否则禁止单位换算。\n4. 无法在同一条记录对应的原文段落/表格行中确认的数值宁可留空，也不要猜测。\n\n【模板表头】\n{header_hint}\n\n【模板表头语义归一映射】\n{header_map_hint}\n\n【输出规则】\n1. 只返回合法 JSON。\n2. 必须优先返回 JSON 数组；即使只有 1 条记录，也返回只含 1 个对象的数组。\n3. 每条记录尽量使用清晰、原子化、稳定一致的字段名；有模板时优先使用模板表头原名。\n4. 如果某个字段找不到，填空字符串。\n5. 不要输出解释文字、Markdown、代码块。\n'

def docx_safe_llm_json_call(virtual_filename: str, engine_name: str, prompt: str) -> docx_JsonType:
    if not virtual_filename or not docx_os.path.exists(str(virtual_filename)):
        raise ValueError('safe_llm_json_call requires a real existing file path')
    raw = docx_analyze_document(virtual_filename, engine=engine_name, user_requirement=prompt)
    return docx_parse_llm_json(raw)

def docx_is_conflicting_label_match(left_label: str, right_label: str) -> bool:
    left = str(left_label).strip()
    right = str(right_label).strip()
    if not left or not right:
        return False
    nl = docx_normalize_label(left)
    nr = docx_normalize_label(right)
    if nl == nr:
        return False
    ratio_markers = ['占比', '比例', '比率', '率', '百分比']
    if any((x in left for x in ratio_markers)) != any((x in right for x in ratio_markers)):
        return True
    return False

def docx_classify_labels_by_ai(candidate_labels: docx_List[str], target_labels: docx_List[str], engine_name: str) -> docx_Dict[str, str]:
    left = [str(x).strip() for x in candidate_labels if str(x).strip()]
    right = [str(x).strip() for x in target_labels if str(x).strip()]
    if not left or not right:
        return {}
    prompt = f'\n你是一个字段语义归类助手。\n\n待匹配标签列表：\n{docx_json.dumps(left, ensure_ascii=False)}\n\n可选目标字段列表：\n{docx_json.dumps(right, ensure_ascii=False)}\n\n请把每个待匹配标签映射到最合适的目标字段。\n要求：\n1. 只返回 JSON 对象\n2. 键是待匹配标签，值是目标字段列表中最合适的一个字段名\n3. 如果找不到合适匹配，返回空字符串\n4. 必须优先按语义判断同类词、近义词、业务等价表达，而不是仅按字面相似\n5. 目标字段必须从可选目标字段列表中选择，不能编造新字段\n'
    try:
        parsed = docx_safe_llm_json_call('generic_label_mapping.txt', engine_name, prompt)
        if isinstance(parsed, dict):
            out: docx_Dict[str, str] = {}
            for k in left:
                v = str(parsed.get(k, '')).strip()
                out[k] = v if v in right else ''
            return out
    except Exception:
        pass
    normalized_targets = {docx_normalize_label(x): x for x in right}
    out: docx_Dict[str, str] = {}
    for item in left:
        n_item = docx_normalize_label(item)
        if n_item in normalized_targets:
            out[item] = normalized_targets[n_item]
            continue
        match = ''
        for n_target, raw_target in normalized_targets.items():
            if n_item and (n_item in n_target or n_target in n_item):
                match = raw_target
                break
        out[item] = match
    return out

def docx_smart_match_labels(candidate_labels: docx_List[str], target_labels: docx_List[str], engine_name: str) -> docx_Dict[str, str]:
    left = [str(x).strip() for x in candidate_labels if str(x).strip()]
    right = [str(x).strip() for x in target_labels if str(x).strip()]
    if not left or not right:
        return {}
    result: docx_Dict[str, str] = {}
    used_right = set()

    def _score_pair(src: str, tgt: str) -> int:
        ns = docx_normalize_label(src)
        nt = docx_normalize_label(tgt)
        if not ns or not nt:
            return -10 ** 9
        if docx_is_conflicting_label_match(src, tgt):
            return -10 ** 6
        score = 0
        if ns == nt:
            score += 1000
        if ns in nt or nt in ns:
            score += 300 - abs(len(ns) - len(nt))
        overlap = len(set(docx_re.findall('[A-Za-z0-9一-鿿]+', src)) & set(docx_re.findall('[A-Za-z0-9一-鿿]+', tgt)))
        score += overlap * 30
        return score
    MIN_CONFIDENT_SCORE = 600
    MIN_SCORE_GAP = 120
    for l in left:
        scored: docx_List[docx_Tuple[str, int]] = []
        for r in right:
            if r in used_right:
                continue
            scored.append((r, _score_pair(l, r)))
        if not scored:
            result[l] = ''
            continue
        scored.sort(key=lambda x: x[1], reverse=True)
        best, best_score = scored[0]
        second_score = scored[1][1] if len(scored) > 1 else -10 ** 9
        if best and best_score >= MIN_CONFIDENT_SCORE and (best_score - second_score >= MIN_SCORE_GAP):
            result[l] = best
            used_right.add(best)
        else:
            result[l] = ''
    remaining_left = [l for l in left if not result.get(l)]
    remaining_right = [r for r in right if r not in used_right]
    if remaining_left and remaining_right:
        try:
            ai_map = docx_classify_labels_by_ai(remaining_left, remaining_right, engine_name)
            for l in remaining_left:
                v = str(ai_map.get(l, '')).strip()
                if not v or v not in remaining_right or docx_is_conflicting_label_match(l, v):
                    result[l] = ''
                    continue
                result[l] = v
                used_right.add(v)
        except Exception:
            for l in remaining_left:
                result[l] = ''
    return result

def docx__extract_requirement_filters(user_requirement: str) -> docx_Dict[str, docx_Any]:
    text = str(user_requirement or '').strip()
    filters: docx_Dict[str, docx_Any] = {'date_range': None, 'include_keywords': [], 'exclude_keywords': [], 'exact_datetimes': [], 'cities': []}
    dt_matches = docx_re.findall('20\\d{2}[/-]\\d{1,2}[/-]\\d{1,2}(?:\\s+\\d{1,2}:\\d{1,2}:\\d{1,2}(?:\\.\\d+)?)?', text)
    for item in dt_matches:
        val = str(item).strip().replace('/', '-')
        if val and val not in filters['exact_datetimes']:
            filters['exact_datetimes'].append(val)
    city_matches = docx_re.findall('城市[：:]\\s*([A-Za-z0-9一-鿿·\\-]{2,30}(?:市|区|县|州|盟))', text)
    for item in city_matches:
        val = str(item).strip()
        if val and val not in filters['cities']:
            filters['cities'].append(val)
    date_matches = docx_re.findall('(20\\d{2})[/-](\\d{1,2})[/-](\\d{1,2})', text)
    if len(date_matches) >= 2:
        start = f'{date_matches[0][0]}-{int(date_matches[0][1]):02d}-{int(date_matches[0][2]):02d}'
        end = f'{date_matches[1][0]}-{int(date_matches[1][1]):02d}-{int(date_matches[1][2]):02d}'
        filters['date_range'] = {'start': start, 'end': end}
    include_match = docx_re.search('只(?:保留|填入|提取)?(.+?)(?:数据|记录)', text)
    if include_match:
        rough = docx_re.split('[、,，;；]\\s*', include_match.group(1).strip())
        filters['include_keywords'] = [x.strip() for x in rough if x.strip() and len(x.strip()) <= 20]
    exclude_match = docx_re.search('排除(.+?)(?:数据|记录|$)', text)
    if exclude_match:
        rough = docx_re.split('[、,，;；]\\s*', exclude_match.group(1).strip())
        filters['exclude_keywords'] = [x.strip() for x in rough if x.strip() and len(x.strip()) <= 20]
    return filters

def docx__normalize_requirement_date_text(value: docx_Any) -> str:
    text = str(value or '').strip()
    if not text:
        return ''
    text = text.replace('年', '-').replace('月', '-').replace('日', '')
    text = text.replace('/', '-').replace('.', '-')
    m = docx_re.search('(20\\d{2})-(\\d{1,2})-(\\d{1,2})', text)
    if not m:
        return ''
    return f'{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}'

def docx__row_date_candidates(row: docx_Dict[str, docx_Any]) -> docx_List[str]:
    candidates: docx_List[str] = []
    date_aliases = {docx_normalize_label(x) for x in ['日期', '时间', '报告日期', '统计日期', '发生日期', '监测时间', 'date', 'datetime']}
    for k, v in (row or {}).items():
        nk = docx_normalize_label(k)
        if nk in date_aliases or any((token in nk for token in ['日期', '时间', 'date'])):
            normalized = docx__normalize_requirement_date_text(v)
            if normalized:
                candidates.append(normalized)
        vs = str(v or '')
        for m in docx_re.findall('20\\d{2}[/-]\\d{1,2}[/-]\\d{1,2}(?:\\s+\\d{1,2}:\\d{1,2}:\\d{1,2}(?:\\.\\d+)?)?', vs):
            candidates.append(str(m).strip().replace('/', '-'))
    return list(dict.fromkeys(candidates))

def docx__row_text_blob(row: docx_Dict[str, docx_Any]) -> str:
    parts: docx_List[str] = []
    for k, v in (row or {}).items():
        ks = str(k or '').strip()
        vs = str(v or '').strip()
        if ks:
            parts.append(ks)
        if vs:
            parts.append(vs)
    return ' '.join(parts)

def docx_apply_requirement_filters(rows: docx_List[docx_Dict[str, docx_Any]], user_requirement: str) -> docx_Tuple[docx_List[docx_Dict[str, docx_Any]], docx_Dict[str, docx_Any]]:
    filters = docx__extract_requirement_filters(user_requirement)
    diagnostics: docx_Dict[str, docx_Any] = {'filters': filters, 'input_row_count': len(rows or []), 'output_row_count': len(rows or []), 'date_filtered': False}
    if not rows:
        return (rows, diagnostics)
    filtered = list(rows)
    req_dts = [str(x).strip() for x in filters.get('exact_datetimes', []) if str(x).strip()]
    if req_dts:
        kept: docx_List[docx_Dict[str, docx_Any]] = []
        for row in filtered:
            blob = docx__row_text_blob(row).replace('/', '-')
            if any((req_dt in blob for req_dt in req_dts)):
                kept.append(row)
        filtered = kept
        diagnostics['exact_datetime_filtered'] = True
    cities = [str(x).strip() for x in filters.get('cities', []) if str(x).strip()]
    if cities:
        kept = []
        for row in filtered:
            row_city = str(row.get('城市', '') or row.get('地区', '')).strip()
            blob = docx__row_text_blob(row)
            if any((city == row_city or city in blob for city in cities)):
                kept.append(row)
        filtered = kept
        diagnostics['city_filtered'] = True
    date_range = filters.get('date_range')
    if date_range and date_range.get('start') and date_range.get('end'):
        start_dt = docx_datetime.strptime(date_range['start'], '%Y-%m-%d')
        end_dt = docx_datetime.strptime(date_range['end'], '%Y-%m-%d')
        kept = []
        for row in filtered:
            candidates = docx__row_date_candidates(row)
            if not candidates:
                kept.append(row)
                continue
            keep = False
            for val in candidates:
                pure = docx__normalize_requirement_date_text(val)
                if not pure:
                    continue
                try:
                    dt = docx_datetime.strptime(pure, '%Y-%m-%d')
                except Exception:
                    continue
                if start_dt <= dt <= end_dt:
                    keep = True
                    break
            if keep:
                kept.append(row)
        filtered = kept
        diagnostics['date_filtered'] = True
    include_keywords = [x for x in filters.get('include_keywords', []) if x]
    if include_keywords:
        kept = []
        for row in filtered:
            blob = docx__row_text_blob(row)
            if any((keyword in blob for keyword in include_keywords)):
                kept.append(row)
        if kept:
            filtered = kept
    exclude_keywords = [x for x in filters.get('exclude_keywords', []) if x]
    if exclude_keywords:
        kept = []
        for row in filtered:
            blob = docx__row_text_blob(row)
            if not any((keyword in blob for keyword in exclude_keywords)):
                kept.append(row)
        filtered = kept
    diagnostics['output_row_count'] = len(filtered)
    return (filtered, diagnostics)

docx__sheet_row_values = excel__sheet_row_values  # shared identical helper

def docx__pick_best_header_index(raw_rows: docx_List[docx_Tuple[docx_Any, ...]]) -> int | None:
    if not raw_rows:
        return None
    best_header_idx = None
    best_score = -10 ** 9
    scan_limit = docx__effective_scan_limit(len(raw_rows), docx_EXCEL_HEADER_SCAN_LIMIT)

    def _is_numeric_like(text: str) -> bool:
        return bool(docx_re.fullmatch('[0-9.\\-/%]+', str(text or '').strip()))
    for idx in range(scan_limit):
        row = [str(x).strip() if x is not None else '' for x in raw_rows[idx]]
        non_empty_cells = [x for x in row if x]
        non_empty = len(non_empty_cells)
        if non_empty < 2:
            continue
        score = non_empty * 10
        text_like = sum((1 for x in non_empty_cells if not _is_numeric_like(x)))
        numeric_like = sum((1 for x in non_empty_cells if _is_numeric_like(x)))
        score += text_like * 8
        score -= numeric_like * 5
        row_join = ' '.join(non_empty_cells)
        if len(non_empty_cells) <= 2 and len(row_join) > 20:
            score -= 30
        if any((k in row_join for k in ['数据来源', '导出时间', '统计时间', '说明', '备注'])):
            score -= 20
        next_row = raw_rows[idx + 1] if idx + 1 < len(raw_rows) else None
        if next_row:
            next_cells = [str(x).strip() if x is not None else '' for x in next_row]
            next_non_empty = [x for x in next_cells if x]
            next_numeric = sum((1 for x in next_non_empty if _is_numeric_like(x)))
            if next_numeric >= max(1, len(next_non_empty) // 2):
                score += 12
        if score > best_score:
            best_score = score
            best_header_idx = idx
    return best_header_idx if best_score > 0 else None

def docx_extract_excel_rows(file_path: str, max_rows: int=docx_EXCEL_MAX_ROWS) -> dict:
    wb = docx_openpyxl.load_workbook(file_path, data_only=True, read_only=False)
    try:
        all_rows: docx_List[docx_Dict[str, str]] = []
        columns_order: docx_List[str] = []
        sheet_summaries: docx_List[docx_Dict[str, docx_Any]] = []
        total_source_rows = 0
        truncated = False
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            raw_rows = docx__sheet_row_values(ws)
            if not raw_rows:
                sheet_summaries.append({'sheet_name': sheet_name, 'header_row_index': None, 'row_count': 0, 'source_row_count': 0, 'truncated': False})
                continue
            best_header_idx = docx__pick_best_header_index(raw_rows)
            if best_header_idx is None:
                sheet_summaries.append({'sheet_name': sheet_name, 'header_row_index': None, 'row_count': 0, 'source_row_count': 0, 'truncated': False})
                continue
            headers = [str(x).strip() if x is not None else '' for x in raw_rows[best_header_idx]]
            non_empty_headers = [h for h in headers if h]
            if not non_empty_headers:
                sheet_summaries.append({'sheet_name': sheet_name, 'header_row_index': best_header_idx + 1, 'row_count': 0, 'source_row_count': 0, 'truncated': False})
                continue
            row_count = 0
            source_data_rows = raw_rows[best_header_idx + 1:]
            total_source_rows += len(source_data_rows)
            if max_rows and max_rows > 0:
                data_rows = source_data_rows[:max_rows]
                sheet_truncated = len(source_data_rows) > max_rows
                truncated = truncated or sheet_truncated
            else:
                data_rows = source_data_rows
                sheet_truncated = False
            for row in data_rows:
                item: docx_Dict[str, str] = {}
                has_value = False
                for h, v in zip(headers, row):
                    if not h:
                        continue
                    item[h] = '' if v is None else str(v).strip()
                    if item[h] != '':
                        has_value = True
                    if h not in columns_order:
                        columns_order.append(h)
                if has_value:
                    all_rows.append(item)
                    row_count += 1
            sheet_summaries.append({'sheet_name': sheet_name, 'header_row_index': best_header_idx + 1, 'row_count': row_count, 'source_row_count': len(source_data_rows), 'truncated': sheet_truncated, 'headers': non_empty_headers})
        return {'mode': 'rows', 'columns': columns_order, 'rows': all_rows, 'preview_rows': all_rows[:docx_EXCEL_PREVIEW_ROWS], 'row_count': len(all_rows), 'source_row_count': total_source_rows, 'truncated': truncated, 'source_file_type': 'excel', 'sheet_count': len(wb.sheetnames), 'sheet_names': wb.sheetnames[:], 'sheets': sheet_summaries}
    finally:
        wb.close()

docx_detect_structured_rows = excel_detect_structured_rows  # shared identical helper

def docx_detect_field_mode(parsed_data: docx_JsonType, filename: str) -> dict:
    if not isinstance(parsed_data, dict):
        raise ValueError('Expected field data.')
    formatted_fields: docx_Dict[str, docx_Dict[str, str]] = {}
    for key, value_obj in parsed_data.items():
        safe_key = str(key).strip()
        if not safe_key:
            continue
        if isinstance(value_obj, dict):
            quote_text = str(value_obj.get('quote', '')).replace('"', "'").replace('\r', ' ').replace('\n', ' ')
            value_text = str(value_obj.get('value', ''))
            formatted_fields[safe_key] = {'value': value_text, 'quote': quote_text, 'source_file': filename}
        else:
            formatted_fields[safe_key] = {'value': str(value_obj), 'quote': '', 'source_file': filename}
    return {'mode': 'fields', 'fields': formatted_fields}

def docx_extract_template_headers_from_workbook(template_path: str) -> docx_Dict[str, docx_Any]:
    wb = docx_openpyxl.load_workbook(template_path, data_only=True, read_only=False)
    try:
        best_sheet_name = ''
        best_row_index = None
        best_headers: docx_List[str] = []
        best_score = 0
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            row_limit = docx__effective_scan_limit(ws.max_row, docx_TEMPLATE_HEADER_SCAN_LIMIT)
            for row_idx in range(1, row_limit + 1):
                headers = []
                non_empty = 0
                for col_idx in range(1, ws.max_column + 1):
                    val = ws.cell(row=row_idx, column=col_idx).value
                    text = str(val).strip() if val is not None else ''
                    headers.append(text)
                    if text:
                        non_empty += 1
                if non_empty >= 2 and non_empty > best_score:
                    best_sheet_name = sheet_name
                    best_row_index = row_idx
                    best_score = non_empty
                    best_headers = [h for h in headers if h]
        return {'sheet_name': best_sheet_name, 'row_index': best_row_index, 'headers': best_headers}
    finally:
        wb.close()

def docx_get_cached_template_metadata(template_path: str, engine_name: str) -> docx_Dict[str, docx_Any]:
    if not template_path or not docx_os.path.exists(template_path) or (not template_path.lower().endswith('.xlsx')):
        return {'row_index': None, 'headers': [], 'template_header_to_standard': {}}
    cache_key = docx__file_cache_key(template_path, 'headers_only')
    with docx__TEMPLATE_CACHE_LOCK:
        cached = docx__TEMPLATE_CACHE.get(cache_key)
        if cached:
            return {'row_index': cached.get('row_index'), 'headers': list(cached.get('headers', [])), 'template_header_to_standard': dict(cached.get('template_header_to_standard', {}))}
    template_info = docx_extract_template_headers_from_workbook(template_path)
    headers = docx_unique_non_empty(template_info.get('headers', []) or [])
    row_index = template_info.get('row_index')
    header_map = {h: h for h in headers}
    payload = {'row_index': row_index, 'headers': headers, 'template_header_to_standard': header_map}
    with docx__TEMPLATE_CACHE_LOCK:
        docx__TEMPLATE_CACHE[cache_key] = payload
    return {'row_index': row_index, 'headers': list(headers), 'template_header_to_standard': dict(header_map)}

docx_collect_placeholders_from_workbook = excel_collect_placeholders_from_workbook  # shared identical helper

def docx_replace_placeholders_in_workbook(wb, flat_data: dict, engine_name: str, target_sheet_name: str='') -> docx_Dict[str, docx_Any]:
    replaced = 0
    pattern = docx_re.compile('\\{([^{}]+)\\}')
    sheet_names = [target_sheet_name] if target_sheet_name and target_sheet_name in wb.sheetnames else wb.sheetnames[:]
    placeholder_names: docx_List[str] = []
    cell_hits: docx_List[docx_Tuple[docx_Any, str]] = []
    for sheet_name in sheet_names:
        ws = wb[sheet_name]
        for row in ws.iter_rows():
            for cell in row:
                if cell.value and isinstance(cell.value, str):
                    hits = pattern.findall(cell.value)
                    if hits:
                        cell_hits.append((cell, cell.value))
                        placeholder_names.extend([str(x).strip() for x in hits if str(x).strip()])
    placeholder_names = list(dict.fromkeys(placeholder_names))
    field_keys = [str(k).strip() for k in flat_data.keys() if str(k).strip()]
    ai_map = docx_classify_labels_by_ai(placeholder_names, field_keys, engine_name)
    for cell, original in cell_hits:

        def repl(match):
            raw_name = str(match.group(1)).strip()
            real_key = ai_map.get(raw_name, '')
            if real_key:
                return str(flat_data.get(real_key, ''))
            return match.group(0)
        new_text = pattern.sub(repl, original)
        if new_text != original:
            cell.value = new_text
            replaced += 1
    return {'placeholder_hits': replaced, 'placeholder_names': placeholder_names, 'placeholder_map': ai_map, 'target_sheet_name': sheet_names[0] if sheet_names else ''}

docx_union_row_columns = excel_union_row_columns  # shared identical helper

docx_safe_remove_file = excel_safe_remove_file  # shared identical helper

def docx__normalize_docx_cell_text(text: docx_Any) -> str:
    return str(text or '').replace('\r', ' ').replace('\n', ' ').strip()

def docx__collect_docx_row_texts(row) -> docx_List[str]:
    return [docx__normalize_docx_cell_text(cell.text) for cell in row.cells]

def docx__docx_unique_non_empty_headers(headers: docx_List[str]) -> docx_List[str]:
    out: docx_List[str] = []
    seen = set()
    for h in headers or []:
        val = docx__normalize_docx_cell_text(h)
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out

def docx__score_docx_header_row(row_headers: docx_List[str], field_names: docx_List[str]) -> docx_Tuple[int, docx_Dict[str, str]]:
    clean_headers = docx__docx_unique_non_empty_headers(row_headers)
    clean_fields = [str(f).strip() for f in field_names if str(f).strip()]
    if not clean_headers or not clean_fields:
        return (0, {})
    mapping: docx_Dict[str, str] = {}
    used_fields = set()
    score = 0
    normalized_fields = {docx_normalize_label(f): f for f in clean_fields}
    for header in clean_headers:
        n_header = docx_normalize_label(header)
        matched = ''
        if n_header in normalized_fields:
            matched = normalized_fields[n_header]
            score += 100
        else:
            for n_field, raw_field in normalized_fields.items():
                if raw_field in used_fields:
                    continue
                if n_header and (n_header in n_field or n_field in n_header):
                    matched = raw_field
                    score += 60
                    break
        if matched and matched not in used_fields:
            mapping[header] = matched
            used_fields.add(matched)
    unique_hits = len(set(mapping.values()))
    score += unique_hits * 50
    if clean_headers and unique_hits == len(clean_headers):
        score += 20
    return (score, mapping)

def docx_detect_best_docx_table_and_header(doc, field_names: docx_List[str]) -> docx_Dict[str, docx_Any]:
    best: docx_Dict[str, docx_Any] = {'table_index': None, 'header_row_index': None, 'headers': [], 'header_mapping': {}, 'score': 0}
    for table_idx, table in enumerate(doc.tables):
        for row_idx, row in enumerate(table.rows):
            headers = docx__collect_docx_row_texts(row)
            score, mapping = docx__score_docx_header_row(headers, field_names)
            if len(set(mapping.values())) >= 2 and score > int(best.get('score', 0)):
                best = {'table_index': table_idx, 'header_row_index': row_idx, 'headers': headers, 'header_mapping': mapping, 'score': score}
    return best

def docx_replace_text_in_paragraph(paragraph, flat_data: docx_Dict[str, docx_Any]) -> int:
    hits = 0
    for run in paragraph.runs:
        original = run.text or ''
        updated = original
        for key, val in flat_data.items():
            placeholder = f'{{{key}}}'
            if placeholder in updated:
                updated = updated.replace(placeholder, '' if val is None else str(val))
        if updated != original:
            run.text = updated
            hits += 1
    return hits

def docx_replace_docx_placeholders(template_path: str, output_path: str, flat_data: docx_Dict[str, docx_Any]) -> int:
    doc = docx_docx.Document(template_path)
    replace_hits = 0
    for para in doc.paragraphs:
        replace_hits += docx_replace_text_in_paragraph(para, flat_data)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    replace_hits += docx_replace_text_in_paragraph(para, flat_data)
    doc.save(output_path)
    return replace_hits

def docx__remove_docx_rows_after_header(table, header_row_index: int) -> None:
    while len(table.rows) > header_row_index + 1:
        tr = table.rows[header_row_index + 1]._tr
        table._tbl.remove(tr)

def docx__extract_ordered_field_names_from_rows(rows_data: docx_List[docx_Dict[str, docx_Any]]) -> docx_List[str]:
    field_names: docx_List[str] = []
    for row in rows_data or []:
        if not isinstance(row, dict):
            continue
        for key in row.keys():
            k = str(key).strip()
            if k and k not in field_names:
                field_names.append(k)
    return field_names

def docx__row_non_empty_cell_count(row) -> int:
    return sum((1 for cell in row.cells if docx__normalize_docx_cell_text(cell.text)))

def docx__find_docx_placeholder_mapping(row, field_names: docx_List[str]) -> docx_Dict[str, str]:
    field_set = {str(x).strip() for x in field_names if str(x).strip()}
    mapping: docx_Dict[str, str] = {}
    for cell in row.cells:
        text = docx__normalize_docx_cell_text(cell.text)
        if not text:
            continue
        hits = docx_re.findall('\\{([^{}]+)\\}', text)
        for hit in hits:
            name = str(hit).strip()
            if name in field_set:
                mapping[text] = name
                break
    return mapping

def docx__table_max_cols(table) -> int:
    try:
        return max((len(r.cells) for r in table.rows), default=0)
    except Exception:
        return 0

def docx__build_sequential_column_mapping(field_names: docx_List[str], col_count: int) -> docx_Dict[int, str]:
    mapping: docx_Dict[int, str] = {}
    for idx, field in enumerate(field_names[:max(col_count, 0)]):
        mapping[idx] = field
    return mapping

def docx_detect_best_docx_write_target(doc, rows_data: docx_List[docx_Dict[str, docx_Any]]) -> docx_Dict[str, docx_Any]:
    field_names = docx__extract_ordered_field_names_from_rows(rows_data)
    best: docx_Dict[str, docx_Any] = {'table_index': None, 'header_row_index': None, 'headers': [], 'header_mapping': {}, 'column_mapping': {}, 'mode': '', 'score': -1, 'table_count': len(getattr(doc, 'tables', []) or []), 'field_names': field_names}
    if not field_names:
        return best
    for table_idx, table in enumerate(doc.tables):
        max_cols = docx__table_max_cols(table)
        for row_idx, row in enumerate(table.rows):
            headers = docx__collect_docx_row_texts(row)
            score, mapping = docx__score_docx_header_row(headers, field_names)
            unique_hits = len(set(mapping.values()))
            if unique_hits >= 1:
                score += max_cols * 3
                if unique_hits >= 2:
                    score += 80
                if score > int(best.get('score', -1)):
                    column_mapping = {}
                    for col_idx, header in enumerate(headers):
                        matched = mapping.get(header, '')
                        if matched:
                            column_mapping[col_idx] = matched
                    best = {'table_index': table_idx, 'header_row_index': row_idx, 'headers': headers, 'header_mapping': mapping, 'column_mapping': column_mapping, 'mode': 'header', 'score': score, 'table_count': len(doc.tables), 'field_names': field_names}
    if best.get('table_index') is not None:
        return best
    for table_idx, table in enumerate(doc.tables):
        max_cols = docx__table_max_cols(table)
        for row_idx, row in enumerate(table.rows):
            placeholder_mapping = docx__find_docx_placeholder_mapping(row, field_names)
            if placeholder_mapping:
                headers = docx__collect_docx_row_texts(row)
                column_mapping = {}
                for col_idx, cell_text in enumerate(headers):
                    for cell_key, field_name in placeholder_mapping.items():
                        if cell_text == cell_key:
                            column_mapping[col_idx] = field_name
                            break
                score = len(set(column_mapping.values())) * 150 + max_cols * 3
                if score > int(best.get('score', -1)):
                    best = {'table_index': table_idx, 'header_row_index': row_idx, 'headers': headers, 'header_mapping': placeholder_mapping, 'column_mapping': column_mapping, 'mode': 'placeholder_row', 'score': score, 'table_count': len(doc.tables), 'field_names': field_names}
    if best.get('table_index') is not None:
        return best
    for table_idx, table in enumerate(doc.tables):
        max_cols = docx__table_max_cols(table)
        if max_cols <= 0:
            continue
        non_empty_rows = sum((1 for row in table.rows if docx__row_non_empty_cell_count(row) > 0))
        score = max_cols * 20 + non_empty_rows * 5
        if score > int(best.get('score', -1)):
            best = {'table_index': table_idx, 'header_row_index': None, 'headers': [], 'header_mapping': {}, 'column_mapping': docx__build_sequential_column_mapping(field_names, max_cols), 'mode': 'sequential', 'score': score, 'table_count': len(doc.tables), 'field_names': field_names}
    return best

def docx__clear_docx_row_cells(row) -> None:
    for cell in row.cells:
        cell.text = ''

def docx__find_first_writable_docx_row(table, start_row_index: int=0) -> int | None:
    for idx in range(max(0, start_row_index), len(table.rows)):
        row = table.rows[idx]
        texts = [docx__normalize_docx_cell_text(cell.text) for cell in row.cells]
        if not any(texts):
            return idx
        if all((docx_re.fullmatch('\\{[^{}]+\\}', t or '') for t in texts if t)):
            return idx
    return None

def docx__write_docx_rows_by_column_mapping(table, column_mapping: docx_Dict[int, str], rows_data: docx_List[docx_Dict[str, docx_Any]], start_row_index: int | None=None) -> docx_Dict[str, docx_Any]:
    write_hits = 0
    written_row_count = 0
    next_row_index = start_row_index
    for row_data in rows_data or []:
        if not isinstance(row_data, dict):
            continue
        if next_row_index is not None and next_row_index < len(table.rows):
            target_row = table.rows[next_row_index]
            docx__clear_docx_row_cells(target_row)
            next_row_index += 1
        else:
            target_row = table.add_row()
        row_written = 0
        for col_idx, field_name in column_mapping.items():
            if col_idx >= len(target_row.cells):
                continue
            value = row_data.get(field_name, '')
            value_text = '' if value is None else str(value)
            target_row.cells[col_idx].text = value_text
            if value_text.strip():
                write_hits += 1
                row_written += 1
        if row_written > 0:
            written_row_count += 1
    return {'written_row_count': written_row_count, 'write_hits': write_hits}

def docx__docx_extract_group_label(text: str) -> str:
    raw = str(text or '').strip()
    if not raw:
        return ''
    m = docx_re.search('([A-Za-z0-9一-鿿·\\-_]{2,30}(?:市|区|县|州|盟))', raw)
    return m.group(1).strip() if m else ''

def docx_detect_docx_table_section_labels(doc) -> docx_List[docx_Dict[str, docx_Any]]:
    sections: docx_List[docx_Dict[str, docx_Any]] = []
    body = getattr(doc, 'element', None).body if getattr(doc, 'element', None) is not None else None
    if body is None:
        return sections
    table_idx = -1
    recent_texts: docx_List[str] = []
    for child in body.iterchildren():
        tag = child.tag.split('}')[-1]
        if tag == 'p':
            try:
                para = docx_docx.text.paragraph.Paragraph(child, doc)
                txt = str(para.text or '').strip()
            except Exception:
                txt = ''
            if txt:
                recent_texts.append(txt)
                if len(recent_texts) > 6:
                    recent_texts = recent_texts[-6:]
        elif tag == 'tbl':
            table_idx += 1
            label = ''
            context_text = ''
            for candidate in reversed(recent_texts):
                guessed = docx__docx_extract_group_label(candidate)
                if guessed:
                    label = guessed
                    context_text = candidate
                    break
            sections.append({'table_index': table_idx, 'label': label, 'context_text': context_text})
    return sections

def docx_infer_docx_group_field(rows_data: docx_List[docx_Dict[str, docx_Any]], template_sections: docx_List[docx_Dict[str, docx_Any]]=None) -> str:
    rows_data = [r for r in rows_data or [] if isinstance(r, dict)]
    if not rows_data:
        return ''
    template_labels = [str((x or {}).get('label', '')).strip() for x in template_sections or [] if str((x or {}).get('label', '')).strip()]
    candidate_fields: docx_List[str] = []
    for row in rows_data:
        for key in row.keys():
            k = str(key).strip()
            if k and k not in candidate_fields:
                candidate_fields.append(k)
    if template_labels:
        best_field = ''
        best_hits = 0
        for field in candidate_fields:
            values = {str(row.get(field, '')).strip() for row in rows_data if str(row.get(field, '')).strip()}
            hits = 0
            for val in values:
                if any((docx_normalize_label(val) == docx_normalize_label(lbl) or docx_normalize_label(val) in docx_normalize_label(lbl) or docx_normalize_label(lbl) in docx_normalize_label(val) for lbl in template_labels)):
                    hits += 1
            if hits > best_hits:
                best_hits = hits
                best_field = field
        if best_field and best_hits > 0:
            return best_field
    preferred_names = ['城市', '地区', '区域', '部门', '单位', '项目', '类别', '区', '县']
    normalized_map = {docx_normalize_label(f): f for f in candidate_fields}
    for name in preferred_names:
        key = normalized_map.get(docx_normalize_label(name))
        if key:
            return key
    best_field = ''
    best_score = -1
    for field in candidate_fields:
        values = [str(row.get(field, '')).strip() for row in rows_data if str(row.get(field, '')).strip()]
        unique_count = len(set(values))
        if unique_count <= 1:
            continue
        score = min(unique_count, 50)
        if 2 <= unique_count <= max(2, len(rows_data) // 2) and score > best_score:
            best_score = score
            best_field = field
    return best_field

def docx__group_rows_by_field(rows_data: docx_List[docx_Dict[str, docx_Any]], field_name: str) -> docx_Dict[str, docx_List[docx_Dict[str, docx_Any]]]:
    grouped: docx_Dict[str, docx_List[docx_Dict[str, docx_Any]]] = {}
    for row in rows_data or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get(field_name, '')).strip() if field_name else ''
        if not key:
            continue
        grouped.setdefault(key, []).append(row)
    return grouped

def docx__label_match_score(left: str, right: str) -> int:
    l = docx_normalize_label(left)
    r = docx_normalize_label(right)
    if not l or not r:
        return -10 ** 9
    if l == r:
        return 1000
    if l in r or r in l:
        return 700 - abs(len(l) - len(r))
    overlap = len(set(docx_re.findall('[A-Za-z0-9一-鿿]+', str(left))) & set(docx_re.findall('[A-Za-z0-9一-鿿]+', str(right))))
    return overlap * 50

def docx_build_docx_table_group_routes(rows_data: docx_List[docx_Dict[str, docx_Any]], doc) -> docx_Dict[str, docx_Any]:
    sections = docx_detect_docx_table_section_labels(doc)
    group_field = docx_infer_docx_group_field(rows_data, sections)
    grouped = docx__group_rows_by_field(rows_data, group_field) if group_field else {}
    routes: docx_List[docx_Dict[str, docx_Any]] = []
    used_groups = set()
    if sections and grouped:
        for section in sections:
            table_index = section.get('table_index')
            label = str(section.get('label', '')).strip()
            best_group = ''
            best_score = -10 ** 9
            for group_name in grouped.keys():
                if group_name in used_groups:
                    continue
                score = docx__label_match_score(group_name, label) if label else -10 ** 9
                if score > best_score:
                    best_score = score
                    best_group = group_name
            if best_group and best_score > 0:
                routes.append({'table_index': table_index, 'label': label, 'group_name': best_group, 'row_count': len(grouped.get(best_group, [])), 'match_score': best_score})
                used_groups.add(best_group)
    unmatched_groups = [g for g in grouped.keys() if g not in used_groups]
    return {'sections': sections, 'group_field': group_field, 'group_names': list(grouped.keys()), 'routes': routes, 'unmatched_groups': unmatched_groups}

def docx_fill_rows_into_docx_tables_by_group(template_path: str, output_path: str, rows_data: docx_List[docx_Dict[str, docx_Any]]) -> docx_Dict[str, docx_Any]:
    doc = docx_docx.Document(template_path)
    diagnostics: docx_Dict[str, docx_Any] = {'mode': 'grouped_tables', 'group_field': '', 'sections': [], 'routes': [], 'written_tables': [], 'written_row_count': 0, 'write_hits': 0, 'table_count': len(doc.tables)}
    if not rows_data:
        doc.save(output_path)
        diagnostics['error'] = 'no_rows'
        return diagnostics
    routing = docx_build_docx_table_group_routes(rows_data, doc)
    diagnostics['group_field'] = routing.get('group_field', '')
    diagnostics['sections'] = routing.get('sections', [])
    diagnostics['routes'] = routing.get('routes', [])
    diagnostics['group_names'] = routing.get('group_names', [])
    diagnostics['unmatched_groups'] = routing.get('unmatched_groups', [])
    group_field = routing.get('group_field', '')
    routes = routing.get('routes', [])
    if not group_field or not routes:
        doc.save(output_path)
        diagnostics['error'] = 'no_group_routing'
        return diagnostics
    grouped_rows = docx__group_rows_by_field(rows_data, group_field)
    for route in routes:
        table_index = route.get('table_index')
        group_name = route.get('group_name', '')
        if table_index is None or table_index >= len(doc.tables):
            continue
        bucket = grouped_rows.get(group_name, [])
        if not bucket:
            continue
        table = doc.tables[table_index]
        detected = docx_detect_best_docx_write_target(doc, bucket)
        if detected.get('table_index') != table_index:
            detected = {**detected, 'table_index': table_index}
        column_mapping = detected.get('column_mapping', {}) or {}
        header_row_index = detected.get('header_row_index')
        mode = str(detected.get('mode', '') or '')
        if not column_mapping:
            continue
        if mode == 'header' and header_row_index is not None:
            docx__remove_docx_rows_after_header(table, header_row_index)
            write_result = docx__write_docx_rows_by_column_mapping(table, column_mapping, bucket, start_row_index=None)
        else:
            first_writable_row = docx__find_first_writable_docx_row(table, 0)
            write_result = docx__write_docx_rows_by_column_mapping(table, column_mapping, bucket, start_row_index=first_writable_row)
        diagnostics['written_tables'].append({'table_index': table_index, 'group_name': group_name, 'label': route.get('label', ''), 'mode': mode, 'written_row_count': write_result.get('written_row_count', 0), 'write_hits': write_result.get('write_hits', 0), 'column_mapping': column_mapping})
        diagnostics['written_row_count'] += write_result.get('written_row_count', 0)
        diagnostics['write_hits'] += write_result.get('write_hits', 0)
    doc.save(output_path)
    return diagnostics

def docx_fill_rows_into_docx_table_auto(template_path: str, output_path: str, rows_data: docx_List[docx_Dict[str, docx_Any]]) -> docx_Dict[str, docx_Any]:
    doc = docx_docx.Document(template_path)
    if not rows_data:
        doc.save(output_path)
        return {'table_index': None, 'header_row_index': None, 'headers': [], 'header_mapping': {}, 'column_mapping': {}, 'mode': 'no_rows', 'written_row_count': 0, 'write_hits': 0, 'table_count': len(doc.tables)}
    detected = docx_detect_best_docx_write_target(doc, rows_data)
    table_index = detected.get('table_index')
    header_row_index = detected.get('header_row_index')
    header_mapping = detected.get('header_mapping', {}) or {}
    headers = detected.get('headers', []) or []
    column_mapping = detected.get('column_mapping', {}) or {}
    mode = str(detected.get('mode', '') or '')
    if table_index is None or not column_mapping:
        doc.save(output_path)
        return {'table_index': None, 'header_row_index': header_row_index, 'headers': headers, 'header_mapping': header_mapping, 'column_mapping': column_mapping, 'mode': mode, 'written_row_count': 0, 'write_hits': 0, 'table_count': len(doc.tables), 'field_names': detected.get('field_names', [])}
    table = doc.tables[table_index]
    if mode == 'header' and header_row_index is not None:
        docx__remove_docx_rows_after_header(table, header_row_index)
        write_result = docx__write_docx_rows_by_column_mapping(table, column_mapping, rows_data, start_row_index=None)
    else:
        first_writable_row = docx__find_first_writable_docx_row(table, 0)
        write_result = docx__write_docx_rows_by_column_mapping(table, column_mapping, rows_data, start_row_index=first_writable_row)
    doc.save(output_path)
    return {'table_index': table_index, 'header_row_index': header_row_index, 'headers': headers, 'header_mapping': header_mapping, 'column_mapping': column_mapping, 'mode': mode, 'written_row_count': write_result.get('written_row_count', 0), 'write_hits': write_result.get('write_hits', 0), 'table_count': len(doc.tables), 'field_names': detected.get('field_names', [])}

def docx_fill_rows_into_template_by_ai_mapping(ws, rows_data: docx_List[docx_Dict[str, docx_Any]], template_headers: docx_List[str], template_header_row_index: int, engine_name: str) -> docx_Dict[str, docx_Any]:
    """Fill XLSX template rows while respecting pre-filled identity rows.

    Previous behavior always wrote record N to template row N.  That is unsafe when
    the template already contains row identities such as city/project/date.  This
    version first matches records to those existing identity values and falls back
    to the original sequential behavior only when the template has no usable
    identity rows.  Other filling/mapping behavior is preserved.
    """
    if not rows_data or not template_headers or (not template_header_row_index):
        return {'header_hits': 0, 'row_matches': [], 'template_header_map': {}}

    header_to_col: docx_Dict[str, int] = {}
    for col_idx in range(1, ws.max_column + 1):
        val = ws.cell(row=template_header_row_index, column=col_idx).value
        text = str(val).strip() if val is not None else ''
        if text:
            header_to_col[text] = col_idx

    row_columns = docx_union_row_columns(rows_data)
    global_match_map = docx_smart_match_labels(template_headers, row_columns, engine_name)

    def resolve_row_key(template_header: str, row_data: docx_Dict[str, docx_Any]) -> str:
        if template_header in row_data:
            return template_header
        n_header = docx_normalize_label(template_header)
        for key in row_data.keys():
            if docx_normalize_label(key) == n_header:
                return key
        mapped = global_match_map.get(template_header, '')
        if mapped and mapped in row_data:
            return mapped
        # Conservative identity-field fallback (e.g. 城市名 <-> 城市).
        if docx__trace_is_identity_field_name(template_header):
            candidates = []
            for key in row_data.keys():
                if not docx__trace_is_identity_field_name(key):
                    continue
                n_key = docx_normalize_label(key)
                if not n_key or not n_header:
                    continue
                score = 2 if n_key == n_header else (1 if min(len(n_key), len(n_header)) >= 2 and (n_key in n_header or n_header in n_key) else 0)
                if score:
                    candidates.append((score, key))
            if candidates:
                candidates.sort(key=lambda x: x[0], reverse=True)
                return candidates[0][1]
        return ''

    def identity_value_matches(left: docx_Any, right: docx_Any) -> bool:
        nl = docx_normalize_label(left)
        nr = docx_normalize_label(right)
        if not nl or not nr:
            return False
        if nl == nr:
            return True
        # Permit common label suffix differences such as 上海 <-> 上海市, while
        # avoiding broad one-character matches.
        return min(len(nl), len(nr)) >= 2 and (nl in nr or nr in nl)

    identity_headers = [
        h for h in template_headers
        if h in header_to_col and docx__trace_is_identity_field_name(h)
    ]
    identity_source_keys: docx_Dict[str, str] = {}
    for h in identity_headers:
        for row_data in rows_data:
            key = resolve_row_key(h, row_data)
            if key and str(row_data.get(key, '')).strip():
                identity_source_keys[h] = key
                break

    first_data_row = int(template_header_row_index) + 1
    existing_rows = list(range(first_data_row, max(first_data_row, ws.max_row) + 1))
    usable_identity_headers = []
    for h in identity_headers:
        if h not in identity_source_keys:
            continue
        col = header_to_col[h]
        if any(str(ws.cell(row=r, column=col).value or '').strip() for r in existing_rows):
            usable_identity_headers.append(h)

    has_prefilled_identity_rows = bool(usable_identity_headers)
    used_target_rows = set()

    def choose_target_row(row_data: docx_Dict[str, docx_Any], offset: int) -> docx_Tuple[int | None, str]:
        if not has_prefilled_identity_rows:
            return (int(template_header_row_index) + offset, 'sequential')

        scored = []
        for target_row in existing_rows:
            score = 0
            compared = 0
            conflict = False
            for h in usable_identity_headers:
                source_key = resolve_row_key(h, row_data)
                source_value = str(row_data.get(source_key, '') if source_key else '').strip()
                template_value = str(ws.cell(row=target_row, column=header_to_col[h]).value or '').strip()
                if not source_value or not template_value:
                    continue
                compared += 1
                if identity_value_matches(source_value, template_value):
                    score += 100
                else:
                    conflict = True
                    break
            if not conflict and compared > 0 and score > 0:
                scored.append((score, compared, target_row))
        if scored:
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            best = scored[0]
            # Do not reuse the same fixed template row for two extracted records.
            if best[2] not in used_target_rows:
                return (best[2], 'identity')

        # If the template contains blank identity rows, keep legacy append/fill ability.
        for target_row in existing_rows:
            if target_row in used_target_rows:
                continue
            if all(not str(ws.cell(row=target_row, column=header_to_col[h]).value or '').strip() for h in usable_identity_headers):
                return (target_row, 'blank_identity_row')

        # A pre-labelled template is a whitelist of rows: never overwrite another
        # entity merely because extraction order differs.
        return (None, 'no_template_identity_match')

    write_count = 0
    row_matches = []
    aggregate_map: docx_Dict[str, str] = {}
    for offset, row_data in enumerate(rows_data, start=1):
        target_row, match_mode = choose_target_row(row_data, offset)
        if target_row is None:
            row_matches.append({'target_row': None, 'mapping': {}, 'hits': 0, 'match_mode': match_mode})
            continue
        used_target_rows.add(target_row)
        row_hit = 0
        row_map: docx_Dict[str, str] = {}
        for template_header in template_headers:
            if template_header not in header_to_col:
                continue
            matched_candidate = resolve_row_key(template_header, row_data)
            if not matched_candidate:
                continue
            value = row_data.get(matched_candidate, '')
            if str(value).strip() == '':
                continue

            target_cell = ws.cell(row=target_row, column=header_to_col[template_header])
            # Preserve the template's canonical identity label when it already
            # identifies the matched row (e.g. keep “上海” instead of “上海市”).
            if template_header in usable_identity_headers and str(target_cell.value or '').strip():
                if identity_value_matches(value, target_cell.value):
                    row_map[template_header] = matched_candidate
                    aggregate_map[template_header] = matched_candidate
                    continue

            target_cell.value = value
            row_hit += 1
            row_map[template_header] = matched_candidate
            aggregate_map[template_header] = matched_candidate
        write_count += row_hit
        row_matches.append({'target_row': target_row, 'mapping': row_map, 'hits': row_hit, 'match_mode': match_mode})

    return {
        'header_hits': write_count,
        'row_matches': row_matches,
        'template_header_map': aggregate_map,
        'identity_headers': usable_identity_headers,
        'identity_row_matching': has_prefilled_identity_rows,
    }

def docx_fill_fields_by_header_row(ws, flat_data: docx_Dict[str, docx_Any], engine_name: str) -> docx_Dict[str, docx_Any]:
    field_keys = [str(k).strip() for k in flat_data.keys() if str(k).strip() and str(flat_data.get(k, '')).strip() not in ['', 'None']]
    if not field_keys:
        return {'header_hits': 0, 'header_row_index': None, 'header_mapping': {}}
    best_row_idx = None
    best_mapping: docx_Dict[str, str] = {}
    best_score = 0
    for row_idx in range(1, docx__effective_scan_limit(ws.max_row, docx_TEMPLATE_HEADER_SCAN_LIMIT) + 1):
        headers = []
        for col_idx in range(1, ws.max_column + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            text = str(val).strip() if val is not None else ''
            if text:
                headers.append(text)
        if len(headers) < 2:
            continue
        ai_map = docx_classify_labels_by_ai(headers, field_keys, engine_name)
        score = sum((1 for _, v in ai_map.items() if v))
        if score > best_score:
            best_score = score
            best_row_idx = row_idx
            best_mapping = ai_map
    if not best_row_idx or best_score == 0:
        return {'header_hits': 0, 'header_row_index': None, 'header_mapping': {}}
    write_count = 0
    for col_idx in range(1, ws.max_column + 1):
        val = ws.cell(row=best_row_idx, column=col_idx).value
        header = str(val).strip() if val is not None else ''
        if not header:
            continue
        matched_key = best_mapping.get(header, '')
        if not matched_key:
            continue
        ws.cell(row=best_row_idx + 1, column=col_idx).value = flat_data.get(matched_key, '')
        write_count += 1
    return {'header_hits': write_count, 'header_row_index': best_row_idx, 'header_mapping': best_mapping}

def docx_autofill_excel_flex(template_path: str, output_path: str, payload: dict, engine_name: str) -> dict:
    wb = docx_openpyxl.load_workbook(template_path)
    try:
        diagnostics: docx_Dict[str, docx_Any] = {'mode': payload.get('mode'), 'placeholder_hits': 0, 'header_hits': 0, 'template_headers': [], 'template_header_row_index': None, 'placeholder_names': [], 'placeholder_map': {}, 'header_mapping': {}, 'row_matches': [], 'preprocess': {}}
        target_sheet_name = wb.sheetnames[0] if wb.sheetnames else ''
        diagnostics['target_sheet_name'] = target_sheet_name
        if payload.get('mode') == 'rows':
            template_info = docx_extract_template_headers_from_workbook(template_path)
            target_sheet_name = str(template_info.get('sheet_name', '')).strip() or target_sheet_name
            diagnostics['target_sheet_name'] = target_sheet_name
            template_headers = template_info.get('headers', [])
            diagnostics['template_headers'] = template_headers
            diagnostics['template_header_row_index'] = template_info.get('row_index')
            if target_sheet_name:
                ws = wb[target_sheet_name]
                fill_result = docx_fill_rows_into_template_by_ai_mapping(ws=ws, rows_data=payload.get('rows', []), template_headers=template_headers, template_header_row_index=template_info.get('row_index'), engine_name=engine_name)
                diagnostics['header_hits'] += fill_result.get('header_hits', 0)
                diagnostics['row_matches'].extend(fill_result.get('row_matches', []))
                diagnostics['header_mapping'].update(fill_result.get('template_header_map', {}))
        else:
            flat_data = payload.get('flat_data', {})
            placeholder_result = docx_replace_placeholders_in_workbook(wb, flat_data, engine_name, target_sheet_name=target_sheet_name)
            diagnostics['placeholder_hits'] = placeholder_result.get('placeholder_hits', 0)
            diagnostics['placeholder_names'] = placeholder_result.get('placeholder_names', [])
            diagnostics['placeholder_map'] = placeholder_result.get('placeholder_map', {})
            if diagnostics['placeholder_hits'] == 0:
                candidate_sheets = [target_sheet_name] if target_sheet_name else []
                candidate_sheets.extend([name for name in wb.sheetnames if name not in candidate_sheets])
                best_fill_result = {'header_hits': 0, 'header_row_index': None, 'header_mapping': {}}
                best_fill_sheet = ''
                for sheet_name in candidate_sheets:
                    ws = wb[sheet_name]
                    fill_result = docx_fill_fields_by_header_row(ws, flat_data, engine_name)
                    if fill_result.get('header_hits', 0) > best_fill_result.get('header_hits', 0):
                        best_fill_result = fill_result
                        best_fill_sheet = sheet_name
                diagnostics['header_hits'] += best_fill_result.get('header_hits', 0)
                diagnostics['template_header_row_index'] = best_fill_result.get('header_row_index')
                diagnostics['header_mapping'].update(best_fill_result.get('header_mapping', {}))
                if best_fill_sheet:
                    diagnostics['target_sheet_name'] = best_fill_sheet
        format_result = docx_apply_table_format_instructions_to_workbook(wb, user_requirement=str(payload.get('user_requirement', '') or ''), format_config=payload.get('format_instructions') if isinstance(payload, dict) else None, header_row_index=diagnostics.get('template_header_row_index'), sheet_name=diagnostics.get('target_sheet_name', ''))
        diagnostics['formatting'] = format_result
        wb.save(output_path)
        return diagnostics
    finally:
        wb.close()

def docx_validate_parsed_result(data: dict) -> dict:
    rows = data.get('rows', []) or []
    preview_rows = data.get('preview_rows', []) or []
    fields = data.get('fields', {}) or {}
    if rows:
        return {'ok': True, 'shape': 'rows', 'count': len(rows)}
    if preview_rows:
        return {'ok': True, 'shape': 'preview_rows', 'count': len(preview_rows)}
    if any((str(v.get('value', '')).strip() for v in fields.values() if isinstance(v, dict))):
        return {'ok': True, 'shape': 'fields', 'count': len(fields)}
    return {'ok': False, 'message': 'No results found.', 'diagnostics': {'mode': data.get('mode', ''), 'row_count': len(rows), 'preview_row_count': len(preview_rows), 'field_count': len(fields), 'top_level_keys': list(data.keys())}}

def docx__align_text_rows_to_template_headers(rows_data: docx_List[docx_Dict[str, docx_Any]], template_headers: docx_List[str]) -> docx_Tuple[docx_List[docx_Dict[str, docx_Any]], docx_Dict[str, str]]:
    """Align text-document rows to template headers without adding another LLM call."""
    rows = [row for row in (rows_data or []) if isinstance(row, dict)]
    headers = [str(h).strip() for h in (template_headers or []) if str(h).strip()]
    if not rows or not headers:
        return (rows, {})
    source_columns = docx_union_row_columns(rows)
    mapping: docx_Dict[str, str] = {}
    for header in headers:
        if header in source_columns:
            mapping[header] = header
            continue
        n_header = docx_normalize_label(header)
        exact = next((src for src in source_columns if docx_normalize_label(src) == n_header), '')
        if exact:
            mapping[header] = exact
            continue
        candidates = []
        for src in source_columns:
            n_src = docx_normalize_label(src)
            if not n_src or not n_header or docx_is_conflicting_label_match(header, src):
                continue
            if min(len(n_src), len(n_header)) >= 2 and (n_src in n_header or n_header in n_src):
                candidates.append((abs(len(n_src) - len(n_header)), src))
        mapping[header] = sorted(candidates, key=lambda x: x[0])[0][1] if candidates else ''

    aligned_rows: docx_List[docx_Dict[str, docx_Any]] = []
    for row in rows:
        aligned: docx_Dict[str, docx_Any] = {}
        for header in headers:
            source_key = mapping.get(header, '')
            aligned[header] = row.get(source_key, '') if source_key else ''
        if any(str(v).strip() for v in aligned.values()):
            aligned_rows.append(aligned)
    return (aligned_rows, mapping)

def docx_parse_excel_with_llm(excel_payload: docx_Dict[str, docx_Any], filename: str, engine_name: str, user_requirement: str, template_headers: docx_List[str], template_header_to_standard: docx_Dict[str, str]) -> docx_Dict[str, docx_Any]:
    """
    稳定通用策略：
    Excel 结构化表格优先走程序解析，不再把中间 JSON 文件交给 analyze_document。
    这样可以避免“Excel -> 临时 JSON -> extract_all_text() -> 只读到极短文本”导致的错误结果。
    """
    rows = [x for x in excel_payload.get('rows', []) or [] if isinstance(x, dict)]
    columns = excel_payload.get('columns', []) or docx_union_row_columns(rows)
    if template_headers:
        header_map = docx_smart_match_labels(template_headers, columns, engine_name)
        normalized_rows: docx_List[docx_Dict[str, docx_Any]] = []
        for row in rows:
            normalized: docx_Dict[str, docx_Any] = {}
            for tpl in template_headers:
                matched = ''
                if tpl in row:
                    matched = tpl
                else:
                    for src_col in columns:
                        if docx_normalize_label(src_col) == docx_normalize_label(tpl):
                            matched = src_col
                            break
                    if not matched:
                        mapped = header_map.get(tpl, '')
                        if mapped:
                            matched = mapped
                normalized[tpl] = row.get(matched, '') if matched else ''
            if any((str(v).strip() for v in normalized.values())):
                normalized_rows.append(normalized)
        payload = {'mode': 'rows', 'columns': template_headers, 'rows': normalized_rows if normalized_rows else rows, 'template_headers': template_headers, 'template_header_map': header_map}
        return docx__refresh_rows_metadata(payload)
    payload = {'mode': 'rows', 'columns': columns, 'rows': rows}
    return docx__refresh_rows_metadata(payload)

@docx_app.post('/upload')
async def docx_upload_file(file: docx_UploadFile=docx_File(...), db: docx_Session=docx_Depends(docx_get_db)):
    with storage.store_sources([file]) as (sources, _):
        create_parse_tasks(db, sources, 'uploaded')
        task_id = sources[0][0]
    return {'message': 'File uploaded and saved.', 'task_id': task_id}

@docx_app.post('/llm/parse/batch')
async def docx_batch_parse_documents(background_tasks: docx_BackgroundTasks, files: docx_List[docx_UploadFile]=docx_File(...), model: str=docx_Form('DeepSeek'), user_requirement: str=docx_Form('请智能提取文档中的核心实体要素'), template_file: docx_UploadFile=docx_File(None), db: docx_Session=docx_Depends(docx_get_db)):
    engine_name = _a23_resolve_backend_engine(model)
    response_tasks = []
    with storage.store_sources(files, template_file) as (sources, shared_template_path):
        for task_id, name, path in sources:
            background_tasks.add_task(docx_background_parse_task, task_id, path, engine_name, user_requirement, shared_template_path)
            response_tasks.append({'task_id': task_id, 'filename': name})
        create_parse_tasks(db, sources, 'processing', result_json='')
    return {'message': f'Files received and queued for processing: {len(files)}.', 'tasks': response_tasks}

def docx_background_parse_task(task_id: str, file_path: str, engine_name: str, user_requirement: str, template_path: str=''):
    db_gen = docx_get_db()
    db = next(db_gen)
    filename = docx_os.path.basename(file_path)
    try:
        if docx_is_task_cancelled(db, task_id):
            return
        task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == task_id).first()
        filename = task.file_name if task else 'Unknown file'
        ext = docx_os.path.splitext(file_path)[1].lower()
        template_headers: docx_List[str] = []
        template_header_to_standard: docx_Dict[str, str] = {}
        template_row_index = None
        if template_path and docx_os.path.exists(template_path) and template_path.lower().endswith('.xlsx'):
            try:
                if docx_is_task_cancelled(db, task_id):
                    return
                template_meta = docx_get_cached_template_metadata(template_path, engine_name)
                if docx_is_task_cancelled(db, task_id):
                    return
                template_headers = docx_unique_non_empty(template_meta.get('headers', []) or [])
                template_row_index = template_meta.get('row_index')
                template_header_to_standard = template_meta.get('template_header_to_standard', {}) or {}
            except Exception:
                template_headers = []
                template_header_to_standard = {}
                template_row_index = None
        if ext == '.xlsx':
            if docx_is_task_cancelled(db, task_id):
                return
            excel_payload = docx_extract_excel_rows(file_path)
            if docx_is_task_cancelled(db, task_id):
                return
            excel_payload['source_file'] = filename
            excel_payload['source_columns'] = excel_payload.get('columns', [])
            if docx_is_task_cancelled(db, task_id):
                return
            filtered_rows, requirement_filter_diag = docx_apply_requirement_filters(excel_payload.get('rows', []), user_requirement)
            if docx_is_task_cancelled(db, task_id):
                return
            excel_payload['rows'] = filtered_rows
            docx__refresh_rows_metadata(excel_payload)
            excel_payload['requirement_filter'] = requirement_filter_diag
            if not excel_payload.get('rows'):
                final_result = {'mode': 'rows', 'columns': excel_payload.get('columns', []), 'rows': [], 'source_file': filename, 'source_file_type': 'excel', 'source_columns': excel_payload.get('columns', []), 'sheet_count': excel_payload.get('sheet_count', 0), 'sheets': excel_payload.get('sheets', []), 'requirement_filter': requirement_filter_diag, 'error_stage': 'parse_filter', 'error_message': 'The source table was read successfully, but no rows matched your filters.', 'user_requirement': user_requirement, 'format_instructions': docx_parse_table_format_instructions(user_requirement)}
                if docx_is_task_cancelled(db, task_id):
                    return
                docx_attach_trace_bundle_to_result(final_result, file_path, filename)
                if update_task(db, task_id, 'parsed', task_result_json(final_result, engine_name), unless_cancelled=True):
                    docx_cleanup_uploaded_files_for_task(task_id, file_path=file_path, template_path=template_path)
                return
            if docx_is_task_cancelled(db, task_id):
                return
            final_result = docx_parse_excel_with_llm(excel_payload=excel_payload, filename=filename, engine_name=engine_name, user_requirement=user_requirement, template_headers=template_headers, template_header_to_standard=template_header_to_standard)
            if docx_is_task_cancelled(db, task_id):
                return
            final_result['source_columns'] = excel_payload.get('columns', [])
            final_result['source_file'] = filename
            final_result['source_file_type'] = 'excel'
            final_result['requirement_filter'] = requirement_filter_diag
            final_result['user_requirement'] = user_requirement
            final_result['format_instructions'] = docx_parse_table_format_instructions(user_requirement)
            final_result['sheet_count'] = excel_payload.get('sheet_count', 0)
            final_result['sheet_names'] = excel_payload.get('sheet_names', [])
            final_result['sheets'] = excel_payload.get('sheets', [])
        else:
            enhanced_req = docx_build_text_document_extraction_requirement(user_requirement=user_requirement, template_headers=template_headers, template_header_to_standard=template_header_to_standard)
            if docx_is_task_cancelled(db, task_id):
                return
            raw = docx_analyze_document(file_path, engine=engine_name, user_requirement=enhanced_req)
            if docx_is_task_cancelled(db, task_id):
                return
            if docx_is_task_cancelled(db, task_id):
                return
            try:
                parsed_data = docx_parse_llm_json(raw)
            except Exception as first_json_err:
                # New/unseen files are more likely to trigger explanatory, fenced,
                # or partially malformed model output. Retry once with a stricter
                # JSON-only instruction. Successful old-file behavior is untouched.
                retry_req = enhanced_req + (
                    '\n\n【JSON 解析失败后的唯一一次自动重试】'
                    '\n上一次输出无法被程序解析。请重新读取同一原文并重新输出完整结果。'
                    '\n只能输出一个合法 JSON 数组或 JSON 对象；不要 Markdown、不要代码块、不要解释、不要在 JSON 前后添加文字。'
                    '\n字符串中的换行必须转义；不要截断 JSON；不要省略已经识别出的记录。'
                )
                raw_retry = docx_analyze_document(file_path, engine=engine_name, user_requirement=retry_req)
                if docx_is_task_cancelled(db, task_id):
                    return
                try:
                    parsed_data = docx_parse_llm_json(raw_retry)
                    raw = raw_retry
                except Exception as retry_json_err:
                    raise ValueError(f'The model returned invalid JSON twice. First error: {first_json_err}. Retry error: {retry_json_err}') from retry_json_err
            if docx_is_task_cancelled(db, task_id):
                return
            try:
                if docx_is_task_cancelled(db, task_id):
                    return
                final_result = docx_detect_structured_rows(parsed_data, filename)
                if docx_is_task_cancelled(db, task_id):
                    return
                if docx_is_task_cancelled(db, task_id):
                    return
                filtered_rows, filter_diag = docx_apply_requirement_filters(final_result.get('rows', []), user_requirement)
                if docx_is_task_cancelled(db, task_id):
                    return
                final_result['rows'] = filtered_rows
                if template_headers and filtered_rows:
                    aligned_rows, text_header_map = docx__align_text_rows_to_template_headers(filtered_rows, template_headers)
                    if aligned_rows:
                        final_result['rows'] = aligned_rows
                        final_result['columns'] = template_headers
                        final_result['template_headers'] = template_headers
                        final_result['template_header_map'] = text_header_map
                final_result['source_file_type'] = 'text_document'
                final_result['preprocess'] = {'requirement_filtering': filter_diag}
                final_result['user_requirement'] = user_requirement
                final_result['format_instructions'] = docx_parse_table_format_instructions(user_requirement)
            except Exception:
                if docx_is_task_cancelled(db, task_id):
                    return
                final_result = docx_detect_field_mode(parsed_data, filename)
                if docx_is_task_cancelled(db, task_id):
                    return
                final_result['source_file_type'] = 'text_document'
                final_result['user_requirement'] = user_requirement
            final_result['format_instructions'] = docx_parse_table_format_instructions(user_requirement)
        if docx_is_task_cancelled(db, task_id):
            return
        docx_attach_trace_bundle_to_result(final_result, file_path, filename)
        validation = docx_validate_parsed_result(final_result)
        if docx_is_task_cancelled(db, task_id):
            return
        final_result['parse_validation'] = validation
        storage.write_debug_raw(task_id, final_result, engine_name)
        saved = update_task(db, task_id, 'parsed', task_result_json(final_result, engine_name), unless_cancelled=True)
        if saved:
            docx_cleanup_uploaded_files_for_task(task_id, file_path=file_path, template_path=template_path)
    except Exception as exc:
        db.rollback()
        try:
            source_size = docx_os.path.getsize(file_path)
        except OSError:
            source_size = None
        error = {'error': task_error_message(exc, engine_name), 'error_stage': 'background_parse',
                 'source_file': filename, 'source_exists': source_size is not None, 'source_size': source_size or 0,
                 'engine': engine_name if engine_name in {'DeepSeek', 'Kimi'} else 'Configured model'}
        update_task(db, task_id, 'error', docx_json.dumps(error, ensure_ascii=False), unless_cancelled=True)
    finally:
        db.close()

@docx_app.post('/llm/parse')
async def docx_parse_document(background_tasks: docx_BackgroundTasks, task_id: str=docx_Form(...), model: str=docx_Form('DeepSeek'), user_requirement: str=docx_Form('请智能提取文档中的核心实体要素'), template_file: docx_UploadFile=docx_File(None), db: docx_Session=docx_Depends(docx_get_db)):
    task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == task_id).first()
    if not task:
        raise docx_HTTPException(status_code=404, detail='Task not found.')
    engine_name = _a23_resolve_backend_engine(model)
    source_path = str(storage.stored_history_path(task.file_path))
    template_path = ''
    if template_file is not None:
        prefix = f'template_{task_id}_{docx_uuid.uuid4().hex[:8]}'
        template_path = storage.save_upload(template_file, prefix, storage.PARSE_TEMPLATE_TYPES)
    try:
        update_task(db, task_id, 'processing')
    except Exception:
        docx_safe_remove_file(template_path)
        raise
    background_tasks.add_task(docx_background_parse_task, task_id, source_path, engine_name, user_requirement, template_path)
    return {'message': 'Task queued for processing.', 'task_id': task_id, 'status': 'processing'}

@docx_app.get('/task/{task_id}/result')
async def docx_get_task_result(task_id: str, db: docx_Session=docx_Depends(docx_get_db)):
    task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == task_id).first()
    if not task:
        raise docx_HTTPException(status_code=404, detail='Task not found.')
    if task.status in ['uploaded', 'processing']:
        return {'status': 'processing', 'message': 'The model is processing the document. Please wait...'}
    elif task.status == 'error':
        return {'status': 'error', 'message': 'Parsing failed', 'details': public_task_result(task.result_json, error=True)}
    elif task.status == docx_CANCELLED_STATUS:
        try:
            result_data = docx_json.loads(public_task_result(task.result_json))
        except Exception:
            result_data = {}
        result_data['status'] = docx_CANCELLED_STATUS
        result_data.setdefault('cancelled', True)
        result_data.setdefault('message', 'Task stopped by the user.')
        return result_data
    else:
        docx_cleanup_uploaded_files_by_task_id(task_id, db=db)
        result_data = docx_json.loads(public_task_result(task.result_json))
        result_data['status'] = task.status
        return result_data

@docx_app.post('/save')
async def docx_save_result(data: dict, db: docx_Session=docx_Depends(docx_get_db)):
    task_id = data.get('task_id')
    task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == task_id).first()
    if not task:
        raise docx_HTTPException(status_code=404, detail='Task not found.')
    if data.get('mode') == 'rows':
        final_data = {'mode': 'rows', 'columns': data.get('columns', []), 'rows': data.get('rows', []), 'source_file': data.get('source_file', task.file_name), 'source_columns': data.get('source_columns', []), 'user_requirement': data.get('user_requirement', ''), 'format_instructions': data.get('format_instructions') or docx_parse_table_format_instructions(data.get('user_requirement', ''))}
    else:
        final_data = {'mode': 'fields', 'fields': data.get('fields', {}), 'user_requirement': data.get('user_requirement', ''), 'format_instructions': data.get('format_instructions') or docx_parse_table_format_instructions(data.get('user_requirement', ''))}
    update_task(db, task_id, 'completed', docx_json.dumps(final_data, ensure_ascii=False))
    return {'message': 'Results saved.'}

@docx_app.post('/save/batch')
async def docx_save_batch_result(data: dict, db: docx_Session=docx_Depends(docx_get_db)):
    task_ids = docx_normalize_task_ids(data.get('task_ids', []))
    if not task_ids:
        raise docx_HTTPException(status_code=400, detail='No task IDs provided.')
    tasks = db.query(docx_ParseTask).filter(docx_ParseTask.task_id.in_(task_ids)).all()
    if not tasks:
        raise docx_HTTPException(status_code=404, detail='Task not found.')
    if data.get('mode') == 'rows':
        final_data = {'mode': 'rows', 'columns': data.get('columns', []), 'rows': data.get('rows', []), 'source_file': data.get('source_file', ''), 'source_columns': data.get('source_columns', []), 'user_requirement': data.get('user_requirement', '')}
    else:
        final_data = {'mode': 'fields', 'fields': data.get('fields', {}), 'user_requirement': data.get('user_requirement', '')}
    batch_id = str(data.get('batch_id', '')).strip() or docx_build_batch_id(task_ids)
    summary_payload = {'batch_id': batch_id, 'task_ids': task_ids, 'result': final_data, 'updated_at': int(docx_time.time())}
    docx_save_batch_summary(batch_id, summary_payload)
    stmt = update(docx_ParseTask).where(docx_ParseTask.task_id.in_(task_ids),
                                       docx_ParseTask.status.in_(['uploaded', 'processing'])).values(status='completed')
    write_with_retry(db, lambda: db.execute(stmt))
    return {'message': f'Batch results saved for {len(tasks)} tasks.', 'saved_task_ids': [task.task_id for task in tasks], 'batch_id': batch_id}

@docx_app.get('/export/excel')
async def docx_export_excel(task_id: str, db: docx_Session=docx_Depends(docx_get_db)):
    task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == task_id).first()
    if not task or not task.result_json:
        raise docx_HTTPException(status_code=404, detail='Task not found or no data available for export.')
    saved_data = docx_json.loads(task.result_json)
    if saved_data.get('mode') == 'rows':
        df = docx_pd.DataFrame(docx_get_full_rows_or_error(saved_data))
    else:
        fields = saved_data.get('fields', {})
        flat_data = {key: info.get('value', '') for key, info in fields.items() if isinstance(info, dict)}
        df = docx_pd.DataFrame([flat_data])
    output_path = str(storage.history_path(f'Smart_Extraction_Results_{task_id}.xlsx'))
    docx_save_dataframe_to_excel_with_format(df, output_path, user_requirement=str(saved_data.get('user_requirement', '') or ''), format_config=saved_data.get('format_instructions'))
    return docx_FileResponse(output_path, filename=docx_os.path.basename(output_path))

@docx_app.get('/export/excel/batch')
async def docx_batch_export_excel(task_ids: str, db: docx_Session=docx_Depends(docx_get_db)):
    id_list = [t.strip() for t in task_ids.split(',') if t.strip()]
    if not id_list:
        raise docx_HTTPException(status_code=400, detail='No task IDs provided.')
    frames = []
    source_files = []
    for t_id in id_list:
        task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == t_id).first()
        if not task or not task.result_json:
            continue
        saved_data = docx_json.loads(task.result_json)
        if saved_data.get('mode') == 'rows':
            df = docx_pd.DataFrame(docx_get_full_rows_or_error(saved_data))
        else:
            fields = saved_data.get('fields', {})
            flat_data = {key: info.get('value', '') for key, info in fields.items() if isinstance(info, dict)}
            df = docx_pd.DataFrame([flat_data])
        if not df.empty:
            source_files.append(task.file_name)
            frames.append(df)
    if not frames:
        raise docx_HTTPException(status_code=404, detail='No data available yet. Parsing may still be in progress.')
    source_label = 'Source file'
    while any(source_label in frame.columns for frame in frames):
        source_label += ' (input)'
    for frame, filename in zip(frames, source_files):
        frame.insert(0, source_label, filename)
    output_path = str(storage.history_path(f'Batch_Export_{str(docx_uuid.uuid4())[:8]}.xlsx'))
    combined_df = docx_pd.concat(frames, ignore_index=True)
    combined_requirement = '\n'.join((str(docx_json.loads(task.result_json).get('user_requirement', '') or '') for task in [db.query(docx_ParseTask).filter(docx_ParseTask.task_id == t_id).first() for t_id in id_list] if task and task.result_json))
    docx_save_dataframe_to_excel_with_format(combined_df, output_path, user_requirement=combined_requirement, format_config=docx_parse_table_format_instructions(combined_requirement))
    return docx_FileResponse(output_path, filename=docx_os.path.basename(output_path))

@docx_app.post('/autofill')
async def docx_auto_fill_template(task_id: str=docx_Form(...), template_file: docx_UploadFile=docx_File(...), db: docx_Session=docx_Depends(docx_get_db)):
    task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == task_id).first()
    if not task or not task.result_json:
        raise docx_HTTPException(status_code=404, detail='Task not found or results not ready.')
    saved_data = docx_json.loads(task.result_json)
    name = storage.safe_filename(template_file.filename)
    prefix = f'temp_{task_id}_{docx_uuid.uuid4().hex[:8]}'
    user_template_path = storage.save_upload(template_file, prefix, storage.TEMPLATE_TYPES)
    try:
        ext = docx_os.path.splitext(name)[1].lower()
        output_filename = f'{task_id}_Filled_{name}'
        output_path = str(storage.history_path(output_filename))
        if ext == '.xlsx':
            if saved_data.get('mode') == 'rows':
                rows_data = docx_get_full_rows_or_error(saved_data)
                fill_payload = dict(saved_data)
                fill_payload['rows'] = rows_data
                fill_result = docx_autofill_excel_flex(user_template_path, output_path, fill_payload, engine_name='DeepSeek')
            else:
                fields = saved_data.get('fields', {})
                flat_data = {k: v.get('value', '') if isinstance(v, dict) else v for k, v in fields.items()}
                fill_result = docx_autofill_excel_flex(user_template_path, output_path, {'mode': 'fields', 'flat_data': flat_data, 'user_requirement': saved_data.get('user_requirement', ''), 'format_instructions': saved_data.get('format_instructions')}, engine_name='DeepSeek')
            if fill_result['placeholder_hits'] == 0 and fill_result['header_hits'] == 0:
                raise docx_HTTPException(status_code=400, detail={'message': 'No placeholders or matching column headers found in the template.', 'diagnostics': fill_result})
        elif ext == '.docx':
            if saved_data.get('mode') == 'rows':
                rows_data = docx_get_full_rows_or_error(saved_data)
                filtered_rows, requirement_diag = docx_apply_requirement_filters(rows_data, saved_data.get('user_requirement', '') if isinstance(saved_data, dict) else '')
                effective_rows = filtered_rows if filtered_rows else rows_data
                fill_result = docx_fill_rows_into_docx_tables_by_group(user_template_path, output_path, effective_rows)
                fill_result['requirement_filtering'] = requirement_diag
                if fill_result.get('write_hits', 0) == 0:
                    fill_result = docx_fill_rows_into_docx_table_auto(user_template_path, output_path, effective_rows)
                    fill_result['requirement_filtering'] = requirement_diag
                if fill_result.get('write_hits', 0) == 0:
                    raise docx_HTTPException(status_code=400, detail={'message': 'No writable table found in the DOCX template, or the template sections could not be matched to the data groups.', 'diagnostics': fill_result})
            else:
                fields = saved_data.get('fields', {})
                flat_data = {k: v.get('value', '') if isinstance(v, dict) else v for k, v in fields.items()}
                replace_hits = docx_replace_docx_placeholders(user_template_path, output_path, flat_data)
                if replace_hits == 0:
                    raise docx_HTTPException(status_code=400, detail='No {field} placeholders found in the DOCX template.')
        else:
            raise docx_HTTPException(status_code=400, detail='Select an .xlsx or .docx template.')
    finally:
        docx_safe_remove_file(user_template_path)
    return {'message': 'Template filled successfully.', 'download_url': f'/download/{output_filename}'}

@docx_app.post('/autofill/batch')
async def docx_batch_auto_fill_template(task_ids: str=docx_Form(...), template_file: docx_UploadFile=docx_File(...), db: docx_Session=docx_Depends(docx_get_db)):
    id_list = [t.strip() for t in task_ids.split(',') if t.strip()]
    if not id_list:
        raise docx_HTTPException(status_code=400, detail='No task IDs provided.')
    task_results = []
    for t_id in id_list:
        task = db.query(docx_ParseTask).filter(docx_ParseTask.task_id == t_id).first()
        if task and task.result_json:
            task_results.append(docx_json.loads(task.result_json))
    if not task_results:
        raise docx_HTTPException(status_code=404, detail='No valid extracted data found.')
    batch_task_id = str(docx_uuid.uuid4())[:8]
    clean_template_name = storage.safe_filename(template_file.filename)
    output_filename = f'Combined_Results_{batch_task_id}_{clean_template_name}'
    output_path = str(storage.history_path(output_filename))
    user_template_path = storage.save_upload(template_file, f'batch_{batch_task_id}', {'.xlsx'})
    try:
        _, ext = docx_os.path.splitext(clean_template_name)
        ext = ext.lower()
        if ext != '.xlsx':
            raise docx_HTTPException(status_code=400, detail='Batch templates must be .xlsx files.')
        template_info = docx_extract_template_headers_from_workbook(user_template_path)
        template_fields = template_info.get('headers', [])
        merged_rows: docx_List[docx_Dict[str, docx_Any]] = []
        for item in task_results:
            if item.get('mode') == 'rows':
                merged_rows.extend(item.get('rows', []))
        if merged_rows:
            fill_result = docx_autofill_excel_flex(user_template_path, output_path, {'mode': 'rows', 'rows': merged_rows, 'columns': template_fields}, engine_name='DeepSeek')
        else:
            merged_flat_data = {}
            for item in task_results:
                fields = item.get('fields', {})
                for k, v in fields.items():
                    val = v.get('value', '') if isinstance(v, dict) else v
                    if val and str(val).strip() not in ['', 'None']:
                        merged_flat_data[k] = val
            fill_result = docx_autofill_excel_flex(user_template_path, output_path, {'mode': 'fields', 'flat_data': merged_flat_data}, engine_name='DeepSeek')
        if fill_result.get('placeholder_hits', 0) == 0 and fill_result.get('header_hits', 0) == 0:
            raise docx_HTTPException(status_code=400, detail={'message': 'No placeholders or matching column headers found in the template.', 'diagnostics': fill_result, 'template_fields': template_fields})
    finally:
        docx_safe_remove_file(user_template_path)
    return {'message': 'Results combined and template filled successfully.', 'download_url': f'/download/{output_filename}'}

@docx_app.get('/favicon.ico')
async def docx_favicon():
    return docx_Response(status_code=204)

@docx_app.post('/test_file/retain_success')
@docx_app.get('/test_file/retain_success')
async def docx_retain_success_test_files(db: docx_Session=docx_Depends(docx_get_db)):
    return docx_retain_success_history_files(db=db)

@docx_app.post('/test_file/cleanup_uploaded')
@docx_app.get('/test_file/cleanup_uploaded')
async def docx_cleanup_uploaded_test_files(db: docx_Session=docx_Depends(docx_get_db)):
    return docx_retain_success_history_files(db=db)

@docx_app.get('/download/{filename}')
async def docx_download_file(filename: str):
    return storage.download_history_file(filename)

@docx_app.get('/health')
async def docx_health_check():
    return {'status': 'healthy', 'module': 'docx'}
