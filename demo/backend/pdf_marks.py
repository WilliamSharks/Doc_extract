"""Offline PDF overlays and raster conversions."""

from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from io import BytesIO
from itertools import islice
import math
import os
from pathlib import Path
import re

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
import pypdfium2 as pdfium
from reportlab.lib.pagesizes import A2, A3, A4, A5
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from backend.pdf_tool_common import (
    _pdfium_lock, bitmap_image, checkpoint, current_job, file_progress, page_numbers,
    pdfium_document, pdfium_page, review, source_reader, warn,
)


_MAX_BYTES = 128 * 1024 * 1024
_MAX_PIXELS = 25_000_000
_MAX_TOTAL_PIXELS = 120_000_000
_MAX_RENDER_PIXELS = 8 * _MAX_TOTAL_PIXELS
_FORMATS = ("PNG", "JPEG", "WEBP", "BMP", "TIFF", "GIF")


class _Invalid(ValueError):
    pass


class _Buffer(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > _MAX_BYTES:
            raise _Invalid("生成文件过大，请降低分辨率或分批处理。")
        return super().write(data)


class _Batch:
    def __init__(self):
        self.pixels = self.size = self.tiles = self.render_pixels = 0
        self.scan_count = 0
        self.outputs = []

    @staticmethod
    def _check_pixels(width, height):
        if (min(width, height) < 1 or max(width, height) > 20000
                or width * height > _MAX_PIXELS):
            raise _Invalid("单张图片分辨率或像素过高，请缩小图片或降低 DPI。")

    def reserve(self, width, height):
        self._check_pixels(width, height)
        self.pixels += width * height
        if self.pixels > _MAX_TOTAL_PIXELS:
            raise _Invalid("图片分辨率或总像素过高，请缩小图片、降低 DPI 或减少页数。")

    def reserve_page(self, width, height):
        self._check_pixels(width, height)
        self.render_pixels += width * height
        if self.render_pixels > _MAX_RENDER_PIXELS:
            raise _Invalid("导出页面总像素过高，请降低 DPI 或分批选择页码。")

    def add(self, name, data):
        self.size += len(data)
        if self.size > _MAX_BYTES or len(self.outputs) >= 1000:
            raise _Invalid("生成文件过大或超过 1000 个，请分批处理。")
        self.outputs.append((name, data))


def _number(options, name, default, low, high, label):
    value = options.get(name, default)
    try:
        if not isinstance(value, bool) and low <= float(value) <= high:
            return float(value)
    except (ValueError, TypeError, OverflowError):
        pass
    raise _Invalid(f"{label}应在 {low} 至 {high} 之间。")


def _pages(options, count):
    try:
        return page_numbers(options.get("pages", ""), count)
    except ValueError as exc:
        raise _Invalid(str(exc)) from None


def _frame_info(source):
    """Read the physical axes before Pillow applies EXIF to the pixels."""
    size = source.size
    resolution = source.info.get("dpi", (72, 72))
    dpi = tuple(float(v) if 36 <= v <= 1200 else 72. for v in resolution[:2])
    if source.getexif().get(274) in (5, 6, 7, 8):
        # Pillow's TIFF decoder already exposes the oriented dimensions.
        if source.format != "TIFF":
            size = size[::-1]
        dpi = dpi[::-1]
    return size, dpi


def _frames(source):
    """Walk TIFF headers without decoding pixels or scanning unbounded n_frames."""
    if source.format != "TIFF":
        if getattr(source, "is_animated", False) or getattr(source, "n_frames", 1) != 1:
            raise _Invalid("仅支持多帧 TIFF，其他多帧图片请先拆成单张。")
        return [_frame_info(source)]
    frames = []
    for n in range(1001):
        checkpoint()
        if n:
            # A frame with no physical resolution must not inherit the last DPI.
            source.info.pop("dpi", None)
            try:
                source.seek(n)
            except EOFError:
                break
        if n == 1000:
            raise _Invalid("单个 TIFF 最多支持 1000 帧，请将源文件拆分后分批处理。")
        frames.append(_frame_info(source))
    return frames


def _read_frame(source, index=0):
    if index:
        source.seek(index)
    elif source.tell():
        source.seek(0)
    ImageOps.exif_transpose(source, in_place=True)
    return source.convert("RGBA" if source.has_transparency_data else "RGB")


def _read_image(data, batch):
    # Overlay artwork must stay a single image. Do not silently drop extra frames.
    with Image.open(BytesIO(data), formats=_FORMATS) as source:
        batch.reserve(*source.size)
        if getattr(source, "is_animated", False) or getattr(source, "n_frames", 1) != 1:
            raise _Invalid("请将多帧图片转为单张图片后上传。")
        _, dpi = _frame_info(source)
        return _read_frame(source), dpi


def _thumbnail(source, index):
    from base64 import b64encode
    with _read_frame(source, index) as image:
        image.thumbnail((640, 640), Image.Resampling.LANCZOS)
        buf = BytesIO()
        with Image.new("RGB", image.size, "white") as proof:
            proof.paste(image, mask=image.getchannel("A") if image.mode == "RGBA" else None)
            proof.save(buf, format="JPEG", quality=87)
        return b64encode(buf.getvalue()).decode("ascii")


def image_proof(data, offset=0):
    """Inspect all frame dimensions and a bounded window of actual page thumbnails."""
    try:
        with Image.open(BytesIO(data), formats=_FORMATS) as source:
            metadata = _frames(source)
            total = len(metadata)
            if type(offset) is not int or not 0 <= offset < total:
                raise _Invalid("图片预览起始帧超出范围。")
            batch = _Batch()
            frames = []
            for index in range(offset, min(offset + 12, total)):
                checkpoint()
                (w, h), (dx, dy) = metadata[index]
                item = dict(width=w, height=h, dpi=dx, dpiY=dy, thumb="")
                try:
                    batch._check_pixels(w, h)
                    if batch.pixels + w*h > _MAX_TOTAL_PIXELS and frames:
                        break
                    batch.reserve(w, h)
                    item["thumb"] = _thumbnail(source, index)
                except InterruptedError:
                    raise
                except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError):
                    if total == 1:
                        raise
                    item["error"] = f"第 {index+1} 帧尺寸超限或无法读取，请取消选择或缩小该帧后再处理。"
                if total == 1:
                    return item
                frames.append(dict(frame=index+1, **item))
            return dict({k: frames[0][k] for k in ("width", "height", "dpi", "dpiY", "thumb")},
                        offset=offset, frameCount=total, frames=frames,
                        frameSizes=[size for size, _ in metadata], frameDpi=[dpi for _, dpi in metadata])
    except (_Invalid, InterruptedError):
        raise
    except Image.DecompressionBombError:
        raise ValueError("图片分辨率过高，请缩小图片后重试。") from None
    except Exception as exc:
        raise ValueError("无法读取图片，请检查文件是否完整且格式受支持。") from exc


