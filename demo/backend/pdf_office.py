"""Offline PDF/Office conversion. Only the isolated import engine opens Office files."""
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from dataclasses import dataclass, field
from functools import lru_cache
from io import BytesIO
import math
from pathlib import Path
import re
import shutil
import subprocess
import threading

from backend.pdf_tool_common import (
    _pdfium_lock, checkpoint, current_job, file_progress, page_numbers, pdfium_document, review, warn,
)


_FORMATS = {
    "pdf-word": (".pdf", ".docx"), "pdf-excel": (".pdf", ".xlsx"),
    "pdf-ppt": (".pdf", ".pptx"), "word-pdf": (".docx", ".pdf"),
    "excel-pdf": (".xlsx", ".pdf"), "ppt-pdf": (".pptx", ".pdf"),
}
_MAX_OUTPUT = 50 * 1024 * 1024
_LIMIT = "文档内容过多，请拆分文件或减少页数。"
_BAD_IMAGE = "图片过大，请压缩图片后重试。"
_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


class _Problem(ValueError):
    """Only these diagnostics and page selection errors may reach the user."""


class _Output(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > _MAX_OUTPUT:
            raise _Problem("转换结果超过 50 MB，请拆分文件后重试。")
        return super().write(data)


class _Budget:
    def __init__(self):
        self.pixels = self.cells = self.characters = self.scans = 0
        self.ocr_cache = OrderedDict()
        self.cache_scans = False

    def image(self, w, h):
        self.pixels += w * h
        if (min(w, h) <= 0 or max(w, h) > 16000 or w * h > 20_000_000
                or self.pixels > 120_000_000):
            raise _Problem(_BAD_IMAGE)

    def text(self, value):
        text = _BAD_XML.sub("", str(value) if value is not None else "")
        self.characters += len(text)
        self.cells += 1
        if self.cells > 80_000 or self.characters > 2_000_000 or len(text) > 100_000:
            raise _Problem(_LIMIT)
        return text


def _selection(options, count):
    try:
        pages = page_numbers(options.get("pages", ""), count)
    except ValueError as e:
        raise _Problem(str(e)) from None
    if not pages or len(pages) > 200:
        raise _Problem("请选取 1 至 200 页进行转换。")
    return pages


def _render(doc, index, budget, scale=2, *, hide_text=False):
    import pypdfium2 as pdfium
    with _pdfium_lock, closing(doc[index]) as page:
        w, h = page.get_size()
        if not (1 <= w <= 50000 and 1 <= h <= 50000):
            raise _Problem("PDF 页面尺寸异常，无法转换。")
        scale = min(scale, 3000 / max(w, h))
        budget.image(math.ceil(w * scale), math.ceil(h * scale))
        source_pixels = 0
        for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
            iw, ih = obj.get_px_size()
            source_pixels += iw * ih
            if iw * ih > 40_000_000 or source_pixels > 80_000_000:
                raise _Problem(_BAD_IMAGE)
        if hide_text:
            # Only the transient render handle is affected. Retain paths, fills and
            # photographs underneath editable slide text without printing it twice.
            for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_TEXT]):
                if not pdfium.raw.FPDFPageObj_SetIsActive(obj, False):
                    raise _Problem("无法分离文字与背景，请改用图片幻灯片。")
        with closing(page.render(scale=scale)) as bitmap:
            return bitmap.to_pil().convert("RGB")


@lru_cache(maxsize=1)
def _rapid_engine():
    # Explicit local paths bypass RapidOCR's automatic model download. This
    # recognition model has a built-in dictionary, so no remote dictionary is needed.
    import hashlib
    from importlib import import_module
    # The embedded Windows distribution can use external Tesseract instead.
    rapidocr = import_module("rapidocr")

    root = Path(rapidocr.__file__).parent / "models"
    paths = {"Det.model_path": root / "PP-OCRv6_det_small.onnx",
             "Rec.model_path": root / "PP-OCRv6_rec_small.onnx",
             "Cls.model_path": root / "ch_ppocr_mobile_v2.0_cls_mobile.onnx"}
    if not all(p.is_file() for p in paths.values()):
        return None
    with paths["Rec.model_path"].open("rb") as model:
        if hashlib.file_digest(model, "sha256").hexdigest() != (
                "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884"):
            return None
    return rapidocr.RapidOCR(params={
        **{k: str(path) for k, path in paths.items()}, "Global.log_level": "error",
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    })


@dataclass(frozen=True)
class _Style:
    face: str = "Microsoft YaHei"
    size: float = 11
    bold: bool = False
    italic: bool = False
    color: str = "000000"


@dataclass
class _Text:
    value: str
    box: tuple
    style: _Style = _Style()
    rotation: int = 0
    prose_column: bool = False
    confidence: float | None = None
    small_print_risk: bool = False

    @property
    def uncertain(self):
        # A review threshold for a line, not a predicted character error rate.
        return self.small_print_risk or (self.confidence is not None and self.confidence < .90)


@dataclass
class _Table:
    values: list
    xs: list
    ys: list
    merges: list = field(default_factory=list)
    styles: dict = field(default_factory=dict)
    source_turns: int = 0
    fills: dict = field(default_factory=dict)
    alignments: dict = field(default_factory=dict)
    ruled: bool = False
    uncertain: set = field(default_factory=set)
    nested: set = field(default_factory=set)
    slide_box: tuple = ()
    rule_color: str | None = None

    @property
    def box(self):
        return self.xs[0], self.ys[0], self.xs[-1], self.ys[-1]


@dataclass
class _Figure:
    stream: BytesIO
    box: tuple
    description: str = ""


def _style(char):
    font = re.sub(r"^[A-Z]{6}\+", "", char.get("fontname", ""))
    name = font.lower()
    face = re.sub(r"(?i)[,-]?(bold|italic|bolditalic|regular|oblique|boldoblique|[0-9]+)(mt)?$", "", font)
    face = {"microsoftyahei": "Microsoft YaHei", "times": "Times New Roman",
            "timesnewromanps": "Times New Roman", "helvetica": "Arial",
            "simsun": "SimSun", "stsong-light": "SimSun"}.get(face.lower(), face)
    face = _BAD_XML.sub("", face)[:64] or "Microsoft YaHei"
    color = char.get("non_stroking_color")
    if isinstance(color, (tuple, list)) and len(color) in (1, 3, 4) and all(
            isinstance(v, (float, int)) and 0 <= v <= 1 for v in color):
        if len(color) == 1:
            color = color * 3
        if len(color) == 4:
            color = [(1 - v) * (1 - color[3]) for v in color[:3]]
        color = "".join(f"{round(255 * v):02X}" for v in color)
    else:
        color = "000000"
    return _Style(face, min(200, max(2, char["size"])), "bold" in name or "black" in name,
                  "italic" in name or "oblique" in name, color)


# Only the cached RapidOCR instance is shared. Inference never owns the PDFium lock.
_ocr_lock = threading.Lock()


