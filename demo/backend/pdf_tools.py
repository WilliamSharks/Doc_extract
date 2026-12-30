"""Stateless PDF workspace. Uploads and outputs never enter extraction history or the model gateway."""
import base64
from contextlib import closing
from datetime import datetime
from io import BytesIO
import json
import math
from pathlib import Path
import re
import threading
from urllib.parse import quote
from zipfile import ZipFile

from fastapi import APIRouter, File, Form, Header, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from backend.file_storage import max_batch_files, max_upload_bytes, safe_filename, validate_office_archive
from backend.local_config import PROJECT_ROOT
from backend.pdf_tool_common import (
    _pdfium_lock, checkpoint, current_job, file_progress, pdfium_document, reader_scope,
    source_view, validation_reader,
)


router = APIRouter(prefix="/pdf-tools")
PAGES = {"compress", "merge", "nup", "split", "tile", "organize", "insert", "blank",
         "rotate", "delete", "extract", "crop", "width", "invoice"}
MARKS = {"stamp", "watermark", "numbers", "pdf-image", "image-pdf", "images"}
OFFICE = {"word-pdf": ".docx", "excel-pdf": ".xlsx", "ppt-pdf": ".pptx",
          "pdf-word": ".pdf", "pdf-excel": ".pdf", "pdf-ppt": ".pdf"}
TOOLS = PAGES | MARKS | OFFICE.keys() | {"encrypt", "unlock"}
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff", ".tif", ".gif"}
MEDIA = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
         ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
MAX_INPUT = 64 * 1024 * 1024
MAX_OUTPUT = 128 * 1024 * 1024
# Bound in-memory uploads. Share all three slots, but keep the last one
# available to thumbnails and preflight even with multiple long-running jobs.
_slots = threading.BoundedSemaphore(3)
_work_slots = threading.BoundedSemaphore(2)
_jobs = {}
_job_lock = threading.Lock()


class _Job:
    def __init__(self):
        self.cancelled = threading.Event()
        self.notes = []
        self.review = {}
        self.ocr_boxes = []
        self.progress, self.base, self.span = 0, 0, 5


def _validate_job_id(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "任务编号无效。")


@router.post("/progress")
async def progress(x_pdf_job: str = Header(...)):
    _validate_job_id(x_pdf_job)
    with _job_lock:
        job = _jobs.get(x_pdf_job)
        return {"active": bool(job), "percent": job.progress if job else 0}


@router.post("/cancel")
async def cancel(x_pdf_job: str = Header(...)):
    _validate_job_id(x_pdf_job)
    with _job_lock:
        job = _jobs.get(x_pdf_job)
        if job:
            job.cancelled.set()
        return {"cancelled": bool(job)}


@router.get("")
def toolbox():
    return FileResponse(PROJECT_ROOT / "pdf-tools.html", media_type="text/html")


@router.post("/capabilities")
def local_components():
    from backend.pdf_tool_inspect import capabilities
    return capabilities()


def _geometry(key, values):
    if not isinstance(values, list) or len(values) > 24 or any(
        type(v) not in (int, float) or not 0 <= v <= 1 for v in values
    ):
        raise ValueError
    if key == "cropBox":
        if len(values) != 4 or values[0] >= values[2] or values[1] >= values[3]:
            raise ValueError
    elif key not in ("cutsX", "cutsY") or sorted(set(values)) != values or 0 in values or 1 in values:
        raise ValueError