def _image_plan(files, ranges, batch):
    """Validate all selections and budgets before allocating any selected frame."""
    if not isinstance(ranges, list) or len(ranges) != len(files):
        raise _Invalid("请为每份图片分别指定帧范围，留空选取全部。")
    plan = []
    total = 0
    for i, ((_, data), selection) in enumerate(zip(files, ranges, strict=True), 1):
        checkpoint()
        with Image.open(BytesIO(data), formats=_FORMATS) as source:
            metadata = _frames(source)
        try:
            indices = sorted(page_numbers(selection, len(metadata)))
        except ValueError:
            raise _Invalid(f"第 {i} 份图片共 {len(metadata)} 帧，请按 1,3-5 的格式选择有效帧。") from None
        total += len(indices)
        if total > 1000:
            raise _Invalid("合计超过 1000 页，请减少选中的帧或分批装订。")
        selected = []
        for index in indices:
            (w, h), dpi = metadata[index]
            try:
                batch._check_pixels(w, h)
            except _Invalid:
                raise _Invalid(f"第 {i} 份图片第 {index+1} 帧尺寸或像素超限，请缩小该帧或取消选择。") from None
            if batch.pixels + w*h > _MAX_TOTAL_PIXELS:
                raise _Invalid("选中图片总像素超过 1.2 亿，请减少选中的帧或分批装订。")
            batch.reserve(w, h)
            selected.append((index, dpi))
        plan.append(selected)
    return plan, total


def _draw_picture(canvas, image, dpi, turn, paper, sizes, orientation, margin, page):
    physical = (image.width * 72 / dpi[0], image.height * 72 / dpi[1])
    width, height = physical[::-1] if turn % 180 else physical
    if paper == "original":
        w, h = width, height
        if max(w, h) > 14400:
            raise _Invalid("图片原尺寸过大，请改用 A4 纸张。")
    else:
        w, h = sizes[paper]
    horizontal = width > height if orientation == "auto" else orientation == "landscape"
    if (w > h) != horizontal:
        w, h = h, w
    if 2 * margin >= min(w, h):
        raise _Invalid(f"第 {page} 页图片的边距超过页面尺寸，请减小边距或改用大纸张。")
    factor = min((w - 2 * margin) / width, (h - 2 * margin) / height)
    draw_w, draw_h = physical[0] * factor, physical[1] * factor
    canvas.setPageSize((w, h))
    # Rotate the placement, retaining the original pixel grid and alpha channel.
    canvas.translate(w / 2, h / 2)
    canvas.rotate(-turn)
    canvas.drawImage(ImageReader(image), -draw_w / 2, -draw_h / 2, draw_w, draw_h, mask="auto")
    canvas.showPage()


def _combine(files, options, batch):
    paper = options.get("paper", "a4")
    sizes = {"a2": A2, "a3": A3, "a4": A4, "a5": A5}
    if paper not in (*sizes, "original"):
        raise _Invalid("请选择有效的图片页面尺寸。")
    orientation = options.get("orientation", "auto")
    if orientation not in ("auto", "portrait", "landscape"):
        raise _Invalid("请选择有效的纸张方向。")
    rotations = options.get("rotations", [0] * len(files))
    if (not isinstance(rotations, list) or len(rotations) != len(files)
            or any(type(a) is not int or a not in (0, 90, 180, 270) for a in rotations)):
        raise _Invalid("请为每张图片设置 0、90、180 或 270 度旋转角度。")
    margin = _number(options, "margin", 0, 0, 100, "图片边距（毫米）") * mm
    plan, total = _image_plan(files, options.get("frameRanges", [""] * len(files)), batch)
    out = _Buffer()
    canvas = Canvas(out, pageCompression=1, pdfVersion=(1, 4))
    done = 0
    for i, (_, data) in enumerate(files):
        with Image.open(BytesIO(data), formats=_FORMATS) as source:
            for index, dpi in plan[i]:
                checkpoint(done, total)
                try:
                    image = _read_frame(source, index)
                except InterruptedError:
                    raise
                except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError):
                    raise _Invalid(f"第 {i+1} 份图片第 {index+1} 帧无法读取，请检查原件或取消选择该帧。") from None
                with image:
                    _draw_picture(canvas, image, dpi, rotations[i], paper, sizes, orientation, margin, done+1)
                done += 1
    canvas.save()
    batch.add("图片合并.pdf", out.getvalue())


def _save_image(image, fmt, dpi=None):
    with image:
        out = _Buffer()
        options = {"dpi": (dpi, dpi)} if dpi else {}
        if fmt == "jpeg":
            options.update(quality=93, subsampling=0)
        image.save(out, format=fmt, **options)
        return out.getvalue()


def _render_frame(document, index, scale, fmt):
    # new_native allocates the pixels in Python. Keep that buffer, never a
    # PDFium handle, after closing the bitmap and page under the shared lock.
    rgbx = fmt == "jpeg"
    with _pdfium_lock, closing(document[index]) as page:
        _Batch._check_pixels(*(math.ceil(v * scale) for v in page.get_size()))
        with closing(page.render(scale=scale, draw_annots=True, bitmap_maker=pdfium.PdfBitmap.new_native,
                                 prefer_bgrx=rgbx, rev_byteorder=rgbx)) as bitmap:
            return (bitmap.width, bitmap.height), bitmap.buffer, bitmap.mode, bitmap.stride


def _encode_frame(frame, fmt, dpi):
    # Pillow can encode RGBX directly as JPEG. PNG needs one BGR-to-RGB
    # conversion. Neither path needs a second full-size Image.copy().
    size, pixels, raw, stride = frame
    mode = "RGBX" if raw == "RGBX" else "RGB"
    with closing(Image.frombuffer(mode, size, pixels, "raw", raw, stride, 1)) as image:
        return _save_image(image, fmt, dpi)