def _confidence(score, scale=1):
    try:
        value = float(score) / scale
        return value if 0 <= value <= 1 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _ink_window(image):
    """Discard only white margins of sparse large scans, never internal gaps."""
    if image.mode != "RGB" or image.width * image.height < 1_000_000:
        return None
    # Include even a one-channel, one-level mark in the bounding box.
    from PIL import ImageChops
    with closing(ImageChops.invert(image)) as ink:
        box = ink.getbbox()
    if not box:
        return None
    left, top, right, bottom = box
    pad = max(32, max(image.size) // 40)
    left, top = max(0, left-pad), max(0, top-pad)
    right, bottom = min(image.width, right+pad), min(image.height, bottom+pad)
    w, h = right-left, bottom-top
    if min(w, h) >= 96 and w*h <= .40 * image.width*image.height and max(w, h) < 8 * min(w, h):
        return left, top, right, bottom


def _ocr(image):
    with _ocr_lock:
        checkpoint()
        try:
            engine = _rapid_engine()
        except Exception:
            engine = None
        if engine is not None:
            from backend.pdf_scan_quality import recognize_scan, refine_small_text
            window = _ink_window(image)
            x = y = 0
            if window:
                x, y = window[:2]
                with image.crop(window) as crop:
                    result = recognize_scan(engine, crop)
                # Keep the full-page fallback if the engine rejects a short crop.
                if not getattr(result, "txts", None):
                    checkpoint()
                    x = y = 0
                    result = recognize_scan(engine, image)
            else:
                result = recognize_scan(engine, image)
            texts, boxes = list(getattr(result, "txts", None) or ()), getattr(result, "boxes", None)
            if boxes is None or len(boxes) != len(texts):
                return texts
            scores = getattr(result, "scores", None)
            if scores is None or len(scores) != len(texts):
                scores = [None] * len(texts)
            words = [_Text(text, (x+float(min(xs)), y+float(min(ys)), x+float(max(xs)), y+float(max(ys))),
                           confidence=_confidence(score))
                     for text, points, score in zip(texts, boxes, scores) for xs, ys in [zip(*points)]]
            refine_small_text(engine, image, words)
            return words
    exe = shutil.which("tesseract")
    if not exe:
        raise _Problem("本机没有可用的 OCR 引擎，请安装 RapidOCR 离线模型或 Tesseract 语言包。")

    def run(args, data=None):
        return subprocess.run([exe, *args], input=data, capture_output=True, timeout=45,
                              check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                              ).stdout.decode("utf-8", "replace").splitlines()
    try:
        available = run(["--list-langs"])
        languages = "+".join(lang for lang in ("chi_sim", "chi_tra", "eng") if lang in available)
        if not languages:
            raise _Problem("没有找到可用的中英文 OCR 语言包。")
        data = BytesIO()
        image.save(data, "PNG")
        lines = run(["stdin", "stdout", "-l", languages, "tsv"], data.getvalue())
        words = []
        for row in lines:
            parts = row.split("\t", 11)
            if len(parts) == 12 and parts[0] == "5" and parts[11].strip():
                x, y, w, h = map(int, parts[6:10])
                words.append(_Text(parts[11].strip(), (x, y, x + w, y + h),
                                   confidence=_confidence(parts[10], 100)))
        return words
    except (OSError, subprocess.SubprocessError):
        raise _Problem("本机 OCR 未能完成识别，请检查语言包或减少页数。") from None


def _lines(line, budget):
    """Keep significant horizontal gaps as potential borderless cell breaks."""
    chars = line["chars"]
    if not chars:
        return
    # pdfminer returns character positions in displayed page coordinates.
    # Rotated text may arrive in the opposite order to the writing direction.
    a, b = chars[0].get("matrix", (1, 0))[:2]
    angle = round(math.degrees(math.atan2(-b, a)) / 90) * 90 % 360
    vertical = angle in (90, 270)
    start, end = ("top", "bottom") if vertical else ("x0", "x1")
    groups = []
    for char in chars:
        if not char["text"].strip():
            continue
        if not groups or char[start] - groups[-1][-1][end] > max(10, char["size"] * 1.1):
            groups.append([])
        groups[-1].append(char)
    # pdfplumber omits space glyphs from chars. In a 6pt font a real word
    # boundary can be much narrower than the fallback 2pt tracking heuristic.
    # Reuse its word breaks only when all visible glyphs match in order.
    raw = line["text"]
    offsets = []
    if len(groups) > 1 and "".join(raw.split()) == "".join(c["text"] for g in groups for c in g):
        offsets = [i for i, ch in enumerate(raw) if not ch.isspace()]
    cursor = 0
    for group in groups:
        if len(groups) == 1:
            value = raw
        elif offsets:
            length = sum(len(c["text"]) for c in group)
            value = raw[offsets[cursor]:offsets[cursor+length-1]+1]
            cursor += length
        else:
            value = "".join((" " if i and c[start] - group[i-1][end] > 2 else "") + c["text"]
                            for i, c in enumerate(group))
        if angle in (180, 270):
            value = value[::-1]
        value = budget.text(value).strip()
        if value:
            yield _Text(value, (min(c["x0"] for c in group), min(c["top"] for c in group),
                                max(c["x1"] for c in group), max(c["bottom"] for c in group)), _style(group[0]), angle)


def _ruled(table, budget, *, claimed=None):
    """Read one grid. With shared glyph ownership, defer rotation until after nesting."""
    from bisect import bisect_right
    from backend.pdf_table_styles import cell_content, cell_fills, grid_ink

    rows = table.rows
    cols = len(rows[0].cells)
    if cols > 64 or len(rows) * cols > 20000:
        raise _Problem(_LIMIT)
    if len(rows) < 2 or cols < 2:
        return None
    xs = sorted({b[0] for b in table.cells}) + [table.bbox[2]]
    ys = sorted({b[1] for b in table.cells}) + [table.bbox[3]]
    grid = _Table([], xs, ys, ruled=True)
    if len(xs) != cols + 1 or len(ys) != len(rows) + 1:
        raise _Problem("无法确定表格行列，请缩小页码范围。")
    x_index, y_index = {x: i for i, x in enumerate(xs)}, {y: i for i, y in enumerate(ys)}
    anchors = {}
    for r, row in enumerate(rows):
        for c, cell in enumerate(row.cells):
            if cell is None:
                continue
            end_c = x_index.get(cell[2], c + 1) - 1
            end_r = y_index.get(cell[3], r + 1) - 1
            if (end_r > r or end_c > c) and end_r >= r and end_c >= c and all(
                    rows[i].cells[j] is None for i in range(r, end_r + 1)
                    for j in range(c, end_c + 1) if (i, j) != (r, c)):
                grid.merges.append((r, c, end_r, end_c))
                for i in range(r, end_r + 1):
                    for j in range(c, end_c + 1):
                        anchors[i, j] = (r, c)
    # Apply pdfplumber's half-open glyph-center test once. Text centered
    # over a merge may lie entirely outside the first physical column.
    orientations = [0] * 4
    glyphs = {}
    for char in table.page.chars:
        if claimed is not None and id(char) in claimed:
            continue
        x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
        i, j = bisect_right(ys, y) - 1, bisect_right(xs, x) - 1
        if not (0 <= i < len(rows) and 0 <= j < cols):
            continue
        i, j = anchors.get((i, j), (i, j))
        cell = rows[i].cells[j]
        if cell is None or not (cell[0] <= x < cell[2] and cell[1] <= y < cell[3]):
            continue
        glyphs.setdefault((i, j), []).append(char)
        if char.get("matrix") and char["text"].strip():
            a, b = char["matrix"][:2]
            orientations[round(math.degrees(math.atan2(-b, a)) / 90) % 4] += 1
    # Landscape pages can already have upright text. Use the predominant
    # glyph orientation, not /Rotate alone, to determine the reading order.
    angle = next((a for a in (1, 2, 3) if orientations[a] > .8 * sum(orientations)), 0)
    for i, row in enumerate(rows):
        checkpoint()
        values = []
        for j, cell in enumerate(row.cells):
            text = ""
            if (i, j) in glyphs:
                text, first, align = cell_content(glyphs[i, j], cell, angle)
                if first:
                    grid.styles[i, j] = _style(first)
                    grid.alignments[i, j] = align
            values.append(budget.text(text))
        grid.values.append(values)
    if not any(cell.strip() for row in grid.values for cell in row):
        return None
    grid.fills = cell_fills(table.page.rects, rows, xs, ys, _style)
    grid.rule_color = grid_ink(table.page.edges, xs, ys, _style)
    if claimed is not None:
        # Resolve nesting in page coordinates before restoring reading order.
        claimed.update(id(char) for group in glyphs.values() for char in group)
        grid.source_turns = angle
        return grid
    return _upright_grid(grid, angle)


def _upright_grid(grid, turns):
    """Undo quarter turns while keeping each merged value at the new top left."""
    if turns % 2 and len(grid.values) > 64:
        raise _Problem("旋转后表格超过 64 列，请按区域拆分转换。")
    for _ in range(turns):
        width = len(grid.values[0])
        values = [list(row) for row in zip(*grid.values)][::-1]
        metadata = [{(width-1-c, r): value for (r, c), value in source.items()}
                    for source in (grid.styles, grid.fills, grid.alignments)]
        flags = [{(width-1-c, r) for r, c in source} for source in (grid.uncertain, grid.nested)]
        merges = []
        for i, j, k, c in grid.merges:
            row = width - 1 - c
            merges.append((row, i, width-1-j, k))
            if c != j:
                old = width - 1 - j
                values[row][i], values[old][i] = values[old][i], ""
                for mapping in metadata:
                    if (old, i) in mapping:
                        mapping[row, i] = mapping.pop((old, i))
                for marked in flags:
                    if (old, i) in marked:
                        marked.remove((old, i))
                        marked.add((row, i))
        # Keep the same anchor on the PDF page, and recover relative column
        # widths and row heights from the opposing axis.
        x0, y0, x1, y1 = grid.box
        xs = [x0 + (y-y0) * (x1-x0)/(y1-y0) for y in grid.ys]
        ys = [y0 + (x1-x) * (y1-y0)/(x1-x0) for x in reversed(grid.xs)]
        grid = _Table(values, xs, ys, merges, metadata[0], turns, fills=metadata[1],
                      alignments=metadata[2], ruled=grid.ruled, uncertain=flags[0], nested=flags[1],
                      rule_color=grid.rule_color)
    return grid


def _blocks(page, budget):
    """Merge ruled tables and the remaining lines by page position, without echoing cells."""
    from backend.pdf_table_layout import inset

    chars = page.chars
    if len(chars) > 80_000:
        raise _Problem(_LIMIT)
    if not any(c.get("text", "").strip() for c in chars):
        return []
    blocks, claimed = [], set()
    if len(page.edges) <= 1200:
        # Let the smallest grid claim its glyphs first so an enclosing cell
        # cannot repeat the inner rows as a second paragraph.
        count = 0
        for table in sorted(page.find_tables(), key=lambda t: _area(t.bbox)):
            checkpoint()
            if count >= 100:
                raise _Problem(_LIMIT)
            grid = _ruled(table, budget, claimed=claimed)
            if grid:
                count += 1
                for child in blocks[:]:
                    combined = inset(grid, child, budget)
                    if combined is not None:
                        blocks.remove(child)
                        grid = combined
                blocks.append(grid)
        blocks = [_upright_grid(grid, grid.source_turns) for grid in blocks]

    text = page.filter(lambda obj: obj.get("object_type") == "char" and id(obj) not in claimed) if claimed else page
    for line in text.extract_text_lines(return_chars=True):
        blocks.extend(_lines(line, budget))
    return sorted(blocks, key=lambda b: (b.box[1], b.box[0]))


def _line_rows(blocks):
    """Group OCR words and native fragments into horizontal rows."""
    rows = []
    for item in sorted(blocks, key=lambda b: (b.box[1], b.box[0])):
        x0, top, x1, bottom = item.box
        if rows and isinstance(item, _Text) and isinstance(rows[-1][0], _Text):
            _, a, _, b = rows[-1][0].box
            if min(b, bottom) - max(a, top) >= .48 * min(b - a, bottom - top):
                rows[-1].append(item)
                continue
        rows.append([item])
    for row in rows:
        row.sort(key=lambda b: b.box[0])
    return rows


def _borderless(rows):
    # Require repeated, non-overlapping column bands. Never split dates,
    # amounts, product descriptions or other strings on whitespace alone.
    n = len(rows[0])
    left = [min(row[i].box[0] for row in rows) for i in range(n)]
    right = [max(row[i].box[2] for row in rows) for i in range(n)]
    if any(a >= b for a, b in zip(right, left[1:])):
        return None
    top = [min(item.box[1] for item in row) for row in rows]
    bottom = [max(item.box[3] for item in row) for row in rows]
    if any(a >= b for a, b in zip(bottom, top[1:])):
        return None
    xs = [left[0]] + [(a + b) / 2 for a, b in zip(right, left[1:])] + [right[-1]]
    ys = [top[0]] + [(a + b) / 2 for a, b in zip(bottom, top[1:])] + [bottom[-1]]
    return _Table([[item.value for item in row] for row in rows], xs, ys,
                  styles={(i, j): item.style for i, row in enumerate(rows) for j, item in enumerate(row)},
                  uncertain={(i, j) for i, row in enumerate(rows) for j, item in enumerate(row) if item.uncertain})


def _prose_columns(rows):
    """Long aligned paragraphs in facing columns must not become table cells."""
    if len(rows) < 2 or not 2 <= len(rows[0]) <= 5:
        return False
    for column in zip(*rows):
        prose = sum((len(item.value) >= 18 and item.value.count(" ") >= 3) or
                    len(re.findall(r"[\u3400-\u9fff]", item.value)) >= 10 for item in column)
        if prose < len(rows) / 2:
            return False
    return True


def _tabulate(blocks, *, positioned=False):
    """Detect repeated aligned columns in both borderless PDFs and scans."""
    rows = _line_rows(blocks)
    start = 0
    while start < len(rows):
        row = rows[start]
        end = start + 1
        if 2 <= len(row) <= 64:
            while end < len(rows) and len(rows[end]) == len(row):
                previous, current = rows[end - 1][0], rows[end][0]
                if current.box[1] - previous.box[3] > 2.5 * max(6, current.style.size):
                    break
                end += 1
        grid = _borderless(rows[start:end]) if end > start + 1 else None
        section = rows[start:end]
        # Lists such as "A1   body    B1   body" are two parallel columns,
        # not a four-column table. Preserve the prefix and its own body.
        paired = (grid and len(row) in (4, 6) and _prose_columns([r[1::2] for r in section])
                  and all(len(item.value) <= 8 for r in section for item in r[::2]))
        if grid and (paired or _prose_columns(section)):
            step = 2 if paired else 1
            for j in range(0, len(row), step):
                for r in section:
                    item = r[j]
                    if paired:
                        other = r[j+1]
                        item = _Text(item.value + "  " + other.value,
                                     (*item.box[:2], *other.box[2:]), other.style,
                                     confidence=_lowest_confidence((item, other)),
                                     small_print_risk=item.small_print_risk or other.small_print_risk)
                    item.prose_column = True
                    yield item
        elif positioned:
            for line in section:
                yield from line
        elif grid:
            yield grid
        else:
            for line in rows[start:end]:
                if len(line) == 1:
                    yield line[0]
                else:
                    # Preserve separate visual lines even for an irregular table.
                    yield _Text("    ".join(item.value for item in line),
                                (line[0].box[0], min(i.box[1] for i in line),
                                 line[-1].box[2], max(i.box[3] for i in line)), line[0].style,
                                confidence=_lowest_confidence(line),
                                small_print_risk=any(item.small_print_risk for item in line))
        start = end


def _lowest_confidence(words):
    return min((w.confidence for w in words if w.confidence is not None), default=None)


def _scan_key(image):
    """Identify the actual visible RGB pixels, including all stamps and edits."""
    import hashlib
    digest = hashlib.sha256()
    rows = max(1, (512 * 1024) // (image.width * 3))
    for y in range(0, image.height, rows):
        checkpoint()
        with image.crop((0, y, image.width, min(y + rows, image.height))) as band:
            digest.update(band.tobytes())
    return image.mode, image.size, digest.digest()


def _scan(image, budget, index, box):
    # Cache raw engine coordinates only. Reapply layout, budgets, native-text
    # checks, selected regions and review state independently on every page.
    key = _scan_key(image) if budget.cache_scans else None
    raw = budget.ocr_cache.get(key)
    cache_miss = raw is None
    if cache_miss:
        raw = _ocr(image)
        checkpoint()
    else:
        budget.ocr_cache.move_to_end(key)
    if len(raw) > 10000:
        raise _Problem(_LIMIT)
    x0, y0, x1, y1 = box
    sx, sy = (x1 - x0) / image.width, (y1 - y0) / image.height
    words = []
    for n, word in enumerate(raw):
        if isinstance(word, str):
            step = image.height / (len(raw) + 1)
            word = _Text(word, (0, n * step, image.width, n * step + min(step, 12 / sy)))
        value = budget.text(word.value).strip()
        a, b, c, d = word.box
        if not value or not (a < c and b < d and all(math.isfinite(v) for v in word.box)):
            continue
        bounds = (max(x0, x0 + a * sx), max(y0, y0 + b * sy), min(x1, x0 + c * sx), min(y1, y0 + d * sy))
        if bounds[0] < bounds[2] and bounds[1] < bounds[3]:
            # At very small input sizes a wrong glyph can still yield a high
            # average line score. Use pixel height before mapping to PDF points.
            small_risk = d-b < 16 and word.confidence is not None and word.confidence < .95
            words.append(_Text(value, bounds, _Style(size=max(4, min(96, (d-b) * sy * .83))),
                               confidence=word.confidence, small_print_risk=small_risk))
    if not words:
        raise _Problem(f"第 {index + 1} 页未识别到文字，请检查页面或 OCR 语言包。")
    if (cache_miss and key is not None and len(raw) <= 1024
            and sum(len(w if isinstance(w, str) else w.value) for w in raw) <= 32768):
        budget.ocr_cache[key] = tuple(raw)
        if len(budget.ocr_cache) > 8:
            budget.ocr_cache.popitem(last=False)
    lines = []
    for row in _line_rows(words):
        joined = []
        for item in row:
            if joined:
                previous = joined[-1]
                left, top, right, bottom = previous.box
                a, b, c, d = item.box
                if a - right < max(4, .75 * (d - b)):
                    spacer = "" if re.search(r"[\u3400-\u9fff]$", previous.value) and re.match(
                        r"[\u3400-\u9fff]", item.value) else " "
                    previous.value += spacer + item.value
                    previous.box = (left, min(top, b), max(right, c), max(bottom, d))
                    previous.confidence = _lowest_confidence((previous, item))
                    previous.small_print_risk |= item.small_print_risk
                    continue
            joined.append(item)
        lines.extend(joined)
    for line in lines:
        # OCR boxes grow vertically on a tilted receipt. Constrain the font
        # by the detected width as well, so values do not run into neighbours.
        units = sum(1 if ord(ch) > 255 else .32 if ch in " .,:;'-/" else .61 for ch in line.value)
        width = line.box[2] - line.box[0]
        line.style = _Style(size=min(line.style.size, max(4, width / max(1, units))))
    return lines


def _word_text(paragraph, text, style, fill=None):
    from backend.pdf_table_styles import ink_color
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor
    run = paragraph.add_run(text)
    run.font.name = style.face
    run._r.rPr.rFonts.set(qn("w:eastAsia"), style.face)
    # Word uses half points. Avoid truncating 6.499999999pt PDF glyphs to 6pt.
    run.font.size = Pt(round(style.size * 2) / 2)
    run.font.bold, run.font.italic = style.bold, style.italic
    run.font.color.rgb = RGBColor.from_string(ink_color(style.color, fill))
    paragraph.paragraph_format.space_after = Pt(0)
    paragraph.paragraph_format.line_spacing = 1.0


def _word_picture(paragraph, block, width, height):
    """Set both extents from the visible PDF box, independent of pixel rounding."""
    from docx.shared import Pt
    fmt = paragraph.paragraph_format
    fmt.space_after = Pt(0)
    # An exact line height clips tall inline pictures above the baseline in Writer.
    fmt.line_spacing = 1.0
    run = paragraph.add_run()
    run.font.size = Pt(1)
    shape = run.add_picture(block.stream, width=round(width*Pt(1)), height=round(height*Pt(1)))
    # Omitted distances can add a 1/8" horizontal offset even to inline pictures.
    for attr in ("distT", "distB", "distL", "distR"):
        shape._inline.set(attr, "0")
    if block.description:
        shape._inline.docPr.set("descr", block.description)


def _position_word_paragraph(paragraph, bounds, page_box):
    """Keep column-major XML order and the original visual baseline of neighbouring columns."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt
    x, y, right, _ = bounds
    left, top, limit, _ = page_box
    # Reserve a small amount of space for the metrics of substituted local fonts.
    width = min(max(20, right-x+16), limit-x)
    frame = OxmlElement("w:framePr")
    for key, value in {"w":round(width*20), "x":round((x-left)*20), "y":round((y-top)*20),
                       "vAnchor":"page", "hAnchor":"page", "wrap":"none", "hRule":"auto"}.items():
        frame.set(qn("w:"+key), str(value))
    paragraph.paragraph_format.left_indent = Pt(0)
    paragraph.paragraph_format.space_before = Pt(0)
    props = paragraph._p.get_or_add_pPr()
    # CT_PPr places framePr after paragraph style and pagination options.
    prior = {qn("w:" + name) for name in ("pStyle", "keepNext", "keepLines", "pageBreakBefore")}
    props.insert(sum(child.tag in prior for child in props), frame)


def _word_table(document, block, width, indent, anchor, editable):
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    table = document.add_table(rows=0, cols=len(block.values[0]), style="Table Grid")
    previous = table._tbl.getprevious()
    if not anchor and previous is not None and previous.tag == qn("w:tbl"):
        # Adjacent in-flow tables with the same style otherwise become a
        # single table on import, even when they have different column grids.
        gap = document.add_paragraph()
        gap.paragraph_format.space_before = gap.paragraph_format.space_after = Pt(0)
        gap.paragraph_format.line_spacing = Pt(4)
        table._tbl.addprevious(gap._p)
    table.autofit = False
    props = table._tbl.tblPr
    # The template's bitmask already encodes these six flags. Retaining both
    # forms breaks some consumers of transitional WordprocessingML.
    look = props.find(qn("w:tblLook"))
    if look is not None and look.get(qn("w:val")) is not None:
        for attr in ("firstRow", "lastRow", "firstColumn", "lastColumn", "noHBand", "noVBand"):
            look.attrib.pop(qn("w:" + attr), None)
    size = props.find(qn("w:tblW"))
    size.set(qn("w:type"), "dxa")
    size.set(qn("w:w"), str(round(20 * width)))
    if anchor:
        pos = OxmlElement("w:tblpPr")
        for key, value in {"horzAnchor":"page", "vertAnchor":"page", "tblpX":round(20 * anchor[0]),
                           "tblpY":round(20 * anchor[1])}.items():
            pos.set(qn("w:" + key), str(value))
        size.addprevious(pos)
    elif indent:
        offset = OxmlElement("w:tblInd")
        offset.set(qn("w:type"), "dxa")
        offset.set(qn("w:w"), str(round(20 * indent)))
        size.addnext(offset)

    # Word 2010 measures indent from the first cell's text edge. Apply padding
    # inside paragraphs instead so the outside rule stays at the source x.
    if not editable and block.ruled:
        margins = OxmlElement("w:tblCellMar")
        for side in ("left", "right"):
            item = OxmlElement("w:" + side)
            item.set(qn("w:type"), "dxa")
            item.set(qn("w:w"), "0")
            margins.append(item)
        props.find(qn("w:tblLayout")).addnext(margins)
    # Round grid boundaries, not each column, so their sum equals tblW.
    edges = [round(20 * width * (x - block.xs[0]) / max(.1, block.xs[-1] - block.xs[0]))
             for x in block.xs]
    for j, col in enumerate(table.columns):
        col.width = Pt((edges[j+1] - edges[j]) / 20)
    for i, values in enumerate(block.values):
        checkpoint()
        row = table.add_row()
        if not editable:
            height = block.ys[i+1] - block.ys[i]
            row.height = Pt(height if anchor else min(100, height))
        for j, (cell, value) in enumerate(zip(row.cells, values)):
            fill = block.fills.get((i, j))
            if fill:
                shading = OxmlElement("w:shd")
                shading.set(qn("w:val"), "clear")
                shading.set(qn("w:fill"), fill)
                cell._tc.get_or_add_tcPr().insert_element_before(shading, "w:noWrap", "w:tcMar", "w:textDirection",
                                                               "w:tcFitText", "w:vAlign", "w:hideMark")
            if value:
                p = cell.paragraphs[0]
                _word_text(p, value, block.styles.get((i, j), _Style()), fill)
                if block.ruled:
                    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
                    if not editable:
                        padding = min(5, (edges[j+1] - edges[j]) / 400)
                        p.paragraph_format.left_indent = p.paragraph_format.right_indent = Pt(padding)
                alignment = block.alignments.get((i, j))
                if alignment:
                    p.alignment = getattr(WD_ALIGN_PARAGRAPH, alignment.upper())
    for i, j, k, c in reversed(block.merges):
        table.rows[i].cells[j].merge(table.rows[k].cells[c])


def _word_anchors(blocks, box, mode, positioned):
    """Float only bounded page layouts. Dense or rotated tables need reflow."""
    left, top, right, bottom = box
    if len(blocks) > 250 or any(not (left <= b.box[0] < right-1 and top <= b.box[1] < bottom-1)
                                for b in blocks):
        return False
    tables = [b for b in blocks if isinstance(b, _Table)]
    if positioned and not tables:
        return True
    if mode != "auto" or any(isinstance(b, _Figure) and b.box == box for b in blocks):
        # A page retained for OCR review must remain separate from its transcript.
        return False
    if not tables:
        return any(isinstance(b, _Figure) or b.prose_column for b in blocks)
    # Combining disjoint grids in normal flow stacks them and may merge
    # adjacent tables. Keep the same row budget across all anchored grids.
    if len(tables) > 6 or sum(len(t.values) for t in tables) > 24:
        return False
    for i, table in enumerate(tables):
        if (not table.ruled or table.source_turns or table.box[3] > bottom - 16
                or any(_overlap(table.box, other.box) for other in tables[:i])):
            return False
        for r, row in enumerate(table.values):
            height = table.ys[r+1] - table.ys[r]
            if height < 16:
                return False
            for c, value in enumerate(row):
                if "\n" in value:
                    size = table.styles.get((r, c), _Style()).size
                    if (1 + value.count("\n")) * size * 1.4 + 3 > height:
                        return False
    return True


@dataclass
class _WordColumn(_Text):
    pitch: float = 0


def _word_columns(blocks):
    """Pack regular column lines into bounded, editable paragraphs, never OCR or tables."""
    def style_key(style):
        return style.face, round(style.size * 2), style.bold, style.italic, style.color

    start = 0
    while start < len(blocks):
        first = blocks[start]
        end = start + 1
        if (isinstance(first, _Text) and first.prose_column and not first.rotation
                and first.confidence is None and not first.uncertain):
            left, top, _, _ = first.box
            while end < min(len(blocks), start + 32):
                item = blocks[end]
                if (not isinstance(item, _Text) or not item.prose_column or item.rotation
                        or style_key(item.style) != style_key(first.style)
                        or item.confidence is not None or item.uncertain
                        or abs(item.box[0] - left) > .5):
                    break
                if end == start + 1:
                    pitch = item.box[1] - top
                if (not first.style.size <= pitch <= first.style.size * 2
                        or abs(item.box[1] - top - (end-start)*pitch) > .25):
                    break
                end += 1
        if end - start >= 4:
            lines = blocks[start:end]
            bounds = left, top, max(line.box[2] for line in lines), lines[-1].box[3]
            yield _WordColumn("\n".join(line.value for line in lines), bounds, first.style,
                              prose_column=True, pitch=pitch)
        else:
            yield from blocks[start:end]
        start = end


def _word_blocks(document, blocks, box, first, mode="auto", *, positioned=False):
    from docx.enum.section import WD_ORIENT
    from docx.shared import Pt

    left, top, right, bottom = box
    section = document.sections[0] if first else document.add_section()
    if not first and section.top_margin == section.bottom_margin == 0:
        # add_section inserts a new blank paragraph. A full-height picture
        # leaves no line for it, so put that section break on the picture.
        split = section._sectPr.getprevious()
        previous = split.getprevious()
        if previous is not None and previous.xpath("./w:r/w:drawing/wp:inline"):
            previous.get_or_add_pPr().append(split.pPr.sectPr)
            split.getparent().remove(split)
    full_page = len(blocks) == 1 and isinstance(blocks[0], _Figure) and blocks[0].box == box
    if full_page:
        scale = min(1, 1584 / max(right-left, bottom-top))
        width, height = max(1, (right-left)*scale), max(1, (bottom-top)*scale)
    else:
        width, height = [max(144, min(1584, x)) for x in (right-left, bottom-top)]
    section.orientation = WD_ORIENT.LANDSCAPE if width > height else WD_ORIENT.PORTRAIT
    section.page_width, section.page_height = Pt(width), Pt(height)
    section.header_distance = section.footer_distance = Pt(0)
    if full_page:
        section.left_margin = section.right_margin = Pt(0)
        section.top_margin = section.bottom_margin = Pt(0)
        paragraph = document.add_paragraph()
        paragraph.paragraph_format.space_before = Pt(0)
        _word_picture(paragraph, blocks[0], section.page_width.pt, section.page_height.pt)
        return
    if not blocks:
        document.add_paragraph()
        return
    edge = min(18, max(0, min(b.box[0] for b in blocks) - left),
               max(0, right - max(b.box[2] for b in blocks)))
    section.left_margin = section.right_margin = Pt(edge)
    section.top_margin = section.bottom_margin = Pt(8)
    limit = width - 2 * edge
    previous = top + 8
    candidate = blocks
    if mode == "auto" and not positioned and 80 <= len(blocks) <= 1000:
        candidate = list(_word_columns(blocks))
    frames = width == right-left and height == bottom-top and _word_anchors(candidate, box, mode, positioned)
    if frames:
        blocks = candidate
    if frames and positioned:
        blocks = sorted(blocks, key=lambda b: not isinstance(b, _Figure))
    linearized = any(b.box[1] < a.box[1] for a, b in zip(blocks, blocks[1:]))
    for block in blocks:
        x, y, x1, y1 = block.box
        if isinstance(block, (_Text, _Figure)):
            paragraph = document.add_paragraph()
            fmt = paragraph.paragraph_format
            indent = 0 if mode == "editable" else max(0, min(limit - 36, x - left - edge))
            fmt.left_indent = Pt(indent)
            gap_limit = 6 if linearized else 36
            fmt.space_before = Pt(0 if mode == "editable" else min(gap_limit, max(0, y - previous - 3)))
            if isinstance(block, _Text):
                _word_text(paragraph, block.value, block.style)
                if isinstance(block, _WordColumn):
                    fmt.line_spacing = Pt(block.pitch)
            else:
                scale = 1 if frames else min(1, (limit - indent) / max(.1, x1-x), (height-42) / max(.1, y1-y))
                _word_picture(paragraph, block, max(1, (x1-x)*scale), max(1, (y1-y)*scale))
            if frames:
                _position_word_paragraph(paragraph, block.box, box)
        else:
            fit = mode == "auto" and block.ruled and not block.source_turns
            table_width = min(limit, x1-x) if fit else limit
            indent = max(0, min(limit-table_width, x-left-edge))
            _word_table(document, block, table_width, indent,
                        (x-left, y-top) if frames else None, mode == "editable")
        previous = y1


_NUMBER = re.compile(r"(?P<sign>[-+]?)(?P<currency>[￥¥$€]?)(?P<int>(?:0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+))"
                     r"(?P<frac>\.\d+)?(?P<pct>%)?", flags=re.ASCII)
_IDENTIFIER = re.compile(r"编号|编码|证号|证件|号码|票号|流水|校验码|电话|手机|卡号|账号|邮编|单号|代码|\b(?:id|code|zip|phone|postal|account|serial|sku)\b", re.I)
_MONEY = re.compile(r"金额|余额|价款|单价|总价|费用|成本|收入|支出|净额|销售额|利润|税额|合计|"
                    r"\b(?:amount|balance|price|cost|expense|profit|revenue|income|total)\b", re.I)
_UNIT = re.compile(r"人民币|美元|欧元|港币|英镑|日元|RMB|CNY|USD|EUR|HKD|GBP|JPY|[￥¥$€£]", re.I)
_CURRENCY = {"人民币": "CNY", "RMB": "CNY", "￥": "CNY", "¥": "CNY", "美元": "USD",
             "欧元": "EUR", "€": "EUR", "港币": "HKD", "英镑": "GBP", "£": "GBP", "日元": "JPY"}


def _money_units(blocks, grid, headings, depth):
    """Keep incompatible currencies out of a shared numeric column, even across pages."""
    declared = set()
    for item in blocks:
        if isinstance(item, _Text):
            for match in re.finditer(r"(?:币种|currency)\s*[:：]?\s*(\S+)", item.value, re.I):
                token = match[1].upper()
                declared.add(_CURRENCY.get(token, token))
    for j, label in enumerate(headings):
        if re.fullmatch(r"币种|结算币种|货币|currency(?: code)?", label, re.I):
            for row in grid[depth:]:
                token = row[j].strip().upper()
                declared.add(_CURRENCY.get(token, token))
    for j, label in enumerate(headings):
        if _MONEY.search(label) and not _IDENTIFIER.search(label):
            units = declared.copy()
            for value in [label, *(row[j] for row in grid[depth:])]:
                for code in _UNIT.findall(value.upper()):
                    units.add(_CURRENCY.get(code, code))
            yield j, frozenset(units)


def _excel_scalar(value, *, accounting=False):
    """Interpret only unambiguous numeric/date strings, with Excel's precision limit."""
    if len(value) > 40:
        return None
    if re.fullmatch(r"[12]\d{3}([-/.])\d{1,2}\1\d{1,2}", value):
        try:
            date = datetime.strptime(value, "%Y" + value[4] + "%m" + value[4] + "%d")
            if date.year >= 1900:
                return date, "yyyy-mm-dd", "date"
        except ValueError:
            pass
        return None
    # Interpret parentheses only where the heading explicitly indicates
    # money. Elsewhere they may denote a phone prefix or an item number.
    value = value.replace("−", "-")
    currency = ""
    if accounting and (unit := _UNIT.match(value)):
        currency = unit[0]
        value = value[unit.end():].lstrip()
    bracketed = accounting and (value[:1], value[-1:]) in (("(", ")"), ("（", "）"))
    trailing = accounting and value.endswith("-")
    if bracketed:
        value = value[1:-1].strip()
    elif trailing:
        value = value[:-1].rstrip()
    if bracketed or trailing:
        if value.startswith(("-", "+")) or value.endswith("%"):
            return None
        value = "-" + value
    if accounting and not currency and value.startswith(("-", "+")):
        if unit := _UNIT.match(value[1:].lstrip()):
            currency = unit[0]
            value = value[0] + value[1:].lstrip()[unit.end():].lstrip()
    match = _NUMBER.fullmatch(value)
    if (not match or (currency and match["currency"]) or
            ((currency or match["currency"] or accounting) and match["pct"])):
        return None
    integer = match["int"].replace(",", "")
    fraction = match["frac"] or ""
    if len(integer) + len(fraction.lstrip(".")) > 15:
        return None
    number = Decimal(match["sign"] + integer + fraction)
    currency = currency or match["currency"]
    fmt = ('"' + currency + (' "' if len(currency) > 1 else '"') if currency else "")
    fmt += "#,##0" if "," in match["int"] else "0"
    if fraction:
        fmt += "." + "0" * (len(fraction) - 1)
    if match["pct"]:
        return float(number / 100), fmt + "%", "percent"
    if bracketed:
        fmt += ";(" + fmt + ")"
    elif trailing:
        fmt += ";" + fmt + "-"
    return float(number), fmt, "number"


def _headers(table):
    """Resolve the final heading of each column under grouped header cells."""
    depth = 1
    while depth < min(5, len(table.values)-1):
        if not any(i == depth-1 and j < c for i, j, k, c in table.merges):
            break
        candidate = table.values[depth]
        if any(_excel_scalar(s.strip()) or re.match(r"^0\d+", s) for s in candidate):
            break
        depth += 1
    labels = [next((s.strip() for s in reversed(column) if s.strip()), "")
              for column in zip(*table.values[:depth])]
    return depth, labels


def _numeric_columns(grid, headings, depth):
    for col, heading in enumerate(headings):
        if _IDENTIFIER.search(heading):
            continue
        samples = [row[col].strip() for row in grid[depth:] if row[col].strip()]
        if not samples or any(re.match(r"^0\d+", value) for value in samples):
            continue
        money = bool(_MONEY.search(heading))
        types = {parsed[2] for value in samples if (parsed := _excel_scalar(value, accounting=money))}
        if len(types) == 1:
            yield col


def _continuation_key(blocks):
    # Only coalesce pages with one table and matching surrounding captions.
    # Page counters may change. Other content must not be silently discarded.
    tables = [b for b in blocks if isinstance(b, _Table)]
    if len(tables) != 1 or any(isinstance(b, _Figure) for b in blocks):
        return None
    table = tables[0]
    depth, labels = _headers(table)
    if not any(labels) or any(i < depth <= k for i, _, k, _ in table.merges):
        return None
    header = tuple(tuple(" ".join(v.split()).casefold() for v in row) for row in table.values[:depth])
    spans = tuple(m for m in table.merges if m[0] < depth)
    # Avoid joining tables with the same names but different column geometry.
    edges = tuple(round((x-table.xs[0])/(table.xs[-1]-table.xs[0]), 2) for x in table.xs)
    captions = []
    for b in blocks:
        if isinstance(b, _Text):
            name = re.sub(r"(?:第\s*\d+(?:\s*/\s*\d+)?\s*页|\bPage\s+\d+(?:\s*of\s*\d+)?)",
                          "#", b.value, flags=re.I)
            captions.append((b.box[1] < table.box[1], " ".join(name.split())))
    return header, spans, edges, tuple(captions)


def _excel_blocks(book, index, blocks, options, previous=None):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from backend.pdf_table_styles import ink_color
    from backend.pdf_table_layout import adjacent

    @lru_cache(maxsize=256)
    def font(style, background):
        return Font(name=style.face, bold=style.bold, italic=style.italic,
                    size=round(min(72, style.size), 1), color=ink_color(style.color, background))

    @lru_cache(maxsize=128)
    def fill(color):
        return PatternFill("solid", fgColor=color)

    offsets = adjacent(blocks)
    nested = any(isinstance(b, _Table) and b.nested for b in blocks)
    key = _continuation_key(blocks) if options.get("mergeTables") and not nested else None
    if key:
        table = next(b for b in blocks if isinstance(b, _Table))
        if options.get("inferTypes"):
            depth, labels = _headers(table)
            key += (tuple(_money_units(blocks, table.values, labels, depth)),)
    append = bool(key and previous and previous[0] == key)
    separate = previous and not append and any(isinstance(b, _Table) for b in blocks)
    if append:
        # Repeated captions and headings are omitted on continuation pages.
        # Keep the whole page if this would hide an OCR review marker.
        if (any(i < len(key[0]) for i, _ in table.uncertain)
                or any(b.uncertain for b in blocks[:blocks.index(table)])):
            append = False
            warn(f"第 {index+1} 页标题或表头含低置信度文字，已单独建表，请对照原件。")
    sheet = previous[1] if append else book.create_sheet(f"第{index + 1}页")
    page_blocks = blocks
    widths, grid_widths = {}, {}
    header = Font(bold=True, color="FFFFFF")
    shade = PatternFill("solid", fgColor="254762")
    align = Alignment(wrap_text=True, vertical="top")
    # A caption is a single cell in its own row. Let it extend over empty
    # neighbours instead of wrapping a large title into a narrow ID column.
    caption = Alignment(horizontal="left", vertical="center", wrap_text=False)
    caption_width = max((b.box[2] - b.box[0] for b in blocks if isinstance(b, _Table)
                         and b.ruled and not b.source_turns), default=0)
    cell_align = {side: Alignment(horizontal=side, wrap_text=True, vertical="center")
                  for side in (None, "left", "center", "right")}
    compact = _conversion_mode(options) == "editable"
    r = previous[2] if append else 1
    next_row = None
    if append:
        # Keep data rows contiguous. Preserve all source footers below the
        # table, together with the appropriate page numbers.
        count = len(table.values) - len(key[0])
        if r <= sheet.max_row:
            sheet.move_range(f"A{r}:A{sheet.max_row}", rows=count)
        blocks = blocks[blocks.index(table):]
        warn(f"第 {index+1} 页已按相同的表头及列宽合并到工作表「{sheet.title}」。")
    counted = pending = 0
    flagged = []
    for block in blocks:
        offset, gap = offsets.get(id(block), (0, 0))
        if offsets:
            r = 1
            if gap:
                grid_widths[offset] = min(75, max(2, round(gap * 96 / 72 / 7, 2)))
        if isinstance(block, _Figure):
            from openpyxl.drawing.image import Image
            img = Image(block.stream)
            scale = min(1, 720 / img.width, 480 / img.height)
            img.width, img.height = int(img.width * scale), int(img.height * scale)
            sheet.add_image(img, f"A{r}")
            if block.description:
                from openpyxl.comments import Comment
                sheet.cell(r, 1).comment = Comment(block.description, "PDF")
            r += math.ceil(img.height / 20) + 1
            continue
        grid = [[block.value]] if isinstance(block, _Text) else block.values
        depth, headings = _headers(block) if isinstance(block, _Table) else (0, [])
        ruled = isinstance(block, _Table) and block.ruled
        border = None
        if ruled and block.rule_color:
            side = Side(style="thin", color=block.rule_color)
            border = Border(left=side, right=side, top=side, bottom=side)
        if ruled:
            # Undo the normalized axes of a sideways table. Excel column
            # widths approximate 7 pixels per default-font digit at 96 dpi.
            a, b, c, d = block.box
            factor = (d-b)/(c-a) if block.source_turns % 2 else 1
            for col, (left, right) in enumerate(zip(block.xs, block.xs[1:]), 1):
                width = (right-left) * factor * 96 / 72 / 7
                grid_widths[col+offset] = max(grid_widths.get(col+offset, 4), min(150, round(width, 2)))
        skipped = depth if append else 0
        first = r - skipped
        infer = options.get("inferTypes") and bool(headings)
        # Child headings and units do not describe the enclosing column.
        samples = grid
        if infer and block.nested:
            samples = [row.copy() for row in grid]
            for i, j in block.nested:
                samples[i][j] = ""
        numeric = set(_numeric_columns(samples, headings, depth)) if infer else set()
        money = dict(_money_units(page_blocks, samples, headings, depth)) if infer else {}
        for j, units in money.items():
            if len(units) > 1 or any(code not in {"CNY", "USD", "EUR", "HKD", "GBP", "JPY", "$"} for code in units):
                numeric.discard(j)
                warn(f"第 {index+1} 页{get_column_letter(j+1+offset)}列币种不明或混用，已保留金额原文，未合计。")
        unresolved = []
        for i, row in enumerate(grid):
            if i < skipped:
                continue
            if ruled:
                checkpoint()
                sheet.row_dimensions[r].height = min(409, max(8, (block.ys[i+1] - block.ys[i])/factor))
            for col, val in enumerate(row, 1):
                if len(val) > 32767:
                    raise _Problem("单元格内容超过 Excel 长度上限，请改为转换成 Word。")
                pos = i, col-1
                uncertain = block.uncertain if isinstance(block, _Text) else pos in block.uncertain
                flagged_cell = uncertain
                infer_cell = infer and i >= depth and pos not in block.nested
                parsed = (_excel_scalar(val.strip(), accounting=col-1 in money)
                          if infer_cell and not uncertain and col-1 in numeric else None)
                if parsed and (col-1 not in money or parsed[2] == "number"):
                    cell = sheet.cell(r, col+offset, parsed[0])
                    cell.number_format = parsed[1]
                    if col-1 in money:
                        from openpyxl.comments import Comment
                        counted += 1
                        cell.comment = Comment("原文 " + val, "PDF")
                else:
                    cell = sheet.cell(r, col+offset, val)
                    cell.data_type = "s"  # Never turn PDF text into a formula or a link.
                    if infer_cell and val.strip() and (col-1 in money or col-1 in numeric):
                        pending += int(col-1 in money)
                        unresolved.append(cell.coordinate)
                        flagged_cell = True
                cell.alignment = cell_align[block.alignments.get(pos)] if ruled else align
                if border:
                    cell.border = border
                if (isinstance(block, _Text) and not uncertain and "\n" not in val
                        and 0 < block.box[2] - block.box[0] <= caption_width * .9):
                    cell.alignment = caption
                    if not compact and block.style.size > 11:
                        sheet.row_dimensions[r].height = min(115, round(block.style.size*1.6, 1))
                # Review highlighting takes priority over source colors.
                background = "FFE1B3" if flagged_cell else block.fills.get(pos) if ruled else None
                if background:
                    cell.fill = fill(background)
                if i < depth and not ruled and not flagged_cell:
                    cell.font, cell.fill = header, shade
                elif ruled or not compact:
                    style = block.style if isinstance(block, _Text) else block.styles.get(pos)
                    if style:
                        cell.font = font(style, None if flagged_cell else background)
                widths[col+offset] = max(widths.get(col+offset, 12), min(75, len(val) * 1.8 + 3))
            r += 1
        if unresolved:
            flagged.extend(unresolved)
        if len(grid) > 1:
            for i, j, k, c in block.merges:
                if i < skipped:
                    continue
                sheet.merge_cells(start_row=first+i, start_column=1+j+offset, end_row=first+k, end_column=1+c+offset)
            next_row = r
            if append:
                r = max(r, sheet.max_row + 1)
            elif not compact:
                r += 1
    for col, width in (widths | grid_widths).items():
        letter = get_column_letter(col)
        previous_width = sheet.column_dimensions.get(letter)
        sheet.column_dimensions[letter].width = max(width, previous_width.width if previous_width else 0)
    if counted or pending:
        review("amount", index+1, pending)
        warn(f"第 {index+1} 页可计入合计的金额 {counted} 笔，待核对 {pending} 笔。数值格批注保留原文。")
    if flagged:
        locations = "、".join(flagged[:6])
        warn(f"第 {index+1} 页工作表「{sheet.title}」{locations} 等 {len(flagged)} 格无法安全转为数值，已保留文本并标色，请核对。")
    if separate:
        warn(f"第 {index+1} 页表头、列宽、币种或前后内容不一致，已单独建表。")
    return (key, sheet, next_row) if key else None


def _visible_page(page):
    """Clip even when MediaBox == CropBox. PDF streams can extend past both."""
    mx, my, mr, mt = page.page_obj.mediabox
    x, y, r, t = page.page_obj.cropbox
    x, y, r, t = max(mx, x), max(my, y), min(mr, r), min(mt, t)
    if not (1 <= r-x <= 50000 and 1 <= t-y <= 50000 and page.rotation in (0, 90, 180, 270)):
        raise _Problem("PDF 页面尺寸异常，无法转换。")
    # CropBox is unrotated PDF space, whereas pdfplumber's objects have
    # already been rotated and translated relative to the MediaBox.
    dx, dy = {0: (x-mx, mt-t), 90: (y-my, x-mx), 180: (mr-r, y-my), 270: (mt-t, mr-r)}[page.rotation]
    left, top = page.bbox[0] + dx, page.bbox[1] + dy
    w, h = (t-y, r-x) if page.rotation in (90, 270) else (r-x, t-y)
    rect = (left, top, left+w, top+h)

    def include(obj):
        # The glyph centre belongs to exactly one half-open tile. Filtering
        # after cropping would duplicate characters crossing the cut line.
        if obj["object_type"] != "char":
            return True
        return (left <= (obj["x0"] + obj["x1"]) / 2 < left + w
                and top <= (obj["top"] + obj["bottom"]) / 2 < top + h)

    return page.filter(include).crop(rect, strict=False)


def _bounds(obj):
    return obj["x0"], obj["top"], obj["x1"], obj["bottom"]


def _area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def _overlap(first, second):
    width = max(0, min(first[2], second[2]) - max(first[0], second[0]))
    height = max(0, min(first[3], second[3]) - max(first[1], second[1]))
    return width * height


def _image_block(image, page, box, budget):
    left, top, right, bottom = page
    x, y, r, b = box
    sx, sy = image.width / (right-left), image.height / (bottom-top)
    crop = (max(0, math.floor((x-left)*sx)), max(0, math.floor((y-top)*sy)),
            min(image.width, math.ceil((r-left)*sx)), min(image.height, math.ceil((b-top)*sy)))
    if crop[2] <= crop[0] or crop[3] <= crop[1]:
        return None
    stream = _Output()
    if page == box:
        image.save(stream, "JPEG", quality=92)
    else:
        budget.image(crop[2]-crop[0], crop[3]-crop[1])
        with image.crop(crop) as part:
            part.save(stream, "JPEG", quality=92)
    return _Figure(stream, box)


@dataclass
class _Content:
    box: tuple
    native: list
    images: list
    vectors: list
    shapes: list
    message: str = ""
    invisible: str = ""
    conflict: bool = False
    region: tuple = ()
    rendered: bool = False
    panels: list = field(default_factory=list)
    positioned: bool = False
    region_only: bool = False


class _RenderedPage(Exception):
    """Use only PDFium's visible pixels for content with ambiguous visibility."""


def _visible_layout(page):
    """Separate Tr=3/7 glyphs before table extraction or text grouping.

    PDFMiner must advance its text matrix even for invisible strings. Keep
    those glyphs only for cross-checking, never as an editable alternative
    to what was printed. Scope this device to the local toolbox document.
    """
    from pdfplumber.page import PDFPageAggregatorWithMarkedContent, PDFPageInterpreter
    from pdfminer.pdftypes import list_value, stream_value
    from pdfminer.utils import apply_matrix_pt

    hidden = []

    class VisibleInterpreter(PDFPageInterpreter):
        # pdfminer normally ignores W/W* as well as the implicit clip of a
        # Form XObject. Keep rectangular clips in device coordinates through
        # q/Q, transformed placements, and nested forms. Never approximate a
        # complex clip or an optional-content expression by its bounding box.
        clip = None

        def init_state(self, ctm):
            super().init_state(ctm)
            self.clips = []

        def dup(self):
            child = super().dup()
            child.clip = self.clip
            return child

        def do_q(self):
            self.clips.append(self.clip)
            super().do_q()

        def do_Q(self):
            if self.clips:
                self.clip = self.clips.pop()
            super().do_Q()

        def intersect(self, points):
            points = [apply_matrix_pt(self.ctm, p) for p in points]
            xs, ys = zip(*points)
            if (len(set(xs)) != 2 or len(set(ys)) != 2 or len(set(points)) != 4 or
                    any(x != r and y != t for (x, y), (r, t) in zip(points, points[1:]))):
                raise _RenderedPage
            a, b, c, d = min(xs), min(ys), max(xs), max(ys)
            if self.clip:
                l, y, r, t = self.clip
                a, b, c, d = max(l, a), max(y, b), min(r, c), min(t, d)
            self.clip = (a, b, c, d)

        def do_W(self):
            if "".join(s[0] for s in self.curpath) not in ("mlll", "mlllh"):
                raise _RenderedPage
            self.intersect([s[1:] for s in self.curpath[:4]])

        do_W_a = do_W

        def render_contents(self, resources, streams, ctm=(1, 0, 0, 1, 0, 0)):
            if len(streams) == 1 and hasattr(streams[0], "get") and streams[0].get("BBox"):
                a, b, c, d = list_value(streams[0].get("BBox"))
                self.ctm = ctm
                self.intersect([(a, b), (c, b), (c, d), (a, d)])
            super().render_contents(resources, streams, ctm)

        def do_BDC(self, tag, props):
            if getattr(tag, "name", None) == "OC":
                raise _RenderedPage
            super().do_BDC(tag, props)

        def do_Do(self, name):
            obj = self.xobjmap.get(getattr(name, "name", None))
            if obj and stream_value(obj).get("OC") is not None:
                raise _RenderedPage
            super().do_Do(name)

        def do_TJ(self, seq):
            if self.textstate.render >= 4:
                raise _RenderedPage
            objects = self.device.cur_item._objs
            start = len(objects)
            super().do_TJ(seq)
            if self.clip:
                a, b, c, d = self.clip
                count = len(objects)
                objects[start:] = [g for g in objects[start:] if
                                   a <= (g.x0+g.x1)/2 < c and b <= (g.y0+g.y1)/2 < d]
                if len(objects) < count:
                    self.device.clipped = True

    class VisibleText(PDFPageAggregatorWithMarkedContent):
        def render_string(self, textstate, *args, **kwargs):
            if textstate.render not in (3, 7):
                return super().render_string(textstate, *args, **kwargs)
            objects = self.cur_item._objs
            start = len(objects)
            super().render_string(textstate, *args, **kwargs)
            if len(hidden) + len(objects) - start > 80000:
                raise _Problem(_LIMIT)
            hidden.extend(objects[start:])
            del objects[start:]

    device = VisibleText(page.pdf.rsrcmgr, pageno=page.page_number, laparams=page.pdf.laparams)
    VisibleInterpreter(page.pdf.rsrcmgr, device).process_page(page.page_obj)
    if getattr(device, "clipped", False):
        warn(f"第 {page.page_number} 页已排除裁剪路径外的文字。")
    page._layout = device.get_result()
    shown = _visible_page(page)
    invisible = "".join(c["text"] for obj in hidden if (c := page.process_object(obj))
                        and _overlap(_bounds(c), shown.bbox) > 0)
    return shown, invisible


def _ocr_region(content, options, index):
    selection = options.get("ocrRegions", {}).get(str(index+1))
    if selection and options.get("ocr") is True:
        x, y, r, b = content.box
        a, t, u, v = selection
        if not (0 <= a < u <= 1 and 0 <= t < v <= 1):
            raise _Problem("请在页面内选择有效的 OCR 区域。")
        content.region = (x+a*(r-x), y+t*(b-y), x+u*(r-x), y+v*(b-y))
        content.region_only = index+1 in options.get("ocrOnlyPages", ())
    return content


def _read_page(src, index, budget, *, layout=False, options=None):
    page = src.pages[index]
    try:
        if layout:
            return _Content(_visible_page(page).bbox, [], [], [], [])
        try:
            visible, invisible = _visible_layout(page)
        except _RenderedPage:
            box = _visible_page(page).bbox
            review("layer", index+1)
            action = "仅识别可见画面，请复核文字" if (options or {}).get("ocr") else "仅保留可见画面，可开启本机 OCR"
            warn(f"第 {index+1} 页含可选图层或复杂裁剪，{action}。")
            return _ocr_region(_Content(box, [], [box], [], [], rendered=True), options or {}, index)
        blocks = _blocks(visible, budget)
        images = [_bounds(i) for i in visible.images if min(i["width"], i["height"]) >= 8]
        # Widget appearance is drawn by PDFium's form environment rather
        # than by the page's text and image streams.
        for annot in visible.annots:
            if getattr(annot["data"].get("Subtype"), "name", None) == "Widget":
                field_box = _bounds(annot)
                if _area(field_box) and not any(_overlap(field_box, b) >= .98 * _area(field_box)
                                                for b in images):
                    images.append(field_box)
                    warn(f"第 {index+1} 页表单区域按可见外观保留，请核对填写值。")
        tables = [b.box for b in blocks if isinstance(b, _Table)]
        vectors = []
        objects = visible.rects + visible.curves + visible.lines
        # Keep drawings as one graphic, preserving spatial relationships.
        # Exclude the borders of tables that will be re-created natively.
        for obj in objects:
            x, y, r, b = _bounds(obj)
            if any(l-1 <= x and t-1 <= y and r <= u+1 and b <= v+1 for l,t,u,v in tables):
                continue
            vectors.append((x, y, r, b))
        shapes = []
        if 0 < len(objects) == len(visible.rects) <= 300 and not images and not tables:
            for rect in visible.rects:
                color = rect.get("non_stroking_color")
                if not rect.get("fill") or rect.get("stroke") or not isinstance(color, (tuple, list)) or len(color) != 3:
                    shapes = []
                    break
                shapes.append((_bounds(rect), _style(rect | {"size": 12}).color))
        if vectors:
            l, t, u, v = visible.bbox
            vectors = [(max(l, min(a[0] for a in vectors)-1), max(t, min(a[1] for a in vectors)-1),
                        min(u, max(a[2] for a in vectors)+1), min(v, max(a[3] for a in vectors)+1))]
        content = _Content(visible.bbox, blocks, images, vectors, shapes, invisible=invisible)
        options = options or {}
        if invisible and not options.get("ocr"):
            warn(f"第 {index+1} 页有不可见文字层，已排除。可启用本机 OCR 识别可见内容。")
        return _ocr_region(content, options, index)
    finally:
        page.close()


def _scan_needed(content, options):
    if options.get("ocr") is not True:
        return False
    if not content.native or content.region or content.invisible:
        return True
    # Mixed scans often have a native page number, watermark or heading.
    area = _area(content.box)
    return any((_area(box) >= .04 * area or _small_panel(box, area))
               and min(box[2]-box[0], box[3]-box[1]) >= 24 for box in content.images)


def _small_panel(box, area):
    w, h = box[2]-box[0], box[3]-box[1]
    return w >= 90 and h >= 24 and w > 1.35*h and .01*area <= w*h < .04*area


def _pixel_box(image, page, region):
    a, b, c, d = region
    x, y, r, v = page
    sx, sy = image.width/(r-x), image.height/(v-y)
    return (max(0, math.floor((a-x)*sx)), max(0, math.floor((b-y)*sy)),
            min(image.width, math.ceil((c-x)*sx)), min(image.height, math.ceil((d-y)*sy)))


def _panel_order(content):
    """Group distinct placed scans by row, tolerating offset and mild rotation."""
    candidates = [box for box in content.images if box[2]-box[0] >= 72 and box[3]-box[1] >= 36
                  and _area(box) >= .01 * _area(content.box)]
    if not 2 <= len(candidates) <= 24:
        return []
    if any(_overlap(box, other) > 0 for i, box in enumerate(candidates) for other in candidates[:i]):
        return []
    ordered = []
    while candidates:
        first = min(candidates, key=lambda b: b[1])
        centre = (first[1]+first[3])/2
        row = [b for b in candidates if b[1] <= centre < b[3]]
        ordered.extend(sorted(row))
        candidates = [b for b in candidates if b not in row]
    return ordered


def _panel_words(content, words):
    """Keep all field association local to a single physical scan."""
    groups = [[] for _ in content.panels]
    rest = []
    for word in words:
        x, y, r, b = word.box
        for k, (l, t, u, v) in enumerate(content.panels):
            if l <= (x+r)/2 < u and t <= (y+b)/2 < v:
                groups[k].append(word)
                break
        else:
            rest.append(word)
    return groups, rest


def _receipt_grid(content, groups, index):
    """Pivot repeated label/value pairs only if every receipt shares the same schema."""
    labels, records, uncertain = [], [], set()
    for i, group in enumerate(groups, 1):
        keys, values, title = [], [], []
        for line in _line_rows(group):
            if len(line) == 2 and re.search(r"\d", line[1].value):
                keys.append(line[0].value.rstrip(" :："))
                values.append(line[1].value)
                if line[1].uncertain or line[0].uncertain:
                    uncertain.add((i, len(values)))
            else:
                title.extend(w.value for w in line)
                if any(w.uncertain for w in line):
                    uncertain.add((i, 0))
        if (len(keys) < 2 or len(set(keys)) != len(keys) or (labels and labels != keys)
                or not any(_MONEY.search(k) for k in keys) or not any(_IDENTIFIER.search(k) for k in keys)):
            warn(f"第 {index+1} 页各票字段不一致，已按原区域分列，请逐票核对。")
            return [b for g in groups for b in _tabulate(g)]
        labels = keys
        records.append([" ".join(title), *values])
    headers = ["凭证说明", *labels]
    a, b, c, d = content.box
    xs = [a + (c-a)*i/len(headers) for i in range(len(headers)+1)]
    ys = [b + (d-b)*i/(len(records)+1) for i in range(len(records)+2)]
    warn(f"第 {index+1} 页已按从上到下、从左到右关联 {len(records)} 份凭证，请逐票核对。")
    return [_Table([headers, *records], xs, ys, uncertain=uncertain)]


def _scan_candidates(image, content, index, budget):
    area = _area(content.box)
    region = content.region
    content.panels = _panel_order(content)
    if content.panels and not region and len(content.panels) == len(content.images):
        budget.cache_scans = True
        words = []
        missing = 0
        for i, panel in enumerate(content.panels, 1):
            checkpoint()
            bounds = _pixel_box(image, content.box, panel)
            budget.image(bounds[2]-bounds[0], bounds[3]-bounds[1])
            with image.crop(bounds) as crop:
                try:
                    words.extend(_scan(crop, budget, index, panel))
                except _Problem as exc:
                    if "未识别到文字" not in str(exc):
                        raise
                    missing += 1
                    warn(f"第 {index+1} 页第 {i} 个区域未识别到文字，已保留原图。")
        if not words:
            raise _Problem("未识别到文字")
        if missing:
            review("unread", index+1, missing)
        return words
    if not region and len(content.images) == 1 and _small_panel(content.images[0], area):
        # Dense text in a small inserted receipt is lost if the entire
        # page is downsampled by the detector. Send the crop at full scale.
        region = content.images[0]
    if not region:
        return _scan(image, budget, index, content.box)
    bounds = _pixel_box(image, content.box, region)
    budget.image(bounds[2]-bounds[0], bounds[3]-bounds[1])
    with image.crop(bounds) as crop:
        try:
            words = _scan(crop, budget, index, region)
        except _Problem as exc:
            if "未识别到文字" not in str(exc):
                raise
            words = []
    if content.region_only:
        if not words:
            raise _Problem("选框未识别到文字")
        return words
    if content.region:
        if not words:
            warn(f"第 {index+1} 页选框未识别到文字，已改用整页识别。")
        else:
            warn(f"第 {index+1} 页已在选框内补识别 {len(words)} 行，请核对。")
        checkpoint()
        try:
            all_words = _scan(image, budget, index, content.box)
        except _Problem as exc:
            if not words or "未识别到文字" not in str(exc):
                raise
        else:
            local_words = list(words)
            words.extend(w for w in all_words if not any(
                _overlap(w.box, other.box) > .5 * min(_area(w.box), _area(other.box))
                for other in local_words))
    if not words:
        raise _Problem(f"第 {index+1} 页未识别到文字，请检查页面或 OCR 语言包。")
    return words


def _scan_once(image, content, index, budget):
    checkpoint()
    if all(low == 255 for low, _ in image.getextrema()):
        if content.invisible:
            review("unread", index+1)
            warn(f"第 {index+1} 页的不可见文字已排除，未找到可识别图像。")
        return []
    try:
        budget.scans += 1
        if budget.scans > 30:
            raise _Problem("一次最多识别 30 个扫描页，请分批处理。")
        candidates = _scan_candidates(image, content, index, budget)
    except InterruptedError:
        raise
    except _Problem as exc:
        if str(exc) in (_LIMIT, _BAD_IMAGE):
            raise
        content.message = "超过 OCR 页数上限" if budget.scans > 30 else "OCR 未识别出正文"
        if content.region_only and "未识别到文字" in str(exc):
            content.message = "OCR 选框未识别到文字"
        if "引擎" in str(exc) or "语言包" in str(exc) and "找到" in str(exc):
            content.message = "本机 OCR 引擎或语言包不可用"
    except Exception:
        content.message = "OCR 未能完成"
    if content.message:
        review("unread", index+1)
        content.message = f"第 {index+1} 页{content.message}，已保留原图。"
        warn(content.message)
        return []
    # Never put the old layer back, even when OCR did not recognise a
    # particular field. The page number is sufficient to locate a warning.
    if content.invisible:
        def clean(s):
            return re.sub(r"\s+", "", s).casefold()
        visible = clean("".join(w.value for w in candidates))
        content.conflict = clean(content.invisible) not in visible
        if content.conflict:
            warn(f"第 {index+1} 页不可见文字层与可见 OCR 冲突，已排除旧层，请对照原图复核编号与金额。")
        else:
            warn(f"第 {index+1} 页已按可见 OCR 内容去除重复的隐藏文字。")
    result = []
    for word in candidates:
        match = next((item for item in content.native
                      if _overlap(word.box, item.box) >= .55 * _area(word.box)), None)
        if match is None:
            result.append(word)
        elif isinstance(match, _Text) and "".join(word.value.split()) != "".join(match.value.split()):
            warn(f"第 {index+1} 页图像文字与可见文本重叠且内容不同，已保留可见文本，请核对。")
    uncertain = [word for word in result if word.uncertain]
    if uncertain:
        review("ocr", index+1, len(uncertain))
        warn(f"第 {index+1} 页有 {len(uncertain)} 处 OCR 文字置信度低，请对照原件。")
        areas = getattr(current_job.get(), "ocr_boxes", None)
        if areas is not None:
            x, y, r, b = content.box
            for word in uncertain[:min(12, max(0, 64-len(areas)))]:
                l, t, u, v = word.box
                areas.append([index+1, math.floor(1000*(l-x)/(r-x)), math.floor(1000*(t-y)/(b-y)),
                              math.ceil(1000*(u-x)/(r-x)), math.ceil(1000*(v-y)/(b-y))])
    return result


def _conversion_mode(options):
    mode = options.get("conversionMode", "auto")
    if mode not in ("layout", "auto", "editable"):
        raise _Problem("请选择有效的转换模式。")
    return mode


def _residual_ink(image, page, box):
    """Find non-text ink after masking OCR. Preserve colour and dark strokes."""
    from PIL import Image, ImageChops
    l, t, r, b = _pixel_box(image, page, box)
    with image.crop((l, t, r, b)) as part:
        corners = [part.getpixel((x, y)) for x in (0, part.width-1) for y in (0, part.height-1)]
        paper = tuple(sorted(channel)[2] for channel in zip(*corners))
        with Image.new("RGB", part.size, paper) as bg:
            difference = ImageChops.difference(part, bg)
        mask = difference.convert("L").point([255 if v > 45 else 0 for v in range(256)])
        bounds = mask.getbbox()
        if not bounds or mask.histogram()[255] < 12:
            return None
        a, y, c, d = bounds
        left, top, right, bottom = page
        sx, sy = (right-left)/image.width, (bottom-top)/image.height
        return (max(box[0], left+(l+a-2)*sx), max(box[1], top+(t+y-2)*sy),
                min(box[2], left+(l+c+2)*sx), min(box[3], top+(t+d+2)*sy))


def _anchored_figures(doc, index, content, budget):
    """Keep graphic labels inside the graphic when converting into flowing text."""
    anchored = []
    for box in content.vectors:
        if not (0 < _area(box) < .6 * _area(content.box)):
            continue
        labels = [item for item in content.native if isinstance(item, _Text) and
                  _overlap(item.box, box) >= .95 * _area(item.box)]
        if not labels or len(labels) > 30 or any(isinstance(item, _Table) and
                                                _overlap(item.box, box) for item in content.native):
            continue
        with _render(doc, index, budget) as original:
            chart = _image_block(original, content.box, box, budget)
        if chart:
            chart.description = "\n".join(label.value for label in labels)[:2048]
            anchored.append((chart, labels))
            warn(f"第 {index+1} 页图内标签随图保留，原文字可在图片说明或单元格批注中查看。")
    return anchored


def _document_blocks(doc, index, content, options, budget, *, word=False):
    layout = _conversion_mode(options) == "layout"
    scan = not layout and _scan_needed(content, options)
    blocks = [] if layout else list(content.native)
    scan_art = set()
    attachments = []
    if not layout and blocks and not scan and not content.images and not content.vectors:
        return list(_tabulate(blocks))
    drawing = any(_area(v) >= .35*_area(content.box) for v in content.vectors)
    anchored = _anchored_figures(doc, index, content, budget) if not layout and not (word and drawing) else []
    with _render(doc, index, budget, 2.6 if scan else 2, hide_text=bool(blocks)) as image:
        if layout:
            return [_image_block(image, content.box, content.box, budget)]
        if all(low == 255 for low, _ in image.getextrema()):
            if content.invisible and scan:
                review("unread", index+1)
                warn(f"第 {index+1} 页不可见文字已排除，未找到可识别图像。")
            return list(_tabulate(blocks))
        words = _scan_once(image, content, index, budget) if scan else []
        # Keep the ink, stamps and drawing labels tied to their original page.
        # True grids and short OCR tables retain their native editable cells.
        content.positioned = bool(
            word and not content.conflict and not any(isinstance(b, _Table) for b in blocks)
            and (drawing or content.panels or content.rendered or content.region_only or
                 (len(words) >= 5 and not any(isinstance(b, _Table) for b in _tabulate(words))))
        )
        blocks.extend(words)
        if not content.native and not words:
            if not content.message:
                warn(f"第 {index+1} 页仅保留原图，没有可编辑文字。")
            return [_image_block(image, content.box, content.box, budget)]
        boxes = []
        recognised = []
        for box in content.images:
            if any(_overlap(w.box, box) for w in words):
                recognised.append(box)
            else:
                boxes.append(box)
        if len(boxes) + len(recognised) > 100:
            raise _Problem(_LIMIT)
        if content.conflict:
            # Retain the visible scan as evidence beside the new editable
            # transcription. The conflicting hidden strings are never copied.
            boxes.extend(recognised)
        elif recognised:
            _mask_scan(image, words, content.box)
            for box in recognised:
                residual = box if content.region_only else _residual_ink(image, content.box, box)
                if residual:
                    boxes.append(box if content.positioned and content.panels else residual)
                    if not word and not content.panels:
                        scan_art.add(boxes[-1])
            if len(boxes) > len(content.images)-len(recognised):
                warn(f"第 {index+1} 页已保留 OCR 后的图形和笔迹，请核对印记。")
        for chart, labels in anchored:
            blocks = [item for item in blocks if item not in labels]
            blocks.append(chart)
        for box in content.vectors:
            if any(chart.box == box for chart, _ in anchored):
                continue
            if not any(_overlap(box, b) >= .95 * _area(box) for b in boxes):
                boxes.append(box)
                warn(f"第 {index+1} 页的矢量图已作为图片保留。")
        if len(boxes) > 100:
            raise _Problem(_LIMIT)
        for box in boxes:
            figure = _image_block(image, content.box, box, budget)
            if figure:
                # A seal or grid line may start between two OCR rows.
                # In Excel keep residual artwork below the editable data.
                if box in scan_art:
                    attachments.append(figure)
                else:
                    blocks.append(figure)
    if content.panels and words:
        groups, outside = _panel_words(content, words)
        rest = [b for b in blocks if not isinstance(b, _Text) or b in content.native] + outside
        if word:
            text = [w for group in groups for row in _line_rows(group) for w in row]
        else:
            text = _receipt_grid(content, groups, index)
        start = min(box[1] for box in content.panels)
        return (list(_tabulate([b for b in rest if b.box[1] < start], positioned=word)) + text +
                list(_tabulate([b for b in rest if b.box[1] >= start], positioned=word)))
    return list(_tabulate(blocks, positioned=content.positioned)) + attachments


def _pdf_editable(data, options, budget, word):
    import pdfplumber
    if word:
        from docx import Document
        from docx.shared import Pt
        target = Document()
        target.styles["Normal"].paragraph_format.space_after = Pt(3)
    else:
        from openpyxl import Workbook
        target = Workbook()
        target.remove(target.active)

    mode = _conversion_mode(options)
    previous = None
    with pdfplumber.open(BytesIO(data)) as src, pdfium_document(data, forms=True) as (doc, count):
        indices = _selection(options, count)
        budget.cache_scans = len(indices) > 1
        for n, index in enumerate(indices):
            checkpoint(n, len(indices))
            content = _read_page(src, index, budget, layout=mode == "layout", options=options)
            blocks = _document_blocks(doc, index, content, options, budget, word=word)
            if content.message:
                x, y, r, b = content.box
                blocks.append(_Text(content.message, (x, b-12, r, b), _Style(size=9, color="984400")))
            if word:
                _word_blocks(target, blocks, content.box, n == 0, mode, positioned=content.positioned)
            else:
                previous = _excel_blocks(target, index, blocks, options, previous)
    stream = _Output()
    if word:
        target.save(stream)
    else:
        from backend.pdf_office_compat import save_excel
        save_excel(target, stream)
    return stream.getvalue()


def _slide_text(frame, value, style, scale, *, in_table=False):
    from pptx.dml.color import RGBColor
    from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE
    from pptx.util import Pt

    frame.margin_top = frame.margin_bottom = 0
    frame.margin_left = frame.margin_right = 0
    frame.word_wrap = False
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    if not in_table:
        frame.auto_size = MSO_AUTO_SIZE.NONE
    for i, line in enumerate(value.split("\n")):
        p = frame.add_paragraph() if i else frame.paragraphs[0]
        p.space_before = p.space_after = 0
        p.line_spacing = 1.0
        run = p.add_run()
        run.text = line
        font = run.font
        font.name, font.bold, font.italic = style.face, style.bold, style.italic
        if re.search(r"[\u3000-\u9fff\uf900-\ufaff\uff00-\uffef]", line):
            from backend.pdf_office_compat import set_east_asian_font
            set_east_asian_font(run, style.face)
        font.size = Pt(max(1, min(300, style.size * scale)))
        color = style.color if not in_table or style.color != "FFFFFF" else "000000"
        font.color.rgb = RGBColor.from_string(color)


def _slide_elements(slide, blocks, box, area):
    from pptx.dml.color import RGBColor
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from backend.pdf_table_styles import ink_color

    alignments = {"left": PP_ALIGN.LEFT, "center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT}
    x, y, x1, y1 = box
    left, top, width, height = area
    sx, sy = width / (x1-x), height / (y1-y)
    scale = min(sx, sy) / 12700
    if len(blocks) > 2500:
        raise _Problem("单页对象过多，请改用图片幻灯片。")
    for block in blocks:
        a, b, c, d = block.box
        bounds = (int(left + (a-x)*sx), int(top + (b-y)*sy), max(1, int((c-a)*sx)), max(1, int((d-b)*sy)))
        if isinstance(block, _Text):
            if block.rotation in (90, 270):
                u, v, ww, hh = bounds
                bounds = (u+(ww-hh)//2, v+(hh-ww)//2, hh, ww)
            textbox = slide.shapes.add_textbox(*bounds)
            textbox.rotation = block.rotation
            _slide_text(textbox.text_frame, block.value, block.style, scale)
            continue
        rows, cols = len(block.values), len(block.values[0])
        table_scale = scale
        if block.slide_box:
            u, v, ww, hh, factor = block.slide_box
            bounds = (int(left+(u-x)*sx), int(top+(v-y)*sy), max(1, int(ww*sx)), max(1, int(hh*sy)))
            table_scale *= factor
        elif block.source_turns % 2 and len(blocks) == 1:
            # A sideways table can occupy a very narrow stripe. Give its
            # restored columns the original width rather than squeezing them.
            ww, hh = (d-b)*sx, (c-a)*sy
            factor = min(1, width/ww, height/hh)
            table_scale *= factor
            ww, hh = max(1, int(ww*factor)), max(1, int(hh*factor))
            bounds = (left+(width-ww)//2, top+(height-hh)//2, ww, hh)
        table = slide.shapes.add_table(rows, cols, *bounds).table
        table.first_row = False
        table.horz_banding = False
        for j in range(cols):
            table.columns[j].width = max(1, int((block.xs[j+1] - block.xs[j]) * bounds[2]/(c-a)))
        for i in range(rows):
            table.rows[i].height = max(1, int((block.ys[i+1] - block.ys[i]) * bounds[3]/(d-b)))
        for i, j, k, c in block.merges:
            table.cell(i, j).merge(table.cell(k, c))
        if block.rule_color:
            from backend.pdf_office_compat import slide_grid
            slide_grid(table, block)
        for i, row in enumerate(block.values):
            checkpoint()
            for j, value in enumerate(row):
                cell = table.cell(i, j)
                if cell.is_spanned:
                    continue
                cell.margin_top = cell.margin_bottom = 0
                cell.margin_left = cell.margin_right = int(2*sx)
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                cell.fill.solid()
                pos = i, j
                background = block.fills.get(pos, "FFFFFF" if block.ruled or i else "E5EFF6")
                cell.fill.fore_color.rgb = RGBColor.from_string(background)
                style = block.styles.get(pos, _Style())
                _slide_text(cell.text_frame, value, style, table_scale, in_table=True)
                if block.ruled:
                    ink = RGBColor.from_string(ink_color(style.color, background))
                    for paragraph in cell.text_frame.paragraphs:
                        paragraph.alignment = alignments.get(block.alignments.get(pos))
                        for run in paragraph.runs:
                            run.font.color.rgb = ink


def _mask_scan(image, lines, box):
    """Do not leave a second, non-editable copy of the OCR text underneath."""
    from PIL import ImageDraw, ImageChops
    draw = ImageDraw.Draw(image)
    x, y, x1, y1 = box
    sx, sy = image.width / (x1-x), image.height / (y1-y)
    painted = 0
    for line in lines:
        a, b, c, d = line.box
        left = max(0, int((a-x)*sx) - 1)
        top = max(0, int((b-y)*sy) - 1)
        right = min(image.width - 1, math.ceil((c-x)*sx) + 1)
        bottom = min(image.height - 1, math.ceil((d-y)*sy) + 1)
        corners = [image.getpixel((i, j)) for i in (left, right) for j in (top, bottom)]
        color = tuple(sorted(channel)[2] for channel in zip(*corners))
        painted += (right-left+1)*(bottom-top+1)
        if painted > 4 * image.width * image.height:
            raise _Problem("OCR 文本框过度重叠，请改用保留原貌模式。")
        # Preserve ink from a coloured seal or pen crossing a text line.
        # A coloured word fully inside the OCR box is still replaced.
        region = (left, top, right+1, bottom+1)
        if min(color) > 190:
            with image.crop(region) as patch:
                red, green, blue = patch.split()
                high = ImageChops.lighter(ImageChops.lighter(red, green), blue)
                low = ImageChops.darker(ImageChops.darker(red, green), blue)
                chroma = ImageChops.subtract(high, low).point([255 if v > 65 else 0 for v in range(256)])
                ink = chroma.getbbox()
                if ink and (ink[0] == 0 or ink[1] == 0 or ink[2] == patch.width or ink[3] == patch.height):
                    image.paste(color, region, ImageChops.invert(chroma))
                    continue
        draw.rectangle((left, top, right, bottom), fill=color)
        if sum(color) < 330:
            line.style = _Style(size=line.style.size, color="FFFFFF")


def _slide_shapes(slide, content, area):
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    x, y, r, b = content.box
    left, top, width, height = area
    sx, sy = width / (r-x), height / (b-y)
    for (a, v, u, w), color in content.shapes:
        shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, int(left+(a-x)*sx), int(top+(v-y)*sy),
                                       max(1, int((u-a)*sx)), max(1, int((w-v)*sy)))
        shape.fill.solid()
        shape.fill.fore_color.rgb = RGBColor.from_string(color)
        shape.line.fill.background()


def _slide_pictures(image, content, area, budget):
    """Split disjoint illustrations out of the rendered background, at pixel edges."""
    if content.rendered or content.message or not 2 <= len(content.images) <= 24:
        return []
    boxes = [_pixel_box(image, content.box, box) for box in content.images]
    # Tiles, masks and overlaps must stay composited. Avoid cutting through
    # a chart, grid or annotation. Only use the already-visible raster.
    occupied = content.vectors + [b.box for b in content.native if isinstance(b, _Table)]
    for i, (a, b, c, d) in enumerate(boxes):
        if (min(c-a, d-b) < 32 or any(_overlap((a-1, b-1, c+1, d+1), p) for p in boxes[:i])
                or any(_overlap(content.images[i], p) for p in occupied)):
            return []
    pixels = sum(_area(box) for box in boxes)
    if pixels > .70 * image.width * image.height or budget.pixels + pixels > 120_000_000:
        return []
    x, y, width, height = area
    pictures = []
    for box in boxes:
        checkpoint()
        a, b, c, d = box
        budget.image(c-a, d-b)
        with image.crop(box) as crop:
            if all(low == 255 for low, _ in crop.getextrema()):
                continue
            stream = _Output()
            crop.save(stream, "JPEG", quality=92, subsampling=0)
        image.paste("white", box)
        left, top = round(a*width/image.width), round(b*height/image.height)
        pictures.append((stream, x+left, y+top, round(c*width/image.width)-left,
                         round(d*height/image.height)-top))
    return pictures


def _pdf_slides(data, options, budget):
    from contextlib import nullcontext
    import pdfplumber
    from pptx import Presentation
    from pptx.util import Inches
    target = Presentation()
    editable = (_conversion_mode(options) != "layout" if "conversionMode" in options
                else options.get("editable") is True)
    with (pdfium_document(data, forms=True) as (doc, count),
          pdfplumber.open(BytesIO(data)) if editable else nullcontext() as src):
        indices = _selection(options, count)
        budget.cache_scans = len(indices) > 1
        sizes = []
        for i in indices:
            with _pdfium_lock:
                sizes.append(doc.get_page_size(i))
        ratios = [max(.2, min(5, w / max(1, h))) for w, h in sizes]
        # PowerPoint uses a single canvas. Balance the unused area on mixed
        # landscape/portrait pages instead of shrinking every later page.
        ratio = math.sqrt(min(ratios) * max(ratios))
        target.slide_width = Inches(min(12, 12 * ratio))
        target.slide_height = Inches(min(12, 12 / ratio))
        if min(ratios) < 1 < max(ratios):
            warn("所选页面横竖混排，已按统一画布等比居中，保留完整页面。")
        for n, index in enumerate(indices):
            checkpoint(n, len(indices))
            content = _read_page(src, index, budget, options=options) if editable else None
            blocks = list(content.native) if content else []
            if blocks and options.get("conversionMode") == "editable":
                blocks = list(_tabulate(blocks))
            scan = editable and _scan_needed(content, options) and not content.shapes
            with _render(doc, index, budget, 2.6 if scan else 2, hide_text=bool(blocks)) as image:
                slide = target.slides.add_slide(target.slide_layouts[6])
                w, h = target.slide_width, target.slide_height
                scale = min(w / image.width, h / image.height)
                iw, ih = int(image.width * scale), int(image.height * scale)
                area = ((w - iw) // 2, (h - ih) // 2, iw, ih)
                notes = []
                from backend.pdf_table_layout import fit_adjacent_slides
                if (blocks and isinstance(blocks[0], _Table) and blocks[0].source_turns
                        and not content.images and not content.vectors
                        and (len(blocks) == 1 or (not scan and not content.shapes
                             and fit_adjacent_slides(blocks, content.box)))):
                    # The table object already supplies its own grid. Avoid
                    # drawing the old rotated grid behind the corrected one.
                    for table in blocks:
                        a, b, c, d = _pixel_box(image, content.box, table.box)
                        image.paste("white", (max(0, a-3), max(0, b-3),
                                              min(image.width, c+3), min(image.height, d+3)))
                    notes.append("已按文字方向调整表格行列。")
                if scan:
                    words = _scan_once(image, content, index, budget)
                    _mask_scan(image, words, content.box)
                    if content.panels:
                        groups, outside = _panel_words(content, words)
                        blocks.extend(w for group in groups for w in group)
                        blocks.extend(outside)
                        notes.append(f"已按 {len(content.panels)} 个独立图像区域定位文字，请按原票复核。")
                    else:
                        blocks.extend(_tabulate(words, positioned=content.rendered))
                    if content.message:
                        notes.append(content.message)
                    if content.conflict:
                        notes.append("原稿的不可见文字与可见 OCR 冲突，已排除旧层。请复核编号及金额。")
                pictures = _slide_pictures(image, content, area, budget) if editable else []
                if editable and content.shapes:
                    _slide_shapes(slide, content, area)
                    notes.append("简单矩形已恢复成可编辑形状，不含原始图表数据。")
                elif not editable or any(lo != 255 for lo, hi in image.getextrema()):
                    stream = _Output()
                    image.save(stream, "JPEG", quality=92, subsampling=0)
                    slide.shapes.add_picture(stream, *area)
                    if editable:
                        if pictures:
                            message = f"第 {index+1} 页已拆出独立图片，其他图形保留为背景。"
                        elif blocks and content.vectors:
                            message = f"第 {index+1} 页文字或表格可编辑，复杂图形按图片保留，不含可编辑图表数据。"
                        elif blocks:
                            message = f"第 {index+1} 页文字或表格可编辑，图形作为图片背景保留。"
                        else:
                            message = f"第 {index+1} 页仅保留原图，没有可编辑文字。"
                        notes.append(message)
                        warn(message)
                if pictures:
                    for picture in pictures:
                        slide.shapes.add_picture(*picture)
                    notes.append(f"本页 {len(pictures)} 张图片可独立移动、缩放和替换。")
                if blocks:
                    _slide_elements(slide, blocks, content.box, area)
                    notes.append("本页包含可编辑的文字或表格。")
                if notes:
                    slide.notes_slide.notes_text_frame.text = "\n".join(notes)
    from backend.pdf_office_compat import prepare_slides
    prepare_slides(target)
    stream = _Output()
    target.save(stream)
    return stream.getvalue()


@lru_cache(maxsize=1)
def _font():
    import os
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont, TTFError

    fonts = Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts"
    for path in (fonts / "msyh.ttc", fonts / "simsun.ttc", fonts / "simhei.ttf",
                 Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")):
        if path.is_file():
            try:
                pdfmetrics.registerFont(TTFont("OfficeCJK", str(path)))
                return "OfficeCJK"
            except TTFError:
                continue
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    return "STSong-Light"


@lru_cache(maxsize=4096)
def _width(character):
    from reportlab.pdfbase.pdfmetrics import stringWidth
    return stringWidth(character, _font(), 1)


def _wrap(text, width, size):
    lines = []
    for line in text.replace("\t", "    ").split("\n"):
        start = 0
        used = 0
        for i, char in enumerate(line):
            advance = _width(char) * size
            if i > start and used + advance > width:
                lines.append(line[start:i])
                start, used = i, 0
            used += advance
        lines.append(line[start:])
    return lines


class _Paper:
    """Flow Word and Excel content across pages, or draw fixed PowerPoint rectangles."""
    margin = 36

    def __init__(self, budget, landscape=False, size=None):
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen.canvas import Canvas
        self.budget = budget
        self.output = _Output()
        self.w, self.h = size or (A4[::-1] if landscape else A4)
        self.canvas = Canvas(self.output, pagesize=(self.w, self.h), pageCompression=1)
        self.width = self.w - 2 * self.margin
        self.top = self.h - self.margin
        self.y = self.top

    def new_page(self):
        if self.canvas.getPageNumber() >= 500:
            raise _Problem(_LIMIT)
        self.canvas.showPage()
        self.y = self.top
        if getattr(self, "start_page", None):
            self.start_page()

    def finish(self):
        self.canvas.showPage()
        self.canvas.save()
        return self.output.getvalue()

    def line(self, value, x, y, size, color="#152B3B"):
        self.canvas.setFillColor(color)
        self.canvas.setFont(_font(), size)
        self.canvas.drawString(x, y, value)

    def paragraph(self, text, size=11, heading=False):
        for line in _wrap(self.budget.text(text), self.width, size):
            if self.y - size * 1.55 < self.margin:
                self.new_page()
            self.line(line, self.margin, self.y - size, size, "#155B73" if heading else "#182733")
            self.y -= size * 1.55
        self.y -= 5

    def box(self, x, y, w, h, header=False):
        self.canvas.setLineWidth(.4)
        self.canvas.setStrokeColor("#A4B9C7")
        self.canvas.setFillColor("#DEEDF4" if header else "#FFFFFF")
        self.canvas.rect(x, y, w, h, stroke=1, fill=1)

    def grid(self, data, repeat=0):
        if not data:
            return
        count = max(len(row) for row in data)
        if count > 128 or count * len(data) > 80_000:
            raise _Problem(_LIMIT)
        rows = [[self.budget.text(c) for c in row] for row in data]
        # Continue wide tables on another page, instead of shrinking to illegible type.
        step = 10 if self.w > self.h else 7
        for left in range(0, count, step):
            if left:
                self.new_page()
                self.paragraph(f"第 {left + 1} 至 {min(count, left + step)} 列", 10, True)
            columns = min(step, count - left)
            w = self.width / columns
            header = []
            def advance():
                self.new_page()
                for lines, n in header:
                    draw(lines, 0, n, True)

            def draw(cells, offset, amount, is_header):
                height = 8 + 13 * amount
                for col, cell in enumerate(cells):
                    x = self.margin + col * w
                    self.box(x, self.y - height, w, height, is_header)
                    for j, line in enumerate(cell[offset:offset + amount]):
                        self.line(line, x + 5, self.y - 14 - j * 13, 9)
                self.y -= height

            for r, row in enumerate(rows):
                lines = [_wrap(row[i] if i < len(row) else "", w - 10, 9)
                         for i in range(left, left + columns)]
                n = max(map(len, lines))
                if self.y - n * 13 - 8 < self.margin and n * 13 + 8 <= self.top - self.margin:
                    advance()
                offset = 0
                while offset < n:
                    if self.y - 21 < self.margin:
                        advance()
                    amount = min(n - offset, int((self.y - self.margin - 8) // 13))
                    draw(lines, offset, amount, r < max(1, repeat))
                    offset += amount
                if r < repeat and sum(8+13*k for _, k in header) + 8 + 13*n <= (self.top-self.margin)/2:
                    header.append((lines, n))
        self.y -= 10

    def picture(self, data, rect=None):
        from PIL import Image, ImageOps, UnidentifiedImageError
        from reportlab.lib.utils import ImageReader
        try:
            with Image.open(BytesIO(data), formats=("PNG", "JPEG", "GIF", "BMP", "TIFF", "WEBP")) as source:
                self.budget.image(*source.size)
                source.thumbnail((2500, 2500))
                image = ImageOps.exif_transpose(source).convert("RGBA")
        except Image.DecompressionBombError:
            raise _Problem(_BAD_IMAGE) from None
        except UnidentifiedImageError:
            if rect is None:
                self.paragraph("［此图片格式暂不支持］", 9)
            else:
                self.line("［此图片格式暂不支持］", rect[0], rect[1], 9)
            return
        with image:
            if rect is None:
                scale = min(.75, self.width / image.width, (self.top - self.margin) / image.height)
                iw, ih = image.width * scale, image.height * scale
                if self.y - ih < self.margin:
                    self.new_page()
                x, y = self.margin, self.y - ih
                self.y = y - 8
            else:
                x, y, w, h = rect
                scale = min(w / image.width, h / image.height)
                iw, ih = image.width * scale, image.height * scale
                x, y = x + (w - iw) / 2, y + (h - ih) / 2
            self.canvas.drawImage(ImageReader(image), x, y, iw, ih, mask="auto")

    def textbox(self, text, rect, size):
        x, y, w, h = rect
        text = self.budget.text(text)
        if not text.strip() or min(w, h) < 1:
            return
        inset = min(4, w / 10, h / 10)
        width, height = w - 2 * inset, h - 2 * inset
        size = min(size, height / 1.2, width)
        for _ in range(12):
            lines = _wrap(text, width, size)
            if len(lines) * 1.2 * size <= height:
                break
            size *= .8
        if len(lines) * 1.2 * size > height:
            raise _Problem("幻灯片中的文字过密，请简化版式后重试。")
        for i, line in enumerate(lines):
            self.line(line, x + inset, y + h - inset - size * (1 + i * 1.2), size)


def _word_pdf(data, budget):
    from backend.pdf_print_word import remove_hidden, setup_section, grid, picture_bounds
    from docx import Document
    from docx.enum.section import WD_SECTION
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    src = Document(BytesIO(data))
    remove_hidden(src)
    out = _Paper(budget)
    sections = list(src.sections)
    section = 0
    setup_section(src, sections[0], out, first=True)
    pending = False
    for block in src.iter_inner_content():
        if pending:
            section += 1
            if sections[section].start_type != WD_SECTION.NEW_PAGE:
                warn("简化排版按新页处理连续分节或奇偶分节，请复核分页。")
            setup_section(src, sections[section], out, first=False)
            pending = False
        if isinstance(block, Paragraph):
            pending = bool(block._p.xpath("./w:pPr/w:sectPr")) and section + 1 < len(sections)
            heading = (block.style.name if block.style else "").startswith(("Heading", "Title"))
            if block.paragraph_format.page_break_before and out.y < out.top:
                out.new_page()
            pieces = [block.text]
            if block._p.xpath('.//w:br[@w:type="page"]'):
                pieces = [""]
                for item in block._p.xpath('.//w:r/*[self::w:t or self::w:tab or self::w:br or self::w:cr]'):
                    if item.tag == qn("w:t"):
                        pieces[-1] += item.text or ""
                    elif item.get(qn("w:type")) == "page":
                        pieces.append("")
                    else:
                        pieces[-1] += "\t" if item.tag == qn("w:tab") else "\n"
            for i, part in enumerate(pieces):
                if i:
                    out.new_page()
                if part.strip():
                    out.paragraph(part, 16 if heading else 11, heading)
        else:
            grid(block, out)
        for drawing in block._element.iter(qn("a:blip")):
            # Ignore external relationships even if a document supplies both link and embed.
            part = src.part.related_parts.get(drawing.get(qn("r:embed")))
            if part and part.content_type.startswith("image/"):
                out.picture(part.blob, picture_bounds(drawing, out.h))
    return out.finish()


def _display(value, fmt):
    """Preserve basic worksheet display units and identifiers, without executing formulas."""
    from datetime import datetime, time
    if isinstance(value, datetime) and value.time() == time.min and "h" not in (fmt or "").lower():
        return value.date()
    if type(value) not in (int, float):
        return value
    pattern = (fmt or "").split(";", 1)[0]
    if re.fullmatch("0{2,32}", pattern) and int(value) == value:
        return str(int(value)).zfill(len(pattern))
    match = re.fullmatch(r'(["¥￥$€£ ]*)(#,##)?0(?:\.(0{1,12}))?(%?)', pattern)
    if match and (match[1] or match[2] or match[3] or match[4]):
        digits = len(match[3] or "")
        return match[1].replace('"', "") + format(value, ("," if match[2] else "") +
                                                   f".{digits}" + (match[4] or "f"))
    return value


def _ppt_pdf(data, budget):
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    src = Presentation(BytesIO(data))
    if not len(src.slides):
        raise _Problem("演示文稿没有幻灯片。")
    width, height = src.slide_width / 12700, src.slide_height / 12700
    if not (30 <= width <= 5000 and 30 <= height <= 5000):
        raise _Problem("幻灯片尺寸超出支持范围。")
    out = _Paper(budget, size=(width, height))

    def draw(shape, depth=0):
        if depth > 10:
            raise _Problem(_LIMIT)
        props = shape._element.find("./*/{*}cNvPr")
        if props is not None and props.get("hidden", "").lower() in ("1", "true", "on"):
            return
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            for child in shape.shapes:
                draw(child, depth + 1)
            return
        if shape.shape_type == MSO_SHAPE_TYPE.LINE:
            stroke = shape._element.find("{*}spPr/{*}ln/{*}solidFill/{*}srgbClr")
            if stroke is not None and re.fullmatch("[a-fA-F0-9]{6}", stroke.get("val", "")):
                c = out.canvas
                c.saveState()
                c.setStrokeColor("#" + stroke.get("val"))
                c.setLineWidth(max(.25, min(60, shape.line.width / 12700)))
                c.line(shape.begin_x / 12700, height - shape.begin_y / 12700,
                       shape.end_x / 12700, height - shape.end_y / 12700)
                c.restoreState()
            return
        if None in (shape.left, shape.top, shape.width, shape.height):
            return
        x, top, w, h = [v / 12700 for v in (shape.left, shape.top, shape.width, shape.height)]
        if min(w, h) <= 0:
            return
        y = height - top - h
        rect = (x, y, w, h)
        fill = shape._element.find("{*}spPr/{*}solidFill/{*}srgbClr")
        geom = shape._element.find("{*}spPr/{*}prstGeom")
        if fill is not None and geom is not None and re.fullmatch("[a-fA-F0-9]{6}", fill.get("val", "")):
            alpha = fill.find("{*}alpha")
            opacity = min(1, max(0, int(alpha.get("val")) / 100000)) if alpha is not None else 1
            c = out.canvas
            c.saveState()
            c.setFillColor("#" + fill.get("val"), alpha=opacity)
            if geom.get("prst") == "ellipse":
                c.ellipse(x, y, x+w, y+h, stroke=0, fill=1)
            elif geom.get("prst") in ("rect", "roundRect"):
                c.rect(*rect, stroke=0, fill=1)
            c.restoreState()
        if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
            out.picture(shape.image.blob, rect)
        elif shape.has_table:
            table = shape.table
            if len(table.columns) * len(table.rows) > 10000:
                raise _Problem(_LIMIT)
            ch, cw = h / len(table.rows), w / len(table.columns)
            for i, row in enumerate(table.rows):
                for j, cell in enumerate(row.cells):
                    if cell.is_spanned:
                        continue
                    bounds = (x + j * cw, y + h - (i + cell.span_height) * ch,
                              cw * cell.span_width, ch * cell.span_height)
                    out.box(*bounds, header=not i)
                    out.textbox(cell.text, bounds, 14)
        elif shape.has_text_frame and shape.text.strip():
            from pptx.enum.text import PP_ALIGN
            from reportlab.pdfbase.pdfmetrics import stringWidth
            paragraph = shape.text_frame.paragraphs[0]
            run = paragraph.runs[0] if paragraph.runs else None
            size = run.font.size.pt if run and run.font.size else 26 if shape.is_placeholder else 18
            if (paragraph.alignment == PP_ALIGN.CENTER and "\n" not in shape.text and
                    stringWidth(shape.text, _font(), size) <= w and size <= h):
                text = budget.text(shape.text)
                color = "#152B3B"
                if run:
                    rgb = run._r.find("{*}rPr/{*}solidFill/{*}srgbClr")
                    if rgb is not None and re.fullmatch("[a-fA-F0-9]{6}", rgb.get("val", "")):
                        color = "#" + rgb.get("val")
                out.line(text, x+(w-stringWidth(text, _font(), size))/2, y+(h-size*.7)/2, size, color)
            else:
                out.textbox(shape.text, rect, size)
        elif shape.has_chart:
            raise _Problem("此页图表无法可靠还原，请先在本地将图表转为图片。")

    for i, slide in enumerate(src.slides):
        if i:
            out.new_page()
        for shape in slide.shapes:
            draw(shape)
    return out.finish()


def process(action: str, files: list[tuple[str, bytes]], options: dict) -> list[tuple[str, bytes]]:
    """Convert already preflighted uploads, returning only in-memory output files."""
    if action not in _FORMATS or not files:
        raise _Problem("请选择转换类型并上传文档。")
    expected, extension = _FORMATS[action]
    converters = {"word-pdf", "excel-pdf", "ppt-pdf"}
    result, names = [], set()
    budget = _Budget()
    total = 0
    for index, (name, data) in enumerate(files):
        file_progress(index, len(files))
        clean = re.split(r"[/\\]", name)[-1]
        accepted = (expected, expected[:-1]) if action in converters else (expected,)
        if not clean.lower().endswith(accepted) or not data:
            raise _Problem(f"请上传有效的 {expected} 文件。")
        base = re.sub(r'[<>:"|?*\x00-\x1f]', "_", clean[:-len(Path(clean).suffix)]).strip(" .")[:100] or "转换结果"
        filename = base + extension
        i = 2
        while filename.casefold() in names:
            filename = f"{base}_{i}{extension}"
            i += 1
        names.add(filename.casefold())
        try:
            if action in converters:
                from backend.pdf_office_import import export_pdf
                try:
                    output = export_pdf(clean, data, options, budget=budget)
                except ValueError as error:
                    raise _Problem(str(error)) from None
                if output is None:
                    raise _Problem("文档转换失败，请检查原件。")
            elif action == "pdf-ppt":
                output = _pdf_slides(data, options, budget)
            else:
                output = _pdf_editable(data, options, budget, word=action == "pdf-word")
        except (_Problem, InterruptedError):
            raise
        except ImportError:
            raise _Problem("未安装所需的本地文档转换组件，请检查服务依赖。") from None
        except Exception:
            raise _Problem("文档转换失败，请确认文件完整、未加密且格式正确。") from None
        finally:
            budget.ocr_cache.clear()
        total += len(output)
        if total > _MAX_OUTPUT:
            raise _Problem("转换结果超过 50 MB，请拆分文件后重试。")
        result.append((filename, output))
    return result
