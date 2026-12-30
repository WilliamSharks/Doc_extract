"""Read-only, request-scoped preflights for the local toolbox. No extraction state."""
from base64 import b64encode
from contextlib import closing, nullcontext
from importlib.util import find_spec
from io import BytesIO
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
from zipfile import ZipFile

from backend.pdf_tool_common import (
    _pdfium_lock, bitmap_image, checkpoint, page_numbers, pdfium_document, pdfium_page, source_view, warn,
)


def capabilities():
    from backend.file_storage import max_batch_files, max_upload_bytes
    from backend.pdf_office_import import _soffice
    ocr = ""
    try:
        spec = find_spec("rapidocr")
        if spec and spec.origin and find_spec("onnxruntime"):
            models = Path(spec.origin).parent / "models"
            if all((models / name).is_file() for name in (
                "PP-OCRv6_det_small.onnx", "PP-OCRv6_rec_small.onnx", "ch_ppocr_mobile_v2.0_cls_mobile.onnx"
            )):
                ocr = "RapidOCR"
        if not ocr and (exe := shutil.which("tesseract")):
            result = subprocess.run([exe, "--list-langs"], capture_output=True, timeout=4,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            langs = set(result.stdout.decode(errors="replace").splitlines()) & {"eng","chi_sim","chi_tra"}
            if langs:
                ocr = "Tesseract · " + ", ".join(sorted(langs))
    except (OSError, ImportError, ValueError, subprocess.SubprocessError):
        pass
    winfonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    fonts = [name for name, file in (("微软雅黑", "msyh.ttc"), ("宋体", "simsun.ttc"), ("楷体", "simkai.ttf"))
             if (winfonts / file).is_file()]
    return {"native": bool(_soffice()), "ocr": ocr, "fonts": fonts, "upload": max_upload_bytes(),
            "batch": min(100, max_batch_files())}


def inspect_pdf(data, estimate_ocr=False):
    import pypdfium2 as pdfium
    sizes, scans = [], []
    with source_view(data) as reader, pdfium_document(data) as (doc, count):
        pages = reader.pages
        scan = estimate_ocr and count <= 200
        for index in range(count):
            checkpoint(index, count)
            unit = float(pages[index].user_unit)
            # Dimensions alone do not require a live PDFium page object.
            with _pdfium_lock, (closing(doc[index]) if scan else nullcontext()) as page:
                w, h = page.get_size() if scan else doc.get_page_size(index)
                if not (0 < unit <= 75000 and all(0 < v <= 100000 for v in (w, h))):
                    raise ValueError("页面尺寸异常，无法预检。")
                sizes.append([w * unit, h * unit])
                if scan:
                    with closing(page.get_textpage()) as text:
                        sparse = text.count_chars() < 40
                    if sparse or any((lambda r: abs((r[2]-r[0])*(r[3]-r[1])) > .35*w*h)(o.get_bounds())
                                     for o in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])):
                        scans.append(index + 1)
    return {"sizes": sizes, "total": len(sizes), "possibleScans": scans}


def pictures(data, options):
    """Return small proofs only. Never allocate a PDF-sized contact sheet."""
    import pypdfium2 as pdfium
    from PIL import Image
    from backend.pdf_marks import image_objects, image_window, visible_captures, _Batch
    offset = options.get("offset", 0)
    if type(offset) is not int or not 0 <= offset <= 1000:
        raise ValueError("请检查图片序号。")
    rows, count, pixels = [], 0, 0
    visible = options.get("visibleImages") is True
    with pdfium_document(data, forms=visible) as (doc, total):
        if visible:
            budget = _Batch()
        for i in page_numbers(options.get("pages", ""), total):
            checkpoint()
            with pdfium_page(doc, i) as page:
                if visible:
                    with closing(visible_captures(page, budget)) as images:
                        for j, screen, (l, t, r, b) in images:
                            count += 1
                            if count <= offset:
                                continue
                            if len(rows) == 12 or count > 1000:
                                return {"items": rows, "more": count <= 1000}
                            with screen.crop((l, t, r, b)) as src:
                                src.thumbnail((230, 230), Image.Resampling.LANCZOS)
                                out = BytesIO()
                                src.convert("RGB").save(out, format="JPEG", quality=82)
                                rows.append(dict(page=i+1, number=j, width=r-l, height=b-t,
                                                 thumb=b64encode(out.getvalue()).decode()))
                    continue
                for j, obj in enumerate(image_objects(page), 1):
                    with _pdfium_lock:
                        window = image_window(page, obj, options)
                    if not window:
                        continue
                    count += 1
                    if count <= offset:
                        continue
                    if len(rows) == 12 or count > 1000:
                        return {"items": rows, "more": count <= 1000}
                    with _pdfium_lock:
                        w, h = obj.get_px_size()
                    l, t, r, b = window
                    item = {"page": i+1, "number": j, "width": r-l, "height": b-t}
                    if 0 < w*h <= 25000000 and max(w,h) <= 20000 and pixels+w*h <= 120000000:
                        pixels += w*h
                        scale = 1 if window != (0, 0, w, h) else min(1, 230 / max(w, h))
                        with _pdfium_lock:
                            obj.set_matrix(pdfium.PdfMatrix(a=max(1, w*scale), d=max(1, h*scale)))
                            crop = window if window != (0, 0, w, h) else None
                            src = bitmap_image(obj.get_bitmap(render=True, scale_to_original=False), crop)
                        with src:
                            src.thumbnail((230, 230), Image.Resampling.LANCZOS)
                            out = BytesIO()
                            src.convert("RGB").save(out, format="JPEG", quality=82)
                            item["thumb"] = b64encode(out.getvalue()).decode()
                    rows.append(item)
    return {"items": rows, "more": False}


