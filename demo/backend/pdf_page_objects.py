"""Relocate PDF objects whose page or coordinate system changes in the toolbox."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from io import BytesIO
from math import hypot, isfinite

from pypdf import PageObject, PdfReader, PdfWriter, Transformation
from pypdf.generic import (
    ArrayObject, DecodedStreamObject, DictionaryObject, Fit, FloatObject, NameObject, NumberObject,
    RectangleObject, TextStringObject,
)
from pypdf.generic._appearance_stream import transform_annotation_appearance
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend.pdf_tool_common import _pdfium_lock, bitmap_image, checkpoint, pdfium_document, review, warn


class LayerError(ValueError):
    """A conflicting default view must never silently turn hidden content on."""


_LAYER_NOTE = "按原文件的默认图层状态显示，关闭的图层仍在 PDF 中。需要去除隐藏内容时，请使用裁剪的仅可见图像副本。"


def _combine_layers(sources):
    # OCGs are identified by indirect references, not names. Expand each
    # source's /BaseState independently before combining the configurations.
    groups = ArrayObject()
    config = DictionaryObject({NameObject("/BaseState"): NameObject("/ON")})
    intent = None
    for source in sources:
        checkpoint()
        own = source["/OCGs"]
        default = source["/D"]
        base = default.get("/BaseState", "/ON")
        mode = default["/Intent"] if "/Intent" in default else NameObject("/View")
        if base not in ("/OFF", "/ON") or (intent is not None and intent != mode):
            raise LayerError("源文件的图层显示规则不兼容。请先用裁剪生成仅可见图像副本，再进行合并。")
        intent = mode
        groups.extend(own)
        enabled = set(default["/ON"]) if "/ON" in default else set()
        disabled = set(default["/OFF"]) if "/OFF" in default else set()
        for ref in own:
            hidden = ref in disabled or (base == "/OFF" and ref not in enabled)
            config.setdefault(NameObject("/OFF" if hidden else "/ON"), ArrayObject()).append(ref)
        for key in ("/Order", "/RBGroups", "/Locked", "/AS"):
            if key not in default:
                continue
            if key == "/AS":
                # A usage application without a group list means all groups
                # *in this source*, never those of a different document.
                for entry in default[key]:
                    entry.get_object().setdefault(NameObject("/OCGs"), own)
            config.setdefault(NameObject(key), ArrayObject()).extend(default[key])
    config[NameObject("/Intent")] = intent
    return DictionaryObject({NameObject("/OCGs"): groups, NameObject("/D"): config})


def preserve_layers(writer, readers, *, notify=True):
    """Restore the catalog after importing pages, reusing their cloned OCGs."""
    sources = [reader.root_object["/OCProperties"].clone(writer)
               for reader in readers if "/OCProperties" in reader.root_object]
    if not sources:
        return
    writer.pdf_header = max(writer.pdf_header, "%PDF-1.5")
    writer.root_object[NameObject("/OCProperties")] = (
        sources[0] if len(sources) == 1 else _combine_layers(sources))
    if notify:
        warn(_LAYER_NOTE)


def review_layers(writer, offset=0):
    """Index affected result pages without reading layer names or content streams."""
    if "/OCProperties" not in writer.root_object:
        return
    cache = {}
    def has_layers(resources, depth=0):
        if not resources:
            return False
        node = resources.get_object()
        key = id(node)
        if key in cache:
            return cache[key]
        if depth >= 12 or len(cache) >= 10000:
            return True  # conservative for deep or cyclic resource trees
        cache[key] = True
        if "/Properties" in node:
            for prop in node["/Properties"].values():
                if prop.get_object().get("/Type") in ("/OCG", "/OCMD"):
                    return True
        if "/XObject" in node:
            for ref in node["/XObject"].values():
                obj = ref.get_object()
                if "/OC" in obj or has_layers(obj.get("/Resources"), depth+1):
                    return True
        cache[key] = False
        return False
    for number, page in enumerate(writer.pages, offset+1):
        checkpoint()
        try:
            if has_layers(page.get("/Resources")) or ("/Annots" in page and
                    any("/OC" in a.get_object() for a in page["/Annots"])):
                review("layer", number)
        except InterruptedError:
            raise
        except Exception:
            # An advisory scan must not block an otherwise printable document.
            review("layer", number)


def isolate_layer_resources(writer, cell):
    """Keep layer and font/image names in separate namespaces when imposing."""
    resources = cell["/Resources"] if "/Resources" in cell else {}
    if "/Properties" not in resources:
        return
    # merge_transformed_page uses one rename map across *all* resource
    # classes. A font called /F1 can turn /OC /F1 BDC into an unbound
    # property reference on the next sheet cell, making a hidden layer visible.
    names = set(resources["/Properties"])
    categories = ("/Font", "/XObject", "/ExtGState", "/ColorSpace", "/Pattern", "/Shading")
    if "/OC" not in names and all((names | {"/OC"}).isdisjoint(resources[key])
                                   for key in categories if key in resources):
        return
    contents = cell.get_contents()
    if contents is None:
        return
    form = DecodedStreamObject()
    form.set_data(contents.get_data())
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    form[NameObject("/BBox")] = RectangleObject(cell.cropbox)
    form[NameObject("/Resources")] = resources.clone(writer)
    if "/Group" in cell:
        form[NameObject("/Group")] = cell["/Group"].clone(writer)
    ref = writer._add_object(form.flate_encode())
    cell[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Cell"): ref})})
    invocation = DecodedStreamObject()
    invocation.set_data(b"/Cell Do\n")
    cell[NameObject("/Contents")] = invocation


def labels(writer, readers, order, mode, sources=None, *, prefer_first=False):
    """Freeze custom label strings before reordering changes numeric label runs."""
    if mode == "renumber":
        writer.root_object.pop("/PageLabels", None)
        return
    if not any("/PageLabels" in r.root_object for r in readers):
        return
    if sources is None:
        sources = [r.page_labels for r in readers]
    # A replacement may precede a retained page with the very same label.
    # Allocate the suffix to the incoming page, even when it comes first.
    reserved = {sources[0][key[1]] for key in order if key and key[0] == 0} if prefer_first else set()
    repeats = Counter(order)
    parts = Counter()
    suffixes = {}
    used = set()
    nums = ArrayObject()
    for i, key in enumerate(order):
        checkpoint()
        parts[key] += 1
        if key is None:
            label = f"空白-{parts[key]}"
        else:
            doc, index = key
            label = sources[doc][index]
            if repeats[key] > 1:
                label += f"-{parts[key]}"
        incoming = bool(reserved and key and key[0] != 0)
        suffix = suffixes.get((label, incoming), 1)
        unique = label if suffix == 1 else f"{label} ({suffix})"
        while unique in used or (incoming and unique in reserved):
            suffix += 1
            unique = f"{label} ({suffix})"
        suffixes[label, incoming] = suffix + 1
        used.add(unique)
        nums.extend((NumberObject(i), DictionaryObject({NameObject("/P"): TextStringObject(unique)})))
    writer.root_object[NameObject("/PageLabels")] = DictionaryObject({NameObject("/Nums"): nums})


def _annotations(page):
    for ref in page.annotations or ():
        obj = ref.get_object()
        if isinstance(obj, DictionaryObject):
            yield obj


def _jump(obj):
    if "/Dest" in obj:
        return obj, "/Dest"
    if "/A" in obj:
        action = obj["/A"]
        if isinstance(action, dict) and action.get("/S") == "/GoTo" and "/D" in action:
            return action, "/D"
    return None, None


def _names(readers):
    """Choose unique keys even when a source already has a prefixed name."""
    used = set()
    for doc, reader in enumerate(readers):
        names = {}
        for old in reader.named_destinations:
            new = str(old)
            while new in used:
                new = f"file{doc + 1}.{new}"
            names[old] = new
            used.add(new)
        yield names


def _name(mapping, key):
    if key in mapping:
        return key
    return key[1:] if key.startswith("/") else "/" + key


def isolate_names(readers):
    # pypdf imports destinations by title, but resolves them by the original
    # dictionary keys. Keep the keys and pin page-index targets before merging.
    for reader, names in zip(readers, _names(readers), strict=True):
        for key, dest in reader.named_destinations.items():
            dest[NameObject("/Title")] = TextStringObject(names[key])
            index = dest.get("/Page")
            if isinstance(index, int) and 0 <= index < len(reader.pages):
                dest[NameObject("/Page")] = reader.pages[index].indirect_reference
        _pin_outline_targets(reader)
        seen = {}
        for page in reader.pages:
            checkpoint()
            drop = set()
            for obj in _annotations(page):
                container, key = _jump(obj)
                if container is None or not isinstance(container[key], str):
                    continue
                if id(container) not in seen:
                    old = _name(names, container[key])
                    seen[id(container)] = old in names
                    if old in names:
                        container[NameObject(key)] = TextStringObject(names[old])
                if not seen[id(container)] and obj.get("/Subtype") == "/Link":
                    # Broken links must never bind to an identically named
                    # destination of a different document during append().
                    drop.add(id(obj))
            if drop:
                page.annotations = ArrayObject(r for r in page.annotations if id(r.get_object()) not in drop)
                warn("已移除原文档中无法解析的命名跳转，防止错误跳到另一份文件。")


class _Targets:
    def __init__(self, reader):
        self.ids = {page.indirect_reference.idnum: i for i, page in enumerate(reader.pages)}
        self.names = reader.named_destinations

    def resolve(self, raw):
        if isinstance(raw, str):
            dest = self.names.get(_name(self.names, raw))
            raw = dest.dest_array if dest else None
        if isinstance(raw, dict) and "/D" in raw:
            raw = raw["/D"]
        if not isinstance(raw, list) or len(raw) < 2:
            return None, None
        ref = raw[0]
        index = int(ref) if isinstance(ref, int) else self.ids.get(getattr(ref, "idnum", None))
        return index, raw


@contextmanager
def split_navigation(reader, count):
    """Limit pypdf's per-part bookmark and name scans to relevant targets.

    The reader belongs to this request. Keep its identity for indirect
    references, widgets and articles, and restore the catalog and cached
    destination dictionary even if an import is cancelled.
    """
    root = reader.root_object
    original = root.get("/Outlines")
    names = reader.named_destinations
    if count < 2 or (original is None and not names):
        yield lambda batch: None
        return

    targets = _Targets(reader)
    names_by_page = defaultdict(list)
    for name, dest in names.items():
        checkpoint()
        page, _ = targets.resolve(dest.dest_array)
        names_by_page[page].append((name, dest))

    # A retained child needs its ancestors even when the parent points
    # outside the part. Keep source order independent of output page order.
    nodes = []
    by_page = defaultdict(list)

    def index_outline(items, parent=None):
        previous = parent
        for entry in items:
            checkpoint()
            if isinstance(entry, list):
                index_outline(entry, previous)
                continue
            page, _ = targets.resolve(entry.dest_array)
            previous = len(nodes)
            nodes.append((parent, entry.node))
            by_page[page].append(previous)

    if original is not None:
        index_outline(reader.outline)

    def select(batch):
        names.clear()
        included = set()
        for page in batch:
            checkpoint()
            names.update(names_by_page.get(page, ()))
            for index in by_page.get(page, ()):
                while index is not None and index not in included:
                    included.add(index)
                    index = nodes[index][0]
        if original is None:
            return
        # Only /First and /Next are traversed by PdfWriter.append. Never
        # relink original nodes or copy the potentially large page data.
        tree = {None: DictionaryObject()}
        last = {}
        for index in sorted(included):
            checkpoint()
            parent, source = nodes[index]
            node = tree[index] = DictionaryObject(source)
            node.pop("/First", None)
            node.pop("/Next", None)
            if parent in last:
                last[parent][NameObject("/Next")] = node
            else:
                tree[parent][NameObject("/First")] = node
            last[parent] = node
        root[NameObject("/Outlines")] = tree[None]

    all_names = names.copy()
    try:
        yield select
    finally:
        names.clear()
        names.update(all_names)
        if original is not None:
            root[NameObject("/Outlines")] = original


def _point(raw):
    """An explicit location wins over the fallback for whole-page links."""
    if raw[1] == "/XYZ" and len(raw) >= 4:
        return tuple(float(v) if isinstance(v, (int, float)) else None for v in raw[2:4])
    if raw[1] == "/FitR" and len(raw) >= 6:
        return ((float(raw[2]) + float(raw[4])) / 2, (float(raw[3]) + float(raw[5])) / 2)
    if len(raw) >= 3 and isinstance(raw[2], (int, float)):
        if raw[1] in ("/FitH", "/FitBH"):
            return None, float(raw[2])
        if raw[1] in ("/FitV", "/FitBV"):
            return float(raw[2]), None
    return None, None


def _outline_items(outline):
    for entry in outline:
        if isinstance(entry, list):
            yield from _outline_items(entry)
        else:
            yield entry


def _pin_outline_targets(reader):
    # An outline action is cloned verbatim by pypdf. Leaving its original
    # destination name here could redirect the bookmark into another source.
    targets = _Targets(reader)
    for entry in _outline_items(reader.outline):
        container, key = _jump(entry.node)
        if container is None:
            continue
        target = container[key]
        index, raw = targets.resolve(target)
        if index is None or not 0 <= index < len(reader.pages):
            continue
        if not isinstance(target, str) and not isinstance(raw[0], int):
            continue
        if key == "/D":
            # An action may also be shared with an annotation.
            container = DictionaryObject(container)
            entry.node[NameObject("/A")] = container
        container[NameObject(key)] = ArrayObject([reader.pages[index].indirect_reference, *raw[1:]])


def impact(reader, groups, mode, tile=None):
    """Predict cuts across output boundaries without copying document data."""
    targets = _Targets(reader)
    memberships = defaultdict(set)
    for n, group in enumerate(groups):
        for i in group:
            memberships[i].add(n)
    removed = set(range(len(reader.pages))) - memberships.keys()
    widgets = 0
    links = {}
    link_count = 0
    ambiguous = False
    for i, page in enumerate(reader.pages):
        checkpoint()
        for obj in _annotations(page):
            checkpoint()
            if i in removed:
                widgets += obj.get("/Subtype") == "/Widget"
                continue
            container, key = _jump(obj)
            if container is None:
                continue
            target, raw = targets.resolve(container[key])
            if not memberships[i].issubset(memberships.get(target, set())):
                link_count += 1
                if len(links) < 8:
                    links[i, target] = None
            elif tile and target in tile[0] and None in _point(raw):
                ambiguous = True
    notes = [_LAYER_NOTE] if "/OCProperties" in reader.root_object else []
    if links:
        for i, target in links:
            if len(notes) >= 8:
                break
            message = f"第 {target + 1} 页不在同一输出文件" if target is not None else "目标无法解析"
            notes.append(f"第 {i + 1} 页有内链将移除，{message}。")
        if link_count > 8:
            notes.append(f"受影响的内部链接共 {link_count} 条。")
    if widgets:
        notes.append(f"未保留的页面含 {widgets} 个表单控件，请确认相应内容无需导出。")
    if removed or tile:
        dropped = 0
        for entry in _outline_items(reader.outline):
            checkpoint()
            target, raw = targets.resolve(entry.dest_array)
            if target in removed:
                dropped += 1
            if tile and target in tile[0] and None in _point(raw):
                ambiguous = True
        if dropped:
            notes.append(f"{dropped} 个书签指向未保留的页面，输出中将失去该跳转。")
    if ambiguous:
        which = "首" if tile[1] == "first" else "末"
        notes.append(f"分割后优先按原坐标定位，缺少完整坐标的链接和书签默认跳到匹配的{which}片。")
    if "/PageLabels" in reader.root_object:
        if mode == "renumber":
            notes.append("将移除原自定义页标签，按输出顺序连续编号。")
        elif removed:
            notes.append(f"将移除未保留的 {len(removed)} 个页面的标签，其他原页标签随正文保留。")
    return notes


def _rect(rect, transform):
    x1, y1 = transform.apply_on(rect[:2])
    x2, y2 = transform.apply_on(rect[2:])
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _intersect(a, b):
    box = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return box if box[0] < box[2] and box[1] < box[3] else None


def _area(rect):
    return (rect[2] - rect[0]) * (rect[3] - rect[1])


def crossing_cuts(page, index, view, xs, ys):
    """Return only line locations and counts, never field names or values."""
    width, height = view.size
    transform = view.transform()
    counts = Counter()
    for obj in _annotations(page):
        if obj.get("/Subtype") != "/Widget" or "/Rect" not in obj or len(obj["/Rect"]) != 4:
            continue
        bounds = _intersect(_rect(obj["/Rect"], transform), (0, 0, width, height))
        if not bounds:
            continue
        left, bottom, right, top = bounds
        for position in xs[1:-1]:
            if left < width * position < right:
                counts["x", position] += 1
        for position in ys[1:-1]:
            if bottom < height * (1 - position) < top:
                counts["y", position] += 1
    return [{"page": index + 1, "axis": axis, "position": position, "count": count}
            for (axis, position), count in counts.items()]


def _pairs(coords, transform):
    return ArrayObject(v for i in range(0, len(coords) - 1, 2)
                       for v in transform.apply_on(coords[i:i + 2], True))


def _geometry(obj, transform):
    # /Rect and appearance streams alone do not move highlighter quads,
    # polylines or ink strokes when viewers regenerate an appearance.
    for key in ("/QuadPoints", "/Vertices", "/L", "/CL"):
        if key in obj:
            obj[NameObject(key)] = _pairs(obj[key], transform)
    for key in ("/InkList", "/Path"):
        if key in obj:
            obj[NameObject(key)] = ArrayObject(_pairs(path.get_object(), transform) for path in obj[key])
    factor = hypot(*transform.ctm[:2])
    if "/BS" in obj and isinstance(obj["/BS"], dict) and "/W" in obj["/BS"]:
        style = DictionaryObject(obj["/BS"])
        style[NameObject("/W")] = FloatObject(float(style["/W"]) * factor)
        obj[NameObject("/BS")] = style
    if "/Border" in obj and len(obj["/Border"]) >= 3:
        border = ArrayObject(obj["/Border"])
        border[:3] = [FloatObject(float(v) * factor) for v in border[:3]]
        obj[NameObject("/Border")] = border
    if "/RD" in obj and len(obj["/RD"]) == 4:
        obj[NameObject("/RD")] = ArrayObject(FloatObject(float(v) * factor) for v in obj["/RD"])


def scale_page(page, factor):
    page.scale_by(factor)
    transform = Transformation().scale(factor)
    for annotation in _annotations(page):
        _geometry(annotation, transform)
        # An axis-aligned uniform scale needs only the new /Rect for /AP.
        # Changing its shared stream could also affect an unscaled page.


def _destinations(writer):
    for page in writer.pages:
        checkpoint()
        for obj in _annotations(page):
            holder, key = _jump(obj)
            if holder is not None:
                yield holder[key]
    root = writer.root_object
    if "/OpenAction" in root:
        yield root["/OpenAction"]
    if "/Dests" in root:
        yield from root["/Dests"].values()
    if "/Names" in root and "/Dests" in root["/Names"]:
        stack = [root["/Names"]["/Dests"]]
        visited = set()
        while stack:
            node = stack.pop().get_object()
            if not isinstance(node, dict) or id(node) in visited:
                continue
            visited.add(id(node))
            if "/Kids" in node:
                stack.extend(node["/Kids"])
            if "/Names" in node:
                yield from node["/Names"][1::2]
    if "/Outlines" in root:
        stack = [root["/Outlines"]]
        visited = set()
        while stack:
            node = stack.pop()
            if not isinstance(node, dict) or id(node) in visited:
                continue
            visited.add(id(node))
            holder, key = _jump(node)
            if holder is not None:
                yield holder[key]
            stack.extend(node[k] for k in ("/Next", "/First") if k in node)


def scale_targets(writer, factors):
    """Scale the destination coordinates by the target's scale, not the source's."""
    seen = set()
    counts = {"/XYZ": 2, "/FitR": 4, "/FitH": 1, "/FitBH": 1, "/FitV": 1, "/FitBV": 1}
    for ref in _destinations(writer):
        dest = ref.get_object()
        if isinstance(dest, dict) and "/D" in dest:
            dest = dest["/D"]
        if not isinstance(dest, list) or len(dest) < 2 or id(dest) in seen:
            continue
        seen.add(id(dest))
        factor = factors.get(getattr(dest[0], "idnum", None))
        if factor is None:
            continue
        for i in range(2, min(len(dest), 2 + counts.get(dest[1], 0))):
            if isinstance(dest[i], (int, float)):
                dest[i] = FloatObject(float(dest[i]) * factor)


@dataclass(frozen=True)
class Placement:
    page: PageObject
    bounds: tuple
    transform: Transformation | None = None


def _match(parts, raw, fallback):
    if len(parts) == 1:
        return parts[0]
    x, y = _point(raw)
    candidates = [part for part in parts
                  if (x is None or part.bounds[0] <= x <= part.bounds[2])
                  and (y is None or part.bounds[1] <= y <= part.bounds[3])]
    return (candidates or parts)[-1 if fallback == "last" else 0]


def _map_destination(targets, placements, raw, fallback):
    index, dest = targets.resolve(raw)
    parts = placements.get(index)
    if not parts:
        return None
    part = _match(parts, dest, fallback)
    transform = part.transform
    output = part.page.indirect_reference
    if transform is None:
        return ArrayObject([output, *dest[1:]])
    # A whole-page jump should show the original page's cell, not the
    # entire sheet. Preserve explicit coordinates inside that cell.
    x, y = _point(dest)
    if dest[1] == "/XYZ" and x is not None and y is not None:
        x = min(max(x, part.bounds[0]), part.bounds[2])
        y = min(max(y, part.bounds[1]), part.bounds[3])
        return ArrayObject([output, NameObject("/XYZ"), *transform.apply_on((x, y), True),
                            FloatObject(0)])
    bounds = part.bounds
    if dest[1] == "/FitR" and len(dest) >= 6:
        bounds = _intersect(bounds, dest[2:6]) or bounds
    return ArrayObject([output, NameObject("/FitR"), *RectangleObject(_rect(bounds, transform))])


def _copy_outline(writer, items, resolve, parent=None):
    previous = parent
    for item in items:
        if isinstance(item, list):
            _copy_outline(writer, item, resolve, previous)
            continue
        dest = resolve(item.dest_array)
        if dest is None:
            previous = parent
            continue
        flags = item.get("/F", 0)
        previous = writer.add_outline_item(
            item.title, dest[0], parent=parent, fit=Fit(dest[1], dest[2:]),
            color=item.get("/C"), bold=bool(flags & 2), italic=bool(flags & 1),
            is_open=item.get("/Count", 0) >= 0,
        )


def _widget(obj, original, prefix):
    # Parent fields may own the value and type while their kids own /Rect.
    # Copy inherited values without pulling in sibling widgets on other pages.
    parent = original
    names, seen = [], set()
    while isinstance(parent, dict) and id(parent) not in seen:
        seen.add(id(parent))
        if "/T" in parent:
            names.append(str(parent["/T"]))
        for key in ("/FT", "/V", "/DV", "/Ff", "/DA", "/Q", "/Opt", "/MaxLen"):
            if key in parent and key not in obj:
                obj[NameObject(key)] = parent.raw_get(key)
        parent = parent["/Parent"] if "/Parent" in parent else None
    if names:
        obj[NameObject("/T")] = TextStringObject(prefix + "_".join(reversed(names)))
        if prefix:
            obj.pop("/TM", None)


def _clip_layer(part, annotations, reader):
    """Paint only visible portions of crossing marks on a transparent layer.

    Shrinking /Rect to the crop intersection would squeeze the hidden part
    back into view. A separate clipped layer also keeps the body searchable.
    """
    # Restrict the bitmap to affected marks. A short money field must not
    # need a full page bitmap, especially on large-format drawings.
    rects = [_intersect(_rect(obj["/Rect"], Transformation()), part.bounds) for obj in annotations]
    x0, y0, x1, y1 = (op(r[i] for r in rects) for i, op in enumerate((min, min, max, max)))
    width, height = x1 - x0, y1 - y0
    writer = PdfWriter()
    page = writer.add_blank_page(width, height)
    page.mediabox = RectangleObject((x0, y0, x1, y1))
    for obj in annotations:
        writer.add_annotation(page, obj.clone(writer))
    writer.reattach_fields(page)
    preserve_layers(writer, [reader], notify=False)
    source = BytesIO()
    writer.write(source)
    scale = min(3, 3072 / max(width, height))
    overlay = BytesIO()
    with pdfium_document(source.getvalue(), forms=True) as (doc, _):
        with _pdfium_lock, closing(doc[0]) as p:
            img = bitmap_image(p.render(scale=scale, draw_annots=True, fill_color=(0, 0, 0, 0)))
    with img:
        canvas = Canvas(overlay, pagesize=(width, height), pageCompression=1)
        canvas.drawImage(ImageReader(img), 0, 0, width, height, mask="auto")
        canvas.showPage()
        canvas.save()
    transform = Transformation().translate(x0, y0)
    if part.transform:
        transform = transform.transform(part.transform)
    elif (contents := part.page.get_contents()) is not None:
        # Tiled pages share their source stream. Merge on a private copy,
        # or replacing /Contents will also change the other tiles.
        part.page[NameObject("/Contents")] = contents
    part.page.merge_transformed_page(PdfReader(overlay).pages[0], transform)
    if part.transform:
        warn("有批注或表单跨越可见边界，仅保留其可见画面，不能再单独编辑。")


def _widget_owner(field, rect, hits):
    """Keep a single live field at its text alignment anchor on the original page."""
    x0, y0, x1, y1 = rect
    align = field.get("/Q", 0) if field.get("/FT") == "/Tx" else 1
    x = {0: x0, 2: x1}.get(align, (x0 + x1) / 2)
    y = (y0 + y1) / 2

    def priority(pair):
        left, bottom, right, top = pair[1]
        return left <= x <= right and bottom <= y <= top, _area(pair[1])

    return max(hits, key=priority)[0]


def _place_annotations(writer, reader, source, parts, resolve, prefix):
    crossing = defaultdict(list)
    for obj in _annotations(source):
        checkpoint()
        if "/Rect" not in obj or len(obj["/Rect"]) != 4 or not all(map(isfinite, obj["/Rect"])):
            warn("有批注缺少有效边界，未复制到排版结果。")
            continue
        rect = _rect(obj["/Rect"], Transformation())
        hits = [(part, hit) for part in parts if (hit := _intersect(rect, part.bounds))]
        if not hits:
            warn("可见范围外的批注或控件已排除，请复核页面边界。")
            continue
        subtype = obj.get("/Subtype")
        container, key = _jump(obj)
        destination = None
        if container is not None:
            destination = resolve(container[key])
            if destination is None:
                warn("目标未保留或无法定位的内部链接已移除。")
                continue
        skip = {"/P", "/Parent", "/StructParent", "/Popup", "/IRT", "/Dest"}
        if destination is not None:
            skip.add("/A")
        src = DictionaryObject({k: v for k, v in obj.items() if k not in skip})
        if subtype == "/Widget":
            _widget(src, obj, prefix)
            if len(hits) > 1:
                # The owner's original /Rect and /AP are clipped by its
                # MediaBox. The other sheets get just their share of the
                # appearance, never another copy of the field's /V.
                owner = _widget_owner(src, rect, hits)
                for part, _ in hits:
                    if part is not owner:
                        crossing[id(part)].append(src)
                hits = [(part, hit) for part, hit in hits if part is owner]
                warn("控件跨越分割线，仅在一个分片保留可编辑字段。其他分片保留静态画面，修改金额后请重新分割。")
        for part, hit in hits:
            transform = part.transform
            if transform and rect != hit and subtype != "/Link":
                crossing[id(part)].append(src)
                continue
            copy = src.clone(writer, force_duplicate=True)
            if destination is not None:
                copy[NameObject("/Dest")] = destination
            box = hit if subtype == "/Link" else rect
            if transform:
                box = _rect(box, transform)
                _geometry(copy, transform)
                transform_annotation_appearance(copy, transform)
            if subtype == "/Link" and rect != hit:
                copy.pop("/QuadPoints", None)
            copy[NameObject("/Rect")] = RectangleObject(box)
            writer.add_annotation(part.page, copy)
    for part in parts:
        if id(part) in crossing:
            checkpoint()
            _clip_layer(part, crossing[id(part)], reader)


def relocate(writer, readers, mapping, fallback="first"):
    """Build references only after all target pages and cells exist."""
    for doc, (reader, names) in enumerate(zip(readers, _names(readers), strict=True)):
        checkpoint()
        targets = _Targets(reader)
        placements = mapping.get(doc, {})

        def resolve(raw):
            return _map_destination(targets, placements, raw, fallback)

        for name, destination in targets.names.items():
            mapped = resolve(destination.dest_array)
            if mapped:
                writer.add_named_destination_array(TextStringObject(names[name]), mapped)
        _copy_outline(writer, reader.outline, resolve)
        prefix = f"file{doc + 1}_" if len(readers) > 1 else ""
        for index, parts in placements.items():
            _place_annotations(writer, reader, reader.pages[index], parts, resolve, prefix)

