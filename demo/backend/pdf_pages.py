"""In-memory PDF page editing. Page selection is one-based at the API boundary."""
from contextlib import closing
from collections import defaultdict
from copy import copy
from dataclasses import dataclass
from io import BytesIO
from itertools import accumulate
from math import isfinite
from pathlib import PureWindowsPath
import re

from PIL import Image
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, NameObject, RectangleObject
from reportlab.lib.pagesizes import A2, A3, A4, A5
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend.pdf_tool_common import (
    _pdfium_lock, bitmap_image, checkpoint, page_numbers, pdfium_document, source_reader, warn,
)
from backend import pdf_page_objects as objects


_MAX_PAGES = 1000
_MAX_BYTES = 128 * 1024 * 1024
_PAPER = {"a2": A2, "a3": A3, "a4": A4, "a5": A5}
_NAMES = {
    "compress": "压缩", "merge": "合并", "nup": "拼接", "split": "拆分", "tile": "切分",
    "organize": "整理", "insert": "插入", "blank": "插入空白页", "rotate": "旋转",
    "delete": "删除页面", "extract": "提取页面", "crop": "裁剪", "width": "统一宽度",
    "invoice": "发票排版",
}


class _OptionError(ValueError):
    """Only messages explicitly chosen for the UI may cross the boundary."""


class _SelectionWriter(PdfWriter):
    """Allow cancellation during a single append without breaking cross-page links."""

    def add_page(self, page, excluded_keys=()):
        checkpoint()
        return super().add_page(page, excluded_keys)

    def insert_page(self, page, index=0, excluded_keys=()):
        checkpoint()
        return super().insert_page(page, index, excluded_keys)

    def clean_page(self, page):
        # pypdf's second pass imports the annotations and form fields.
        checkpoint()
        return super().clean_page(page)


class _Output(BytesIO):
    def __init__(self, limit):
        super().__init__()
        self.limit = limit
        self.next_check = 0

    def write(self, data):
        if self.tell() >= self.next_check:
            checkpoint()
            self.next_check = self.tell() + 1024 * 1024
        if self.tell() + len(data) > self.limit:
            raise _OptionError("输出文件过大，请减少页数或分批处理。")
        return super().write(data)


def _check_count(count):
    if not 1 <= count <= _MAX_PAGES:
        raise _OptionError("处理后须保留至少 1 页，且总页数不能超过 1000 页。")


def _save(writer, limit=_MAX_BYTES):
    _check_count(len(writer.pages))
    with _Output(limit) as stream:
        writer.write(stream)
        return stream.getvalue()


def _attach_widgets(writer):
    # Tiling and imposition build a fresh document. Register its standalone
    # widgets only if there is no canonical form tree to duplicate.
    if "/AcroForm" not in writer.root_object:
        for page in writer.pages:
            if "/Annots" in page and any(ref.get_object().get("/Subtype") == "/Widget" for ref in page["/Annots"]):
                writer.reattach_fields(page)


def _integer(value, low, high, label):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,8}", value.strip()):
        value = int(value)
    if type(value) is not int or not low <= value <= high:
        raise _OptionError(f"{label}须为 {low} 至 {high} 之间的整数。")
    return value


def _length(value, label, low=0):
    if type(value) not in (float, int, str):
        raise _OptionError(f"请填写有效的{label}。")
    try:
        number = float(value)
    except (ValueError, OverflowError):
        raise _OptionError(f"请填写有效的{label}。") from None
    if not low <= number <= 5000:
        raise _OptionError(f"{label}须为 {low} 至 5000 毫米。")
    return number * mm


def _angle(value, *, zero=False):
    angle = _integer(value, 0, 270, "旋转角度")
    if angle % 90 or not zero and angle == 0:
        raise _OptionError("请选择有效的旋转角度。")
    return angle


def _select(spec, count):
    if not isinstance(spec, str):
        raise _OptionError("页码格式错误，请输入例如 1,3-5。")
    try:
        indices = page_numbers(spec, count)
    except ValueError as exc:
        raise _OptionError(str(exc)) from None
    _check_count(len(indices))
    return indices