def _render_pages(name, data, options, batch):
    fmt = options.get("format", "png")
    if fmt not in ("png", "jpeg"):
        raise _Invalid("请选择 PNG 或 JPEG 格式。")
    dpi = _number(options, "dpi", 150, 72, 300, "DPI")
    suffix = ".jpg" if fmt == "jpeg" else ".png"
    pages = source_reader(data).pages
    groups = [[]]
    pixels = 0
    # Check the selected pages before allocating any bitmaps. PDFium reports
    # dimensions in user units, which need not be points.
    with pdfium_document(data) as (document, count):
        selected = _pages(options, count)
        for index in selected:
            checkpoint()
            scale = dpi / 72 * float(pages[index].user_unit)
            with _pdfium_lock:
                w, h = (math.ceil(v * scale) for v in document.get_page_size(index))
            batch.reserve_page(w, h)
            if groups[-1] and pixels + w * h > _MAX_TOTAL_PIXELS:
                groups.append([])
                pixels = 0
            pixels += w * h
            groups[-1].append((index, scale))
    # Only the current render and one encoding page may coexist. Consume that
    # page in order before submitting another. The last page of every group
    # runs inline, releasing all buffers before reopening the document.
    done = 0
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdf-encode") as encoder:
        for group in groups:
            checkpoint()
            pending = None
            with pdfium_document(data, forms=True) as (document, _):
                for pos, (index, scale) in enumerate(group):
                    checkpoint()
                    frame = _render_frame(document, index, scale, fmt)
                    if pending is not None:
                        previous, result = pending
                        batch.add(previous, result.result())
                        pending = None
                    checkpoint(done, len(selected))
                    filename = f"{name}_第{index + 1}页{suffix}"
                    # Avoid starting a thread for thumbnails and single pages.
                    if pos + 1 < len(group) and len(frame[1]) >= 4 * 1024**2:
                        pending = filename, encoder.submit(_encode_frame, frame, fmt, dpi)
                    else:
                        batch.add(filename, _encode_frame(frame, fmt, dpi))
                    del frame
                    done += 1
            checkpoint()


def image_objects(page):
    """get_objects is lazy. Serialize each step, but never the consumer's work."""
    with _pdfium_lock:
        images = page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])
    try:
        while True:
            with _pdfium_lock:
                image = next(images, None)
            if image is None:
                return
            yield image
    finally:
        with _pdfium_lock:
            images.close()


def image_window(page, image, options):
    """Pixel window for both extraction and proofs. Page rotation does not change PDF space."""
    w, h = image.get_px_size()
    if options.get("allImages") is True:
        return 0, 0, w, h
    matrix = image.get_matrix()
    parent = image.container
    node = image
    while True:
        # Never silently export a whole original when it has a custom clipping path.
        clip = pdfium.raw.FPDFPageObj_GetClipPath(node)
        if clip and pdfium.raw.FPDFClipPath_CountPaths(clip) > 0:
            return None
        if parent is None:
            break
        matrix = matrix.multiply(parent.get_matrix())
        node, parent = parent, parent.container
    x0, y0, x1, y1 = page.get_bbox()
    left, bottom, right, top = matrix.on_rect(0, 0, 1, 1)
    if not (left < right and bottom < top):
        return None
    if x0 <= left and right <= x1 and y0 <= bottom and top <= y1:
        return 0, 0, w, h
    if (matrix.b or matrix.c) and (matrix.a or matrix.d):
        return None  # a skewed edge cannot be represented by a rectangular crop
    det = matrix.a * matrix.d - matrix.b * matrix.c
    if not det:
        return None
    inv = pdfium.PdfMatrix(matrix.d / det, -matrix.b / det, -matrix.c / det, matrix.a / det,
                           (matrix.c * matrix.f - matrix.d * matrix.e) / det,
                           (matrix.b * matrix.e - matrix.a * matrix.f) / det)
    l, b, r, t = inv.on_rect(x0, y0, x1, y1)
    x, y = math.ceil(max(l, 0) * w), math.ceil(max(1-t, 0) * h)
    end_x, end_y = math.floor(min(r, 1) * w), math.floor(min(1-b, 1) * h)
    return (x, y, end_x, end_y) if x < end_x and y < end_y else None


def _object_bounds(obj):
    matrix, parent = obj.get_matrix(), obj.container
    while parent is not None:
        matrix = matrix.multiply(parent.get_matrix())
        parent = parent.container
    return matrix.on_rect(0, 0, 1, 1)


def visible_captures(page, batch, skip=()):
    """Use one composited render. Never substitute underlying XObject pixels."""
    with ExitStack() as stack:
        screen = None
        images = stack.enter_context(closing(image_objects(page)))
        for number, obj in enumerate(images, 1):
            checkpoint()
            if number in skip:
                continue
            with _pdfium_lock:
                if screen is None:
                    size = page.get_size()
                    scale = min(2, 3600 / max(size))
                    batch.reserve_page(*(math.ceil(v * scale) for v in size))
                    with closing(page.render(scale=scale, draw_annots=True)) as bmp, bmp.to_pil() as src:
                        screen = stack.enter_context(src.copy())
                        conv = bmp.get_posconv(page)
                left, bottom, right, top = _object_bounds(obj)
                x, y = conv.to_bitmap(left, bottom)
                u, v = conv.to_bitmap(right, top)
            l, t = max(0, min(x, u)), max(0, min(y, v))
            r, b = min(screen.width, max(x, u)), min(screen.height, max(y, v))
            if r > l and b > t:
                yield number, screen, (l, t, r, b)


def _extract_images(name, data, options, batch):
    import hashlib
    seen = set()
    skip = set(options.get("skipImages", "").split(","))
    visible = options.get("visibleImages") is True

    def save(prefix, number, raw):
        if options.get("dedup") is True:
            digest = hashlib.sha256(raw).digest()
            if digest in seen:
                return
            seen.add(digest)
        batch.add(f"{prefix}_图片{number}.png", raw)

    with pdfium_document(data, forms=visible) as (document, count):
        if visible:
            warn("已按页面可见画面截图，区域内的文字、批注、遮盖及其他对象也会一同保留。")
        else:
            warn("提取嵌入原图可能包含被遮盖或隐藏的内容。如只需页面画面，请选择按可见画面截取。")
        selected = _pages(options, count)
        for pos, index in enumerate(selected):
            checkpoint(pos, len(selected))
            prefix = f"{name}_第{index + 1}页"
            with pdfium_page(document, index) as page:
                if visible:
                    excluded = {int(s.split(".")[1]) for s in skip if re.fullmatch(fr"{index+1}\.\d{{1,6}}", s)}
                    with closing(visible_captures(page, batch, excluded)) as images:
                        for number, screen, (l, t, r, b) in images:
                            batch.reserve(r-l, b-t)
                            with screen.crop((l, t, r, b)) as part:
                                buf = _Buffer()
                                part.save(buf, format="PNG")
                                save(prefix, number, buf.getvalue())
                    continue
                for number, image in enumerate(image_objects(page), 1):
                    checkpoint()
                    if f"{index+1}.{number}" in skip:
                        continue
                    with _pdfium_lock:
                        w, h = image.get_px_size()
                        window = image_window(page, image, options)
                        if not window:
                            warn(f"第 {index+1} 页有框外图片或复杂裁切，已跳过。请核对可见内容。")
                            continue
                        batch.reserve(w, h)
                        # Render just the XObject with its soft mask. Neutralise page
                        # rotation, clipping and potentially huge display transforms.
                        image.set_matrix(pdfium.PdfMatrix(a=w, d=h))
                        crop = window if window != (0, 0, w, h) else None
                        part = bitmap_image(image.get_bitmap(render=True, scale_to_original=False), crop)
                    if crop:
                        warn(f"第 {index+1} 页有图片跨出可见区域，仅保留框内部分。")
                    save(prefix, number, _save_image(part, "png"))


