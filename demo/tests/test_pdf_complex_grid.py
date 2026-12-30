"""Read back synthetic PDF tables from editable Office documents."""
from io import BytesIO
import unittest

from pypdf import PdfReader, PdfWriter
from reportlab.lib.colors import HexColor
from reportlab.pdfgen.canvas import Canvas


def _finish(c, stream, turn):
    c.save()
    if not turn:
        return stream.getvalue()
    writer = PdfWriter()
    writer.add_page(PdfReader(stream).pages[0]).rotate(turn)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _cell(c, left, top, right, bottom, text, bg="FFFFFF", fg="153453", bold=False):
    c.setFillColor(HexColor("#" + bg))
    c.setStrokeColor(HexColor("#577594"))
    c.rect(left, bottom, right-left, top-bottom, fill=1, stroke=1)
    c.setFillColor(HexColor("#" + fg))
    c.setFont("Helvetica-Bold" if bold else "Helvetica", 11)
    lines = text.split("\n")
    for i, line in enumerate(lines):
        c.drawCentredString((left+right)/2, (top+bottom)/2 - 4 + (len(lines)-1-2*i)*7, line)


def complex_grid(turn=0):
    """Two-level headers, both merge axes, multiline cells and an inset table."""
    stream = BytesIO()
    c = Canvas(stream, pagesize=(660, 380), invariant=True)

    def cell(i, j, text, height=1, width=1, **style):
        _cell(c, 30+j*100, 330-i*40, 30+(j+width)*100, 330-(i+height)*40, text, **style)

    blue = dict(bg="153453", fg="FFFFFF", bold=True)
    cell(0, 0, "Inventory\nOverview", 2, 2, **blue)
    cell(0, 2, "North", width=2, **blue)
    cell(0, 4, "Quality control", width=2, **blue)
    for j, value in enumerate(("Product", "Amount", "Check", "Status"), 2):
        cell(1, j, value, bg="D7E7F4", bold=True)
    cell(2, 0, "Group A", height=3, bg="FEE6B4")
    cell(5, 0, "Group B", height=2, bg="FEE6B4")
    for i, value in enumerate(("Alpha\nLarge", "Beta", "Gamma", "Delta", "Epsilon"), 2):
        cell(i, 1, f"{i:04d}")
        cell(i, 2, value)
        cell(i, 3, f"{i*10}.25")
    # An independent inset table lies strictly inside one merged parent cell.
    cell(2, 4, "", 3, 2)
    for i, (label, result) in enumerate((("Batch", "Flag"), ("X-17", "PASS"), ("Y-28", "HOLD"))):
        for j, value in enumerate((label, result)):
            _cell(c, 440+j*90, 241-i*34, 530+j*90, 207-i*34, value,
                  **(blue if not i else {"bg": "D5F0E4" if i == 1 else "FFF0C9"}))
    cell(5, 4, "Verified\nby QA", 2, 2, bg="D5F0E4")
    return _finish(c, stream, turn)


def adjacent_grids(turn=0):
    """Independent schedules on the same row with different column widths."""
    stream = BytesIO()
    c = Canvas(stream, pagesize=(660, 380), invariant=True)
    for edges, rows in (((30, 110, 290), [("Lot", "Description"), ("001", "Steel\nlarge"), ("002", "Wire")]),
                        ((320, 520, 630), [("Supplier", "Amount"), ("Delta", "23.50"), ("Echo", "96.00")])):
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                _cell(c, edges[j], 330-50*i, edges[j+1], 280-50*i, value,
                      **({} if i else dict(bg="153453", fg="FFFFFF", bold=True)))
    return _finish(c, stream, turn)