def _near_white(image):
    # Check each colour channel independently so a faint coloured stamp does not
    # disappear when converted to luminance. Only tolerate sparse scan speckles.
    pixels = image.width * image.height
    for channel in image.split():
        with channel:
            hist = channel.histogram()
            if (sum(hist[:224]) > max(4, pixels // 50_000)
                    or sum(hist[:240]) > max(8, pixels // 2_000)
                    or sum(hist[:246]) > pixels // 25):
                return False
    return True


def blank_pages(raw: bytes, *, tolerant=False) -> list[int]:
    """Suggest all-white pages, optionally allowing slight scan tint and noise."""
    import pypdfium2 as pdfium

    if type(tolerant) is not bool:
        raise _OptionError("请指定是否容许扫描底色。")
    candidates = []
    with pdfium_document(raw) as (doc, count):
        _check_count(count)
        for index in range(count):
            checkpoint(index, count)
            with _pdfium_lock, closing(doc[index]) as page:
                # Include invisible OCR text and form fields in this exclusion.
                if pdfium.raw.FPDFPage_GetAnnotCount(page) != 0:
                    continue
                with closing(page.get_textpage()) as text:
                    if text.count_chars() != 0:
                        continue
                width, height = page.get_size()
                if not (0 < width <= 100000 and 0 < height <= 100000):
                    continue
                # The default strict mode keeps even faint ink.
                scale = min(2.0, 1536 / max(width, height))
                image = bitmap_image(page.render(scale=scale, draw_annots=True))
            with image:
                if all(low == 255 for low, _ in image.getextrema()) or (tolerant and _near_white(image)):
                    candidates.append(index + 1)
    return candidates


def _page_edits(options, count, allowed):
    raw = options.get("pageEdits", {})
    if not isinstance(raw, dict) or len(raw) > count:
        raise _OptionError("请检查每页的编辑参数。")
    edits = {}
    for key, entry in raw.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", key) or int(key) > count
                or not isinstance(entry, dict) or not set(entry) <= allowed):
            raise _OptionError("请检查编辑页码和每页的参数。")
        edits[int(key) - 1] = entry
    return edits


def _fraction(value):
    return type(value) in (float, int) and 0 <= value <= 1


def _crop_margins(box, width, height):
    if not isinstance(box, list) or len(box) != 4 or not all(map(_fraction, box)):
        raise _OptionError("裁剪框超出页面范围。")
    left, top, right, bottom = box
    if left >= right or top >= bottom:
        raise _OptionError("请拖动裁剪框，保留有效的页面区域。")
    return top * height, (1 - right) * width, (1 - bottom) * height, left * width


@dataclass(frozen=True)
class _View:
    """Visible page rectangle in PDF coordinates, with the viewer's rotation."""
    x0: float
    y0: float
    x1: float
    y1: float
    rotation: int
    unit: float

    @classmethod
    def of(cls, page):
        crop, media = page.cropbox, page.mediabox
        x0, y0 = max(crop.left, media.left), max(crop.bottom, media.bottom)
        x1, y1 = min(crop.right, media.right), min(crop.top, media.top)
        unit = float(page.user_unit)
        rotation = page.rotation % 360
        if (rotation % 90 or not all(map(isfinite, (x0, y0, x1, y1, unit))) or unit <= 0
                or not 0 < (x1 - x0) * unit <= 14400 or not 0 < (y1 - y0) * unit <= 14400):
            raise _OptionError("页面尺寸或旋转角度异常，请检查原 PDF。")
        return cls(float(x0), float(y0), float(x1), float(y1), rotation, unit)

    @property
    def size(self):
        width, height = self.x1 - self.x0, self.y1 - self.y0
        return (height, width) if self.rotation in (90, 270) else (width, height)

    @property
    def points(self):
        width, height = self.size
        return width * self.unit, height * self.unit

    def transform(self):
        # Normalize the visible rectangle to the origin without rotating the
        # original page or losing its annotation coordinates.
        return Transformation({
            0: (1, 0, 0, 1, -self.x0, -self.y0),
            90: (0, -1, 1, 0, -self.y0, self.x1),
            180: (-1, 0, 0, -1, self.x1, self.y1),
            270: (0, 1, -1, 0, self.y1, -self.x0),
        }[self.rotation])

    def trim(self, target, top, right, bottom, left):
        # The UI measures from displayed edges, including on landscape pages.
        margins = (top, right, bottom, left)
        shift = self.rotation // 90
        top, right, bottom, left = margins[shift:] + margins[:shift]
        box = self.x0 + left, self.y0 + bottom, self.x1 - right, self.y1 - top
        if box[2] <= box[0] or box[3] <= box[1]:
            raise _OptionError("裁剪量超过页面尺寸，请减小边距。")
        target.mediabox = RectangleObject(box)
        target.cropbox = RectangleObject(box)
        for key in ("/TrimBox", "/BleedBox", "/ArtBox"):
            target.pop(key, None)


def _batches(reader, options, indices, *, separate=False):
    groups = options.get("groups", "")
    if not isinstance(groups, str) or len(groups) > 10000:
        raise _OptionError("请按 1-2,3-5 的格式填写拆分范围。")
    if separate:
        batches = [[i] for i in indices]
    elif groups.strip():
        if options.get("pages", "").strip():
            raise _OptionError("手动拆分时请直接填写分组，无需另选页码。")
        parts = re.split(r"[,，]", groups)
        _check_count(len(parts))
        batches, total = [], 0
        for part in parts:
            checkpoint()
            if not part.strip():
                raise _OptionError("拆分范围不能为空。")
            group = _select(part.strip(), len(reader.pages))
            total += len(group)
            _check_count(total)
            batches.append(group)
    else:
        every = _integer(options.get("every", 1), 1, _MAX_PAGES, "每份页数")
        batches = [indices[i:i + every] for i in range(0, len(indices), every)]
    return batches


def _split(reader, options, indices, *, separate=False):
    batches = _batches(reader, options, indices, separate=separate)
    mode = options.get("labelMode")
    for note in objects.impact(reader, batches, mode):
        warn(note)
    sources = [reader.page_labels] if mode != "renumber" and "/PageLabels" in reader.root_object else None
    remaining = _MAX_BYTES
    outputs = []
    output_offset = 0
    with objects.split_navigation(reader, len(batches)) as select:
        for number, batch in enumerate(batches, 1):
            checkpoint(number - 1, len(batches))
            select(batch)
            writer = _SelectionWriter()
            writer.append(reader, pages=batch)
            objects.preserve_layers(writer, [reader])
            objects.review_layers(writer, output_offset)
            output_offset += len(batch)
            objects.labels(writer, [reader], [(0, i) for i in batch], mode, sources)
            data = _save(writer, remaining)
            remaining -= len(data)
            name = f"提取_{number:04d}_第{batch[0] + 1}页.pdf" if separate else f"拆分_{number:04d}.pdf"
            outputs.append((name, data))
    return outputs


def _grid(options, invoice=False):
    rows = _integer(options.get("rows", 2), 1, 6, "行数")
    cols = _integer(options.get("cols", 1 if invoice else 2), 1, 6, "列数")
    return rows, cols


def _boundaries(options, edit, axis):
    key, cells, label = ("cutsX", "cols", "列数") if axis == "x" else ("cutsY", "rows", "行数")
    if key in edit or key in options:
        cuts = edit.get(key, options.get(key))
        if not isinstance(cuts, list) or len(cuts) >= _MAX_PAGES or not all(map(_fraction, cuts)):
            raise _OptionError("请检查分割线数量和位置。")
        edges = [0, *cuts, 1]
        if any(a >= b for a, b in zip(edges, edges[1:])):
            raise _OptionError("分割线应依次递增，不能重叠或落在边界上。")
        return edges
    manual = any(k in edit or k in options for k in ("cutsX", "cutsY"))
    count = _integer(options.get(cells, 1 if manual else 2), 1, 6, label)
    return [i / count for i in range(count + 1)]


def _tile_plan(reader, indices, options):
    edits = _page_edits(options, len(reader.pages), {"cutsX", "cutsY"})
    keep = options.get("keepOthers", False)
    if type(keep) is not bool:
        raise _OptionError("请指定是否保留未分割的页面。")
    chosen = set(indices)
    plan = []
    total = 0
    for index in (range(len(reader.pages)) if keep else indices):
        if index not in chosen:
            total += 1
            _check_count(total)
            plan.append((index, None, None))
            continue
        edit = edits.get(index, {})
        xs, ys = _boundaries(options, edit, "x"), _boundaries(options, edit, "y")
        total += (len(xs) - 1) * (len(ys) - 1)
        _check_count(total)
        plan.append((index, xs, ys))
    return plan, total


def _tile(reader, indices, options):
    plan, total = _tile_plan(reader, indices, options)
    writer = PdfWriter()
    placements = defaultdict(list)
    order = []
    for index, xs, ys in plan:
        source = reader.pages[index]
        if xs is None:
            xs = ys = [0, 1]
        view = _View.of(source)
        for top, bottom in zip(ys, ys[1:]):
            for left, right in zip(xs, xs[1:]):
                checkpoint(len(writer.pages), total)
                page = writer.add_page(source, excluded_keys=("/Annots",))
                if (left, top, right, bottom) != (0, 0, 1, 1):
                    margins = _crop_margins([left, top, right, bottom], *view.size)
                    view.trim(page, *margins)
                bounds = _View.of(page)
                placements[index].append(objects.Placement(page, (bounds.x0, bounds.y0, bounds.x1, bounds.y1)))
                order.append((0, index))
    objects.relocate(writer, [reader], {0: placements}, options.get("tileTarget", "first"))
    objects.preserve_layers(writer, [reader])
    objects.labels(writer, [reader], order, options.get("labelMode"))
    _attach_widgets(writer)
    return writer


def _guides(xs, ys, shrink):
    width, height = xs[-1] * shrink, ys[-1] * shrink
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(width, height))
    canvas.setLineWidth(0.5)
    canvas.setStrokeGray(0.42)
    canvas.setDash(4, 3)
    for x in xs[1:-1]:
        canvas.line(x * shrink, 0, x * shrink, height)
    for y in ys[1:-1]:
        canvas.line(0, height - y * shrink, width, height - y * shrink)
    canvas.showPage()
    canvas.save()
    return PdfReader(stream).pages[0]


def _sheet(sizes, rows, cols, layout, paper, orientation, inset):
    """Build physical cell boundaries, measured from the top left in points."""
    if layout == "long-h":
        # Match heights so every adjacent pair has a continuous vertical edge.
        height = max(h for w, h in sizes)
        widths, heights = [w * height / h for w, h in sizes], [height]
    elif layout == "long-v":
        width = max(w for w, h in sizes)
        widths, heights = [width], [h * width / w for w, h in sizes]
    elif paper == "actual":
        # Keep every original at 1:1, including mixed page sizes and rotations.
        widths = [max(w for w, h in sizes[i::cols]) for i in range(min(cols, len(sizes)))]
        heights = [max(h for w, h in sizes[i:i + cols]) for i in range(0, len(sizes), cols)]
    else:
        width, height = _PAPER[paper]
        if orientation == "landscape":
            width, height = height, width
        widths, heights = [width / cols] * cols, [height / rows] * rows
    xs, ys = list(accumulate(widths, initial=0)), list(accumulate(heights, initial=0))
    longest = max(xs[-1], ys[-1])
    if not isfinite(longest) or layout == "grid" and longest > 14400:
        raise _OptionError("实际尺寸拼接后纸张过大，请减少行列或选择标准纸张。")
    # A long strip can exceed the PDF reader's page limit. Fit the entire
    # strip once, preserving each page's aspect ratio and all vector content.
    shrink = min(1, 14400 / longest)
    if min(xs[-1], ys[-1]) * shrink < 1:
        raise _OptionError("拼接后页面过窄，请缩小页码范围。")
    positions = []
    for i, (w, h) in enumerate(sizes):
        row, col = divmod(i, len(widths))
        cell_w, cell_h = widths[col], heights[row]
        if layout == "grid" and paper == "actual":
            scale = 1
        elif layout == "grid":
            scale = min((cell_w - inset * 2) / w, (cell_h - inset * 2) / h)
        else:
            scale = cell_w / w
        x = xs[col] + (cell_w - w * scale) / 2
        y = ys[-1] - ys[row + 1] + (cell_h - h * scale) / 2
        positions.append((scale * shrink, x * shrink, y * shrink))
    return xs, ys, shrink, positions


def _layout(readers, indices, options, *, invoice, proof=None):
    rows, cols = _grid(options, invoice)
    paper = options.get("paper", "a4")
    layout = options.get("layout", "grid")
    orientation = options.get("orientation", "portrait")
    dashed = options.get("dashed", invoice)
    if (not isinstance(paper, str) or paper not in (*_PAPER, "actual")
            or layout not in ("grid", "long-v", "long-h")
            or orientation not in ("portrait", "landscape") or type(dashed) is not bool):
        raise _OptionError("请选择有效的纸张、拼接方式和分隔线设置。")
    capacity = rows * cols if layout == "grid" else len(indices)
    inset = (4 if invoice else 2) * mm
    writer = PdfWriter()
    mapping = defaultdict(lambda: defaultdict(list))
    last = (len(indices) - 1) // capacity
    for start in range(0, len(indices), capacity):
        number = start // capacity
        if proof is not None and number not in (0, last):
            continue
        checkpoint(start, len(indices))
        sources = [readers[doc].pages[i] for doc, i in indices[start:start + capacity]]
        views = [_View.of(source) for source in sources]
        xs, ys, shrink, positions = _sheet([v.points for v in views], rows, cols, layout,
                                           paper, orientation, inset)
        if proof is not None:
            # Actual-size sheets drop unused outer rows/columns. Count only
            # cells present in the finished sheet, including its empty cells.
            proof.append({"number": number + 1, "rows": len(ys) - 1, "cols": len(xs) - 1,
                          "empty": (len(ys) - 1) * (len(xs) - 1) - len(sources),
                          "shrink": shrink, "scales": [p[0] for p in positions]})
        page = writer.add_blank_page(xs[-1] * shrink, ys[-1] * shrink)
        # Merge only the visual content here. Annotation destinations can
        # refer to later sheets. Keep each isolated stream instead of repeatedly
        # decoding and re-encoding the previous pages in a long strip.
        streams = ArrayObject()
        cells = zip(sources, views, positions, strict=True)
        for i, (source, view, (scale, x, y)) in enumerate(cells, start):
            checkpoint(i, len(indices))
            bounds = (view.x0, view.y0, view.x1, view.y1)
            content = copy(source)
            content.cropbox = RectangleObject(bounds)
            content.pop("/Annots", None)
            objects.isolate_layer_resources(writer, content)
            transform = view.transform().scale(scale * view.unit).translate(x, y)
            page.merge_transformed_page(content, transform)
            doc, index = indices[i]
            mapping[doc][index].append(objects.Placement(page, bounds, transform))
            part = page.pop("/Contents", None)
            if part is not None:
                resolved = part.get_object()
                streams.extend(resolved if isinstance(resolved, ArrayObject) else [part])
        if streams:
            page[NameObject("/Contents")] = streams
        if dashed and (len(xs) > 2 or len(ys) > 2):
            page.merge_page(_guides(xs, ys, shrink))
    objects.relocate(writer, readers, mapping)
    objects.preserve_layers(writer, readers)
    _attach_widgets(writer)
    return writer


def _layout_indices(sizes, selected):
    if len(sizes) == 1:
        return [(0, i) for i in selected]
    return [(doc, i) for doc, count in enumerate(sizes) for i in range(count)]


def layout_proof(files, options, render):
    """Render only the first and last physical sheets through the export path."""
    tool = options.get("proofTool")
    if (not files or tool not in ("invoice", "nup") or tool == "nup" and len(files) != 1):
        raise _OptionError("请检查排版工具及文档数量。")
    readers = [source_reader(data) for _, data in files]
    sizes = [len(r.pages) for r in readers]
    _check_count(sum(sizes))
    if not all(sizes):
        raise _OptionError("文件中没有可处理的页面。")
    inputs = _layout_indices(sizes, _select(options.get("pages", ""), sizes[0]))
    sheets = []
    pdf = _save(_layout(readers, inputs, options, invoice=tool == "invoice", proof=sheets))
    for index, sheet in enumerate(sheets):
        checkpoint(index, len(sheets))
        preview = render(pdf, {"offset": index, "detail": True})
        sheet.update(image=preview["thumbnails"][0], size=preview["sizes"][0])
    return {"sheets": sheets, "total": sheets[-1]["number"], "pages": len(inputs)}


def _shrink_images(writer, level, protect, notices):
    from backend.pdf_compression import PHOTO_BUDGET, checked_photo, photo_pixels
    # Only simple, opaque photos. A mask, custom color mapping, or inline
    # image must stay with its original pixels. A shared resource is edited once.
    remaining = PHOTO_BUDGET
    seen = set()
    eligible = replaced = 0
    for i, page in enumerate(writer.pages):
        checkpoint(i, 2 * len(writer.pages))
        resources = page["/Resources"] if "/Resources" in page else {}
        objects = resources["/XObject"] if "/XObject" in resources else {}
        for name in objects:
            obj = objects[name]
            ref = getattr(obj, "indirect_reference", None)
            if not ref or ref in seen or obj.get("/Subtype") != "/Image":
                continue
            seen.add(ref)
            pixels = photo_pixels(obj, remaining)
            if not pixels:
                continue
            w, h = int(obj["/Width"]), int(obj["/Height"])
            remaining -= pixels
            eligible += 1
            try:
                item = page.images[name]
                if item.image is None or item.image.mode not in ("L", "RGB") or item.image.size != (w, h):
                    continue
                selected = checked_photo(item.image, level, len(item.data), protect, notices)
                if selected:
                    image, quality = selected
                    with image:
                        item.replace(image, quality=quality)
                        replaced += 1
            except (OSError, TypeError, ValueError, KeyError, PyPdfError, Image.DecompressionBombError):
                # Unsupported image codecs should not prevent stream compression.
                continue
    return len(seen), eligible, replaced


def _compress(reader, original, options):
    from backend.pdf_compression import compression_notes, profile_reader
    level = options.get("level", "balanced")
    if level not in ("lossless", "balanced", "strong"):
        raise _OptionError("请选择无损、均衡或强力压缩。")
    stats = profile_reader(reader, len(original))
    notices = set()
    writer = PdfWriter(clone_from=reader)
    reason = "无损模式只优化内容流和重复对象，保留原始图片。"
    if level != "lossless":
        seen, eligible, replaced = _shrink_images(writer, level, options.get("protectCodes") is not False, notices)
        if not seen:
            reason = "页面资源中未找到可单独压缩的图片，文字和矢量内容的压缩空间有限。"
        elif not eligible:
            reason = f"检查到 {seen} 张图片。因尺寸、像素预算、透明蒙版或颜色格式限制，均保留原图。"
        elif not replaced:
            reason = f"尝试压缩 {eligible} 张图片，未得到更小的可用图片。"
        else:
            reason = f"已尝试替换 {replaced} 张图片，节省的空间不足以抵消重新写入 PDF 的开销。"
    offset = len(writer.pages) if level != "lossless" else 0
    for i, page in enumerate(writer.pages):
        checkpoint(i + offset, offset + len(writer.pages))
        page.compress_content_streams(level=9)
    writer.compress_identical_objects()
    try:
        result = _save(writer, min(len(original), _MAX_BYTES))
    except _OptionError:
        if len(original) > _MAX_BYTES:
            raise
        result = original
    if len(result) >= len(original):
        warn("未减小，已返回原文件。" + reason)
        result = original
    else:
        warn(f"体积减小 {(1 - len(result)/len(original)):.1%}。" +
             (reason if level == "lossless" or not replaced else f"检查到 {seen} 张图片，已压缩 {replaced} 张。"))
    for note in sorted(notices):
        warn(note)
    for note in compression_notes(stats):
        warn(note)
    return result


def _order(reader, options):
    order = options.get("order")
    if not isinstance(order, list):
        raise _OptionError("请提供页面顺序。")
    _check_count(len(order))
    rotations = options.get("rotations", [0] * len(order))
    if not isinstance(rotations, list) or len(rotations) != len(order):
        raise _OptionError("每个页面都需要一个对应的旋转角度。")
    pages = [_integer(n, 1, len(reader.pages), "页码") - 1 for n in order]
    if len(set(pages)) != len(pages):
        raise _OptionError("整理页面时不能重复选择同一页。")
    return pages, rotations


def _organize(reader, options):
    pages, rotations = _order(reader, options)
    writer = _SelectionWriter()
    writer.append(reader, pages=pages)
    objects.preserve_layers(writer, [reader])
    objects.labels(writer, [reader], [(0, i) for i in pages], options.get("labelMode"))
    for i, (page, angle) in enumerate(zip(writer.pages, rotations, strict=True)):
        checkpoint(i, len(rotations))
        page.rotation = (page.rotation + _angle(angle, zero=True)) % 360
    return writer


def _edit(action, reader, indices, options):
    if action == "tile":
        return _tile(reader, indices, options)
    if action in ("delete", "extract"):
        if action == "delete":
            removed = set(indices)
            indices = [i for i in range(len(reader.pages)) if i not in removed]
            _check_count(len(indices))
        writer = _SelectionWriter()
        writer.append(reader, pages=indices)
        objects.preserve_layers(writer, [reader])
        objects.labels(writer, [reader], [(0, i) for i in indices], options.get("labelMode"))
        return writer
    writer = PdfWriter(clone_from=reader)
    if action == "blank":
        after = _integer(options.get("after", len(reader.pages)), 0, len(reader.pages), "插入位置")
        count = _integer(options.get("count", 1), 1, _MAX_PAGES, "空白页数")
        _check_count(len(reader.pages) + count)
        paper = options.get("blankPaper", "previous")
        if paper in ("previous", "next"):
            index = max(0, after - 1) if paper == "previous" else min(after, len(reader.pages) - 1)
            width, height = _View.of(reader.pages[index]).points
        elif isinstance(paper, str) and paper in _PAPER:
            width, height = _PAPER[paper]
            orientation = options.get("orientation", "portrait")
            if orientation not in ("portrait", "landscape"):
                raise _OptionError("请选择有效的空白页方向。")
            if orientation == "landscape":
                width, height = height, width
        else:
            raise _OptionError("请选择有效的空白页尺寸。")
        for i in range(count):
            checkpoint(i, count)
            writer.insert_blank_page(width, height, after + i)
        order = [(0, i) for i in range(len(reader.pages))]
        order[after:after] = [None] * count
        objects.labels(writer, [reader], order, options.get("labelMode"))
    elif action == "rotate":
        angle = _angle(options.get("angle", 90))
        for i, index in enumerate(indices):
            checkpoint(i, len(indices))
            page = writer.pages[index]
            page.rotation = (page.rotation + angle) % 360
    elif action == "crop":
        edits = _page_edits(options, len(reader.pages), {"cropBox"})
        margins = [_length(options.get(key, 0), label) for key, label in
                   (("top", "上边距"), ("right", "右边距"), ("bottom", "下边距"), ("left", "左边距"))]
        for i, index in enumerate(indices):
            checkpoint(i, len(indices))
            page = writer.pages[index]
            view = _View.of(page)
            edit = edits.get(index, {})
            if "cropBox" in edit or "cropBox" in options:
                box = edit.get("cropBox", options.get("cropBox"))
                view.trim(page, *_crop_margins(box, *view.size))
            else:
                view.trim(page, *(d / view.unit for d in margins))
    elif action == "width":
        factors = {}
        if "basePage" in options:
            base = _integer(options["basePage"], 1, len(reader.pages), "基准页")
            width = _View.of(reader.pages[base - 1]).points[0]
        else:
            width = _length(options.get("width", 210), "页面宽度", low=1)
        for i, index in enumerate(indices):
            checkpoint(i, len(indices))
            page = writer.pages[index]
            view = _View.of(page)
            w, h = view.size
            if width * h / w > 14400:
                raise _OptionError("缩放后的页面过高，请减小目标宽度。")
            if width != w * view.unit:
                factor = width / (w * view.unit)
                factors[page.indirect_reference.idnum] = factor
                objects.scale_page(page, factor)
        if factors:
            objects.scale_targets(writer, factors)
    return writer


def _replacement_target(spec, count, sources):
    """Return removed page indices and insertion points in the retained base."""
    if not isinstance(spec, str) or not spec.strip() or len(spec) > 8192:
        raise _OptionError("请填写主文档中要替换的页码，如 2-4 或 2,5-6。")
    removed, positions = [], []
    for part in re.split(r"[,，、]", spec):
        if not part.strip():
            raise _OptionError("请检查替换页码，逗号之间不能留空。")
        indices = _select(part, count)
        if removed and indices[0] <= removed[-1]:
            raise _OptionError("请按升序填写主文档替换页码，不能重复或重叠。")
        if not removed or indices[0] != removed[-1] + 1:
            positions.append(indices[0] - len(removed))
        removed.extend(indices)
    if len(positions) == 1:
        positions *= sources
    elif len(positions) != sources:
        raise _OptionError(f"选中了 {len(positions)} 段不连续的页面，请按顺序提供同等数量的替换文件。")
    return removed, positions


def _insertion_plan(action, sizes, options):
    # Positions refer to the original base document. Stable sorting preserves
    # upload order for several inserts at the same boundary.
    if action == "insert" and "insertPlan" in options:
        items = options["insertPlan"]
        if not isinstance(items, list) or len(items) != len(sizes) - 1:
            raise _OptionError("请为每份插入文档设置插入位置和页码。")
    else:
        item = ({"after": options.get("after", sizes[0]), "pages": options.get("insertPages", "")}
                if action == "insert" else {"after": sizes[0]})
        items = [item] * (len(sizes) - 1)
    removed, positions = [], []
    if action == "insert" and "replacePages" in options:
        removed, positions = _replacement_target(options["replacePages"], sizes[0], len(items))
    plan = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict) or "after" not in item or set(item) - {"after", "pages"}:
            raise _OptionError("请检查插入位置和页码。")
        after = positions[i - 1] if positions else _integer(item["after"], 0, sizes[0], "插入位置")
        selected = _select(item.get("pages", ""), sizes[i])
        plan.append((after, i, selected))
    return sorted(plan, key=lambda entry: entry[0]), removed


