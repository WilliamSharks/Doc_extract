"""Bounded, read-only analysis of encoded PDF payloads for the offline toolbox."""
from io import BytesIO
from importlib import import_module

from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, StreamObject

from backend.pdf_tool_common import checkpoint, source_view


# Match the photo pass in pdf_pages. Analysis never decodes pixels or estimates
# an output size from a source image's dimensions.
PHOTO_BUDGET = 96_000_000
_MAX_VISITS = 60_000
_MAX_DEPTH = 32
_RESOURCE_MAPS = {"xobjects": "direct", "nestedObjects": "inner", "fontMap": "font",
                  "patterns": "content", "glyphs": "fontData", "states": "state"}
_FONT_NOTE = "字体占比较高。为避免缺字，工具会保留字体数据，仅合并相同对象。"
_INCOMPLETE_NOTE = "部分资源过深、过多或无法可靠读取，未统计部分归入其他。建议先用无损压缩。"


def compression_notes(stats):
    """Describe the input separately from the actual output size and savings."""
    label = "原件空间占比" if stats["complete"] else "原件空间占比（部分统计）"
    groups = (("images", "图片及蒙版"), ("fonts", "字体"), ("content", "文字及矢量指令"), ("other", "其他及结构"))
    yield label + " · " + "，".join(f"{name} {stats[key]/stats['total']:.1%}" for key, name in groups)
    if not stats["complete"]:
        yield _INCOMPLETE_NOTE
    elif stats["fonts"] >= .2 * stats["total"]:
        yield _FONT_NOTE