def _options(raw):
    if len(raw) > 256 * 1024:
        raise HTTPException(413, "工具参数过长。")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or len(data) > 40:
            raise ValueError
        for key, value in data.items():
            if key == "stamps":
                allowed = {"text", "shape", "font", "size", "color", "position", "margin", "opacity",
                           "angle", "width", "x", "y", "markEdits", "imageIndex", "pages"}
                if not isinstance(value, list) or not 1 <= len(value) <= 8:
                    raise ValueError
                for layer in value:
                    if not isinstance(layer, dict) or set(layer) - allowed:
                        raise ValueError
                    if "imageIndex" in layer and (
                            type(layer["imageIndex"]) is not int or not 0 <= layer["imageIndex"] < 8):
                        raise ValueError
                    _options(json.dumps(layer, ensure_ascii=False))
            elif key == "ocrRegions":
                if not isinstance(value, dict) or len(value) > 200:
                    raise ValueError
                for page, box in value.items():
                    if not re.fullmatch(r"[1-9][0-9]{0,2}|1000", page):
                        raise ValueError
                    _geometry("cropBox", box)
            elif key == "ocrOnlyPages":
                regions = data.get("ocrRegions")
                if (not isinstance(regions, dict) or not isinstance(value, list) or len(value) > 200
                        or any(type(p) is not int or str(p) not in regions for p in value)):
                    raise ValueError
            elif key == "insertPlan":
                if not isinstance(value, list) or len(value) > 99:
                    raise ValueError
                for item in value:
                    if (not isinstance(item, dict) or set(item) - {"after", "pages"}
                            or type(item.get("after")) is not int or not 0 <= item["after"] <= 1000
                            or not isinstance(item.get("pages", ""), str) or len(item.get("pages", "")) > 8192):
                        raise ValueError
            elif key in ("pageEdits", "markEdits"):
                if not isinstance(value, dict) or len(value) > 1000:
                    raise ValueError
                for page, edit in value.items():
                    if not re.fullmatch(r"[1-9][0-9]{0,2}|1000", page) or not isinstance(edit, dict):
                        raise ValueError
                    for field, coords in edit.items():
                        if key == "pageEdits":
                            _geometry(field, coords)
                        elif (field not in ("x", "y", "size", "width")
                              or type(coords) not in (int, float) or not 0 <= coords <= 500):
                            raise ValueError
            elif key in ("cropBox", "cutsX", "cutsY"):
                _geometry(key, value)
            elif key in ("order", "rotations"):
                if not isinstance(value, list) or len(value) > 1000 or any(type(i) is not int for i in value):
                    raise ValueError
            elif key == "frameRanges":
                if (not isinstance(value, list) or not 1 <= len(value) <= 100
                        or any(not isinstance(r, str) or len(r) > 8192 or re.search(r"[\x00\ud800-\udfff]", r)
                               for r in value)):
                    raise ValueError
            elif key == "skipImages":
                if (not isinstance(value, str) or len(value) > 12800 or
                        any(not re.fullmatch(r"[1-9][0-9]{0,3}\.[1-9][0-9]{0,5}", pair)
                            for pair in value.split(",") if pair)):
                    raise ValueError
            elif isinstance(value, str):
                if len(value) > (8192 if key in ("pages", "groups", "insertPages", "replacePages") else 512) or re.search(r"[\x00\ud800-\udfff]", value):
                    raise ValueError
            elif type(value) not in (int, float, bool) or not (-1000000 <= value <= 1000000):
                raise ValueError
        for key in ("password", "newPassword"):
            pwd = data.get(key, "")
            if not isinstance(pwd, str) or len(pwd.encode()) > 127:
                raise ValueError
        return data
    except (ValueError, RecursionError, OverflowError):
        raise HTTPException(400, "请检查参数。密码最长为 127 个 UTF-8 字节。") from None


