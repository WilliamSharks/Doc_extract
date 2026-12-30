"""Build a local, printable copy of ordered slides without opening embedded workbooks."""
from io import BytesIO
from decimal import Decimal, ROUND_HALF_UP, localcontext
import math
import posixpath
import re
from zipfile import ZipFile, ZIP_DEFLATED

from lxml import etree

from backend.pdf_tool_common import checkpoint, warn
from backend.pdf_office_import import _Problem, _xml, _MAX

_CHART_COLORS = ("2164A5", "E26E36", "22846B", "865DAF", "B24C73", "51768D")


def _flag(node, name, default=False):
    element = node.find("{*}" + name) if node is not None else None
    return default if element is None else element.get("val", "1").lower() in ("1", "true", "on")


def _chart_number(value, code):
    """Render the visible numeric units. An unknown format must not expose unformatted data."""
    if not code or code.casefold() == "general":
        return str(int(value)) if value.is_integer() else str(value)
    sections = code.split(";")
    index = 1 if value < 0 else 2 if value == 0 else 0
    explicit = index < len(sections)
    pattern = sections[index] if explicit else sections[0]
    if not pattern:
        return ""
    match = re.fullmatch(r'(\(?["¥￥$€£ ]*)(#,##)?0(?:\.(0{0,12}#{0,12}))?(,{0,4})(%?)(\)?)', pattern)
    if not match:
        raise ValueError
    prefix, grouping, digits, commas, percent, suffix = match.groups()
    digits = digits or ""
    with localcontext() as ctx:
        ctx.rounding = ROUND_HALF_UP
        scaled = Decimal(str(abs(value) if explicit else value)).scaleb((2 if percent else 0) - 3*len(commas))
        number = format(scaled, ("," if grouping else "") + f".{len(digits)}f")
    if "#" in digits:
        whole, fraction = number.split(".")
        fraction = fraction.rstrip("0").ljust(digits.count("0"), "0")
        number = whole + ("." + fraction if fraction else "")
    return prefix.replace('"', "") + number + percent + suffix


def _label(plot, series, index, value, category, name):
    """Resolve explicit point, series and plot overrides, never infer labels from a cache."""
    layers = []
    for parent in (plot, series):
        labels = parent.find("{*}dLbls")
        if labels is None:
            continue
        layers.append(labels)
        for point in labels.findall("{*}dLbl"):
            idx = point.find("{*}idx")
            if idx is not None and int(idx.get("val")) == index:
                layers.append(point)
    options = {}
    code = series.findtext("{*}val/*/{*}numCache/{*}formatCode", "General")
    for layer in layers:
        if _flag(layer, "delete"):
            return ""
        custom = layer.find("{*}tx")
        if custom is not None:
            return "".join(n.text or "" for n in custom.iter("{*}t"))
        for key in ("showVal", "showCatName", "showSerName"):
            options[key] = _flag(layer, key, options.get(key, False))
        fmt = layer.find("{*}numFmt")
        if fmt is not None and fmt.get("sourceLinked", "0").lower() in ("false", "0", "off"):
            code = fmt.get("formatCode", code)
    parts = []
    if options.get("showSerName") and name:
        parts.append(name)
    if options.get("showCatName"):
        parts.append(category)
    if options.get("showVal"):
        parts.append(_chart_number(value, code))
    return " · ".join(parts)


