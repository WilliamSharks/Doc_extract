# -*- coding: utf-8 -*-
"""PDF parsing functions and internal compatibility routes for the unified API.

源 PDF 通过 pdfplumber 提取文本和表格，模板支持 .xlsx 和 .pdf，导出为 .xlsx。"""
from backend.llm_gateway import resolve_backend_engine as _a23_resolve_backend_engine, task_error_message

# The legacy monolith intentionally shared a number of helpers by directly
# referring to ``excel_*`` globals. Import those prefixed names into this module
# so the extraction preserves that exact dependency without duplicating helpers.
from . import excel_backend as _excel_shared
for _shared_name in dir(_excel_shared):
    if _shared_name.startswith("excel_"):
        globals()[_shared_name] = getattr(_excel_shared, _shared_name)
del _shared_name

from fastapi import UploadFile as pdf_UploadFile, File as pdf_File, Form as pdf_Form, Depends as pdf_Depends, HTTPException as pdf_HTTPException, BackgroundTasks as pdf_BackgroundTasks
from backend.api_security import create_app
from backend import file_storage as storage
from backend.llm_gateway import build_openai_client, public_task_result, redact_model_text, task_result_json
from backend.model_endpoint import model_request_errors
from fastapi.responses import FileResponse as pdf_FileResponse, Response as pdf_Response
from sqlalchemy.orm import Session as pdf_Session
from sqlalchemy import text as pdf_text
from typing import List as pdf_List, Dict as pdf_Dict, Any as pdf_Any, Tuple as pdf_Tuple, Union as pdf_Union
import openpyxl as pdf_openpyxl
import os as pdf_os
import docx as pdf_docx
import uuid as pdf_uuid
import json as pdf_json
import pandas as pdf_pd
import re as pdf_re
import time as pdf_time
import logging as pdf_logging
import html as pdf_html
from backend.database import create_parse_tasks, update_task, get_db as pdf_get_db, ParseTask as pdf_ParseTask
from backend.llm_controller import analyze_document as pdf__primary_analyze_document
pdf_app = create_app(title='Smart Document Extraction - PDF API')
pdf_logger = pdf_logging.getLogger(__name__)
pdf_JsonType = pdf_Union[dict, list]
pdf_BASE_DIR = storage.history_dir()
pdf_HISTORY_FILE_DIR = str(pdf_BASE_DIR)
pdf__save_upload_file = storage.save_upload_at


def pdf_safe_filename(filename: str, default: str = 'upload.bin') -> str:
    return storage.safe_filename(filename)


def pdf_make_test_file_path(prefix: str, original_filename: str) -> str:
    return pdf_test_file_path(f'{storage.safe_filename(prefix)}_{pdf_safe_filename(original_filename)}')


def pdf_test_file_path(filename: str) -> str:
    return str(storage.history_path(filename))

def pdf__read_file_for_langchain(file_path: str) -> str:
    """Best-effort text extraction for fallback mode."""
    _, ext = pdf_os.path.splitext(str(file_path).lower())
    ext = ext.lower()
    try:
        if ext in {'.txt', '.md', '.json', '.csv', '.html', '.htm', '.py'}:
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                return f.read()
        if ext == '.docx':
            doc = pdf_docx.Document(file_path)
            parts = [p.text for p in doc.paragraphs if str(p.text).strip()]
            for table in doc.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        parts.append(' | '.join(cells))
            return '\n'.join(parts)
        if ext == '.xlsx':
            wb = pdf_openpyxl.load_workbook(file_path, data_only=True, read_only=True)
            try:
                chunks = []
                for sheet_name in wb.sheetnames[:3]:
                    ws = wb[sheet_name]
                    chunks.append(f'[Sheet] {sheet_name}')
                    for idx, row in enumerate(ws.iter_rows(values_only=True)):
                        if idx >= 80:
                            break
                        vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                        if vals:
                            chunks.append(' | '.join(vals))
                return '\n'.join(chunks)
            finally:
                wb.close()
        if ext == '.pdf':
            import pdfplumber
            MAX_PDF_CHARS = 100000
            chunks = ['【PDF解析说明】以下内容来自 pdfplumber 提取，[结构化表格]区域为精确行列数据，请以表格区域为准，忽略普通文本因排版错乱产生的重复数据。\n']
            total_chars = 0
            with pdfplumber.open(file_path) as pdf:
                total_pages = len(pdf.pages)
                chunks.append(f'【总页数：{total_pages}】\n')
                for page_idx, page in enumerate(pdf.pages, start=1):
                    if total_chars >= MAX_PDF_CHARS:
                        chunks.append(f'\n[... 内容已截断，共 {total_pages} 页，已读取 {page_idx - 1} 页 ...]')
                        break
                    page_chunks: pdf_List[str] = []
                    page_chunks.append(f'\n[--- 第 {page_idx} 页 / 共 {total_pages} 页 ---]')
                    text_content = ''
                    try:
                        text_content = page.extract_text(layout=True) or page.extract_text() or ''
                    except Exception:
                        try:
                            text_content = page.extract_text() or ''
                        except Exception:
                            pass
                    if text_content and text_content.strip():
                        page_chunks.append('【文本】')
                        page_chunks.append(text_content.strip())
                    try:
                        tables = page.extract_tables()
                        if tables:
                            page_chunks.append(f'\n--- [第 {page_idx} 页 结构化表格] ---')
                            for table in tables:
                                if not table:
                                    continue
                                for row in table:
                                    cells = [str(c).strip() if c is not None else '' for c in row]
                                    non_empty = [c for c in cells if c]
                                    if non_empty:
                                        page_chunks.append(' | '.join(cells))
                            page_chunks.append('---')
                    except Exception as e:
                        pdf_logger.warning(f'PDF page {page_idx} table extraction failed: {e}')
                    page_text = '\n'.join(page_chunks)
                    total_chars += len(page_text)
                    chunks.append(page_text)
            result = '\n'.join(chunks)
            if len(result) < 50:
                result += '\n\n[提示：该 PDF 文本提取内容极少，可能为扫描件/图片型 PDF，LLM 请根据已有信息尽力提取。]'
            return result
    except Exception as e:
        pdf_logger.exception('LangChain fallback: file extraction failed for %s', file_path)
        raise RuntimeError(f'Could not extract file contents: {e}') from e
    return f'[unsupported-file] {file_path}'

def pdf__llm_model_kwargs(engine_name: str) -> dict:
    from backend.llm_gateway import model_kwargs_from_engine
    return model_kwargs_from_engine(engine_name)

pdf__langchain_model_kwargs = pdf__llm_model_kwargs

def pdf__analyze_document_with_openai_sdk(file_path: str, engine_name: str, user_requirement: str) -> str:
    """直接用 openai SDK（兼容 DeepSeek/Kimi）替代 LangChain 链路，无需 langchain 依赖。"""
    document_text = pdf__read_file_for_langchain(file_path)
    client, model_kwargs = build_openai_client(engine_name)
    with client, model_request_errors():
        response = client.chat.completions.create(model=model_kwargs['model'], temperature=0, max_tokens=int(pdf_os.getenv('LLM_MAX_TOKENS', '4096')), messages=[{'role': 'system', 'content': '你是PDF文档结构化信息抽取助手。严格遵循用户要求，只输出最终的 JSON 结果，不要多余解释。'}, {'role': 'user', 'content': f'用户要求：\n{user_requirement}\n\n文件路径：{file_path}\n\n文档内容：\n{document_text[:120000]}'}])
    return redact_model_text(response.choices[0].message.content or '', model_kwargs)

def pdf__is_primary_unsupported_error(raw: str) -> bool:
    """判断主控制器返回的是"不支持该格式"错误而非真实结果。"""
    try:
        import json as _json
        parsed = _json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
        return any(isinstance(item, dict) and any(marker in str(item.get('error', '')).lower()
                                                for marker in ('不支持', 'unsupported file format')) for item in items)
    except Exception:
        return False

def pdf__ensure_utf8_stdout():
    """在 Windows GBK 终端下将 stdout/stderr 切换为 UTF-8，避免 emoji print 崩溃。"""
    import sys, io
    for attr in ('stdout', 'stderr'):
        stream = getattr(sys, attr, None)
        if stream is None:
            continue
        enc = getattr(stream, 'encoding', '') or ''
        if enc.lower().replace('-', '') in ('utf8', 'utf-8'):
            continue
        try:
            buf = getattr(stream, 'buffer', None)
            if buf is not None:
                setattr(sys, attr, io.TextIOWrapper(buf, encoding='utf-8', errors='replace', line_buffering=True))
        except Exception:
            pass

def pdf_analyze_document(file_path: str, engine: str='DeepSeek', user_requirement: str='') -> str:
    pdf__ensure_utf8_stdout()
    _, ext = pdf_os.path.splitext(str(file_path or '').lower())
    if ext == '.pdf':
        return pdf__analyze_document_with_openai_sdk(file_path=file_path, engine_name=engine, user_requirement=user_requirement)
    primary_err_msg = ''
    try:
        raw = pdf__primary_analyze_document(file_path, engine=engine, user_requirement=user_requirement)
        if not pdf__is_primary_unsupported_error(raw):
            return raw
        primary_err_msg = f'The primary parser does not support this file format: {raw[:200]}'
        pdf_logger.warning('Primary controller returned unsupported-format, switching to openai-sdk fallback. %s', primary_err_msg)
    except TimeoutError:
        raise
    except Exception as primary_err:
        primary_err_msg = str(primary_err)
        pdf_logger.exception('Primary analyze_document failed, switching to openai-sdk fallback')
    try:
        return pdf__analyze_document_with_openai_sdk(file_path=file_path, engine_name=engine, user_requirement=user_requirement)
    except Exception as fallback_err:
        raise RuntimeError(f'Primary parser failed: {primary_err_msg}. OpenAI SDK fallback failed: {fallback_err}') from fallback_err
pdf_CANCELLED_STATUS = 'cancelled'

pdf_is_task_cancelled = excel_is_task_cancelled  # shared identical helper

pdf_upsert_batch_result = excel_upsert_batch_result  # shared identical helper

pdf_get_batch_result = excel_get_batch_result  # shared identical helper

pdf_normalize_label = excel_normalize_label  # shared identical helper

def pdf__strip_code_fence(text: str) -> str:
    value = str(text or '').strip()
    value = pdf_re.sub('^```(?:json)?\\s*', '', value, flags=pdf_re.I).strip()
    value = pdf_re.sub('\\s*```$', '', value).strip()
    return value

def pdf__escape_control_chars_in_json_strings(text: str) -> str:
    """Escape literal control chars that sometimes appear inside LLM JSON strings.

    json.loads() accepts escaped "\\n" but rejects a raw line break inside a quoted
    JSON string. This state machine only touches characters while inside strings, so
    it will not mutate business punctuation or JSON syntax outside strings.
    """
    out: pdf_List[str] = []
    in_string = False
    escaped = False
    for ch in str(text or ''):
        if in_string:
            if escaped:
                out.append(ch)
                escaped = False
                continue
            if ch == '\\':
                out.append(ch)
                escaped = True
                continue
            if ch == '"':
                out.append(ch)
                in_string = False
                continue
            if ch == '\n':
                out.append('\\n')
                continue
            if ch == '\r':
                out.append('\\r')
                continue
            if ch == '\t':
                out.append('\\t')
                continue
            if ord(ch) < 32:
                out.append(f'\\u{ord(ch):04x}')
                continue
            out.append(ch)
        else:
            out.append(ch)
            if ch == '"':
                in_string = True
                escaped = False
    return ''.join(out)