def _read_files(action, uploads):
    single = action in ("organize", "preview", "blanks", "inspect", "pictures", "image-proof", "impact",
                        "compress-analysis")
    if not 1 <= len(uploads) <= (1 if single else min(100, max_batch_files())):
        raise HTTPException(400, "请检查文件数量。")
    if action in ("merge", "insert", "replace-proof") and len(uploads) < 2:
        raise HTTPException(400, "请至少选择两份 PDF。")
    total = 0
    for i, upload in enumerate(uploads):
        name = safe_filename(upload.filename)
        ext = Path(name).suffix.lower()
        allowed = {OFFICE.get(action, ".pdf")}
        if action in ("word-pdf", "excel-pdf", "ppt-pdf"):
            allowed.add(OFFICE[action][:-1])
        if action in ("image-pdf", "image-proof"):
            allowed = IMAGE_TYPES
        elif i > 0 and (action == "stamp" or (action == "watermark" and i == len(uploads) - 1)):
            allowed |= IMAGE_TYPES
        if ext not in allowed:
            raise HTTPException(415, "文件类型与所选工具不符。")
        size = upload.file.seek(0, 2)
        total += size
        if not size or size > max_upload_bytes() or total > MAX_INPUT:
            raise HTTPException(413, "文件为空、超过单文件限制，或文件合计超过 64 MiB。")
        upload.file.seek(0)
        raw = upload.file.read(size)
        if ext in (".docx", ".xlsx", ".pptx"):
            validate_office_archive(BytesIO(raw), ext)
        if ext in (".doc", ".xls", ".ppt") and not raw.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
            raise HTTPException(415, "旧版 Office 文件格式无效，请确认文件完整且未更改扩展名。")
        yield name, raw


def _pdf(raw, password, action, new_password):
    from pypdf import PasswordType, PdfWriter
    if not raw.startswith(b"%PDF-"):
        raise HTTPException(415, "不是可读取的 PDF 文件。")
    handoff = action in PAGES or action in {
        "preview", "inspect", "impact", "layout-proof", "replace-proof", "compress-analysis",
        "pdf-image", "watermark", "stamp", "numbers", "mark-check",
    }
    with validation_reader(raw, handoff=handoff) as reader:
        if reader.is_encrypted:
            if not password or reader.decrypt(password) != PasswordType.OWNER_PASSWORD:
                raise HTTPException(422, "请提供正确的 PDF 所有者密码。")
        elif action == "unlock":
            raise HTTPException(422, "该 PDF 没有密码保护。")
        count = len(reader.pages)
        if not 1 <= count <= 1000:
            raise HTTPException(413, "每次最多处理 1000 页，不能使用空文档。")
        if reader.is_encrypted or action == "encrypt":
            writer = PdfWriter(clone_from=reader)
            if action == "encrypt":
                if not new_password.strip():
                    raise HTTPException(400, "请设置打开 PDF 所需的新密码。")
                writer.encrypt(new_password, algorithm="AES-256")
                writer.pdf_header = "%PDF-2.0"
            with BytesIO() as output:
                writer.write(output)
                raw = output.getvalue()
    return raw, count


def _preview(raw, options):
    offset = options.get("offset", 0)
    large = options.get("detail") is True
    proof = options.get("compare") is True
    if proof:
        zoom = options.get("zoom", 1)
        cx, cy = options.get("focusX", .5), options.get("focusY", .5)
        if (not large or type(zoom) is not int or zoom not in (1, 2, 4, 8)
                or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in (cx, cy))):
            raise ValueError("请检查放大倍数和预览中心。")
    with source_view(raw) as reader, pdfium_document(raw, forms=True) as (doc, count):
        if type(offset) is not int or not 0 <= offset < count:
            raise ValueError("预览页码无效。")
        thumbnails, sizes = [], []
        pages = reader.pages
        for idx in range(offset, min(offset + (1 if large else 12), count)):
            checkpoint()
            unit = float(pages[idx].user_unit)
            if not 0 < unit <= 75000:
                raise ValueError("页面单位无效。")
            with _pdfium_lock, closing(doc[idx]) as page:
                width, height = page.get_size()
                if any(not math.isfinite(v) or not 0 < v <= 100000 for v in (width, height)):
                    raise ValueError("页面尺寸超出预览范围。")
                sizes.append([width * unit, height * unit])
                scale = (1350 if large else 240) / max(width, height)
                crop = (0, 0, 0, 0)
                if proof:
                    # Render the same viewport on each PDF. Bound the bitmap even at 8x.
                    # PDFium expects left, bottom, right, top in page coordinates.
                    scale *= zoom
                    def margins(size, center):
                        trim = max(0, math.ceil(size*scale) - max(1, math.ceil(size*scale/zoom)))
                        before = min(trim, max(0, round(center * size*scale - size*scale/(2*zoom))))
                        return max(0, before - .5)/scale, max(0, trim-before - .5)/scale
                    left, right = margins(width, cx)
                    top, bottom = margins(height, cy)
                    crop = (left, bottom, right, top)
                with closing(page.render(scale=scale, crop=crop, draw_annots=True)) as bitmap, bitmap.to_pil() as image:
                    rgb = image.convert("RGB")
            with rgb, BytesIO() as image:
                if proof:
                    rgb.save(image, format="PNG")
                else:
                    rgb.save(image, format="JPEG", quality=90 if large else 78)
                thumbnails.append(base64.b64encode(image.getvalue()).decode("ascii"))
        return {"total": count, "offset": offset, "thumbnails": thumbnails, "sizes": sizes}