def _font(text, face="auto"):
    if face not in ("auto", "sans", "serif", "kai"):
        raise _Invalid("请选择有效字体。")
    if face != "auto":
        name = "PDF-" + face
        if name not in pdfmetrics.getRegisteredFontNames():
            file = {"sans": "msyh.ttc", "serif": "simsun.ttc", "kai": "simkai.ttf"}[face]
            path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / file
            if path.is_file():
                pdfmetrics.registerFont(TTFont(name, str(path)))
        if name in pdfmetrics.getRegisteredFontNames():
            return name
    if text.isascii():
        return "Helvetica"
    # Embed a subset where possible so the result is portable to other viewers.
    name = "A23Chinese"
    if name not in pdfmetrics.getRegisteredFontNames():
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for path in (fonts / "simhei.ttf", fonts / "msyh.ttc", fonts / "Deng.ttf",
                     Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")):
            if path.is_file():
                pdfmetrics.registerFont(TTFont(name, str(path)))
                break
        else:
            name = "STSong-Light"
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(UnicodeCIDFont(name))
    return name


def _viewport(page):
    # From displayed points to unrotated PDF user space. Leave the original
    # boxes, annotations and /Rotate intact, including on cropped pages.
    box, media = page.cropbox, page.mediabox
    x, y = float(max(box.left, media.left)), float(max(box.bottom, media.bottom))
    w, h = float(min(box.right, media.right)) - x, float(min(box.top, media.top)) - y
    unit = float(page.user_unit)
    if not (unit > 0 and 0 < w * unit <= 14400 and 0 < h * unit <= 14400):
        raise _Invalid("页面尺寸超出支持范围。")
    scale = 1 / unit
    angle = page.rotation % 360
    matrix = {
        0: (scale, 0, 0, scale, x, y),
        90: (0, scale, -scale, 0, x + w, y),
        180: (-scale, 0, 0, -scale, x + w, y + h),
        270: (0, -scale, scale, 0, x, y + h),
    }
    if angle not in matrix:
        raise _Invalid("不支持该 PDF 的页面旋转角度。")
    if angle in (90, 270):
        w, h = h, w
    return (w * unit, h * unit), matrix[angle]


def _style(action, options, image):
    defaults = {"watermark": ("内部资料", 38, 0.2, 35, "mc"),
                "stamp": ("已审核", 22, 0.95, 0, "br"),
                "numbers": ("{page} / {total}", 12, 1, 0, "bc")}
    text, size, opacity, angle, position = defaults[action]
    text = options.get("text", text) if image is None else ""
    if image is None and (not isinstance(text, str) or not text.strip()
                          or len(text) > 200 or not text.isprintable()):
        raise _Invalid("请输入 1 至 200 个可显示的单行字符。")
    position = options.get("position", position)
    color = options.get("color", "#333333" if action == "numbers" else "#cc3333")
    if not isinstance(position, str) or not re.fullmatch("[tmb][lcr]", position):
        raise _Invalid("请选择有效的位置。")
    if not isinstance(color, str) or not re.fullmatch("#[0-9a-fA-F]{6}", color):
        raise _Invalid("颜色应为六位十六进制色值。")
    shape = options.get("shape", "circle") if action == "stamp" and image is None else None
    if shape not in (None, "circle", "rect"):
        raise _Invalid("请选择圆形或矩形印章。")
    if action == "watermark" and not isinstance(options.get("tile", False), bool):
        raise _Invalid("请选择是否平铺水印。")
    even = options.get("evenPosition", "same") if action == "watermark" else "same"
    if even != "same" and (not isinstance(even, str) or not re.fullmatch("[tmb][lcr]", even)):
        raise _Invalid("请选择有效的偶数页位置。")
    start = _number(options, "start", 1, 0, 999999, "起始页码") if action == "numbers" else 1.0
    if not start.is_integer():
        raise _Invalid("起始页码应为整数。")
    custom = None
    if "x" in options or "y" in options:
        custom = (_number(options, "x", None, 0, 1, "横向位置"), _number(options, "y", None, 0, 1, "纵向位置"))
    margin = _number(options, "margin", 6.35, 0, 100, "边距")
    margins = {k: _number(options, k, margin, 0, 100, "边距") * mm
               for k in ("marginLeft", "marginRight", "marginTop", "marginBottom")}
    return dict(text=text, font=_font(text, options.get("font", "auto")), color=color, position=position, shape=shape,
                custom=custom, margins=margins, even=even,
                gaps=tuple(_number(options, key, 12.7, 0, 500, "平铺间距") * mm
                           for key in ("tileGapX", "tileGapY")),
                size=_number(options, "size", size, 4, 300, "字号"),
                opacity=_number(options, "opacity", opacity, 0.05, 1, "不透明度"),
                angle=_number(options, "angle", angle, -360, 360, "角度"),
                width=_number(options, "width", 42, 1, 500, "图片宽度") * mm if image else None,
                tile=action == "watermark" and options.get("tile") is True, start=int(start))


def _draw_form(canvas, image, style):
    # A single reusable XObject avoids hashing or encoding the image for every tile.
    size, font, text = style["size"], style["font"], style["text"]
    if image is not None:
        w = style["width"]
        h = w * image.height / image.width
    else:
        w, h = pdfmetrics.stringWidth(text, font, size) + size * .2, size * 1.2
        if style["shape"] == "circle":
            w = h = math.hypot(w, h) + size * .65
        elif style["shape"] == "rect":
            w, h = w + size * .8, h + size * .6
    if canvas is None:
        return w, h
    canvas.beginForm(style["form"], -w / 2, -h / 2, w / 2, h / 2)
    if image is not None:
        canvas.drawImage(ImageReader(image), -w / 2, -h / 2, w, h, mask="auto")
    else:
        canvas.setFillColor(style["color"])
        canvas.setStrokeColor(style["color"])
        canvas.setLineWidth(size * .09)
        if style["shape"] == "circle":
            canvas.circle(0, 0, w / 2 - size * .08)
        elif style["shape"] == "rect":
            canvas.rect(-w / 2 + size * .08, -h / 2 + size * .08, w - size * .16, h - size * .16)
        canvas.setFont(font, size)
        canvas.drawCentredString(0, -size * .34, text)
    canvas.endForm()
    return w, h


def _mark_edits(options, count, style):
    """Page edits use the same visible-page centre, pt and mm units as presets."""
    raw = options.get("markEdits", {})
    if not isinstance(raw, dict) or len(raw) > count:
        raise _Invalid("请检查逐页标记设置。")
    result = {}
    for key, edit in raw.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", key) or int(key) > count
                or not isinstance(edit, dict) or set(edit) - {"x", "y", "width", "size"}
                or any(type(value) not in (float, int) for value in edit.values())):
            raise _Invalid("请检查标记页码、位置和大小。")
        face = style.copy()
        if "x" in edit or "y" in edit:
            face["custom"] = (_number(edit, "x", None, 0, 1, "横向位置"),
                              _number(edit, "y", None, 0, 1, "纵向位置"))
            face["local_position"] = True
        if "size" in edit:
            face["size"] = _number(edit, "size", None, 4, 300, "字号")
        if "width" in edit:
            face["width"] = _number(edit, "width", None, 1, 500, "图片宽度") * mm
        result[int(key) - 1] = face
    return result