def _draw_chart(container, frame):
    """Use only the cached series. Build vector shapes and real text on the private slide."""
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Pt
    from backend.pdf_office import _width

    chart = frame.chart
    line = chart.chart_type in (XL_CHART_TYPE.LINE, XL_CHART_TYPE.LINE_MARKERS)
    if (len(chart.plots) != 1 or not line and chart.chart_type not in
            (XL_CHART_TYPE.COLUMN_CLUSTERED, XL_CHART_TYPE.BAR_CLUSTERED)):
        raise ValueError
    # Never allocate from an arbitrary cached point count or a sparse index.
    root = chart._chartSpace
    if any(not 0 <= int(p.get("val")) <= 100 for p in root.iter("{*}ptCount")):
        raise ValueError
    if any(not 0 <= int(p.get("idx")) < 100 for p in root.iter("{*}pt")):
        raise ValueError
    if any(root.find(".//{*}" + name) is not None for name in
           ("logBase", "trendline", "errBars", "multiLvlStrRef", "ptExplosion")):
        raise ValueError
    columns = line or chart.chart_type == XL_CHART_TYPE.COLUMN_CLUSTERED
    plot = chart.plots[0]._element
    cat_axis = root.find(".//{*}catAx")
    tick = cat_axis.find("{*}tickLblPos") if cat_axis is not None else None
    categories_visible = not _flag(cat_axis, "delete") and (tick is None or tick.get("val") != "none")
    legend = root.find("{*}chart/{*}legend")
    hidden_entries = set()
    if legend is not None:
        for entry in legend.findall("{*}legendEntry"):
            if _flag(entry, "delete"):
                hidden_entries.add(int(entry.find("{*}idx").get("val")))
    categories = [str(c.label) for c in chart.plots[0].categories]
    series = list(chart.series)
    n, m = len(categories), len(series)
    if not (1 <= m <= len(_CHART_COLORS) and 1 <= n * m <= 80):
        raise ValueError
    values = [s.values for s in series]
    if any(len(row) != n or not all(v is not None and math.isfinite(v) for v in row) for row in values):
        raise ValueError
    low = min(0, min(min(row) for row in values))
    high = max(0, max(max(row) for row in values)) or (1 if low == 0 else 0)
    span = high - low
    x0, y0, width, height = [v / 12700 for v in (frame.left, frame.top, frame.width, frame.height)]
    if not (95 <= width <= 5000 and 60 <= height <= 5000 and math.isfinite(span)):
        raise ValueError

    def place(shape):
        frame._element.addprevious(shape._element)
        return shape

    def box(x, y, w, h, color, geometry=MSO_SHAPE.RECTANGLE):
        obj = place(container.add_shape(geometry, Pt(x0+x), Pt(y0+y), Pt(w), Pt(h)))
        obj.fill.solid()
        obj.fill.fore_color.rgb = RGBColor.from_string(color)
        obj.line.fill.background()

    def text(value, x, y, w, h, color="23374B"):
        if not value:
            return
        if len(value) > 150 or min(w, h) < 6:
            raise ValueError
        size = min(12, h * .67, w * .91 / max(1, sum(_width(c) for c in value)))
        if size < 4:
            raise ValueError
        obj = place(container.add_textbox(Pt(x0+x), Pt(y0+y), Pt(w), Pt(h)))
        body = obj.text_frame
        body.word_wrap = False
        body.margin_left = body.margin_right = body.margin_top = body.margin_bottom = 0
        body.vertical_anchor = MSO_ANCHOR.MIDDLE
        p = body.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        run = p.add_run()
        run.text = value
        run.font.size = Pt(size)
        run.font.color.rgb = RGBColor.from_string(color)

    box(0, 0, width, height, "FFFFFF")
    start = 0
    if chart.has_title and chart.chart_title.has_text_frame:
        text(chart.chart_title.text_frame.text, 0, 0, width, 19)
        start += 19
    if legend is not None:
        for j, s in enumerate(series):
            if int(s._element.find("{*}idx").get("val")) not in hidden_entries:
                text(s.name or f"系列 {j+1}", width*j/m, start, width/m, 19, _CHART_COLORS[j])
        start += 20
    if columns:
        base, length, step = height - 37, height - start - 56, width/n
    else:
        base, length, step = width * .22 + 37, width * .78 - 82, (height - start)/n
    if length < 12 or step / m < 8:
        raise ValueError
    origin = base + (low if columns else -low) * length / span
    value_axis = root.find(".//{*}valAx")
    if not _flag(value_axis, "delete"):
        if columns:
            box(0, origin, width, .55, "788D9B")
        else:
            box(origin, start, .55, height - start, "788D9B")
    if line:
        for j, row in enumerate(values):
            for i in range(1, n):
                connector = place(container.add_connector(
                    MSO_CONNECTOR.STRAIGHT, Pt(x0 + step*(i-.5)), Pt(y0 + origin-row[i-1]*length/span),
                    Pt(x0 + step*(i+.5)), Pt(y0 + origin-row[i]*length/span)))
                connector.line.color.rgb = RGBColor.from_string(_CHART_COLORS[j])
                connector.line.width = Pt(2)
    for i, label in enumerate(categories):
        if categories_visible:
            if columns:
                text(label, step*i, height - 19, step, 18)
            else:
                text(label, 0, start+step*i, width*.22, step)
        for j, row in enumerate(values):
            band = step/m
            at = step*i + j*band
            color = _CHART_COLORS[j]
            value = row[i]
            amount = abs(value) * length/span
            display = _label(plot, series[j]._element, i, value, label, series[j].name)
            if line:
                x = step*(i + .5)
                y = origin - value*length/span
                if chart.chart_type == XL_CHART_TYPE.LINE_MARKERS or n == 1:
                    box(x-3, y-3, 6, 6, color, MSO_SHAPE.OVAL)
                text(display, x - step*.5, y - 20 if value >= 0 else y + 3, step, 17)
            elif columns:
                top = origin - amount if value > 0 else origin
                if amount:
                    box(at + band*.12, top, band*.76, amount, color)
                text(display, at, top - 17 if value >= 0 else top + amount, band, 17)
            else:
                left = origin - amount if value < 0 else origin
                if amount:
                    box(left, start+at+band*.12, amount, band*.76, color)
                text(display, left - 39 if value < 0 else left + amount, start+at, 39, band)
    frame._element.getparent().remove(frame._element)