def _output_name(name):
    # Keep room for numbered collisions in a ZIP, including for 255-byte input names.
    if len(name.encode()) > 239:
        path = Path(name)
        stem = path.stem.encode()
        name = stem[:176].decode(errors="ignore") + "-" + stem[-48:].decode(errors="ignore") + path.suffix
    return safe_filename(name)


class _ArchiveParts:
    """Seekable sink for ZIP_STORED. Keep payloads by reference, in order.

    ZipFile rewrites each local header after computing the CRC. Keeping that
    header in place avoids data descriptors, so the browser can still preview
    individual entries without reading the full archive.
    """
    def __init__(self):
        self.parts = {}
        self.position = self.size = 0

    def tell(self):
        return self.position

    def seek(self, offset):
        if offset != self.size and offset not in self.parts:
            raise ValueError("Invalid archive offset")
        self.position = offset
        return offset

    def write(self, data):
        if not data:
            return 0
        if self.position < self.size and len(self.parts[self.position]) != len(data):
            raise ValueError("Invalid archive header")
        self.parts[self.position] = data
        self.position += len(data)
        self.size = max(self.size, self.position)
        return len(data)

    def flush(self):
        pass


_SEND_CHUNK = 256 * 1024


async def _download_chunks(parts):
    # All validation and ZIP finalization have already succeeded. Yield
    # bounded bytes so the local HTTP stack never has to buffer a huge frame.
    for part in parts:
        for start in range(0, len(part), _SEND_CHUNK):
            yield part[start:start + _SEND_CHUNK]


def _download(action, outputs):
    if not outputs:
        raise ValueError("没有可导出的内容。")
    if len(outputs) == 1:
        name, data = outputs[0]
        name = _output_name(name)
        mime = MEDIA.get(Path(name).suffix.lower(), "application/octet-stream")
        parts, length = (data,), len(data)
    else:
        buffer = _ArchiveParts()
        seen = set()
        suffixes = {}
        with ZipFile(buffer, "w") as archive:
            for filename, content in outputs:
                checkpoint()
                name = _output_name(filename)
                path = Path(name)
                key = name.casefold()
                index = suffixes.get(key, 1)
                while name.casefold() in seen:
                    index += 1
                    name = f"{path.stem} ({index}){path.suffix}"
                suffixes[key] = index
                seen.add(name.casefold())
                archive.writestr(name, content)
        # Only fixed tool IDs and the output count enter the archive's name.
        # Keep it independent of input paths, PDF text and user parameters.
        tool = action if action in TOOLS else "PDF"
        name = safe_filename(f"{tool[:24]}-{len(outputs)}-files-{datetime.now():%Y%m%d-%H%M}.zip")
        parts, length, mime = buffer.parts.values(), buffer.size, "application/zip"
    if length > MAX_OUTPUT:
        raise HTTPException(413, "输出超过 128 MiB，请分批处理。")
    headers = {
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
        "X-PDF-Output-Count": str(len(outputs)),
        "Content-Length": str(length),
    }
    if length <= _SEND_CHUNK:
        return Response(b"".join(parts), media_type=mime, headers=headers)
    return StreamingResponse(_download_chunks(parts), media_type=mime, headers=headers)