def _combine(action, files, options):
    if len(files) < 2:
        raise _OptionError("请至少选择两份 PDF。")
    readers = [source_reader(data) for _, data in files]
    sizes = [len(reader.pages) for reader in readers]
    _check_count(sum(sizes))
    if not all(sizes):
        raise _OptionError("文件中没有可处理的页面。")
    _select(options.get("pages", ""), sizes[0])
    plan, removed = _insertion_plan(action, sizes, options)
    excluded = set(removed)
    retained = [i for i in range(sizes[0]) if i not in excluded]
    notes = []
    mode = options.get("labelMode")
    if removed:
        incoming = sum(len(chosen) for _, _, chosen in plan)
        target = "全部页面" if not retained else f"第 {options['replacePages'].strip()} 页"
        if len(target) > 64:
            target = f"选中的 {len(removed)} 页"
        notes.append(f"主文档{target}将被替换，换入 {incoming} 页，输出共 {len(retained) + incoming} 页。")
        notes.extend("主文档中，" + msg for msg in objects.impact(readers[0], [retained], mode))
        for _, i, chosen in plan:
            notes.extend(f"替换文件 {i} 中，" + msg for msg in objects.impact(readers[i], [chosen], mode))

    # Import each reader only once so links crossing a replaced section still
    # resolve to their original retained page, including named destinations.
    active = readers if retained else readers[1:]
    objects.isolate_names(active)
    forms = [r for r in active if "/AcroForm" in r.root_object]
    if len(forms) > 1:
        for i, form in enumerate(forms, 1):
            form.add_form_topname(f"file{i}")
    writer = _SelectionWriter()
    if retained:
        writer.append(readers[0], pages=retained)
    order = [(0, i) for i in retained]
    added = 0
    for step, (after, i, chosen) in enumerate(plan, 1):
        checkpoint(step, len(readers))
        writer.merge(after + added, readers[i], pages=chosen)
        order[after + added:after + added] = [(i, n) for n in chosen]
        added += len(chosen)
    objects.preserve_layers(writer, active)
    objects.labels(writer, readers, order, mode, prefer_first=bool(removed))
    return writer, order, removed, notes[:200]


