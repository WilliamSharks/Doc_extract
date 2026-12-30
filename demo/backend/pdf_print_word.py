"""Print-only visibility and page layout for the built-in DOCX renderer."""
from docx.oxml.ns import qn

from backend.pdf_tool_common import checkpoint, warn


def _enabled(prop):
    return prop is not None and prop.get(qn("w:val"), "1").lower() not in ("0", "false", "off", "no")


def _vanish(props):
    if props is not None:
        for name in ("vanish", "webHidden", "specVanish"):
            setting = props.find(qn("w:" + name))
            if setting is not None:
                return _enabled(setting)
    return None


def remove_hidden(doc):
    """Resolve style inheritance before reading text, hyperlinks, tables or drawings."""
    styles = doc.styles.element
    default = _vanish(styles.find("{*}docDefaults/{*}rPrDefault/{*}rPr"))
    table = {s.get(qn("w:styleId")): s for s in styles.findall(qn("w:style"))}
    defaults = {s.get(qn("w:type")): name for name, s in table.items()
                if s.get(qn("w:default")) in ("1", "true")}
    resolved = {}

    def style(props, attribute, kind):
        node = props.find(qn("w:" + attribute)) if props is not None else None
        name = node.get(qn("w:val")) if node is not None else defaults.get(kind)
        if name in resolved:
            return resolved[name]
        current, seen, hidden = name, set(), None
        while current in table and current not in seen:
            seen.add(current)
            entry = table[current]
            hidden = _vanish(entry.find(qn("w:rPr")))
            if hidden is not None:
                break
            base = entry.find(qn("w:basedOn"))
            current = base.get(qn("w:val")) if base is not None else None
        resolved[name] = hidden
        return hidden

    removed = 0
    parts = [doc.element]
    parts.extend(part.element for part in doc.part.related_parts.values()
                 if part.content_type.endswith((".header+xml", ".footer+xml")))
    for root in parts:
        for row in list(root.iter(qn("w:tr"))):
            if _enabled(row.find("{*}trPr/{*}hidden")):
                row.getparent().remove(row)
                removed += 1
        for n, p in enumerate(root.iter(qn("w:p"))):
            if n % 200 == 0:
                checkpoint()
            inherited = style(p.find(qn("w:pPr")), "pStyle", "paragraph")
            for run in list(p.iter(qn("w:r"))):
                props = run.find(qn("w:rPr"))
                hidden = _vanish(props)
                if hidden is None:
                    hidden = style(props, "rStyle", "character")
                if hidden is None:
                    hidden = inherited if inherited is not None else default
                if hidden:
                    run.getparent().remove(run)
                    removed += 1
    if removed:
        warn(f"简化排版已跳过 {removed} 处隐藏内容。请核对原件的打印范围。")


def setup_section(doc, section, out, *, first):
    from backend.pdf_office import _Problem
    from reportlab.lib.pagesizes import A4

    w = section.page_width.pt if section.page_width else A4[0]
    h = section.page_height.pt if section.page_height else A4[1]
    if not (100 <= w <= 5000 and 100 <= h <= 5000):
        raise _Problem("分节纸张尺寸超出简化排版范围，请使用本机高保真引擎。")
    initial = out.canvas.getPageNumber() + (0 if first else 1)

    def decorate():
        page = out.canvas.getPageNumber()
        out.w, out.h = w, h
        out.canvas.setPageSize((w, h))
        out.width = w - 2*out.margin
        out.top = out.y = h - out.margin
        variant = ("first_page_" if page == initial and section.different_first_page_header_footer
                   else "even_page_" if not page % 2 and doc.settings.odd_and_even_pages_header_footer else "")
        for kind, y in (("header", h-29), ("footer", 6)):
            content = getattr(section, variant + kind)
            lines = [p.text for p in content.paragraphs if p.text.strip()]
            for table in content.tables:
                lines.extend("    ".join(row) for row in _rows(table))
            if lines:
                out.textbox("  ".join(lines), (out.margin, y, out.width, 25), 9)

    out.start_page = decorate
    if first:
        decorate()
    else:
        out.new_page()


def _rows(table):
    """Merged Word cells refer to the same element in each covered grid position."""
    seen = set()
    for row in table.rows:
        cells = []
        for cell in row.cells:
            cells.append("" if cell._tc in seen else cell.text)
            seen.add(cell._tc)
        yield cells


def grid(table, out):
    from backend.pdf_office import _Problem, _LIMIT
    if len(table.rows) * len(table.columns) > 50000:
        raise _Problem(_LIMIT)
    repeat = 0
    for row in table.rows:
        if not _enabled(row._tr.find("{*}trPr/{*}tblHeader")):
            break
        repeat += 1
    out.grid(list(_rows(table)), repeat=repeat)


def picture_bounds(blip, page_height):
    anchor = next(blip.iterancestors(qn("wp:anchor")), None)
    if anchor is None:
        return None
    extent = anchor.find(qn("wp:extent"))
    if extent is None:
        return None
    coords = []
    for axis in ("H", "V"):
        position = anchor.find(qn("wp:position" + axis))
        if position is None or position.get("relativeFrom") != "page":
            return None
        offset = position.findtext(qn("wp:posOffset"))
        if offset is None:
            return None
        coords.append(int(offset) / 12700)
    width, height = int(extent.get("cx")) / 12700, int(extent.get("cy")) / 12700
    return coords[0], page_height - coords[1] - height, width, height