def pdf__remove_trailing_commas(text: str) -> str:
    """Remove trailing commas before object/array closers outside JSON strings."""
    src = str(text or '')
    out: pdf_List[str] = []
    in_string = False
    escaped = False
    i = 0
    while i < len(src):
        ch = src[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == ',':
            j = i + 1
            while j < len(src) and src[j].isspace():
                j += 1
            if j < len(src) and src[j] in '}]':
                i += 1
                continue
        out.append(ch)
        i += 1
    return ''.join(out)

def pdf__close_probably_truncated_json(text: str) -> str:
    """Best-effort close for model outputs cut off mid JSON.

    This is only a fallback after strict parsing fails. It can salvage a partial array
    so the page can show usable rows instead of a hard failure.
    """
    src = str(text or '').strip()
    out: pdf_List[str] = []
    stack: pdf_List[str] = []
    in_string = False
    escaped = False
    for ch in src:
        out.append(ch)
        if in_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == '{':
            stack.append('}')
        elif ch == '[':
            stack.append(']')
        elif ch in '}]' and stack and (stack[-1] == ch):
            stack.pop()
    if in_string:
        if escaped:
            out.append(' ')
        out.append('"')
    repaired = ''.join(out)
    repaired = pdf__remove_trailing_commas(repaired)
    for closer in reversed(stack):
        repaired = pdf__remove_trailing_commas(repaired.rstrip()) + closer
    return repaired

def pdf__balanced_json_segments(text: str) -> pdf_List[str]:
    """Extract balanced JSON-looking object/array segments from arbitrary text."""
    src = str(text or '')
    segments: pdf_List[str] = []
    start = None
    stack: pdf_List[str] = []
    in_string = False
    escaped = False
    for idx, ch in enumerate(src):
        if start is None:
            if ch in '[{':
                start = idx
                stack = ['}' if ch == '{' else ']']
                in_string = False
                escaped = False
            continue
        if in_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in '[{':
            stack.append('}' if ch == '{' else ']')
        elif ch in '}]':
            if stack and ch == stack[-1]:
                stack.pop()
                if not stack and start is not None:
                    segments.append(src[start:idx + 1])
                    start = None
            elif not stack:
                start = None
    if start is not None:
        segments.append(src[start:])
    return segments

def pdf__json_decode_first(cleaned: str):
    decoder = pdf_json.JSONDecoder()
    value = str(cleaned or '').lstrip()
    data, _idx = decoder.raw_decode(value)
    if isinstance(data, (dict, list)):
        return data
    raise ValueError('Expected a JSON object or array.')

def pdf_parse_llm_json(raw_text: str) -> pdf_JsonType:
    """Parse JSON from LLM output robustly without mutating real field values.

    Handles common model-output problems:
    - Markdown code fences
    - explanatory text before/after JSON
    - multiple JSON blocks causing "Extra data"
    - raw newlines inside string values
    - partially truncated closing brackets/quotes
    """
    if raw_text is None:
        raise ValueError('The model returned no data.')
    pdf_text = str(raw_text).replace('\ufeff', '').replace('\u200b', '').strip()
    if not pdf_text:
        raise ValueError('The model returned an empty string.')
    candidates: pdf_List[str] = []

    def add_candidate(value: str):
        value = pdf__strip_code_fence(value)
        if value and value not in candidates:
            candidates.append(value)
    add_candidate(pdf_text)
    for fenced in pdf_re.findall('```(?:json)?\\s*(.*?)\\s*```', pdf_text, flags=pdf_re.S | pdf_re.I):
        add_candidate(fenced)
    for segment in pdf__balanced_json_segments(pdf_text):
        add_candidate(segment)
    for left, right in (('{', '}'), ('[', ']')):
        start_idx = pdf_text.find(left)
        end_idx = pdf_text.rfind(right)
        if start_idx != -1 and end_idx != -1 and (end_idx > start_idx):
            add_candidate(pdf_text[start_idx:end_idx + 1])
        elif start_idx != -1:
            add_candidate(pdf_text[start_idx:])
    errors: pdf_List[str] = []
    for candidate in candidates:
        base = pdf__remove_trailing_commas(pdf__escape_control_chars_in_json_strings(pdf__strip_code_fence(candidate)))
        variants = [base, pdf__close_probably_truncated_json(base)]
        for cleaned in variants:
            try:
                data = pdf__json_decode_first(cleaned)
                return data
            except Exception as exc:
                errors.append(str(exc))
                continue
    sample = pdf_text[:500].replace('\n', '\\n')
    raise ValueError('Could not parse JSON from the model response: ' + '; '.join(errors[:3]) + f'. Response excerpt: {sample}')

def pdf_build_enhanced_requirement(user_requirement: str) -> str:
    return user_requirement + '\n【重要强制要求】\n你必须优先输出结构化 JSON，不要输出解释文字、前言、备注、Markdown、代码块标记。\nJSON 必须可被 json.loads 直接解析：所有 key 和字符串值必须使用英文双引号；字符串内部不能出现未转义换行，换行必须写成 \n；不要输出多个 JSON 块；不要在 JSON 后追加任何文字。\n\n优先返回 JSON 数组，每条记录都是一条可用于填表的数据行。\n每条记录请尽量拆分为原子字段，而不是把多个维度拼成一个长字段名。\n例如优先拆成：地区、日期、指标、数值、来源、备注等独立字段。\n\n【无模板时的结构化要求】\n1. 如果原文中存在多个人名、地区、时间点、项目、机构、指标或多段并列信息，必须拆成多条记录输出，优先输出 JSON 数组。\n2. 同一批记录要尽量使用一致的字段名。\n3. 如果原文是"对象 + 多个属性"的重复结构，必须按对象逐条展开。\n4. 如果原文是"时间/地区 + 指标名 + 指标值"的重复结构，必须按每个组合逐条展开。\n5. 除非全文确实只有一个对象，否则不要只返回单个 JSON 对象。\n6. 即使无法完整识别全部字段，也要先保留最稳定的公共字段，尽量形成行结构。\n'

def pdf_llm_json_from_prompt(engine_name: str, prompt: str) -> pdf_JsonType:
    """Call the configured OpenAI-compatible model for pure JSON helper tasks.

    This is used for label classification / row-structure decisions where no real
    source file exists. The old implementation passed virtual filenames and then
    silently fell back to weak string matching.
    """
    client, model_kwargs = build_openai_client(engine_name)
    with client, model_request_errors():
        response = client.chat.completions.create(model=model_kwargs['model'], temperature=0, max_tokens=int(pdf_os.getenv('LLM_HELPER_MAX_TOKENS', '2048')), messages=[{'role': 'system', 'content': '你是结构化 JSON 助手。只输出合法 JSON，不要 Markdown 或解释。'}, {'role': 'user', 'content': prompt}])
    return pdf_parse_llm_json(redact_model_text(response.choices[0].message.content or '', model_kwargs))

def pdf_safe_llm_json_call(virtual_filename: str, engine_name: str, prompt: str) -> pdf_JsonType:
    """Backward-compatible JSON helper.

    If virtual_filename is a real file, use the full document-analysis path;
    otherwise run a prompt-only JSON helper call.
    """
    if virtual_filename and pdf_os.path.exists(str(virtual_filename)):
        raw = pdf_analyze_document(virtual_filename, engine=engine_name, user_requirement=prompt)
        return pdf_parse_llm_json(raw)
    return pdf_llm_json_from_prompt(engine_name, prompt)

def pdf_build_template_guided_requirement(user_requirement: str, template_headers: pdf_List[str], template_header_to_standard: pdf_Dict[str, str]=None) -> str:
    template_headers = [str(x).strip() for x in template_headers or [] if str(x).strip()]
    template_header_to_standard = template_header_to_standard or {}
    if not template_headers:
        return pdf_build_enhanced_requirement(user_requirement)
    example_one = {h: '示例值' if i == 0 else '' for i, h in enumerate(template_headers[:min(6, len(template_headers))])}
    example_two = {h: '另一条示例值' if i == 0 else '' for i, h in enumerate(template_headers[:min(6, len(template_headers))])}
    return f'\n{user_requirement}\n\n【核心任务】\n你必须先理解模板表头，再根据这些表头到目标 PDF 文件中提取信息。\n模板表头就是唯一的目标结构，不能脱离模板自由总结。\n\n【模板表头】\n{pdf_json.dumps(template_headers, ensure_ascii=False)}\n\n【模板表头语义归一映射】\n{pdf_json.dumps(template_header_to_standard, ensure_ascii=False)}\n\n【输出规则】\n1. 优先输出 JSON 数组。数组中的每个对象代表模板中的一行记录。\n0. JSON 必须可被 json.loads 直接解析：所有 key 和字符串值必须使用英文双引号；字符串内部不能出现未转义换行，换行必须写成 \n；不要输出多个 JSON 块；不要在 JSON 后追加任何文字。\n2. 每个对象的 key 必须尽量直接使用模板表头原名。\n3. 如果目标文件包含多个对象、多个地区、多个日期、多个项目、多个条目，必须拆成多行。\n4. 不允许把多个值塞进同一个字段形成长文本总结。\n5. 如果某个字段找不到，填空字符串。\n6. 只输出与模板表头对应的字段，不要输出大量无关字段。\n7. 只能返回 JSON，不要解释文字，不要 Markdown，不要代码块。\n8. 如果确实只能提取到单条记录，也优先返回只含 1 个对象的 JSON 数组。\n\n【输出示例】\n{pdf_json.dumps([example_one, example_two], ensure_ascii=False, indent=2)}\n'

def pdf_semantic_bucket(label: str) -> str:
    n = pdf_normalize_label(label)
    if not n:
        return ''
    if any((k in n for k in ['日期', '时间', 'date', 'time'])):
        return 'date'
    if any((k in n for k in ['名称', 'name', '项目', '类型', '类别'])):
        return 'name'
    if any((k in n for k in ['值', 'value', '金额', '数量', 'price', 'count', 'total'])):
        return 'value'
    return ''

pdf_is_conflicting_label_match = excel_is_conflicting_label_match  # shared identical helper

def pdf_classify_labels_by_ai(candidate_labels: pdf_List[str], target_labels: pdf_List[str], engine_name: str) -> pdf_Dict[str, str]:
    left = [str(x).strip() for x in candidate_labels if str(x).strip()]
    right = [str(x).strip() for x in target_labels if str(x).strip()]
    if not left or not right:
        return {}
    prompt = f'\n你是一个字段语义归类助手。\n\n待匹配标签列表：\n{pdf_json.dumps(left, ensure_ascii=False)}\n\n可选目标字段列表：\n{pdf_json.dumps(right, ensure_ascii=False)}\n\n请把每个待匹配标签映射到最合适的目标字段。\n要求：\n1. 只返回 JSON 对象\n2. 键是待匹配标签，值是目标字段列表中最合适的一个字段名\n3. 如果找不到合适匹配，返回空字符串\n4. 必须优先按语义判断同类词、近义词、业务等价表达，而不是仅按字面相似\n5. 目标字段必须从可选目标字段列表中选择，不能编造新字段\n\n返回格式示例：\n{{\n  "统计日期": "日期",\n  "报告时间": "日期",\n  "确诊人数": "数值",\n  "检测量": "数值"\n}}\n'
    try:
        parsed = pdf_safe_llm_json_call('generic_label_mapping.txt', engine_name, prompt)
        if isinstance(parsed, dict):
            out: pdf_Dict[str, str] = {}
            for k in left:
                v = str(parsed.get(k, '')).strip()
                out[k] = v if v in right else ''
            return out
    except Exception as exc:
        pdf_logger.warning('classify_labels_by_ai failed, falling back to string matching: %s', exc)
    normalized_targets = {pdf_normalize_label(x): x for x in right}
    out: pdf_Dict[str, str] = {}
    for item in left:
        n_item = pdf_normalize_label(item)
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

def pdf_smart_match_labels(candidate_labels: pdf_List[str], target_labels: pdf_List[str], engine_name: str) -> pdf_Dict[str, str]:
    left = [str(x).strip() for x in candidate_labels if str(x).strip()]
    right = [str(x).strip() for x in target_labels if str(x).strip()]
    if not left or not right:
        return {}
    result: pdf_Dict[str, str] = {}
    used_right = set()

    def _score_pair(src: str, tgt: str) -> int:
        ns = pdf_normalize_label(src)
        nt = pdf_normalize_label(tgt)
        if not ns or not nt:
            return -10 ** 9
        if pdf_is_conflicting_label_match(src, tgt):
            return -10 ** 6
        score = 0
        if ns == nt:
            score += 1000
        if ns in nt or nt in ns:
            score += 300 - abs(len(ns) - len(nt))
        overlap = len(set(pdf_re.findall('[A-Za-z0-9一-鿿]+', src)) & set(pdf_re.findall('[A-Za-z0-9一-鿿]+', tgt)))
        score += overlap * 30
        if pdf_semantic_bucket(src) and pdf_semantic_bucket(src) == pdf_semantic_bucket(tgt):
            score += 40
        return score
    for l in left:
        best = ''
        best_score = -10 ** 9
        for r in right:
            if r in used_right:
                continue
            score = _score_pair(l, r)
            if score > best_score:
                best_score = score
                best = r
        if best and best_score >= 300:
            result[l] = best
            used_right.add(best)
    remaining_left = [l for l in left if l not in result]
    remaining_right = [r for r in right if r not in used_right]
    if remaining_left and remaining_right:
        try:
            ai_map = pdf_classify_labels_by_ai(remaining_left, remaining_right, engine_name)
            for l in remaining_left:
                v = ai_map.get(l, '')
                if v in remaining_right and (not pdf_is_conflicting_label_match(l, v)):
                    result[l] = v
                    used_right.add(v)
        except Exception:
            pass
    return result

def pdf_classify_template_headers_by_ai(template_headers: pdf_List[str], engine_name: str) -> pdf_Tuple[pdf_List[str], pdf_Dict[str, str]]:
    headers = [h for h in template_headers if str(h).strip()]
    if not headers:
        return ([], {})
    prompt = f'\n你是一个表头语义归类助手。\n下面是用户模板的表头列表：\n{pdf_json.dumps(headers, ensure_ascii=False)}\n\n请完成两件事：\n1. 从这些模板表头中，提炼出它们各自对应的"标准字段"名称。\n2. 返回模板表头到标准字段的映射。\n\n标准字段命名要求：\n- 使用中文\n- 简洁\n- 能代表业务语义\n- 如果模板里本身就是合理中文列名，可以直接沿用\n\n只返回一个 JSON 对象，格式如下：\n{{\n  "standard_fields": ["地区", "日期", "指标", "数值"],\n  "template_header_to_standard": {{\n    "报告日期": "日期",\n    "检测量": "数值"\n  }}\n}}\n'
    try:
        parsed = pdf_safe_llm_json_call('template_headers.txt', engine_name, prompt)
        if isinstance(parsed, dict):
            std = parsed.get('standard_fields', [])
            mp = parsed.get('template_header_to_standard', {})
            if isinstance(std, list) and isinstance(mp, dict):
                std = [str(x).strip() for x in std if str(x).strip()]
                mp = {str(k).strip(): str(v).strip() for k, v in mp.items() if str(k).strip() and str(v).strip()}
                if std and mp:
                    return (std, mp)
    except Exception as exc:
        pdf_logger.warning('classify_template_headers_by_ai failed, using raw headers: %s', exc)
    return (headers[:], {h: h for h in headers})

def pdf_extract_pdf_rows(file_path: str, max_rows: int=None) -> dict:
    """用 pdfplumber 从 PDF 中提取结构化表格行（文本+表格，不含图片）。"""
    import pdfplumber
    all_rows: pdf_List[pdf_Dict[str, str]] = []
    columns_order: pdf_List[str] = []
    seen_cols: set = set()
    try:
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                try:
                    tables = page.extract_tables()
                    for table in tables or []:
                        if not table or len(table) < 2:
                            continue
                        header_row: pdf_List[str] = []
                        data_start = 0
                        for i, row in enumerate(table):
                            cells = [str(c).strip() if c else '' for c in row]
                            non_empty = [c for c in cells if c]
                            if len(non_empty) >= 2:
                                header_row = cells
                                data_start = i + 1
                                break
                        if not header_row:
                            continue
                        for h in header_row:
                            if h and h not in seen_cols:
                                columns_order.append(h)
                                seen_cols.add(h)
                        for row in table[data_start:]:
                            if max_rows is not None and len(all_rows) >= max_rows:
                                break
                            cells = [str(c).strip() if c else '' for c in row]
                            row_dict = {h: v for h, v in zip(header_row, cells) if h}
                            if any((v for v in row_dict.values())):
                                all_rows.append(row_dict)
                except Exception:
                    continue
    except Exception as e:
        return {'mode': 'rows', 'columns': [], 'rows': [], 'source_file_type': 'pdf', 'error': str(e)}
    return {'mode': 'rows', 'columns': columns_order, 'rows': all_rows, 'source_file_type': 'pdf'}

def pdf__trace_norm(value: pdf_Any) -> str:
    """Normalize text for fuzzy provenance matching."""
    pdf_text = '' if value is None else str(value)
    pdf_text = pdf_text.replace('\u3000', ' ').strip().lower()
    pdf_text = pdf_re.sub('\\s+', '', pdf_text)
    pdf_text = pdf_re.sub('[()（）\\[\\]【】{}<>《》\'\\"`·,，。:：;；/\\\\|_\\-]+', '', pdf_text)
    return pdf_text

def pdf__trace_short(value: pdf_Any, limit: int=500) -> str:
    pdf_text = '' if value is None else str(value).strip()
    pdf_text = pdf_re.sub('\\s+', ' ', pdf_text)
    return pdf_text[:limit]

def pdf__trace_row_text(cells: pdf_List[str]) -> str:
    return ' | '.join((str(c or '').strip() for c in cells if str(c or '').strip()))

def pdf_build_pdf_source_trace(file_path: str, filename: str) -> pdf_Dict[str, pdf_Any]:
    """Build a lightweight source index + HTML preview for front-end provenance.

    The front-end already knows how to locate `[data-source-cell]`,
    `[data-source-row]` and text blocks.  This function makes PDF sources look
    like the DOCX/XLSX source previews: pages are sections, tables have stable
    row/cell selectors, and free text is split into searchable blocks.
    """
    import pdfplumber
    max_text_blocks_per_page = int(pdf_os.getenv('PDF_TRACE_TEXT_BLOCKS_PER_PAGE', '300'))
    max_line_chars = int(pdf_os.getenv('PDF_TRACE_LINE_CHARS', '1800'))
    max_html_chars = int(pdf_os.getenv('PDF_TRACE_MAX_HTML_CHARS', '1200000'))
    pages: pdf_List[pdf_Dict[str, pdf_Any]] = []
    html_parts: pdf_List[str] = []
    html_chars = 0
    truncated = False
    with pdfplumber.open(file_path) as pdf:
        total_pages = len(pdf.pages)
        for page_idx, page in enumerate(pdf.pages, start=1):
            page_obj: pdf_Dict[str, pdf_Any] = {'page': page_idx, 'text_blocks': [], 'tables': []}
            section_parts = [f'<section class="trace-source-sheet trace-source-pdf-page" data-source-page="{page_idx}">', f'<h3>Page {page_idx} of {total_pages}</h3>']
            try:
                raw_text = page.extract_text(layout=True) or page.extract_text() or ''
            except Exception as exc:
                raw_text = ''
                pdf_logger.debug('PDF trace text extraction failed on page %s: %s', page_idx, exc)
            lines = []
            for line in str(raw_text or '').splitlines():
                line = line.strip()
                if line:
                    lines.append(line[:max_line_chars])
                if len(lines) >= max_text_blocks_per_page:
                    break
            if lines:
                section_parts.append('<div class="trace-source-text-blocks">')
                for block_idx, line in enumerate(lines, start=1):
                    selector = f'pdf:p{page_idx}:b{block_idx}'
                    norm = pdf__trace_norm(line)
                    page_obj['text_blocks'].append({'page': page_idx, 'block_index': block_idx, 'selector': selector, 'text': line, 'norm': norm})
                    section_parts.append(f'<p data-source-block="{pdf_html.escape(selector, quote=True)}" data-source-page="{page_idx}" data-source-norm="{pdf_html.escape(norm, quote=True)}">{pdf_html.escape(line)}</p>')
                if len(str(raw_text or '').splitlines()) > len(lines):
                    section_parts.append('<p class="trace-source-truncated">The page preview is truncated. Table locations are still shown.</p>')
                section_parts.append('</div>')
            try:
                tables = page.extract_tables() or []
            except Exception as exc:
                tables = []
                pdf_logger.debug('PDF trace table extraction failed on page %s: %s', page_idx, exc)
            for table_idx, table in enumerate(tables, start=1):
                if not table:
                    continue
                table_obj = {'table_index': table_idx, 'rows': []}
                section_parts.append(f'<div class="trace-source-table-wrap" data-source-table="pdf:p{page_idx}:t{table_idx}"><h3>Page {page_idx} · Table {table_idx}</h3><table class="trace-source-table trace-source-pdf-table"><tbody>')
                for row_idx, row in enumerate(table, start=1):
                    cells = [str(c).strip() if c is not None else '' for c in row or []]
                    if not any(cells):
                        continue
                    row_selector = f'pdf:p{page_idx}:t{table_idx}:r{row_idx}'
                    row_text = pdf__trace_row_text(cells)
                    row_norm = pdf__trace_norm(row_text)
                    cell_objs = []
                    section_parts.append(f'<tr data-source-row="{pdf_html.escape(row_selector, quote=True)}" data-source-page="{page_idx}" data-source-row-norm="{pdf_html.escape(row_norm, quote=True)}">')
                    for col_idx, cell_text in enumerate(cells, start=1):
                        cell_selector = f'{row_selector}:c{col_idx}'
                        cell_norm = pdf__trace_norm(cell_text)
                        cell_objs.append({'page': page_idx, 'table_index': table_idx, 'row_index': row_idx, 'col_index': col_idx, 'selector': cell_selector, 'row_selector': row_selector, 'text': cell_text, 'norm': cell_norm, 'row_text': row_text, 'row_norm': row_norm})
                        tag = 'th' if row_idx == 1 else 'td'
                        section_parts.append(f'<{tag} data-source-cell="{pdf_html.escape(cell_selector, quote=True)}" data-source-row="{pdf_html.escape(row_selector, quote=True)}" data-source-page="{page_idx}" data-source-col="{col_idx}" data-source-norm="{pdf_html.escape(cell_norm, quote=True)}">{pdf_html.escape(cell_text)}</{tag}>')
                    section_parts.append('</tr>')
                    table_obj['rows'].append({'page': page_idx, 'table_index': table_idx, 'row_index': row_idx, 'selector': row_selector, 'cells': cells, 'row_text': row_text, 'row_norm': row_norm, 'cell_meta': cell_objs})
                section_parts.append('</tbody></table></div>')
                if table_obj['rows']:
                    page_obj['tables'].append(table_obj)
            section_parts.append('</section>')
            section_html = '\n'.join(section_parts)
            if html_chars + len(section_html) <= max_html_chars:
                html_parts.append(section_html)
                html_chars += len(section_html)
            else:
                truncated = True
            pages.append(page_obj)
    if truncated:
        html_parts.append('<div class="trace-source-truncated">The PDF preview is truncated. Page numbers and excerpts are preserved in the results.</div>')
    source_html = f'''<div class="trace-source-document trace-source-pdf-document" data-source-file="{pdf_html.escape(filename, quote=True)}"><div class="trace-source-title">{pdf_html.escape(filename)} (PDF source)</div>{''.join(html_parts) or '<div class="trace-empty">No text is available to preview in this PDF.</div>'}</div>'''
    return {'source_trace': {'file_type': 'pdf', 'source_file': filename, 'page_count': len(pages), 'pages': pages, 'html_truncated': truncated}, 'source_document': {'file_type': 'pdf', 'file_name': filename, 'html': source_html, 'html_truncated': truncated}}

def pdf__pdf_trace_flatten_cells(source_trace: pdf_Dict[str, pdf_Any]) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    out: pdf_List[pdf_Dict[str, pdf_Any]] = []
    for page in source_trace.get('pages', []) or []:
        for table in page.get('tables', []) or []:
            for row in table.get('rows', []) or []:
                for cell in row.get('cell_meta', []) or []:
                    if str(cell.get('text', '')).strip():
                        out.append(cell)
    return out

def pdf__pdf_trace_flatten_rows(source_trace: pdf_Dict[str, pdf_Any]) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    out: pdf_List[pdf_Dict[str, pdf_Any]] = []
    for page in source_trace.get('pages', []) or []:
        for table in page.get('tables', []) or []:
            for row in table.get('rows', []) or []:
                if str(row.get('row_text', '')).strip():
                    out.append(row)
    return out

def pdf__pdf_trace_flatten_blocks(source_trace: pdf_Dict[str, pdf_Any]) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    out: pdf_List[pdf_Dict[str, pdf_Any]] = []
    for page in source_trace.get('pages', []) or []:
        out.extend(page.get('text_blocks', []) or [])
    return out

def pdf__pdf_trace_values_for_row(row: pdf_Dict[str, pdf_Any]) -> pdf_List[str]:
    skip_keys = {'source_file', 'source_columns', 'source_selector', 'source_row_selector', '来源页码', '页码', 'source_page', 'page', 'quote', 'search_text'}
    values = []
    for key, value in (row or {}).items():
        if str(key) in skip_keys:
            continue
        pdf_text = str(value or '').strip()
        if pdf_text and pdf_text.lower() not in {'none', 'nan', 'null'}:
            values.append(pdf_text)
    return values

def pdf__score_pdf_trace_row(candidate_row: pdf_Dict[str, pdf_Any], result_values: pdf_List[str]) -> int:
    row_norm = str(candidate_row.get('row_norm', ''))
    if not row_norm:
        row_norm = pdf__trace_norm(candidate_row.get('row_text', ''))
    score = 0
    for value in result_values:
        norm = pdf__trace_norm(value)
        if not norm:
            continue
        if norm == row_norm:
            score += 120
        elif norm in row_norm:
            score += 30 + min(len(norm), 40)
        else:
            for cell in candidate_row.get('cell_meta', []) or []:
                cell_norm = str(cell.get('norm', ''))
                if cell_norm and (norm == cell_norm or norm in cell_norm or cell_norm in norm):
                    score += 12 + min(len(norm), 20)
                    break
    return score

def pdf__find_best_pdf_trace_row(row: pdf_Dict[str, pdf_Any], source_trace: pdf_Dict[str, pdf_Any]) -> pdf_Dict[str, pdf_Any] | None:
    values = pdf__pdf_trace_values_for_row(row)
    if not values:
        return None
    best = None
    best_score = 0
    for candidate in pdf__pdf_trace_flatten_rows(source_trace):
        score = pdf__score_pdf_trace_row(candidate, values)
        if score > best_score:
            best_score = score
            best = candidate
    min_score = int(pdf_os.getenv('PDF_TRACE_ROW_MIN_SCORE', '35'))
    return best if best and best_score >= min_score else None

def pdf__find_best_pdf_trace_cell(value: pdf_Any, source_trace: pdf_Dict[str, pdf_Any], preferred_row: pdf_Dict[str, pdf_Any] | None=None) -> pdf_Dict[str, pdf_Any] | None:
    norm = pdf__trace_norm(value)
    if not norm:
        return None
    candidates = []
    if preferred_row:
        candidates.extend(preferred_row.get('cell_meta', []) or [])
    candidates.extend(pdf__pdf_trace_flatten_cells(source_trace))
    best = None
    best_score = 0
    seen = set()
    for cell in candidates:
        selector = cell.get('selector')
        if selector in seen:
            continue
        seen.add(selector)
        cell_norm = str(cell.get('norm', ''))
        row_norm = str(cell.get('row_norm', ''))
        score = 0
        if cell_norm == norm:
            score = 140
        elif norm in cell_norm:
            score = 95 + min(len(norm), 30)
        elif cell_norm and cell_norm in norm and (len(cell_norm) >= 2):
            score = 65 + min(len(cell_norm), 20)
        elif row_norm and norm in row_norm:
            score = 30 + min(len(norm), 20)
        if preferred_row and cell.get('row_selector') == preferred_row.get('selector'):
            score += 30
        if score > best_score:
            best_score = score
            best = cell
    return best if best_score >= int(pdf_os.getenv('PDF_TRACE_CELL_MIN_SCORE', '45')) else None

def pdf__find_best_pdf_trace_text_block(value: pdf_Any, source_trace: pdf_Dict[str, pdf_Any], row_values: pdf_List[str]=None) -> pdf_Dict[str, pdf_Any] | None:
    norm = pdf__trace_norm(value)
    if not norm:
        return None
    context_norms = [pdf__trace_norm(v) for v in row_values or [] if pdf__trace_norm(v)]
    best = None
    best_score = 0
    for block in pdf__pdf_trace_flatten_blocks(source_trace):
        block_norm = str(block.get('norm', ''))
        if not block_norm:
            continue
        score = 0
        if norm == block_norm:
            score = 120
        elif norm in block_norm:
            score = 80 + min(len(norm), 30)
        if score:
            score += sum((8 for ctx in context_norms if ctx and ctx in block_norm))
        if score > best_score:
            best_score = score
            best = block
    return best if best_score >= int(pdf_os.getenv('PDF_TRACE_BLOCK_MIN_SCORE', '70')) else None

def pdf__pdf_trace_item_from_match(*, item_id: str, result_row_index: int | None, field: str, value: pdf_Any, filename: str, match: pdf_Dict[str, pdf_Any] | None, fallback_quote: str='', row_context: str='') -> pdf_Dict[str, pdf_Any]:
    value_text = '' if value is None else str(value).strip()
    trace_item: pdf_Dict[str, pdf_Any] = {'id': item_id, 'field': str(field), 'value': value_text, 'display_value': value_text, 'source_file': filename, 'quote': fallback_quote or value_text, 'search_text': value_text or fallback_quote, 'row_context': row_context}
    if result_row_index is not None:
        trace_item['row_index'] = result_row_index
    if not match:
        return trace_item
    if match.get('selector') and match.get('row_selector'):
        trace_item.update({'page': match.get('page'), 'source_page': match.get('page'), 'source_selector': match.get('selector', ''), 'source_row_selector': match.get('row_selector', ''), 'source_table_index': match.get('table_index'), 'source_row_index': match.get('row_index'), 'source_col_index': match.get('col_index'), 'quote': match.get('row_text') or fallback_quote or value_text, 'search_text': value_text or match.get('text') or match.get('row_text') or fallback_quote})
        return trace_item
    if match.get('selector'):
        trace_item.update({'page': match.get('page'), 'source_page': match.get('page'), 'source_block': match.get('selector', ''), 'quote': match.get('text') or fallback_quote or value_text, 'search_text': value_text or match.get('text') or fallback_quote})
    return trace_item

def pdf_build_pdf_trace_items_for_result(result: pdf_Dict[str, pdf_Any], source_trace: pdf_Dict[str, pdf_Any], filename: str) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    items: pdf_List[pdf_Dict[str, pdf_Any]] = []
    if not isinstance(result, dict):
        return items
    if result.get('mode') == 'rows':
        rows = result.get('rows', []) or []
        columns = [str(c).strip() for c in result.get('columns') or pdf_union_row_columns(rows) if str(c).strip()]
        for row_idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            row_values = pdf__pdf_trace_values_for_row(row)
            row_context = ' | '.join(row_values[:20])
            best_row = pdf__find_best_pdf_trace_row(row, source_trace)
            for field in columns:
                value = row.get(field, '')
                if not str(value or '').strip():
                    continue
                match = pdf__find_best_pdf_trace_cell(value, source_trace, preferred_row=best_row)
                if not match:
                    match = pdf__find_best_pdf_trace_text_block(value, source_trace, row_values=row_values)
                items.append(pdf__pdf_trace_item_from_match(item_id=f'pdf-r{row_idx}-f{len(items)}', result_row_index=row_idx, field=field, value=value, filename=filename, match=match, fallback_quote=row_context, row_context=row_context))
        return items
    fields = result.get('fields', {}) if isinstance(result.get('fields', {}), dict) else {}
    for idx, (field, info) in enumerate(fields.items()):
        if isinstance(info, dict):
            value = info.get('value', '')
            fallback_quote = info.get('quote', '')
        else:
            value = info
            fallback_quote = ''
        if not str(value or '').strip() and (not str(fallback_quote or '').strip()):
            continue
        match = pdf__find_best_pdf_trace_cell(value, source_trace) or pdf__find_best_pdf_trace_text_block(value or fallback_quote, source_trace)
        item = pdf__pdf_trace_item_from_match(item_id=f'pdf-field-{idx}', result_row_index=None, field=str(field), value=value, filename=filename, match=match, fallback_quote=fallback_quote, row_context=fallback_quote)
        items.append(item)
        if isinstance(info, dict):
            info.setdefault('source_file', filename)
            info.setdefault('quote', item.get('quote', ''))
            info.setdefault('search_text', item.get('search_text', ''))
            if item.get('source_selector'):
                info.setdefault('source_selector', item.get('source_selector'))
            if item.get('source_row_selector'):
                info.setdefault('source_row_selector', item.get('source_row_selector'))
    return items

def pdf_attach_pdf_trace_to_result(result: pdf_Dict[str, pdf_Any], file_path: str, filename: str) -> pdf_Dict[str, pdf_Any]:
    """Attach source_document/source_trace/trace_items for PDF provenance."""
    if not isinstance(result, dict) or not pdf__truthy_env('PDF_TRACE_ENABLED', '1'):
        return result
    try:
        bundle = pdf_build_pdf_source_trace(file_path, filename)
        source_trace = bundle.get('source_trace', {})
        result['source_trace'] = source_trace
        result['source_document'] = bundle.get('source_document', {})
        result['trace_items'] = pdf_build_pdf_trace_items_for_result(result, source_trace, filename)
        result['pdf_trace_diagnostics'] = {'version': 'v6-text-table-provenance', 'enabled': True, 'page_count': source_trace.get('page_count', 0), 'trace_item_count': len(result.get('trace_items', []) or []), 'html_truncated': bool(source_trace.get('html_truncated'))}
    except Exception as exc:
        pdf_logger.exception('PDF trace build failed: %s', exc)
        result.setdefault('pdf_trace_diagnostics', {'enabled': True, 'error': str(exc)[:800]})
    return result

def pdf_extract_template_headers_from_pdf(template_path: str) -> pdf_Dict[str, pdf_Any]:
    """从 PDF 模板第一页的表格中提取表头行。"""
    import pdfplumber
    try:
        with pdfplumber.open(template_path) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                for table in tables or []:
                    if not table:
                        continue
                    for row in table:
                        cells = [str(c).strip() if c else '' for c in row]
                        non_empty = [c for c in cells if c]
                        if len(non_empty) >= 2:
                            return {'row_index': 1, 'headers': non_empty}
    except Exception:
        pass
    return {'row_index': 0, 'headers': []}

pdf_extract_template_headers_from_workbook = excel_extract_template_headers_from_workbook  # shared identical helper

pdf_collect_placeholders_from_workbook = excel_collect_placeholders_from_workbook  # shared identical helper

def pdf_replace_placeholders_in_workbook(wb, flat_data: dict, engine_name: str, target_sheet_name: str='') -> pdf_Dict[str, pdf_Any]:
    replaced = 0
    pattern = pdf_re.compile('\\{([^{}]+)\\}')
    sheet_names = [target_sheet_name] if target_sheet_name and target_sheet_name in wb.sheetnames else wb.sheetnames[:1]
    placeholder_names: pdf_List[str] = []
    cell_hits: pdf_List[pdf_Tuple[pdf_Any, str]] = []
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
    ai_map = pdf_classify_labels_by_ai(placeholder_names, field_keys, engine_name)
    for cell, original in cell_hits:

        def repl(match, _ai_map=ai_map, _flat_data=flat_data):
            raw_name = str(match.group(1)).strip()
            real_key = _ai_map.get(raw_name, '')
            if real_key:
                return str(_flat_data.get(real_key, ''))
            return match.group(0)
        new_text = pattern.sub(repl, original)
        if new_text != original:
            cell.value = new_text
            replaced += 1
    return {'placeholder_hits': replaced, 'placeholder_names': placeholder_names, 'placeholder_map': ai_map, 'target_sheet_name': sheet_names[0] if sheet_names else ''}

def pdf_fill_rows_into_template_by_ai_mapping(ws, rows_data: pdf_List[pdf_Dict[str, pdf_Any]], template_headers: pdf_List[str], template_header_row_index: int, engine_name: str) -> pdf_Dict[str, pdf_Any]:
    if not rows_data or not template_headers or (not template_header_row_index):
        return {'header_hits': 0, 'row_matches': [], 'template_header_map': {}}
    header_to_col: pdf_Dict[str, int] = {}
    for col_idx in range(1, ws.max_column + 1):
        val = ws.cell(row=template_header_row_index, column=col_idx).value
        pdf_text = str(val).strip() if val is not None else ''
        if pdf_text:
            header_to_col[pdf_text] = col_idx
    row_columns = pdf_union_row_columns(rows_data)
    global_match_map = pdf_smart_match_labels(template_headers, row_columns, engine_name)
    write_count = 0
    row_matches = []
    aggregate_map: pdf_Dict[str, str] = {}
    for offset, row_data in enumerate(rows_data, start=1):
        target_row = template_header_row_index + offset
        row_hit = 0
        row_map: pdf_Dict[str, str] = {}
        for template_header in template_headers:
            if template_header not in header_to_col:
                continue
            matched_candidate = ''
            if template_header in row_data:
                matched_candidate = template_header
            else:
                for rk in row_data.keys():
                    if pdf_normalize_label(rk) == pdf_normalize_label(template_header):
                        matched_candidate = rk
                        break
                if not matched_candidate:
                    mapped = global_match_map.get(template_header, '')
                    if mapped and mapped in row_data:
                        matched_candidate = mapped
            if not matched_candidate:
                continue
            value = row_data.get(matched_candidate, '')
            if str(value).strip() == '':
                continue
            ws.cell(row=target_row, column=header_to_col[template_header]).value = value
            row_hit += 1
            row_map[template_header] = matched_candidate
            aggregate_map[template_header] = matched_candidate
        write_count += row_hit
        row_matches.append({'target_row': target_row, 'mapping': row_map, 'hits': row_hit})
    return {'header_hits': write_count, 'row_matches': row_matches, 'template_header_map': aggregate_map}

def pdf_fill_fields_by_header_row(ws, flat_data: pdf_Dict[str, pdf_Any], engine_name: str) -> pdf_Dict[str, pdf_Any]:
    field_keys = [str(k).strip() for k in flat_data.keys() if str(k).strip() and str(flat_data.get(k, '')).strip() not in ['', 'None']]
    if not field_keys:
        return {'header_hits': 0, 'header_row_index': None, 'header_mapping': {}}
    best_row_idx = None
    best_mapping: pdf_Dict[str, str] = {}
    best_score = 0
    for row_idx in range(1, min(ws.max_row, 30) + 1):
        headers = []
        for col_idx in range(1, ws.max_column + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            pdf_text = str(val).strip() if val is not None else ''
            if pdf_text:
                headers.append(pdf_text)
        if len(headers) < 2:
            continue
        ai_map = pdf_classify_labels_by_ai(headers, field_keys, engine_name)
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

def pdf_autofill_excel_flex(template_path: str, output_path: str, payload: dict, engine_name: str) -> dict:
    wb = pdf_openpyxl.load_workbook(template_path)
    try:
        diagnostics: pdf_Dict[str, pdf_Any] = {'mode': payload.get('mode'), 'placeholder_hits': 0, 'header_hits': 0, 'template_headers': [], 'template_header_row_index': None, 'placeholder_names': [], 'placeholder_map': {}, 'header_mapping': {}, 'row_matches': [], 'preprocess': {}}
        target_sheet_name = wb.sheetnames[0] if wb.sheetnames else ''
        diagnostics['target_sheet_name'] = target_sheet_name
        if payload.get('mode') == 'rows':
            template_info = pdf_extract_template_headers_from_workbook(template_path)
            template_headers = template_info.get('headers', [])
            diagnostics['template_headers'] = template_headers
            diagnostics['template_header_row_index'] = template_info.get('row_index')
            payload_columns = [str(x).strip() for x in payload.get('columns', []) if str(x).strip()]
            payload_rows = payload.get('rows', [])
            if payload_columns and template_headers and ([pdf_normalize_label(x) for x in payload_columns] == [pdf_normalize_label(x) for x in template_headers]):
                prepared_rows = [{h: str((row or {}).get(h, '')).strip() for h in template_headers} for row in payload_rows if isinstance(row, dict)]
                diagnostics['preprocess'] = {'preprocess_applied': False, 'reason': 'payload already aligned to template headers'}
            else:
                prepared_rows, preprocess_info = pdf_prepare_rows_for_template(rows_data=payload_rows, template_headers=template_headers, engine_name=engine_name)
                diagnostics['preprocess'] = preprocess_info
            if target_sheet_name:
                ws = wb[target_sheet_name]
                fill_result = pdf_fill_rows_into_template_by_ai_mapping(ws=ws, rows_data=prepared_rows, template_headers=template_headers, template_header_row_index=template_info.get('row_index'), engine_name=engine_name)
                diagnostics['header_hits'] += fill_result.get('header_hits', 0)
                diagnostics['row_matches'].extend(fill_result.get('row_matches', []))
                diagnostics['header_mapping'].update(fill_result.get('template_header_map', {}))
        else:
            flat_data = payload.get('flat_data', {})
            placeholder_result = pdf_replace_placeholders_in_workbook(wb, flat_data, engine_name, target_sheet_name=target_sheet_name)
            diagnostics['placeholder_hits'] = placeholder_result.get('placeholder_hits', 0)
            diagnostics['placeholder_names'] = placeholder_result.get('placeholder_names', [])
            diagnostics['placeholder_map'] = placeholder_result.get('placeholder_map', {})
            if diagnostics['placeholder_hits'] == 0 and target_sheet_name:
                ws = wb[target_sheet_name]
                fill_result = pdf_fill_fields_by_header_row(ws, flat_data, engine_name)
                diagnostics['header_hits'] += fill_result.get('header_hits', 0)
                diagnostics['template_header_row_index'] = fill_result.get('header_row_index')
                diagnostics['header_mapping'].update(fill_result.get('header_mapping', {}))
        wb.save(output_path)
        return diagnostics
    finally:
        wb.close()

pdf_detect_structured_rows = excel_detect_structured_rows  # shared identical helper

pdf_detect_field_mode = excel_detect_field_mode  # shared identical helper

pdf_parse_possible_list_value = excel_parse_possible_list_value  # shared identical helper

def pdf_convert_fields_payload_to_general_rows(fields_payload: pdf_Dict[str, pdf_Dict[str, str]], filename: str) -> pdf_Dict[str, pdf_Any]:
    list_candidates: pdf_Dict[str, pdf_List[str]] = {}
    scalar_fields: pdf_Dict[str, str] = {}
    for field_name, field_obj in (fields_payload or {}).items():
        raw_value = field_obj.get('value', '') if isinstance(field_obj, dict) else field_obj
        parsed_list = pdf_parse_possible_list_value(raw_value)
        if parsed_list:
            list_candidates[str(field_name).strip()] = parsed_list
        else:
            scalar_fields[str(field_name).strip()] = str(raw_value).strip()
    valid_lengths = sorted({len(v) for v in list_candidates.values() if len(v) > 0})
    if valid_lengths:
        freq: pdf_Dict[int, int] = {}
        for vals in list_candidates.values():
            freq[len(vals)] = freq.get(len(vals), 0) + 1
        target_len = sorted(freq.items(), key=lambda x: (x[1], x[0]), reverse=True)[0][0]
        row_headers: pdf_List[str] = []
        for key in list_candidates.keys():
            if len(list_candidates.get(key, [])) == target_len and key not in row_headers:
                row_headers.append(key)
        for key in scalar_fields.keys():
            if key and key not in row_headers:
                row_headers.append(key)
        rows: pdf_List[pdf_Dict[str, str]] = []
        for idx in range(target_len):
            row: pdf_Dict[str, str] = {}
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

def pdf_convert_fields_payload_to_template_rows(fields_payload: pdf_Dict[str, pdf_Dict[str, str]], template_headers: pdf_List[str], filename: str) -> pdf_Dict[str, pdf_Any]:
    list_candidates: pdf_Dict[str, pdf_List[str]] = {}
    scalar_fields: pdf_Dict[str, str] = {}
    for header in template_headers:
        field_obj = fields_payload.get(header, {}) or {}
        raw_value = field_obj.get('value', '') if isinstance(field_obj, dict) else ''
        parsed_list = pdf_parse_possible_list_value(raw_value)
        if parsed_list:
            list_candidates[header] = parsed_list
        else:
            scalar_fields[header] = str(raw_value).strip()
    valid_lengths = sorted({len(v) for v in list_candidates.values() if len(v) > 0})
    if not valid_lengths:
        return {'mode': 'fields', 'fields': fields_payload, 'source_file': filename}
    freq: pdf_Dict[int, int] = {}
    for vals in list_candidates.values():
        freq[len(vals)] = freq.get(len(vals), 0) + 1
    target_len = sorted(freq.items(), key=lambda x: (x[1], x[0]), reverse=True)[0][0]
    aligned_headers = [h for h, v in list_candidates.items() if len(v) == target_len]
    if not aligned_headers:
        return {'mode': 'fields', 'fields': fields_payload, 'source_file': filename}
    rows: pdf_List[pdf_Dict[str, str]] = []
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
        if any((str(row.get(h, '')).strip() for h in aligned_headers)) or non_empty_hits > 0:
            rows.append(row)
    if rows:
        return {'mode': 'rows', 'columns': template_headers, 'rows': rows, 'source_file': filename, 'expanded_from_fields': True}
    return {'mode': 'fields', 'fields': fields_payload, 'source_file': filename}

pdf_coerce_rows_to_template = excel_coerce_rows_to_template  # shared identical helper

def pdf_coerce_parsed_template_result_to_rows(parsed_data: pdf_JsonType, template_headers: pdf_List[str], filename: str, engine_name: str='DeepSeek') -> pdf_Dict[str, pdf_Any]:
    if isinstance(parsed_data, list):
        rows = pdf_coerce_rows_to_template(parsed_data, template_headers)
        return {'mode': 'rows', 'columns': template_headers, 'rows': rows, 'source_file': filename}
    if isinstance(parsed_data, dict):
        for key in ['data', 'rows', 'items', 'records']:
            candidate = parsed_data.get(key)
            if isinstance(candidate, list):
                rows = pdf_coerce_rows_to_template(candidate, template_headers)
                if rows:
                    return {'mode': 'rows', 'columns': template_headers, 'rows': rows, 'source_file': filename}
        candidate_keys = [str(k).strip() for k in parsed_data.keys() if str(k).strip()]
        normalized_key_map = {pdf_normalize_label(k): k for k in candidate_keys}
        template_to_candidate = pdf_smart_match_labels(template_headers, candidate_keys, engine_name)
        fields: pdf_Dict[str, pdf_Dict[str, str]] = {}
        for header in template_headers:
            obj = parsed_data.get(header)
            if obj is None:
                matched_key = normalized_key_map.get(pdf_normalize_label(header), '')
                if not matched_key:
                    matched_key = template_to_candidate.get(header, '')
                if matched_key:
                    obj = parsed_data.get(matched_key)
            if isinstance(obj, dict):
                value_text = str(obj.get('value', '')).strip()
                quote_text = str(obj.get('quote', '')).strip()
            else:
                value_text = str(obj).strip() if obj is not None else ''
                quote_text = ''
            fields[header] = {'value': value_text, 'quote': quote_text, 'source_file': filename}
        converted = pdf_convert_fields_payload_to_template_rows(fields, template_headers, filename)
        if converted.get('mode') == 'rows' and converted.get('rows'):
            converted['header_mapping'] = template_to_candidate
            return converted
        single_row = {header: fields.get(header, {}).get('value', '') for header in template_headers}
        if any((str(v).strip() for v in single_row.values())):
            return {'mode': 'rows', 'columns': template_headers, 'rows': [single_row], 'source_file': filename, 'expanded_from_fields': True, 'header_mapping': template_to_candidate}
        return {'mode': 'fields', 'fields': fields, 'source_file': filename, 'expanded_from_fields': True, 'header_mapping': template_to_candidate}
    return {'mode': 'rows', 'columns': template_headers, 'rows': [], 'source_file': filename}

pdf_has_derived_or_ratio_semantics = excel_has_derived_or_ratio_semantics  # shared identical helper

pdf_is_mapping_conflicted = excel_is_mapping_conflicted  # shared identical helper

def pdf_ai_map_labels_to_template(candidate_labels: pdf_List[str], template_fields: pdf_List[str], engine_name: str) -> pdf_Dict[str, str]:
    left = [str(x).strip() for x in candidate_labels if str(x).strip()]
    right = [str(x).strip() for x in template_fields if str(x).strip()]
    if not left or not right:
        return {}
    result: pdf_Dict[str, str] = {}
    used_right = set()
    right_norm_map = {pdf_normalize_label(r): r for r in right}
    for l in left:
        nl = pdf_normalize_label(l)
        exact = right_norm_map.get(nl, '')
        if exact and (not pdf_is_mapping_conflicted(l, exact)):
            result[l] = exact
            used_right.add(exact)
    for l in left:
        if l in result:
            continue
        nl = pdf_normalize_label(l)
        matched = ''
        for r in right:
            if r in used_right:
                continue
            nr = pdf_normalize_label(r)
            if not nr:
                continue
            if (nl in nr or nr in nl) and (not pdf_is_mapping_conflicted(l, r)):
                matched = r
                break
        if matched:
            result[l] = matched
            used_right.add(matched)
    remaining_left = [l for l in left if l not in result]
    remaining_right = [r for r in right if r not in used_right]
    if remaining_left and remaining_right:
        ai_map = pdf_classify_labels_by_ai(remaining_left, remaining_right, engine_name)
        for l in remaining_left:
            v = str(ai_map.get(l, '')).strip()
            if v in remaining_right and (not pdf_is_mapping_conflicted(l, v)):
                result[l] = v
                used_right.add(v)
    for l in left:
        result.setdefault(l, '')
    return result

def pdf_ai_detect_row_structure(columns: pdf_List[str], sample_rows: pdf_List[pdf_Dict[str, pdf_Any]], engine_name: str) -> pdf_Dict[str, pdf_Any]:
    cols = [str(c).strip() for c in columns if str(c).strip()]
    samples = []
    for row in (sample_rows or [])[:5]:
        if isinstance(row, dict):
            samples.append({str(k).strip(): '' if v is None else str(v).strip() for k, v in row.items() if str(k).strip()})
    if not cols:
        return {'table_type': 'wide', 'dimension_fields': [], 'metric_name_field': '', 'metric_value_field': '', 'reason': 'empty columns fallback'}
    prompt = f'\n你是一个表格结构识别助手。\n\n表头列表：\n{pdf_json.dumps(cols, ensure_ascii=False)}\n\n样例行数据：\n{pdf_json.dumps(samples, ensure_ascii=False)}\n\n请判断这批行数据更接近哪一种结构，并只返回一个 JSON 对象：\n\n{{\n  "table_type": "wide" 或 "long",\n  "dimension_fields": ["..."],\n  "metric_name_field": "...",\n  "metric_value_field": "...",\n  "reason": "..."\n}}\n\n规则：\n1. wide 表：一行里已经包含多个业务字段，适合直接写模板\n2. long 表：一行通常表示一个"维度组合 + 指标名 + 指标值"\n3. 只能返回 JSON，不要解释文字\n'
    try:
        parsed = pdf_safe_llm_json_call('row_structure_detect.txt', engine_name, prompt)
        if isinstance(parsed, dict):
            table_type = str(parsed.get('table_type', '')).strip().lower()
            dim_fields = parsed.get('dimension_fields', [])
            metric_name_field = str(parsed.get('metric_name_field', '')).strip()
            metric_value_field = str(parsed.get('metric_value_field', '')).strip()
            if table_type in {'wide', 'long'}:
                return {'table_type': table_type, 'dimension_fields': [str(x).strip() for x in dim_fields if str(x).strip()], 'metric_name_field': metric_name_field, 'metric_value_field': metric_value_field, 'reason': str(parsed.get('reason', '')).strip()}
    except Exception as exc:
        pdf_logger.warning('ai_detect_row_structure failed, using wide fallback: %s', exc)
    return {'table_type': 'wide', 'dimension_fields': [], 'metric_name_field': '', 'metric_value_field': '', 'reason': 'fallback wide'}

def pdf_normalize_rows_for_template(rows: pdf_List[pdf_Dict[str, pdf_Any]], columns: pdf_List[str], template_fields: pdf_List[str], engine_name: str) -> pdf_Dict[str, pdf_Any]:
    diagnostics: pdf_Dict[str, pdf_Any] = {'table_type': 'unknown', 'structure': {}, 'source_to_template_map': {}, 'metric_to_template_map': {}, 'source_columns': [str(c).strip() for c in columns if str(c).strip()]}
    if not rows:
        return {'normalized_rows': [], 'diagnostics': diagnostics}
    structure = pdf_ai_detect_row_structure(columns, rows, engine_name)
    diagnostics['structure'] = structure
    table_type = structure.get('table_type', 'wide')
    diagnostics['table_type'] = table_type
    if table_type == 'wide':
        source_to_template_map = pdf_ai_map_labels_to_template(columns, template_fields, engine_name)
        diagnostics['source_to_template_map'] = source_to_template_map
        normalized_rows: pdf_List[pdf_Dict[str, pdf_Any]] = []
        for row in rows:
            item = {field: '' for field in template_fields}
            for src_col, tpl_field in source_to_template_map.items():
                if tpl_field:
                    item[tpl_field] = str(row.get(src_col, '')).strip()
            normalized_rows.append(item)
        return {'normalized_rows': normalized_rows, 'diagnostics': diagnostics}
    dimension_fields = [str(x).strip() for x in structure.get('dimension_fields', []) if str(x).strip()]
    metric_name_field = str(structure.get('metric_name_field', '')).strip()
    metric_value_field = str(structure.get('metric_value_field', '')).strip()
    dim_to_template_map = pdf_ai_map_labels_to_template(dimension_fields, template_fields, engine_name)
    diagnostics['source_to_template_map'] = dim_to_template_map
    metric_candidates = list({str(r.get(metric_name_field, '')).strip() for r in rows if metric_name_field and str(r.get(metric_name_field, '')).strip()})
    metric_to_template_map = pdf_ai_map_labels_to_template(metric_candidates, template_fields, engine_name)
    diagnostics['metric_to_template_map'] = metric_to_template_map
    grouped: pdf_Dict[pdf_Tuple[pdf_Any, ...], pdf_Dict[str, pdf_Any]] = {}
    row_counter = 0
    for row in rows:
        row_counter += 1
        dim_key_values = [str(row.get(dim, '')).strip() for dim in dimension_fields]
        group_key = tuple(dim_key_values) if dim_key_values else (f'__row_{row_counter}',)
        if group_key not in grouped:
            grouped[group_key] = {field: '' for field in template_fields}
            for dim in dimension_fields:
                tpl_field = dim_to_template_map.get(dim, '')
                if tpl_field:
                    grouped[group_key][tpl_field] = str(row.get(dim, '')).strip()
        metric_name = str(row.get(metric_name_field, '')).strip() if metric_name_field else ''
        metric_value = str(row.get(metric_value_field, '')).strip() if metric_value_field else ''
        tpl_metric_field = metric_to_template_map.get(metric_name, '')
        if tpl_metric_field and metric_value:
            grouped[group_key][tpl_metric_field] = metric_value
    return {'normalized_rows': list(grouped.values()), 'diagnostics': diagnostics}

pdf_union_row_columns = excel_union_row_columns  # shared identical helper

def pdf_prepare_rows_for_template(rows_data: pdf_List[pdf_Dict[str, pdf_Any]], template_headers: pdf_List[str], engine_name: str) -> pdf_Tuple[pdf_List[pdf_Dict[str, pdf_Any]], pdf_Dict[str, pdf_Any]]:
    normalized = pdf_normalize_rows_for_template(rows=rows_data, columns=pdf_union_row_columns(rows_data), template_fields=template_headers, engine_name=engine_name)
    diagnostics = normalized.get('diagnostics', {})
    diagnostics['preprocess_applied'] = bool(rows_data)
    diagnostics['preprocess_type'] = diagnostics.get('table_type', '')
    diagnostics['pivoted_row_count'] = len(normalized.get('normalized_rows', []))
    return (normalized.get('normalized_rows', []), diagnostics)

pdf_reorder_rows_by_headers = excel_reorder_rows_by_headers  # shared identical helper

pdf_is_time_like_label = excel_is_time_like_label  # shared identical helper

pdf_is_metric_like_label = excel_is_metric_like_label  # shared identical helper

pdf_sort_rows_by_source_order = excel_sort_rows_by_source_order  # shared identical helper

pdf_safe_remove_file = excel_safe_remove_file  # shared identical helper

pdf_unique_non_empty = excel_unique_non_empty  # shared identical helper

pdf_extract_date_range_from_requirement = excel_extract_date_range_from_requirement  # shared identical helper

pdf_normalize_date_text = excel_normalize_date_text  # shared identical helper

def pdf_filter_rows_by_requirement_date_range(rows: pdf_List[pdf_Dict[str, pdf_Any]], columns: pdf_List[str], user_requirement: str) -> pdf_Tuple[pdf_List[pdf_Dict[str, pdf_Any]], pdf_Dict[str, pdf_Any]]:
    start_text, end_text = pdf_extract_date_range_from_requirement(user_requirement)
    if not start_text or not end_text:
        return (rows, {'applied': False, 'reason': 'no date range detected'})
    start_dt = pdf_pd.to_datetime(start_text, errors='coerce')
    end_dt = pdf_pd.to_datetime(end_text, errors='coerce')
    if pdf_pd.isna(start_dt) or pdf_pd.isna(end_dt):
        return (rows, {'applied': False, 'reason': 'invalid date range', 'start': start_text, 'end': end_text})
    date_columns = [c for c in columns or [] if pdf_is_time_like_label(c)]
    if not date_columns and rows:
        date_columns = [c for c in list(rows[0].keys()) if pdf_is_time_like_label(c)]
    if not date_columns:
        return (rows, {'applied': False, 'reason': 'no date column detected', 'start': start_text, 'end': end_text})
    kept: pdf_List[pdf_Dict[str, pdf_Any]] = []
    for row in rows:
        matched = False
        for col in date_columns:
            normalized = pdf_normalize_date_text(row.get(col, ''))
            if not normalized:
                continue
            dt = pdf_pd.to_datetime(normalized, errors='coerce')
            if pdf_pd.isna(dt):
                continue
            if start_dt <= dt <= end_dt:
                matched = True
                break
        if matched:
            kept.append(row)
    return (kept, {'applied': True, 'start': start_dt.strftime('%Y/%m/%d'), 'end': end_dt.strftime('%Y/%m/%d'), 'date_columns': date_columns, 'before_count': len(rows), 'after_count': len(kept)})

def pdf__truthy_env(name: str, default: str='1') -> bool:
    value = str(pdf_os.getenv(name, default)).strip().lower()
    return value not in {'0', 'false', 'no', 'off', '关闭'}

def pdf__pdf_result_rows(result: pdf_Dict[str, pdf_Any]) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    if not isinstance(result, dict):
        return []
    rows = result.get('rows')
    if isinstance(rows, list):
        return [r for r in rows if isinstance(r, dict)]
    preview_rows = result.get('preview_rows')
    if isinstance(preview_rows, list):
        return [r for r in preview_rows if isinstance(r, dict)]
    return []

def pdf__row_non_empty_count(row: pdf_Dict[str, pdf_Any], headers: pdf_List[str]=None) -> int:
    keys = headers if headers else list(row.keys())
    count = 0
    for key in keys:
        if str(row.get(key, '')).strip():
            count += 1
    return count

def pdf__row_signature_for_dedupe(row: pdf_Dict[str, pdf_Any], headers: pdf_List[str]=None) -> str:
    ignored = {'来源页码', 'source_page', 'source_pages', 'source_file', '页码'}
    keys = headers if headers else sorted((str(k) for k in row.keys() if str(k) not in ignored))
    values = []
    for key in keys:
        val = str(row.get(key, '')).strip()
        val = pdf_normalize_label(val) if len(val) < 120 else pdf_normalize_label(val[:120])
        values.append(val)
    return '||'.join(values)

def pdf__dedupe_rows_preserve_order(rows: pdf_List[pdf_Dict[str, pdf_Any]], headers: pdf_List[str]=None) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    out: pdf_List[pdf_Dict[str, pdf_Any]] = []
    seen = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        normalized = {str(k).strip(): '' if v is None else str(v).strip() for k, v in row.items() if str(k).strip()}
        if headers:
            keep_extra = {k: normalized.get(k, '') for k in ['来源页码'] if normalized.get(k, '')}
            normalized = {h: normalized.get(h, '') for h in headers}
            normalized.update(keep_extra)
        if not any((str(v).strip() for v in normalized.values())):
            continue
        sig = pdf__row_signature_for_dedupe(normalized, headers)
        if sig and sig in seen:
            continue
        seen.add(sig)
        out.append(normalized)
    return out

def pdf__score_rows_quality(rows: pdf_List[pdf_Dict[str, pdf_Any]], headers: pdf_List[str]=None) -> pdf_Dict[str, pdf_Any]:
    clean_rows = [r for r in rows or [] if isinstance(r, dict)]
    if not clean_rows:
        return {'row_count': 0, 'avg_fill': 0.0, 'score': 0.0}
    fill_counts = [pdf__row_non_empty_count(r, headers) for r in clean_rows]
    avg_fill = sum(fill_counts) / max(len(fill_counts), 1)
    score = len(clean_rows) * max(avg_fill, 0.5)
    return {'row_count': len(clean_rows), 'avg_fill': avg_fill, 'score': score}

def pdf__compact_match_text(value: pdf_Any) -> str:
    pdf_text = str(value or '').strip()
    pdf_text = pdf_re.sub('\\s+', '', pdf_text)
    pdf_text = pdf_text.replace(',', '').replace('，', '')
    return pdf_text.lower()

def pdf__candidate_value_tokens(row: pdf_Dict[str, pdf_Any], headers: pdf_List[str]=None) -> pdf_List[str]:
    keys = headers if headers else list(row.keys())
    tokens: pdf_List[str] = []
    header_norms = {pdf_normalize_label(h) for h in headers or []}
    for key in keys:
        val = str(row.get(key, '') if isinstance(row, dict) else '').strip()
        if not val:
            continue
        if pdf_normalize_label(val) in header_norms:
            continue
        if val in {'示例值', '另一条示例值', 'null', 'None', '-', '--'}:
            continue
        pieces = pdf_re.split('[；;，,、\\n\\r\\t]+', val)
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            if len(piece) > 80:
                piece = piece[:80]
            compact = pdf__compact_match_text(piece)
            if len(compact) >= 2:
                tokens.append(compact)
    seen = set()
    ordered = []
    for token in sorted(tokens, key=len, reverse=True):
        if token in seen:
            continue
        seen.add(token)
        ordered.append(token)
    return ordered

def pdf__row_has_source_evidence(row: pdf_Dict[str, pdf_Any], source_text: str, headers: pdf_List[str]=None) -> bool:
    """Reject hallucinated supplement rows: at least one/two values must appear in the same chunk/page text."""
    compact_source = pdf__compact_match_text(source_text)
    tokens = pdf__candidate_value_tokens(row, headers)
    if not tokens:
        return False
    matched = 0
    strong = False
    for token in tokens[:12]:
        if token and token in compact_source:
            matched += 1
            if len(token) >= int(pdf_os.getenv('PDF_EVIDENCE_STRONG_TOKEN_LEN', '4')):
                strong = True
    if strong:
        return True
    return matched >= int(pdf_os.getenv('PDF_EVIDENCE_MIN_TOKEN_MATCHES', '2'))

def pdf__is_noise_supplement_row(row: pdf_Dict[str, pdf_Any], headers: pdf_List[str]=None) -> bool:
    if not isinstance(row, dict):
        return True
    keys = headers if headers else [k for k in row.keys() if str(k) != '来源页码']
    values = [str(row.get(k, '')).strip() for k in keys]
    non_empty = [v for v in values if v]
    if not non_empty:
        return True
    min_fields = int(pdf_os.getenv('PDF_SUPPLEMENT_MIN_FILLED_FIELDS', '2'))
    if headers and len(headers) <= 1:
        min_fields = 1
    if len(non_empty) < min_fields:
        return True
    joined_norm = pdf_normalize_label(''.join(non_empty))
    bad_markers = ['示例值', '另一条示例值', '字段提取值', '模板表头', '无符合要求数据']
    if any((pdf_normalize_label(x) in joined_norm for x in bad_markers)):
        return True
    header_norms = {pdf_normalize_label(h) for h in headers or [] if str(h).strip()}
    if header_norms and all((pdf_normalize_label(v) in header_norms for v in non_empty)):
        return True
    return False

def pdf__validate_supplement_rows(rows: pdf_List[pdf_Dict[str, pdf_Any]], source_text: str, headers: pdf_List[str]=None) -> pdf_Tuple[pdf_List[pdf_Dict[str, pdf_Any]], int]:
    valid: pdf_List[pdf_Dict[str, pdf_Any]] = []
    rejected = 0
    require_evidence = pdf__truthy_env('PDF_SUPPLEMENT_REQUIRE_EVIDENCE', '1')
    for row in rows or []:
        if not isinstance(row, dict):
            rejected += 1
            continue
        if headers:
            item = {h: str(row.get(h, '') or '').strip() for h in headers}
            if row.get('来源页码'):
                item['来源页码'] = str(row.get('来源页码', '')).strip()
        else:
            item = {str(k).strip(): str(v or '').strip() for k, v in row.items() if str(k).strip()}
        if pdf__is_noise_supplement_row(item, headers):
            rejected += 1
            continue
        if require_evidence and (not pdf__row_has_source_evidence(item, source_text, headers)):
            rejected += 1
            continue
        valid.append(item)
    return (valid, rejected)

def pdf__merge_rows_additive(base_rows: pdf_List[pdf_Dict[str, pdf_Any]], supplement_rows: pdf_List[pdf_Dict[str, pdf_Any]], headers: pdf_List[str]=None) -> pdf_Tuple[pdf_List[pdf_Dict[str, pdf_Any]], int]:
    merged: pdf_List[pdf_Dict[str, pdf_Any]] = []
    seen = set()
    for row in base_rows or []:
        if not isinstance(row, dict):
            continue
        item = {str(k).strip(): str(v or '').strip() for k, v in row.items() if str(k).strip()}
        if headers:
            item = {h: item.get(h, '') for h in headers}
        sig = pdf__row_signature_for_dedupe(item, headers)
        if sig in seen:
            continue
        seen.add(sig)
        merged.append(item)
    added = 0
    for row in supplement_rows or []:
        if not isinstance(row, dict):
            continue
        item = {str(k).strip(): str(v or '').strip() for k, v in row.items() if str(k).strip()}
        if headers:
            item = {h: item.get(h, '') for h in headers}
        if not any((str(v).strip() for v in item.values())):
            continue
        sig = pdf__row_signature_for_dedupe(item, headers)
        if sig in seen:
            continue
        seen.add(sig)
        merged.append(item)
        added += 1
    return (merged, added)

def pdf__extract_pdf_pages_for_completeness(file_path: str) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    """Page-level extraction used by v5 supplement mode."""
    import pdfplumber
    pages: pdf_List[pdf_Dict[str, pdf_Any]] = []
    with pdfplumber.open(file_path) as pdf:
        total_pages = len(pdf.pages)
        for page_idx, page in enumerate(pdf.pages, start=1):
            parts = [f'[--- 第 {page_idx} 页 / 共 {total_pages} 页 ---]']
            try:
                page_text = page.extract_text(layout=True) or page.extract_text() or ''
            except Exception:
                page_text = ''
            if page_text.strip():
                parts.append('【文本】')
                parts.append(page_text.strip())
            try:
                tables = page.extract_tables() or []
                if tables:
                    parts.append(f'--- [第 {page_idx} 页 结构化表格] ---')
                    for table_idx, table in enumerate(tables, start=1):
                        parts.append(f'[表格 {table_idx}]')
                        for row in table or []:
                            cells = [str(c).strip() if c is not None else '' for c in row]
                            if any(cells):
                                parts.append(' | '.join(cells))
                    parts.append('---')
            except Exception as exc:
                pdf_logger.debug('PDF completeness table extraction failed on page %s: %s', page_idx, exc)
            pdf_text = '\n'.join(parts).strip()
            pages.append({'page': page_idx, 'text': pdf_text, 'chars': len(pdf_text)})
    return pages

def pdf__build_pdf_completeness_chunks(pages: pdf_List[pdf_Dict[str, pdf_Any]]) -> pdf_List[pdf_Dict[str, pdf_Any]]:
    max_chars = int(pdf_os.getenv('PDF_COMPLETENESS_CHUNK_CHARS', pdf_os.getenv('PDF_CHUNK_CHARS', '35000')))
    max_pages = int(pdf_os.getenv('PDF_COMPLETENESS_CHUNK_MAX_PAGES', pdf_os.getenv('PDF_CHUNK_MAX_PAGES', '3')))
    chunks: pdf_List[pdf_Dict[str, pdf_Any]] = []
    current_texts: pdf_List[str] = []
    current_pages: pdf_List[int] = []
    current_chars = 0
    for item in pages or []:
        page_text = str(item.get('text', ''))
        page_no = int(item.get('page', 0) or 0)
        if current_texts and (current_chars + len(page_text) > max_chars or len(current_pages) >= max_pages):
            chunks.append({'pages': current_pages[:], 'text': '\n\n'.join(current_texts)})
            current_texts = []
            current_pages = []
            current_chars = 0
        current_texts.append(page_text)
        current_pages.append(page_no)
        current_chars += len(page_text)
    if current_texts:
        chunks.append({'pages': current_pages[:], 'text': '\n\n'.join(current_texts)})
    return chunks

def pdf__analyze_pdf_text_chunk_with_openai_sdk(chunk_text: str, engine_name: str, user_requirement: str, pages: pdf_List[int]=None) -> str:
    client, model_kwargs = build_openai_client(engine_name)
    page_text = '、'.join((str(p) for p in pages or []))
    with client, model_request_errors():
        response = client.chat.completions.create(model=model_kwargs['model'], temperature=0, max_tokens=int(pdf_os.getenv('LLM_COMPLETENESS_MAX_TOKENS', pdf_os.getenv('LLM_MAX_TOKENS', '8192'))), messages=[{'role': 'system', 'content': '你是PDF分块结构化信息抽取助手。只抽取当前分块中真实出现的数据。必须完整逐行提取，不要只给示例，不要概括，不要合并多行。只输出可被 json.loads 解析的 JSON 数组，不要 Markdown，不要解释。'}, {'role': 'user', 'content': f'当前分块页码：{page_text}\n\n抽取要求：\n{user_requirement}\n\n【补漏规则】\n1. 只提取当前分块里明文出现的数据；不要猜测跨页上下文。\n2. 表格中每个数据行都要作为一条 JSON 记录输出。\n3. 如果当前分块没有符合要求的数据，返回 []。\n4. 每条记录至少填写能在原文中找到的字段；找不到的字段填空字符串。\n\n当前分块内容：\n{chunk_text[:90000]}'}])
    return redact_model_text(response.choices[0].message.content or '', model_kwargs)

def pdf__coerce_chunk_parsed_to_result(parsed_data: pdf_JsonType, template_headers: pdf_List[str], filename: str, engine_name: str) -> pdf_Dict[str, pdf_Any]:
    if template_headers:
        return pdf_coerce_parsed_template_result_to_rows(parsed_data, template_headers, filename, engine_name=engine_name)
    try:
        return pdf_detect_structured_rows(parsed_data, filename)
    except Exception:
        field_result = pdf_detect_field_mode(parsed_data, filename)
        upgraded = pdf_convert_fields_payload_to_general_rows(field_result.get('fields', {}), filename)
        return upgraded if upgraded.get('mode') == 'rows' and upgraded.get('rows') else field_result

def pdf__header_similarity_score(left: str, right: str) -> int:
    nl = pdf_normalize_label(left)
    nr = pdf_normalize_label(right)
    if not nl or not nr:
        return 0
    if nl == nr:
        return 100
    if nl in nr or nr in nl:
        return 70
    overlap = len(set(nl) & set(nr))
    return overlap * 10

def pdf__map_pdf_table_headers_to_template(table_headers: pdf_List[str], template_headers: pdf_List[str]) -> pdf_Dict[int, str]:
    mapping: pdf_Dict[int, str] = {}
    used = set()
    for idx, header in enumerate(table_headers or []):
        best = ''
        best_score = 0
        for tpl in template_headers or []:
            if tpl in used:
                continue
            score = pdf__header_similarity_score(header, tpl)
            if score > best_score:
                best_score = score
                best = tpl
        if best and best_score >= int(pdf_os.getenv('PDF_TABLE_HEADER_MATCH_SCORE', '60')):
            mapping[idx] = best
            used.add(best)
    return mapping

def pdf__extract_aligned_pdf_table_rows(file_path: str, template_headers: pdf_List[str]) -> pdf_Tuple[pdf_List[pdf_Dict[str, pdf_Any]], pdf_Dict[str, pdf_Any]]:
    """Only supplement rows from tables whose headers clearly match the template.

    This avoids v3's problem: arbitrary pdfplumber table rows were merged even when
    their columns were not the target schema.
    """
    diagnostics = {'enabled': pdf__truthy_env('PDF_ALIGNED_TABLE_SUPPLEMENT', '1'), 'tables_seen': 0, 'tables_used': 0, 'rows': 0}
    if not diagnostics['enabled'] or not template_headers:
        return ([], diagnostics)
    import pdfplumber
    out: pdf_List[pdf_Dict[str, pdf_Any]] = []
    min_matched = int(pdf_os.getenv('PDF_TABLE_MIN_MATCHED_HEADERS', '2'))
    with pdfplumber.open(file_path) as pdf:
        for page_idx, page in enumerate(pdf.pages, start=1):
            try:
                tables = page.extract_tables() or []
            except Exception:
                continue
            for table in tables:
                diagnostics['tables_seen'] += 1
                if not table or len(table) < 2:
                    continue
                best_header_idx = -1
                best_mapping: pdf_Dict[int, str] = {}
                for row_idx, row in enumerate(table[:5]):
                    headers = [str(c).strip() if c is not None else '' for c in row]
                    mapping = pdf__map_pdf_table_headers_to_template(headers, template_headers)
                    if len(mapping) > len(best_mapping):
                        best_mapping = mapping
                        best_header_idx = row_idx
                if len(best_mapping) < min_matched:
                    continue
                diagnostics['tables_used'] += 1
                for row in table[best_header_idx + 1:]:
                    cells = [str(c).strip() if c is not None else '' for c in row]
                    item = {h: '' for h in template_headers}
                    for col_idx, tpl in best_mapping.items():
                        if col_idx < len(cells):
                            item[tpl] = cells[col_idx]
                    if any((str(v).strip() for v in item.values())):
                        item['来源页码'] = str(page_idx)
                        out.append(item)
    diagnostics['rows'] = len(out)
    return (out, diagnostics)

def pdf_maybe_improve_pdf_completeness(file_path: str, filename: str, engine_name: str, base_requirement: str, template_headers: pdf_List[str], template_header_to_standard: pdf_Dict[str, str], current_result: pdf_Dict[str, pdf_Any]) -> pdf_Dict[str, pdf_Any]:
    """v5 完整性补漏：追加高置信行，不覆盖基础结果。

    v3/v4 的问题分别是：v3 强合并导致噪声，v4 过于保守导致仍漏。v5 改成：
    - 基础结果永远保留；
    - 只把“来源文本能验证”的分块候选行追加进去；
    - 只有明确和模板表头对齐的 pdfplumber 表格才作为补充候选；
    - 不再用分块结果整体替换基础结果。
    """
    diagnostics = {'version': 'v5-additive-evidence', 'enabled': pdf__truthy_env('PDF_COMPLETENESS_RETRY', '1'), 'applied': False, 'reason': '', 'base_quality': {}, 'merged_quality': {}, 'chunk_count': 0, 'chunk_errors': [], 'chunk_rows_raw': 0, 'chunk_rows_valid': 0, 'aligned_table': {}, 'rejected_rows': 0, 'added_rows': 0}
    current_result.setdefault('pdf_completeness_diagnostics', diagnostics)
    if not diagnostics['enabled']:
        diagnostics['reason'] = 'disabled by PDF_COMPLETENESS_RETRY'
        return current_result
    base_rows = pdf__pdf_result_rows(current_result)
    has_page_field = any('来源页码' in row for row in base_rows)
    base_quality = pdf__score_rows_quality(base_rows, template_headers)
    diagnostics['base_quality'] = base_quality
    try:
        pages = pdf__extract_pdf_pages_for_completeness(file_path)
        total_chars = sum((int(p.get('chars', 0) or 0) for p in pages))
    except Exception as exc:
        diagnostics['reason'] = f'page extraction failed: {exc}'
        return current_result
    page_threshold = int(pdf_os.getenv('PDF_COMPLETENESS_PAGE_THRESHOLD', '2'))
    min_chars = int(pdf_os.getenv('PDF_COMPLETENESS_MIN_CHARS', '40000'))
    min_base_rows = int(pdf_os.getenv('PDF_COMPLETENESS_MIN_BASE_ROWS', '2'))
    always = pdf__truthy_env('PDF_COMPLETENESS_ALWAYS', '0')
    should_retry = always or len(pages) > page_threshold or total_chars > min_chars or (base_quality.get('row_count', 0) < min_base_rows)
    if not should_retry:
        diagnostics['reason'] = 'base result is likely complete enough'
        return current_result
    supplement_rows: pdf_List[pdf_Dict[str, pdf_Any]] = []
    try:
        table_rows, table_diag = pdf__extract_aligned_pdf_table_rows(file_path, template_headers)
        diagnostics['aligned_table'] = table_diag
        table_source_text = '\n'.join((str(p.get('text', '')) for p in pages))
        valid_table_rows, rejected = pdf__validate_supplement_rows(table_rows, table_source_text, template_headers)
        diagnostics['rejected_rows'] += rejected
        supplement_rows.extend(valid_table_rows)
    except Exception as exc:
        diagnostics['aligned_table'] = {'error': str(exc)[:500]}
    chunks = pdf__build_pdf_completeness_chunks(pages)
    diagnostics['chunk_count'] = len(chunks)
    if template_headers:
        chunk_req = pdf_build_template_guided_requirement(base_requirement + '\n【补漏要求】当前只处理 PDF 的一部分页面。请逐行提取这一部分中所有符合模板表头的记录；不要总结；不要合并多行；没有数据返回 []。', template_headers, template_header_to_standard)
    else:
        chunk_req = pdf_build_enhanced_requirement(base_requirement + '\n【补漏要求】当前只处理 PDF 的一部分页面。请逐行提取这一部分中所有符合要求的记录；不要总结；不要合并多行；没有数据返回 []。')
    max_chunks = int(pdf_os.getenv('PDF_COMPLETENESS_MAX_CHUNKS', '80'))
    for idx, chunk in enumerate(chunks[:max_chunks], start=1):
        try:
            raw = pdf__analyze_pdf_text_chunk_with_openai_sdk(chunk_text=chunk.get('text', ''), engine_name=engine_name, user_requirement=chunk_req, pages=chunk.get('pages', []))
            parsed = pdf_parse_llm_json(raw)
            converted = pdf__coerce_chunk_parsed_to_result(parsed, template_headers, filename, engine_name)
            rows = pdf__pdf_result_rows(converted)
            diagnostics['chunk_rows_raw'] += len(rows)
            normalized_rows = []
            for row in rows:
                item = dict(row)
                has_page_field = has_page_field or '来源页码' in item
                if '来源页码' not in item and chunk.get('pages'):
                    item['来源页码'] = '-'.join([str(chunk['pages'][0]), str(chunk['pages'][-1])])
                normalized_rows.append(item)
            valid_rows, rejected = pdf__validate_supplement_rows(normalized_rows, chunk.get('text', ''), template_headers)
            diagnostics['rejected_rows'] += rejected
            diagnostics['chunk_rows_valid'] += len(valid_rows)
            supplement_rows.extend(valid_rows)
        except Exception as exc:
            diagnostics['chunk_errors'].append({'chunk': idx, 'pages': chunk.get('pages', []), 'error': str(exc)[:500]})
    if not supplement_rows:
        diagnostics['reason'] = 'no high-confidence supplement rows'
        return current_result
    supplement_rows = pdf__dedupe_rows_preserve_order(supplement_rows, template_headers or None)
    merged_rows, added_rows = pdf__merge_rows_additive(base_rows, supplement_rows, template_headers or None)
    diagnostics['added_rows'] = added_rows
    diagnostics['merged_quality'] = pdf__score_rows_quality(merged_rows, template_headers)
    min_added = int(pdf_os.getenv('PDF_SUPPLEMENT_MIN_ADDED_ROWS', '1'))
    if added_rows < min_added:
        diagnostics['reason'] = 'no non-duplicate supplement rows accepted'
        return current_result
    improved = dict(current_result)
    improved['mode'] = 'rows'
    if template_headers:
        improved['columns'] = template_headers
        improved['rows'] = [{h: str(row.get(h, '')).strip() for h in template_headers} for row in merged_rows]
    else:
        columns = improved.get('columns') or pdf_union_row_columns(merged_rows)
        if not improved.get('columns') and not has_page_field and '来源页码' in columns and 'Source page' not in columns:
            columns[columns.index('来源页码')] = 'Source page'
            for row in merged_rows:
                if '来源页码' in row:
                    row['Source page'] = row.pop('来源页码')
        improved['columns'] = columns
        improved['rows'] = pdf_reorder_rows_by_headers(merged_rows, columns)
    improved['pdf_completeness_diagnostics'] = diagnostics
    improved['pdf_completeness_applied'] = True
    diagnostics['applied'] = True
    diagnostics['reason'] = 'additive high-confidence supplement rows accepted'
    return improved

def pdf_background_parse_task(task_id: str, file_path: str, engine_name: str, user_requirement: str, template_path: str=''):
    db_gen = pdf_get_db()
    db = next(db_gen)
    try:
        if pdf_is_task_cancelled(db, task_id):
            return
        task = db.query(pdf_ParseTask).filter(pdf_ParseTask.task_id == task_id).first()
        filename = task.file_name if task else pdf_os.path.basename(file_path)
        ext = pdf_os.path.splitext(file_path)[1].lower()
        template_headers: pdf_List[str] = []
        template_header_to_standard: pdf_Dict[str, str] = {}
        template_row_index = None
        if template_path and pdf_os.path.exists(template_path):
            t_ext = pdf_os.path.splitext(template_path)[1].lower()
            try:
                if t_ext == '.xlsx':
                    template_info = pdf_extract_template_headers_from_workbook(template_path)
                    template_headers = pdf_unique_non_empty(template_info.get('headers', []) or [])
                    template_row_index = template_info.get('row_index')
                elif t_ext == '.pdf':
                    template_info = pdf_extract_template_headers_from_pdf(template_path)
                    template_headers = pdf_unique_non_empty(template_info.get('headers', []) or [])
                if template_headers:
                    _, template_header_to_standard = pdf_classify_template_headers_by_ai(template_headers, engine_name)
            except Exception:
                template_headers = []
                template_header_to_standard = {}
                template_row_index = None
        if pdf_is_task_cancelled(db, task_id):
            return
        if ext == '.pdf':
            pdf_payload = pdf_extract_pdf_rows(file_path)
            pdf_payload['source_file'] = filename
            pdf_payload['source_columns'] = pdf_payload.get('columns', [])
            filtered_rows, date_filter_info = pdf_filter_rows_by_requirement_date_range(pdf_payload.get('rows', []), pdf_payload.get('columns', []), user_requirement)
            pdf_payload['rows'] = filtered_rows
            pdf_payload['date_filter'] = date_filter_info
            if pdf_is_task_cancelled(db, task_id):
                return
            if template_headers:
                req_prompt = pdf_build_template_guided_requirement(user_requirement, template_headers, template_header_to_standard)
            else:
                req_prompt = pdf_build_enhanced_requirement(user_requirement)
            raw_llm_out = pdf_analyze_document(file_path, engine=engine_name, user_requirement=req_prompt)
            if pdf_is_task_cancelled(db, task_id):
                return
            parsed_data = pdf_parse_llm_json(raw_llm_out)
            if template_headers:
                converted = pdf_coerce_parsed_template_result_to_rows(parsed_data, template_headers, filename, engine_name=engine_name)
                if converted.get('mode') == 'rows' and (not converted.get('rows')):
                    retry_req = pdf_build_template_guided_requirement(user_requirement + '\n【再次强调】如果文本中出现多条记录，必须返回 JSON 数组；如果只能识别到一条记录，也返回只含一个对象的 JSON 数组。', template_headers, template_header_to_standard)
                    try:
                        retry_raw = pdf_analyze_document(file_path, engine=engine_name, user_requirement=retry_req)
                        retry_parsed = pdf_parse_llm_json(retry_raw)
                        retry_converted = pdf_coerce_parsed_template_result_to_rows(retry_parsed, template_headers, filename, engine_name=engine_name)
                        if retry_converted.get('rows') or retry_converted.get('mode') == 'fields':
                            converted = retry_converted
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
                converted['source_columns'] = pdf_payload.get('columns', [])
                converted['date_filter'] = pdf_payload.get('date_filter', {})
                converted['source_file'] = filename
                final_result = converted
            else:
                try:
                    final_result = pdf_detect_structured_rows(parsed_data, filename)
                except Exception:
                    final_result = pdf_detect_field_mode(parsed_data, filename)
                    upgraded_result = pdf_convert_fields_payload_to_general_rows(final_result.get('fields', {}), filename)
                    if upgraded_result.get('mode') == 'rows' and upgraded_result.get('rows'):
                        final_result = upgraded_result
                    else:
                        retry_req = pdf_build_enhanced_requirement(user_requirement + '\n【再次强调】无模板场景下，如果文本中存在多条对象、多组时间、多组地区、多项指标，必须优先返回 JSON 数组，并保持字段名一致。')
                        try:
                            retry_raw = pdf_analyze_document(file_path, engine=engine_name, user_requirement=retry_req)
                            retry_parsed = pdf_parse_llm_json(retry_raw)
                            try:
                                final_result = pdf_detect_structured_rows(retry_parsed, filename)
                                final_result['structure_retry_applied'] = True
                            except Exception:
                                retry_field = pdf_detect_field_mode(retry_parsed, filename)
                                retry_upgraded = pdf_convert_fields_payload_to_general_rows(retry_field.get('fields', {}), filename)
                                if retry_upgraded.get('mode') == 'rows' and retry_upgraded.get('rows'):
                                    retry_upgraded['structure_retry_applied'] = True
                                    final_result = retry_upgraded
                                else:
                                    final_result = retry_field
                        except Exception:
                            pass
                final_result['source_columns'] = pdf_payload.get('columns', [])
                final_result['date_filter'] = pdf_payload.get('date_filter', {})
                final_result['source_file'] = filename
        else:
            enhanced_req = pdf_build_template_guided_requirement(user_requirement=user_requirement, template_headers=template_headers, template_header_to_standard=template_header_to_standard)
            raw = pdf_analyze_document(file_path, engine=engine_name, user_requirement=enhanced_req)
            parsed_data = pdf_parse_llm_json(raw)
            if template_headers:
                converted = pdf_coerce_parsed_template_result_to_rows(parsed_data, template_headers, filename, engine_name=engine_name)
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
                    final_result = pdf_detect_structured_rows(parsed_data, filename)
                except Exception:
                    final_result = pdf_detect_field_mode(parsed_data, filename)
        if ext == '.pdf' and isinstance(final_result, dict):
            try:
                final_result = pdf_maybe_improve_pdf_completeness(file_path=file_path, filename=filename, engine_name=engine_name, base_requirement=user_requirement, template_headers=template_headers, template_header_to_standard=template_header_to_standard, current_result=final_result)
            except Exception as completeness_err:
                pdf_logger.exception('PDF completeness retry failed, keep base result: %s', completeness_err)
        if ext == '.pdf' and isinstance(final_result, dict):
            final_result = pdf_attach_pdf_trace_to_result(final_result, file_path, filename)
        storage.write_debug_raw(task_id, final_result, engine_name)
        update_task(db, task_id, 'parsed', task_result_json(final_result, engine_name), unless_cancelled=True)
    except Exception as exc:
        db.rollback()
        error = {'error': task_error_message(exc, engine_name), 'error_stage': 'background_parse'}
        update_task(db, task_id, 'error', pdf_json.dumps(error, ensure_ascii=False), unless_cancelled=True)
    finally:
        db.close()

@pdf_app.post('/upload')
async def pdf_upload_file(file: pdf_UploadFile=pdf_File(...), db: pdf_Session=pdf_Depends(pdf_get_db)):
    with storage.store_sources([file]) as (sources, _):
        create_parse_tasks(db, sources, 'uploaded')
        task_id = sources[0][0]
    return {'message': 'File uploaded and saved.', 'task_id': task_id}

@pdf_app.post('/llm/parse')
async def pdf_parse_document(background_tasks: pdf_BackgroundTasks, task_id: str=pdf_Form(...), model: str=pdf_Form('DeepSeek'), user_requirement: str=pdf_Form('请智能提取文档中的核心实体要素'), template_file: pdf_UploadFile=pdf_File(None), db: pdf_Session=pdf_Depends(pdf_get_db)):
    task = db.query(pdf_ParseTask).filter(pdf_ParseTask.task_id == task_id).first()
    if not task:
        raise pdf_HTTPException(status_code=404, detail='Task not found.')
    engine_name = _a23_resolve_backend_engine(model)
    source_path = str(storage.stored_history_path(task.file_path))
    template_path = ''
    if template_file is not None:
        prefix = f'template_{task_id}_{pdf_uuid.uuid4().hex[:8]}'
        template_path = storage.save_upload(template_file, prefix, storage.PARSE_TEMPLATE_TYPES)
    try:
        update_task(db, task_id, 'processing')
    except Exception:
        pdf_safe_remove_file(template_path)
        raise
    background_tasks.add_task(pdf_background_parse_task, task_id, source_path, engine_name, user_requirement, template_path)
    return {'message': 'Task queued for processing.', 'task_id': task_id, 'status': 'processing'}

@pdf_app.post('/llm/parse/batch')
async def pdf_batch_parse_documents(background_tasks: pdf_BackgroundTasks, files: pdf_List[pdf_UploadFile]=pdf_File(...), model: str=pdf_Form('DeepSeek'), user_requirement: str=pdf_Form('请智能提取文档中的核心实体要素'), template_file: pdf_UploadFile=pdf_File(None), db: pdf_Session=pdf_Depends(pdf_get_db)):
    engine_name = _a23_resolve_backend_engine(model)
    batch_id = str(pdf_uuid.uuid4())[:12]
    response_tasks = []
    with storage.store_sources(files, template_file) as (sources, shared_template_path):
        for task_id, name, path in sources:
            background_tasks.add_task(pdf_background_parse_task, task_id, path, engine_name, user_requirement, shared_template_path)
            response_tasks.append({'task_id': task_id, 'filename': name})
        create_parse_tasks(db, sources, 'processing', result_json='')
    return {'message': f'PDF files received and queued for processing: {len(files)}.', 'batch_id': batch_id, 'tasks': response_tasks}

@pdf_app.get('/task/{task_id}/result')
async def pdf_get_task_result(task_id: str, db: pdf_Session=pdf_Depends(pdf_get_db)):
    task = db.query(pdf_ParseTask).filter(pdf_ParseTask.task_id == task_id).first()
    if not task:
        raise pdf_HTTPException(status_code=404, detail='Task not found.')
    if task.status in ['uploaded', 'processing']:
        return {'status': 'processing', 'message': 'The model is processing the document. Please wait...'}
    elif task.status == 'error':
        return {'status': 'error', 'message': 'Parsing failed', 'details': public_task_result(task.result_json, error=True)}
    else:
        result_data = pdf_json.loads(public_task_result(task.result_json))
        result_data['status'] = task.status
        return result_data

@pdf_app.post('/task/{task_id}/cancel')
async def pdf_cancel_task(task_id: str, db: pdf_Session=pdf_Depends(pdf_get_db)):
    return await excel_cancel_task(task_id=task_id, db=db)

@pdf_app.post('/save')
async def pdf_save_result(data: dict, db: pdf_Session=pdf_Depends(pdf_get_db)):
    task_id = data.get('task_id')
    task = db.query(pdf_ParseTask).filter(pdf_ParseTask.task_id == task_id).first()
    if not task:
        raise pdf_HTTPException(status_code=404, detail='Task not found.')
    if data.get('mode') == 'rows':
        final_data = {'mode': 'rows', 'columns': data.get('columns', []), 'rows': data.get('rows', []), 'source_file': data.get('source_file', task.file_name), 'source_columns': data.get('source_columns', []), 'source_document': data.get('source_document', {}), 'source_trace': data.get('source_trace', {}), 'trace_items': data.get('trace_items', [])}
    else:
        final_data = {'mode': 'fields', 'fields': data.get('fields', {})}
        for key in ['source_file', 'source_document', 'source_trace', 'trace_items']:
            if key in data:
                final_data[key] = data.get(key)
    update_task(db, task_id, 'completed', pdf_json.dumps(final_data, ensure_ascii=False))
    return {'message': 'Results saved.'}

@pdf_app.post('/save/batch')
async def pdf_save_batch_result_deprecated():
    raise pdf_HTTPException(status_code=410, detail='This endpoint has been retired. Use /batch/save to save batch results.')

@pdf_app.post('/batch/save')
async def pdf_save_batch_aggregate(data: dict, db: pdf_Session=pdf_Depends(pdf_get_db)):
    batch_id = str(data.get('batch_id', '')).strip()
    task_ids = data.get('task_ids', [])
    if not batch_id:
        raise pdf_HTTPException(status_code=400, detail='Missing batch_id.')
    if not isinstance(task_ids, list) or not task_ids:
        raise pdf_HTTPException(status_code=400, detail='Provide valid task_ids.')
    if data.get('mode') == 'rows':
        final_data = {'mode': 'rows', 'columns': data.get('columns', []), 'rows': data.get('rows', []), 'source_file': data.get('source_file', ''), 'source_columns': data.get('source_columns', []), 'source_header_map': data.get('source_header_map', {}), 'source_document': data.get('source_document', {}), 'source_trace': data.get('source_trace', {}), 'trace_items': data.get('trace_items', [])}
    else:
        final_data = {'mode': 'fields', 'fields': data.get('fields', {})}
        for key in ['source_file', 'source_document', 'source_trace', 'trace_items']:
            if key in data:
                final_data[key] = data.get(key)
    pdf_upsert_batch_result(db, batch_id, task_ids, final_data)
    return {'message': 'Batch results saved.', 'batch_id': batch_id, 'saved_task_ids': task_ids}

@pdf_app.get('/export/excel')
async def pdf_export_excel(task_id: str, db: pdf_Session=pdf_Depends(pdf_get_db)):
    task = db.query(pdf_ParseTask).filter(pdf_ParseTask.task_id == task_id).first()
    if not task or not task.result_json:
        raise pdf_HTTPException(status_code=404, detail='Task not found or no data available for export.')
    saved_data = pdf_json.loads(task.result_json)
    if saved_data.get('mode') == 'rows':
        df = pdf_pd.DataFrame(saved_data.get('rows', []))
    else:
        fields = saved_data.get('fields', {})
        flat_data = {key: info.get('value', '') for key, info in fields.items() if isinstance(info, dict)}
        df = pdf_pd.DataFrame([flat_data])
    output_path = pdf_test_file_path(f'Smart_Extraction_Results_{task_id}.xlsx')
    df.to_excel(output_path, index=False)
    return pdf_FileResponse(output_path, filename=pdf_os.path.basename(output_path))

@pdf_app.get('/export/excel/batch')
async def pdf_batch_export_excel(batch_id: str, db: pdf_Session=pdf_Depends(pdf_get_db)):
    batch_id = str(batch_id).strip()
    if not batch_id:
        raise pdf_HTTPException(status_code=400, detail='Missing batch_id.')
    batch = pdf_get_batch_result(db, batch_id)
    if not batch or not batch.get('result_json'):
        raise pdf_HTTPException(status_code=404, detail='Batch results not found.')
    saved_data = pdf_json.loads(batch['result_json'])
    if saved_data.get('mode') == 'rows':
        df = pdf_pd.DataFrame(saved_data.get('rows', []))
    else:
        fields = saved_data.get('fields', {})
        flat_data = {key: info.get('value', '') for key, info in fields.items() if isinstance(info, dict)}
        df = pdf_pd.DataFrame([flat_data])
    if df.empty:
        raise pdf_HTTPException(status_code=404, detail='No data available for export.')
    output_path = pdf_test_file_path(f'Batch_Export_{str(pdf_uuid.uuid4())[:8]}.xlsx')
    df.to_excel(output_path, index=False)
    return pdf_FileResponse(output_path, filename=pdf_os.path.basename(output_path))

@pdf_app.post('/autofill')
async def pdf_auto_fill_template(task_id: str=pdf_Form(...), template_file: pdf_UploadFile=pdf_File(...), db: pdf_Session=pdf_Depends(pdf_get_db)):
    task = db.query(pdf_ParseTask).filter(pdf_ParseTask.task_id == task_id).first()
    if not task or not task.result_json:
        raise pdf_HTTPException(status_code=404, detail='Task not found or results not ready.')
    saved_data = pdf_json.loads(task.result_json)
    name = storage.safe_filename(template_file.filename)
    prefix = f'temp_{task_id}_{pdf_uuid.uuid4().hex[:8]}'
    user_template_path = storage.save_upload(template_file, prefix, storage.TEMPLATE_TYPES)
    try:
        ext = pdf_os.path.splitext(name)[1].lower()
        output_filename = f'{task_id}_Filled_{name}'
        output_path = str(storage.history_path(output_filename))
        if ext == '.xlsx':
            if saved_data.get('mode') == 'rows' and saved_data.get('rows'):
                fill_result = pdf_autofill_excel_flex(user_template_path, output_path, saved_data, engine_name='DeepSeek')
            elif saved_data.get('mode') == 'rows' and saved_data.get('preview_rows'):
                fallback_payload = {'mode': 'rows', 'columns': saved_data.get('columns') or saved_data.get('template_headers') or [], 'rows': saved_data.get('preview_rows', [])}
                fill_result = pdf_autofill_excel_flex(user_template_path, output_path, fallback_payload, engine_name='DeepSeek')
            else:
                fields = saved_data.get('fields', {})
                flat_data = {k: v.get('value', '') if isinstance(v, dict) else v for k, v in fields.items()}
                fill_result = pdf_autofill_excel_flex(user_template_path, output_path, {'mode': 'fields', 'flat_data': flat_data}, engine_name='DeepSeek')
            if fill_result['placeholder_hits'] == 0 and fill_result['header_hits'] == 0:
                raise pdf_HTTPException(status_code=400, detail={'message': 'No placeholders or matching column headers found in the template.', 'diagnostics': fill_result})
        elif ext == '.docx':
            if saved_data.get('mode') == 'rows':
                raise pdf_HTTPException(status_code=400, detail='This DOCX template requires field data. Row data is unsupported.')
            fields = saved_data.get('fields', {})
            flat_data = {k: v.get('value', '') if isinstance(v, dict) else v for k, v in fields.items()}
            doc = pdf_docx.Document(user_template_path)
            replace_hits = 0
            for para in doc.paragraphs:
                for key, val in flat_data.items():
                    placeholder = f'{{{key}}}'
                    if placeholder in para.text:
                        para.text = para.text.replace(placeholder, str(val))
                        replace_hits += 1
            for table in doc.tables:
                for row in table.rows:
                    for cell in row.cells:
                        for key, val in flat_data.items():
                            placeholder = f'{{{key}}}'
                            if placeholder in cell.text:
                                cell.text = cell.text.replace(placeholder, str(val))
                                replace_hits += 1
            if replace_hits == 0:
                raise pdf_HTTPException(status_code=400, detail='No {field} placeholders found in the DOCX template.')
            doc.save(output_path)
        else:
            raise pdf_HTTPException(status_code=400, detail='Select an .xlsx or .docx template.')
    finally:
        pdf_safe_remove_file(user_template_path)
    return {'message': 'Template filled successfully.', 'download_url': f'/download/{output_filename}'}

@pdf_app.post('/autofill/batch')
async def pdf_batch_auto_fill_template(task_ids: str=pdf_Form(...), template_file: pdf_UploadFile=pdf_File(...), db: pdf_Session=pdf_Depends(pdf_get_db)):
    id_list = [t.strip() for t in task_ids.split(',') if t.strip()]
    if not id_list:
        raise pdf_HTTPException(status_code=400, detail='No task IDs provided.')
    task_results = []
    for t_id in id_list:
        task = db.query(pdf_ParseTask).filter(pdf_ParseTask.task_id == t_id).first()
        if task and task.result_json:
            task_results.append(pdf_json.loads(task.result_json))
    if not task_results:
        raise pdf_HTTPException(status_code=404, detail='No valid extracted data found.')
    batch_task_id = str(pdf_uuid.uuid4())[:8]
    clean_template_name = storage.safe_filename(template_file.filename)
    output_filename = f'Combined_Results_{batch_task_id}_{clean_template_name}'
    output_path = str(storage.history_path(output_filename))
    user_template_path = storage.save_upload(template_file, f'batch_{batch_task_id}', {'.xlsx'})
    try:
        _, ext = pdf_os.path.splitext(clean_template_name)
        ext = ext.lower()
        if ext != '.xlsx':
            raise pdf_HTTPException(status_code=400, detail='Batch templates must be .xlsx files.')
        template_info = pdf_extract_template_headers_from_workbook(user_template_path)
        template_fields = template_info.get('headers', [])
        if any((item.get('mode') == 'rows' for item in task_results)):
            merged_rows: pdf_List[pdf_Dict[str, pdf_Any]] = []
            preprocess_diagnostics: pdf_List[pdf_Dict[str, pdf_Any]] = []
            for item in task_results:
                if item.get('mode') != 'rows':
                    continue
                source_rows = item.get('rows', [])
                source_columns = item.get('columns', []) or pdf_union_row_columns(source_rows)
                normalized = pdf_normalize_rows_for_template(rows=source_rows, columns=source_columns, template_fields=template_fields, engine_name='DeepSeek')
                merged_rows.extend(normalized.get('normalized_rows', []))
                preprocess_diagnostics.append(normalized.get('diagnostics', {}))
            if not merged_rows:
                raise pdf_HTTPException(status_code=400, detail={'message': 'No rows were generated for the template.', 'template_fields': template_fields, 'preprocess': preprocess_diagnostics})
            fill_result = pdf_autofill_excel_flex(user_template_path, output_path, {'mode': 'rows', 'rows': merged_rows, 'columns': template_fields}, engine_name='DeepSeek')
            fill_result['preprocess'] = preprocess_diagnostics
        else:
            merged_flat_data = {}
            for item in task_results:
                fields = item.get('fields', {})
                for k, v in fields.items():
                    val = v.get('value', '') if isinstance(v, dict) else v
                    if val and str(val).strip() not in ['', 'None']:
                        merged_flat_data[k] = val
            fill_result = pdf_autofill_excel_flex(user_template_path, output_path, {'mode': 'fields', 'flat_data': merged_flat_data}, engine_name='DeepSeek')
        if fill_result.get('placeholder_hits', 0) == 0 and fill_result.get('header_hits', 0) == 0:
            raise pdf_HTTPException(status_code=400, detail={'message': 'No placeholders or matching column headers found in the template.', 'diagnostics': fill_result, 'template_fields': template_fields})
    finally:
        pdf_safe_remove_file(user_template_path)
    return {'message': 'Results combined and template filled successfully.', 'download_url': f'/download/{output_filename}'}

@pdf_app.get('/download/{filename}')
async def pdf_download_file(filename: str):
    return storage.download_history_file(filename)

@pdf_app.get('/health')
async def pdf_health_check():
    return {'status': 'healthy', 'module': 'pdf'}

@pdf_app.get('/favicon.ico')
async def pdf_favicon():
    return pdf_Response(status_code=204)