def _single_host():
    stream = BytesIO()
    c = Canvas(stream, pagesize=(500, 340), invariant=True)
    for i, row in enumerate((("ID", "Amount", "Count"), ("001", "", "12"), ("002", "10.00", "14"))):
        for j, value in enumerate(row):
            _cell(c, 40+140*j, 300-80*i, 180+140*j, 220-80*i, value)
    for i, row in enumerate((("Code", "Note"), ("10023", "=2+3"))):
        for j, value in enumerate(row):
            _cell(c, 190+60*j, 210-30*i, 250+60*j, 180-30*i, value)
    return _finish(c, stream, 0)


def _convert(action, data):
    from backend import pdf_office as office

    options = dict(conversionMode="editable", inferTypes=True)
    return BytesIO(office.process(action, [("source.pdf", data)], options)[0][1])


def _read(data):
    from openpyxl import load_workbook
    from pptx import Presentation

    x = load_workbook(_convert("pdf-excel", data)).active
    slide = Presentation(_convert("pdf-ppt", data)).slides[0]
    return x, [s for s in slide.shapes if s.has_table]


def _measure(turn):
    from docx import Document

    data = complex_grid(turn)
    sheet, shapes = _read(data)
    doc = Document(_convert("pdf-word", data))
    values = ["Batch", "Flag", "X-17", "PASS", "Y-28", "HOLD"]
    cells = [(i, j) for i in range(2, 5) for j in (4, 5)]
    ppt = shapes[0].table
    word = doc.tables[0]
    # Read unique XML cells, including the extra table in an old export.
    texts = {
        "excel": [str(c.value) for row in sheet.rows for c in row if c.value is not None],
        "ppt": [c.text for s in shapes for c in s.table.iter_cells() if not c.is_spanned],
        "word": list({c._tc: c.text for t in doc.tables for r in t.rows for c in r.cells}.values()),
    }
    observed = {"excel": [sheet.cell(i+1, j+1).value for i, j in cells],
                "ppt": [ppt.cell(i, j).text for i, j in cells],
                "word": [word.cell(i, j).text for i, j in cells]}
    nested = {
        "excel_size": [sheet.max_row, sheet.max_column],
        "ppt_tables": len(shapes), "word_tables": len(doc.tables),
        "matches": {k: sum(a == b for a, b in zip(v, values)) for k, v in observed.items()},
        "duplicate_tokens": {k: sum(max(0, "\n".join(v).count(s)-1) for s in values)
                             for k, v in texts.items()},
        "excel_merges": sorted(str(r) for r in sheet.merged_cells.ranges),
        "amounts_numeric": sum(sheet.cell(i, 4).value == (i-1)*10+.25 for i in range(3, 8)),
        "multiline": sum(v == "Alpha\nLarge" for v in
                         (sheet["C3"].value, ppt.cell(2, 2).text, word.cell(2, 2).text)),
    }
    sheet, shapes = _read(adjacent_grids(turn))
    lot, supplier = sorted(shapes, key=lambda s: s.table.cell(0, 0).text)
    return {
        "degrees": turn, "nested": nested,
        "adjacent": {
            "excel_size": [sheet.max_row, sheet.max_column],
            "excel_in_place": sheet["A1"].value == "Lot" and sheet["D1"].value == "Supplier",
            "ppt_in_place": lot.left+lot.width < supplier.left and abs(lot.top-supplier.top) < 12700,
        }}