def _place(canvas, viewport, style, width, height, batch, number_text=None, *, form_scale=1.0):
    pw, ph = viewport
    width *= form_scale
    height *= form_scale
    angle = math.radians(style["angle"])
    c, s = abs(math.cos(angle)), abs(math.sin(angle))
    w, h = width * c + height * s, width * s + height * c
    margins = style["margins"]
    left, right = (min(pw * .4, margins[k]) for k in ("marginLeft", "marginRight"))
    top, bottom = (min(ph * .4, margins[k]) for k in ("marginTop", "marginBottom"))
    if style["custom"]:
        left = right = top = bottom = 0
    factor = min(1, (pw - left - right) / w, (ph - top - bottom) / h)
    w, h = w * factor, h * factor
    if style["tile"]:
        gx, gy = style["gaps"]
        nx, ny = max(1, int((pw + gx) / (w + gx))), max(1, int((ph + gy) / (h + gy)))
        batch.tiles += nx * ny
        if nx * ny > 2000 or batch.tiles > 50000:
            raise _Invalid("水印平铺数量过多，请增大间距、水印大小或减少页数。")
        xs = [pw / 2 + (i - (nx - 1) / 2) * (w + gx) for i in range(nx)]
        ys = [ph / 2 + (i - (ny - 1) / 2) * (h + gy) for i in range(ny)]
    elif style["custom"] is not None:
        rx, ry = style["custom"]
        xs = [min(pw-w/2, max(w/2, rx*pw))]
        ys = [min(ph-h/2, max(h/2, (1-ry)*ph))]
    else:
        row, col = style["position"]
        xs = [{"l": left + w / 2, "c": pw / 2, "r": pw - right - w / 2}[col]]
        ys = [{"b": bottom + h / 2, "m": ph / 2, "t": ph - top - h / 2}[row]]
    placement = xs, ys, w/2, h/2, width*factor/2, height*factor/2, angle, style["shape"]
    if canvas is None:
        return placement
    canvas.setFillColor(style["color"])
    canvas.setFillAlpha(style["opacity"])
    canvas.setStrokeAlpha(style["opacity"])
    for x in xs:
        for y in ys:
            canvas.saveState()
            canvas.translate(x, y)
            canvas.rotate(style["angle"])
            canvas.scale(factor * form_scale, factor * form_scale)
            if number_text is not None:
                canvas.setFont(style["font"], style["size"])
                canvas.drawCentredString(0, -style["size"] * .34, number_text)
            else:
                canvas.doForm(style["form"])
            canvas.restoreState()
    return placement


def _overlaps(placement, box):
    """Test only nearby tiles, then check the actual rotated axes or circle."""
    xs, ys, rx, ry, u, v, angle, shape = placement
    x0, y0, x1, y1 = box
    cx, cy, a, b = (x0+x1)/2, (y0+y1)/2, (x1-x0)/2, (y1-y0)/2
    c, s = math.cos(angle), math.sin(angle)
    for i in range(bisect_right(xs, x0-rx), bisect_left(xs, x1+rx)):
        dx = xs[i] - cx
        for j in range(bisect_right(ys, y0-ry), bisect_left(ys, y1+ry)):
            dy = ys[j] - cy
            if shape == "circle":
                if math.hypot(max(0, abs(dx)-a), max(0, abs(dy)-b)) < u:
                    return True
            elif (abs(c*dx + s*dy) < u + abs(c)*a + abs(s)*b
                  and abs(c*dy - s*dx) < v + abs(s)*a + abs(c)*b):
                return True
    return False


_SIGN_LABEL = re.compile(r"签[名字章]|盖章|签署|签收人|经办人|审核人|负责人|\bsignature\b|\bsigned +by\b", re.I)
_VALUE = r"(?:[+\-−][ \t]{0,6})?\d{1,18}(?:[,，]\d{3}){0,5}(?:[.．]\d{1,4})?"
_AMOUNT = re.compile(
    r"(?:人民币[ \t]*)?[零〇壹贰貳叁參肆伍陆陸柒捌玖拾佰仟万萬亿億]{1,48}[圆圓元]"
    r"(?:[零壹贰貳叁參肆伍陆陸柒捌玖角分整正]{1,8})?"
    r"|"
    rf"(?:[¥￥$€£]|人民币|CNY|RMB|USD|EUR|金额|合计|实付|应付|总价|\bamount\b|\btotal\b)[ \t:：]*{_VALUE}"
    rf"|{_VALUE}[ \t]*(?:元|圆|CNY|RMB|USD|EUR)"
    r"|(?<![\d.．])\d{1,18}(?:[,，]\d{3}){0,5}[.．]\d{2}(?![\d.．%％])", re.I)