def _source_metrics(name, data):
    """Read declared fonts and reference page counts, never evaluate document content."""
    from backend.pdf_office_import import _xml
    fonts, style_fonts, points, total = set(), set(), [], None
    if not name.lower().endswith((".docx", ".xlsx", ".pptx")):
        return [], points, total
    with ZipFile(BytesIO(data)) as archive:
        for member in archive.infolist():
            if member.file_size > 4*1024*1024 or not re.fullmatch(
                    r"docProps/app\.xml|word/(?:styles|document|header\d+|footer\d+)\.xml|ppt/slides/slide\d+\.xml|xl/styles\.xml",
                    member.filename):
                continue
            root = _xml(archive.read(member))
            if member.filename == "docProps/app.xml":
                key = "Slides" if name.lower().endswith(".pptx") else "Pages"
                val = root.findtext("{*}"+key)
                if val and val.isdecimal() and len(val) < 5:
                    total = int(val)
                continue
            for node in root.iter():
                if not isinstance(node.tag, str):
                    continue
                tag = node.tag.split("}")[-1]
                # Word's w:name is a paragraph/character style label, not a font.
                # Only spreadsheet font records declare a family via <name val="...">.
                if tag in ("rFonts", "latin", "ea") or (tag == "cs" and "typeface" in node.attrib) or (
                        tag == "name" and member.filename == "xl/styles.xml"):
                    for k, v in node.attrib.items():
                        if k.split("}")[-1] in ("ascii", "hAnsi", "eastAsia", "cs", "typeface", "val") and re.fullmatch(
                                r"[\w \-]{2,50}", v):
                            target = style_fonts if member.filename == "word/styles.xml" else fonts
                            target.add(v)
                if tag == "sz" and member.filename == "xl/styles.xml":
                    size = float(node.get("val", 0))
                    if 1 <= size <= 100:
                        points.append(size)
    return sorted(fonts) + sorted(style_fonts - fonts), points, total


def office_notes(name, source, pdf, options):
    """Estimate print scaling from actual glyph sizes in the rendered PDF."""
    import pypdfium2 as pdfium
    with pdfium_document(pdf) as (doc, count):
        # The renderer can change after inspecting fields, formats or slide masters.
        with _pdfium_lock:
            native = "LibreOffice" in doc.get_metadata_value("Producer")
        warn(("LibreOffice" if native else "内置简化排版") + f" · 输出 {count} 页")
        try:
            declared, points, original = _source_metrics(name, source)
            glyphs, used = [], set()
            for i in range(min(8, count)):
                checkpoint()
                with _pdfium_lock, closing(doc[i]) as page, closing(page.get_textpage()) as tp:
                    for j in range(0, min(1200, tp.count_chars()), 5):
                        size = pdfium.raw.FPDFText_GetFontSize(tp, j)
                        if 0 < size < 300:
                            glyphs.append(size)
                        import ctypes
                        buf = ctypes.create_string_buffer(256)
                        length = pdfium.raw.FPDFText_GetFontInfo(tp, j, buf, 256, None)
                        if 0 < length <= 256:
                            used.add(buf.value.decode("utf-8", "replace").split("+")[-1])
            if original and original != count:
                warn(f"文档属性记录 {original} 页，当前输出 {count} 页。属性可能未更新，请核对分页。")
            if glyphs and name.lower().endswith((".xls", ".xlsx")):
                pt = statistics.median(glyphs)
                ratio = f" · 估算字号比例 {pt / points[0]:.0%}" if points else ""
                warn(f"前 {min(count,8)} 页抽样字号中位数 {pt:.1f} 磅" + ratio +
                     ("，文字较小，建议改用按宽分页。" if pt < 7 else ""))
            if used:
                def simple(text):
                    return re.sub(r"[\s_-]|regular|bold|italic", "", text.lower())
                actual = sorted(f for f in used if re.fullmatch(r"[\w \-]{2,65}", f))
                if actual:
                    warn("抽样输出字体 · " + "、".join(actual[:5]))
                diff = [f for f in declared if not any(simple(f) in simple(u) for u in actual)]
                if diff and actual:
                    warn("抽样未见以下声明字体，可能被替换或未使用 · " + "、".join(diff[:4]))
        except InterruptedError:
            raise
        except Exception:
            warn("未能完成字体和版式预检，请复核输出。")
