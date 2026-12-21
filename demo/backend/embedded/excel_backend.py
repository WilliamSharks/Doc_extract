# -*- coding: utf-8 -*-
"""Excel parsing functions and internal compatibility routes for the unified API."""
from contextlib import closing, contextmanager
from io import StringIO
from itertools import chain, islice
import math
from zipfile import ZipFile

from backend.llm_gateway import resolve_backend_engine as _a23_resolve_backend_engine, task_error_message

from fastapi import UploadFile as excel_UploadFile, File as excel_File, Form as excel_Form, Depends as excel_Depends, HTTPException as excel_HTTPException, BackgroundTasks as excel_BackgroundTasks
from backend.api_security import checked_task_ids, create_app, validate_save
from backend import file_storage as storage
from backend import excel_layout, excel_segments, finance
from backend.template_matching import apply_mapping, align_rows, detail_rows, formula_value, is_blank, mapping_preview, match_headers
from backend.parser import (
    DocumentReadError, TEXT_EXTENSIONS, WordLayout, office_source, read_docx_file, read_text_file, require_document_text,
)
from backend.llm_gateway import public_task_result, redact_model_text, task_result_json, task_status_response
from backend.model_endpoint import MODEL_MAX_RETRIES, model_http_client, ModelRequestError, model_request_errors, model_request_timeout, validate_base_url
from fastapi.responses import FileResponse as excel_FileResponse, Response as excel_Response
from sqlalchemy.orm import Session as excel_Session
from backend.database import BatchResult, save_batch_result
from typing import List as excel_List, Dict as excel_Dict, Any as excel_Any, Tuple as excel_Tuple, Union as excel_Union
import openpyxl as excel_openpyxl
from openpyxl.reader.excel import ExcelReader, ReadOnlyWorksheet
import os as excel_os
import docx as excel_docx
import uuid as excel_uuid
import json as excel_json
import pandas as excel_pd
import re as excel_re
import time as excel_time
import html as excel_html
from copy import copy as excel_copy
from backend.database import cancel_parse_task, create_parse_tasks, update_task, get_db as excel_get_db, ParseTask as excel_ParseTask
from backend.llm_controller import analyze_document as excel__primary_analyze_document
import logging as excel_logging
excel_app = create_app(title='Smart Document Extraction - Template API')
excel_logger = excel_logging.getLogger(__name__)

def excel__read_file_for_langchain(file_path: str) -> str:
    """Read source content for model requests, including the Word adapter."""
    borrowed = hasattr(file_path, 'read')
    ext = excel_os.path.splitext(str(getattr(file_path, 'name', file_path)))[1].lower()
    if borrowed and ext not in ('.docx', '.xlsx'):
        # Other adapters dispatch by path, including the PDF fallback to this reader.
        raise DocumentReadError('Unsupported file format.')
    if ext in TEXT_EXTENSIONS or ext == '.py':
        return require_document_text(read_text_file(file_path))
    if ext == '.pdf':
        # A Word template may select the Word adapter for a PDF source.
        from .pdf_backend import pdf__read_file_for_langchain
        return pdf__read_file_for_langchain(file_path)
    if ext == '.docx':
        return read_docx_file(file_path)
    try:
        if ext == '.xlsx':
            with _source_workbook(file_path) as wb:
                chunks = []
                for ws in excel_layout.selected_sheets(wb)[:3]:
                    excel_layout.inspect_sheet(ws, include_merges=False)
                    ws.reset_dimensions()  # Avoid padding sparse rows to an inflated worksheet width.
                    rows = []
                    for row in ws.iter_rows(max_row=80):
                        # Keep the column positions below merged anchors and
                        # around uncached formulas. Only trim empty row tails.
                        vals = [excel__source_text(excel_layout.source_value(cell)) for cell in row]
                        if sum(map(len, vals)) > _XLSX_ROW_CHARS:
                            raise DocumentReadError(_XLSX_LIMIT)
                        while vals and not vals[-1]:
                            vals.pop()
                        if vals:
                            rows.append(' | '.join(vals))
                    if rows:
                        chunks.append(f'[Sheet] {ws.title}')
                        chunks.extend(rows)
                return require_document_text('\n'.join(chunks))
    except DocumentReadError:
        raise
    except Exception as extract_err:
        raise DocumentReadError('Could not read the Office document. Check the file and upload it again.') from extract_err
    raise DocumentReadError('Unsupported file format.')

def excel__langchain_model_kwargs(engine_name: str) -> dict:
    from backend.llm_gateway import model_kwargs_from_engine
    return model_kwargs_from_engine(engine_name)

def excel__analyze_document_with_langchain(file_path: str, engine_name: str, user_requirement: str) -> str:
    try:
        from langchain_core.prompts import ChatPromptTemplate
        from langchain_openai import ChatOpenAI
    except Exception as import_err:
        raise RuntimeError('The primary parser failed and LangChain is unavailable.') from import_err
    document_text = excel__read_file_for_langchain(file_path)
    model_kwargs = excel__langchain_model_kwargs(engine_name)
    if not model_kwargs.get('api_key'):
        raise RuntimeError('The primary parser failed and no API key is configured for LangChain.')
    prompt = ChatPromptTemplate.from_messages([('system', '你是稳定、保守、可复现的文档结构化抽取助手。必须严格按用户要求和模板表头抽取；只输出合法 JSON；禁止解释、前言、备注、Markdown、代码块。不得凭空增删记录；同一输入重复运行时，记录粒度、字段名和记录数量应保持一致。'), ('human', '用户要求：\n{user_requirement}\n\n文件名：{filename}\n\n文档内容：\n{document_text}')])
    base_url = validate_base_url(model_kwargs['base_url'], model_kwargs['provider_type'])
    with model_http_client() as client, model_request_errors():
        llm = ChatOpenAI(model=model_kwargs['model'], base_url=base_url, api_key=model_kwargs['api_key'], temperature=0,
                         http_client=client, timeout=model_request_timeout(), max_retries=MODEL_MAX_RETRIES)
        chain = prompt | llm
        storage.ensure_parse_active()
        response = chain.invoke({'user_requirement': user_requirement, 'filename': excel_os.path.basename(file_path), 'document_text': document_text[:120000]})
    return redact_model_text(str(getattr(response, 'content', response)), model_kwargs)

def excel_analyze_document(file_path: str, engine: str='DeepSeek', user_requirement: str='') -> str:
    try:
        return excel__primary_analyze_document(file_path, engine=engine, user_requirement=user_requirement)
    except (TimeoutError, ModelRequestError):
        raise
    except Exception as primary_err:
        storage.ensure_parse_active()
        excel_logger.debug('Switching to the LangChain parser (%s).', type(primary_err).__name__)
        try:
            return excel__analyze_document_with_langchain(file_path=file_path, engine_name=engine, user_requirement=user_requirement)
        except (DocumentReadError, TimeoutError, ModelRequestError):
            raise
        except Exception as fallback_err:
            raise ModelRequestError('Parsing failed. Check the document and model settings.', 'model') from fallback_err
excel_EXCEL_MAX_ROWS = int(excel_os.getenv('EXCEL_EXTRACT_MAX_ROWS', '0'))
excel_EXCEL_PREVIEW_ROWS = int(excel_os.getenv('EXCEL_PREVIEW_ROWS', '50'))
excel_EXCEL_HEADER_SCAN_LIMIT = int(excel_os.getenv('EXCEL_HEADER_SCAN_LIMIT', '200'))

def excel__effective_scan_limit(total: int, configured: int) -> int:
    if total <= 0:
        return 0
    if configured <= 0:
        return total
    return min(total, configured)

def excel__refresh_rows_metadata(payload: excel_Dict[str, excel_Any], preview_limit: int=excel_EXCEL_PREVIEW_ROWS) -> excel_Dict[str, excel_Any]:
    """Keep rows-related metadata consistent after filtering or normalization."""
    if not isinstance(payload, dict) or payload.get('mode') != 'rows':
        return payload
    rows = [row for row in payload.get('rows', []) or [] if isinstance(row, dict)]
    payload['rows'] = rows
    payload['preview_rows'] = rows[:preview_limit] if preview_limit and preview_limit > 0 else rows[:]
    payload['row_count'] = len(rows)
    return payload

def excel_upsert_batch_result(db: excel_Session, batch_id: str, task_ids: excel_List[str], result_data: excel_Dict[str, excel_Any]):
    save_batch_result(db, batch_id, excel_json.dumps(task_ids, ensure_ascii=False),
                      excel_json.dumps(result_data, ensure_ascii=False))


def excel_get_batch_result(db: excel_Session, batch_id: str):
    row = db.get(BatchResult, batch_id)
    if not row:
        return None
    return {'batch_id': row.batch_id, 'task_ids_json': row.task_ids_json, 'result_json': row.result_json}

def excel_normalize_label(text: str) -> str:
    if text is None:
        return ""
    text = str(text).strip().lower().replace("\n", "").replace("\r", "")
    text = excel_re.sub(r"\s+", "", text)
    text = excel_re.sub(r"[()（）\[\]【】{}<>《》'\"`·,，。:：;；/\\|_\-]", "", text)
    return text

def excel_get_full_rows_or_error(saved_data: excel_Dict[str, excel_Any]) -> excel_List[excel_Dict[str, excel_Any]]:
    """Return full rows only; never use preview_rows for export or template filling."""
    rows = saved_data.get('rows', []) if isinstance(saved_data, dict) else []
    if isinstance(rows, list) and rows:
        return rows
    preview_rows = saved_data.get('preview_rows', []) if isinstance(saved_data, dict) else []
    if isinstance(preview_rows, list) and preview_rows:
        raise excel_HTTPException(status_code=409, detail={'message': 'The results contain only preview_rows. Parse the source file again and save all rows before exporting or filling a template.', 'preview_row_count': len(preview_rows)})
    raise excel_HTTPException(status_code=404, detail='Full rows are required to export or fill a template.')
excel_TRACE_DOCUMENT_HTML_LIMIT = int(excel_os.getenv('TRACE_DOCUMENT_HTML_LIMIT', '700000'))
excel_TRACE_ITEM_LIMIT = int(excel_os.getenv('TRACE_ITEM_LIMIT', '800'))
excel_TRACE_XLSX_MAX_SHEETS = int(excel_os.getenv('TRACE_XLSX_MAX_SHEETS', '5'))
excel_TRACE_XLSX_MAX_ROWS = int(excel_os.getenv('TRACE_XLSX_MAX_ROWS', '240'))
excel_TRACE_XLSX_MAX_COLS = int(excel_os.getenv('TRACE_XLSX_MAX_COLS', '60'))
excel_TRACE_TEXT_MAX_LINES = int(excel_os.getenv('TRACE_TEXT_MAX_LINES', '4000'))

# Soft preview settings can be raised or disabled. These absolute budgets
# remain in force for XLSX even then, including for direct and legacy callers.
_XLSX_PREVIEW_ROWS = 10_000
_XLSX_PREVIEW_COLS = 256
_XLSX_PREVIEW_SHEETS = 64
_XLSX_PREVIEW_CELLS = 150_000
_XLSX_PREVIEW_CHARS = 20_000_000
_XLSX_TRACE_ITEMS = 40_000
_XLSX_ROW_CHARS = 65_536
_XLSX_RESULT_ROWS = 200_000
_XLSX_HEADER_ROWS = 10_000
_XLSX_RESULT_CELLS = 1_500_000
_XLSX_RESULT_CHARS = 32 * 1024 * 1024
_XLSX_LIMIT = 'The Excel workbook exceeds the safe processing limit. Split it into smaller files and try again.'
_INVALID_SEGMENT = 'Invalid worksheet or source preview range.'


class _StreamingSheet(ReadOnlyWorksheet):
    segment_offset = None

    def _get_source(self):
        if self.segment_offset is not None:
            return excel_segments.source(self.parent._archive, self._worksheet_path, self.segment_offset)
        return super()._get_source()

    def _get_size(self):
        # openpyxl 3.1 scans the whole XML looking for a missing dimension,
        # even when a caller only requests the first few rows.
        self.reset_dimensions()


class _SourceReader(ExcelReader):
    """Read the worksheet streams without opening them until requested."""
    def read_worksheets(self):
        for sheet, rel in self.parser.find_sheets():
            if 'chartsheet' in rel.Type:
                continue
            if rel.TargetMode == 'External' or not rel.Type.endswith('/worksheet') or rel.target not in self.valid_files:
                raise ValueError('Invalid worksheet reference.')
            ws = _StreamingSheet(self.wb, sheet.name, rel.target, self.shared_strings)
            ws.sheet_state = sheet.state
            self.wb._sheets.append(ws)


@contextmanager
def _source_workbook(source, *, streaming=False):
    """Bound workbook-wide XML tables that openpyxl materializes even in read-only mode."""
    with office_source(source) as stream:
        with ZipFile(stream) as archive:
            for part in archive.infolist():
                if part.filename in ('xl/sharedStrings.xml', 'xl/styles.xml', 'xl/workbook.xml'):
                    maximum = 24 if part.filename == 'xl/sharedStrings.xml' else 4
                    if part.file_size > maximum * 1024 * 1024:
                        raise DocumentReadError(_XLSX_LIMIT)
        if streaming:
            reader = _SourceReader(stream, data_only=True, read_only=True, keep_links=False)
            with reader.archive:
                reader.read()
                yield reader.wb
            return
        with closing(excel_openpyxl.load_workbook(
                stream, data_only=True, read_only=True, keep_links=False)) as wb:
            yield wb

def excel__trace_escape(value: excel_Any) -> str:
    return excel_html.escape(str(value if value is not None else ''), quote=True)

def excel__trace_norm(value: excel_Any) -> str:
    excel_text = str(value if value is not None else '').strip()
    excel_text = excel_text.replace('，', ',')
    excel_text = excel_re.sub('[\\s,]+', '', excel_text)
    return excel_text.lower()

def excel__trace_clip(value: excel_Any, limit: int=1200) -> str:
    excel_text = str(value if value is not None else '').strip()
    return excel_text[:limit]

def excel__trace_effective_limit(total: int, configured: int) -> int:
    """Return the effective trace preview size. configured <= 0 means unlimited; use carefully for trace pages."""
    try:
        total_value = max(0, int(total or 0))
    except Exception:
        total_value = 0
    try:
        configured_value = int(configured or 0)
    except Exception:
        configured_value = 0
    if configured_value <= 0:
        return total_value
    return min(total_value, configured_value)

def excel__trace_item_limit_reached(items: excel_List[excel_Dict[str, excel_Any]]) -> bool:
    return excel_TRACE_ITEM_LIMIT > 0 and len(items) >= excel_TRACE_ITEM_LIMIT

_TRACE_TRUNCATED = ('<div class="trace-source-truncated">Only part of this document is shown. '
                    'Results and exports remain complete. To expand the preview, increase '
                    'TRACE_DOCUMENT_HTML_LIMIT. Avoid setting it to 0 for large files.</div>')


def excel__trace_append_limited(parts: excel_List[str], html_text: str) -> bool:
    if excel_TRACE_DOCUMENT_HTML_LIMIT > 0:
        current_len = sum((len(p) for p in parts))
        if current_len + len(html_text) > excel_TRACE_DOCUMENT_HTML_LIMIT:
            parts.append(_TRACE_TRUNCATED)
            return False
    parts.append(html_text)
    return True


class _TraceRow:
    """Expand scoring metadata only for shortlisted rows of a copied result."""
    __slots__ = ('title', 'number', 'headers', 'values', 'inherited')

    def __init__(self, title, number, headers, values):
        self.title = title
        self.number = number
        self.headers = headers
        self.values = values
        self.inherited = None

    def value(self, col):
        if self.inherited and col in self.inherited:
            return self.inherited[col]['value']
        return self.values[col - 1] if 0 < col <= len(self.values) else ''

    def inherit(self, column, cell):
        if not excel__trace_norm(self.value(column)):
            if self.inherited is None:
                self.inherited = {}
            self.inherited.setdefault(column, cell)

    def norms(self):
        for value in self.values:
            if value:
                yield excel__trace_norm(value)
        if self.inherited:
            for cell in self.inherited.values():
                yield cell['norm']

    def _cell(self, column, value, norm, row_text, row_norm):
        header, header_norm = self.headers.get(column, ('', ''))
        selector = f'{self.title}!{excel_openpyxl.utils.get_column_letter(column)}{self.number}'
        return {'selector': selector, 'value': value, 'norm': norm, 'row_text': row_text,
                'row_norm': row_norm, 'sheet': self.title, 'row': self.number, 'col': column,
                'header': header, 'header_norm': header_norm}

    def anchor(self, column):
        value = self.value(column)
        norm = excel__trace_norm(value)
        if norm:
            row_text = ' '.join(v.strip() for v in self.values if v.strip())
            return self._cell(column, value, norm, row_text, excel__trace_norm(row_text))

    def expand(self):
        row_text = ' '.join(v.strip() for v in self.values if v.strip())
        row_norm = excel__trace_norm(row_text)
        cells = [self._cell(column, value, norm, row_text, row_norm)
                 for column, value in enumerate(self.values, 1) if (norm := excel__trace_norm(value))]
        if self.inherited:
            cells.extend(self.inherited.values())
        return {'selector': f'{self.title}!{self.number}', 'sheet': self.title, 'row': self.number,
                'cells': cells, 'row_text': row_text, 'row_norm': row_norm,
                'by_col': {c['col']: c for c in cells}}


class _StoredTraceRow:
    """Adapter for legacy callers supplying a flat list of rich cells."""
    __slots__ = ('title', 'number', 'source')

    def __init__(self, source):
        self.title, self.number = source['sheet'], source['row']
        self.source = source
        source['by_col'] = {cell.get('col'): cell for cell in source['cells']}

    def value(self, col):
        return str(self.source['by_col'].get(col, {}).get('value', ''))

    def anchor(self, column):
        return self.source['by_col'].get(column)

    def inherit(self, column, cell):
        if column not in self.source['by_col']:
            self.source['by_col'][column] = cell
            self.source['cells'].append(cell)

    def norms(self):
        return (cell.get('norm') for cell in self.source['cells'])

    def expand(self):
        return self.source


class _ExcelPreviewIndex(dict):
    """Retain compact rows until a legacy caller requests the rich cell list."""
    def __init__(self):
        super().__init__()
        self.sheets = {}

    def rows(self):
        for title, (headers, rendered) in self.sheets.items():
            for number, values in rendered.items():
                yield _TraceRow(title, number, headers, values)

    def __missing__(self, key):
        if key != '__cells__':
            raise KeyError(key)
        self[key] = [cell for row in self.rows() for cell in row.expand()['cells']]
        return self[key]

    def get(self, key, default=None):
        return self[key] if key == '__cells__' else super().get(key, default)


def _xlsx_fragment(title, number, values, records=None):
    """Build only a bounded row. Escaping can amplify the size of a single cell."""
    row_text = ' '.join(value.strip() for value in values if value.strip())
    if not row_text:
        return '', ''
    row_norm = excel__trace_norm(row_text)
    tag = 'th' if number == 1 else 'td'
    cells = []
    for column, value in enumerate(values, 1):
        address = f'{excel_openpyxl.utils.get_column_letter(column)}{number}'
        norm = excel__trace_norm(value)
        if records is not None and norm and norm not in ('__cells__', '__spans__', '__native__'):
            records.append((norm, address))
        cells.append(f'<{tag} data-source-cell="{title}!{address}" data-source-sheet="{title}" '
                     f'data-source-row="{number}" data-source-col="{column}" '
                     f'data-source-norm="{excel__trace_escape(norm)}">{excel__trace_escape(value)}</{tag}>')
    return (f'<tr data-source-row="{title}!{number}" data-source-row-norm="{excel__trace_escape(row_norm)}">'
            f'{"".join(cells)}</tr>'), row_norm