_RISK_LABEL = {"form": "表单", "signature": "签字区", "amount": "金额", "text": "正文"}
# Keep adjacent words together. PDFium splits disconnected runs into separate rectangles.
_TEXT_LINE = re.compile(r"\S+(?:[ \t]\S+)*")


def _text_targets(textpage, check_text):
    count = textpage.count_chars()
    if count > 24000:
        warn("部分页面文字过多，仅检查每页前 24000 个字符的遮挡。")
    if not count:
        return
    text = textpage.get_text_range(0, min(count, 24000), errors="replace")
    raw = pdfium.raw
    patterns = [("signature", _SIGN_LABEL), ("amount", _AMOUNT)]
    if check_text:
        patterns.append(("text", _TEXT_LINE))
    for kind, pattern in patterns:
        for match in pattern.finditer(text):
            if kind == "text" and (_AMOUNT.fullmatch(match[0]) or _SIGN_LABEL.fullmatch(match[0])):
                continue
            start = raw.FPDFText_GetCharIndexFromTextIndex(textpage, match.start())
            end = raw.FPDFText_GetCharIndexFromTextIndex(textpage, match.end()-1)
            if start < 0 or end < start:
                continue
            obj = raw.FPDFText_GetTextObject(textpage, start)
            if obj and raw.FPDFTextObj_GetTextRenderMode(obj) in (
                    raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP):
                continue
            for i in range(textpage.count_rects(start, end-start+1)):
                x0, y0, x1, y1 = textpage.get_rect(i)
                if kind == "signature":
                    # Include the blank signing space after the label, along its baseline.
                    angle = raw.FPDFText_GetCharAngle(textpage, start)
                    length = min(160, max(60, 8*min(x1-x0, y1-y0)))
                    dx, dy = length*math.cos(angle), length*math.sin(angle)
                    x0, x1 = x0 + min(0, dx), x1 + max(0, dx)
                    y0, y1 = y0 + min(0, dy), y1 + max(0, dy)
                yield kind, (x0, y0, x1, y1)


def _widget_targets(page):
    refs = page.get("/Annots")
    if not refs:
        return
    for i, ref in enumerate(refs.get_object()):
        if i == 1024:
            warn("部分页面批注过多，仅检查每页前 1024 个批注中的表单。")
            break
        annot = ref.get_object()
        if not annot or annot.get("/Subtype") != "/Widget" or int(annot.get("/F", 0)) & 35:
            continue
        rect = annot.get("/Rect")
        if not rect or len(rect.get_object()) != 4:
            continue
        field = annot
        kind = "form"
        for _ in range(8):
            if (field.get("/FT") == "/Sig" or _SIGN_LABEL.search(str(field.get("/T", "")))
                    or _SIGN_LABEL.search(str(field.get("/TU", "")))):
                kind = "signature"
                break
            if not field.get("/Parent"):
                break
            field = field["/Parent"]
        yield kind, tuple(map(float, rect.get_object()))


def _scan_targets(original, inverse, viewport, placements, label, enabled, check_text, budget, page_number):
    """Only OCR the composited page, never hidden pixels from an image stream."""
    pw, ph = viewport
    regions = []
    for obj in image_objects(original):
        with _pdfium_lock:
            l, b, r, t = inverse.on_rect(*_object_bounds(obj))
        rect = max(l, 0), max(b, 0), min(r, pw), min(t, ph)
        if rect[0] < rect[2] and rect[1] < rect[3] and any(_overlaps(p, rect) for _, p in placements):
            regions.append(rect)
            if len(regions) >= 512:
                warn(label + "图片过多，未完整检查遮挡。")
                if enabled:
                    review("image", page_number)
                break
    if not regions:
        return
    if not enabled:
        review("image", page_number, len(regions))
        warn(label + "标记覆盖图片区域，未检查图片内文字。可启用本机 OCR。")
        return
    if budget.scan_count >= 30:
        review("image", page_number, len(regions))
        warn("每批最多检查 30 页图片文字，其余图片未执行 OCR，请分批核对。")
        return
    budget.scan_count += 1
    checkpoint()
    try:
        from backend.pdf_office import _ocr
        with _pdfium_lock:
            scale = min(2.5, 2200/max(original.get_size()))
            with closing(original.render(scale=scale, draw_annots=True)) as bitmap:
                image = bitmap.to_pil().convert("RGB")
        with image:
            w, h = image.size
            rows = _ocr(image)
    except InterruptedError:
        raise
    except Exception:
        review("image", page_number, len(regions))
        warn(label + "图片文字未能完成本机 OCR，请人工核对。")
        return
    checkpoint()
    checked = set()
    for row in rows:
        if not getattr(row, "box", None):
            continue
        l, t, r, b = row.box
        rect = l*pw/w, ph-b*ph/h, r*pw/w, ph-t*ph/h
        touched = [i for i,(x0,y0,x1,y1) in enumerate(regions)
                   if rect[0] < x1 and rect[2] > x0 and rect[1] < y1 and rect[3] > y0]
        if not touched:
            continue
        checked.update(touched)
        value = re.sub(r"\s+", "", row.value)
        if _AMOUNT.search(value):
            yield "amount", rect
        elif _SIGN_LABEL.search(row.value):
            yield "signature", rect
        elif check_text:
            yield "text", rect
    if len(checked) < len(regions):
        review("image", page_number, len(regions)-len(checked))
        warn(label + "本机 OCR 在部分图片中未定位到文字，请核对原图。")
    else:
        warn("已用本机 OCR 辅助检查图片，手写、模糊或低对比文字仍需人工复核。")