def photo_pixels(obj, remaining):
    if (obj.get("/ColorSpace") not in ("/DeviceRGB", "/DeviceGray")
            or obj.get("/BitsPerComponent") != 8
            or any(k in obj for k in ("/SMask", "/Mask", "/ImageMask", "/Decode"))):
        return 0
    try:
        w, h = int(obj["/Width"]), int(obj["/Height"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0
    pixels = w * h
    return pixels if min(w, h) >= 80 and 60_000 <= pixels <= min(24_000_000, remaining) else 0


class _Limit(Exception):
    pass


class _Profile:
    """Walk page resources, not arbitrary attachments, actions or the entire xref."""

    def __init__(self, total):
        self.total = total
        self.remaining = PHOTO_BUDGET
        self.visits = 0
        self.walked = set()
        self.counted = set()
        self.direct = set()
        self.complete = True
        self.images = self.fonts = self.content = 0
        self.image_count = self.font_count = self.eligible_count = self.eligible_bytes = 0

    def visit(self, raw, role, depth=0):
        if raw is None:
            return
        self.visits += 1
        if self.visits > _MAX_VISITS:
            raise _Limit
        if depth > _MAX_DEPTH:
            self.complete = False
            return
        if self.visits % 128 == 0:
            checkpoint()
        obj = raw.get_object() if isinstance(raw, IndirectObject) else raw
        ref = getattr(obj, "indirect_reference", None)
        key = (ref.idnum, ref.generation) if ref else id(obj)
        if (role, key) in self.walked:
            return
        self.walked.add((role, key))
        if isinstance(obj, ArrayObject):
            for child in obj:
                self.visit(child, role, depth + 1)
            return
        if not isinstance(obj, DictionaryObject):
            return

        def visit(name, kind):
            self.visit(obj.get(name), kind, depth + 1)

        if role in ("resources", "nested"):
            visit("/XObject", "xobjects" if role == "resources" else "nestedObjects")
            visit("/Font", "fontMap")
            visit("/Pattern", "patterns")
            visit("/Shading", "patterns")
            visit("/ExtGState", "states")
        elif role in _RESOURCE_MAPS:
            for child in obj.values():
                self.visit(child, _RESOURCE_MAPS[role], depth + 1)
        elif role == "state":
            visit("/SMask", "softMask")
        elif role == "softMask":
            visit("/G", "content")
        elif role == "annotation":
            # Only inspect appearance streams and their drawing resources.
            # Do not follow page pointers, actions or file attachments.
            visit("/AP", "appearances")
        elif role == "appearances":
            for name in ("/N", "/R", "/D"):
                visit(name, "appearance")
        elif role == "appearance" and not isinstance(obj, StreamObject):
            for child in obj.values():
                self.visit(child, "content", depth + 1)
        elif role == "font":
            visit("/DescendantFonts", "font")
            visit("/FontDescriptor", "descriptor")
            visit("/ToUnicode", "fontData")
            if "/CharProcs" in obj:
                self.font_count += 1
                visit("/CharProcs", "glyphs")
                visit("/Resources", "nested")
        elif role == "descriptor":
            for name in ("/FontFile", "/FontFile2", "/FontFile3"):
                visit(name, "program")
        elif isinstance(obj, StreamObject):
            # get_data() would inflate encoded streams. Count the bytes as stored
            # instead. The reader retains the raw payload even after decoding.
            data = getattr(obj, "_data", None)
            if not isinstance(data, (bytes, bytearray, memoryview)):
                self.complete = False
                return
            size = len(data)
            image = obj.get("/Subtype") == "/Image"
            if image and role == "direct" and ref and key not in self.direct:
                self.direct.add(key)
                pixels = photo_pixels(obj, self.remaining)
                if pixels:
                    self.remaining -= pixels
                    self.eligible_count += 1
                    self.eligible_bytes += size
            if key in self.counted:
                return
            if self.images + self.fonts + self.content + size > self.total:
                # Overlapping or repaired stream ranges are not reliable sizes.
                raise _Limit
            self.counted.add(key)
            if image:
                self.images += size
                self.image_count += 1
                visit("/SMask", "mask")
                if not isinstance(obj.get("/Mask"), ArrayObject):
                    visit("/Mask", "mask")
            elif role in ("program", "fontData"):
                self.fonts += size
                self.font_count += int(role == "program")
            elif role in ("content", "appearance") or obj.get("/Subtype") == "/Form":
                self.content += size
                visit("/Resources", "nested")

    def result(self, pages):
        other = self.total - self.images - self.fonts - self.content
        eligible = min(self.images, self.eligible_bytes)
        recommended = "lossless"
        notes = []
        if not self.complete:
            notes.append(_INCOMPLETE_NOTE)
        elif not self.image_count:
            notes.append("未检出独立图片。建议无损优化页面指令和重复对象，提高图片压缩强度通常无益。")
        elif not self.eligible_count:
            notes.append("没有适合单独重编码的图片。嵌套图、带蒙版图片和不符合尺寸或颜色条件的图片会保留，建议无损压缩。")
        else:
            notes.append(f"其中 {self.eligible_count} 张图片可尝试重编码，占文件 {eligible/self.total:.1%}。占比不代表能节省的空间。")
            if eligible / self.total >= .20:
                recommended = "balanced"
                notes.append("建议先用均衡压缩，对照细字和印记后再决定是否选强力。保留原始像素请选无损。")
            else:
                notes.append("可重编码图片的占比较低，建议先用无损压缩。")
        if self.fonts and self.fonts >= .20 * self.total:
            notes.append(_FONT_NOTE)
        notes.append("按文件内编码流的字节数统计，共享资源只计一次。页面指令包含文字、矢量及内联图片，其他包含文件结构和未分类数据。")
        return dict(total=self.total, pages=pages, images=self.images, fonts=self.fonts,
                    content=self.content, other=other, imageCount=self.image_count,
                    fontCount=self.font_count, eligibleCount=self.eligible_count, eligibleBytes=eligible,
                    complete=self.complete, recommended=recommended, notes=notes)


def profile_reader(reader, total):
    """Share the already-open reader at compression time, before mutating a copy."""
    count = len(reader.pages)
    if not 1 <= count <= 1000 or total <= 0:
        raise ValueError("请选择包含 1 至 1000 页的 PDF。")
    profile = _Profile(total)
    for page in reader.pages:
        checkpoint()
        try:
            profile.visit(page.get("/Contents"), "content")
            profile.visit(page.get("/Resources"), "resources")
            profile.visit(page.get("/Annots"), "annotation")
        except InterruptedError:
            raise
        except _Limit:
            profile.complete = False
            break
        except Exception:
            # An unreadable resource must not disable unrelated page operations.
            profile.complete = False
    return profile.result(count)


def _read_code(cv2, detector, gray, region):
    h, w = gray.shape
    a, b, c, d = region
    tile = gray[max(0, round(b*h)):round(d*h), max(0, round(a*w)):round(c*w)]
    if min(tile.shape) < 12:
        return ""
    if max(tile.shape) > 980:
        tile = cv2.resize(tile, None, fx=980/max(tile.shape), fy=980/max(tile.shape),
                          interpolation=cv2.INTER_AREA)
    for scale in (1, 2, 4):
        if scale > 1 and max(tile.shape)*scale > 1200:
            break
        sample = tile if scale == 1 else cv2.resize(tile, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        text = detector.detectAndDecode(sample)[0]
        if text:
            return text
    return ""


def _code_regions(cv2, gray, detector):
    """Find nested finder squares before trying small codes lost in a page-wide scan."""
    h, w = gray.shape
    factor = min(1, 3200 / max(w, h))
    work = gray if factor == 1 else cv2.resize(gray, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
    h, w = work.shape
    mask = cv2.threshold(work, 128, 255, cv2.THRESH_BINARY_INV)[1]
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return
    tree = hierarchy[0]
    squares = []
    for i in (tree[:, 2] >= 0).nonzero()[0]:
        if tree[tree[i, 2], 2] < 0:
            continue
        x, y, dx, dy = cv2.boundingRect(contours[i])
        if min(dx, dy) >= 7 and .72 < dx/dy < 1.38:
            squares.append((x+dx/2, y+dy/2, max(dx, dy)))
            if len(squares) > 192:
                raise ValueError("二维码定位标记过多")
    # A right angle at one of three similarly sized finders locates the centre.
    tried = []
    for x, y, size in squares:
        near = [(u-x, v-y) for u,v,s in squares if .7*size <= s <= 1.35*size
                and (1.5*size)**2 < (u-x)**2+(v-y)**2 < (26*size)**2]
        for k, (a,b) in enumerate(near):
            for c,d in near[k+1:]:
                r, t = a*a+b*b, c*c+d*d
                if abs(a*c+b*d) > .22*r or not .65*t <= r <= 1.5*t:
                    continue
                cx, cy = x+(a+c)/2, y+(b+d)/2
                radius = (max(abs(a)+abs(c), abs(b)+abs(d))+size*2.8)/2
                if any(abs(cx-u)+abs(cy-v) < .3*radius for u,v in tried):
                    continue
                if len(tried) >= 32:
                    raise ValueError("二维码候选过多")
                tried.append((cx,cy))
                checkpoint()
                region = ((cx-radius)/w, (cy-radius)/h, (cx+radius)/w, (cy+radius)/h)
                code = _read_code(cv2, detector, gray, region)
                if code:
                    yield region, code


def checked_photo(original, level, source_bytes, protect, notices):
    """Compare decoded symbols in memory only. An inconclusive check preserves the photo."""
    from PIL import Image
    codes = None
    levels = [(2200, 82)] if level == "balanced" else [(1400, 62), (2200, 82)]
    for step, (longest, quality) in enumerate(levels):
        with original.copy() as image:
            image.thumbnail((longest, longest), Image.Resampling.LANCZOS)
            trial = BytesIO()
            image.save(trial, "JPEG", quality=quality)
            if trial.tell() >= source_bytes:
                break
            if protect:
                try:
                    import numpy as np
                    if codes is None:
                        # Bundled in the PDF executable. The extraction-only
                        # Windows runtime need not install this optional engine.
                        cv2 = import_module("cv2")
                        detector = cv2.QRCodeDetector()
                        codes = list(_code_regions(cv2, np.asarray(original.convert("L")), detector))
                    if codes:
                        trial.seek(0)
                        with Image.open(trial) as jpeg:
                            gray = np.asarray(jpeg.convert("L"))
                        if any(_read_code(cv2, detector, gray, region) != code for region,code in codes):
                            continue
                except InterruptedError:
                    raise
                except Exception:
                    notices.add("本机二维码检查未完成，相关图片已保留原图。")
                    return None
            if step:
                notices.add("强力档使部分二维码无法识读，相关图片已改用均衡档并通过本机复核。")
            elif codes:
                notices.add("图片中可识读的二维码已通过本机复核，请在打印前试扫。")
            return image.copy(), quality
    if codes:
        notices.add("部分二维码压缩后未通过本机复核，相关图片已保留原图。")
    return None


def compression_analysis(data: bytes) -> dict:
    """Inspect a validated, decrypted PDF. Never write files or render pages."""
    checkpoint()
    with source_view(data) as reader:
        return profile_reader(reader, len(data))