def replacement_proof(files, options, render):
    """Preview a single real output page and return its complete source map."""
    if not isinstance(options, dict) or "replacePages" not in options:
        raise _OptionError("请指定主文档中要替换的页码。")
    _page_options(options)
    try:
        writer, order, removed, notes = _combine("insert", files, options)
        offset = _integer(options.get("offset", removed[0]), 0, len(order) - 1, "预览页索引")
        result = render(_save(writer), {"offset": offset, "detail": True})
        result.update(total=len(order), offset=offset, notes=notes, removed=[n + 1 for n in removed],
                      order=[{"file": doc, "page": n + 1} for doc, n in order])
        return result
    except (_OptionError, objects.LayerError, InterruptedError):
        raise
    except Exception:
        raise ValueError("无法预览替换结果，请检查 PDF 是否完整并已解密。") from None


_IMPACT_TOOLS = ("delete", "split", "extract", "organize", "tile")


def _page_options(options):
    if options.get("labelMode", "preserve") not in ("preserve", "renumber"):
        raise _OptionError("请选择保留原页标签或连续编号。")
    if options.get("tileTarget", "first") not in ("first", "last"):
        raise _OptionError("请选择整页链接的目标分片。")
    if type(options.get("visibleOnly", False)) is not bool:
        raise _OptionError("请指定是否仅保留可见内容。")