def _xlsx_preview(sheets, filename, *, index=None, native=False, offset=0, limit=None):
    """Stream the requested physical rows plus one lookahead. A page needs no trace index."""
    segment = limit is not None
    row_limit = limit if segment else excel__trace_effective_limit(_XLSX_PREVIEW_ROWS, excel_TRACE_XLSX_MAX_ROWS)
    cols = excel__trace_effective_limit(_XLSX_PREVIEW_COLS, excel_TRACE_XLSX_MAX_COLS)
    cap = excel__trace_effective_limit(_XLSX_PREVIEW_CHARS, excel_TRACE_DOCUMENT_HTML_LIMIT)
    if segment:
        cap = min(cap, 1_000_000)
    capacity = _XLSX_PREVIEW_CELLS
    clipped = False
    next_offset = None
    parts = StringIO()
    filename = excel__trace_escape(filename)
    parts.write(f'<div class="trace-source-document trace-source-xlsx" data-source-file="{filename}">'
                f'<div class="trace-source-title">{filename}</div>')
    for ws in sheets:
        title = excel__trace_escape(ws.title)
        heading = (f'<section class="trace-source-sheet" data-source-sheet="{title}">'
                   f'<h3>{title}</h3><table class="trace-source-table"><tbody>')
        if not segment and parts.tell() + len(heading) > cap:
            clipped = True
            break
        parts.write(heading)
        headers, rendered = {}, {}
        if index is not None:
            if native:
                index['__native__'][ws.title] = headers, rendered
            else:
                spans, _ = excel_layout.inspect_sheet(ws, diagnose=False)
                index.setdefault('__spans__', {})[ws.title] = spans
                index.sheets[ws.title] = headers, rendered

        # Ignore inflated <dimension> values. Padding every sparse row to
        # XFD or trusting an undersized dimension would corrupt the window.
        ws.reset_dimensions()
        stop = min(1_048_576, offset + row_limit)
        number = offset
        with closing(ws.iter_rows(min_row=offset + 1, max_row=stop + 1)) as rows:
            for number, row in enumerate(rows, offset + 1):
                if number > stop:
                    if stop < 1_048_576:
                        next_offset = stop
                    break
                if len(row) > cols:
                    clipped = True
                values = tuple('' if c.value is None else str(excel_layout.source_value(c)) for c in row[:cols])
                if not values:
                    continue
                if len(values) > capacity or sum(map(len, values)) > _XLSX_ROW_CHARS:
                    clipped = True
                    # An oversize first row cannot fit even on its own. Move
                    # past it instead of advertising a non-advancing cursor.
                    if number == offset + 1:
                        continue
                    next_offset = number - 1
                    break
                records = [] if index is not None and not native else None
                fragment, norm = _xlsx_fragment(title, number, values, records)
                if not fragment:
                    continue
                if parts.tell() + len(fragment) > cap:
                    clipped = True
                    if number == offset + 1:
                        continue
                    next_offset = number - 1
                    break
                parts.write(fragment)
                capacity -= len(values)
                if index is None:
                    continue
                if not headers and number <= 12 and sum(bool(value.strip()) for value in values) >= 2:
                    headers.update((i, (v.strip(), excel__trace_norm(v))) for i, v in enumerate(values, 1) if v.strip())
                if native or norm:
                    rendered[number] = values
                if records:
                    for value, address in records:
                        index.setdefault(value, f'{ws.title}!{address}')
        if segment and offset and number == offset:
            raise excel_HTTPException(400, _INVALID_SEGMENT)
        parts.write('</tbody></table></section>')
        if capacity <= 0 or parts.tell() >= cap:
            clipped = True
            break
    if clipped and not segment:
        parts.write(_TRACE_TRUNCATED)
    parts.write('</div>')
    return parts.getvalue(), next_offset, clipped


def excel__build_xlsx_trace_source(file_path: str, source_filename: str, *, native=False) -> excel_Dict[str, excel_Any]:
    """Index only displayed rows. The raw file supplies later preview pages."""
    index = {'__cells__': [], '__native__': {}} if native else _ExcelPreviewIndex()
    with _source_workbook(file_path, streaming=True) as wb:
        sheets = excel_layout.selected_sheets(wb, diagnose=False)
        count = excel__trace_effective_limit(_XLSX_PREVIEW_SHEETS, excel_TRACE_XLSX_MAX_SHEETS)
        html, more, clipped = _xlsx_preview(sheets[:count], source_filename, index=index, native=native)
        return {'html': html, 'cell_index': index, 'type': 'xlsx',
                'segmented': clipped or more is not None or len(sheets) > count}


def excel_source_segment(file_path, source_filename, *, offset=0, limit=200, sheet=0):
    """Physical 0-based offset and sheet within the original worksheet selection."""
    if (any(type(n) is not int for n in (offset, limit, sheet)) or
            not 0 <= offset < 1_048_576 or not 1 <= limit <= 500 or sheet < 0):
        raise excel_HTTPException(400, _INVALID_SEGMENT)
    try:
        with _source_workbook(file_path, streaming=True) as wb:
            sheets = excel_layout.selected_sheets(wb, diagnose=False)
            if sheet >= len(sheets):
                raise excel_HTTPException(400, _INVALID_SEGMENT)
            sheets[sheet].segment_offset = offset
            html, more, clipped = _xlsx_preview([sheets[sheet]], source_filename, offset=offset, limit=limit)
            return dict(html=html, sheets=[ws.title for ws in sheets], sheet=sheet, offset=offset,
                        limit=limit, next_offset=more, truncated=clipped)
    except excel_HTTPException:
        raise
    except DocumentReadError as exc:
        raise excel_HTTPException(413 if str(exc) == _XLSX_LIMIT else 422, str(exc)) from None
    except OSError:
        raise
    except Exception:
        raise excel_HTTPException(422, 'Could not read the Excel workbook. Check the file and upload it again.') from None

def excel__build_docx_trace_source(file_path: str, source_filename: str) -> excel_Dict[str, excel_Any]:
    """Build DOCX preview with stable paragraph/block anchors plus table-cell indexes.

    Paragraphs are first-class provenance targets. This keeps natural-language DOCX
    locating deterministic instead of forcing the browser to rescan the whole preview.
    Existing table-cell indexing is preserved unchanged.
    """
    with office_source(file_path) as stream:
        document = excel_docx.Document(stream)
    layout = WordLayout(document)
    cell_index: excel_Dict[str, excel_Any] = {'__cells__': [], '__blocks__': []}
    parts: excel_List[str] = [f'<div class="trace-source-document trace-source-docx" data-source-file="{excel__trace_escape(source_filename)}">', f'<div class="trace-source-title">{excel__trace_escape(source_filename)}</div>']
    for idx, para in enumerate(document.paragraphs):
        excel_text = str(para.text or '').strip()
        if not excel_text:
            continue
        selector = f'p{idx}'
        norm = excel__trace_norm(excel_text)
        cell_index['__blocks__'].append({'selector': selector, 'value': excel_text, 'text': excel_text, 'norm': norm, 'type': 'paragraph', 'index': idx})
        if not excel__trace_append_limited(parts, f'<p data-source-block="{excel__trace_escape(selector)}" data-source-norm="{excel__trace_escape(norm)}">{excel__trace_escape(excel_text)}</p>'):
            break
    for table_idx, table in enumerate(document.tables):
        if not excel__trace_append_limited(parts, f'<section class="trace-source-sheet" data-source-table="{table_idx}"><h3>Table {table_idx + 1}</h3><table class="trace-source-table"><tbody>'):
            break
        header_by_col: excel_Dict[int, str] = {}
        for row_idx, row_texts in enumerate(layout.table_rows(table)):
            if row_idx == 0:
                header_by_col = dict(enumerate(row_texts))
            row_non_empty = [excel_text for excel_text in row_texts if excel_text]
            if not row_non_empty:
                continue
            row_text = ' '.join(row_non_empty)
            row_norm = excel__trace_norm(row_text)
            cells = []
            for col_idx, excel_text in enumerate(row_texts):
                selector = f't{table_idx}-r{row_idx}-c{col_idx}'
                norm = excel__trace_norm(excel_text)
                header_text = header_by_col.get(col_idx, '')
                if norm:
                    if norm not in cell_index:
                        cell_index[norm] = selector
                    cell_index['__cells__'].append({'selector': selector, 'value': excel_text, 'norm': norm, 'row_text': row_text, 'row_norm': row_norm, 'sheet': f'Table {table_idx + 1}', 'row': row_idx + 1, 'col': col_idx + 1, 'header': header_text, 'header_norm': excel__trace_norm(header_text)})
                tag = 'th' if row_idx == 0 else 'td'
                cells.append(f'<{tag} data-source-block="{excel__trace_escape(selector)}" data-source-cell="{excel__trace_escape(selector)}" data-source-row="{row_idx + 1}" data-source-col="{col_idx + 1}" data-source-norm="{excel__trace_escape(norm)}">{excel__trace_escape(excel_text)}</{tag}>')
            if not excel__trace_append_limited(parts, f'<tr data-source-row="t{table_idx}-r{row_idx}" data-source-row-norm="{excel__trace_escape(row_norm)}">{"".join(cells)}</tr>'):
                break
        if not excel__trace_append_limited(parts, '</tbody></table></section>'):
            break
    parts.append('</div>')
    return {'html': ''.join(parts), 'cell_index': cell_index, 'type': 'docx'}

def excel__build_text_trace_source(file_path: str, source_filename: str) -> excel_Dict[str, excel_Any]:
    raw_text = excel__read_file_for_langchain(file_path)
    cell_index: excel_Dict[str, excel_Any] = {'__cells__': [], '__blocks__': []}
    parts: excel_List[str] = [f'<div class="trace-source-document trace-source-text" data-source-file="{excel__trace_escape(source_filename)}">', f'<div class="trace-source-title">{excel__trace_escape(source_filename)}</div>']
    all_lines = str(raw_text or '').splitlines()
    for idx, line in enumerate(all_lines[:excel__trace_effective_limit(len(all_lines), excel_TRACE_TEXT_MAX_LINES)]):
        excel_text = line.strip()
        if not excel_text:
            continue
        selector = f'l{idx}'
        norm = excel__trace_norm(excel_text)
        cell_index['__blocks__'].append({'selector': selector, 'value': excel_text, 'text': excel_text, 'norm': norm, 'type': 'line', 'index': idx})
        if not excel__trace_append_limited(parts, f'<p data-source-block="{excel__trace_escape(selector)}" data-source-norm="{excel__trace_escape(norm)}">{excel__trace_escape(excel_text)}</p>'):
            break
    parts.append('</div>')
    return {'html': ''.join(parts), 'cell_index': cell_index, 'type': 'text'}

def excel_build_source_trace_document(file_path: str, source_filename: str, *, native=False) -> excel_Dict[str, excel_Any]:
    ext = excel_os.path.splitext(str(file_path).lower())[1]
    try:
        if ext == '.xlsx':
            return excel__build_xlsx_trace_source(file_path, source_filename, native=native)
        if ext == '.docx':
            return excel__build_docx_trace_source(file_path, source_filename)
        return excel__build_text_trace_source(file_path, source_filename)
    except Exception:
        return {'html': f'<div class="trace-source-document" data-source-file="{excel__trace_escape(source_filename)}"><div class="trace-source-title">{excel__trace_escape(source_filename)}</div><p>Could not generate the source preview.</p></div>', 'cell_index': {}, 'type': ext.lstrip('.') or 'unknown'}

def excel__trace_is_numeric_like(value: excel_Any) -> bool:
    excel_text = str(value if value is not None else '').strip().replace(',', '').replace('，', '')
    return bool(excel_re.fullmatch('[-+]?\\d+(?:\\.\\d+)?%?', excel_text))

def excel__trace_is_weak_locator_value(value: excel_Any) -> bool:
    norm = excel__trace_norm(value)
    if not norm:
        return True
    if excel__trace_is_numeric_like(value) and len(norm.replace('%', '')) <= 2:
        return True
    return len(norm) <= 1

def excel__trace_context_tokens(*values: excel_Any) -> excel_List[str]:
    tokens: excel_List[str] = []
    seen = set()

    def add(token: excel_Any):
        excel_text = str(token if token is not None else '').strip()
        if not excel_text:
            return
        norm = excel__trace_norm(excel_text)
        if not norm or norm in seen:
            return
        seen.add(norm)
        tokens.append(excel_text)
    for value in values:
        excel_text = str(value if value is not None else '').strip()
        if not excel_text:
            continue
        if len(excel_text) <= 120:
            add(excel_text)
        for part in excel_re.split('[\\s,，、;；/|]+', excel_text):
            add(part)
    return tokens

def excel__trace_token_weight(token: excel_Any) -> int:
    norm = excel__trace_norm(token)
    if not norm:
        return 0
    if excel__trace_is_numeric_like(token):
        return 3 if len(norm.replace('%', '')) <= 2 else 10
    if len(norm) >= 8:
        return 42
    if len(norm) >= 4:
        return 30
    if len(norm) >= 2:
        return 14
    return 3

def excel__trace_field_similarity_score(field_context: excel_Any, header: excel_Any) -> int:
    field_norm = excel__trace_norm(field_context)
    header_norm = excel__trace_norm(header)
    if not field_norm or not header_norm:
        return 0
    if field_norm == header_norm:
        return 50
    if field_norm in header_norm or header_norm in field_norm:
        return 28
    score = 0
    for token in excel__trace_context_tokens(field_context):
        token_norm = excel__trace_norm(token)
        if len(token_norm) >= 2 and token_norm in header_norm:
            score += 10
    return min(score, 30)

def excel__trace_numeric_canonical(value: excel_Any) -> str:
    text = str(value if value is not None else '').strip().replace('，', ',').replace(' ', '')
    if not excel_re.fullmatch(r'[-+]?\d[\d,]*(?:\.\d+)?%?', text):
        return ''
    return text.replace(',', '').lstrip('+')

def excel__trace_text_contains_value(source_text: excel_Any, value: excel_Any) -> bool:
    """Type-aware value matching; numeric values are matched as complete numbers."""
    value_text = str(value if value is not None else '').strip()
    if not value_text:
        return False
    canonical = excel__trace_numeric_canonical(value_text)
    if canonical:
        tokens = excel_re.findall(r'[-+]?\d[\d,，]*(?:\.\d+)?%?', str(source_text or ''))
        return any(excel__trace_numeric_canonical(token) == canonical for token in tokens)
    norm = excel__trace_norm(value_text)
    source_norm = excel__trace_norm(source_text)
    return bool(norm and source_norm and (norm == source_norm or norm in source_norm))

def excel__trace_blocks_from_index(cell_index: excel_Dict[str, excel_Any]) -> excel_List[excel_Dict[str, excel_Any]]:
    blocks = cell_index.get('__blocks__') if isinstance(cell_index, dict) else None
    return [b for b in (blocks or []) if isinstance(b, dict) and str(b.get('text') or b.get('value') or '').strip()]

def excel__trace_score_source_block_for_pairs(block: excel_Dict[str, excel_Any], pairs: excel_List[excel_Dict[str, excel_Any]]) -> excel_Tuple[int, excel_Dict[str, excel_Any]]:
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
        identity = excel__trace_is_identity_field_name(field)
        weak = excel__trace_is_weak_locator_value(value)
        if not excel__trace_text_contains_value(block_text, value):
            if identity and not weak:
                missing_identity_count += 1
            continue
        hit_count += 1
        if identity and not weak:
            identity_hit_count += 1
            score += 115 + excel__trace_row_value_weight(value)
        elif weak:
            weak_hit_count += 1
            score += 6
        elif excel__trace_is_numeric_like(value):
            numeric_hit_count += 1
            strong_hit_count += 1
            score += 34 + excel__trace_row_value_weight(value)
        else:
            strong_hit_count += 1
            score += 48 + excel__trace_row_value_weight(value)
        field_norm = excel__trace_norm(field)
        if field_norm and len(field_norm) >= 2 and field_norm in excel__trace_norm(block_text):
            score += 8
    identity_pairs = [p for p in pairs if excel__trace_is_identity_field_name(p.get('field')) and not excel__trace_is_weak_locator_value(p.get('value'))]
    strong_pairs = [p for p in pairs if not excel__trace_is_weak_locator_value(p.get('value'))]
    if hit_count == 0:
        return (-1, {'hit_count': 0})
    if identity_pairs and identity_hit_count == 0:
        return (-1, {'hit_count': hit_count, 'identity_hit_count': 0})
    if len(strong_pairs) >= 3 and strong_hit_count + identity_hit_count < 2:
        return (-1, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count})
    score += hit_count * 10 + identity_hit_count * 35 + min(strong_hit_count, 4) * 16 + min(numeric_hit_count, 4) * 5
    score -= missing_identity_count * 55
    return (score, {'hit_count': hit_count, 'identity_hit_count': identity_hit_count, 'strong_hit_count': strong_hit_count, 'numeric_hit_count': numeric_hit_count, 'weak_hit_count': weak_hit_count})

def excel__trace_find_block_for_result_row(cell_index: excel_Dict[str, excel_Any], row: excel_Dict[str, excel_Any], columns: excel_List[str]) -> excel_Dict[str, excel_Any]:
    if not isinstance(row, dict):
        return {'selector': '', 'confidence': 0}
    pairs = []
    for idx, col in enumerate(columns or list(row.keys())):
        value = row.get(col, '')
        if value is None or not str(value).strip() or str(value).strip() in {'—', '-'}:
            continue
        pairs.append({'field': str(col), 'value': str(value).strip(), 'col_index': idx})
    blocks = excel__trace_blocks_from_index(cell_index)
    if not pairs or not blocks:
        return {'selector': '', 'confidence': 0}
    ranked = []
    for block in blocks:
        score, details = excel__trace_score_source_block_for_pairs(block, pairs)
        if score >= 0:
            ranked.append((score, block, details))
    ranked.sort(key=lambda x: x[0], reverse=True)
    if not ranked:
        return {'selector': '', 'confidence': 0}
    best_score, best, details = ranked[0]
    second_score = ranked[1][0] if len(ranked) > 1 else -1
    strong_count = sum(1 for p in pairs if not excel__trace_is_weak_locator_value(p.get('value')))
    threshold = 105 if strong_count >= 2 else 82
    ambiguous = second_score >= 0 and best_score - second_score < 18
    selector = '' if best_score < threshold or ambiguous else str(best.get('selector') or '')
    return {'selector': selector, 'confidence': int(best_score), 'second_confidence': int(second_score), 'ambiguous': ambiguous, 'match_details': details, 'text': excel__trace_clip(best.get('text') or best.get('value') or '', 1500)}

def excel__trace_find_value_block_selector(cell_index: excel_Dict[str, excel_Any], value: excel_Any, row_context: excel_Any='', field_context: excel_Any='', row_label: excel_Any='') -> excel_Dict[str, excel_Any]:
    blocks = excel__trace_blocks_from_index(cell_index)
    if not blocks or not str(value or '').strip():
        return {'selector': '', 'confidence': 0}
    context_tokens = excel__trace_context_tokens(row_label, row_context)
    ranked = []
    for block in blocks:
        block_text = str(block.get('text') or block.get('value') or '')
        if not excel__trace_text_contains_value(block_text, value):
            continue
        score = 105 if not excel__trace_is_weak_locator_value(value) else 58
        block_norm = excel__trace_norm(block_text)
        for token in context_tokens:
            token_norm = excel__trace_norm(token)
            if not token_norm or excel__trace_is_weak_locator_value(token):
                continue
            if excel__trace_text_contains_value(block_text, token):
                score += min(42, excel__trace_token_weight(token))
        field_norm = excel__trace_norm(field_context)
        if field_norm and len(field_norm) >= 2 and field_norm in block_norm:
            score += 10
        ranked.append((score, block))
    ranked.sort(key=lambda x: x[0], reverse=True)
    if not ranked:
        return {'selector': '', 'confidence': 0}
    best_score, best = ranked[0]
    second_score = ranked[1][0] if len(ranked) > 1 else -1
    ambiguous = second_score >= 0 and best_score - second_score < (24 if excel__trace_is_weak_locator_value(value) else 14)
    selector = '' if ambiguous else str(best.get('selector') or '')
    return {'selector': selector, 'confidence': int(best_score), 'second_confidence': int(second_score), 'ambiguous': ambiguous, 'text': excel__trace_clip(best.get('text') or best.get('value') or '', 1500)}

def excel__trace_find_selector(cell_index: excel_Dict[str, excel_Any], value: excel_Any, row_context: excel_Any='', field_context: excel_Any='', row_label: excel_Any='', col_index: excel_Any=None, *, unique=False) -> str:
    """Resolve a source selector using value plus row/field context.

    Repeated short numeric values are intentionally not resolved by value alone;
    returning an empty selector is safer than jumping to the wrong row. The
    front-end can then use row-level fuzzy scoring over the rendered source table.
    """
    if not cell_index:
        return ''
    norm = excel__trace_norm(value)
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
        context_tokens = excel__trace_context_tokens(row_label, row_context)
        best_selector = ''
        best_score = -1
        for rec, exact in candidates:
            score = 220 if exact else 135
            row_norm = str(rec.get('row_norm') or '')
            cell_norm = str(rec.get('norm') or '')
            for token in context_tokens:
                token_norm = excel__trace_norm(token)
                if not token_norm:
                    continue
                if token_norm in row_norm:
                    score += excel__trace_token_weight(token)
                    if token_norm == cell_norm:
                        score += 10
            score += excel__trace_field_similarity_score(field_context, rec.get('header', ''))
            try:
                if col_index is not None and abs(int(rec.get('col', 0)) - int(col_index) - 1) <= 1:
                    score += 2
            except Exception:
                pass
            if score > best_score:
                best_score = score
                best_selector = str(rec.get('selector') or '')
            elif unique and score == best_score and best_selector != rec.get('selector'):
                best_selector = ''
        if len(candidates) > 1 and excel__trace_is_weak_locator_value(value):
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
                if excel__trace_is_weak_locator_value(value):
                    return ''
                return str(selector or '')
    return ''

def excel__trace_row_selector_from_cell_rec(rec: excel_Dict[str, excel_Any]) -> str:
    selector = str(rec.get('selector') or '').strip()
    if selector:
        m = excel_re.match('^(t\\d+-r\\d+)-c\\d+$', selector)
        if m:
            return m.group(1)
    sheet = str(rec.get('sheet') or '')
    row = rec.get('row')
    try:
        row_int = int(row)
    except Exception:
        row_int = 0
    if sheet and row_int > 0:
        return f'{sheet}!{row_int}'
    return ''

def excel__trace_source_rows_from_index(cell_index: excel_Dict[str, excel_Any]) -> excel_List[excel_Dict[str, excel_Any]]:
    """Return source rows reconstructed from the rich cell index.

    Row-level provenance is the only reliable locator for tabular data with many
    repeated values. This helper groups the already-built source cell index by
    physical source row, preserving workbook/table order.
    """
    rich_cells = cell_index.get('__cells__') if isinstance(cell_index, dict) else None
    if not isinstance(rich_cells, list) or not rich_cells:
        return []
    grouped: excel_Dict[str, excel_Dict[str, excel_Any]] = {}
    order: excel_List[str] = []
    for rec in rich_cells:
        if not isinstance(rec, dict):
            continue
        row_selector = excel__trace_row_selector_from_cell_rec(rec)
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
            row['row_norm'] = excel__trace_norm(row['row_text'])
        rows.append(row)
    return rows

