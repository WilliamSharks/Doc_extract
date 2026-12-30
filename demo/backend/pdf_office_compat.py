"""Compatibility adjustments for generated Office files only."""
from zipfile import ZIP_DEFLATED, ZipFile

from backend.pdf_tool_common import checkpoint


# SpreadsheetML sequence accepted by the Microsoft Open XML validator.
_FONT_ORDER = {name: i for i, name in enumerate((
    "b", "i", "strike", "condense", "extend", "outline", "shadow", "u",
    "vertAlign", "sz", "color", "name", "family", "charset", "scheme",
))}
_SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class _ExcelPackage(ZipFile):
    """Adjust small generated XML parts during serialization, without rezipping media."""

    def writestr(self, zinfo_or_arcname, data, *args, **kwargs):
        from lxml import etree

        name = getattr(zinfo_or_arcname, "filename", zinfo_or_arcname)
        if name == "xl/styles.xml":
            styles = etree.fromstring(data)
            for font in styles.iter(_SHEET + "font"):
                font[:] = sorted(font, key=lambda node: _FONT_ORDER.get(
                    node.tag.removeprefix(_SHEET), len(_FONT_ORDER)))
            data = etree.tostring(styles, encoding="UTF-8")
        elif name.startswith("xl/comments/comment") and name.endswith(".xml"):
            # Legacy comment drawing anchors live in the VML part. Do not
            # emit openpyxl's redundant unqualified zero shape ID.
            comments = etree.fromstring(data)
            for comment in comments.iter(_SHEET + "comment"):
                if comment.get("shapeId") == "0":
                    del comment.attrib["shapeId"]
            data = etree.tostring(comments, encoding="UTF-8")
        return super().writestr(zinfo_or_arcname, data, *args, **kwargs)


def save_excel(book, stream):
    from openpyxl.writer.excel import ExcelWriter

    for sheet in book:
        checkpoint()
        # Default Excel pagination otherwise separates the last columns of
        # a landscape report. Allow taller data to span pages vertically.
        widths = sum(column.width for column in sheet.column_dimensions.values())
        image_width = max((im.width for im in sheet._images), default=0)
        landscape = widths > 91 or image_width > 640
        sheet.page_setup.orientation = (sheet.ORIENTATION_LANDSCAPE if landscape else
                                        sheet.ORIENTATION_PORTRAIT)
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        # Do not reduce very wide, multi-panel worksheets to illegible type.
        sheet.page_setup.fitToWidth = max(1, round(widths / 165))
        sheet.page_setup.fitToHeight = 0
        sheet.page_margins.left = sheet.page_margins.right = .35
        sheet.page_margins.top = sheet.page_margins.bottom = .5
    with _ExcelPackage(stream, "w", ZIP_DEFLATED) as archive:
        ExcelWriter(book, archive).save()


def slide_grid(table, block):
    """Keep the outside edge of each merged cell free of interior dividers."""
    from pptx.oxml.xmlchemy import OxmlElement

    spans = {(r, c): (top, left, bottom, right)
             for top, left, bottom, right in block.merges
             for r in range(top, bottom+1) for c in range(left, right+1)}
    for r, row in enumerate(table.rows):
        checkpoint()
        for c, cell in enumerate(row.cells):
            top, left, bottom, right = spans.get((r, c), (r, c, r, c))
            props = cell._tc.get_or_add_tcPr()
            # PowerPoint uses the anchor's outline for the whole merged
            # rectangle. Other readers can also consult the spanned cells.
            anchor = (r, c) == (top, left)
            for i, (tag, visible) in enumerate((("lnL", c == left), ("lnR", c == right),
                                                ("lnT", r == top), ("lnB", r == bottom))):
                line = OxmlElement("a:" + tag)
                line.set("w", "9525")
                if anchor or visible:
                    solid = OxmlElement("a:solidFill")
                    color = OxmlElement("a:srgbClr")
                    color.set("val", block.rule_color)
                    solid.append(color)
                    line.append(solid)
                else:
                    line.append(OxmlElement("a:noFill"))
                props.insert(i, line)


def prepare_slides(presentation):
    # Remove the obsolete smart-tag flag from python-pptx's bundled templates.
    # Work on this presentation alone and leave content and user text intact.
    for part in presentation.part.package.iter_parts():
        if str(part.partname).startswith(("/ppt/slideLayouts/", "/ppt/slideMasters/", "/ppt/notesMasters/")):
            for element in part._element.iter():
                element.attrib.pop("smtClean", None)


def set_east_asian_font(run, face):
    from pptx.oxml.xmlchemy import OxmlElement

    props = run._r.get_or_add_rPr()
    east = OxmlElement("a:ea")
    east.set("typeface", "Microsoft YaHei" if face in ("Arial", "Calibri", "Times New Roman") else face)
    props.append(east)