def _impact(action, reader, options, indices, crossing=None):
    tile = None
    if action == "extract" and type(options.get("separate", False)) is not bool:
        raise _OptionError("请指定是否逐页导出。")
    if action == "delete":
        removed = set(indices)
        groups = [[i for i in range(len(reader.pages)) if i not in removed]]
        _check_count(len(groups[0]))
    elif action == "organize":
        groups = [_order(reader, options)[0]]
    elif action == "tile":
        plan, _ = _tile_plan(reader, indices, options)
        groups = [[i for i, _, _ in plan]]
        cut = {i for i, x, y in plan if x and (len(x) > 2 or len(y) > 2)}
        tile = cut, options.get("tileTarget", "first")
        if crossing is not None:
            for i, xs, ys in plan:
                if i in cut:
                    checkpoint()
                    page = reader.pages[i]
                    crossing.extend(objects.crossing_cuts(page, i, _View.of(page), xs, ys))
    elif action == "split" or options.get("separate"):
        groups = _batches(reader, options, indices, separate=action == "extract")
    else:
        groups = [indices]
    notes = objects.impact(reader, groups, options.get("labelMode"), tile)
    if crossing:
        pages = sorted({line["page"] for line in crossing})
        names = "、".join(map(str, pages[:8]))
        suffix = f" 等 {len(pages)}" if len(pages) > 8 else ""
        notes.insert(0, f"第 {names}{suffix} 页的分割线穿过表单控件。建议先移开切线，否则只有一个分片能编辑该字段，其他分片保留静态画面。")
    return notes