def _check_marks(action, page, index, source, viewport, matrix, placements, prefix, check_text, scans, batch):
    """Advisory only. Return visible-page fractions without disclosing matched text."""
    job = current_job.get()
    if job is None:
        return
    a, b, c, d, e, f = matrix
    det = a*d - b*c
    with _pdfium_lock:
        inverse = pdfium.PdfMatrix(d/det, -b/det, -c/det, a/det, (c*f-d*e)/det, (b*e-a*f)/det)
    pw, ph = viewport
    hits = set()
    details = job.mark_risks

    def check(targets, displayed=False):
        for order, (kind, rect) in enumerate(targets):
            if order == 512:
                warn("部分页面待检查区域过多，仅检查每页前 512 个字段和前 512 个文字区域。")
                break
            if order % 64 == 0:
                checkpoint()
            if not displayed:
                with _pdfium_lock:
                    rect = inverse.on_rect(*rect)
            x0, y0, x1, y1 = rect
            x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, pw), min(y1, ph)
            if not (x0 < x1 and y0 < y1):
                continue
            for mark, placement in placements:
                if _overlaps(placement, (x0, y0, x1, y1)):
                    hits.add(kind)
                    if len(details) < 48:
                        details.append(dict(page=index+1, mark=mark, kind=kind,
                                            box=[x0/pw, 1-y1/ph, x1/pw, 1-y0/ph]))

    try:
        check(_widget_targets(page))
    except (TypeError, AttributeError, ValueError, KeyError):
        warn(f"{prefix}第 {index+1} 页表单结构异常，请人工核对遮挡。")
    if source is not None:
        try:
            with pdfium_page(source, index) as original:
                with _pdfium_lock, closing(original.get_textpage()) as textpage:
                    # Consume the lazy text iterator before closing the text page.
                    targets = list(islice(_text_targets(textpage, check_text), 513))
                check(targets)
                check(_scan_targets(original, inverse, viewport, placements, f"{prefix}第 {index+1} 页",
                                    scans, check_text, batch, index+1), displayed=True)
        except (pdfium.PdfiumError, ValueError, IndexError, AssertionError):
            warn(f"{prefix}第 {index+1} 页文字无法完整检查，请人工核对遮挡。")
    if hits:
        review("mark", index+1)
        job.mark_risk_pages.append(index + 1)
        label = "图章" if action == "stamp" else "水印"
        kinds = "、".join(title for key, title in _RISK_LABEL.items() if key in hits)
        warn(f"{prefix}第 {index+1} 页{label}可能遮挡{kinds}，请核对位置。")