def _flatten_charts(slide, number):
    count = 0
    _drop_hidden_shapes(slide._element)
    for frame in list(slide.shapes):
        if not frame.has_chart:
            continue
        try:
            _draw_chart(slide.shapes, frame)
        except InterruptedError:
            raise
        except Exception:
            raise _Problem(f"第 {number} 张幻灯片的图表类型、数据或排版无法可靠还原，已停止导出。"
                           "请在本地将该图表转为图片后再试。") from None
        count += 1
    if slide._element.find(".//{*}chart") is not None:
        raise _Problem(f"第 {number} 张幻灯片含组合或扩展图表，无法可靠还原。请在本地转为图片后再试。")
    warn(f"第 {number} 张幻灯片 · 按图表缓存重绘 {count} 个柱形、条形或折线图，样式可能不同，请核对标签和数值。")
    return etree.tostring(slide._element, encoding="UTF-8", xml_declaration=True)


def _drop_hidden_shapes(xml):
    """Exclude hidden drawings before replacing a graphic frame with new shapes."""
    removed = False
    for props in list(xml.iter("{*}cNvPr")):
        if props.get("hidden", "").lower() not in ("1", "true", "on"):
            continue
        shape = props.getparent().getparent()
        if etree.QName(shape).localname in {"sp", "pic", "grpSp", "graphicFrame", "cxnSp"}:
            shape.getparent().remove(shape)
            removed = True
    return removed


def printable_slides(data, *, offset=None, visible_only=True):
    """Filter by presentation order, never by slide filename. Retain all masters and layouts."""
    from pptx import Presentation
    manifest = "ppt/presentation.xml"
    temp = BytesIO()
    with ZipFile(BytesIO(data)) as source, ZipFile(temp, "w", ZIP_DEFLATED) as target:
        root = _xml(source.read(manifest))
        listing = root.find("{*}sldIdLst")
        slides = [] if listing is None else listing.findall("{*}sldId")
        if not 1 <= len(slides) <= 500:
            raise _Problem("演示文稿需要包含 1 至 500 张幻灯片。")
        links = _xml(source.read("ppt/_rels/presentation.xml.rels"))
        paths = {r.get("Id"): posixpath.normpath(posixpath.join("ppt", r.get("Target", ""))).lstrip("/")
                 for r in links if r.get("Type", "").endswith("/slide")}
        selected, charts, changes = [], {}, {}
        for i, slide in enumerate(slides):
            checkpoint()
            rid = next((v for k, v in slide.items() if k.endswith("}id")), None)
            path = paths.get(rid)
            if not path or not path.startswith("ppt/"):
                raise _Problem("幻灯片顺序信息缺失，请检查原件。")
            xml = _xml(source.read(path))
            if visible_only and xml.get("show", "1").lower() in ("0", "false", "off", "no"):
                continue
            selected.append(i)
            if _drop_hidden_shapes(xml):
                changes[path] = etree.tostring(xml, encoding="UTF-8", xml_declaration=True)
            if xml.find(".//{*}chart") is not None:
                charts[i] = path
        total = len(selected)
        if not total:
            raise _Problem("演示文稿没有可见幻灯片。")
        if total != len(slides):
            warn(f"已跳过 {len(slides)-total} 张隐藏幻灯片，保留 {total} 张可见页。")
        if offset is not None:
            if type(offset) is not int or not 0 <= offset < total:
                raise _Problem("请检查幻灯片页码。")
            selected = [selected[offset]]
        if len(selected) == len(slides) and not charts and not changes:
            return data, total, selected[0]+1, len(slides)
        deck = None
        for i, slide in enumerate(slides):
            if i not in selected:
                listing.remove(slide)
            elif i in charts:
                if deck is None:
                    deck = Presentation(BytesIO(data))
                changes[charts[i]] = _flatten_charts(deck.slides[i], i+1)
        changes[manifest] = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
        for part in source.infolist():
            checkpoint()
            path = part.filename
            target.writestr(path, changes[path] if path in changes else source.read(part))
            if temp.tell() > _MAX:
                raise _Problem("演示文稿过大，请拆分后重试。")
    return temp.getvalue(), total, selected[0]+1, len(slides)