def page_impact(action: str, data: bytes, options: dict) -> dict:
    """Use the export selection logic to preview references affected by an edit."""
    if action not in _IMPACT_TOOLS or not isinstance(options, dict):
        raise _OptionError("请选择需要预检的页面操作。")
    _page_options(options)
    try:
        reader = source_reader(data)
        _check_count(len(reader.pages))
        indices = _select(options.get("pages", ""), len(reader.pages))
        crossing = []
        result = {"notes": _impact(action, reader, options, indices, crossing)}
        if action == "tile":
            result["crossingCuts"] = crossing
        return result
    except (_OptionError, InterruptedError):
        raise
    except Exception:
        raise ValueError("无法检查页面引用，请检查 PDF 是否完整并已解密。") from None


def _visible_copy(writer):
    """Rebuild every page using only the post-crop pixels, never its source objects."""
    output = PdfWriter()
    remaining = _MAX_BYTES
    with pdfium_document(_save(writer), forms=True) as (doc, _):
        for i, source in enumerate(writer.pages):
            checkpoint(i, len(writer.pages))
            width, height = _View.of(source).points
            unit = float(source.user_unit)
            with _pdfium_lock, closing(doc[i]) as page:
                scale = min(2 * unit, 4096 / max(page.get_size()))
                image = bitmap_image(page.render(scale=scale, draw_annots=True))
            with image, _Output(remaining) as buffer:
                canvas = Canvas(buffer, pagesize=(width, height), pageCompression=1)
                canvas.drawImage(ImageReader(image), 0, 0, width, height)
                canvas.showPage()
                canvas.save()
                remaining -= buffer.tell()
                output.add_page(PdfReader(buffer).pages[0])
    warn("已按裁剪后可见画面生成整份图像副本，文字、表单、批注和链接不再可编辑。")
    return _save(output)