def excel__trace_is_identity_field_name(field: excel_Any) -> bool:
    excel_text = str(field or '').strip().lower()
    return bool(excel_re.search('城市|市|区|地区|县|站点|站名|名称|姓名|公司|机构|单位|项目|对象|地址|国家|大洲|省份|日期|时间|country|region|continent|province|state|city|county|district|site|station|name|date|time|location', excel_text, excel_re.I))

def excel__trace_row_value_weight(value: excel_Any) -> int:
    norm = excel__trace_norm(value)
    if not norm:
        return 0
    if excel__trace_is_weak_locator_value(value):
        return 4
    compact = str(value or '').strip().replace('，', ',')
    if excel_re.fullmatch('[-+]?\\d[\\d,]*(?:\\.\\d+)?%?', compact.replace(' ', '')):
        return 22 if len(norm.replace('%', '')) >= 4 else 10
    if len(norm) >= 8:
        return 42
    if len(norm) >= 4:
        return 30
    return 16

def excel__trace_cell_value_matches(value_norm: str, cell_norm: str) -> bool:
    if not value_norm or not cell_norm:
        return False
    if value_norm == cell_norm:
        return True
    return len(value_norm) >= 4 and (value_norm in cell_norm or cell_norm in value_norm)

def excel__trace_score_source_row_for_result_row(source_row: excel_Dict[str, excel_Any], pairs: excel_List[excel_Dict[str, excel_Any]]) -> excel_Tuple[int, excel_Dict[str, excel_Any]]:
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
    identity_count = strong_count = 0
    for pair in pairs:
        value = pair.get('value')
        value_norm = excel__trace_norm(value)
        field = pair.get('field', '')
        is_identity = excel__trace_is_identity_field_name(field)
        is_weak = excel__trace_is_weak_locator_value(value)
        if not is_weak:
            strong_count += 1
            identity_count += int(is_identity)
        if not value_norm or value_norm in {'—', '-', 'none', 'null'}:
            continue
        matched_cells = [c for c in cells if excel__trace_cell_value_matches(value_norm, str(c.get('norm') or ''))]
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
        base = excel__trace_row_value_weight(value)
        best_cell_bonus = 0
        for cell in matched_cells:
            cell_score = base
            if value_norm == str(cell.get('norm') or ''):
                cell_score += 12
            header_score = excel__trace_field_similarity_score(field, cell.get('header', ''))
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
    if hit_count == 0:
        return (-1, {'hit_count': hit_count})
    if identity_count and identity_hit_count == 0:
        return (-1, {'hit_count': hit_count, 'identity_hit_count': identity_hit_count})
    if identity_count >= 2 and identity_hit_count < 2 and weak_hit_count < 3:
        return (-1, {'hit_count': hit_count, 'identity_hit_count': identity_hit_count})
    if strong_count and strong_hit_count == 0:
        return (-1, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count})
    if strong_count >= 3 and strong_hit_count < 2:
        return (-1, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count})
    if not strong_count and hit_count < 3:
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
    header_norms = {str(c.get('header_norm') or '') for c in cells if c.get('header_norm')}
    cell_norms = [str(c.get('norm') or '') for c in cells if c.get('norm')]
    if header_norms and cell_norms and (sum(1 for n in cell_norms if n in header_norms) >= max(2, len(cell_norms) // 2)):
        score -= 80
    score -= missing_identity_count * 45
    score -= max(0, missing_strong_count - 2) * 10
    return (score, {'hit_count': hit_count, 'strong_hit_count': strong_hit_count, 'identity_hit_count': identity_hit_count, 'weak_hit_count': weak_hit_count})

def excel__trace_find_row_selector(cell_index: excel_Dict[str, excel_Any], row: excel_Dict[str, excel_Any], columns: excel_List[str], *, source_rows=None) -> excel_Dict[str, excel_Any]:
    """Find the physical source row for an extracted result row.

    This returns a row selector such as ``Sheet1!135`` or ``t0-r134``. The front
    end can use that selector directly instead of guessing from individual cell
    values. Low-confidence matches deliberately return an empty selector.
    """
    if not isinstance(row, dict):
        return {'selector': '', 'confidence': 0}
    pairs: excel_List[excel_Dict[str, excel_Any]] = []
    for idx, col in enumerate(columns or list(row.keys())):
        value = row.get(col, '')
        if value is None:
            continue
        excel_text = str(value).strip()
        if not excel_text or excel_text in {'—', '-'}:
            continue
        pairs.append({'field': str(col), 'value': excel_text, 'col_index': idx})
    if not pairs:
        return {'selector': '', 'confidence': 0}
    if source_rows is None:
        source_rows = excel__trace_source_rows_from_index(cell_index)
    if not source_rows:
        return {'selector': '', 'confidence': 0}
    best: excel_Dict[str, excel_Any] | None = None
    best_score = -1
    second_score = -1
    best_details: excel_Dict[str, excel_Any] = {}
    for source_row in source_rows:
        score, details = excel__trace_score_source_row_for_result_row(source_row, pairs)
        if score > best_score:
            second_score = best_score
            best_score = score
            best = source_row
            best_details = details
        elif score > second_score:
            second_score = score
    if not best:
        return {'selector': '', 'confidence': 0}
    strong_pair_count = sum((1 for p in pairs if not excel__trace_is_weak_locator_value(p.get('value'))))
    threshold = 95 if strong_pair_count >= 2 else 70
    if best_score < threshold:
        return {'selector': '', 'confidence': int(best_score)}
    if second_score >= 0 and best_score - second_score < 18:
        return {'selector': '', 'confidence': int(best_score), 'ambiguous': True}
    return {'selector': str(best.get('selector') or ''), 'confidence': int(best_score), 'match_details': best_details}

def excel__trace_append_item(items: excel_List[excel_Dict[str, excel_Any]], item: excel_Dict[str, excel_Any]) -> None:
    if excel__trace_item_limit_reached(items):
        return
    value = excel__trace_clip(item.get('value', ''), 1000)
    quote = excel__trace_clip(item.get('quote', ''), 1500)
    search_text = excel__trace_clip(item.get('search_text') or quote or value, 1500)
    if not value and (not search_text):
        return
    safe_item = {
        'id': item.get('id') or f'trace-{len(items)}',
        'field': excel__trace_clip(item.get('field', ''), 300),
        'value': value,
        'quote': quote,
        'search_text': search_text,
        'source_file': excel__trace_clip(item.get('source_file', ''), 500),
        'source_selector': excel__trace_clip(item.get('source_selector', ''), 500),
        'source_row_selector': excel__trace_clip(item.get('source_row_selector', ''), 500),
        'source_block': excel__trace_clip(item.get('source_block', ''), 500),
        'source_context': excel__trace_clip(item.get('source_context', ''), 1500),
    }
    for score_key in ['source_row_confidence', 'source_block_confidence']:
        if score_key in item:
            safe_item[score_key] = item.get(score_key)
    for optional_key in ['row_index', 'col_index', 'task_id', 'row_label', 'row_context', 'field_context']:
        if optional_key in item:
            safe_item[optional_key] = excel__trace_clip(item.get(optional_key, ''), 1000) if optional_key in {'row_label', 'row_context', 'field_context'} else item.get(optional_key)
    items.append(safe_item)

def excel__aligned_trace_sheet(result, rows, columns):
    """Trust a native row offset only with one complete, unfiltered physical sheet.

    Verify every populated cell against its own header and displayed value. A
    skipped blank row, merged value or different header must not shift locations.
    """
    sheets = result.get('sheets')
    date_filter = result.get('date_filter') or {}
    if (result.get('source_file_type') != 'excel' or result.get('mode') != 'rows'
            or result.get('sheet_count') != 1 or not isinstance(sheets, list) or len(sheets) != 1
            or not isinstance(sheets[0], dict) or result.get('truncated')
            or not isinstance(date_filter, dict) or date_filter.get('applied')):
        return {}
    sheet = sheets[0]
    header = sheet.get('header_row_index')
    if (not isinstance(header, int) or header < 1 or sheet.get('headers') != columns or sheet.get('truncated')
            or sheet.get('row_count') != len(rows) or sheet.get('source_row_count') != len(rows)):
        return {}
    return sheet


class _ExcelTraceIndex:
    """Per-preview physical locations and a bounded fallback for copied/legacy rows."""
    _CANDIDATE_LIMIT = 64

    def __init__(self, sources, result, spans, compact=None, preview=None):
        self.compact = compact
        self.rows = ({f'{r.title}!{r.number}': r for r in preview.rows()} if preview is not None else
                     {s['selector']: _StoredTraceRow(s) for s in sources})
        self.postings = None
        self.sheet_fields = {}
        self.columns = {}
        self.headers = {}
        sheets = result.get('sheets') or []
        if not isinstance(sheets, list):
            return
        for sheet in sheets:
            if isinstance(sheet, dict) and isinstance(sheet.get('headers'), list):
                labels = sheet['headers']
                title = sheet.get('sheet_name')
                if not isinstance(title, str):
                    continue
                if len(sheets) > 1 and '来源工作表' not in labels:
                    name = excel__sheet_label(labels)
                    self.sheet_fields.setdefault(name, set()).add(title)
                header = sheet.get('header_row_index')
                if title in spans and isinstance(header, int) and header > 0:
                    self._restore_layout(title, header, labels, spans[title])

    def _row(self, selector):
        source = self.rows.get(selector)
        return source and source.expand()

    def aligned(self, sheet, index, row):
        """Validate one offset at a time so alignment never pins all rich rows."""
        number = sheet['header_row_index'] + index + 1
        source = self._row(f"{sheet.get('sheet_name')}!{number}")
        if not source or source['sheet'] != sheet.get('sheet_name') or source['row'] != number:
            return None, {}
        cells = source['cells']
        selectors = {cell['header']: cell['selector'] for cell in cells if cell.get('header') and cell.get('selector')}
        if len(selectors) == len(cells):
            values = {label: value for label, value in row.items() if value != ''}
            if values == {cell['header']: str(cell.get('value', '')).strip() for cell in cells}:
                return source, selectors
        return None, {}

    def _restore_layout(self, title, header, labels, spans):
        """Rebuild merged anchors for a copied result using rendered cells only."""
        self.headers[title] = header
        line = self._row(f'{title}!{header}') or {}
        columns = {c['col']: str(c['value']).strip() for c in line.get('cells', ())}
        for left, top, right, bottom in spans:
            source = self.rows.get(f'{title}!{top + 1}')
            cell = source and source.anchor(left + 1)
            if not cell:
                continue
            parent = str(cell['value']).strip()
            if right == left + 1 and top + 1 < header <= bottom:
                columns[left + 1] = parent
            elif right > left + 1 and top + 2 == header and bottom == header - 1:
                for col in range(left + 1, right + 1):
                    if col in columns:
                        columns[col] = f'{parent} / {columns[col]}'
            elif right == left + 1 and top + 1 > header:
                for number in range(top + 2, bottom + 1):
                    detail = self.rows.get(f'{title}!{number}')
                    if detail:
                        detail.inherit(left + 1, cell)
        positions = sorted(columns)
        if excel__unique_source_headers([columns[n] for n in positions]) == labels:
            self.columns[title] = dict(zip(labels, positions))

    def _rendered(self, row):
        # Only rows selected for tracing need cell scoring data.
        # A filtered-out merge anchor may still supply the physical cell.
        headers, rendered = self.compact.get(row.sheet, ({}, {}))
        values = rendered.get(row.number)
        if not values:
            return None, {}
        selectors, inherited = {}, {}
        anchors = row.anchors or {}
        for field, column in row.positions.items():
            number = anchors.get(field, row.number)
            cells = rendered.get(number, ())
            if column <= len(cells) and cells[column - 1].strip() == row.get(field) and excel__trace_norm(row[field]):
                selectors[field] = f'{row.sheet}!{excel_openpyxl.utils.get_column_letter(column)}{number}'
                if number != row.number:
                    # Score the same visible merge anchors as the JSON path.
                    inherited[column] = cells[column - 1]
        if not selectors:
            return None, {}
        cells = []
        for column, value in enumerate(values, 1):
            norm = excel__trace_norm(inherited.get(column, value))
            if norm:
                header, header_norm = headers.get(column, ('', ''))
                cells.append({'norm': norm, 'col': column, 'header': header, 'header_norm': header_norm})
        return {'selector': f'{row.sheet}!{row.number}', 'row': row.number, 'cells': cells,
                'row_norm': ''.join(cell['norm'] for cell in cells)}, selectors

    def physical(self, row):
        if self.compact is not None:
            return self._rendered(row)
        source = self._row(f'{row.sheet}!{row.number}')
        if not source:
            return None, {}
        selectors = {}
        anchors = row.anchors or {}
        for field, column in row.positions.items():
            anchor = self._row(f'{row.sheet}!{anchors[field]}') if field in anchors else source
            cell = anchor and anchor['by_col'].get(column)
            if cell and str(cell.get('value', '')).strip() == row.get(field):
                selectors[field] = cell['selector']
        return (source, selectors) if selectors else (None, {})

    def _values(self):
        # Build postings lazily. Fresh native records need only the physical index.
        if self.postings is None:
            self.postings = {}
            for source in self.rows.values():
                for norm in source.norms():
                    if not norm:
                        continue
                    bucket = self.postings.setdefault(norm, [])
                    if bucket is None or (bucket and bucket[-1] is source):
                        continue
                    if len(bucket) >= self._CANDIDATE_LIMIT:
                        # Very common values (e.g. zeros) cannot drive lookup.
                        # Keep a marker so they still count for exact matches.
                        self.postings[norm] = None
                    else:
                        bucket.append(source)
        return self.postings

    def field_selector(self, field, value, quote):
        norm = excel__trace_norm(value)
        bucket = self._values().get(norm)
        if not bucket:
            return ''
        cells = [cell for s in bucket for cell in s.expand()['cells'] if cell.get('norm') == norm]
        return excel__trace_find_selector({'__cells__': cells}, value, row_context=quote, field_context=field, unique=True)

    def candidates(self, row, columns):
        values = self._values()
        scope = [(field, row[field]) for field, names in self.sheet_fields.items()
                 if isinstance(row.get(field), str) and row[field] in names]
        label, sheet = scope[0] if len(scope) == 1 else (None, None)
        norms = [value for col in columns if col != label
                 and (value := excel__trace_norm(row.get(col))) in values]
        # Start at a distinguishing value. Never rank an arbitrary prefix of
        # thousands of identical amounts; absent evidence is safer than a guess.
        smallest = min((values[n] for n in norms if values[n]), key=len, default=())
        pool = []
        for source in smallest:
            title, number = source.title, source.number
            if (sheet is not None and title != sheet) or number <= self.headers.get(title, 0):
                continue
            # The original row can be outside the rendered window. A nearby
            # sibling with a matching date or subtotal must not stand in for it.
            if title in self.columns and not all(
                source.value(col).strip() == excel__source_text(row[field])
                for field, col in self.columns[title].items() if field in row
            ):
                continue
            pool.append(source.expand())
        expected = set(norms)
        exact = [s for s in pool if expected.issubset(c.get('norm') for c in s['cells'])]
        return exact or pool

    def complete(self, source, row):
        # candidates() already checked each supplied value against its column.
        # A complete unique match is usable even for a row of short numbers.
        fields = self.columns.get(source['sheet'])
        return fields and all(field in row for field in fields)

    def selectors(self, source, row, columns):
        if not source:
            return {}
        selected = {}
        positions = self.columns.get(source['sheet'])
        for field in columns:
            norm = excel__trace_norm(row.get(field))
            if not norm:
                continue
            if positions is not None:
                cell = source['by_col'].get(positions.get(field))
                if cell and cell.get('norm') == norm:
                    selected[field] = cell['selector']
                continue
            exact = [c for c in source['cells'] if c.get('norm') == norm]
            matches = exact or [c for c in source['cells'] if len(c.get('norm', '')) >= 4
                                and excel__trace_cell_value_matches(norm, c.get('norm'))]
            if len(matches) > 1:
                header = excel__trace_norm(field)
                matches = [c for c in matches if c.get('header_norm') == header]
            if len(matches) == 1:
                selected[field] = matches[0]['selector']
        return selected

    def locate(self, index, row, columns, aligned):
        native = isinstance(row, _ExcelSourceRow)
        source, selectors = self.physical(row) if native else aligned
        if source:
            candidates = (source,)
        elif native:
            # The exact address was outside the rendered window.
            return {}, {}
        else:
            candidates = self.candidates(row, columns)
            if candidates and all(self.complete(s, row) for s in candidates):
                if len(candidates) > 1:
                    # No evidence distinguishes identical records after filtering.
                    return {}, {}
                source = candidates[0]
                selectors = self.selectors(source, row, columns)
        match = excel__trace_find_row_selector(index, row, columns, source_rows=candidates)
        if source:
            match['selector'] = source['selector']
        else:
            selectors = self.selectors(self._row(match.get('selector')), row, columns)
        return match, selectors


def excel_build_trace_items_for_result(result_data: excel_Dict[str, excel_Any], source_filename: str, cell_index: excel_Dict[str, str]) -> excel_List[excel_Dict[str, excel_Any]]:
    items: excel_List[excel_Dict[str, excel_Any]] = []
    if not isinstance(result_data, dict):
        return items
    rows = result_data.get('rows') or result_data.get('preview_rows') or []
    preview = cell_index if isinstance(cell_index, _ExcelPreviewIndex) and '__cells__' not in cell_index else None
    source_rows = [] if preview is not None else excel__trace_source_rows_from_index(cell_index)
    xlsx = None
    compact = cell_index.get('__native__') if isinstance(cell_index, dict) else None
    if not isinstance(compact, dict):
        compact = None
    if preview is not None or (source_rows or compact is not None) and (
            result_data.get('source_file_type') == 'excel' or str(source_filename).lower().endswith('.xlsx')):
        xlsx = _ExcelTraceIndex(source_rows, result_data, cell_index.get('__spans__', {}), compact, preview)
    if isinstance(result_data.get('fields'), dict):
        for field_name, info in result_data.get('fields', {}).items():
            if excel__trace_item_limit_reached(items) or xlsx and len(items) >= _XLSX_TRACE_ITEMS:
                return items
            if isinstance(info, dict):
                value = info.get('value', '')
                quote = info.get('quote', '')
                item_source = info.get('source_file') or source_filename
            else:
                value = info
                quote = ''
                item_source = source_filename
            source_selector = (xlsx.field_selector(field_name, value, quote) if xlsx else
                               excel__trace_find_selector(cell_index, value, row_context=quote, field_context=field_name))
            block_match = excel__trace_find_value_block_selector(cell_index, value, row_context=quote, field_context=field_name)
            excel__trace_append_item(items, {
                'id': f'field-{len(items)}', 'field': field_name, 'value': value, 'quote': quote,
                'search_text': quote or value, 'source_file': item_source, 'source_selector': source_selector,
                'source_block': block_match.get('selector', ''), 'source_block_confidence': block_match.get('confidence', 0),
                'source_context': block_match.get('text', '')
            })
    if isinstance(rows, list) and rows:
        columns = result_data.get('columns') or result_data.get('template_headers') or []
        if not columns:
            seen: excel_List[str] = []
            for row in rows:
                if isinstance(row, dict):
                    for key in row.keys():
                        if key not in seen:
                            seen.append(key)
            columns = seen
        aligned = {}
        if xlsx and not isinstance(rows[0], _ExcelSourceRow):
            aligned = excel__aligned_trace_sheet(result_data, rows, columns)
        for row_idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            if xlsx:
                direct = xlsx.aligned(aligned, row_idx, row) if aligned else (None, {})
                if aligned and f"{aligned.get('sheet_name')}!{aligned['header_row_index'] + row_idx + 1}" not in xlsx.rows:
                    # A clipped copy could otherwise be attached to a visible identical row.
                    row_match, selectors = {}, {}
                else:
                    row_match, selectors = xlsx.locate(cell_index, row, columns, direct)
            else:
                row_match = excel__trace_find_row_selector(cell_index, row, columns, source_rows=source_rows)
            block_match = {} if xlsx else excel__trace_find_block_for_result_row(cell_index, row, columns)
            source_row_selector = str(row_match.get('selector') or '')
            source_row_confidence = row_match.get('confidence', 0)
            source_block = str(block_match.get('selector') or '')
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
                source_selector = (selectors.get(col, '') if xlsx else
                                   excel__trace_find_selector(cell_index, value, row_context=row_context,
                                                              field_context=col, row_label=row_label, col_index=col_idx))
                item_block = block_match if xlsx or source_block else excel__trace_find_value_block_selector(cell_index, value, row_context=row_context, field_context=col, row_label=row_label)
                excel__trace_append_item(items, {
                    'id': f'r{row_idx}-c{col_idx}', 'field': col, 'value': value, 'quote': '', 'search_text': value,
                    'source_file': source_filename, 'source_selector': source_selector,
                    'source_row_selector': source_row_selector, 'source_row_confidence': source_row_confidence,
                    'source_block': item_block.get('selector', ''), 'source_block_confidence': item_block.get('confidence', 0),
                    'source_context': item_block.get('text', source_context),
                    'row_index': row_idx, 'col_index': col_idx, 'row_label': row_label,
                    'row_context': row_context, 'field_context': col
                })
                if excel__trace_item_limit_reached(items) or xlsx and len(items) >= _XLSX_TRACE_ITEMS:
                    break
            if excel__trace_item_limit_reached(items) or xlsx and len(items) >= _XLSX_TRACE_ITEMS:
                break
    return items

def excel_attach_trace_bundle_to_result(final_result: excel_Dict[str, excel_Any], file_path: str, source_filename: str) -> excel_Dict[str, excel_Any]:
    if not isinstance(final_result, dict):
        return final_result
    try:
        rows = final_result.get('rows')
        native = (isinstance(rows, list) and bool(rows) and not final_result.get('fields')
                  and all(isinstance(row, _ExcelSourceRow) for row in rows))
        source_doc = excel_build_source_trace_document(file_path, source_filename, native=native)
        final_result['source_document'] = {'file_name': source_filename, 'file_type': source_doc.get('type', ''), 'html': source_doc.get('html', '')}
        if source_doc.get('segmented'):
            final_result['source_document'].update(segmented=True, source_sheet_name=excel_layout.source_sheet())
        final_result['trace_items'] = excel_build_trace_items_for_result(final_result, source_filename, source_doc.get('cell_index', {}) or {})
    except Exception:
        final_result['source_document'] = {'file_name': source_filename, 'file_type': excel_os.path.splitext(str(file_path).lower())[1].lstrip('.'), 'html': '<div class="trace-source-document"><p>Could not locate the source.</p></div>'}
        final_result['trace_items'] = []
    return final_result
excel_TABLE_FORMAT_FONT_NAMES = ['微软雅黑', 'Microsoft YaHei', '黑体', 'SimHei', '宋体', 'SimSun', '仿宋', 'FangSong', '楷体', 'KaiTi', '等线', 'Arial', 'Calibri', 'Times New Roman', '华文宋体', '华文黑体', '华文仿宋', '华文楷体']
excel_TABLE_FORMAT_CHINESE_SIZE_MAP = {'初号': 42, '小初': 36, '一号': 26, '小一': 24, '二号': 22, '小二': 18, '三号': 16, '小三': 15, '四号': 14, '小四': 12, '五号': 10.5, '小五': 9, '六号': 7.5, '小六': 6.5, '七号': 5.5, '八号': 5}

def excel__contains_table_format_intent(text: str) -> bool:
    text = str(text or '')
    if not text:
        return False
    format_words = ['字体', '字号', '号', 'pt', '磅', '居中', '左对齐', '右对齐', '两端对齐', '自适应', '列宽', '加粗', '粗体', '斜体', '下划线', '宋体', '黑体', '微软雅黑', '仿宋', '楷体', '等线']
    return any((word in text for word in format_words))

def excel__format_clause_targets_title_only(clause: str) -> bool:
    excel_text = excel_re.sub('\\s+', '', str(clause or ''))
    if '标题' not in excel_text:
        return False
    return not any((word in excel_text for word in ['表头', '标题行', '首行', '字段名', '列名']))

def excel__parse_table_style_clause(clause: str) -> excel_Dict[str, excel_Any]:
    raw = str(clause or '').strip()
    style: excel_Dict[str, excel_Any] = {}
    if not raw or not excel__contains_table_format_intent(raw):
        return style
    for font_name in excel_TABLE_FORMAT_FONT_NAMES:
        if font_name.lower() in raw.lower():
            style['font_name'] = font_name
            break
    for cn_name, pt_size in excel_TABLE_FORMAT_CHINESE_SIZE_MAP.items():
        if cn_name in raw:
            style['font_size'] = pt_size
            break
    if 'font_size' not in style:
        size_patterns = ['(?:字号|字体大小|大小|font-size)\\s*[：:=为]?\\s*(\\d{1,2}(?:\\.\\d+)?)', '(\\d{1,2}(?:\\.\\d+)?)\\s*(?:号|pt|磅)', '(?:黑体|宋体|微软雅黑|仿宋|楷体|等线)\\s*(\\d{1,2}(?:\\.\\d+)?)']
        for pattern in size_patterns:
            match = excel_re.search(pattern, raw, flags=excel_re.I)
            if match:
                try:
                    size = float(match.group(1))
                    if 1 <= size <= 72:
                        style['font_size'] = int(size) if size.is_integer() else size
                        break
                except Exception:
                    pass
    if '居中' in raw or '水平居中' in raw or '中间对齐' in raw:
        style['horizontal'] = 'center'
    elif '右对齐' in raw or '靠右' in raw:
        style['horizontal'] = 'right'
    elif '左对齐' in raw or '靠左' in raw:
        style['horizontal'] = 'left'
    elif '两端对齐' in raw or '分散对齐' in raw:
        style['horizontal'] = 'distributed'
    if '加粗' in raw or '粗体' in raw:
        style['bold'] = True
    if '斜体' in raw:
        style['italic'] = True
    if '下划线' in raw:
        style['underline'] = True
    if '自动换行' in raw or '换行' in raw:
        style['wrap_text'] = True
    return style

def excel__normalize_table_format_style_for_target(target: str, style: excel_Dict[str, excel_Any], clause: str='') -> excel_Dict[str, excel_Any]:
    """Make natural-language format commands deterministic.

    When users say "所有数据调整为黑体12号且居中", they usually expect all
    data cells to become one uniform style.  The template may contain a styled
    sample/data row (often row 2); if we only set font name/size/alignment,
    that old bold/fill remains and looks like a special highlighted row.  For
    data/numeric targets, reset emphasis/fill unless the user explicitly asks
    for them.
    """
    normalized = dict(style or {})
    target = str(target or '').strip().lower()
    clause_text = str(clause or '')
    has_text_style = any((k in normalized for k in ['font_name', 'font_size', 'horizontal']))
    if target in {'data', 'numeric'} and has_text_style:
        if 'bold' not in normalized:
            normalized['bold'] = False
        if 'italic' not in normalized:
            normalized['italic'] = False
        if 'underline' not in normalized:
            normalized['underline'] = False
        if not any((k in clause_text for k in ['保留背景', '保留底色', '保留填充'])):
            normalized['reset_fill'] = True
    return normalized

def excel_parse_table_format_instructions(user_requirement: str) -> excel_Dict[str, excel_Any]:
    excel_text = str(user_requirement or '').strip()
    config: excel_Dict[str, excel_Any] = {'enabled': False, 'rules': [], 'auto_fit': False, 'source': excel_text}
    if not excel__contains_table_format_intent(excel_text):
        return config
    clauses = [c.strip() for c in excel_re.split('[，,；;\\n]+', excel_text) if c.strip()]
    if not clauses:
        clauses = [excel_text]
    for clause in clauses:
        if not excel__contains_table_format_intent(clause):
            continue
        normalized_clause = clause.replace(' ', '')
        if excel__format_clause_targets_title_only(clause):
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
        style = excel__parse_table_style_clause(clause)
        if target == 'title':
            if style:
                config.setdefault('title_style', {}).update(style)
                config['enabled'] = True
            continue
        if not target:
            continue
        style = excel__normalize_table_format_style_for_target(target, style, clause)
        if style:
            config['rules'].append({'target': target, 'style': style, 'text': clause})
            config['enabled'] = True
        if any((k in normalized_clause for k in ['自适应', '自动列宽', '列宽自适应', '适应列宽', '自适应列宽'])):
            config['auto_fit'] = True
            config['enabled'] = True
    return config

def excel__is_effective_table_format_config(config: excel_Any) -> bool:
    return isinstance(config, dict) and bool(config.get('enabled')) and (bool(config.get('rules')) or bool(config.get('auto_fit')))

def excel__is_numeric_cell_value(value: excel_Any) -> bool:
    if isinstance(value, (int, float)) and (not isinstance(value, bool)):
        return True
    excel_text = str(value or '').strip()
    if not excel_text:
        return False
    excel_text = excel_text.replace(',', '').replace('，', '')
    return bool(excel_re.fullmatch('[-+]?\\d+(?:\\.\\d+)?%?', excel_text))

def excel__table_cell_has_value(cell) -> bool:
    value = getattr(cell, 'value', None)
    return value is not None and str(value).strip() != ''

def excel__is_chinese_font_name(font_name: str) -> bool:
    name = str(font_name or '')
    return any((ord(ch) > 127 for ch in name))

def excel__build_forced_openpyxl_font(base_font, style: excel_Dict[str, excel_Any]):
    """Build a new Font instead of mutating a copied theme font.

    Excel templates often use theme fonts such as 等线 through font.scheme="minor".
    If we only assign font.name on top of that scheme, Excel may still display the
    cell as 等线.  Creating a Font with scheme=None forces the requested font.
    """
    from openpyxl.styles import Font
    font_name = style.get('font_name') or getattr(base_font, 'name', None)
    force_font_name = bool(style.get('font_name'))
    font_size = style.get('font_size') or getattr(base_font, 'sz', None)
    bold = bool(style.get('bold')) if 'bold' in style else getattr(base_font, 'bold', False)
    italic = bool(style.get('italic')) if 'italic' in style else getattr(base_font, 'italic', False)
    underline = 'single' if style.get('underline') else None if 'underline' in style else getattr(base_font, 'underline', None)
    try:
        color = excel_copy(getattr(base_font, 'color', None))
    except Exception:
        color = getattr(base_font, 'color', None)
    kwargs = {'name': font_name, 'sz': font_size, 'bold': bold, 'italic': italic, 'underline': underline, 'strike': getattr(base_font, 'strike', None), 'color': color, 'vertAlign': getattr(base_font, 'vertAlign', None), 'outline': getattr(base_font, 'outline', None), 'shadow': getattr(base_font, 'shadow', None), 'condense': getattr(base_font, 'condense', None), 'extend': getattr(base_font, 'extend', None), 'family': 2 if force_font_name and excel__is_chinese_font_name(font_name) else getattr(base_font, 'family', None), 'charset': 134 if force_font_name and excel__is_chinese_font_name(font_name) else getattr(base_font, 'charset', None), 'scheme': None if force_font_name else getattr(base_font, 'scheme', None)}
    return Font(**kwargs)

def excel__apply_openpyxl_style_to_cell(cell, style: excel_Dict[str, excel_Any]) -> bool:
    if not style or not excel__table_cell_has_value(cell):
        return False
    try:
        font_related_keys = {'font_name', 'font_size', 'bold', 'italic', 'underline'}
        if any((key in style for key in font_related_keys)):
            cell.font = excel__build_forced_openpyxl_font(cell.font, style)
        alignment = excel_copy(cell.alignment)
        if style.get('horizontal'):
            alignment.horizontal = style.get('horizontal')
        if style.get('wrap_text'):
            alignment.wrap_text = True
        cell.alignment = alignment
        if style.get('reset_fill'):
            from openpyxl.styles import PatternFill
            cell.fill = PatternFill(fill_type=None)
        return True
    except Exception:
        return False

def excel__iter_target_cells_for_table_format(ws, target: str, header_row_index: int):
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
            if target == 'numeric' and (not excel__is_numeric_cell_value(cell.value)):
                continue
            if not excel__table_cell_has_value(cell):
                continue
            yield cell

def excel__auto_fit_worksheet_columns(ws) -> excel_Dict[str, excel_Any]:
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
                excel_text = str(value)
                units = sum((2 if ord(ch) > 127 else 1 for ch in excel_text))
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

def excel_apply_table_format_instructions_to_workbook(wb, user_requirement: str='', format_config: excel_Dict[str, excel_Any]=None, header_row_index: int=None, sheet_name: str='') -> excel_Dict[str, excel_Any]:
    config = format_config if excel__is_effective_table_format_config(format_config) else excel_parse_table_format_instructions(user_requirement)
    if not excel__is_effective_table_format_config(config):
        return {'applied': False, 'reason': 'no table format instructions'}
    sheet_names = [_template_worksheet(wb, sheet_name).title] if wb.worksheets else []
    applied_cells = 0
    auto_fit_result = {}
    for current_sheet in sheet_names:
        ws = wb[current_sheet]
        header_row = header_row_index if isinstance(header_row_index, int) and header_row_index > 0 else 1
        for rule in config.get('rules', []):
            target = rule.get('target') or 'data'
            style = rule.get('style') or {}
            for cell in excel__iter_target_cells_for_table_format(ws, target, header_row):
                if excel__apply_openpyxl_style_to_cell(cell, style):
                    applied_cells += 1
        if config.get('auto_fit'):
            auto_fit_result[current_sheet] = excel__auto_fit_worksheet_columns(ws)
    return {'applied': True, 'applied_cells': applied_cells, 'auto_fit': bool(config.get('auto_fit')), 'auto_fit_result': auto_fit_result, 'rules': config.get('rules', [])}

def excel_save_dataframe_to_excel_with_format(df: excel_pd.DataFrame, output_path: str, user_requirement: str='', format_config: excel_Dict[str, excel_Any]=None) -> excel_Dict[str, excel_Any]:
    from backend.excel_template import _validate_value
    from backend.result_exports import atomic_output

    for name in df.columns:
        _validate_value(name)
    for row in df.itertuples(index=False, name=None):
        for value in row:
            _validate_value(str(value) if isinstance(value, (list, dict)) else value)
    with atomic_output(output_path) as stream, excel_pd.ExcelWriter(stream, engine='openpyxl') as writer:
        df.to_excel(writer, index=False)
        wb = writer.book
        # Result exports contain data only. A leading "=" in a corrected
        # value or header must remain text even when the writer inferred a formula.
        for cell in wb.active._cells.values():
            if cell.data_type in ('f', 'e'):
                cell.data_type = 's'
        return excel_apply_table_format_instructions_to_workbook(wb, user_requirement=user_requirement, format_config=format_config, header_row_index=1, sheet_name=wb.sheetnames[0] if wb.sheetnames else '')
excel_JsonType = excel_Union[dict, list]
excel_CANCELLED_STATUS = 'cancelled'

def excel_is_task_cancelled(db: excel_Session, task_id: str) -> bool:
    run = storage.current_parse.get()
    try:
        if run and run.stopped():
            return True
        status = db.query(excel_ParseTask.status).filter(excel_ParseTask.task_id == task_id).scalar()
        return status != 'processing' if run else status in ('cancelled', 'timed_out', 'interrupted')
    finally:
        # Do not keep a pooled connection pinned while a model request runs.
        if run:
            db.rollback()

@excel_app.post('/task/{task_id}/cancel')
async def excel_cancel_task(task_id: str, db: excel_Session=excel_Depends(excel_get_db), queued_only: bool=False):
    status, changed = cancel_parse_task(db, task_id, queued_only=queued_only)
    if changed:
        return {'message': 'Stop request sent.', 'task_id': task_id, 'status': status}
    if status is None:
        raise excel_HTTPException(status_code=404, detail='Task not found.')
    if status.lower() == excel_CANCELLED_STATUS:
        return {'message': 'Task already stopped.', 'task_id': task_id, 'status': excel_CANCELLED_STATUS}
    if queued_only:
        return {'message': 'The task is no longer queued.', 'task_id': task_id, 'status': status}
    return {'message': 'The task has finished and cannot be stopped.', 'task_id': task_id, 'status': status}

def excel__model_json_text(raw_text: str) -> str:
    if raw_text is None:
        raise ValueError('The model returned no data.')
    text = str(raw_text).strip().strip('\ufeff\u200b').strip()
    if not text:
        raise ValueError('The model returned an empty string.')
    return text


def excel__repair_json_syntax(text: str) -> str:
    """Repair model separators without changing punctuation in keys or values."""
    out = []
    in_string = escaped = False
    for i, ch in enumerate(text):
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch in '\ufeff\u200b':
            continue
        elif ch == '：':
            ch = ':'
        elif ch in ',，':
            j = i + 1
            while j < len(text) and (text[j].isspace() or text[j] in '\ufeff\u200b'):
                j += 1
            if j < len(text) and text[j] in '}]':
                continue
            ch = ','
        out.append(ch)
    return ''.join(out)


def excel__decode_json_container(text: str) -> excel_JsonType | None:
    try:
        data = excel_json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, (dict, list)) else None


def excel_parse_llm_json(raw_text: str) -> excel_JsonType:
    text = excel__model_json_text(raw_text)
    data = excel__decode_json_container(text)
    if data is not None:
        return data

    candidates = []
    fenced = excel_re.search(r'```(?:json)?\s*(.*?)\s*```', text, flags=excel_re.I | excel_re.S)
    if fenced:
        candidates.append(fenced.group(1))
    starts = sorted(i for i in (text.find('{'), text.find('[')) if i >= 0)
    for start in starts:
        candidates.append(text[start:].removesuffix('```').strip())

    for candidate in candidates:
        data = excel__decode_json_container(excel__repair_json_syntax(candidate))
        if data is not None:
            return data
    raise ValueError('Could not parse JSON from the model response.')

def excel_build_enhanced_requirement(user_requirement: str) -> str:
    base_requirement = str(user_requirement or '').strip() or '请智能提取文档中的核心实体要素'
    return f'\n【用户要求】\n{base_requirement}\n\n【最高优先级：稳定、完整、可复现】\n1. 同一份原文、同一份用户要求，重复运行时必须输出相同的记录粒度、字段名和记录数量。\n2. 不要因为表达方式不同而有时多抽、有时少抽；凡是满足用户要求且属于同一类抽取对象的信息，都必须全部输出。\n3. 不要自由发挥、不要总结、不要推断原文没有明确写出的事实；只能抽取原文直接出现或可由同一行/同一段明确对应的信息。\n4. 如果无法确认某字段，字段值填空字符串，不要删除整条记录；只有整条记录完全不满足用户要求时才排除。\n\n【先确定“记录单位”，再抽取】\n1. 记录单位必须稳定：优先按原文中可重复出现的最小对象拆行，例如“每个人/每个地区/每个日期/每个项目/每个机构/每个指标/每个表格数据行”。\n2. 一旦确定记录单位，必须遍历全文，把所有同类记录都输出；不要只输出样例、前几条、重点条目或看起来重要的条目。\n3. 如果原文是表格，通常一行就是一条记录；若一行包含多个指标，可按“行对象 + 指标”拆成多条稳定记录。\n4. 如果原文是“时间/地区 + 指标名 + 指标值”的重复结构，必须按每个组合逐条展开。\n5. 除非全文确实只有一个对象，否则不要返回单个 JSON 对象。\n\n【字段稳定规则】\n1. 优先返回 JSON 数组，每条记录都是一个对象。\n2. 同一批记录必须使用完全一致的字段名；不要第一条叫“地区”、第二条叫“城市”，应统一为一个字段名。\n3. 字段必须原子化，不要把多个维度拼成一个长字段名。\n4. 推荐公共字段：地区、日期、对象、项目、机构、指标、数值、单位、来源、备注、quote。可根据原文调整，但整批记录必须一致。\n5. 每条记录尽量包含 quote 字段，quote 填与该记录直接对应的原文短句或表格行内容，便于定位核对。\n6. 缺失字段填空字符串；不要因为某字段缺失而省略该记录。\n\n【输出格式硬性要求】\n1. 只输出合法 JSON，不要解释文字、前言、备注、Markdown、代码块标记。\n2. 优先输出 JSON 数组；即使只有 1 条记录，也返回只含 1 个对象的数组。\n3. 如果文档天然就是单对象说明且无法拆成多条记录，才允许返回 JSON 对象；对象字段值必须形如 {{"value": "", "quote": ""}}。\n\n【JSON 数组示例】\n[\n  {{\n    "地区": "湖北省",\n    "日期": "2020-07-27",\n    "指标": "核酸检测量",\n    "数值": "12.6万份",\n    "单位": "份",\n    "quote": "当日核酸检测量约 12.6 万份"\n  }}\n]\n'

def excel_safe_llm_json_call(virtual_filename: str, engine_name: str, prompt: str) -> excel_JsonType:
    """Only call analyze_document with a real file path.
    Auxiliary semantic tasks should fall back to local heuristics instead of
    passing fake filenames like template_headers.txt into the document parser.
    """
    if not virtual_filename or not excel_os.path.exists(str(virtual_filename)):
        raise ValueError('safe_llm_json_call requires a real existing file path')
    raw = excel_analyze_document(virtual_filename, engine=engine_name, user_requirement=prompt)
    return excel_parse_llm_json(raw)

def excel_build_template_guided_requirement(user_requirement: str, template_headers: excel_List[str], template_header_to_standard: excel_Dict[str, str]=None) -> str:
    template_headers = [str(x).strip() for x in template_headers or [] if str(x).strip()]
    template_header_to_standard = template_header_to_standard or {}
    if not template_headers:
        return excel_build_enhanced_requirement(user_requirement)
    example_one = {h: '示例值' if i == 0 else '' for i, h in enumerate(template_headers[:min(6, len(template_headers))])}
    example_two = {h: '另一条示例值' if i == 0 else '' for i, h in enumerate(template_headers[:min(6, len(template_headers))])}
    base_requirement = str(user_requirement or '').strip() or '请智能提取文档中的核心实体要素'
    return f'\n【用户要求】\n{base_requirement}\n\n【最高优先级：模板字段固定 + 记录数量稳定】\n1. 必须先理解模板表头，模板表头就是唯一输出结构；不要脱离模板自由总结。\n2. 输出字段必须以模板表头为准：每个对象的 key 必须直接使用模板表头原名；不要新增无关字段、不要改名、不要中英文混用。\n3. 同一份原文、同一份模板、同一份用户要求，重复运行时必须输出相同的记录粒度和记录数量。\n4. 不要因为某个模板字段缺失就删除整条记录；缺失字段填空字符串。\n5. 只有整条记录明确不满足用户要求时才排除；不得凭主观重要性删减。\n\n【模板表头】\n{excel_json.dumps(template_headers, ensure_ascii=False)}\n\n【模板表头语义归一映射】\n{excel_json.dumps(template_header_to_standard, ensure_ascii=False)}\n\n【稳定抽取步骤】\n1. 先确定“记录单位”：优先按原文表格数据行、项目、地区、日期、机构、人员、指标等重复对象拆行。\n2. 遍历全文/全表，输出所有满足用户要求且能映射到模板的记录；不要只输出样例、前几条、重点条目。\n3. 如果目标文件包含多个对象、多个地区、多个日期、多个项目、多个条目，必须拆成多行。\n4. 如果一条源记录能映射出多个模板字段，应放在同一个 JSON 对象中，不要拆散。\n5. 如果一个源行/段落包含多个并列指标，而模板是指标型结构，则按“源对象 + 指标”稳定拆成多条。\n\n【输出规则】\n1. 只能返回合法 JSON，不要解释文字，不要 Markdown，不要代码块。\n2. 必须优先输出 JSON 数组；数组中的每个对象代表模板中的一行记录。\n3. 即使只提取到单条记录，也返回只含 1 个对象的 JSON 数组。\n4. 每个对象尽量包含全部模板表头；没有找到的模板字段填空字符串。\n5. 不允许把多个值塞进一个字段形成长文本总结。\n6. 不允许输出模板之外的大量无关字段。\n7. 不要合并不同日期、不同地区、不同对象、不同项目的数据。\n\n【输出示例】\n{excel_json.dumps([example_one, example_two], ensure_ascii=False, indent=2)}\n'

def excel_semantic_bucket(label: str) -> str:
    """Lightweight generic bucketing used only as a weak heuristic.
    It should never dominate exact/normalized matches.
    """
    n = excel_normalize_label(label)
    if not n:
        return ''
    if any((k in n for k in ['日期', '时间', 'date', 'time'])):
        return 'date'
    if any((k in n for k in ['名称', 'name', '项目', '类型', '类别'])):
        return 'name'
    if any((k in n for k in ['值', 'value', '金额', '数量', 'price', 'count', 'total'])):
        return 'value'
    return ''

def excel_smart_match_labels(candidate_labels, target_labels, engine_name):
    """Legacy signature. Never guess a destination from a substring or column order."""
    return match_headers(candidate_labels, target_labels)

def excel_classify_labels_by_ai(candidate_labels: excel_List[str], target_labels: excel_List[str], engine_name: str) -> excel_Dict[str, str]:
    left = [str(x).strip() for x in candidate_labels if str(x).strip()]
    right = [str(x).strip() for x in target_labels if str(x).strip()]
    if not left or not right:
        return {}
    prompt = f'\n你是一个字段语义归类助手。\n\n待匹配标签列表：\n{excel_json.dumps(left, ensure_ascii=False)}\n\n可选目标字段列表：\n{excel_json.dumps(right, ensure_ascii=False)}\n\n请把每个待匹配标签映射到最合适的目标字段。\n要求：\n1. 只返回 JSON 对象\n2. 键是待匹配标签，值是目标字段列表中最合适的一个字段名\n3. 如果找不到合适匹配，返回空字符串\n4. 必须优先按语义判断同类词、近义词、业务等价表达，而不是仅按字面相似\n5. 目标字段必须从可选目标字段列表中选择，不能编造新字段\n\n返回格式示例：\n{{\n  "统计日期": "日期",\n  "报告时间": "日期",\n  "确诊人数": "数值",\n  "检测量": "数值"\n}}\n'
    try:
        parsed = excel_safe_llm_json_call('generic_label_mapping.txt', engine_name, prompt)
        if isinstance(parsed, dict):
            out: excel_Dict[str, str] = {}
            for k in left:
                v = str(parsed.get(k, '')).strip()
                out[k] = v if v in right else ''
            return out
    except (ModelRequestError, TimeoutError):
        raise
    except Exception:
        pass
    normalized_targets = {excel_normalize_label(x): x for x in right}
    out: excel_Dict[str, str] = {}
    for item in left:
        n_item = excel_normalize_label(item)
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

def excel_classify_template_headers_by_ai(template_headers: excel_List[str], engine_name: str) -> excel_Tuple[excel_List[str], excel_Dict[str, str]]:
    headers = [h for h in template_headers if str(h).strip()]
    if not headers:
        return ([], {})
    prompt = f'\n你是一个表头语义归类助手。\n下面是用户模板的表头列表：\n{excel_json.dumps(headers, ensure_ascii=False)}\n\n请完成两件事：\n1. 从这些模板表头中，提炼出它们各自对应的“标准字段”名称。\n2. 返回模板表头到标准字段的映射。\n\n标准字段命名要求：\n- 使用中文\n- 简洁\n- 能代表业务语义\n- 如果模板里本身就是合理中文列名，可以直接沿用\n\n只返回一个 JSON 对象，格式如下：\n{{\n  "standard_fields": ["地区", "日期", "指标", "数值"],\n  "template_header_to_standard": {{\n    "报告日期": "日期",\n    "检测量": "数值"\n  }}\n}}\n'
    try:
        parsed = excel_safe_llm_json_call('template_headers.txt', engine_name, prompt)
        if isinstance(parsed, dict):
            std = parsed.get('standard_fields', [])
            mp = parsed.get('template_header_to_standard', {})
            if isinstance(std, list) and isinstance(mp, dict):
                std = [str(x).strip() for x in std if str(x).strip()]
                mp = {str(k).strip(): str(v).strip() for k, v in mp.items() if str(k).strip() and str(v).strip()}
                if std and mp:
                    return (std, mp)
    except (ModelRequestError, TimeoutError):
        raise
    except Exception:
        pass
    return (headers[:], {h: h for h in headers})

class _NumericText(str):
    """An Excel number with display text is still numeric for header detection."""
    __slots__ = ()


def _sheet_values(ws):
    def header_value(cell):
        shown = excel_layout.source_value(cell)
        if shown is not None and cell.data_type == 'd':
            return _NumericText(str(shown))
        if isinstance(shown, str) and not isinstance(cell.value, str):
            return _NumericText(shown)
        return shown

    # A rare far-right cell can make an otherwise sparse row very wide.
    # Reject excessive expansion before retaining tuples or projecting keys.
    cells_left, chars_left = _XLSX_RESULT_CELLS, _XLSX_RESULT_CHARS
    with closing(ws.iter_rows(max_row=1_048_576)) as source:
        for index, cells in enumerate(source):
            cells_left -= len(cells)
            if cells_left < 0:
                raise DocumentReadError(_XLSX_LIMIT)
            probe = excel_EXCEL_HEADER_SCAN_LIMIT <= 0 or index <= excel_EXCEL_HEADER_SCAN_LIMIT
            values = tuple(map(header_value if probe else excel_layout.source_value, cells))
            if values:
                size = sum(len(value) for value in values if isinstance(value, str))
                chars_left -= size
                if chars_left < 0 or size > _XLSX_ROW_CHARS:
                    raise DocumentReadError(_XLSX_LIMIT)
            yield values


def excel__sheet_row_values(ws) -> excel_List[excel_Tuple[excel_Any, ...]]:
    """Compatibility helper. Normal extraction streams the detail rows."""
    return list(_sheet_values(ws))

def excel__pick_best_header_index(raw_rows: excel_List[excel_Tuple[excel_Any, ...]]):
    if not raw_rows:
        return None

    def _is_numeric_like(text: str) -> bool:
        return isinstance(text, _NumericText) or bool(excel_re.fullmatch('[0-9.\\-/%]+', text))

    def scan(row):
        return [x if isinstance(x, _NumericText) else excel__source_text(x) for x in row]

    best_header_idx = None
    best_score = -10 ** 9
    scan_limit = excel__effective_scan_limit(len(raw_rows), excel_EXCEL_HEADER_SCAN_LIMIT)
    for idx in range(scan_limit):
        row = scan(raw_rows[idx])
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
            next_cells = scan(next_row)
            next_non_empty = [x for x in next_cells if x]
            next_numeric = sum((1 for x in next_non_empty if _is_numeric_like(x)))
            if next_numeric >= max(1, len(next_non_empty) // 2):
                score += 12
        if score > best_score:
            best_score = score
            best_header_idx = idx
    return best_header_idx if best_score > 0 else None

def excel__source_text(value):
    return '' if value is None else str(value).strip()


def excel__source_merges(ws):
    """Keep the merge-only helper available for templates and legacy callers."""
    return excel_layout.inspect_sheet(ws, diagnose=False)[0]


def excel__unique_source_headers(headers):
    # Reserve real labels before generating suffixes, including e.g. "Amount (2)".
    reserved = set(headers)
    counts = {}
    result = []
    for label in headers:
        if not label or label not in counts:
            counts[label] = 1
            result.append(label)
            continue
        while True:
            counts[label] += 1
            candidate = f'{label} ({counts[label]})'
            if candidate not in reserved:
                result.append(candidate)
                reserved.add(candidate)
                break
    return result


def excel__source_headers(rows, spans):
    index = excel__pick_best_header_index(rows)
    if index is None:
        return None, []
    groups = {}
    for left, top, right, bottom in spans:
        if top <= index and top + 1 < len(rows) and bottom == top + 1 and right - left > 1:
            groups.setdefault(top, []).append((left, right))

    for top in sorted(groups):
        parents = [excel__source_text(value) for value in rows[top]]
        children = [excel__source_text(value) for value in rows[top + 1]]
        children.extend([''] * (len(parents) - len(children)))
        # A single heading spanning all named columns is usually a report title.
        if len(groups[top]) == 1:
            left, right = groups[top][0]
            if not any(parents[:left] + parents[right:] + children[:left] + children[right:]):
                continue
        grouped = False
        remaining = _XLSX_ROW_CHARS - sum(map(len, children))
        for left, right in groups[top]:
            if left >= len(parents) or not parents[left]:
                continue
            labels = rows[top + 1][left:right]
            if sum(type(value) is str and bool(value.strip()) for value in labels) < 2:
                continue
            grouped = True
            for col in range(left, min(right, len(children))):
                if children[col]:
                    remaining -= len(parents[left]) + 3
                    if remaining < 0:
                        raise DocumentReadError(_XLSX_LIMIT)
                    children[col] = f'{parents[left]} / {children[col]}'
        if grouped:
            for col, parent in enumerate(parents):
                if not children[col]:
                    children[col] = parent
            return top + 1, excel__unique_source_headers(children)

    return index, excel__unique_source_headers([excel__source_text(value) for value in rows[index]])


class _ExcelSourceRow(dict):
    """Ephemeral physical addresses follow the record through filters, never JSON columns."""
    __slots__ = ('sheet', 'number', 'positions', 'anchors')


def _source_details(rows, spans, index, headers, max_rows, summary, *, sheet=None):
    columns = [(col, label) for col, label in enumerate(headers) if label]
    positions = {label: col + 1 for col, label in columns}
    starts = {}
    for left, top, right, bottom in spans:
        if top > index and right == left + 1 and bottom > top + 1 and left < len(headers):
            starts.setdefault(top, []).append((headers[left], bottom))

    active = {}
    for row_idx, row in enumerate(rows, index + 1):
        summary['source_row_count'] += 1
        if max_rows and max_rows > 0 and summary['source_row_count'] > max_rows:
            summary['truncated'] = True
            continue
        if not row:
            continue
        item = _ExcelSourceRow() if sheet else {}
        for col, label in columns:
            item[label] = excel__source_text(row[col]) if col < len(row) else ''
        # An entirely blank physical row must not become a record solely via a merge.
        if not any(item.values()):
            continue
        if sheet:
            item.sheet, item.number, item.positions, item.anchors = sheet, row_idx + 1, positions, None
        for label, end in starts.get(row_idx, ()):
            if item.get(label):
                active[label] = (end, item[label], row_idx + 1)
        for label, (end, value, anchor) in active.items():
            if row_idx < end and not item[label]:
                item[label] = value
                if sheet:
                    if item.anchors is None:
                        item.anchors = {}
                    item.anchors[label] = anchor
        yield item


def excel__source_sheets(file_path):
    with _source_workbook(file_path, streaming=True) as workbook:
        sheets = excel_layout.selected_sheets(workbook)
        skipped_hidden = not excel_layout.source_sheet() and len(sheets) < len(workbook.worksheets)
        for ws in sheets:
            spans, uncached = excel_layout.inspect_sheet(ws)
            with closing(_sheet_values(ws)) as values:
                yield ws.title, len(sheets), spans, values, uncached, skipped_hidden


def excel__sheet_label(labels):
    label = 'Source sheet'
    while label in labels:
        label += ' (input)'
    return label


def excel__extract_source_rows(file_path, max_rows, *, include_sheet, preview_rows):
    """Share source parsing while retaining each adapter's metadata conventions."""
    # A stream can fail during iteration, after yielding its worksheet metadata.
    try:
        with closing(excel__source_sheets(file_path)) as source:
            return _collect_rows(source, max_rows, include_sheet, preview_rows)
    except DocumentReadError:
        raise
    except Exception as exc:
        raise DocumentReadError('Could not read the Excel workbook. Check the file and upload it again.') from exc


def _collect_rows(source, max_rows, include_sheet, preview_rows):
    all_rows, columns, sheets = [], {}, []
    cells_left, chars_left = _XLSX_RESULT_CELLS, _XLSX_RESULT_CHARS
    total_source_rows = 0
    first_header = None
    uncached_count = 0
    skipped_hidden = False
    for title, sheet_count, spans, rows, uncached, skipped_hidden in source:
        uncached_count += uncached
        # Header scoring looks one row ahead. Replay only this prefix, then
        # stream every remaining detail directly into the final result list.
        scan = excel__effective_scan_limit(_XLSX_HEADER_ROWS, excel_EXCEL_HEADER_SCAN_LIMIT)
        prefix = list(islice(rows, scan + 1))
        index, headers = excel__source_headers(prefix, spans)
        summary = {'sheet_name': title, 'header_row_index': None, 'row_count': 0,
                   'source_row_count': 0, 'truncated': False}
        sheets.append(summary)
        if index is None:
            continue
        if first_header is None:
            first_header = index + 1
        labels = [label for label in headers if label]
        summary.update(header_row_index=index + 1, headers=labels)
        sheet_label = excel__sheet_label(labels)
        key_chars = sum(map(len, labels))
        chars_left -= key_chars
        if chars_left < 0:
            raise DocumentReadError(_XLSX_LIMIT)
        details = chain(islice(prefix, index + 1, None), rows)
        for item in _source_details(details, spans, index, headers, max_rows, summary,
                                    sheet=title if include_sheet else None):
            if include_sheet and sheet_count > 1 and '来源工作表' not in item:
                item[sheet_label] = title
                if sheet_label not in columns:
                    columns = {sheet_label: None, **columns}
                chars_left -= len(sheet_label)
            # Merged anchors and long headers are serialized once per record,
            # even when their Python string objects are shared.
            cells_left -= len(item)
            chars_left -= key_chars + sum(map(len, item.values()))
            if len(all_rows) >= _XLSX_RESULT_ROWS or cells_left < 0 or chars_left < 0:
                raise DocumentReadError(_XLSX_LIMIT)
            all_rows.append(item)
            summary['row_count'] += 1
        total_source_rows += summary['source_row_count']
        if summary['source_row_count']:
            columns.update(dict.fromkeys(labels))

    truncated = any(sheet['truncated'] for sheet in sheets)
    if not all_rows and not truncated:
        if uncached_count:
            raise DocumentReadError(excel_layout.NO_CACHED_ROWS)
        if skipped_hidden:
            raise DocumentReadError('No readable data rows found on visible worksheets. Hidden worksheets were skipped. Select a worksheet explicitly.')
        raise DocumentReadError('No readable data rows found in the Excel workbook. Check the headers and data, then upload it again.')
    result = {'mode': 'rows', 'columns': list(columns), 'rows': all_rows, 'preview_rows': all_rows[:preview_rows],
              'row_count': len(all_rows), 'source_row_count': total_source_rows, 'truncated': truncated,
              'source_file_type': 'excel', 'sheet_count': len(sheets),
              'sheet_names': [sheet['sheet_name'] for sheet in sheets], 'sheets': sheets}
    if include_sheet:
        result['header_row_index'] = first_header
    return result


def excel_extract_excel_rows(file_path: str, max_rows: int=excel_EXCEL_MAX_ROWS) -> dict:
    return excel__extract_source_rows(file_path, max_rows, include_sheet=True, preview_rows=excel_EXCEL_PREVIEW_ROWS)

def excel_model_cell(value):
    """Keep native JSON numbers for exports. Never infer numbers from labels or codes."""
    if type(value) is int and abs(value) < 10**15:
        return value
    if type(value) is float and math.isfinite(value) and float(format(value, '.15g')) == value:
        return value
    return '' if value is None else str(value).strip()


def excel_detect_structured_rows(parsed_data: excel_JsonType, filename: str) -> dict:
    rows_source = None
    if isinstance(parsed_data, list):
        rows_source = parsed_data
    elif isinstance(parsed_data, dict):
        for key in ['data', 'rows', 'items', 'records']:
            candidate = parsed_data.get(key)
            if isinstance(candidate, list):
                rows_source = candidate
                break
    if rows_source is None:
        raise ValueError('Expected row data.')
    rows = []
    columns_order: excel_List[str] = []
    for item in rows_source:
        if not isinstance(item, dict):
            continue
        normalized_row: excel_Dict[str, excel_Any] = {}
        for k, v in item.items():
            key = str(k).strip()
            if not key:
                continue
            normalized_row[key] = excel_model_cell(v)
            if key not in columns_order:
                columns_order.append(key)
        if any((str(v).strip() for v in normalized_row.values())):
            rows.append(normalized_row)
    return {'mode': 'rows', 'columns': columns_order, 'rows': rows, 'source_file': filename}

def excel_detect_field_mode(parsed_data: excel_JsonType, filename: str) -> dict:
    if not isinstance(parsed_data, dict):
        raise ValueError('Expected field data.')
    formatted_fields: excel_Dict[str, excel_Dict[str, str]] = {}
    for key, value_obj in parsed_data.items():
        safe_key = str(key).strip()
        if not safe_key:
            continue
        if isinstance(value_obj, dict):
            quote_text = str(value_obj.get('quote', '')).replace('"', "'").replace('\r', ' ').replace('\n', ' ')[:1000]
            value_text = str(value_obj.get('value', ''))[:5000]
            formatted_fields[safe_key] = {'value': value_text, 'quote': quote_text, 'source_file': filename}
        else:
            formatted_fields[safe_key] = {'value': str(value_obj)[:5000], 'quote': '', 'source_file': filename}
    return {'mode': 'fields', 'fields': formatted_fields}

def excel_open_template_workbook(template_path):
    """Check merge sizes before openpyxl materializes every cell in every sheet."""
    try:
        with office_source(template_path) as stream:
            with closing(excel_openpyxl.load_workbook(stream, read_only=True)) as check:
                if not check.worksheets:
                    raise ValueError('Template has no worksheets')
                for sheet in check.worksheets:
                    excel__source_merges(sheet)
            stream.seek(0)
            return excel_openpyxl.load_workbook(stream, data_only=False)
    except DocumentReadError as exc:
        raise excel_HTTPException(413, str(exc)) from exc
    except Exception as exc:
        raise excel_HTTPException(400, 'Could not read the Excel template. Check the file and upload it again.') from exc


def _upload_sheet_info(upload, error):
    storage.validate_upload(upload, {'.xlsx'})
    try:
        return excel_layout.sheet_info(upload.file)
    except Exception as exc:
        raise excel_HTTPException(400, error) from exc
    finally:
        upload.file.seek(0)


def excel_template_sheet_info(upload):
    return _upload_sheet_info(upload, 'Could not read the Excel template. Check the file and upload it again.')


def excel_source_sheet_info(upload):
    return _upload_sheet_info(upload, 'Could not read the Excel workbook. Check the file and upload it again.')


def excel_template_sheet_names(upload):
    return [item['name'] for item in excel_template_sheet_info(upload)]


def _template_worksheet(workbook, sheet_name):
    """Use the first visible data sheet by default, regardless of the active Excel tab."""
    sheets = workbook.worksheets
    if not sheet_name:
        for sheet in sheets:
            if sheet.sheet_state == 'visible':
                return sheet
        raise excel_HTTPException(400, 'The Excel template has no visible worksheets. Select a worksheet explicitly.')
    for sheet in sheets:
        if sheet.title == sheet_name:
            return sheet
    raise excel_HTTPException(400, 'The selected worksheet was not found in the Excel template. Select a worksheet and try again.')


def excel_extract_template_headers_from_workbook(template_path: str, *, sheet_name='') -> excel_Dict[str, excel_Any]:
    from backend.excel_template import template_headers

    workbook = excel_open_template_workbook(template_path)
    try:
        ws = _template_worksheet(workbook, sheet_name)
        info = template_headers(ws)
        info['placeholder_names'], _ = excel_collect_placeholders_from_workbook(workbook, ws.title)
        return info
    finally:
        workbook.close()

_EXCEL_PLACEHOLDER = excel_re.compile(r'\$?(?:\{\{\s*([^{}]+?)\s*\}\}|\{([^{}]+)\})')
_EXCEL_BRACES = str.maketrans('｛｝', '{}')


def _placeholder_name(match):
    return (match[1] or match[2]).strip()


def excel_collect_placeholders_from_workbook(wb, target_sheet_name=''):
    names, cells = {}, []
    sheets = ([_template_worksheet(wb, target_sheet_name)] if target_sheet_name
              else [sheet for sheet in wb.worksheets if sheet.sheet_state == 'visible'])
    for sheet in sheets:
        # iter_rows() creates a dense rectangle even for a sparse template.
        for cell in sheet._cells.values():
            if cell.data_type != 's' or not isinstance(cell.value, str):
                continue
            text = cell.value.translate(_EXCEL_BRACES)
            hits = [_placeholder_name(m) for m in _EXCEL_PLACEHOLDER.finditer(text)]
            if hits:
                cells.append((cell, text))
                names.update(dict.fromkeys(name for name in hits if name))
    return list(names), cells


def _fill_form(names, cells, rows, currencies=None):
    from backend.excel_template import check_array_writes, sheet_uses_formulas, write_value

    values = {}
    units = {}
    written = []
    incomplete = 0
    for i, row in enumerate(align_rows(rows, names)):
        if not row:
            continue
        currency = (currencies[i] if currencies is not None else
                    finance.row_currency(rows[i], finance.currency_columns(rows[i])))
        for key, value in row.items():
            if key in values and values[key] != value:
                raise excel_HTTPException(400, 'Several records supply different values for the same placeholder. Use a detail table or export each file separately.')
            values[key] = value
            units[key] = finance.combine(units.get(key), currency)
        incomplete += len(row) < len(names)
        written.append(i)

    def replace(match):
        return values.get(_placeholder_name(match), match[0])

    hits = 0
    # Callers have already selected one worksheet. Only a complete placeholder
    # can become numeric; surrounding labels or units must stay literal text.
    formulas = bool(cells) and sheet_uses_formulas(cells[0][0].parent)
    if formulas:
        check_array_writes(cells[0][0].parent, min(c.row for c, _ in cells), max(c.row for c, _ in cells),
                           {c.column for c, _ in cells})
    for cell, original in cells:
        text = _EXCEL_PLACEHOLDER.sub(replace, original)
        if text != original:
            if formulas and (placeholder := _EXCEL_PLACEHOLDER.fullmatch(original)):
                key = _placeholder_name(placeholder)
                text = formula_value(key, text, cell.number_format, currency=units.get(key))
            write_value(cell, text)
            hits += 1
    return {'placeholder_hits': hits, 'placeholder_names': names,
            'missing_fields': [name for name in names if name not in values],
            'written_indices': written, 'written_rows': len(written), 'incomplete_rows': incomplete,
            'skipped_rows': len(rows) - len(written), 'protected_cells': 0}


def excel_replace_placeholders_in_workbook(wb, flat_data, engine_name, target_sheet_name=''):
    sheet = _template_worksheet(wb, target_sheet_name).title
    names, cells = excel_collect_placeholders_from_workbook(wb, sheet)
    return {**_fill_form(names, cells, [flat_data]), 'placeholder_map': match_headers(names, flat_data),
            'target_sheet_name': sheet}

def excel_row_to_text_features(row_data: excel_Dict[str, excel_Any]) -> excel_List[str]:
    texts: excel_List[str] = []
    for k, v in row_data.items():
        kk = str(k).strip()
        vv = str(v).strip()
        if kk:
            texts.append(kk)
        if vv:
            texts.append(vv)
    metric = str(row_data.get('指标', '')).strip()
    if metric:
        texts.append(metric)
    return [x for x in dict.fromkeys(texts) if x]

def excel_map_row_to_template_headers(row_data: excel_Dict[str, excel_Any], template_headers: excel_List[str], engine_name: str) -> excel_Dict[str, str]:
    candidates = excel_row_to_text_features(row_data)
    if not candidates or not template_headers:
        return {}
    reverse_map = excel_classify_labels_by_ai(template_headers, candidates, engine_name)
    return reverse_map

def excel_union_row_columns(rows_data: excel_List[excel_Dict[str, excel_Any]]) -> excel_List[str]:
    columns: excel_List[str] = []
    seen = set()
    for row in rows_data or []:
        if not isinstance(row, dict):
            continue
        for key in row.keys():
            col = str(key).strip()
            if not col or col in seen:
                continue
            seen.add(col)
            columns.append(col)
    return columns

def excel_safe_remove_file(file_path: str, retries: int=5, delay: float=0.2) -> bool:
    file_path = excel__safe_history_path(file_path)
    if not file_path:
        return False
    for attempt in range(retries):
        try:
            if excel_os.path.exists(file_path):
                excel_os.remove(file_path)
            return True
        except PermissionError:
            if attempt == retries - 1:
                return False
            excel_time.sleep(delay)
        except FileNotFoundError:
            return True
        except Exception:
            return False
    return False

def excel__history_generated_file_name(filename: str) -> bool:
    name = excel_os.path.basename(str(filename or ''))
    return (
        '_Filled_' in name or '已填充' in name or name.endswith(('_台账.xlsx', '_台账.docx'))
        or name.startswith(('Smart_Extraction_Results_', 'Extraction_Results_', 'Batch_Export_', 'Combined_Results_',
                            'Edited_', '批量导出汇总_', '多源融合汇总_', '编辑处理_'))
    )

def excel__safe_history_path(file_path: str) -> str:
    try:
        return str(storage.stored_history_path(file_path))
    except excel_HTTPException:
        return ''

def _needs_source(result):
    document = result.get('source_document') if isinstance(result, dict) else None
    return isinstance(document, dict) and document.get('segmented') is True


def excel_cleanup_uploaded_files_for_task(task_id: str, file_path: str='', template_path: str='') -> excel_Dict[str, excel_Any]:
    """The background reader owns its template. Release only safe, unreferenced sources."""
    from backend.storage_cleanup import release_source
    return release_source(task_id, file_path)


def excel_cleanup_uploaded_files_by_task_id(task_id: str, db: excel_Session=None) -> excel_Dict[str, excel_Any]:
    task = db.get(excel_ParseTask, task_id) if db is not None else None
    return excel_cleanup_uploaded_files_for_task(task_id, file_path=task.file_path if task else '')


def excel_retain_success_history_files(db: excel_Session=None) -> excel_Dict[str, excel_Any]:
    """Keep compatibility cleanup subject to the same source protection checks."""
    from backend.storage_cleanup import retain_success
    return retain_success(db)

def excel_unique_non_empty(items: excel_List[str]) -> excel_List[str]:
    out: excel_List[str] = []
    seen = set()
    for item in items:
        val = str(item).strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out

def excel_extract_date_range_from_requirement(user_requirement: str) -> excel_Tuple[str, str]:
    excel_text = str(user_requirement or '').strip()
    if not excel_text:
        return ('', '')
    normalized = excel_text.replace('年', '/').replace('月', '/').replace('日', '')
    normalized = normalized.replace('.', '/').replace('-', '/')
    matches = excel_re.findall('(20\\d{2}/\\d{1,2}/\\d{1,2})', normalized)
    if len(matches) >= 2:
        return (matches[0], matches[1])
    return ('', '')

def excel_normalize_date_text(value: excel_Any) -> str:
    if value is None:
        return ''
    if isinstance(value, excel_pd.Timestamp):
        return value.strftime('%Y/%m/%d')
    excel_text = str(value).strip()
    if not excel_text:
        return ''
    excel_text = excel_text.replace('年', '/').replace('月', '/').replace('日', '')
    excel_text = excel_text.replace('.', '/').replace('-', '/')
    try:
        dt = excel_pd.to_datetime(excel_text, errors='coerce')
        if excel_pd.isna(dt):
            return ''
        return dt.strftime('%Y/%m/%d')
    except Exception:
        return ''

def excel_filter_rows_by_requirement_date_range(rows: excel_List[excel_Dict[str, excel_Any]], columns: excel_List[str], user_requirement: str) -> excel_Tuple[excel_List[excel_Dict[str, excel_Any]], excel_Dict[str, excel_Any]]:
    start_text, end_text = excel_extract_date_range_from_requirement(user_requirement)
    if not start_text or not end_text:
        return (rows, {'applied': False, 'reason': 'no date range detected'})
    start_dt = excel_pd.to_datetime(start_text, errors='coerce')
    end_dt = excel_pd.to_datetime(end_text, errors='coerce')
    if excel_pd.isna(start_dt) or excel_pd.isna(end_dt):
        return (rows, {'applied': False, 'reason': 'invalid date range', 'start': start_text, 'end': end_text})
    date_columns = [c for c in columns or [] if excel_is_time_like_label(c)]
    if not date_columns and rows:
        sample_keys = list(rows[0].keys())
        date_columns = [c for c in sample_keys if excel_is_time_like_label(c)]
    if not date_columns:
        return (rows, {'applied': False, 'reason': 'no date column detected', 'start': start_text, 'end': end_text})
    # Ledgers repeat a small set of reporting dates. Scope the cache to this
    # filter call and bound both the number and length of retained values.
    dates = {}

    def in_range(value):
        cache = isinstance(value, str) and len(value) <= 128
        if cache and value in dates:
            return dates[value]
        normalized = excel_normalize_date_text(value)
        dt = excel_pd.to_datetime(normalized, errors='coerce') if normalized else None
        inside = not excel_pd.isna(dt) and start_dt <= dt <= end_dt
        if cache and len(dates) < 256:
            dates[value] = inside
        return inside

    kept: excel_List[excel_Dict[str, excel_Any]] = []
    for row in rows:
        if any(in_range(row.get(col, '')) for col in date_columns):
            kept.append(row)
    return (kept, {'applied': True, 'start': start_dt.strftime('%Y/%m/%d'), 'end': end_dt.strftime('%Y/%m/%d'), 'date_columns': date_columns, 'before_count': len(rows), 'after_count': len(kept)})

def excel_is_conflicting_label_match(left_label: str, right_label: str) -> bool:
    left = str(left_label).strip()
    right = str(right_label).strip()
    if not left or not right:
        return False
    nl = excel_normalize_label(left)
    nr = excel_normalize_label(right)
    if nl == nr:
        return False
    ratio_markers = ['占比', '比例', '比率', '率', '百分比']
    age_markers = ['年龄', '岁', '老年', '中位数']
    avg_markers = ['平均', '均', '中位']
    left_has_ratio = any((x in left for x in ratio_markers)) or any((x in nl for x in ratio_markers))
    right_has_ratio = any((x in right for x in ratio_markers)) or any((x in nr for x in ratio_markers))
    if left_has_ratio != right_has_ratio:
        return True
    left_has_age = any((x in left for x in age_markers)) or any((x in nl for x in age_markers))
    right_has_age = any((x in right for x in age_markers)) or any((x in nr for x in age_markers))
    if left_has_age != right_has_age:
        return True
    left_has_avg = any((x in left for x in avg_markers)) or any((x in nl for x in avg_markers))
    right_has_avg = any((x in right for x in avg_markers)) or any((x in nr for x in avg_markers))
    if left_has_avg != right_has_avg and nl != nr:
        return True
    return False

def excel_parse_possible_list_value(value: excel_Any) -> excel_List[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if value is None:
        return []
    excel_text = str(value).strip()
    if not excel_text:
        return []

    def _clean_list(items: excel_List[excel_Any]) -> excel_List[str]:
        out: excel_List[str] = []
        for item in items:
            val = str(item).strip().strip('"').strip("'")
            if val:
                out.append(val)
        return out
    if excel_text.startswith('[') and excel_text.endswith(']') or (excel_text.startswith('(') and excel_text.endswith(')')):
        try:
            parsed = excel_json.loads(excel_text.replace("'", '"'))
            if isinstance(parsed, list):
                return _clean_list(parsed)
        except Exception:
            pass
        try:
            import ast
            parsed = ast.literal_eval(excel_text)
            if isinstance(parsed, list):
                return _clean_list(parsed)
        except Exception:
            pass
        inner = excel_text[1:-1].strip()
        if inner:
            rough = excel_re.split('\\s*,\\s*|\\s*，\\s*|\\n+|\\s*;\\s*|\\s*；\\s*', inner)
            cleaned = _clean_list(rough)
            if len(cleaned) > 1:
                return cleaned
    if '\n' in excel_text:
        parts = _clean_list(excel_text.splitlines())
        if len(parts) > 1:
            return parts
    if '，' in excel_text or ',' in excel_text or '；' in excel_text or (';' in excel_text):
        parts = _clean_list(excel_re.split('\\s*,\\s*|\\s*，\\s*|\\s*;\\s*|\\s*；\\s*', excel_text))
        if len(parts) > 1:
            return parts
    return []

def excel_convert_fields_payload_to_general_rows(fields_payload: excel_Dict[str, excel_Dict[str, str]], filename: str) -> excel_Dict[str, excel_Any]:
    list_candidates: excel_Dict[str, excel_List[str]] = {}
    scalar_fields: excel_Dict[str, str] = {}
    for field_name, field_obj in (fields_payload or {}).items():
        raw_value = ''
        if isinstance(field_obj, dict):
            raw_value = field_obj.get('value', '')
        else:
            raw_value = field_obj
        parsed_list = excel_parse_possible_list_value(raw_value)
        if parsed_list:
            list_candidates[str(field_name).strip()] = parsed_list
        else:
            scalar_fields[str(field_name).strip()] = str(raw_value).strip()
    valid_lengths = sorted({len(v) for v in list_candidates.values() if len(v) > 0})
    if valid_lengths:
        freq: excel_Dict[int, int] = {}
        for vals in list_candidates.values():
            freq[len(vals)] = freq.get(len(vals), 0) + 1
        target_len = sorted(freq.items(), key=lambda x: (x[1], x[0]), reverse=True)[0][0]
        row_headers: excel_List[str] = []
        for key in list_candidates.keys():
            if len(list_candidates.get(key, [])) == target_len and key not in row_headers:
                row_headers.append(key)
        for key in scalar_fields.keys():
            if key and key not in row_headers:
                row_headers.append(key)
        rows: excel_List[excel_Dict[str, str]] = []
        for idx in range(target_len):
            row: excel_Dict[str, str] = {}
            non_empty_hits = 0
            for header in row_headers:
                vals = list_candidates.get(header)
                if vals and len(vals) == target_len:
                    value = vals[idx] if idx < len(vals) else ''
                else:
                    value = scalar_fields.get(header, '')
                row[header] = str(value).strip()
                if row[header]:
                    non_empty_hits += 1
            if non_empty_hits > 0:
                rows.append(row)
        if rows:
            return {'mode': 'rows', 'columns': row_headers, 'rows': rows, 'source_file': filename, 'expanded_from_fields': True, 'structure_upgrade': 'fields_to_rows_by_list_alignment'}
    non_empty_scalar_headers = [k for k, v in scalar_fields.items() if str(v).strip()]
    if len(non_empty_scalar_headers) >= 2:
        one_row = {header: scalar_fields.get(header, '') for header in non_empty_scalar_headers}
        return {'mode': 'rows', 'columns': non_empty_scalar_headers, 'rows': [one_row], 'source_file': filename, 'expanded_from_fields': True, 'structure_upgrade': 'fields_to_single_row'}
    return {'mode': 'fields', 'fields': fields_payload, 'source_file': filename}

def excel_convert_fields_payload_to_template_rows(fields_payload: excel_Dict[str, excel_Dict[str, str]], template_headers: excel_List[str], filename: str) -> excel_Dict[str, excel_Any]:
    list_candidates: excel_Dict[str, excel_List[str]] = {}
    scalar_fields: excel_Dict[str, str] = {}
    for header in template_headers:
        field_obj = fields_payload.get(header, {}) or {}
        raw_value = field_obj.get('value', '') if isinstance(field_obj, dict) else ''
        parsed_list = excel_parse_possible_list_value(raw_value)
        if parsed_list:
            list_candidates[header] = parsed_list
        else:
            scalar_fields[header] = str(raw_value).strip()
    valid_lengths = sorted({len(v) for v in list_candidates.values() if len(v) > 0})
    if not valid_lengths:
        return {'mode': 'fields', 'fields': fields_payload, 'source_file': filename}
    freq: excel_Dict[int, int] = {}
    for vals in list_candidates.values():
        freq[len(vals)] = freq.get(len(vals), 0) + 1
    target_len = sorted(freq.items(), key=lambda x: (x[1], x[0]), reverse=True)[0][0]
    aligned_headers = [h for h, v in list_candidates.items() if len(v) == target_len]
    if not aligned_headers:
        return {'mode': 'fields', 'fields': fields_payload, 'source_file': filename}
    rows: excel_List[excel_Dict[str, str]] = []
    for idx in range(target_len):
        row = {}
        non_empty_hits = 0
        for header in template_headers:
            vals = list_candidates.get(header)
            if vals and len(vals) == target_len:
                value = vals[idx] if idx < len(vals) else ''
            else:
                value = scalar_fields.get(header, '')
            row[header] = value
            if str(value).strip():
                non_empty_hits += 1
        aligned_hit = any((str(row.get(h, '')).strip() for h in aligned_headers))
        if aligned_hit or non_empty_hits > 0:
            rows.append(row)
    if rows:
        return {'mode': 'rows', 'columns': template_headers, 'rows': rows, 'source_file': filename, 'expanded_from_fields': True}
    return {'mode': 'fields', 'fields': fields_payload, 'source_file': filename}

def excel_ai_detect_row_structure(columns: excel_List[str], sample_rows: excel_List[excel_Dict[str, excel_Any]], engine_name: str) -> excel_Dict[str, excel_Any]:
    cols = [str(c).strip() for c in columns if str(c).strip()]
    samples = []
    for row in (sample_rows or [])[:5]:
        if isinstance(row, dict):
            samples.append({str(k).strip(): '' if v is None else str(v).strip() for k, v in row.items() if str(k).strip()})
    if not cols:
        return {'table_type': 'wide', 'dimension_fields': [], 'metric_name_field': '', 'metric_value_field': '', 'reason': 'empty columns fallback'}
    prompt = f'\n你是一个表格结构识别助手。\n\n表头列表：\n{excel_json.dumps(cols, ensure_ascii=False)}\n\n样例行数据：\n{excel_json.dumps(samples, ensure_ascii=False)}\n\n请判断这批行数据更接近哪一种结构，并只返回一个 JSON 对象：\n\n{{\n  "table_type": "wide" 或 "long",\n  "dimension_fields": ["..."],\n  "metric_name_field": "...",\n  "metric_value_field": "...",\n  "reason": "..."\n}}\n\n规则：\n1. wide 表：一行里已经包含多个业务字段，适合直接写模板\n2. long 表：一行通常表示一个“维度组合 + 指标名 + 指标值”\n3. 如果是 long 表：\n   - dimension_fields 填维度列名数组\n   - metric_name_field 填“指标名”那一列\n   - metric_value_field 填“指标值”那一列\n4. 如果是 wide 表，后三个字段返回空数组或空字符串\n5. 只能返回 JSON，不要解释文字\n'
    try:
        parsed = excel_safe_llm_json_call('row_structure_detect.txt', engine_name, prompt)
        if isinstance(parsed, dict):
            table_type = str(parsed.get('table_type', '')).strip().lower()
            dim_fields = parsed.get('dimension_fields', [])
            metric_name_field = str(parsed.get('metric_name_field', '')).strip()
            metric_value_field = str(parsed.get('metric_value_field', '')).strip()
            if table_type in {'wide', 'long'}:
                return {'table_type': table_type, 'dimension_fields': [str(x).strip() for x in dim_fields if str(x).strip()], 'metric_name_field': metric_name_field, 'metric_value_field': metric_value_field, 'reason': str(parsed.get('reason', '')).strip()}
    except (ModelRequestError, TimeoutError):
        raise
    except Exception:
        pass
    metric_name_field = ''
    metric_value_field = ''
    dimension_fields: excel_List[str] = []
    for col in cols:
        bucket = excel_semantic_bucket(col)
        if not metric_name_field and bucket == 'metric':
            metric_name_field = col
            continue
        if not metric_value_field and bucket in {'value', 'cases', 'tests', 'deaths'}:
            metric_value_field = col
            continue
        if bucket != 'quote':
            dimension_fields.append(col)
    if metric_name_field and metric_value_field:
        return {'table_type': 'long', 'dimension_fields': dimension_fields, 'metric_name_field': metric_name_field, 'metric_value_field': metric_value_field, 'reason': 'fallback by semantic bucket'}
    return {'table_type': 'wide', 'dimension_fields': [], 'metric_name_field': '', 'metric_value_field': '', 'reason': 'fallback wide'}

def excel_has_derived_or_ratio_semantics(text: str) -> bool:
    n = excel_normalize_label(text)
    keywords = ['占比', '比例', '比重', '占率', '中位数', '中位', '百分比']
    return any((k in n for k in keywords))

def excel_is_mapping_conflicted(candidate_label: str, template_label: str) -> bool:
    c = str(candidate_label).strip()
    t = str(template_label).strip()
    if not c or not t:
        return False
    nc = excel_normalize_label(c)
    nt = excel_normalize_label(t)
    if excel_has_derived_or_ratio_semantics(c) and (not excel_has_derived_or_ratio_semantics(t)):
        return True
    if ('中位' in nc or 'median' in nc) and ('人口' in nt or '人数' in nt or '数量' in nt):
        return True
    if ('年龄' in nc and '人口' in nt) and nc != nt:
        return True
    return False

def excel_coerce_rows_to_template(rows_data, template_headers):
    return [{header: row.get(header, '') for header in template_headers}
            for row in align_rows(rows_data, template_headers) if row]


def excel_template_source_rows(parsed_data, filename):
    """Keep source labels until fill, unwrapping values without exposing quotes."""
    if isinstance(parsed_data, dict):
        parsed_data = next((parsed_data[k] for k in ('data', 'rows', 'items', 'records')
                            if isinstance(parsed_data.get(k), list) and parsed_data[k]), None)
    if not isinstance(parsed_data, list):
        return None
    rows = []
    columns = {}
    for item in parsed_data:
        if not isinstance(item, dict):
            continue
        row = {}
        for key, value in item.items():
            if not isinstance(key, str) or not key.strip():
                continue
            if isinstance(value, dict):
                value = value.get('value')
            row[key] = '' if value is None else str(value).strip()
        if any(row.values()):
            columns.update(dict.fromkeys(row))
            rows.append(row)
    return {'mode': 'rows', 'columns': list(columns), 'rows': rows, 'source_file': filename,
            'template_skipped_rows': len(parsed_data) - len(rows)}


def excel_coerce_parsed_template_result_to_rows(parsed_data: excel_JsonType, template_headers: excel_List[str], filename: str, engine_name: str='DeepSeek') -> excel_Dict[str, excel_Any]:
    records = excel_template_source_rows(parsed_data, filename)
    if records is not None:
        return records
    if isinstance(parsed_data, dict):
        template_to_candidate = match_headers(template_headers, parsed_data)
        fields: excel_Dict[str, excel_Dict[str, str]] = {}
        for header in template_headers:
            obj = parsed_data.get(template_to_candidate.get(header))
            if isinstance(obj, dict):
                value_text = str(obj.get('value', '')).strip()
                quote_text = str(obj.get('quote', '')).strip()
            else:
                value_text = str(obj).strip() if obj is not None else ''
                quote_text = ''
            fields[header] = {'value': value_text, 'quote': quote_text, 'source_file': filename}
        converted = excel_convert_fields_payload_to_template_rows(fields, template_headers, filename)
        if converted.get('mode') == 'rows' and converted.get('rows'):
            converted['header_mapping'] = template_to_candidate
            return converted
        single_row = {header: fields.get(header, {}).get('value', '') for header in template_headers}
        if any((str(v).strip() for v in single_row.values())):
            return {'mode': 'rows', 'columns': template_headers, 'rows': [single_row], 'source_file': filename, 'expanded_from_fields': True, 'header_mapping': template_to_candidate}
        return {'mode': 'fields', 'fields': fields, 'source_file': filename, 'expanded_from_fields': True, 'header_mapping': template_to_candidate}
    return {'mode': 'rows', 'columns': template_headers, 'rows': [], 'source_file': filename}

def excel_ai_map_labels_to_template(candidate_labels, template_fields, engine_name):
    matched = match_headers(candidate_labels, template_fields)
    return {label: matched.get(label, '') for label in candidate_labels}

def excel_normalize_rows_for_template(rows: excel_List[excel_Dict[str, excel_Any]], columns: excel_List[str], template_fields: excel_List[str], engine_name: str, *, currencies=None) -> excel_Dict[str, excel_Any]:
    diagnostics: excel_Dict[str, excel_Any] = {'table_type': 'unknown', 'structure': {}, 'source_to_template_map': {}, 'metric_to_template_map': {}, 'source_columns': [str(c).strip() for c in columns if str(c).strip()]}
    if not rows:
        return {'normalized_rows': [], 'diagnostics': diagnostics}
    # A metric/value table can be pivoted when the template requests the
    # individual metrics. Otherwise retain the original detail rows.
    pair = match_headers(['Metric', 'Value'], columns)
    pivot = len(pair) == 2 and not match_headers(pair.values(), template_fields)
    structure = {'table_type': 'wide'}
    if pivot:
        structure = {'table_type': 'long', 'dimension_fields': [c for c in columns if c not in pair.values()],
                     'metric_name_field': pair['Metric'], 'metric_value_field': pair['Value']}
    diagnostics['structure'] = structure
    table_type = structure.get('table_type', 'wide')
    diagnostics['table_type'] = table_type
    if table_type == 'wide':
        source_to_template_map = excel_ai_map_labels_to_template(columns, template_fields, engine_name)
        diagnostics['source_to_template_map'] = source_to_template_map
        normalized_rows = list(align_rows(rows, template_fields))
        return {'normalized_rows': normalized_rows, 'diagnostics': diagnostics}
    dimension_fields = [str(x).strip() for x in structure.get('dimension_fields', []) if str(x).strip()]
    metric_name_field = str(structure.get('metric_name_field', '')).strip()
    metric_value_field = str(structure.get('metric_value_field', '')).strip()
    dim_to_template_map = excel_ai_map_labels_to_template(dimension_fields, template_fields, engine_name)
    diagnostics['source_to_template_map'] = dim_to_template_map
    metric_candidates = list(dict.fromkeys(str(r[metric_name_field]).strip() for r in rows if not is_blank(r.get(metric_name_field))))
    metric_to_template_map = excel_ai_map_labels_to_template(metric_candidates, template_fields, engine_name)
    diagnostics['metric_to_template_map'] = metric_to_template_map
    grouped: excel_Dict[excel_Tuple[excel_Any, ...], excel_Dict[str, excel_Any]] = {}
    grouped_units = {}
    row_counter = 0
    for row in rows:
        row_counter += 1
        dim_key_values = [str(row.get(dim, '')).strip() for dim in dimension_fields]
        group_key = tuple(dim_key_values) if dim_key_values else (f'__row_{row_counter}',)
        metric_name = str(row.get(metric_name_field, '')).strip() if metric_name_field else ''
        tpl_metric_field = metric_to_template_map.get(metric_name, '')
        if not tpl_metric_field or is_blank(row.get(metric_value_field)):
            diagnostics['skipped_rows'] = diagnostics.get('skipped_rows', 0) + 1
            continue
        if group_key not in grouped:
            grouped[group_key] = {dest: str(row[src]).strip() for src, dest in dim_to_template_map.items()
                                  if dest and not is_blank(row.get(src))}
        if currencies is not None:
            grouped_units[group_key] = finance.combine(grouped_units.get(group_key), currencies[row_counter - 1])
        metric_value = str(row[metric_value_field]).strip()
        previous = grouped[group_key].get(tpl_metric_field)
        if previous is not None and previous != metric_value:
            raise excel_HTTPException(400, 'Conflicting values for the same template field. Check duplicate records and try again.')
        grouped[group_key][tpl_metric_field] = metric_value
    result = {'normalized_rows': list(grouped.values()), 'diagnostics': diagnostics}
    if currencies is not None:
        result['currencies'] = list(grouped_units.values())
    return result

def excel_prepare_rows_for_template(rows_data: excel_List[excel_Dict[str, excel_Any]], template_headers: excel_List[str], engine_name: str) -> excel_Tuple[excel_List[excel_Dict[str, excel_Any]], excel_Dict[str, excel_Any]]:
    normalized = excel_normalize_rows_for_template(rows=rows_data, columns=excel_union_row_columns(rows_data), template_fields=template_headers, engine_name=engine_name)
    diagnostics = normalized.get('diagnostics', {})
    diagnostics['preprocess_applied'] = bool(rows_data)
    diagnostics['preprocess_type'] = diagnostics.get('table_type', '')
    diagnostics['pivoted_row_count'] = len(normalized.get('normalized_rows', []))
    return (normalized.get('normalized_rows', []), diagnostics)

def excel_fill_rows_into_template_by_ai_mapping(ws, rows_data: excel_List[excel_Dict[str, excel_Any]], template_headers: excel_List[str], template_header_row_index: int, engine_name: str, column_indices=None, *, currencies=None) -> excel_Dict[str, excel_Any]:
    from backend.excel_template import fill_rows

    return fill_rows(ws, rows_data, template_headers, template_header_row_index, column_indices, currencies=currencies)


def excel_fill_fields_by_header_row(ws, flat_data: excel_Dict[str, excel_Any], engine_name: str) -> excel_Dict[str, excel_Any]:
    from backend.excel_template import fill_rows, template_headers

    layout = template_headers(ws, sources=flat_data)
    result = fill_rows(ws, [flat_data], layout['headers'], layout['row_index'], layout['column_indices'])
    result['header_row_index'] = layout['row_index']
    result['header_mapping'] = result['template_header_map']
    return result

def _template_rows(item):
    if item.get('mode') == 'rows':
        rows = detail_rows(item.get('rows', []))
        if rows is None:
            raise excel_HTTPException(409, 'The saved result is missing or damaged. Retry extraction for this file.')
        if not rows:
            if item.get('preview_rows'):
                excel_get_full_rows_or_error(item)
            raise excel_HTTPException(404, 'No data available for export.')
        return rows
    fields = item.get('fields', item.get('flat_data'))
    if not isinstance(fields, dict):
        raise excel_HTTPException(409, 'The saved result is missing or damaged. Retry extraction for this file.')
    return [fields]


def _template_plan(ws, records):
    """Resolve the physical layout before applying any user edits to field names."""
    from backend.excel_template import template_headers

    sources = {}
    groups = []
    for item in records:
        source = _template_rows(item)
        labels = item.get('columns') or excel_union_row_columns(source)
        if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
            raise excel_HTTPException(409, 'The saved result is missing or damaged. Retry extraction for this file.')
        for row in source:
            sources.update(dict.fromkeys(row))
        groups.append((item, source, labels))
    info = template_headers(ws, sources)
    headers = info['headers']
    names, cells = excel_collect_placeholders_from_workbook(ws.parent, ws.title)
    # Scalar forms have one destination per placeholder. Detail tables have
    # one destination per row, including batches made up only of field tasks.
    has_detail = len(headers) >= 2 or bool(match_headers(headers, sources))
    mixed = bool(names and has_detail and all(cell.row < info['row_index'] for cell, _ in cells))
    form = bool(names) and not mixed
    targets = list(names)
    if not form:
        for header, col in zip(headers, info['column_indices']):
            cell = ws._cells.get((info['row_index'] + 1, col))
            if cell is None or cell.data_type != 'f':
                targets.append(header)
    return groups, info, names, cells, form, sources, list(dict.fromkeys(targets))


def excel_preview_template(records, template_file, *, sheet_name=''):
    wb = excel_open_template_workbook(template_file.file)
    try:
        ws = _template_worksheet(wb, sheet_name)
        sheets = [sheet.title for sheet in wb.worksheets]
        groups, *_, sources, targets = _template_plan(ws, records)
        # A cover sheet can be empty. Keep the sheet picker available in that case.
        if not targets and len(sheets) == 1:
            raise excel_HTTPException(400, 'No placeholders or matching column headers found in the template.')
        rows = (row for _, group, _ in groups for row in group)
        result = {**mapping_preview(sources, targets, rows=rows), 'sheets': sheets, 'sheet_name': ws.title}
        if any(sheet.sheet_state != 'visible' for sheet in wb.worksheets):
            result['sheet_info'] = [{'name': sheet.title, 'state': sheet.sheet_state} for sheet in wb.worksheets]
        return result
    finally:
        wb.close()


def _write_template_records(ws, records, engine_name, mapping=None):
    """Keep the record-to-task boundaries until the actual writes are known."""
    from bisect import bisect_right

    groups, info, names, cells, form, sources, targets = _template_plan(ws, records)
    # Keep source units outside the mapped business fields. A template may omit
    # the currency column entirely, or a manual mapping may explicitly skip it.
    originals = groups
    if mapping:
        revised = []
        for item, source, _ in groups:
            mapped = apply_mapping(source, targets, mapping, sources=sources)
            revised.append((item, mapped, excel_union_row_columns(mapped)))
        groups = revised
    excluded = {key for key, value in (mapping or {}).items() if not value}
    names = [name for name in names if name not in excluded]
    headers = [header for header in info['headers'] if header not in excluded]
    columns_by_header = dict(zip(info['headers'], info['column_indices']))
    rows, ends, currencies = [], [], []
    omitted = 0
    for (item, source, columns), (_, original, labels) in zip(groups, originals, strict=True):
        unit_fields = finance.currency_columns(labels)
        units = [finance.row_currency(row, unit_fields) for row in original]
        skipped = item.get('template_skipped_rows', 0)
        if isinstance(skipped, int) and skipped > 0:
            omitted += skipped
        if form:
            rows.extend(source)
            currencies.extend(units)
        else:
            result = excel_normalize_rows_for_template(source, columns, headers, engine_name, currencies=units)
            rows.extend(result['normalized_rows'])
            currencies.extend(result.get('currencies', units))
            omitted += result['diagnostics'].get('skipped_rows', 0)
        ends.append(len(rows))

    if form:
        filled = _fill_form(names, cells, rows, currencies)
    else:
        filled = excel_fill_rows_into_template_by_ai_mapping(
            ws, rows, headers, info['row_index'], engine_name,
            column_indices=[columns_by_header[h] for h in headers], currencies=currencies)
    if not filled.get('header_hits') and not filled.get('placeholder_hits'):
        raise excel_HTTPException(400, 'No placeholders or matching column headers found in the template.')

    used = {bisect_right(ends, index) for index in filled.pop('written_indices')}
    if names and not form:
        # Only contributing tasks can supply common fields above the detail
        # table. Conflicting customers or dates must not overwrite each other.
        fixed = _fill_form(names, cells, [row for i in sorted(used) for row in groups[i][1]],
                           [finance.row_currency(row, finance.currency_columns(row))
                            for i in sorted(used) for row in originals[i][1]])
        filled['placeholder_hits'] = fixed['placeholder_hits']
        filled['missing_fields'].extend(fixed['missing_fields'])
    filled['skipped_tasks'] = [i for i in range(len(records)) if i not in used]
    filled['skipped_rows'] += omitted
    filled.update(template_headers=headers, template_header_row_index=info['row_index'], target_sheet_name=ws.title)
    filled.setdefault('header_hits', 0)
    filled.setdefault('placeholder_hits', 0)
    return filled


def excel_autofill_excel_flex(template_path: str, output_path: str, payload: dict, engine_name: str,
                              *, mapping=None, sheet_name='') -> dict:
    from backend.result_exports import atomic_output
    wb = excel_open_template_workbook(template_path)
    try:
        ws = _template_worksheet(wb, sheet_name)
        records = payload['records'] if payload.get('mode') == 'batch' else [payload]
        diagnostics = _write_template_records(ws, records, engine_name, mapping)
        diagnostics['formatting'] = excel_apply_table_format_instructions_to_workbook(
            wb, user_requirement=str(payload.get('user_requirement') or ''),
            format_config=payload.get('format_instructions'), header_row_index=diagnostics['template_header_row_index'],
            sheet_name=ws.title)
        try:
            with atomic_output(output_path, failure_message='The filled workbook could not be saved. Check disk space and try again.') as stream:
                wb.save(stream)
        except excel_HTTPException:
            raise
        except Exception as exc:
            raise excel_HTTPException(500, 'The filled workbook could not be saved. Check disk space and try again.') from exc
        return diagnostics
    finally:
        wb.close()

def excel_parse_excel_with_llm(excel_payload, filename, engine_name, user_requirement, template_headers, template_header_to_standard):
    """Project the source in order, without sending workbook rows to a model."""
    rows = [row for row in excel_payload.get('rows', []) if isinstance(row, dict)]
    columns = excel_payload.get('columns') or excel_union_row_columns(rows)
    result = {'mode': 'rows', 'columns': columns, 'rows': rows}
    if template_headers:
        mapping = match_headers(template_headers, columns)
        result.update(template_headers=template_headers, template_header_map=mapping)
        metric_pair = match_headers(['Metric', 'Value'], columns)
        if len(metric_pair) == 2 and not match_headers(metric_pair.values(), template_headers):
            return excel__refresh_rows_metadata(result)
        aligned = excel_coerce_rows_to_template(rows, template_headers)
        # Keep the original schema for partial matches. The writer will then
        # report the records it actually skipped, even after a template retry.
        # Preserve independent units when an amount-only template is supplied
        # at upload time. The later write needs them to check currency masks.
        lost_unit = set(finance.currency_columns(columns)) - set(mapping.values())
        if aligned and len(aligned) == len(rows) and not lost_unit:
            result.update(columns=template_headers, rows=aligned)
    return excel__refresh_rows_metadata(result)

@excel_app.post('/upload')
async def excel_upload_file(file: excel_UploadFile=excel_File(...), db: excel_Session=excel_Depends(excel_get_db)):
    with storage.store_sources([file]) as (sources, _):
        create_parse_tasks(db, sources, 'uploaded')
        task_id = sources[0][0]
    return {'message': 'File uploaded and saved.', 'task_id': task_id}

@excel_app.post('/llm/parse/batch')
async def excel_batch_parse_documents(background_tasks: excel_BackgroundTasks, files: excel_List[excel_UploadFile]=excel_File(...), model: str=excel_Form('DeepSeek'), user_requirement: str=excel_Form('请智能提取文档中的核心实体要素'), template_file: excel_UploadFile=excel_File(None), db: excel_Session=excel_Depends(excel_get_db), *, sheet_name: str=''):
    engine_name = _a23_resolve_backend_engine(model)
    batch_id = str(excel_uuid.uuid4())[:12]
    response_tasks = []
    with storage.store_sources(files, template_file) as (sources, shared_template_path):
        readers = storage.parse_background_tasks(background_tasks, shared_template_path, excel_safe_remove_file)
        for task_id, name, path in sources:
            storage.queue_parse(readers, excel_background_parse_task, task_id, path, engine_name, user_requirement, shared_template_path, sheet_name)
            response_tasks.append({'task_id': task_id, 'filename': name, 'status': 'queued'})
        create_parse_tasks(db, sources, 'queued', result_json='')
    return {'message': f'Files received and queued for processing: {len(files)}.', 'batch_id': batch_id, 'tasks': response_tasks}

def excel_is_time_like_label(label: str) -> bool:
    n = excel_normalize_label(label)
    if not n:
        return False
    keywords = ['日期', '时间', '年月', '月份', 'month', 'date', 'time', 'day', 'dt']
    return any((k in n for k in keywords))

def excel_is_metric_like_label(label: str) -> bool:
    n = excel_normalize_label(label)
    if not n:
        return False
    keywords = ['指标', '项目', '科目', '类型', '类别', 'metric', 'measure', 'item', 'name']
    return any((k in n for k in keywords))

def excel_reorder_rows_by_headers(rows_data: excel_List[excel_Dict[str, excel_Any]], headers_order: excel_List[str]) -> excel_List[excel_Dict[str, str]]:
    ordered_headers = [str(h).strip() for h in headers_order or [] if str(h).strip()]
    out: excel_List[excel_Dict[str, str]] = []
    for row in rows_data or []:
        if not isinstance(row, dict):
            continue
        ordered_row: excel_Dict[str, str] = {}
        if ordered_headers:
            for header in ordered_headers:
                ordered_row[header] = str(row.get(header, '')).strip()
        else:
            for k, v in row.items():
                ordered_row[str(k).strip()] = str(v).strip()
        out.append(ordered_row)
    return out

def excel_sort_rows_by_source_order(rows_data: excel_List[excel_Dict[str, excel_Any]], source_rows: excel_List[excel_Dict[str, excel_Any]], template_headers: excel_List[str]) -> excel_List[excel_Dict[str, str]]:
    rows = excel_reorder_rows_by_headers(rows_data, template_headers)
    if not rows or not source_rows:
        return rows
    compare_headers = [h for h in template_headers if not excel_is_metric_like_label(h) and (not excel_is_time_like_label(h))]
    if not compare_headers:
        compare_headers = [str(h).strip() for h in template_headers if str(h).strip()]
    source_positions: excel_Dict[excel_Tuple[str, ...], int] = {}
    for idx, src in enumerate(source_rows):
        if not isinstance(src, dict):
            continue
        key = tuple((str(src.get(h, '')).strip() for h in compare_headers))
        if key not in source_positions:
            source_positions[key] = idx
    decorated = []
    for idx, row in enumerate(rows):
        key = tuple((str(row.get(h, '')).strip() for h in compare_headers))
        decorated.append((source_positions.get(key, 10 ** 9), idx, row))
    decorated.sort(key=lambda x: (x[0], x[1]))
    return [row for _, _, row in decorated]

def excel_background_parse_task(task_id: str, file_path: str, engine_name: str, user_requirement: str, template_path: str='', *, sheet_name: str=''):
    db_gen = excel_get_db()
    db = next(db_gen)
    try:
        if excel_is_task_cancelled(db, task_id):
            return
        task = db.query(excel_ParseTask).filter(excel_ParseTask.task_id == task_id).first()
        filename = task.file_name if task else 'Unknown file'
        db.rollback()  # Release the read connection before opening documents or waiting on a model.
        ext = excel_os.path.splitext(file_path)[1].lower()
        template_headers: excel_List[str] = []
        template_header_to_standard: excel_Dict[str, str] = {}
        template_row_index = None
        if template_path and excel_os.path.exists(template_path) and template_path.lower().endswith('.xlsx'):
            try:
                if excel_is_task_cancelled(db, task_id):
                    return
                template_info = excel_extract_template_headers_from_workbook(template_path, sheet_name=sheet_name)
                if excel_is_task_cancelled(db, task_id):
                    return
                template_headers = excel_unique_non_empty(template_info.get('headers', []) + template_info.get('placeholder_names', []))
                template_row_index = template_info.get('row_index')
                if template_headers and ext != '.xlsx':
                    if excel_is_task_cancelled(db, task_id):
                        return
                    _, template_header_to_standard = excel_classify_template_headers_by_ai(template_headers, engine_name)
                    if excel_is_task_cancelled(db, task_id):
                        return
            except excel_HTTPException as exc:
                raise DocumentReadError(str(exc.detail)) from exc
        if ext == '.xlsx':
            if excel_is_task_cancelled(db, task_id):
                return
            excel_payload = excel_extract_excel_rows(file_path)
            if excel_is_task_cancelled(db, task_id):
                return
            excel_payload['source_file'] = filename
            excel_payload['source_columns'] = excel_payload.get('columns', [])
            if excel_is_task_cancelled(db, task_id):
                return
            filtered_rows, date_filter_info = excel_filter_rows_by_requirement_date_range(excel_payload.get('rows', []), excel_payload.get('columns', []), user_requirement)
            if excel_is_task_cancelled(db, task_id):
                return
            excel_payload['rows'] = filtered_rows
            excel__refresh_rows_metadata(excel_payload)
            excel_payload['date_filter'] = date_filter_info
            final_result = excel_payload
            if template_headers and filtered_rows:
                if excel_is_task_cancelled(db, task_id):
                    return
                # Save original field names and unmatched columns for the mapping
                # editor. Project onto the template only when the user fills it.
                final_result.update(template_headers=template_headers,
                                    template_header_map=match_headers(template_headers, excel_payload['columns']),
                                    template_header_row_index=template_row_index,
                                    template_header_to_standard=template_header_to_standard,
                                    excel_header_row_index=excel_payload.get('header_row_index'))
                if excel_is_task_cancelled(db, task_id):
                    return
        else:
            enhanced_req = excel_build_template_guided_requirement(user_requirement=user_requirement, template_headers=template_headers, template_header_to_standard=template_header_to_standard)
            if excel_is_task_cancelled(db, task_id):
                return
            raw = excel_analyze_document(file_path, engine=engine_name, user_requirement=enhanced_req)
            if excel_is_task_cancelled(db, task_id):
                return
            if excel_is_task_cancelled(db, task_id):
                return
            parsed_data = excel_parse_llm_json(raw)
            if excel_is_task_cancelled(db, task_id):
                return
            if template_headers:
                if excel_is_task_cancelled(db, task_id):
                    return
                converted = excel_coerce_parsed_template_result_to_rows(parsed_data, template_headers, filename, engine_name=engine_name)
                if excel_is_task_cancelled(db, task_id):
                    return
                if converted.get('mode') == 'rows' and (not converted.get('rows')):
                    retry_req = excel_build_template_guided_requirement(user_requirement=user_requirement + '\n【再次强调】如果文本中出现多条记录，必须返回 JSON 数组；如果只能识别到一条记录，也返回只含一个对象的 JSON 数组。', template_headers=template_headers, template_header_to_standard=template_header_to_standard)
                    try:
                        if excel_is_task_cancelled(db, task_id):
                            return
                        retry_raw = excel_analyze_document(file_path, engine=engine_name, user_requirement=retry_req)
                        if excel_is_task_cancelled(db, task_id):
                            return
                        if excel_is_task_cancelled(db, task_id):
                            return
                        retry_parsed = excel_parse_llm_json(retry_raw)
                        if excel_is_task_cancelled(db, task_id):
                            return
                        if excel_is_task_cancelled(db, task_id):
                            return
                        retry_converted = excel_coerce_parsed_template_result_to_rows(retry_parsed, template_headers, filename, engine_name=engine_name)
                        if excel_is_task_cancelled(db, task_id):
                            return
                        if retry_converted.get('rows') or retry_converted.get('mode') == 'fields':
                            converted = retry_converted
                    except (ModelRequestError, TimeoutError):
                        raise
                    except Exception:
                        pass
                if converted.get('mode') == 'fields':
                    fields = converted.get('fields', {})
                    single_row = {h: str((fields.get(h, {}) or {}).get('value', '')).strip() for h in template_headers}
                    if any(single_row.values()):
                        converted['preview_rows'] = [single_row]
                converted['template_headers'] = template_headers
                converted['template_header_row_index'] = template_row_index
                converted['template_header_to_standard'] = template_header_to_standard
                final_result = converted
            else:
                try:
                    if excel_is_task_cancelled(db, task_id):
                        return
                    final_result = excel_detect_structured_rows(parsed_data, filename)
                    if excel_is_task_cancelled(db, task_id):
                        return
                except Exception:
                    if excel_is_task_cancelled(db, task_id):
                        return
                    final_result = excel_detect_field_mode(parsed_data, filename)
                    if excel_is_task_cancelled(db, task_id):
                        return
                    if excel_is_task_cancelled(db, task_id):
                        return
                    upgraded_result = excel_convert_fields_payload_to_general_rows(final_result.get('fields', {}), filename)
                    if excel_is_task_cancelled(db, task_id):
                        return
                    if upgraded_result.get('mode') == 'rows' and upgraded_result.get('rows'):
                        final_result = upgraded_result
                    else:
                        retry_req = excel_build_enhanced_requirement(user_requirement + '\n【再次强调】无模板场景下，如果文本中存在多条对象、多组时间、多组地区、多项指标，必须优先返回 JSON 数组，并保持字段名一致。')
                        try:
                            if excel_is_task_cancelled(db, task_id):
                                return
                            retry_raw = excel_analyze_document(file_path, engine=engine_name, user_requirement=retry_req)
                            if excel_is_task_cancelled(db, task_id):
                                return
                            if excel_is_task_cancelled(db, task_id):
                                return
                            retry_parsed = excel_parse_llm_json(retry_raw)
                            if excel_is_task_cancelled(db, task_id):
                                return
                            try:
                                if excel_is_task_cancelled(db, task_id):
                                    return
                                final_result = excel_detect_structured_rows(retry_parsed, filename)
                                if excel_is_task_cancelled(db, task_id):
                                    return
                                final_result['structure_retry_applied'] = True
                            except Exception:
                                if excel_is_task_cancelled(db, task_id):
                                    return
                                retry_field_result = excel_detect_field_mode(retry_parsed, filename)
                                if excel_is_task_cancelled(db, task_id):
                                    return
                                if excel_is_task_cancelled(db, task_id):
                                    return
                                retry_upgraded = excel_convert_fields_payload_to_general_rows(retry_field_result.get('fields', {}), filename)
                                if excel_is_task_cancelled(db, task_id):
                                    return
                                if retry_upgraded.get('mode') == 'rows' and retry_upgraded.get('rows'):
                                    retry_upgraded['structure_retry_applied'] = True
                                    final_result = retry_upgraded
                                else:
                                    final_result = retry_field_result
                        except (ModelRequestError, TimeoutError):
                            raise
                        except Exception:
                            pass
        if isinstance(final_result, dict):
            excel_attach_trace_bundle_to_result(final_result, file_path, filename)
            final_result['user_requirement'] = user_requirement
            final_result['format_instructions'] = excel_parse_table_format_instructions(user_requirement)
        saved = update_task(db, task_id, 'parsed', task_result_json(final_result, engine_name), unless_cancelled=True)
        if saved:
            storage.write_debug_raw(task_id, final_result, engine_name)
            if not _needs_source(final_result):
                excel_cleanup_uploaded_files_for_task(task_id, file_path=file_path)
    except Exception as exc:
        db.rollback()
        error = {'error': task_error_message(exc, engine_name), 'error_stage': 'background_parse',
                 'error_category': storage.classify_error(exc)}
        update_task(db, task_id, 'error', excel_json.dumps(error, ensure_ascii=False), unless_cancelled=True)
    finally:
        db.close()

@excel_app.post('/llm/parse')
async def excel_parse_document(background_tasks: excel_BackgroundTasks, task_id: str=excel_Form(...), model: str=excel_Form('DeepSeek'), user_requirement: str=excel_Form('请智能提取文档中的核心实体要素'), template_file: excel_UploadFile=excel_File(None), db: excel_Session=excel_Depends(excel_get_db), *, sheet_name: str=''):
    task = db.query(excel_ParseTask).filter(excel_ParseTask.task_id == task_id).first()
    if not task:
        raise excel_HTTPException(status_code=404, detail='Task not found.')
    engine_name = _a23_resolve_backend_engine(model)
    source_path = str(storage.stored_history_path(task.file_path))
    template_path = ''
    if template_file is not None:
        prefix = f'template_{task_id}_{excel_uuid.uuid4().hex[:8]}'
        template_path = storage.save_upload(template_file, prefix, storage.PARSE_TEMPLATE_TYPES)
    try:
        readers = storage.parse_background_tasks(background_tasks, template_path, excel_safe_remove_file)
        storage.queue_parse(readers, excel_background_parse_task, task_id, source_path, engine_name, user_requirement, template_path, sheet_name)
        if not update_task(db, task_id, 'queued', only_uploaded=True):
            raise excel_HTTPException(409, 'This task has already been submitted. Upload the file again to retry.')
    except Exception:
        excel_safe_remove_file(template_path)
        raise
    return {'message': 'Task queued for processing.', 'task_id': task_id, 'status': 'queued'}

@excel_app.get('/task/{task_id}/result')
async def excel_get_task_result(task_id: str, db: excel_Session=excel_Depends(excel_get_db), *, original: bool=False):
    from backend import result_revisions
    task = result_revisions.load_result(db, task_id, original=original)
    if not task:
        raise excel_HTTPException(status_code=404, detail='Task not found.')
    response = task_status_response(task.status, task.result_json)
    if response is not None:
        return response
    try:
        result_data = excel_json.loads(public_task_result(task.result_json))
    except (ValueError, TypeError, RecursionError):
        result_data = None
    if not isinstance(result_data, dict) or not result_data:
        message = 'The saved result is missing or damaged. Retry extraction for this file.'
        return {'status': 'error', 'message': message, 'details': excel_json.dumps({'error': message})}
    if not _needs_source(result_data):
        excel_cleanup_uploaded_files_by_task_id(task_id, db=db)
    result_data['status'] = task.status
    result_revisions.attach(result_data, task)
    return result_data

@excel_app.post('/save')
async def excel_save_result(data: dict, db: excel_Session=excel_Depends(excel_get_db)):
    validate_save(data)
    task_id = data.get('task_id')
    task = db.query(excel_ParseTask).filter(excel_ParseTask.task_id == task_id).first()
    if not task:
        raise excel_HTTPException(status_code=404, detail='Task not found.')
    if data.get('mode') == 'rows':
        final_data = {'mode': 'rows', 'columns': data.get('columns', []), 'rows': data.get('rows', []), 'source_file': data.get('source_file', task.file_name), 'source_columns': data.get('source_columns', []), 'user_requirement': data.get('user_requirement', ''), 'format_instructions': data.get('format_instructions') or excel_parse_table_format_instructions(data.get('user_requirement', ''))}
    else:
        final_data = {'mode': 'fields', 'fields': data.get('fields', {}), 'user_requirement': data.get('user_requirement', ''), 'format_instructions': data.get('format_instructions') or excel_parse_table_format_instructions(data.get('user_requirement', ''))}
    if not update_task(db, task_id, 'completed', excel_json.dumps(final_data, ensure_ascii=False)):
        raise excel_HTTPException(409, 'The current task status does not allow saving results.')
    return {'message': 'Results saved.'}

@excel_app.post('/save/batch')
async def excel_save_batch_result_deprecated():
    raise excel_HTTPException(status_code=410, detail='This endpoint has been retired. Use /batch/save to save batch results.')

@excel_app.post('/batch/save')
async def excel_save_batch_aggregate(data: dict, db: excel_Session=excel_Depends(excel_get_db)):
    validate_save(data, batch=True)
    batch_id = str(data.get('batch_id', '')).strip()
    task_ids = data.get('task_ids', [])
    if not batch_id:
        raise excel_HTTPException(status_code=400, detail='Missing batch_id.')
    if not isinstance(task_ids, list) or not task_ids:
        raise excel_HTTPException(status_code=400, detail='Provide valid task_ids.')
    if data.get('mode') == 'rows':
        final_data = {'mode': 'rows', 'columns': data.get('columns', []), 'rows': data.get('rows', []), 'source_file': data.get('source_file', ''), 'source_columns': data.get('source_columns', []), 'source_header_map': data.get('source_header_map', {}), 'user_requirement': data.get('user_requirement', ''), 'format_instructions': data.get('format_instructions') or excel_parse_table_format_instructions(data.get('user_requirement', ''))}
    else:
        final_data = {'mode': 'fields', 'fields': data.get('fields', {}), 'user_requirement': data.get('user_requirement', ''), 'format_instructions': data.get('format_instructions') or excel_parse_table_format_instructions(data.get('user_requirement', ''))}
    excel_upsert_batch_result(db, batch_id, task_ids, final_data)
    return {'message': 'Batch results saved.', 'batch_id': batch_id, 'saved_task_ids': task_ids}

@excel_app.get('/export/excel')
async def excel_export_excel(task_id: str, db: excel_Session=excel_Depends(excel_get_db)):
    from backend.result_exports import DOWNLOAD_HEADERS
    task = db.query(excel_ParseTask).filter(excel_ParseTask.task_id == task_id).first()
    if not task or task.status not in ('parsed', 'completed') or not task.result_json:
        raise excel_HTTPException(status_code=404, detail='Task not found or no data available for export.')
    saved_data = excel_template_record(task_id, db)
    if saved_data.get('mode') == 'rows':
        rows = detail_rows(excel_get_full_rows_or_error(saved_data))
        if rows is None:
            raise excel_HTTPException(409, 'The saved result is missing or damaged. Retry extraction for this file.')
        for row in rows:
            if isinstance(row, dict):
                for name, value in row.items():
                    if isinstance(value, dict) and 'value' in value:
                        row[name] = value['value']
        columns = saved_data.get('columns') or saved_data.get('template_headers') or None
        if columns is not None and (not isinstance(columns, list) or not all(isinstance(c, str) for c in columns)):
            raise excel_HTTPException(409, 'The saved result is missing or damaged. Retry extraction for this file.')
        df = excel_pd.DataFrame(rows, columns=columns)
    else:
        fields = saved_data.get('fields', {})
        if not isinstance(fields, dict):
            raise excel_HTTPException(409, 'The saved result is missing or damaged. Retry extraction for this file.')
        flat_data = {key: info.get('value', '') if isinstance(info, dict) else info for key, info in fields.items()}
        df = excel_pd.DataFrame([flat_data])
    output_path = str(storage.history_path(f'Smart_Extraction_Results_{task_id}.xlsx'))
    excel_save_dataframe_to_excel_with_format(df, output_path, user_requirement=str(saved_data.get('user_requirement', '') or ''), format_config=saved_data.get('format_instructions'))
    return excel_FileResponse(output_path, filename=excel_os.path.basename(output_path), headers=DOWNLOAD_HEADERS)

@excel_app.get('/export/excel/batch')
async def excel_batch_export_excel(batch_id: str, db: excel_Session=excel_Depends(excel_get_db)):
    batch_id = str(batch_id).strip()
    if not batch_id:
        raise excel_HTTPException(status_code=400, detail='Missing batch_id.')
    batch = excel_get_batch_result(db, batch_id)
    if not batch or not batch.get('result_json'):
        raise excel_HTTPException(status_code=404, detail='Batch results not found.')
    try:
        saved_data = excel_json.loads(batch['result_json'])
    except (ValueError, TypeError, RecursionError):
        saved_data = None
    damaged = 'The saved batch is damaged. Save the results again before exporting.'
    if not isinstance(saved_data, dict):
        raise excel_HTTPException(409, damaged)
    if saved_data.get('mode') == 'rows':
        rows = saved_data.get('rows', [])
        if not isinstance(rows, list):
            raise excel_HTTPException(409, damaged)
        records = detail_rows(excel_get_full_rows_or_error(saved_data))
        if records is None:
            raise excel_HTTPException(409, damaged)
        df = excel_pd.DataFrame(records)
    else:
        fields = saved_data.get('fields', {})
        if not isinstance(fields, dict):
            raise excel_HTTPException(409, damaged)
        flat_data = {key: info.get('value', '') for key, info in fields.items() if isinstance(info, dict)}
        df = excel_pd.DataFrame([flat_data])
    if df.empty:
        raise excel_HTTPException(status_code=404, detail='No data available for export.')
    output_path = str(storage.history_path(f'Batch_Export_{str(excel_uuid.uuid4())[:8]}.xlsx'))
    excel_save_dataframe_to_excel_with_format(df, output_path, user_requirement=str(saved_data.get('user_requirement', '') or ''), format_config=saved_data.get('format_instructions'))
    return excel_FileResponse(output_path, filename=excel_os.path.basename(output_path))

@excel_app.post('/autofill')
async def excel_auto_fill_template(task_id: str=excel_Form(...), template_file: excel_UploadFile=excel_File(...), db: excel_Session=excel_Depends(excel_get_db)):
    storage.validate_upload(template_file, storage.TEMPLATE_TYPES)
    if template_file.filename.lower().endswith('.docx'):
        from .docx_backend import docx_auto_fill_template
        return await docx_auto_fill_template(task_id=task_id, template_file=template_file, db=db)
    return excel_fill_single_template(task_id, template_file, db)


def excel_template_record(task_id, db):
    task = db.get(excel_ParseTask, task_id)
    if not task or not task.result_json:
        raise excel_HTTPException(404, 'Task not found or results not ready.')
    try:
        data = excel_json.loads(task.result_json)
    except (ValueError, TypeError, RecursionError):
        data = None
    if (task.status not in {'parsed', 'completed'} or not isinstance(data, dict)
            or data.get('mode', 'fields') not in ('fields', 'rows')):
        raise excel_HTTPException(409, 'The saved result is missing or damaged. Retry extraction for this file.')
    return data


def excel_fill_single_template(task_id, template_file, db, mapping=None, *, sheet_name=''):
    return _save_filled_template(excel_template_record(task_id, db), template_file, task_id,
                                 mapping=mapping, sheet_name=sheet_name)


def _save_filled_template(payload, template_file, task_id='', *, mapping=None, sheet_name=''):
    from backend.result_exports import download_url
    name = storage.safe_filename(template_file.filename)
    token = excel_uuid.uuid4().hex[:12]
    filename = f'{task_id}_Filled_{token}_{name}' if task_id else f'Combined_Results_{token}_{name}'
    output = str(storage.history_path(filename))
    storage.validate_upload(template_file, {'.xlsx'})
    result = excel_autofill_excel_flex(template_file.file, output, payload, engine_name='DeepSeek',
                                       mapping=mapping, sheet_name=sheet_name)
    summary = {key: result.get(key, 0) for key in ('written_rows', 'skipped_rows', 'incomplete_rows', 'protected_cells')}
    summary['missing_fields'] = result.get('missing_fields', [])
    response = {'message': 'Template filled successfully.', 'download_url': download_url(filename),
                'sheet_name': result['target_sheet_name'], 'fill_summary': summary}
    if not task_id:
        response['skipped_tasks'] = result['skipped_tasks']
    return response

@excel_app.post('/autofill/batch')
async def excel_batch_auto_fill_template(task_ids: str=excel_Form(...), template_file: excel_UploadFile=excel_File(...), db: excel_Session=excel_Depends(excel_get_db)):
    storage.validate_upload(template_file, {'.xlsx'})
    id_list = checked_task_ids(list(dict.fromkeys(t.strip() for t in task_ids.split(',') if t.strip())))
    if not id_list:
        raise excel_HTTPException(status_code=400, detail='No task IDs provided.')
    task_results = []
    for t_id in id_list:
        task = db.query(excel_ParseTask).filter(excel_ParseTask.task_id == t_id).first()
        if task and task.status in {'parsed', 'completed'} and task.result_json:
            task_results.append(excel_template_record(t_id, db))
    if not task_results:
        raise excel_HTTPException(status_code=404, detail='No valid extracted data found.')
    return excel_fill_batch_template(task_results, template_file)


def excel_fill_batch_template(task_results: list[dict], template_file: excel_UploadFile, *, mapping=None, sheet_name=''):
    payload = {'mode': 'batch', 'records': task_results,
               'user_requirement': '\n'.join(dict.fromkeys(str(item.get('user_requirement') or '') for item in task_results))}
    return _save_filled_template(payload, template_file, mapping=mapping, sheet_name=sheet_name)

@excel_app.get('/favicon.ico')
async def excel_favicon():
    return excel_Response(status_code=204)

@excel_app.post('/test_file/retain_success')
async def excel_retain_success_test_files(db: excel_Session=excel_Depends(excel_get_db)):
    return excel_retain_success_history_files(db=db)

@excel_app.post('/test_file/cleanup_uploaded')
async def excel_cleanup_uploaded_test_files(db: excel_Session=excel_Depends(excel_get_db)):
    return excel_retain_success_history_files(db=db)

@excel_app.get('/download/{filename}')
async def excel_download_file(filename: str):
    return storage.download_history_file(filename)

@excel_app.get('/health')
async def excel_health_check():
    return {'status': 'healthy', 'module': 'excel'}