@reader_scope()
def _process(action, uploads, options):
    inputs, outputs = [], []
    pages = size = 0
    password = options.pop("password", "")
    new_password = options.pop("newPassword", "")
    mark = options.pop("mark", None) if action in ("preview", "mark-check") else None
    if action == "mark-check" and mark not in ("watermark", "stamp"):
        raise HTTPException(400, "请检查预览内容。")
    if action == "slide":
        from backend.pdf_office_import import slide_proof
        if len(uploads) != 1:
            raise HTTPException(400, "请选择一份演示文稿。")
        name, data = next(_read_files("ppt-pdf", uploads))
        return slide_proof(name, data, options.get("offset", 0), visible_only=options.get("visibleOnly") is True)
    if mark is not None and (mark not in ("watermark", "stamp", "numbers")
                             or len(uploads) > (9 if mark == "stamp" else 2)):
        raise HTTPException(400, "请检查预览内容。")
    for name, data in _read_files(mark or action, uploads):
        checkpoint(len(inputs), len(uploads))
        if name.lower().endswith(".pdf"):
            data, count = _pdf(data, password, action, new_password)
            pages += count
            if pages > 1000:
                raise HTTPException(413, "文件合计超过 1000 页。")
        inputs.append((name, data))
    if action == "image-proof":
        from backend.pdf_marks import image_proof
        return image_proof(inputs[0][1], offset=options.get("offset", 0))
    if action == "layout-proof":
        from backend.pdf_pages import layout_proof
        return layout_proof(inputs, options, _preview)
    if action == "compress-analysis":
        from backend.pdf_compression import compression_analysis
        return compression_analysis(inputs[0][1])
    if action == "replace-proof":
        from backend.pdf_pages import replacement_proof
        return replacement_proof(inputs, options, _preview)
    if action in ("preview", "mark-check"):
        if mark:
            from backend.pdf_marks import process
            if any(name.lower().endswith(".pdf") for name, _ in inputs[1:]):
                raise HTTPException(400, "预览仅支持一份 PDF。")
            job = current_job.get()
            if action == "mark-check":
                process(mark, inputs, options, check_only=True)
                return {"markRisks": getattr(job, "mark_risks", []),
                        "riskPages": sorted(getattr(job, "mark_risk_pages", [])),
                        "notes": job.notes if job else []}
            index = options.get("offset", 0)
            if type(index) is not int or not 0 <= index < pages:
                raise HTTPException(400, "请检查预览页码。")
            proof = process(mark, inputs, options, proof_page=index)[0][1]
            preview = _preview(proof, {"detail": True})
            preview.update(offset=index, total=pages)
            if getattr(job, "mark_risks", None):
                preview["markRisks"] = job.mark_risks
            if job and job.notes:
                preview["notes"] = job.notes[:6]
            return preview
        return _preview(inputs[0][1], options)
    if action == "impact":
        from backend.pdf_pages import page_impact
        target = options.pop("operation", None)
        if target not in ("delete", "split", "extract", "organize", "tile"):
            raise ValueError("请检查预检操作。")
        return page_impact(target, inputs[0][1], options)
    if action == "blanks":
        from backend.pdf_pages import blank_pages
        return {"total": pages, "pages": blank_pages(inputs[0][1], tolerant=options.get("tolerant") is True)}
    if action in ("inspect", "pictures"):
        from backend.pdf_tool_inspect import inspect_pdf, pictures
        if action == "pictures":
            return pictures(inputs[0][1], options)
        return inspect_pdf(inputs[0][1], options.get("estimateOCR") is True)
    if action in {"encrypt", "unlock"}:
        suffix = "protected" if action == "encrypt" else "unlocked"
        outputs = [(f"{Path(name).stem}-{suffix}.pdf", data) for name, data in inputs]
        if sum(len(data) for _, data in outputs) > MAX_OUTPUT:
            raise HTTPException(413, "输出超过 128 MiB，请分批处理。")
        return _download(action, outputs)
    if action in PAGES:
        from backend.pdf_pages import process
    elif action in MARKS:
        from backend.pdf_marks import process
    else:
        from backend.pdf_office import process
    if action in MARKS or action in OFFICE or action in {"merge", "insert", "invoice"}:
        batches = [inputs]
    else:
        batches = [[item] for item in inputs]
    for index, batch in enumerate(batches):
        file_progress(index, len(batches))
        for name, data in process(action, batch, options.copy()):
            if action in ("word-pdf", "ppt-pdf", "excel-pdf") and len(batch) == 1 and options.get("audit") is True:
                from backend.pdf_tool_inspect import office_notes
                office_notes(*batch[0], data, options)
            size += len(data)
            if size > MAX_OUTPUT or len(outputs) >= 1000:
                raise HTTPException(413, "输出超过 128 MiB 或 1000 个文件，请分批处理。")
            outputs.append((name, data))
    checkpoint(1, 1)
    return _download(action, outputs)