def _process(action, files, options):
    if action not in _NAMES or not isinstance(options, dict):
        raise _OptionError("不支持的 PDF 页面操作或参数。")
    if not files:
        raise _OptionError("请先选择 PDF 文件。")
    _page_options(options)
    if action in ("merge", "insert"):
        writer, _, removed, notes = _combine(action, files, options)
        for note in notes:
            warn(note)
        name = "替换页面" if removed else _NAMES[action]
        objects.review_layers(writer)
        return [(name + ".pdf", _save(writer))]
    if action != "invoice" and len(files) != 1:
        raise _OptionError("此操作仅支持一份 PDF。")
    readers = [source_reader(data) for _, data in files]
    sizes = [len(reader.pages) for reader in readers]
    _check_count(sum(sizes))
    if not all(sizes):
        raise _OptionError("文件中没有可处理的页面。")
    first = readers[0]
    indices = _select(options.get("pages", ""), sizes[0])
    if action == "split":
        return _split(first, options, indices)
    if action == "extract" and options.get("separate") is True:
        return _split(first, options, indices, separate=True)
    if action in _IMPACT_TOOLS:
        for note in _impact(action, first, options, indices):
            warn(note)
    if action == "compress":
        objects.review_layers(first)
        result = _compress(first, files[0][1], options)
        return [("压缩.pdf", result)]
    if action in ("nup", "invoice"):
        inputs = _layout_indices(sizes, indices)
        writer = _layout(readers, inputs, options, invoice=action == "invoice")
    elif action == "organize":
        writer = _organize(first, options)
    else:
        writer = _edit(action, first, indices, options)
    if action == "crop":
        if options.get("visibleOnly"):
            return [("裁剪-可见副本.pdf", _visible_copy(writer))]
        warn("普通裁剪仅改变显示范围，框外对象仍可能被读取。需要去除框外对象时请生成仅可见图像副本。")
    objects.review_layers(writer)
    return [(_NAMES[action] + ".pdf", _save(writer))]


def process(action: str, files: list[tuple[str, bytes]], options: dict) -> list[tuple[str, bytes]]:
    """Edit already decrypted PDFs. Never expose source text in parser errors."""
    try:
        checkpoint()
        outputs = _process(action, files, options)
        checkpoint(1, 1)
        if len(files) == 1:
            stem = PureWindowsPath(files[0][0]).stem[:48]
            return [(f"{stem}-{name}", data) for name, data in outputs]
        return outputs
    except (_OptionError, objects.LayerError, InterruptedError):
        raise
    except Exception:
        raise ValueError("无法处理 PDF，请检查文件是否完整、已解密且页面格式有效。") from None