class TestComplexGrid(unittest.TestCase):
    def test_crossing_headers_and_inset_grid_in_three_office_formats(self):
        for turn in (0, 90, 180, 270):
            with self.subTest(turn=turn):
                result = _measure(turn)
                nested = result["nested"]
                self.assertEqual(nested["excel_size"], [7, 6])
                self.assertEqual(nested["excel_merges"], ["A1:B2", "A3:A5", "A6:A7", "C1:D1", "E1:F1", "E6:F7"])
                self.assertEqual((nested["ppt_tables"], nested["word_tables"]), (1, 1))
                self.assertEqual(nested["matches"], dict(excel=6, ppt=6, word=6))
                self.assertEqual(sum(nested["duplicate_tokens"].values()), 0)
                self.assertEqual((nested["amounts_numeric"], nested["multiline"]), (5, 3))
                self.assertEqual(result["adjacent"], dict(excel_size=[3, 5], excel_in_place=True, ppt_in_place=True))

    def test_inset_subdivides_one_track_without_propagating_outer_money_type(self):
        sheet, shapes = _read(_single_host())
        self.assertEqual((sheet.max_row, sheet.max_column, len(shapes)), (4, 4, 1))
        self.assertEqual((sheet["B3"].value, sheet["C3"].value), ("10023", "=2+3"))
        self.assertEqual((sheet["B3"].data_type, sheet["C3"].data_type), ("s", "s"))
        self.assertEqual((sheet["A2"].value, sheet["A4"].value), ("001", "002"))
        self.assertEqual((sheet["B4"].value, sheet["D2"].value, sheet["D4"].value), (10, 12, 14))
        self.assertEqual(shapes[0].table.cell(1, 0).span_height, 2)
        self.assertEqual(shapes[0].table.cell(0, 1).span_width, 2)

    def test_styles_and_amounts_survive_relocation(self):
        sheet, shapes = _read(complex_grid(270))
        self.assertEqual(sheet["E3"].fill.fgColor.rgb[-6:], "153453")
        self.assertEqual(sheet["E3"].font.color.rgb[-6:], "FFFFFF")
        self.assertEqual(sheet["A1"].value, "Inventory\nOverview")
        self.assertEqual(sheet["E6"].value, "Verified\nby QA")
        self.assertEqual(str(shapes[0].table.cell(4, 5).fill.fore_color.rgb), "FFF0C9")
        sheet, shapes = _read(adjacent_grids(180))
        self.assertEqual((sheet["A2"].value, sheet["E2"].value), ("001", 23.5))
        self.assertEqual(sheet["E2"].comment.text, "原文 23.50")
        self.assertIsNone(sheet["C1"].value)
        self.assertAlmostEqual(sheet.column_dimensions["D"].width / sheet.column_dimensions["A"].width,
                               200/80, places=2)

    def test_insets_only_expand_empty_cells_within_size_and_text_budget(self):
        from backend import pdf_office as office
        from backend.pdf_table_layout import inset

        def parent(cols):
            return office._Table([["Label"] * cols, [""] * cols], list(range(0, 50*cols+1, 50)),
                                 [0, 40, 80], ruled=True)

        child = office._Table([["A", "B"], ["1", "2"]], [5, 25, 45], [44, 60, 76], ruled=True)
        budget = office._Budget()
        host = parent(2)
        host.values[1][0] = "Caption"
        self.assertIsNone(inset(host, child, budget))
        self.assertIsNone(inset(parent(64), child, budget))
        child.source_turns = 1
        self.assertIsNone(inset(parent(2), child, budget))
        self.assertEqual(budget.cells, 0)
        child.source_turns = 0
        self.assertIsNotNone(inset(parent(2), child, budget))
        self.assertEqual(budget.cells, 5)
        budget.cells = 79999
        with self.assertRaises(office._Problem):
            inset(parent(2), child, budget)

    def test_staggered_or_overlapping_grids_do_not_share_excel_rows(self):
        from backend import pdf_office as office
        from backend.pdf_table_layout import adjacent

        def grid(xs, ys):
            return office._Table([["A", "B"], ["1", "2"]], xs, ys, ruled=True)

        left = grid([0, 25, 50], [0, 20, 40])
        self.assertFalse(adjacent([left, grid([45, 70, 95], [0, 20, 40])]))
        self.assertFalse(adjacent([left, grid([60, 70, 95], [0, 28, 40])]))
        self.assertFalse(adjacent([left, office._Text("Note", (0, 45, 20, 60))]))


if __name__ == "__main__":
    import json
    import sys
    if sys.argv[1:] == ["--measure"]:
        print(json.dumps([_measure(angle) for angle in (0, 90, 180, 270)]))
    else:
        unittest.main()