def _styles(action, options, images):
    """A stamp stack refers only to the images supplied with this request."""
    if action != "stamp" or "stamps" not in options:
        if len(images) > 1:
            raise _Invalid("请为每张图片设置图章。")
        entries = [dict(options, imageIndex=0)] if images else [options]
    else:
        entries = options["stamps"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
            raise _Invalid("每次可设置 1 至 8 枚图章。")
    styles = []
    used = 0
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            raise _Invalid("请检查各图章设置。")
        image = None
        if "imageIndex" in item:
            if type(item["imageIndex"]) is not int or item["imageIndex"] != used or used >= len(images):
                raise _Invalid("请检查图章和图片顺序。")
            image = images[used]
            used += 1
        style = _style(action, item, image)
        style["form"] = f"Mark{index}"
        styles.append((item, image, style))
    if used != len(images):
        raise _Invalid("请检查图章和图片数量。")
    return styles


def _number_screen(source, index, label):
    if source is None:
        return None
    try:
        with _pdfium_lock, closing(source[index]) as page:
            scale = min(1.5, 1400/max(page.get_size()))
            with closing(page.render(scale=scale, draw_annots=True)) as bmp, bmp.to_pil() as src:
                return src.convert("L")
    except (ValueError, pdfium.PdfiumError, IndexError, AssertionError):
        review("footer", index+1)
        warn(label + "未能检查页码与原内容，请复核。")
        return None


def _number_position(screen, panel, half, halves, face, width, height, batch, auto, label, page_number):
    if screen is None:
        return face
    pw, ph = panel
    sx, sy = screen.width/(pw*halves), screen.height/ph

    def occupied(candidate):
        xs, ys, rx, ry, *_ = _place(None, panel, candidate, width, height, batch)
        x, y = xs[0]+half*pw, ph-ys[0]
        box = (max(0, math.floor((x-rx-2)*sx)), max(0, math.floor((y-ry-2)*sy)),
               min(screen.width, math.ceil((x+rx+2)*sx)), min(screen.height, math.ceil((y+ry+2)*sy)))
        with screen.crop(box) as region:
            hist = region.histogram()
            # Ignore uniform paper tint, not thin rules or a few footer letters.
            background = max(range(256), key=hist.__getitem__)
            return sum(n for i,n in enumerate(hist) if abs(i-background) > 34) >= 4

    if not occupied(face):
        return face
    row, col = face["position"]
    if auto and face["custom"] is None and row in "bt":
        key = "marginBottom" if row == "b" else "marginTop"
        for step in range(1, 5):
            distance = step*(height+4)
            margin = face["margins"][key] + distance
            if margin > ph*.4:
                break
            candidate = dict(face, margins={**face["margins"], key: margin})
            if not occupied(candidate):
                review("shift", page_number)
                warn(label + f"页码已向内移动 {distance/mm:.1f} 毫米，避开原有内容。")
                return candidate
    review("footer", page_number)
    warn(label + "页码可能与原内容重叠，请调整位置或边距。")
    return face


def _single_page(reader, index):
    from backend.pdf_page_objects import preserve_layers
    writer = PdfWriter()
    writer.add_page(reader.pages[index])
    preserve_layers(writer, [reader], notify=False)
    if "/AcroForm" in reader.root_object:
        writer.reattach_fields()
    return writer


def _mark(action, name, data, options, styles, batch, proof_page, source, prefix, check_only):
    reader = source_reader(data)
    selected = _pages(options, len(reader.pages))
    overlay = _Buffer()
    canvas = None if check_only else Canvas(overlay, pageCompression=1, pdfVersion=(1, 4))
    forms = []
    if action == "numbers":
        style = styles[0][2]
    else:
        check_text = options.get("checkText", False)
        if type(check_text) is not bool:
            raise _Invalid("请检查正文遮挡选项。")
        for item, image, style in styles:
            edits = _mark_edits(item, len(reader.pages), style)
            scale_key = "width" if image is not None else "size"
            width, height = _draw_form(canvas, image, style)
            targets = set(_pages(item, len(reader.pages))) if item.get("pages") else set(selected)
            forms.append((style, edits, scale_key, width, height, targets))
        if action == "stamp" and "stamps" in options:
            # A stamp with a range overrides the file-wide default for that stamp only.
            selected = sorted(set().union(*(entry[-1] for entry in forms)))
    transforms = []
    numbering = options.get("numberLayout", "single")
    cover = options.get("cover", False)
    digits = options.get("digits", 1)
    if action == "numbers":
        if numbering not in ("single", "duplex", "spread") or type(cover) is not bool:
            raise _Invalid("请检查页码版式。")
        if type(digits) is not int or not 1 <= digits <= 8:
            raise _Invalid("页码位数须为 1 至 8。")
        if cover:
            selected = [index for index in selected if index != 0]
            if not selected:
                raise _Invalid("封面之外没有可编号的页面。")
        halves = 2 if numbering == "spread" else 1
        # Resolve before trimming to the single preview page, using the same
        # ordered, de-duplicated selection as the final output.
        mode = options.get("totalMode", "document")
        if mode == "document":
            total = (len(reader.pages) - int(cover)) * halves
        elif mode == "selected":
            total = len(selected) * halves
        elif mode == "last":
            total = style["start"] + len(selected) * halves - 1
        else:
            raise _Invalid("请选择有效的页码总数计算方式。")
    start_at = 0
    if proof_page is not None:
        if type(proof_page) is not int or not 0 <= proof_page < len(reader.pages):
            raise _Invalid("请检查预览页码。")
        if proof_page not in selected:
            writer = _single_page(reader, proof_page)
            out = _Buffer()
            writer.write(out)
            batch.add("proof.pdf", out.getvalue())
            return
        start_at = selected.index(proof_page)
        selected = [proof_page]
    for counter, index in enumerate(selected, start_at):
        checkpoint(counter, len(selected))
        viewport, matrix = _viewport(reader.pages[index])
        if canvas is not None:
            transforms.append(matrix)
            canvas.setPageSize(viewport)
        if action == "numbers":
            label = f"{prefix}第 {index+1} 页"
            screen = _number_screen(source, index, label)
            for half in range(halves):
                ordinal = style["start"] + counter * halves + half
                text = style["text"].replace("{page}", str(ordinal).zfill(digits)).replace("{total}", str(total))
                width = max(.1, pdfmetrics.stringWidth(text, style["font"], style["size"]))
                height = style["size"] * 1.2
                # Mirror the outside corner on versos or on the left half of a spread.
                face = style.copy()
                if (numbering == "duplex" and (index - int(cover)) % 2) or (halves == 2 and not half):
                    face["position"] = style["position"].translate(str.maketrans("lr", "rl"))
                panel = (viewport[0] / halves, viewport[1])
                face = _number_position(screen, panel, half, halves, face, width, height, batch,
                                        options.get("avoidOverlap", True) is True, label, index+1)
                canvas.saveState()
                canvas.translate(half * panel[0], 0)
                _place(canvas, panel, face, width, height, batch, text)
                canvas.restoreState()
            if screen is not None:
                screen.close()
        else:
            # Reuse the form for all pages, including differently sized stamps.
            placements = []
            for order, (style, edits, scale_key, width, height, targets) in enumerate(forms, 1):
                if index not in targets:
                    continue
                face = edits.get(index, style)
                if index % 2 and style["even"] != "same" and not style["tile"]:
                    # Keep the even-page anchor unless this page was explicitly dragged.
                    if not face.get("local_position"):
                        face = dict(face, position=style["even"], custom=None)
                bounds = _place(canvas, viewport, face, width, height, batch,
                                form_scale=face[scale_key] / style[scale_key])
                placements.append((order, bounds))
            _check_marks(action, reader.pages[index], index, source, viewport, matrix, placements, prefix,
                         check_text, options.get("checkScans") is True, batch)
        if canvas is not None:
            canvas.showPage()
    if check_only:
        return
    canvas.save()
    layers = PdfReader(overlay)
    if proof_page is None:
        from backend.pdf_page_objects import review_layers
        writer = PdfWriter(clone_from=reader)
        review_layers(writer)
    else:
        writer = _single_page(reader, proof_page)
        selected = [0]
    # Soft masks and opacity settings require PDF 1.4 or newer.
    writer.pdf_header = max(reader.pdf_header, "%PDF-1.4")
    for index, layer, transform in zip(selected, layers.pages, transforms, strict=True):
        checkpoint()
        page = writer.pages[index]
        page.merge_transformed_page(layer, transform)
        page.compress_content_streams()
    out = _Buffer()
    writer.write(out)
    label = {"numbers": "页码", "stamp": "盖章", "watermark": "水印"}[action]
    batch.add(f"{name}_{label}.pdf", out.getvalue())


def process(action: str, files: list[tuple[str, bytes]], options: dict, *,
            proof_page=None, check_only=False) -> list[tuple[str, bytes]]:
    """Process previously validated, decrypted PDFs or local raster images."""
    if not files:
        raise ValueError("请先选择文件。")
    if check_only and (action not in ("watermark", "stamp") or proof_page is not None):
        raise ValueError("遮挡检查仅支持图章和水印。")
    batch = _Batch()
    images = []
    try:
        if action == "image-pdf":
            _combine(files, options, batch)
            return batch.outputs
        if action in ("stamp", "watermark"):
            job = current_job.get()
            if job is not None:
                job.mark_risks = []
                job.mark_risk_pages = []
            split = next((i for i, (n, _) in enumerate(files) if not n.lower().endswith(".pdf")), len(files))
            if len(files) - split > (8 if action == "stamp" else 1):
                raise _Invalid("附加图片数量过多。")
            for filename, raw in files[split:]:
                if filename.lower().endswith(".pdf"):
                    raise _Invalid("附加图片应放在最后。")
                images.append(_read_image(raw, batch)[0])
            files = files[:split]
        if not files or any(not name.lower().endswith(".pdf") for name, _ in files):
            raise _Invalid("请选择 PDF 文件，附加图片应放在最后。")
        if action in ("stamp", "watermark", "numbers"):
            styles = _styles(action, options, images)
        elif action not in ("pdf-image", "images"):
            raise _Invalid("不支持此 PDF 操作。")
        for order, (filename, data) in enumerate(files, 1):
            file_progress(order - 1, len(files))
            stem = Path(filename.replace("\\", "/")).stem[:80]
            name = f"{order:02d}_{stem}" if len(files) > 1 else stem
            if action == "pdf-image":
                _render_pages(name, data, options, batch)
            elif action == "images":
                _extract_images(name, data, options, batch)
            else:
                with ExitStack() as stack:
                    source = None
                    prefix = f"文件 {order} " if len(files) > 1 else ""
                    if action == "numbers" or current_job.get() is not None:
                        try:
                            source, _ = stack.enter_context(pdfium_document(data, forms=True))
                        except pdfium.PdfiumError:
                            warn(f"{prefix}无法检查文字遮挡，请人工核对金额和签字区。")
                    _mark(action, name, data, options, styles, batch, proof_page, source, prefix, check_only)
        if not batch.outputs and not check_only:
            raise _Invalid("所选页面中没有可提取的图片。框外图片及复杂裁切默认跳过，可改用整页转图。")
        return batch.outputs
    except (_Invalid, InterruptedError):
        raise
    except Image.DecompressionBombError:
        raise ValueError("图片分辨率过高，请缩小图片后重试。") from None
    except Exception as exc:
        raise ValueError("无法处理文件，请检查 PDF 或图片是否完整且格式受支持。") from exc
    finally:
        for image in images:
            image.close()
