# -*- coding: utf-8 -*-
"""
A23 unified backend.

The public FastAPI router lives in this file. Specialized Excel / Word / PDF backends
are kept in separate modules under ``backend.embedded`` and exposed through a prefix
adapter so existing route code and compatibility attributes keep working unchanged.
"""

try:
    from backend import llm_gateway as _gateway
    from backend.llm_gateway import (
        PROVIDER_LABELS as A23_PROVIDER_LABELS,
        decode_llm_config as _decode_llm_config,
        encode_llm_config as _encode_llm_config,
        encode_llm_config_from_dict as _encode_llm_config_from_dict,
        llm_config_to_kwargs as _llm_config_to_kwargs,
        model_kwargs_from_engine,
        provider_settings as _provider_settings,
        redact_model_text,
        resolve_backend_engine as _a23_resolve_backend_engine,
        table_model_kwargs as _ai_adjust_model_kwargs,
    )
except ImportError as exc:
    raise ImportError("The application requires backend.llm_gateway. Check the module and its dependencies.") from exc

# Compatibility attributes for existing main.py imports.
LLM_CONFIG_PREFIX = _gateway.LLM_CONFIG_PREFIX
_clean_llm_text = _gateway.clean_llm_text
_default_llm_values = _gateway.default_llm_values
_normalize_provider_name = _gateway.normalize_provider_name

from backend.embedded import excel_backend as _excel_backend
from backend.embedded import docx_backend as _docx_backend
from backend.embedded import pdf_backend as _pdf_backend

# Keep historical prefixed module globals visible from ``main``. This preserves
# direct imports such as ``from main import excel_parse_llm_json`` and import-*
# behavior while the actual implementations live in separate modules.
for _compat_module, _compat_prefix in (
    (_excel_backend, "excel_"),
    (_docx_backend, "docx_"),
    (_pdf_backend, "pdf_"),
):
    for _compat_name in dir(_compat_module):
        if _compat_name.startswith(_compat_prefix):
            globals()[_compat_name] = getattr(_compat_module, _compat_name)
del _compat_module, _compat_prefix, _compat_name


class _EmbeddedBackendAdapter:
    """Expose a prefixed specialized module through its historical unprefixed API."""

    def __init__(self, module, prefix: str):
        object.__setattr__(self, "_module", module)
        object.__setattr__(self, "_prefix", prefix)

    def __getattr__(self, name):
        key = f"{object.__getattribute__(self, '_prefix')}_{name}"
        module = object.__getattribute__(self, "_module")
        try:
            return getattr(module, key)
        except AttributeError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name, value):
        if name in {"_module", "_prefix"}:
            object.__setattr__(self, name, value)
            return
        key = f"{object.__getattribute__(self, '_prefix')}_{name}"
        setattr(object.__getattribute__(self, "_module"), key, value)
        globals()[key] = value


main_excel = _EmbeddedBackendAdapter(_excel_backend, "excel")
main_docx = _EmbeddedBackendAdapter(_docx_backend, "docx")
main_pdf = _EmbeddedBackendAdapter(_pdf_backend, "pdf")
excel_app = _excel_backend.excel_app
docx_app = _docx_backend.docx_app
pdf_app = _pdf_backend.pdf_app
MAIN_PDF_IMPORT_ERROR = None


def __getattr__(name):
    """Preserve legacy access to ``main.excel_*`` / ``docx_*`` / ``pdf_*`` names."""
    if name.startswith("excel_"):
        return getattr(_excel_backend, name)
    if name.startswith("docx_"):
        return getattr(_docx_backend, name)
    if name.startswith("pdf_"):
        return getattr(_pdf_backend, name)
    raise AttributeError(name)


def __dir__():
    return sorted(globals())

# ==================== UNIFIED PUBLIC ROUTER ====================
from fastapi import UploadFile, File, Form, Depends, BackgroundTasks, HTTPException, Body, Request, Response, Query
import anyio
from backend import batch_history, duplicate_retention, layout, model_usage, result_exports, storage_cleanup, usage_reports
from backend.api_security import EXPORT_SUMMARY_HEADER, LOCAL_SESSION_COOKIE, LOCAL_SESSION_PATH, JsonDepth, create_app
from backend.database import BatchResult
from backend.file_storage import (
    download_history_file, history_dir as _history_base_dir, history_files, history_path,
    safe_filename, store_sources, stored_history_path, validate_upload, queue_parse, TEMPLATE_TYPES, max_batch_files,
)
from backend.local_config import PROJECT_ROOT, delete_model_settings, save_provider
from backend.model_endpoint import ModelRequestError, model_http_client, validate_base_url
from backend.parser import DocumentReadError, read_text_file
from backend.template_matching import detail_rows, parse_mapping
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from pathlib import Path
from collections import Counter
from contextlib import asynccontextmanager
from copy import copy
from itertools import groupby
import os
import ntpath
import json
import re
import uuid
import html
import httpx
from html.parser import HTMLParser
import openpyxl
import docx
from backend.excel_template import MAX_ROW, ROW_LIMIT, write_value


def _maintain_records():
    storage_cleanup.recover_interrupted()
    duplicate_retention.maintain()
    usage_reports.maintain()


async def _daily_cleanup():
    while True:
        await anyio.sleep(24 * 60 * 60)
        await run_in_threadpool(_maintain_records)


@asynccontextmanager
async def _lifespan(app):
    from backend import database

    database.service_started()
    try:
        await run_in_threadpool(batch_history.maintain_history)
        await run_in_threadpool(_maintain_records)
        async with anyio.create_task_group() as group:
            group.start_soon(_daily_cleanup)
            try:
                yield
            finally:
                group.cancel_scope.cancel()
    finally:
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(database.service_stopped)


app = create_app(title="Smart Document Extraction", local_sessions=True, lifespan=_lifespan)


# ==================== A23 系统学习中心 V1（增量模块） ====================
# 失败时不影响原有提取系统；没有启用学习增强时 user_requirement 保持原值。
try:
    from backend.learning.router import router as a23_learning_router, learning_service as a23_learning_service
    app.include_router(a23_learning_router)
    A23_LEARNING_IMPORT_ERROR = None
except Exception as _a23_learning_exc:
    a23_learning_service = None
    A23_LEARNING_IMPORT_ERROR = str(_a23_learning_exc)
# ========================================================================


@app.get("/health")
async def health_check():
    return {"status": "healthy", "module": "unified", "learning_center_loaded": a23_learning_service is not None}


def _legacy_primary_parser(primary):
    def parse(file_path: str, engine: str = "DeepSeek", user_requirement: str = ""):
        # Preserve the existing parser choice for requests with an explicit model configuration.
        if _decode_llm_config(engine):
            raise RuntimeError("Using the supplied OpenAI-compatible settings instead of the legacy parser.")
        return primary(file_path, engine=engine, user_requirement=user_requirement)
    return parse


for _backend in (main_excel, main_docx, main_pdf):
    _backend._primary_analyze_document = _legacy_primary_parser(_backend._primary_analyze_document)
del _backend


def _is_filesystem_path(value):
    return value.startswith(("/", "\\")) or ntpath.isabs(value)


def _public_model_name(config):
    model = config["model"]
    return "" if _is_filesystem_path(model) else redact_model_text(model, config)


def _config_status():
    active, configs = _provider_settings()
    if not active:
        return {"exists": False, "model_ready": False, "config": {}}
    public = {}
    for name, cfg in configs.items():
        if _is_filesystem_path(name):
            raise HTTPException(400, "The provider ID cannot be a file path.")
        base = validate_base_url(cfg["base_url"], cfg["provider_type"])
        model = _public_model_name(cfg)
        public[name] = {
            "provider_type": cfg["provider_type"], "provider": name, "base_url": base,
            "model": model, "llm_model": model, "has_api_key": bool(cfg.get("api_key")),
            "label": A23_PROVIDER_LABELS.get(name, name),
        }
    ready = bool(active['model'] and (active['provider_type'] == 'local' or active.get('api_key')))
    return {"exists": True, "model_ready": ready,
            "config": {**public[active["provider"]], "provider_configs": public, "available_providers": list(public)}}


def _request_model_config(payload):
    active, _ = _provider_settings()
    using_active = not (payload.get("provider") or payload.get("provider_type"))
    config = dict(active) if using_active else {}
    # An explicit destination must go through the gateway's origin/key matching.
    config.pop("api_key", None)
    config.update(payload)
    if payload.get("model") and not payload.get("llm_model"):
        config["llm_model"] = payload["model"]
    kwargs = _llm_config_to_kwargs(config)
    if _is_filesystem_path(kwargs["provider"]):
        raise HTTPException(400, "The provider ID cannot be a file path.")
    return kwargs


@app.post("/llm/test")
def test_llm_connection(payload: dict = Body(...)):
    config = _request_model_config(payload)
    url = _chat_completions_url(config["base_url"], config["provider_type"])
    if not config["api_key"]:
        return {"ok": False, "error": "Enter the API key for this cloud service."}
    body = {"model": config["model"], "messages": [{"role": "user", "content": "请只回复 OK"}],
            "temperature": 0, "max_tokens": 32, "stream": False}
    try:
        with model_http_client(probe=True) as client:
            response = client.post(url, json=body, headers={"Authorization": "Bearer " + config["api_key"]})
        if not response.is_success:
            return {"ok": False, "status_code": response.status_code, "error": "The model service request failed."}
        reply = response.json()["choices"][0]["message"]["content"]
        if not isinstance(reply, str) or not reply.strip():
            return {"ok": False, "error": "The model service did not return a valid reply."}
    except ModelRequestError as exc:
        return {"ok": False, "error": str(exc), "error_category": exc.category}
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        return {"ok": False, "error": "Connection failed or the model service returned an invalid response."}
    return {"ok": True, "provider_type": config["provider_type"], "provider": config["provider"],
            "model": _public_model_name(config)}


@app.get("/")
@app.get("/index.html")
async def serve_index_page():
    """Serve the front-end from the same FastAPI origin, so /llm/test and uploads use the right host."""
    from backend import editor_settings
    index_path = PROJECT_ROOT / "demo.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Missing demo.html. Place it in the same directory as main.py.")
    marker = editor_settings.policy_marker()
    if marker != editor_settings.DEFAULT_MARKER:
        page = await run_in_threadpool(index_path.read_bytes)
        if editor_settings.DEFAULT_MARKER in page:
            return Response(page.replace(editor_settings.DEFAULT_MARKER, marker, 1), media_type="text/html",
                            headers={"Cache-Control": "private, no-store"})
    return FileResponse(str(index_path), media_type="text/html")


@app.get("/favicon.ico")
async def serve_favicon():
    raise HTTPException(status_code=404, detail="favicon not configured")


@app.get(LOCAL_SESSION_PATH)
async def establish_local_session(request: Request, response: Response):
    # Authentication is independent of model configuration. The status route reports configuration errors.
    try:
        ready = _config_status()["model_ready"]
    except Exception:
        ready = False
    response.set_cookie(LOCAL_SESSION_COOKIE, request.state.local_session_credential,
                        httponly=True, samesite="strict", path="/")
    return {"session_established": True, "model_ready": ready}


@app.get("/llm/config/status")
async def get_llm_config_status():
    return _config_status()


@app.post("/llm/config/save")
async def save_llm_config(payload: dict = Body(...)):
    config = _request_model_config(payload)
    if not config["api_key"]:
        raise HTTPException(400, "Enter the API key for this cloud service.")
    save_provider(config)
    return {"ok": True, "message": "Model settings saved.", **_config_status()}


@app.delete("/llm/config")
async def delete_llm_config():
    return {"ok": True, "deleted": delete_model_settings()}


def _lower_filename(filename: str) -> str:
    return str(filename or "").strip().lower()


def is_docx(filename: str) -> bool:
    return _lower_filename(filename).endswith(".docx")


def is_pdf(filename: str) -> bool:
    return _lower_filename(filename).endswith(".pdf")


def use_main_docx(template_file: UploadFile | None) -> bool:
    return bool(template_file and is_docx(template_file.filename))


def use_main_pdf(template_file: UploadFile | None) -> bool:
    return bool(template_file and is_pdf(template_file.filename))


def _require_main_pdf():
    if main_pdf is None:
        raise HTTPException(status_code=500, detail="The PDF module is unavailable.")
    return main_pdf