@router.post("/{action}")
def run_tool(action: str, files: list[UploadFile] = File(...), options: str = Form("{}"),
             x_pdf_job: str | None = Header(None)):
    if action not in TOOLS and action not in ("preview", "blanks", "inspect", "pictures", "slide",
                                              "image-proof", "layout-proof", "impact", "compress-analysis",
                                              "replace-proof", "mark-check"):
        raise HTTPException(404, "未知的 PDF 工具。")
    if x_pdf_job is not None:
        _validate_job_id(x_pdf_job)
    work = action not in ("preview", "inspect")
    if work and not _work_slots.acquire(blocking=False):
        raise HTTPException(429, "PDF 工具正在处理其他文件，请稍后重试。")
    if not _slots.acquire(blocking=False):
        if work:
            _work_slots.release()
        raise HTTPException(429, "PDF 工具正在处理其他文件，请稍后重试。")
    job = _Job()
    token = current_job.set(job)
    try:
        if x_pdf_job:
            with _job_lock:
                if x_pdf_job in _jobs:
                    raise HTTPException(409, "任务已在处理。")
                _jobs[x_pdf_job] = job
        checkpoint()
        result = _process(action, files, _options(options))
        checkpoint()
        # Independent of the human-readable note limit, even for 1,000 pages.
        if job.review and isinstance(result, Response):
            result.headers["X-PDF-Review"] = json.dumps(job.review, separators=(",", ":"))
        if job.ocr_boxes and isinstance(result, Response):
            # Only page numbers and normalized coordinates, never OCR strings.
            result.headers["X-PDF-OCR-Boxes"] = json.dumps(job.ocr_boxes, separators=(",", ":"))
        if isinstance(result, Response) and job.notes:
            notes = list(job.notes)
            while notes:
                ui = notes + ([f"另有 {len(job.notes)-len(notes)} 条提示，请复核结果。"]
                              if len(notes) < len(job.notes) else [])
                encoded = quote(json.dumps(ui, ensure_ascii=False), safe="")
                if len(encoded) < 5500:
                    result.headers["X-PDF-Notes"] = encoded
                    break
                notes.pop()
        return result
    except HTTPException:
        raise
    except ImportError:
        raise HTTPException(503, "缺少 PDF 组件，请安装项目 requirements.txt 中的依赖。") from None
    except ValueError as exc:
        # Do not expose arbitrary library errors, document text or submitted passwords.
        detail = str(exc)
        if len(detail) > 180 or not re.search(r"[\u3400-\u9fff]", detail):
            detail = "无法处理文件，请检查文档和选项。"
        raise HTTPException(422, detail) from None
    except Exception:
        raise HTTPException(422, "无法处理此文件，请检查文件格式、密码和页面范围。") from None
    finally:
        current_job.reset(token)
        if x_pdf_job:
            with _job_lock:
                if _jobs.get(x_pdf_job) is job:
                    del _jobs[x_pdf_job]
        _slots.release()
        if work:
            _work_slots.release()
        if job.cancelled.is_set():
            raise HTTPException(409, "已取消该 PDF 任务。") from None