def _task_source_filename(task_id: str, db: Session) -> str:
    task = db.query(main_excel.ParseTask).filter(main_excel.ParseTask.task_id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    return str(getattr(task, "file_name", "") or getattr(task, "file_path", "") or "")


def _backend_for_single_parse(task_id: str, template_file: UploadFile | None, db: Session):
    return _backend_for_source(_task_source_filename(task_id, db), template_file)


def _backend_for_source(source_name: str, template_file: UploadFile | None):
    if use_main_docx(template_file) or (is_docx(source_name) and not use_main_pdf(template_file)):
        return main_docx
    if use_main_pdf(template_file) or is_pdf(source_name):
        return _require_main_pdf()
    return main_excel


def _queue_batch(background_tasks, sources, template_file, template_path, engine, requirement, sheet_name="",
                 source_sheets=None):
    # Mixed batches and retries must always use the same source-specific worker.
    readers = main_docx.parse_background_tasks(background_tasks, template_path, sheet_name)
    for task_id, name, path in sources:
        worker = _backend_for_source(name, template_file).background_parse_task
        with layout.capture((source_sheets or {}).get(task_id, "")):
            queue_parse(readers, worker, task_id, path, engine, requirement, template_path, sheet_name)


def _batch_requirement(requirement, names):
    if a23_learning_service is not None:
        try:
            return a23_learning_service.enhance_requirement(requirement, source_name=" ".join(names))
        except Exception:
            pass
    return requirement


def normalize_label(text) -> str:
    """Normalize DOCX table labels for the unified router."""
    try:
        return main_excel.normalize_label(text)
    except Exception:
        if text is None:
            return ""
        value = str(text).strip().lower().replace("\n", "").replace("\r", "")
        value = re.sub(r"\s+", "", value)
        value = re.sub(r"[()（）\[\]【】{}<>《》'\"`·,，。:：;；/\\|_\-]", "", value)
        return value




def _normalize_task_ids_value(value) -> list[str]:
    """Normalize old front-end task_ids payload/query into a stable list."""
    from backend.api_security import checked_task_ids
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = value
    else:
        raw_items = []

    out = []
    seen = set()
    for item in raw_items:
        task_id = str(item or "").strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        out.append(task_id)
    return checked_task_ids(out)


def _find_batch_id_by_task_ids(db: Session, task_ids_value) -> str:
    """Find the saved Excel batch_id for legacy /export/excel/batch?task_ids=... calls."""
    task_ids = _normalize_task_ids_value(task_ids_value)
    if not task_ids:
        return ""

    try:
        rows = db.query(BatchResult.batch_id, BatchResult.task_ids_json).order_by(BatchResult.updated_at.desc()).all()
    except Exception:
        return ""

    target_set = set(task_ids)
    for row in rows:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        try:
            saved_ids = _normalize_task_ids_value(json.loads(mapping["task_ids_json"] or "[]"))
        except Exception:
            saved_ids = []
        if saved_ids and set(saved_ids) == target_set:
            return str(mapping["batch_id"] or "").strip()
    return ""


HISTORY_FILE_DIR = str(_history_base_dir())


def _history_file_entry(file_path: Path) -> dict:
    stat = file_path.stat()
    return {
        "name": file_path.name,
        "filename": file_path.name,
        "size": stat.st_size,
        "size_bytes": stat.st_size,
        "mtime": stat.st_mtime,
    }


def _list_history_files() -> list[dict]:
    files = [_history_file_entry(path) for path in history_files()]
    files.sort(key=lambda x: x.get("mtime", 0), reverse=True)
    return files


def _resolve_history_file(filename: str) -> Path:
    return history_path(filename, existing=True)


def _html_escape(value) -> str:
    return html.escape(str(value or ""), quote=True)



UNNECESSARY_EXPORT_TITLES = {"智能提取结果", "批量智能提取结果", "批量提取结果"}


def _normalize_export_title_text(value) -> str:
    return re.sub(r"\s+", "", str(value or "").replace("\u00a0", ""))


def _is_unnecessary_export_title(value) -> bool:
    normalized = _normalize_export_title_text(value)
    return normalized in {_normalize_export_title_text(item) for item in UNNECESSARY_EXPORT_TITLES}


def _remove_unnecessary_docx_titles(document) -> None:
    """Remove generated top titles such as 智能提取结果 from DOCX exports."""
    try:
        paragraphs = list(document.paragraphs)
    except Exception:
        return
    for paragraph in paragraphs:
        try:
            if not _is_unnecessary_export_title(paragraph.text):
                continue
            element = paragraph._element
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
        except Exception:
            continue


def _run_to_html(run) -> str:
    text = _html_escape(getattr(run, "text", "")).replace("\n", "<br>")
    if not text:
        return ""

    styles = []
    try:
        if run.font.size:
            styles.append(f"font-size:{run.font.size.pt:.1f}pt")
    except Exception:
        pass
    try:
        if run.font.name:
            styles.append(f"font-family:{_html_escape(run.font.name)}")
    except Exception:
        pass

    if getattr(run, "bold", False):
        text = f"<strong>{text}</strong>"
    if getattr(run, "italic", False):
        text = f"<em>{text}</em>"
    if getattr(run, "underline", False):
        text = f"<u>{text}</u>"

    if styles:
        text = f'<span style="{";".join(styles)}">{text}</span>'
    return text


def _paragraph_alignment_style(paragraph) -> str:
    try:
        align = paragraph.alignment
        if align is None:
            return ""
        name = str(align).lower()
        if "center" in name:
            return ' style="text-align:center"'
        if "right" in name:
            return ' style="text-align:right"'
        if "justify" in name or "distribute" in name:
            return ' style="text-align:justify"'
    except Exception:
        pass
    return ""


def _paragraph_tag(paragraph) -> str:
    try:
        style_name = str(getattr(paragraph.style, "name", "") or "").lower()
    except Exception:
        style_name = ""
    text = str(getattr(paragraph, "text", "") or "").strip()
    if "heading 1" in style_name or "标题 1" in style_name or "title" == style_name:
        return "h1"
    if "heading 2" in style_name or "标题 2" in style_name:
        return "h2"
    if text and len(text) <= 40 and (style_name == "title" or text.endswith("报告") or text.endswith("方案")):
        return "h1"
    return "p"


def _paragraph_to_editable_html(para) -> str:
    inner = "".join(_run_to_html(run) for run in para.runs) or _html_escape(para.text)
    if not str(inner).strip():
        inner = "<br>"
    tag = _paragraph_tag(para)
    return f"<{tag}{_paragraph_alignment_style(para)}>{inner}</{tag}>"


def _table_to_editable_html(table) -> str:
    """Convert one DOCX table to editable HTML without moving it out of document order."""
    rows_html = []
    for row in table.rows:
        cells = []
        for cell in row.cells:
            cell_parts = []
            for para in cell.paragraphs:
                text = "".join(_run_to_html(run) for run in para.runs) or _html_escape(para.text)
                cell_parts.append(f"<p>{text or '<br>'}</p>")
            cells.append(f"<td>{''.join(cell_parts) or '<br>'}</td>")
        rows_html.append(f"<tr>{''.join(cells)}</tr>")
    # Do not force width:100% here. Word tables may be narrower than the page.
    return (
        '<table class="docx-preview-table" border="1" cellspacing="0" cellpadding="6" '
        'style="border-collapse:collapse;margin:12px 0">'
        f"{''.join(rows_html)}</table>"
    )


def _iter_docx_body_blocks(document):
    """Yield DOCX paragraphs and tables in their real body order.

    document.paragraphs followed by document.tables loses the original order and makes
    preview pages differ from the exported Word file. This iterator walks the XML body
    and yields each Paragraph/Table where it appears in the document.
    """
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    body = document.element.body
    for child in body.iterchildren():
        tag = str(getattr(child, "tag", ""))
        if tag.endswith('}p'):
            yield Paragraph(child, document)
        elif tag.endswith('}tbl'):
            yield Table(child, document)


def _docx_to_editable_html(file_path: Path) -> str:
    from backend import editor_html, file_storage, word_template
    file_storage.validate_office_archive(file_path, ".docx")
    try:
        with file_path.open("rb") as stream:
            doc = docx.Document(stream)
    except Exception:
        raise HTTPException(422, word_template.UNREADABLE) from None
    parts = []

    for block in _iter_docx_body_blocks(doc):
        if hasattr(block, "rows"):
            parts.append(_table_to_editable_html(block))
        else:
            if _is_unnecessary_export_title(getattr(block, "text", "")):
                continue
            parts.append(_paragraph_to_editable_html(block))

    return editor_html.fragment("\n".join(parts)) or "<p><br></p>"

def _openpyxl_color_to_css(color) -> str:
    if not color:
        return ""
    try:
        if color.type == "rgb" and color.rgb:
            rgb = str(color.rgb).strip()
            if len(rgb) == 8:
                rgb = rgb[-6:]
            if re.fullmatch(r"[0-9A-Fa-f]{6}", rgb):
                return f"#{rgb.upper()}"
    except Exception:
        return ""
    return ""


def _format_pt_size(value) -> str:
    try:
        size = float(value)
        if size.is_integer():
            return str(int(size))
        return f"{size:g}"
    except Exception:
        return str(value or "").strip()


def _xlsx_cell_style_to_css(cell) -> str:
    styles = []
    try:
        font = cell.font
        if font is not None:
            if font.name:
                styles.append(f"font-family:{html.escape(str(font.name), quote=True)}")
            if font.sz:
                styles.append(f"font-size:{_format_pt_size(font.sz)}pt")
            if font.bold:
                styles.append("font-weight:700")
            else:
                styles.append("font-weight:400")
            if font.italic:
                styles.append("font-style:italic")
            if font.underline:
                styles.append("text-decoration:underline")
            color_css = _openpyxl_color_to_css(getattr(font, "color", None))
            if color_css:
                styles.append(f"color:{color_css}")
    except Exception:
        pass

    try:
        alignment = cell.alignment
        horizontal = str(getattr(alignment, "horizontal", "") or "").lower()
        align_map = {
            "center": "center",
            "left": "left",
            "right": "right",
            "justify": "justify",
            "distributed": "justify",
            "centercontinuous": "center",
        }
        if horizontal in align_map:
            styles.append(f"text-align:{align_map[horizontal]}")
        if getattr(alignment, "wrap_text", False):
            styles.append("white-space:normal")
    except Exception:
        pass

    try:
        fill = cell.fill
        fill_type = str(getattr(fill, "fill_type", "") or "")
        if fill_type and fill_type.lower() != "none":
            fill_color = _openpyxl_color_to_css(getattr(fill, "fgColor", None))
            if fill_color and fill_color.upper() not in {"#000000", "#FFFFFF"}:
                styles.append(f"background-color:{fill_color}")
    except Exception:
        pass

    return ";".join(styles)


def _xlsx_cell_display_text(cell) -> str:
    value = cell.value
    if value is None:
        return ""
    return str(value)


EXCEL_SOURCE_PREVIEW_ROWS = int(os.getenv("EXCEL_SOURCE_PREVIEW_ROWS", "0"))
EXCEL_SOURCE_PREVIEW_COLS = int(os.getenv("EXCEL_SOURCE_PREVIEW_COLS", "0"))


def _xlsx_to_editable_html_payload(file_path: Path, sheet_name: str = "") -> dict:
    """Return editable XLSX HTML plus explicit preview metadata.

    The browser editor intentionally renders only a bounded slice by default,
    because loading very large workbooks into contenteditable HTML can freeze
    the page.  The important part is that callers must know whether the HTML is
    only a preview, so they can block saving that partial HTML as a full file.
    """
    from backend import editor_html, file_storage
    file_storage.validate_office_archive(file_path, ".xlsx")
    # Keep the original coordinates and formulas on the implicit first sheet too.
    wb = _excel_backend.excel_open_template_workbook(file_path)
    try:
        ws = _excel_backend._template_worksheet(wb, sheet_name)
        rows_html = []
        total_rows = ws.max_row or 0
        total_cols = ws.max_column or 0
        max_rows = min(total_rows, EXCEL_SOURCE_PREVIEW_ROWS) if EXCEL_SOURCE_PREVIEW_ROWS > 0 else total_rows
        max_cols = min(total_cols, EXCEL_SOURCE_PREVIEW_COLS) if EXCEL_SOURCE_PREVIEW_COLS > 0 else total_cols
        editor_html.check_size(max_rows, max_cols)

        for row in ws.iter_rows(min_row=1, max_row=max_rows, max_col=max_cols):
            cells = []
            for cell in row:
                value_text = _xlsx_cell_display_text(cell)
                style_text = _html_escape(editor_html.style(html.unescape(_xlsx_cell_style_to_css(cell))))
                style_attr = f' style="{style_text}"' if style_text else ""
                tag = "td"
                cells.append(f"<{tag}{style_attr}>{_html_escape(value_text)}</{tag}>")
            rows_html.append(f"<tr>{''.join(cells)}</tr>")

        preview_limited = max_rows < total_rows or max_cols < total_cols
        preview_note = ""
        if preview_limited:
            preview_note = (
                f'<p style="color:#8a6d3b;background:#fff8e1;padding:8px 12px;border-radius:8px;">'
                f'This preview only shows the first {max_rows} rows and {max_cols} columns. It cannot be saved as a complete file. '
                'Export or download the full results, or set EXCEL_SOURCE_PREVIEW_ROWS=0 and EXCEL_SOURCE_PREVIEW_COLS=0 '
                'and reload the full table before editing and saving.'
                f'</p>'
            )

        if rows_html:
            table = f'<table border="1" cellspacing="0" cellpadding="6" style="border-collapse:collapse;width:100%;margin:12px 0">{"".join(rows_html)}</table>'
            html_text = f"<h1><strong>{_html_escape(file_path.name)}</strong></h1>\n{preview_note}{table}"
        else:
            html_text = f"<h1>{_html_escape(file_path.name)}</h1><p>The table is empty.</p>"

        return {
            "html": html_text,
            "preview_limited": preview_limited,
            "preview_rows": max_rows,
            "preview_cols": max_cols,
            "total_rows": total_rows,
            "total_cols": total_cols,
            "sheet_name": ws.title,
            "sheet_count": len(wb.sheetnames),
        }
    finally:
        wb.close()




def _plain_or_html_file_to_editable_html(file_path: Path) -> str:
    from backend import editor_html
    try:
        text = read_text_file(file_path)
    except DocumentReadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if "<html" in text.lower() or "<body" in text.lower():
        match = re.search(r"<body[^>]*>(.*?)</body>", text, flags=re.I | re.S)
        return editor_html.fragment(match.group(1).strip() if match else text)
    paragraphs = [_html_escape(line) for line in text.splitlines()]
    return "\n".join(f"<p>{line or '<br>'}</p>" for line in paragraphs) or "<p><br></p>"


def _edited_filename(source_filename: str, extension: str) -> str:
    source_stem = Path(source_filename or "Extraction_Results").stem
    safe_stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", source_stem).strip("_") or "Extraction_Results"
    return f"Edited_{safe_stem}_{uuid.uuid4().hex[:8]}.{extension}"


def _history_output_filename(source_filename: str = "") -> str:
    return _edited_filename(source_filename, "doc")


def _wrap_word_compatible_html(body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Edited Document</title>
  <style>
    body {{ font-family: SimSun, "Microsoft YaHei", sans-serif; font-size: 16px; line-height: 1.8; }}
    h1, h2, h3 {{ font-weight: 700; line-height: 1.35; }}
    p {{ margin: 0 0 0.7em; }}
    table {{ border-collapse: collapse; width: 100%; margin: 12px 0; }}
    td, th {{ border: 1px solid #d0d4da; padding: 6px 8px; vertical-align: top; }}
  </style>
</head>
<body>{body_html or '<p><br></p>'}</body>
</html>"""

@app.get("/test_file")
@app.get("/test_file/")
async def list_test_files():
    files = _list_history_files()
    total_size = sum(item["size"] for item in files)
    return {
        "directory": _history_base_dir().name,
        "count": len(files),
        "total_size": total_size,
        "files": files,
        "items": files,
    }


@app.get("/storage/preview")
def preview_storage(response: Response, db: Session = Depends(main_excel.get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return storage_cleanup.preview(db)


@app.post("/storage/vacuum")
def vacuum_storage(request: Request, response: Response, payload: object = Body(None),
                   db: Session = Depends(main_excel.get_db)):
    from backend import database_maintenance
    response.headers["Cache-Control"] = "private, no-store"
    if request.query_params or payload not in (None, {}):
        raise HTTPException(400, "Database maintenance does not accept parameters.")
    vacuum = database_maintenance.vacuum(db)
    return {**database_maintenance.preview_after_vacuum(db), "vacuum": vacuum}


@app.post("/storage/cleanup")
def clean_storage(payload: dict = Body(...), db: Session = Depends(main_excel.get_db)):
    # The server owns candidate selection. Never treat a client value as a path.
    if set(payload) != {"token"} or not isinstance(payload["token"], str):
        raise HTTPException(400, "Provide only the cleanup preview token.")
    return storage_cleanup.cleanup(db, payload["token"])


@app.delete("/test_file/{filename}")
def delete_test_file(filename: str, db: Session = Depends(main_excel.get_db)):
    return storage_cleanup.delete_history(db, filename)


@app.post("/test_file/delete")
def delete_test_file_fallback(payload: dict = Body(...), db: Session = Depends(main_excel.get_db)):
    filename = payload.get("filename") or payload.get("name") or payload.get("file_name")
    if not isinstance(filename, str) or not filename:
        raise HTTPException(400, "Invalid file name.")
    return delete_test_file(filename=filename, db=db)


@app.delete("/test_file")
@app.delete("/test_file/")
@app.post("/test_file/clear")
def clear_test_files(db: Session = Depends(main_excel.get_db)):
    return storage_cleanup.delete_history(db)




def _route_effective_model(
    legacy_model: str = "DeepSeek",
    provider_type: str = "",
    provider: str = "",
    llm_model: str = "",
    base_url: str = "",
    api_key: str = "",
) -> str:
    """Use form settings first, then the active server configuration."""
    if any(str(v or "").strip() for v in [provider_type, provider, llm_model, base_url, api_key]):
        return _encode_llm_config(
            legacy_model=legacy_model,
            provider_type=provider_type,
            provider=provider,
            llm_model=llm_model,
            base_url=base_url,
            api_key=api_key,
        )

    if _decode_llm_config(legacy_model):
        return _a23_resolve_backend_engine(legacy_model)
    saved, _ = _provider_settings()
    if saved and saved.get("provider") and saved.get("base_url") and saved.get("model"):
        return _encode_llm_config_from_dict(saved, legacy_model=legacy_model)

    return str(legacy_model or "DeepSeek")


@app.post("/upload")
async def upload_file(file: UploadFile = File(...), db: Session = Depends(main_excel.get_db)):
    return await main_excel.upload_file(file=file, db=db)


@app.post("/autofill/sheets")
def list_template_sheets(template_file: UploadFile = File(...)):
    """Offer a worksheet choice before any source upload or model request."""
    info = main_excel.template_sheet_info(template_file)
    result = {"sheets": [s["name"] for s in info],
              "sheet_name": next((s["name"] for s in info if s["state"] == "visible"), "")}
    if any(s["state"] != "visible" for s in info):
        result["sheet_info"] = info
    return result


@app.post("/source/sheets")
def list_source_sheets(file: UploadFile = File(...)):
    """Read only worksheet names and visibility. Do not create a task or save the upload."""
    return {"sheet_info": main_excel.source_sheet_info(file)}


_INVALID_SHEETS = "Invalid source worksheet selection. Check the selected files and try again."
_UNKNOWN_SHEET = "The selected worksheet was not found in the source workbook. Select a worksheet and try again."


def _check_source_sheet(upload, name):
    if not isinstance(name, str) or len(name) > 255:
        raise HTTPException(400, _INVALID_SHEETS)
    if name:
        if Path(upload.filename or "").suffix.lower() != ".xlsx":
            raise HTTPException(400, _INVALID_SHEETS)
        if not any(s["name"] == name for s in main_excel.source_sheet_info(upload)):
            raise HTTPException(400, _UNKNOWN_SHEET)


def _source_choices(files, raw):
    if not raw:
        return [""] * len(files)
    try:
        encoded = raw.encode("utf-8")
        if len(encoded) > 262144:
            raise ValueError
        JsonDepth().feed(encoded)
        choices = json.loads(raw)
    except (ValueError, RecursionError):
        choices = None
    if not isinstance(choices, list) or len(choices) != len(files) or len(files) > max_batch_files():
        raise HTTPException(400, _INVALID_SHEETS)
    for upload, name in zip(files, choices):
        _check_source_sheet(upload, name)
    return choices


def _check_uploaded_sheet(path, filename, name):
    try:
        with stored_history_path(path).open("rb") as stream:
            _check_source_sheet(UploadFile(stream, filename=filename), name)
    except OSError:
        raise HTTPException(400, "Could not read the source file. Check the file and upload it again.") from None


async def _validate_parse_sheet(template_file, sheet_name):
    if not sheet_name:
        return
    if not template_file or Path(template_file.filename or "").suffix.lower() != ".xlsx":
        raise HTTPException(400, "A worksheet can only be selected for an Excel template.")
    sheets = await run_in_threadpool(main_excel.template_sheet_names, template_file)
    if sheet_name not in sheets:
        raise HTTPException(400, "The selected worksheet was not found in the Excel template. Select a worksheet and try again.")


@app.post("/llm/parse")
async def parse_document(
    background_tasks: BackgroundTasks,
    task_id: str = Form(...),
    model: str = Form(""),
    user_requirement: str = Form(...),
    template_file: UploadFile = File(None),
    sheet_name: str = Form(""),
    source_sheet_name: str = Form(""),
    provider_type: str = Form(""),
    provider: str = Form(""),
    llm_model: str = Form(""),
    base_url: str = Form(""),
    api_key: str = Form(""),
    db: Session = Depends(main_excel.get_db),
):
    await _validate_parse_sheet(template_file, sheet_name)
    if source_sheet_name:
        task = db.get(main_excel.ParseTask, task_id)
        if not task:
            raise HTTPException(404, "Task not found.")
        await run_in_threadpool(_check_uploaded_sheet, task.file_path, task.file_name, source_sheet_name)
    # A23 系统学习：仅在学习中心开启后增强提示词；关闭或异常时完全沿用原 user_requirement。
    if a23_learning_service is not None:
        try:
            _a23_learning_task = db.query(main_excel.ParseTask).filter(main_excel.ParseTask.task_id == task_id).first()
            if _a23_learning_task and getattr(_a23_learning_task, "file_path", None):
                with layout.capture(source_sheet_name):
                    user_requirement = a23_learning_service.enhance_requirement(
                        user_requirement,
                        source_path=str(stored_history_path(_a23_learning_task.file_path)),
                        source_name=getattr(_a23_learning_task, "file_name", ""),
                    )
        except Exception:
            pass
    effective_model = _route_effective_model(
        legacy_model=model,
        provider_type=provider_type,
        provider=provider,
        llm_model=llm_model,
        base_url=base_url,
        api_key=api_key,
    )
    backend = _backend_for_single_parse(task_id, template_file, db)
    with layout.capture(source_sheet_name):
        return await backend.parse_document(
            background_tasks=background_tasks, task_id=task_id, model=effective_model,
            user_requirement=user_requirement, template_file=template_file, sheet_name=sheet_name, db=db,
        )


@app.post("/llm/parse/batch")
async def batch_parse_documents(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    model: str = Form(""),
    user_requirement: str = Form("请智能提取文档中的核心实体要素"),
    template_file: UploadFile = File(None),
    sheet_name: str = Form(""),
    source_sheets: str = Form(""),
    provider_type: str = Form(""),
    provider: str = Form(""),
    llm_model: str = Form(""),
    base_url: str = Form(""),
    api_key: str = Form(""),
    mode: str = Form("pro"),
    db: Session = Depends(main_excel.get_db),
):
    await _validate_parse_sheet(template_file, sheet_name)
    choices = await run_in_threadpool(_source_choices, files, source_sheets)
    requirement = _batch_requirement(user_requirement, [file.filename or "" for file in files])
    effective_model = _route_effective_model(
        legacy_model=model,
        provider_type=provider_type,
        provider=provider,
        llm_model=llm_model,
        base_url=base_url,
        api_key=api_key,
    )
    if len(files) == 1:
        backend = _backend_for_source(files[0].filename, template_file)
        with layout.capture(choices[0]):
            return await backend.batch_parse_documents(
                background_tasks=background_tasks, files=files, model=effective_model,
                user_requirement=requirement, template_file=template_file, db=db, sheet_name=sheet_name,
            )
    engine = _a23_resolve_backend_engine(effective_model)
    with store_sources(files, template_file) as (sources, shared_template_path):
        selected = {source[0]: choice for source, choice in zip(sources, choices) if choice}
        _queue_batch(background_tasks, sources, template_file, shared_template_path, engine, requirement,
                     sheet_name, selected)
        # Save the original instructions only, never model configuration or extra learned context.
        original = redact_model_text(user_requirement, model_kwargs_from_engine(engine))
        batch_id = batch_history.register(
            db, sources, "simple" if mode == "simple" else "pro",
            safe_filename(template_file.filename) if template_file else "", original, sheet_name=sheet_name,
            source_sheets=selected,
        )
    tasks = [{"task_id": task_id, "filename": name, "status": "queued"} for task_id, name, _ in sources]
    background_tasks.add_task(batch_history.release_requirement, batch_id, [job["task_id"] for job in tasks])
    return {"message": f"Files received and queued for processing: {len(tasks)}.",
            "batch_id": batch_id, "tasks": tasks, "recoverable": True, "sheet_name": sheet_name}


@app.get("/tasks")
def list_tasks(response: Response, limit: int = Query(20, ge=1, le=100),
               offset: int = Query(0, ge=0, le=2**63 - 1), status: str | None = Query(None),
               error_category: str | None = Query(None), q: str = Query(""),
               db: Session = Depends(main_excel.get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return batch_history.task_page(db, limit, offset, status, error_category, q)


@app.get("/usage/today")
def get_daily_usage(response: Response, db: Session = Depends(main_excel.get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return model_usage.today(db)


@app.get("/usage/history")
def get_usage_history(response: Response, days: int = Query(7), db: Session = Depends(main_excel.get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return usage_reports.history(db, days)


@app.get("/usage/export")
def export_usage(days: int = Query(7), output: str = Query("csv", alias="format"),
                 db: Session = Depends(main_excel.get_db)):
    if output not in ("json", "csv"):
        raise HTTPException(422, "Choose CSV or JSON for the usage export.")
    report = usage_reports.history(db, days)
    filename = f"usage-{report['start_date']}-{report['end_date']}.{output}"
    headers = {"Cache-Control": "private, no-store", "Content-Disposition": f'attachment; filename="{filename}"',
               "X-Content-Type-Options": "nosniff"}
    if output == "json":
        return JSONResponse(content=report, headers=headers)
    return Response(content=usage_reports.csv_bytes(report), media_type="text/csv", headers=headers)


@app.get("/batches")
def list_parse_batches(response: Response, limit: int = Query(20, ge=1, le=100),
                       offset: int = Query(0, ge=0), db: Session = Depends(main_excel.get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return batch_history.page(db, limit, offset)


@app.get("/batches/{batch_id}")
def get_parse_batch(batch_id: str, response: Response, db: Session = Depends(main_excel.get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return batch_history.detail(db, batch_id)


@app.delete("/batches/{batch_id}")
def remove_batch_history(batch_id: str, db: Session = Depends(main_excel.get_db)):
    """Forget a batch's recovery information. Leave files and task results intact."""
    return batch_history.remove(db, batch_id)


@app.post("/batches/{batch_id}/retry")
async def retry_parse_batch(batch_id: str, background_tasks: BackgroundTasks, task_ids: str = Form(""),
                            mode: str = Form(""), template_file: UploadFile = File(None),
                            sheet_name: str = Form(""),
                            db: Session = Depends(main_excel.get_db)):
    mode = mode if mode in {"simple", "pro"} else ""
    engine = _a23_resolve_backend_engine(_route_effective_model())
    with batch_history.prepare_retry(db, batch_id, task_ids, mode, template_file) as retry:
        sources, template_path, original, jobs = retry
        original_sheet = batch_history.sheet_name(jobs)
        if sheet_name and sheet_name != original_sheet:
            raise HTTPException(409, "Retry must use the original worksheet. Start a new extraction to change it.")
        await _validate_parse_sheet(template_file, original_sheet)
        requirement = _batch_requirement(original, [job["filename"] for job in jobs])
        selected = {job["task_id"]: job["source_sheet_name"] for job in jobs if job.get("source_sheet_name")}
        _queue_batch(background_tasks, sources, template_file, template_path, engine, requirement,
                     original_sheet, selected)
    background_tasks.add_task(batch_history.release_requirement, batch_id, [job["task_id"] for job in jobs])
    result = batch_history.detail(db, batch_id)
    db.rollback()  # Release the read connection before the background queue can wait.
    return result



def _a23_trace_confidence_metadata_prior(result_data: dict) -> dict:
    """Attach a conservative 0-100 provenance prior without changing parse/save logic.

    This is intentionally metadata-only and marked provisional. The front-end performs
    the final evidence-fusion assessment against the actually rendered source document,
    including natural-language DOCX/PDF paragraphs where a physical cell selector may
    not exist.
    """
    if not isinstance(result_data, dict):
        return result_data
    trace_items = result_data.get("trace_items")
    if not isinstance(trace_items, list):
        return result_data

    for item in trace_items:
        if not isinstance(item, dict):
            continue
        existing = item.get("trace_confidence")
        if isinstance(existing, dict) and existing.get("score") is not None:
            continue

        row_selector = str(item.get("source_row_selector") or item.get("source_row") or "").strip()
        cell_selector = str(item.get("source_selector") or "").strip()
        block_selector = str(item.get("source_block") or "").strip()
        evidence = str(item.get("quote") or item.get("search_text") or "").strip()
        page = item.get("source_page", item.get("page"))
        has_page = page is not None and str(page).strip() != ""
        try:
            raw_score = float(item.get("source_row_confidence") or 0)
        except Exception:
            raw_score = 0.0

        if row_selector and cell_selector:
            score, level, method, reason = 86, "high", "row_and_cell_selector", "Source row and location available"
        elif row_selector:
            score, level, method, reason = 68, "medium", "row_selector", "Source row available"
        elif cell_selector:
            score, level, method, reason = 64, "medium", "cell_selector", "Source location available"
        elif block_selector and has_page:
            score, level, method, reason = 62, "medium", "page_text_block", "Page number and text block location available"
        elif block_selector:
            score, level, method, reason = 58, "medium", "text_block", "Text block location available"
        elif evidence:
            score, level, method, reason = 34, "low", "text_evidence", "Text evidence only, pending comparison with source candidates"
        else:
            score, level, method, reason = 12, "low", "unlocated", "Missing location metadata"

        if raw_score >= 180:
            score += 8
        elif raw_score >= 140:
            score += 6
        elif raw_score >= 95:
            score += 4
        elif 0 < raw_score < 70 and row_selector:
            score -= 6
        score = max(0, min(100, int(round(score))))
        if score >= 80:
            level = "high"
        elif score >= 50:
            level = "medium"
        else:
            level = "low"

        item["trace_confidence"] = {
            "score": score,
            "level": level,
            "method": method,
            "reason": reason,
            "raw_score": raw_score if raw_score > 0 else None,
            "basis": "backend_metadata_prior",
            "provisional": True,
        }
    return result_data


@app.get("/task/{task_id}/result")
async def get_task_result(task_id: str, request: Request, response: Response, original: bool = False, db: Session = Depends(main_excel.get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    preview = request.headers.get("X-A23-Preview")
    if preview == "1":
        from backend import result_pages
        page = await run_in_threadpool(result_pages.response_page, db, task_id, original=original, automatic=True)
        if page is not None:
            return page
    result = await main_excel.get_task_result(task_id=task_id, db=db, original=original)
    if not isinstance(result, dict):
        return result
    if (preview in ("1", "full") and result.get("status") in ("parsed", "completed")
            and result.get("mode", "fields") == "fields" and isinstance(result.get("fields"), dict)):
        # JavaScript enumerates integer-like keys first. Both editors need the
        # stored field order for edits and review decisions to use the same row.
        result["columns"] = list(result["fields"])
    batch_history.add_task_observations(db, task_id, result)
    return _a23_trace_confidence_metadata_prior(result)


@app.get("/task/{task_id}/source/segment")
def get_source_segment(
    task_id: str, response: Response,
    sheet: int = Query(0, ge=0, le=65535),
    offset: int = Query(0, ge=0, le=1048575),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(main_excel.get_db),
):
    from backend import result_pages
    response.headers["Cache-Control"] = "private, no-store"
    path, filename, selection = result_pages.source_selection(db, task_id)
    db.rollback()  # Never hold a SQLite read lock during a workbook scan.
    source = stored_history_path(path)
    with storage_cleanup.active_temps(source), layout.capture(selection):
        try:
            return main_excel.source_segment(str(source), filename, offset=offset, limit=limit, sheet=sheet)
        except FileNotFoundError:
            raise HTTPException(404, "The source file is no longer available. Upload it again.") from None
        except OSError:
            raise HTTPException(422, "Could not read the Excel workbook. Check the file and upload it again.") from None


@app.get("/task/{task_id}/result/page")
def get_result_page(
    task_id: str, response: Response,
    offset: int = Query(0, ge=0, le=2**63 - 1),
    limit: int | None = Query(None, ge=1, le=200),
    version: int | None = Query(None, ge=0, le=2**63 - 1),
    original: bool = False, db: Session = Depends(main_excel.get_db),
):
    from backend import result_pages
    response.headers["Cache-Control"] = "private, no-store"
    return result_pages.response_page(db, task_id, offset=offset, limit=limit, version=version, original=original)


@app.post("/task/{task_id}/result/quality")
async def check_result_quality(task_id: str, request: Request, response: Response,
                               db: Session = Depends(main_excel.get_db, scope="function")):
    from backend import result_quality
    response.headers["Cache-Control"] = "private, no-store"
    try:
        payload = await result_quality.read_request(request)
        return await run_in_threadpool(result_quality.check, db, task_id, payload)
    except HTTPException as error:
        error.headers = {**(error.headers or {}), "Cache-Control": "private, no-store"}
        raise


@app.post("/results/duplicates")
async def check_duplicate_rows(request: Request, db: Session = Depends(main_excel.get_db)):
    from backend import batch_duplicates
    payload = await batch_duplicates.read_request(request)
    return await run_in_threadpool(batch_duplicates.check, db, payload)


@app.post("/results/duplicates/groups")
@app.post("/results/duplicates/detail")
@app.post("/results/duplicates/decide")
@app.post("/results/duplicates/export")
async def review_duplicate_rows(request: Request, db: Session = Depends(main_excel.get_db, scope="function")):
    from backend import batch_duplicates, duplicate_review
    payload = await batch_duplicates.read_request(request)
    action = request.scope["route"].path.rsplit("/", 1)[-1]
    return await run_in_threadpool(duplicate_review.handle, db, action, payload)


@app.post("/task/{task_id}/cancel")
async def cancel_task(task_id: str, db: Session = Depends(main_excel.get_db), queued_only: bool = False):
    return await main_excel.cancel_task(task_id=task_id, db=db, queued_only=queued_only)



@app.post("/save")
async def save_result(data: dict, db: Session = Depends(main_excel.get_db)):
    return await main_excel.save_result(data=data, db=db)


@app.post("/results/revisions")
async def revise_results(request: Request, response: Response, db: Session = Depends(main_excel.get_db)):
    from backend import result_revisions
    response.headers["Cache-Control"] = "private, no-store"
    try:
        payload = await result_revisions.read_request(request)
        saved = await run_in_threadpool(result_revisions.apply, db, payload)
    except HTTPException as error:
        error.headers = {**(error.headers or {}), "Cache-Control": "private, no-store"}
        raise
    if request.headers.get("X-A23-Preview") != "1":
        return saved
    # Preserve the same atomic writer, including the review state of unseen pages.
    keys = ("version", "has_original", "rules_key")
    return {"items": [{"task_id": item["task_id"], "revision": {key: item["revision"][key] for key in keys}}
                      for item in saved["items"]]}


@app.post("/results/revisions/plan")
async def plan_revision_merge(request: Request, response: Response, db: Session = Depends(main_excel.get_db)):
    from backend import result_revisions, revision_merge
    response.headers["Cache-Control"] = "private, no-store"
    payload = await result_revisions.read_request(request)
    return await run_in_threadpool(revision_merge.plan, db, payload)


@app.post("/results/restore")
async def restore_results(request: Request, db: Session = Depends(main_excel.get_db)):
    from backend import result_revisions
    payload = await result_revisions.read_request(request)
    return await run_in_threadpool(result_revisions.apply, db, payload, restore=True)


@app.get("/task/{task_id}/versions")
def list_result_versions(task_id: str, response: Response, db: Session = Depends(main_excel.get_db)):
    from backend import revision_history
    response.headers["Cache-Control"] = "private, no-store"
    return revision_history.versions(db, task_id)


@app.post("/results/rollback")
async def rollback_results(request: Request, db: Session = Depends(main_excel.get_db)):
    from backend import result_revisions
    payload = await result_revisions.read_request(request)
    return await run_in_threadpool(result_revisions.apply, db, payload, rollback=True)


@app.post("/save/batch")
@app.post("/batch/save")
async def save_batch_result(data: dict, db: Session = Depends(main_excel.get_db)):
    """Compatibility layer: keep the old front-end endpoint, save through the Excel batch store."""
    if not str(data.get("batch_id", "")).strip():
        raise HTTPException(status_code=400, detail="Missing batch_id.")
    return await main_excel.save_batch_aggregate(data=data, db=db)




def _docx_safe_text(value) -> str:
    return "" if value is None else str(value)


def _docx_union_columns(rows: list[dict]) -> list[str]:
    columns = []
    seen = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for key in row.keys():
            col = str(key).strip()
            if col and col not in seen:
                seen.add(col)
                columns.append(col)
    return columns


def _add_result_table_to_docx(document, saved_data: dict, title: str = "") -> None:
    if title:
        document.add_heading(title, level=1)

    if isinstance(saved_data, dict) and saved_data.get("mode") == "rows":
        rows = saved_data.get("rows", [])
        if not rows and saved_data.get("preview_rows"):
            raise HTTPException(status_code=409, detail="The results contain only preview_rows. Parse the source file again and save all rows before exporting to Word.")
        columns = saved_data.get("columns") or saved_data.get("template_headers") or _docx_union_columns(rows)
        columns = [str(c) for c in columns if str(c).strip()] or _docx_union_columns(rows)
        if not columns:
            columns = ["Result"]
        table = document.add_table(rows=1, cols=len(columns))
        table.style = "Table Grid"
        for idx, col in enumerate(columns):
            table.rows[0].cells[idx].text = _docx_safe_text(col)
        for row in rows:
            cells = table.add_row().cells
            for idx, col in enumerate(columns):
                value = row.get(col, "") if isinstance(row, dict) else ""
                cells[idx].text = _docx_safe_text(value.get("value", "") if isinstance(value, dict) else value)
        return

    fields = saved_data.get("fields", {}) if isinstance(saved_data, dict) else {}
    table = document.add_table(rows=1, cols=4)
    table.style = "Table Grid"
    headers = ["Field", "Extracted value", "Source file", "Source excerpt"]
    for idx, header in enumerate(headers):
        table.rows[0].cells[idx].text = header
    if isinstance(fields, dict) and fields:
        for field_name, info in fields.items():
            cells = table.add_row().cells
            cells[0].text = _docx_safe_text(field_name)
            if isinstance(info, dict):
                cells[1].text = _docx_safe_text(info.get("value", ""))
                cells[2].text = _docx_safe_text(info.get("source_file", ""))
                cells[3].text = _docx_safe_text(info.get("quote", ""))
            else:
                cells[1].text = _docx_safe_text(info)
    else:
        row = table.add_row().cells
        row[0].text = "No results"


@app.get("/export/word")
@app.get("/export/docx")
async def export_docx(task_id: str, db: Session = Depends(main_excel.get_db)):
    task = db.query(main_excel.ParseTask).filter(main_excel.ParseTask.task_id == task_id).first()
    if not task or not task.result_json:
        raise HTTPException(status_code=404, detail="Task not found or results not ready.")
    saved_data, reason = _export_task_data(task)
    if reason:
        raise HTTPException(409, "The saved result is missing or damaged. Retry extraction for this file.")

    output_path = history_path(f"Extraction_Results_{task_id}.docx")
    document = docx.Document()
    _add_result_table_to_docx(document, saved_data)
    with result_exports.atomic_output(output_path) as stream:
        document.save(stream)
    return FileResponse(
        str(output_path),
        filename=output_path.name,
        headers=result_exports.DOWNLOAD_HEADERS,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


# Office formats use XML. Only inspect text that will be written, not the
# (potentially large) source document and trace metadata in the same record.
_INVALID_OFFICE_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _invalid_office_text(value) -> bool:
    return isinstance(value, str) and _INVALID_OFFICE_TEXT.search(value) is not None


def _export_task_data(task) -> tuple[dict | None, str]:
    """Accept only complete, usable records. Never export stale results on retry."""
    if task is None:
        return None, "missing"
    status = (task.status or "").lower()
    if status not in {"parsed", "completed"}:
        if status in {"cancelled", "interrupted", "timed_out"}:
            return None, status
        return None, "failed" if status == "error" else "not_ready"
    if not task.result_json:
        return None, "empty_result"
    try:
        data = json.loads(task.result_json)
    except (ValueError, TypeError, RecursionError):
        return None, "invalid_result"
    if not isinstance(data, dict) or _invalid_office_text(task.file_name or task.task_id):
        return None, "invalid_result"

    if data.get("mode") == "rows":
        rows = data.get("rows")
        if not rows and data.get("preview_rows"):
            if not isinstance(data["preview_rows"], list):
                return None, "invalid_result"
            # Preview-only results must still block the entire export with 409.
            main_excel.get_full_rows_or_error(data)
        rows = detail_rows(rows)
        if rows is None:
            return None, "invalid_result"
        data['rows'] = rows
        columns = data.get("columns") or data.get("template_headers") or _docx_union_columns(rows)
        if not isinstance(columns, list) or any(not isinstance(col, str) or _invalid_office_text(col) for col in columns):
            return None, "invalid_result"
        if not rows:
            return None, "empty_result"
        selected = set(columns)
        if all(selected.isdisjoint(row) for row in rows):
            return None, "invalid_result"
        for row in rows:
            for key, value in row.items():
                if key not in selected:
                    continue
                # Some saved rows use the same evidence wrapper as fields.
                # Unpack only the local JSON copy before validation and export.
                if isinstance(value, dict) and "value" in value:
                    row[key] = value = value["value"]
                if _invalid_office_text(value) or result_exports.invalid_value(value):
                    return None, "invalid_result"
    else:
        fields = data.get("fields")
        if not isinstance(fields, dict):
            return None, "invalid_result"
        if not fields:
            return None, "empty_result"
        for name, info in fields.items():
            if isinstance(info, dict):
                values = (info.get("value"), info.get("source_file"), info.get("quote"))
            else:
                values = (info,)
            if (_invalid_office_text(name) or any(map(_invalid_office_text, values))
                    or result_exports.invalid_value(values[0])):
                return None, "invalid_result"
    # Drop preview copies, source HTML and trace metadata before reading the next task.
    keys = ('mode', 'rows', 'columns', 'template_headers', 'fields', 'user_requirement', 'template_skipped_rows')
    return {key: data[key] for key in keys if key in data}, ""


def _export_headers(summary: dict) -> dict:
    return {**result_exports.DOWNLOAD_HEADERS, EXPORT_SUMMARY_HEADER: json.dumps(summary, separators=(",", ":"))}


def _batch_export_data(task_ids: str, db: Session) -> tuple[list[tuple[int, str, dict]], dict]:
    ids = _normalize_task_ids_value(task_ids)
    if not ids:
        raise HTTPException(status_code=400, detail="No task IDs provided.")
    model = main_excel.ParseTask
    query = db.query(model).filter(model.task_id.in_(ids)).yield_per(8)
    tasks = {task.task_id: (task.file_name, *_export_task_data(task)) for task in query}
    results = []
    reasons = Counter()
    items = []
    for index, task_id in enumerate(ids, 1):
        name, data, reason = tasks.get(task_id, (None, None, 'missing'))
        if reason:
            reasons[reason] += 1
            # Bound the header even for legacy clients with very large batches.
            # Positions refer to the ordered, deduplicated input. No file names,
            # raw errors or user-provided IDs are copied into HTTP headers.
            if len(items) < 50:
                items.append({"index": index, "reason": reason})
        else:
            results.append((index, name or task_id, data))

    summary = {"requested": len(ids), "exported": len(results), "skipped": len(ids) - len(results),
               "reasons": dict(reasons), "items": items}
    if not results:
        raise HTTPException(404, detail={"message": "No valid extracted data found.", "summary": summary},
                            headers=_export_headers(summary))
    return results, summary


@app.get("/export/word/batch")
@app.get("/export/docx/batch")
async def export_docx_batch(task_ids: str, db: Session = Depends(main_excel.get_db)):
    results, summary = _batch_export_data(task_ids, db)
    document = docx.Document()
    for index, (_, title, saved_data) in enumerate(results):
        if index:
            document.add_page_break()
        _add_result_table_to_docx(document, saved_data, title=title)

    batch_id = uuid.uuid4().hex[:8]
    output_path = history_path(f"Batch_Export_{batch_id}.docx")
    with result_exports.atomic_output(output_path) as stream:
        document.save(stream)
    return FileResponse(
        str(output_path),
        filename=output_path.name,
        headers=_export_headers(summary),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )



def _task_result_to_rows(saved_data: dict) -> tuple[list[str], list[dict]]:
    if saved_data.get("mode") == "rows":
        rows = saved_data["rows"]
        columns = saved_data.get("columns") or saved_data.get("template_headers") or _docx_union_columns(rows)
        return columns, rows
    fields = saved_data.get("fields", {})
    if isinstance(fields, dict) and fields:
        row = {}
        for key, info in fields.items():
            if isinstance(info, dict):
                row[str(key)] = info.get("value", "")
            else:
                row[str(key)] = info
        return list(row.keys()), [row]
    return [], []


def _export_tables(task_ids: str, db: Session):
    results, summary = _batch_export_data(task_ids, db)
    tables = [_task_result_to_rows(data) for _, _, data in results]
    columns = list(dict.fromkeys(col for labels, _ in tables for col in labels))
    return columns, tables, _export_headers(summary)


def _download_results(output: str, task_id: str, task_ids: str, db: Session):
    if task_id.strip() and (task_ids.strip() or "," in task_id):
        raise HTTPException(400, "Provide either task_id or task_ids.")
    columns, tables, headers = _export_tables(task_id.strip() or task_ids, db)
    return result_exports.download(output, columns, tables, headers)


@app.get("/export/csv")
def export_csv(task_id: str = "", task_ids: str = "", db: Session = Depends(main_excel.get_db, scope="function")):
    return _download_results("csv", task_id, task_ids, db)


@app.get("/export/json")
def export_json(task_id: str = "", task_ids: str = "", db: Session = Depends(main_excel.get_db, scope="function")):
    return _download_results("json", task_id, task_ids, db)


@app.get("/task/{task_id}/diff")
def compare_versions(task_id: str, response: Response,
                     from_version: int = Query(0, ge=0, lt=2**63),
                     to_version: int | None = Query(None, ge=0, lt=2**63),
                     changed_only: bool = True, offset: int = Query(0, ge=0),
                     limit: int = Query(50, ge=1, le=200), window: bool = False,
                     db: Session = Depends(main_excel.get_db, scope="function")):
    from backend import revision_diffs
    response.headers["Cache-Control"] = "private, no-store"
    return revision_diffs.compare(db, task_id, from_version, to_version, changed_only, offset, limit, window=window)


@app.get("/results/diff/export")
def export_changes(task_ids: str = "", output: str = Query("csv", alias="format"),
                   from_version: int | None = Query(None, ge=0, lt=2**63),
                   to_version: int | None = Query(None, ge=0, lt=2**63),
                   db: Session = Depends(main_excel.get_db, scope="function")):
    from backend import revision_diffs
    return revision_diffs.export(db, task_ids, output, from_version, to_version)


def _export_task_ids_to_excel_response(task_ids: str, db: Session):
    columns, tables, headers = _export_tables(task_ids, db)
    if len(columns) > 16384:
        raise HTTPException(400, 'The Excel export exceeds the 16,384-column limit. Select fewer fields.')
    if sum(len(rows) for _, rows in tables) >= MAX_ROW:
        raise HTTPException(400, ROW_LIMIT)
    output_name = f"Batch_Export_{uuid.uuid4().hex[:8]}.xlsx"
    output_path = history_path(output_name)
    # Stream each row straight into the worksheet. Do not retain a second list
    # of dense rows or materialize a DataFrame for sparse, mixed-schema batches.
    workbook = openpyxl.Workbook(write_only=True)
    sheet = workbook.create_sheet('Sheet1')

    def cell(value):
        if value is None or value == "":
            return None
        result = openpyxl.cell.WriteOnlyCell(sheet)
        write_value(result, str(value) if isinstance(value, (list, dict)) else value)
        return result

    try:
        sheet.append([cell(col) for col in columns])
        for labels, rows in tables:
            selected = set(labels)
            for row in rows:
                line = [cell(row.get(col)) if col in selected else None for col in columns]
                # Write-only sheets omit dimensions. Anchor the last column so
                # streaming readers keep trailing blanks in mixed schemas.
                if line[-1] is None:
                    line[-1] = openpyxl.cell.WriteOnlyCell(sheet, value="")
                sheet.append(line)
        # Finalize the worksheet XML before starting the ZIP. If its own
        # temporary volume filled up, there is no open archive to abandon.
        sheet.close()
        with result_exports.atomic_output(output_path) as stream:
            workbook.save(stream)
    finally:
        workbook.close()
        writer = sheet._writer
        if writer and Path(writer.out).exists():
            # A failed footer must not be written a second time on cleanup.
            try:
                if not sheet.closed:
                    if sheet._rows is not None:
                        sheet._rows.close()
                    writer.close()
            finally:
                writer.cleanup()
    return FileResponse(
        str(output_path),
        filename=output_name,
        headers=headers,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/export/xlsx")
@app.get("/export/excel")
async def export_excel(task_id: str, db: Session = Depends(main_excel.get_db)):
    return await main_excel.export_excel(task_id=task_id, db=db)


@app.get("/export/xlsx/batch")
@app.get("/export/excel/batch")
async def export_excel_batch(
    task_ids: str = "",
    batch_id: str = "",
    db: Session = Depends(main_excel.get_db),
):
    """Compatibility layer: support both new batch_id and legacy task_ids query params."""
    from backend.database import ParseBatch
    from backend.result_revisions import has_revisions

    resolved_batch_id = str(batch_id or "").strip()
    ids = _normalize_task_ids_value(task_ids)
    if not resolved_batch_id and task_ids:
        resolved_batch_id = _find_batch_id_by_task_ids(db, task_ids)
    elif resolved_batch_id:
        if not task_ids:
            # The current batch can include new task IDs after a retry, or may
            # have been reviewed without saving any legacy aggregate at all.
            batch = db.query(ParseBatch.batch_id, ParseBatch.jobs_json, ParseBatch.mode).filter(
                ParseBatch.batch_id == resolved_batch_id).first()
            current = [job['task_id'] for job in batch_history._jobs(batch)] if batch else []
            if current and has_revisions(db, current):
                return _export_task_ids_to_excel_response(task_ids=','.join(current), db=db)
        # An explicitly requested task set can contain replacements after a
        # retry. Never serve an older aggregate for a different set of tasks.
        raw = db.query(BatchResult.task_ids_json).filter(BatchResult.batch_id == resolved_batch_id).scalar()
        try:
            saved_ids = _normalize_task_ids_value(json.loads(raw or '[]'))
        except (ValueError, TypeError, RecursionError):
            saved_ids = []
        if not task_ids:
            ids = saved_ids
        elif not raw or saved_ids != ids:
            resolved_batch_id = ""

    if resolved_batch_id:
        # A saved aggregate may predate the reviewed task values. Preserve it
        # for legacy exports but never let it shadow an edit or a restoration.
        if ids and has_revisions(db, ids):
            return _export_task_ids_to_excel_response(task_ids=','.join(ids), db=db)
        response = await main_excel.batch_export_excel(batch_id=resolved_batch_id, db=db)
        response.headers.update(result_exports.DOWNLOAD_HEADERS)
        return response

    if task_ids:
        # Fallback: aggregate current task results directly, so the front-end does
        # not need an extra /batch/save call before downloading.
        return _export_task_ids_to_excel_response(task_ids=task_ids, db=db)

    raise HTTPException(status_code=400, detail="Provide batch_id or task_ids.")


class _FirstTableHTMLParser(HTMLParser):
    """Extract the first HTML table into values and inline cell styles."""

    def __init__(self, *, keep_blank_rows=False):
        super().__init__(convert_charrefs=True)
        self.keep_blank_rows = keep_blank_rows
        self.in_table = False
        self.done = False
        self.current_row = None
        self.current_row_styles = None
        self.current_cell = None
        self.current_cell_style = None
        self.rows = []
        self.styles = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.done:
            return
        if tag == "table" and not self.in_table:
            self.in_table = True
            return
        if not self.in_table:
            return
        if tag == "tr":
            self.current_row = []
            self.current_row_styles = []
            return
        if tag in {"td", "th"} and self.current_row is not None:
            attr_map = {str(k).lower(): str(v or "") for k, v in attrs}
            self.current_cell = []
            self.current_cell_style = {
                "style": attr_map.get("style", ""),
                "tag": tag,
            }
            return
        if tag == "br" and self.current_cell is not None:
            self.current_cell.append("\n")

    def handle_data(self, data):
        if self.in_table and self.current_cell is not None:
            self.current_cell.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.done or not self.in_table:
            return
        if tag in {"td", "th"} and self.current_cell is not None and self.current_row is not None:
            text_value = "".join(self.current_cell)
            text_value = re.sub(r"[ \t\r\f\v]+", " ", text_value)
            text_value = re.sub(r"\n\s*", "\n", text_value).strip()
            self.current_row.append(text_value)
            if self.current_row_styles is not None:
                self.current_row_styles.append(self.current_cell_style or {})
            self.current_cell = None
            self.current_cell_style = None
            return
        if tag == "tr" and self.current_row is not None:
            if (self.keep_blank_rows and self.current_row) or any(str(cell).strip() for cell in self.current_row):
                self.rows.append(self.current_row)
                self.styles.append(self.current_row_styles or [])
            self.current_row = None
            self.current_row_styles = None
            return
        if tag == "table":
            self.in_table = False
            self.done = True


def _html_table_to_rows_and_styles(body_html: str, *, keep_blank_rows=False) -> tuple[list[list[str]], list[list[dict]]]:
    from backend import editor_html
    parser = _FirstTableHTMLParser(keep_blank_rows=keep_blank_rows)
    parser.feed(editor_html.fragment(str(body_html or "")))
    parser.close()
    rows = parser.rows
    styles = parser.styles
    if not rows:
        raise HTTPException(status_code=400, detail="No table found to save.")
    max_cols = max((len(row) for row in rows), default=0)
    if max_cols <= 0:
        raise HTTPException(status_code=400, detail="Cannot save an empty table.")
    editor_html.check_size(len(rows), max_cols)
    normalized_rows = [row + [""] * (max_cols - len(row)) for row in rows]
    normalized_styles = []
    for idx, style_row in enumerate(styles):
        normalized_styles.append(list(style_row) + [{}] * (max_cols - len(style_row)))
    while len(normalized_styles) < len(normalized_rows):
        normalized_styles.append([{} for _ in range(max_cols)])
    return normalized_rows, normalized_styles


def _html_table_to_rows(body_html: str) -> list[list[str]]:
    rows, _styles = _html_table_to_rows_and_styles(body_html)
    return rows


def _camel_to_css_name(name: str) -> str:
    mapping = {
        "fontWeight": "font-weight",
        "fontStyle": "font-style",
        "textDecoration": "text-decoration",
        "textAlign": "text-align",
        "backgroundColor": "background-color",
        "fontSize": "font-size",
        "fontFamily": "font-family",
    }
    return mapping.get(str(name), str(name))


def _css_name_to_camel(name: str) -> str:
    mapping = {
        "font-weight": "fontWeight",
        "font-style": "fontStyle",
        "text-decoration": "textDecoration",
        "text-align": "textAlign",
        "background-color": "backgroundColor",
        "font-size": "fontSize",
        "font-family": "fontFamily",
        "color": "color",
    }
    key = str(name or "").strip().lower()
    return mapping.get(key, key)


def _clean_css_value(value: str) -> str:
    value = str(value or "").strip()
    value = re.sub(r"\s*!important\s*", "", value, flags=re.I).strip()
    return value.strip('"\'')


def _inline_style_to_camel_dict(style_text: str) -> dict:
    style = {}
    for part in str(style_text or "").split(";"):
        if ":" not in part:
            continue
        key, value = part.split(":", 1)
        camel_key = _css_name_to_camel(key)
        clean_value = _clean_css_value(value)
        if camel_key and clean_value:
            style[camel_key] = clean_value
    return style


def _style_dict_to_css(style: dict) -> str:
    if not isinstance(style, dict):
        return ""
    allowed = {"fontWeight", "fontStyle", "textDecoration", "textAlign", "backgroundColor", "color", "fontSize", "fontFamily"}
    parts = []
    for key, value in style.items():
        key = str(key).strip()
        value = str(value or "").strip()
        if key in allowed and value:
            # Use !important in preview HTML so cell-level AI styles win over page/editor defaults.
            clean_value = _clean_css_value(value)
            parts.append(f"{_camel_to_css_name(key)}:{clean_value} !important")
    return ";".join(parts)


def _style_is_text_format_only(style: dict) -> bool:
    """Return True for font/alignment commands that should normalize old template fills.

    Some templates use the first data row as a sample row with a gray fill.  When the
    user says "所有数据部分字体为楷体，字号为12，内容居中", the intended operation
    is a clean data-area format update.  If we simply merge the new font/alignment
    over the existing cell style, that sample-row fill remains visible as a false
    "highlight".
    """
    if not isinstance(style, dict):
        return False
    text_keys = {"fontFamily", "fontSize", "fontWeight", "fontStyle", "textDecoration", "textAlign", "color"}
    return any(key in style for key in text_keys) and "backgroundColor" not in style


def _style_with_cleared_background_for_data(style: dict) -> dict:
    """For broad data-area text formatting, explicitly clear inherited fills."""
    out = dict(style or {})
    if _style_is_text_format_only(out):
        out["backgroundColor"] = "transparent"
    return out


def _style_index(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _style_span(size, start, end):
    """Intersect inclusive model coordinates with the table before iterating."""
    start, end = _style_index(start), _style_index(end)
    if start is None or end is None or size == 0 or max(start, end) < 0 or min(start, end) >= size:
        return range(0)
    if start > end:
        return range(min(start, size - 1), max(0, end) - 1, -1)
    return range(max(0, start), min(end, size - 1) + 1)


def _style_range(update, row_count, col_count):
    return (_style_span(row_count, update.get("row_start"), update.get("row_end")),
            _style_span(col_count, update.get("col_start"), update.get("col_end")))


def _style_regions(updates, row_count, col_count):
    for update in updates:
        if not isinstance(update, dict) or not isinstance(update.get("style"), dict) or not update["style"]:
            continue
        style = update["style"]
        target = str(update.get("target") or "cell").lower()
        numeric = target in {"number", "numeric", "number_cells", "numbers"}
        rows, cols = range(row_count), range(col_count)
        if target == "header":
            rows = rows[:1]
        elif numeric or target in {"data", "body"}:
            rows = rows[1:]
            if not numeric:
                style = _style_with_cleared_background_for_data(style)
        elif target == "range":
            rows, cols = _style_range(update, row_count, col_count)
        elif target != "all":
            if target not in {"col", "column"}:
                rows = _style_span(row_count, update.get("row"), update.get("row"))
            if target != "row":
                cols = _style_span(col_count, update.get("col"), update.get("col"))
        if rows and cols:
            yield (rows, cols, numeric), style


def _build_style_grid(rows: list[list[str]], style_updates: list[dict] | None, base_styles: list[list[dict]] | None = None) -> list[list[dict]]:
    row_count = len(rows)
    col_count = max((len(row) for row in rows), default=0)
    grid = [[{} for _ in range(col_count)] for _ in range(row_count)]

    if isinstance(base_styles, list):
        for r, style_row in enumerate(base_styles[:row_count]):
            if not isinstance(style_row, list):
                continue
            for c, style_info in enumerate(style_row[:col_count]):
                if not isinstance(style_info, dict):
                    continue
                grid[r][c].update(_inline_style_to_camel_dict(style_info.get("style", "")))

    if not isinstance(style_updates, list):
        return grid

    # Merge only adjacent updates to the same region, preserving precedence
    # across overlapping selections without rescanning for each style key.
    regions = _style_regions(style_updates, row_count, col_count)
    for (row_indices, col_indices, numeric), changes in groupby(regions, key=lambda pair: pair[0]):
        style = {}
        for _, additions in changes:
            style.update(additions)
        for r in row_indices:
            for c in col_indices:
                if not numeric or (c < len(rows[r]) and _is_number_like_text(rows[r][c])):
                    grid[r][c].update(style)
    return grid


def _rows_to_editable_table_html(rows: list[list[str]], style_updates: list[dict] | None = None, base_styles: list[list[dict]] | None = None) -> str:
    from backend import editor_html
    escaped_rows = []
    normalized_rows = []
    max_cols = max((len(row) for row in rows), default=0)
    editor_html.check_size(len(rows), max_cols)
    for row in rows:
        normalized_rows.append([str(cell) if cell is not None else "" for cell in list(row) + [""] * (max_cols - len(row))])

    style_grid = _build_style_grid(normalized_rows, style_updates, base_styles=base_styles)
    for row_idx, row in enumerate(normalized_rows):
        tag = "th" if row_idx == 0 else "td"
        rendered_cells = []
        for col_idx, cell in enumerate(row):
            css = _style_dict_to_css(style_grid[row_idx][col_idx]) if row_idx < len(style_grid) and col_idx < len(style_grid[row_idx]) else ""
            css = editor_html.style(css)
            style_attr = f' style="{_html_escape(css)}"' if css else ""
            rendered_cells.append(f"<{tag}{style_attr}>{_html_escape(cell)}</{tag}>")
        escaped_rows.append(f"<tr>{''.join(rendered_cells)}</tr>")

    if not escaped_rows:
        return '<table class="result-edit-table"><tbody><tr><td></td></tr></tbody></table>'

    head = f"<thead>{escaped_rows[0]}</thead>" if escaped_rows else "<thead></thead>"
    body = "".join(escaped_rows[1:]) or "<tr>" + "".join("<td></td>" for _ in range(max_cols or 1)) + "</tr>"
    return f'<table class="result-edit-table">{head}<tbody>{body}</tbody></table>'


def _coerce_ai_table_rows(value, fallback_rows: list[list[str]]) -> list[list[str]]:
    from backend import editor_html
    if not isinstance(value, list):
        return fallback_rows
    rows: list[list[str]] = []
    for item in value:
        if isinstance(item, list):
            rows.append(["" if cell is None else str(cell) for cell in item])
        elif isinstance(item, dict):
            rows.append(["" if cell is None else str(cell) for cell in item.values()])
    rows = [row for row in rows if any(str(cell).strip() for cell in row)]
    if not rows:
        return fallback_rows
    max_cols = max((len(row) for row in rows), default=0)
    editor_html.check_size(len(rows), max_cols)
    return [row + [""] * (max_cols - len(row)) for row in rows]



def _is_number_like_text(value) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    # Treat ordinary numeric cells and values with %, comma separators or units as numbers.
    if not re.search(r"\d", text):
        return False
    compact = re.sub(r"[,，\s%％亿元万人人口元$￥¥+-]", "", text)
    compact = compact.replace(".", "", 1)
    return bool(compact) and compact.isdigit()


def _is_pure_style_command(command: str) -> bool:
    normalized = re.sub(r"\s+", "", str(command or "").lower())
    if not normalized:
        return False
    style_keywords = [
        "字体", "字号", "字体大小", "黑体", "宋体", "微软雅黑", "楷体", "仿宋", "等线",
        "arial", "calibri", "timesnewroman", "加粗", "粗体", "斜体", "下划线",
        "居中", "左对齐", "右对齐", "两端", "颜色", "背景"
    ]
    data_keywords = [
        "删除", "新增", "添加", "插入", "排序", "筛选", "过滤", "只保留", "保留", "去掉", "移除",
        "合并", "拆分", "替换", "填充", "计算", "求和", "平均", "乘", "除", "加上", "减去", "改为0", "置为"
    ]
    has_style_keyword = any(k.lower() in normalized for k in style_keywords)
    has_size_expression = bool(re.search(r"\d{1,3}(?:号|pt|px)", normalized, flags=re.I))
    has_named_size = any(k in normalized for k in ["初号", "小初", "一号", "小一", "二号", "小二", "三号", "小三", "四号", "小四", "五号", "小五"])
    return (has_style_keyword or has_size_expression or has_named_size) and not any(k in normalized for k in data_keywords)

def _extract_style_from_command(command: str) -> dict:
    text = re.sub(r"\s+", "", str(command or ""))
    raw = str(command or "")
    lower = text.lower()
    style: dict[str, str] = {}

    font_candidates = [
        "Microsoft YaHei", "微软雅黑", "黑体", "宋体", "楷体", "楷体_GB2312", "仿宋", "仿宋_GB2312", "等线",
        "Arial", "Calibri", "Times New Roman"
    ]
    compact_lower = lower.replace(" ", "")
    for font_name in font_candidates:
        normalized_font = font_name.lower().replace(" ", "")
        if normalized_font in compact_lower or font_name in text:
            style["fontFamily"] = font_name
            break

    chinese_size_map = {
        "初号": "42pt", "小初": "36pt", "一号": "26pt", "小一": "24pt", "二号": "22pt", "小二": "18pt",
        "三号": "16pt", "小三": "15pt", "四号": "14pt", "小四": "12pt", "五号": "10.5pt", "小五": "9pt",
        "六号": "7.5pt", "小六": "6.5pt", "七号": "5.5pt", "八号": "5pt",
    }
    matched_named_size = next((name for name in chinese_size_map if name in text), "")
    if matched_named_size:
        style["fontSize"] = chinese_size_map[matched_named_size]
    else:
        # Support “黑体12号”, “宋体 12”, “字号改为12”, “12pt”, “12px”.
        size_match = (
            re.search(r"(?:字号|字体大小|大小|font[-_ ]?size)[^0-9]{0,12}(\d{1,3})(?:\s*(pt|px|号))?", raw, flags=re.I)
            or re.search(r"(?:黑体|宋体|微软雅黑|楷体|仿宋|等线|Arial|Calibri|Times\s*New\s*Roman)\s*(\d{1,3})(?:\s*(pt|px|号))?", raw, flags=re.I)
            or re.search(r"(\d{1,3})\s*(pt|px|号)", raw, flags=re.I)
            or re.search(r"(\d{1,3})\s*号字", raw, flags=re.I)
        )
        if size_match:
            try:
                size_number = int(size_match.group(1))
            except Exception:
                size_number = 0
            if 5 <= size_number <= 72:
                unit = str(size_match.group(2) or "pt").lower().replace("号", "pt")
                if unit not in {"pt", "px"}:
                    unit = "pt"
                style["fontSize"] = f"{size_number}{unit}"

    if "居中" in text or "居中对齐" in text or "center" in lower:
        style["textAlign"] = "center"
    elif "右对齐" in text or "靠右" in text or "right" in lower:
        style["textAlign"] = "right"
    elif "左对齐" in text or "靠左" in text or "left" in lower:
        style["textAlign"] = "left"
    elif "两端" in text or "justify" in lower:
        style["textAlign"] = "justify"

    if "加粗" in text or "粗体" in text or "bold" in lower:
        style["fontWeight"] = "700"
    if "斜体" in text or "italic" in lower:
        style["fontStyle"] = "italic"
    if "下划线" in text or "underline" in lower:
        style["textDecoration"] = "underline"

    return style





def _command_targets_document_title(command: str) -> bool:
    """True when 用户说“标题”而不是“表头/标题行/首行”。

    In the preview page, “标题” is the H1 file/title above the table.
    Treating it as a table fallback caused the whole table to be styled.
    """
    text = re.sub(r"\s+", "", str(command or ""))
    if not text or "标题" not in text:
        return False
    table_header_words = ["表头", "标题行", "首行", "字段名", "列名"]
    return not any(word in text for word in table_header_words)


def _local_title_style_from_command(command: str) -> dict:
    if not _command_targets_document_title(command):
        return {}
    return _extract_style_from_command(command)


def _selection_style_updates_from_payload(selection, style: dict) -> list[dict]:
    if not isinstance(selection, dict) or not isinstance(style, dict) or not style:
        return []
    cells = selection.get("cells")
    if not isinstance(cells, list) or not cells:
        return []
    out = []
    for item in cells:
        if not isinstance(item, dict):
            continue
        r, c = _style_index(item.get("row")), _style_index(item.get("col"))
        if r is not None and c is not None and r >= 0 and c >= 0:
            out.append({"target": "cell", "row": r, "col": c, "style": dict(style)})
    return out


def _local_style_updates_from_command(rows: list[list[str]], command: str, selection: dict | None = None) -> list[dict]:
    """Deterministic style fallback for common Excel-like natural-language commands.

    Handles commands such as “把所有数字字体调整为黑体且居中” and “把选中区域字号改为18”
    without depending on the LLM to invent a valid style_updates schema.
    """
    text = re.sub(r"\s+", "", str(command or ""))
    style = _extract_style_from_command(command)
    if not style:
        return []

    if any(k in text for k in ["选中", "当前选择", "当前选区", "所选"]):
        selection_updates = _selection_style_updates_from_payload(selection, style)
        if selection_updates:
            return selection_updates

    # “标题”在预览编辑页指表格上方的 H1 标题，不是表头，更不是整张表。
    # 这里直接返回空表格样式，标题样式由 title_style 单独返回给前端处理。
    if _command_targets_document_title(command):
        return []

    target_number = any(k in text for k in ["数字", "数值", "数值单元格", "金额", "收入", "预算", "GDP", "gdp"])
    target_header = "表头" in text or "标题行" in text or "首行" in text
    # “所有数据字体...” should mean the body/data rows, not the title/header row.
    target_data_area = any(k in text for k in ["数据区", "数据行", "正文", "所有数据", "全部数据"]) or ("数据" in text and "数字" not in text)
    target_all = any(k in text for k in ["全表", "整个表", "整张表", "整表", "全部", "所有"])

    if target_number:
        return [{"target": "number", "style": style}]
    if target_header:
        return [{"target": "header", "style": style}]
    if target_data_area:
        return [{"target": "data", "style": style}]
    if target_all:
        return [{"target": "all", "style": style}]
    # 只有格式词但没有明确目标时，不再默认套到整张表，避免“标题...”误伤全文。
    return []

def _sanitize_ai_style_updates(value, *, rows=None) -> list[dict]:
    if not isinstance(value, list):
        return []
    if rows is not None:
        row_count, col_count = len(rows), max((len(row) for row in rows), default=0)
    allowed_targets = {"all", "header", "data", "body", "row", "col", "column", "cell", "number", "numeric", "number_cells", "numbers", "range"}
    allowed_styles = {"fontWeight", "fontStyle", "textDecoration", "textAlign", "backgroundColor", "color", "fontSize", "fontFamily"}
    sanitized: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or "cell").strip().lower()
        if target not in allowed_targets:
            target = "cell"
        style = item.get("style") if isinstance(item.get("style"), dict) else {}
        safe_style = {}
        for key, val in style.items():
            key = str(key).strip()
            if key in allowed_styles:
                safe_style[key] = str(val or "").strip()
        if not safe_style:
            continue
        update = {"target": target, "style": safe_style}
        for src_key, dst_key in (
            ("row", "row"), ("col", "col"),
            ("row_start", "row_start"), ("row_end", "row_end"),
            ("col_start", "col_start"), ("col_end", "col_end"),
            ("startRow", "row_start"), ("endRow", "row_end"),
            ("startCol", "col_start"), ("endCol", "col_end"),
        ):
            if src_key in item and (index := _style_index(item[src_key])) is not None:
                update[dst_key] = index
        if target == "range" and rows is not None:
            # The browser replays these ranges after loading the rendered HTML.
            row_indices, col_indices = _style_range(update, row_count, col_count)
            if not row_indices or not col_indices:
                continue
            update.update(row_start=row_indices[0], row_end=row_indices[-1],
                          col_start=col_indices[0], col_end=col_indices[-1])
        sanitized.append(update)
    return sanitized


def _chat_completions_url(base_url: str, provider_type: str) -> str:
    base = validate_base_url(base_url, provider_type)
    return base if base.endswith("/chat/completions") else f"{base}/chat/completions"


def _call_openai_compatible_chat(system_prompt: str, user_prompt: str, engine_name: str) -> str:
    config = _ai_adjust_model_kwargs(engine_name)
    api_key = str(config.get("api_key") or "").strip()
    model = str(config.get("model") or "").strip()
    url = _chat_completions_url(config.get("base_url"), config.get("provider_type", "cloud"))

    if not api_key:
        raise ModelRequestError("Enter the API key for the current provider to edit tables with AI.", "model")
    if not model:
        raise ModelRequestError("Set a model name to edit tables with AI.", "model")
    if not url:
        raise ModelRequestError("Set base_url to edit tables with AI.", "model")

    request_body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
        "stream": False,
    }
    try:
        with model_http_client() as client:
            response = client.post(url, json=request_body, headers={"Authorization": f"Bearer {api_key}"})
        if not response.is_success:
            category = "rate_limit" if response.status_code == 429 else "model"
            raise ModelRequestError(f"AI request failed (HTTP {response.status_code}).", category)
        return redact_model_text(str(response.json()["choices"][0]["message"]["content"] or "").strip(), config)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise ModelRequestError("Could not connect to the AI service or the response was invalid.", "model") from exc


def _call_ai_adjust_table(rows: list[list[str]], command: str, engine_name: str, selection: dict | None = None) -> dict:
    local_title_style = _local_title_style_from_command(command)
    local_style_updates = _local_style_updates_from_command(rows, command, selection=selection)

    if local_title_style and _is_pure_style_command(command):
        return {
            "rows": rows,
            "style_updates": [],
            "title_style": local_title_style,
            "message": "Title formatting updated. The table contents are unchanged.",
        }

    if local_style_updates and _is_pure_style_command(command):
        return {
            "rows": rows,
            "style_updates": local_style_updates,
            "title_style": local_title_style,
            "message": f"Formatting applied to {len(local_style_updates)} targets.",
        }

    system_prompt = """
你是一个 Excel 表格自动化调整助手。请根据用户自然语言命令修改表格。

必须只输出 JSON，不要输出 Markdown、解释、前言或代码块。
返回格式：
{
  "rows": [["表头1", "表头2"], ["数据1", "数据2"]],
  "style_updates": [],
  "message": "Brief explanation in English"
}

强制规则：
1. rows 必须是调整后的完整二维数组，第一行是表头，其余行为数据。
2. 用户没有要求修改的内容必须保持不变，不能擅自改写、总结或丢弃数据。
3. 可以按用户要求新增、删除、筛选、排序、合并含义相同的行列、批量填充或替换单元格内容。
4. 如果命令只涉及视觉格式，rows 保持原表不变，并用 style_updates 描述格式变化。
5. style_updates 可省略或为空；如使用，行列序号从 0 开始，支持：
   - {"target":"header","style":{"fontWeight":"700"}}
   - {"target":"row","row":2,"style":{"backgroundColor":"#fff2cc"}}
   - {"target":"col","col":1,"style":{"textAlign":"right"}}
   - {"target":"cell","row":3,"col":2,"style":{"fontWeight":"700"}}
6. style 只允许 fontWeight、fontStyle、textDecoration、textAlign、backgroundColor、color、fontSize、fontFamily。
7. 如果命令无法执行，返回原 rows，并在 message 中说明原因。仅 message 使用英文，不翻译表格内容。
""".strip()

    user_payload = {
        "command": str(command or "").strip(),
        "rows": rows,
    }
    user_prompt = "请严格按照 command 调整 rows，并只返回合法 JSON：\n" + json.dumps(user_payload, ensure_ascii=False)

    raw = _call_openai_compatible_chat(system_prompt=system_prompt, user_prompt=user_prompt, engine_name=engine_name)
    if not raw:
        return {"rows": rows, "style_updates": local_style_updates, "message": "No AI response. The original table has been kept."}

    try:
        parsed = main_excel.parse_llm_json(raw)
    except Exception:
        # Do not make the page unusable when the model returns explanatory text.
        return {
            "rows": rows,
            "style_updates": local_style_updates,
            "title_style": local_title_style,
            "message": "Invalid JSON response. The original table has been kept. Try a more specific instruction.",
        }

    if isinstance(parsed, list):
        return {
            "rows": _coerce_ai_table_rows(parsed, rows),
            "style_updates": local_style_updates,
            "title_style": local_title_style,
            "message": "AI edits complete.",
        }
    if not isinstance(parsed, dict):
        return {"rows": rows, "style_updates": local_style_updates, "title_style": local_title_style, "message": "Unrecognized AI response. The original table has been kept."}

    candidate_rows = parsed.get("rows")
    if candidate_rows is None:
        candidate_rows = parsed.get("table") or parsed.get("data")

    adjusted_rows = _coerce_ai_table_rows(candidate_rows, rows)
    updates = _sanitize_ai_style_updates(parsed.get("style_updates") or parsed.get("styles"), rows=adjusted_rows)
    return {
        "rows": adjusted_rows,
        "style_updates": updates + local_style_updates,
        "title_style": local_title_style,
        "message": str(parsed.get("message") or "AI edits complete.").strip() or "AI edits complete.",
    }


def _table_edit_output_filename(source_filename: str = "") -> str:
    return _edited_filename(source_filename, "xlsx")


def _table_edit_docx_output_filename(source_filename: str = "") -> str:
    return _edited_filename(source_filename, "docx")



def _parse_inline_style(style_text: str) -> dict:
    style = {}
    for part in str(style_text or "").split(";"):
        if ":" not in part:
            continue
        key, value = part.split(":", 1)
        key = key.strip().lower()
        value = _clean_css_value(value)
        if key and value:
            style[key] = value
    return style


def _css_color_to_excel(value: str) -> str:
    value = str(value or "").strip()
    if re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        return value.lstrip("#").upper()
    if re.fullmatch(r"[0-9A-Fa-f]{6}", value):
        return value.upper()
    return ""


def _css_size_to_float(value: str) -> float | None:
    match = re.search(r"(\d+(?:\.\d+)?)", str(value or ""))
    if not match:
        return None
    try:
        return float(match.group(1))
    except Exception:
        return None


def _build_forced_font_from_css(base_font, style: dict):
    from openpyxl.styles import Font
    font_name = _clean_css_value(style.get("font-family")) if style.get("font-family") else getattr(base_font, "name", None)
    force_font_name = bool(style.get("font-family"))
    font_size = _css_size_to_float(style.get("font-size")) if style.get("font-size") else getattr(base_font, "sz", None)
    if style.get("font-weight"):
        bold = style["font-weight"].lower() in {"bold", "bolder", "600", "700", "800", "900"}
    else:
        bold = getattr(base_font, "bold", False)
    italic = "italic" in style.get("font-style", "").lower() if style.get("font-style") else getattr(base_font, "italic", False)
    underline = "single" if "underline" in style.get("text-decoration", "").lower() else (None if style.get("text-decoration") else getattr(base_font, "underline", None))
    try:
        color = copy(getattr(base_font, "color", None))
    except Exception:
        color = getattr(base_font, "color", None)
    font = Font(
        name=font_name,
        sz=font_size,
        bold=bold,
        italic=italic,
        underline=underline,
        strike=getattr(base_font, "strike", None),
        color=color,
        vertAlign=getattr(base_font, "vertAlign", None),
        outline=getattr(base_font, "outline", None),
        shadow=getattr(base_font, "shadow", None),
        condense=getattr(base_font, "condense", None),
        extend=getattr(base_font, "extend", None),
        family=2 if force_font_name and any(ord(ch) > 127 for ch in str(font_name or "")) else getattr(base_font, "family", None),
        charset=134 if force_font_name and any(ord(ch) > 127 for ch in str(font_name or "")) else getattr(base_font, "charset", None),
        scheme=None if force_font_name else getattr(base_font, "scheme", None),
    )
    if style.get("color"):
        color_value = _css_color_to_excel(style["color"])
        if color_value:
            font.color = color_value
    return font


def _apply_inline_style_to_xlsx_cell(cell, style_text: str) -> None:
    style = _parse_inline_style(style_text)
    if not style:
        return

    font_keys = {"font-family", "font-weight", "font-style", "text-decoration", "font-size", "color"}
    if any(key in style for key in font_keys):
        cell.font = _build_forced_font_from_css(cell.font, style)

    if style.get("text-align"):
        align_value = style["text-align"].lower()
        if align_value in {"left", "center", "right", "justify"}:
            alignment = copy(cell.alignment)
            alignment.horizontal = align_value
            cell.alignment = alignment

    if style.get("background-color"):
        background_value = str(style.get("background-color") or "").strip().lower()
        from openpyxl.styles import PatternFill
        if background_value in {"transparent", "none", "unset", "initial", "inherit", "rgba(0,0,0,0)", "rgba(0, 0, 0, 0)"}:
            # Clear template/sample-row fills when the preview HTML explicitly says there is no fill.
            cell.fill = PatternFill(fill_type=None)
        else:
            fill_color = _css_color_to_excel(style["background-color"])
            if fill_color:
                cell.fill = PatternFill(fill_type="solid", fgColor=fill_color)


def _assert_not_saving_partial_xlsx_preview(rows, ws) -> None:
    """Prevent partial editor previews from overwriting/exporting as full XLSX files."""
    submitted_rows = len(rows)
    submitted_cols = max((len(row) for row in rows), default=0)
    total_rows = ws.max_row or 0
    total_cols = ws.max_column or 0

    row_preview_was_limited = EXCEL_SOURCE_PREVIEW_ROWS > 0 and total_rows > EXCEL_SOURCE_PREVIEW_ROWS
    col_preview_was_limited = EXCEL_SOURCE_PREVIEW_COLS > 0 and total_cols > EXCEL_SOURCE_PREVIEW_COLS

    # Only block when the source is larger than the configured preview window.
    # Small workbooks can still be intentionally edited down by users.
    if row_preview_was_limited and submitted_rows < total_rows:
        raise HTTPException(
            status_code=409,
            detail=(
                f"The editor submitted {submitted_rows} of {total_rows} rows. Saving a partial preview is blocked. "
                "Download the full results or set EXCEL_SOURCE_PREVIEW_ROWS=0 and reload the full table before saving."
            ),
        )
    if col_preview_was_limited and submitted_cols < total_cols:
        raise HTTPException(
            status_code=409,
            detail=(
                f"The editor submitted {submitted_cols} of {total_cols} columns. Saving a partial preview is blocked. "
                "Download the full results or set EXCEL_SOURCE_PREVIEW_COLS=0 and reload the full table before saving."
            ),
        )


def _save_html_table_as_xlsx(body_html: str, source_filename: str = "", sheet_name: str = "") -> str:
    from backend import editor_html, file_storage
    retained = source_filename.lower().endswith(".xlsx")
    rows, cell_styles = _html_table_to_rows_and_styles(body_html, keep_blank_rows=retained or bool(sheet_name))
    source_path = None
    if source_filename:
        source_path = _resolve_history_file(source_filename)

    if source_path and source_path.suffix.lower() == ".xlsx":
        file_storage.validate_office_archive(source_path, ".xlsx")
        wb = _excel_backend.excel_open_template_workbook(source_path)
    else:
        wb = openpyxl.Workbook()

    try:
        ws = _excel_backend._template_worksheet(wb, sheet_name)
        target_rows = len(rows)
        target_cols = max((len(row) for row in rows), default=0)

        if retained:
            _assert_not_saving_partial_xlsx_preview(rows, ws)
            editor_html.check_size(ws.max_row, ws.max_column)
            if (ws.max_row, ws.max_column) != (target_rows, target_cols):
                if len(wb.worksheets) > 1:
                    raise HTTPException(409, "Keep the worksheet dimensions unchanged to preserve references between sheets.")
                shrinking = target_rows < ws.max_row or target_cols < ws.max_column
                if shrinking and (ws.merged_cells.ranges or any(cell.data_type == "f" for cell in ws._cells.values())):
                    raise HTTPException(409, "Keep the worksheet dimensions unchanged to preserve formulas and merged cells.")
        if ws.max_row > target_rows:
            ws.delete_rows(target_rows + 1, ws.max_row - target_rows)
        if ws.max_column > target_cols:
            ws.delete_cols(target_cols + 1, ws.max_column - target_cols)

        for row_idx, row in enumerate(rows, start=1):
            for col_idx, value in enumerate(row, start=1):
                cell = ws.cell(row=row_idx, column=col_idx)
                if isinstance(cell, openpyxl.cell.cell.MergedCell) or cell.data_type == "f":
                    continue
                if not retained or value != _xlsx_cell_display_text(cell):
                    write_value(cell, value)
                try:
                    style_text = cell_styles[row_idx - 1][col_idx - 1].get("style", "")
                except Exception:
                    style_text = ""
                _apply_inline_style_to_xlsx_cell(cell, style_text)

        output_filename = _table_edit_output_filename(source_filename)
        output_path = history_path(output_filename)
        with result_exports.atomic_output(output_path) as stream:
            wb.save(stream)
        return output_filename
    finally:
        wb.close()



def _set_docx_cell_text_with_style(cell, text: str, style_info: dict | None = None) -> None:
    style_info = style_info or {}
    style = _parse_inline_style(style_info.get("style", ""))
    tag = str(style_info.get("tag", "")).lower()
    cell.text = ""
    paragraph = cell.paragraphs[0] if cell.paragraphs else cell.add_paragraph()
    # Preserve line breaks in cell text.
    parts = str(text if text is not None else "").split("\n")
    for idx, part in enumerate(parts):
        if idx > 0:
            paragraph.add_run().add_break()
        run = paragraph.add_run(part)
        if tag == "th" or style.get("font-weight", "").lower() in {"bold", "bolder", "600", "700", "800", "900"}:
            run.bold = True
        if "italic" in style.get("font-style", "").lower():
            run.italic = True
        if "underline" in style.get("text-decoration", "").lower():
            run.underline = True
        if style.get("font-family"):
            run.font.name = _clean_css_value(style.get("font-family"))
        if style.get("font-size"):
            size = _css_size_to_float(style.get("font-size"))
            if size:
                try:
                    from docx.shared import Pt
                    run.font.size = Pt(size)
                except Exception:
                    pass
    align = str(style.get("text-align") or "").lower()
    if align:
        try:
            from docx.enum.text import WD_ALIGN_PARAGRAPH
            align_map = {
                "left": WD_ALIGN_PARAGRAPH.LEFT,
                "center": WD_ALIGN_PARAGRAPH.CENTER,
                "right": WD_ALIGN_PARAGRAPH.RIGHT,
                "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
            }
            if align in align_map:
                paragraph.alignment = align_map[align]
        except Exception:
            pass


def _select_docx_table_for_rows(document, rows: list[list[str]]):
    """Pick the existing DOCX table that best matches the edited HTML table.

    The editor HTML may contain document paragraphs plus one or more tables.
    When saving back to Word we must not create a fresh document/table if an
    existing generated DOCX is available; otherwise template layout, table
    borders, merged cells, page setup, and surrounding paragraphs are lost.
    """
    if not getattr(document, "tables", None):
        return None

    target_cols = max((len(row) for row in rows), default=0)
    header_values = [normalize_label(value) for value in (rows[0] if rows else []) if str(value or "").strip()]

    best_table = None
    best_score = -10**9
    for table_idx, table in enumerate(document.tables):
        try:
            table_rows = list(table.rows)
        except Exception:
            table_rows = []
        if not table_rows:
            continue

        try:
            table_cols = max((len(row.cells) for row in table_rows), default=0)
        except Exception:
            table_cols = 0

        score = 0
        if target_cols and table_cols == target_cols:
            score += 50
        elif target_cols:
            score -= abs(table_cols - target_cols) * 5

        try:
            first_row_texts = [normalize_label(cell.text) for cell in table_rows[0].cells]
        except Exception:
            first_row_texts = []
        for header in header_values:
            if header and header in first_row_texts:
                score += 8

        # Prefer tables with similar row count, then earlier tables for stability.
        score -= abs(len(table_rows) - len(rows))
        score -= table_idx

        if score > best_score:
            best_score = score
            best_table = table

    return best_table


def _ensure_docx_table_has_size(table, row_count: int, col_count: int) -> None:
    """Grow the existing DOCX table only when needed; avoid shrinking it.

    Shrinking/removing columns can break merged-cell/template structures.
    Preserving the template is more important here, so extra cells remain part
    of the original layout.
    """
    while len(table.rows) < row_count:
        table.add_row()

    try:
        current_cols = max((len(row.cells) for row in table.rows), default=0)
    except Exception:
        current_cols = 0

    if col_count > current_cols:
        try:
            from docx.shared import Inches
            for _ in range(col_count - current_cols):
                table.add_column(Inches(1.2))
        except Exception:
            # If column insertion fails, writing below will simply stop at the
            # available cells rather than destroying the original document.
            pass


def _write_html_rows_into_existing_docx_table(table, rows: list[list[str]], cell_styles: list[list[dict]]) -> None:
    max_cols = max((len(row) for row in rows), default=0)
    _ensure_docx_table_has_size(table, len(rows), max_cols)

    for row_idx, row in enumerate(rows):
        if row_idx >= len(table.rows):
            break
        cells = table.rows[row_idx].cells
        for col_idx, value in enumerate(row):
            if col_idx >= len(cells):
                break
            try:
                style_info = cell_styles[row_idx][col_idx]
            except Exception:
                style_info = {}
            _set_docx_cell_text_with_style(cells[col_idx], value, style_info)


def _save_html_table_as_new_docx(body_html: str, source_filename: str = "") -> str:
    """Fallback only: create a simple DOCX when there is no existing DOCX source."""
    rows, cell_styles = _html_table_to_rows_and_styles(body_html)
    max_cols = max((len(row) for row in rows), default=0)
    if max_cols <= 0:
        raise HTTPException(status_code=400, detail="Cannot save an empty table as a Word document.")

    document = docx.Document()
    table = document.add_table(rows=len(rows), cols=max_cols)
    table.style = "Table Grid"
    _write_html_rows_into_existing_docx_table(table, rows, cell_styles)

    output_filename = _table_edit_docx_output_filename(source_filename)
    output_path = history_path(output_filename)
    with result_exports.atomic_output(output_path) as stream:
        document.save(stream)
    return output_filename


def _save_html_table_as_docx(body_html: str, source_filename: str = "") -> str:
    """Save edited table back into the existing generated DOCX when possible.

    This preserves the original Word document structure instead of rebuilding a
    new document from the HTML table.  The fallback new-table export is used
    only when source_filename is not a DOCX file or cannot be opened.
    """
    rows, cell_styles = _html_table_to_rows_and_styles(body_html)
    max_cols = max((len(row) for row in rows), default=0)
    if max_cols <= 0:
        raise HTTPException(status_code=400, detail="Cannot save an empty table as a Word document.")

    source_path = None
    if source_filename:
        try:
            source_path = _resolve_history_file(source_filename)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise

    if source_path and source_path.suffix.lower() == ".docx":
        from backend import file_storage
        file_storage.validate_office_archive(source_path, ".docx")
        try:
            with source_path.open("rb") as stream:
                document = docx.Document(stream)
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Could not open the original DOCX file.") from exc

        _remove_unnecessary_docx_titles(document)
        target_table = _select_docx_table_for_rows(document, rows)
        if target_table is None:
            # Keep all original content and append a table instead of returning
            # an empty/failing document.  This path should be rare.
            target_table = document.add_table(rows=len(rows), cols=max_cols)
            target_table.style = "Table Grid"

        _write_html_rows_into_existing_docx_table(target_table, rows, cell_styles)

        output_filename = _table_edit_docx_output_filename(source_filename)
        output_path = history_path(output_filename)
        with result_exports.atomic_output(output_path) as stream:
            document.save(stream)
        return output_filename

    return _save_html_table_as_new_docx(body_html, source_filename)


@app.get("/table/edit/source")
async def get_table_edit_source(filename: str, sheet_name: str = ""):
    """Load an Excel result file from test_files into the table editor."""
    target = _resolve_history_file(filename)
    ext = target.suffix.lower()
    if ext != ".xlsx":
        raise HTTPException(status_code=400, detail="The table editor only supports .xlsx results.")
    payload = _xlsx_to_editable_html_payload(target, sheet_name)
    return {
        "filename": target.name,
        "file_type": "xlsx",
        "download_url": result_exports.download_url(target.name),
        **payload,
    }



@app.post("/table/edit/ai-adjust")
async def ai_adjust_table_edit(payload: dict = Body(...)):
    """Adjust the editable result table by a natural-language AI command."""
    command = str(payload.get("command") or "").strip()
    body_html = str(payload.get("html") or "").strip()
    llm_config = payload.get("llm_config") if isinstance(payload.get("llm_config"), dict) else {}
    if llm_config:
        engine_name = _encode_llm_config_from_dict(llm_config, legacy_model=str(payload.get("engine") or payload.get("model") or "DeepSeek"))
    else:
        engine_name = _route_effective_model(legacy_model=str(payload.get("engine") or payload.get("model") or "DeepSeek").strip() or "DeepSeek")

    model_config = _ai_adjust_model_kwargs(engine_name)
    validate_base_url(model_config.get("base_url"), model_config.get("provider_type", "cloud"))
    if not command:
        raise HTTPException(status_code=400, detail="Enter instructions for editing the table.")
    if not body_html:
        raise HTTPException(status_code=400, detail="The editor is empty. Load a table before using AI edits.")

    rows, existing_styles = _html_table_to_rows_and_styles(body_html)
    selection = payload.get("selection") if isinstance(payload.get("selection"), dict) else None
    try:
        adjusted = await run_in_threadpool(_call_ai_adjust_table, rows=rows, command=command,
                                           engine_name=engine_name, selection=selection)
    except ModelRequestError as exc:
        status = 429 if isinstance(exc, model_usage.BudgetExceeded) else 500
        return JSONResponse(status_code=status, content={"detail": str(exc), "error_category": exc.category})
    except Exception as exc:
        raise HTTPException(status_code=500, detail="AI table edit failed. Check the table and try again.") from exc

    adjusted_rows = adjusted.get("rows") or rows
    style_updates = adjusted.get("style_updates") or []
    table_html = _rows_to_editable_table_html(adjusted_rows, style_updates, base_styles=existing_styles)
    return {
        "message": adjusted.get("message") or "AI edits complete.",
        "rows_count": max(len(adjusted_rows) - 1, 0),
        "cols_count": max((len(row) for row in adjusted_rows), default=0),
        "table_html": table_html,
        "html": table_html,
        "style_updates": style_updates,
        "title_style": adjusted.get("title_style") or {},
    }


@app.post("/table/edit/save")
async def save_table_edit(payload: dict = Body(...)):
    """Save the edited result table. DOCX tasks stay DOCX; XLSX tasks stay XLSX. PDF output has been removed."""
    source_filename = str(payload.get("source_filename") or "").strip()
    template_filename = safe_filename(payload["template_filename"]) if payload.get("template_filename") else ""
    output_kind = str(payload.get("output_kind") or payload.get("expected_output") or "").strip().lower()
    expected_extension = str(payload.get("expected_extension") or "").strip().lower()
    body_html = str(payload.get("html") or "").strip()
    if not body_html:
        raise HTTPException(status_code=400, detail="Cannot save an empty document.")

    if output_kind == "pdf" or expected_extension == ".pdf":
        raise HTTPException(status_code=400, detail="PDF output is unavailable. Select Excel or Word.")

    should_save_docx = (
        output_kind.startswith("docx")
        or output_kind == "word"
        or expected_extension == ".docx"
        or source_filename.lower().endswith(".docx")
        or template_filename.lower().endswith(".docx")
    )

    if should_save_docx:
        output_filename = _save_html_table_as_docx(body_html, source_filename)
        return {
            "message": "Edited table saved as a Word document.",
            "filename": output_filename,
            "download_url": result_exports.download_url(output_filename),
        }

    output_filename = _save_html_table_as_xlsx(body_html, source_filename, str(payload.get("sheet_name") or ""))
    return {
        "message": "Edited table saved as an Excel workbook.",
        "filename": output_filename,
        "download_url": result_exports.download_url(output_filename),
    }


@app.get("/document/edit/source")
async def get_document_edit_source(filename: str, sheet_name: str = ""):
    """Load a generated result file from test_files into the document editor."""
    target = _resolve_history_file(filename)
    ext = target.suffix.lower()
    if ext == ".docx":
        editable_html = _docx_to_editable_html(target)
        return {
            "filename": target.name,
            "file_type": ext.lstrip("."),
            "html": editable_html,
            "download_url": result_exports.download_url(target.name),
            "preview_limited": False,
        }
    elif ext == ".xlsx":
        payload = _xlsx_to_editable_html_payload(target, sheet_name)
        return {
            "filename": target.name,
            "file_type": ext.lstrip("."),
            "download_url": result_exports.download_url(target.name),
            **payload,
        }
    elif ext in {".doc", ".html", ".htm", ".txt"}:
        editable_html = _plain_or_html_file_to_editable_html(target)
        return {
            "filename": target.name,
            "file_type": ext.lstrip("."),
            "html": editable_html,
            "download_url": result_exports.download_url(target.name),
            "preview_limited": False,
        }
    else:
        raise HTTPException(status_code=400, detail="This file format does not support document editing.")


@app.post("/document/edit/save")
async def save_document_edit(payload: dict = Body(...)):
    """Save editor HTML as a Word-compatible result file in test_files."""
    from backend import editor_html
    source_filename = str(payload.get("source_filename") or "").strip()
    if source_filename:
        _resolve_history_file(source_filename)

    body_html = editor_html.fragment(str(payload.get("html") or "")).strip()
    if not body_html:
        raise HTTPException(status_code=400, detail="Cannot save an empty document.")

    output_filename = _history_output_filename(source_filename)
    output_path = history_path(output_filename)
    with result_exports.atomic_output(output_path) as stream:
        stream.write(("\ufeff" + _wrap_word_compatible_html(body_html)).encode("utf-8"))

    return {
        "message": "Edited document saved.",
        "filename": output_filename,
        "download_url": result_exports.download_url(output_filename),
    }


@app.get("/download/{filename}")
async def download_file(filename: str):
    return download_history_file(filename)


@app.post("/autofill/preview")
def preview_template_mapping(
    template_file: UploadFile = File(...),
    task_ids: str = Form(""),
    task_id: str = Form(""),
    sheet_name: str = Form(""),
    batch: bool = Form(False),
    db: Session = Depends(main_excel.get_db),
):
    """Read the same records and template layout as filling, without writing a file."""
    validate_upload(template_file, TEMPLATE_TYPES)
    ids = _normalize_task_ids_value(task_ids or task_id)
    if not ids:
        raise HTTPException(400, "No task IDs provided.")
    word = use_main_docx(template_file)
    skipped = 0
    if word and len(ids) == 1 and not batch:
        preview = main_docx.preview_template(ids[0], template_file, db)
    else:
        if len(ids) == 1 and not batch:
            records = [main_excel.template_record(ids[0], db)]
        else:
            results, summary = _batch_export_data(",".join(ids), db)
            records = [data for _, _, data in results]
            skipped = summary["skipped"]
        preview = (main_docx.preview_batch_template(records, template_file) if word else
                   main_excel.preview_template(records, template_file, sheet_name=sheet_name))
    return {**preview, "format": "docx" if word else "xlsx", "skipped_tasks": skipped}


@app.post("/autofill")
async def auto_fill_template(
    task_id: str = Form(...),
    template_file: UploadFile = File(...),
    mapping: str = Form(""),
    sheet_name: str = Form(""),
    db: Session = Depends(main_excel.get_db)
):
    overrides = parse_mapping(mapping)
    if use_main_docx(template_file):
        return await main_docx.auto_fill_template(task_id=task_id, template_file=template_file, db=db, mapping=overrides)
    validate_upload(template_file, {".xlsx"})
    return main_excel.fill_single_template(task_id, template_file, db, overrides, sheet_name=sheet_name)


@app.post("/autofill/batch")
async def batch_auto_fill_template(
    task_ids: str = Form(...),
    template_file: UploadFile = File(...),
    mapping: str = Form(""),
    sheet_name: str = Form(""),
    db: Session = Depends(main_excel.get_db)
):
    validate_upload(template_file, TEMPLATE_TYPES)
    results, summary = _batch_export_data(task_ids, db)
    payloads = [data for _, _, data in results]
    overrides = parse_mapping(mapping)
    if use_main_docx(template_file):
        result = main_docx.fill_batch_template(payloads, template_file, mapping=overrides)
    else:
        result = main_excel.fill_batch_template(payloads, template_file, mapping=overrides, sheet_name=sheet_name)
    unmatched = result.pop("skipped_tasks", [])
    if unmatched:
        summary["exported"] -= len(unmatched)
        summary["skipped"] += len(unmatched)
        summary["reasons"]["template_mismatch"] = len(unmatched)
        summary["items"].extend({"index": results[i][0], "reason": "template_mismatch"} for i in unmatched[:50])
        summary["items"] = sorted(summary["items"], key=lambda item: item["index"])[:50]
    return {**result, "export_summary": summary}
