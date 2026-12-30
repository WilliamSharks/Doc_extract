"""Round-trip editable table geometry, styles and values through real OOXML.

To compare two builds, set PYTHONPATH to each demo directory and run
python -B -X utf8 demo/tests/test_pdf_table_fidelity.py --measure
"""
from io import BytesIO
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from pptx import Presentation
from pptx.enum.text import PP_ALIGN
from pypdf import PdfReader, PdfWriter
from reportlab.lib.colors import HexColor
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office


def _ledger(turn=0, *, last="18.50"):
    stream = BytesIO()
    c = Canvas(stream, pagesize=(512, 380), invariant=True)
    for color, x, y, width in (("183653", 30, 290, 400), ("D4EDDD", 90, 254, 200),
                               ("284F75", 290, 218, 140)):
        c.setFillColor(HexColor("#"+color))
        c.rect(x, y, width, 36, fill=1, stroke=0)
    c.setStrokeColor(HexColor("#68889E"))
    c.grid([30, 290, 430], [182, 218, 254, 290, 326])
    c.line(90, 182, 90, 290)
    c.setFont("Helvetica-Bold", 12)
    c.setFillColor(HexColor("#FFFFFF"))
    # The merged title lies entirely over the second physical column.
    c.drawCentredString(160, 303, "Details")
    c.drawRightString(422, 303, "USD")
    c.setFont("Helvetica", 12)
    c.setFillColor(HexColor("#05325C"))
    c.drawString(38, 267, "ID")
    c.drawCentredString(190, 267, "Product")
    c.drawRightString(422, 267, "Amount")
    for i, (ref, item, amount) in enumerate([("0012", "Part A", "1,230.25"), ("0014", "Part B", last)]):
        y = 231 - 36*i
        c.setFillColor(HexColor("#743222"))
        c.drawString(38, y, ref)
        c.setFillColor(HexColor("#125434"))
        c.drawCentredString(190, y, item)
        c.setFillColor(HexColor("#FFFFFF" if i == 0 else "#743222"))
        c.drawRightString(422, y, amount)
    c.save()
    if not turn:
        return stream.getvalue()
    writer = PdfWriter()
    writer.add_page(PdfReader(stream).pages[0]).rotate(turn)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _convert(action, data, **overrides):
    opts = dict(conversionMode="editable", inferTypes=True)
    opts.update(overrides)
    return BytesIO(office.process(action, [("source.pdf", data)], opts)[0][1])


def _outputs(turn):
    data = _ledger(turn)
    sheet = load_workbook(_convert("pdf-excel", data)).active
    slide = Presentation(_convert("pdf-ppt", data)).slides[0]
    table, = [s.table for s in slide.shapes if s.has_table]
    return sheet, table


def _matches(sheet, table):
    fills = {"A1": "183653", "C1": "183653", "B2": "D4EDDD", "C3": "284F75"}
    inks = {"A1": "FFFFFF", "C1": "FFFFFF", "A2": "05325C", "B2": "05325C", "C2": "05325C",
            "A3": "743222", "B3": "125434", "C3": "FFFFFF",
            "A4": "743222", "B4": "125434", "C4": "743222"}
    sides = {"A": "left", "B": "center", "C": "right"}
    matches = dict(fills=0, ink=0, alignment=0)
    for address, ink in inks.items():
        x = sheet[address]
        cell = table.cell(x.row-1, x.column-1)
        p = cell.text_frame.paragraphs[0]
        align = "center" if address == "A1" else sides[address[0]]
        if address in fills:
            matches["fills"] += x.fill.fgColor.rgb[-6:] == fills[address]
            matches["fills"] += str(cell.fill.fore_color.rgb) == fills[address]
        matches["ink"] += bool(x.font.color and x.font.color.type == "rgb" and x.font.color.rgb[-6:] == ink)
        matches["ink"] += str(p.runs[0].font.color.rgb) == ink
        matches["alignment"] += x.alignment.horizontal == align
        matches["alignment"] += p.alignment == getattr(PP_ALIGN, align.upper())
    return matches


class TestTableFidelity(unittest.TestCase):
    def test_merged_headers_and_solid_fills_survive_all_quarter_turns(self):
        for turn in (0, 90, 180, 270):
            with self.subTest(turn=turn):
                sheet, table = _outputs(turn)
                self.assertEqual(_matches(sheet, table), dict(fills=8, ink=22, alignment=22))
                self.assertEqual(str(sheet.merged_cells), "A1:B1")
                self.assertEqual((table.cell(0, 0).span_width, table.cell(0, 0).text), (2, "Details"))
                self.assertEqual((sheet["A1"].font.size, sheet["A1"].font.bold), (12, True))
                self.assertEqual((sheet["B3"].value, table.cell(2, 1).text), ("Part A", "Part A"))
                self.assertEqual((sheet["A3"].value, sheet["A3"].data_type), ("0012", "s"))
                self.assertEqual((sheet["C3"].value, sheet["C3"].data_type), (1230.25, "n"))
                self.assertEqual(sheet["C3"].comment.text, "原文 1,230.25")
                self.assertEqual(table.cell(2, 2).text, "1,230.25")
                self.assertIsNone(sheet["A2"].fill.patternType)
                self.assertEqual(str(table.cell(1, 0).fill.fore_color.rgb), "FFFFFF")
                for widths in ([sheet.column_dimensions[c].width for c in "ABC"],
                               [c.width for c in table.columns]):
                    for size, expected in zip(widths, (60, 200, 140), strict=True):
                        self.assertAlmostEqual(size/sum(widths), expected/400, delta=.001)
                self.assertAlmostEqual(sheet.row_dimensions[2].height, 36)

    def test_page_continuation_keeps_styles_and_keeps_formula_like_text_in_review(self):
        writer = PdfWriter()
        for turn in (0, 270):
            writer.add_page(PdfReader(BytesIO(_ledger(turn, last="=1+2"))).pages[0])
        stream = BytesIO()
        writer.write(stream)
        with patch.object(office, "review") as review:
            book = load_workbook(_convert("pdf-excel", stream.getvalue(), mergeTables=True, conversionMode="auto"))
        self.assertEqual(len(book.worksheets), 1)
        sheet = book.active
        self.assertEqual(sheet.max_row, 6)
        self.assertEqual(sheet["C5"].fill.fgColor.rgb[-6:], "284F75")
        self.assertEqual(sheet["C5"].alignment.horizontal, "right")
        self.assertEqual((sheet["C6"].data_type, sheet["C6"].value), ("s", "=1+2"))
        self.assertEqual(sheet["C6"].fill.fgColor.rgb[-6:], "FFE1B3")
        review.assert_any_call("amount", 2, 1)

    def test_low_confidence_has_priority_over_source_fill_and_numeric_inference(self):
        block = office._Table([["ID", "Amount"], ["0006", "1,250.00"], ["0007", "3.00"]],
                              [0, 80, 220], [0, 20, 40, 60], ruled=True,
                              styles={(1, 1): office._Style(color="FFFFFF")},
                              fills={(1, 1): "103251"}, uncertain={(1, 1)})
        with patch.object(office, "review") as review:
            book = Workbook()
            book.remove(book.active)
            office._excel_blocks(book, 0, [block], {"inferTypes": True})
        sheet = book.active
        self.assertEqual((sheet["B2"].value, sheet["B2"].data_type), ("1,250.00", "s"))
        self.assertEqual(sheet["B2"].fill.fgColor.rgb[-6:], "FFE1B3")
        self.assertEqual(sheet["B2"].font.color.rgb[-6:], "000000")
        self.assertEqual(sheet["B3"].data_type, "n")
        review.assert_called_once_with("amount", 1, 1)

    def test_repeated_ocr_captions_and_headings_are_not_dropped_if_flagged(self):
        def blocks(caption=None, heading=None, amount=None):
            return [office._Text("Account", (0, 0, 20, 12), confidence=caption),
                    office._borderless([
                        [office._Text("ID", (0, 20, 30, 32)),
                         office._Text("Amount", (40, 20, 90, 32), confidence=heading)],
                        [office._Text("0012", (0, 40, 30, 52)),
                         office._Text("300.00", (40, 40, 90, 52), confidence=amount)]])]

        options = dict(inferTypes=True, mergeTables=True)
        for key, coord in (("caption", "A1"), ("heading", "B2"), ("amount", "B4")):
            with self.subTest(key=key):
                book = Workbook()
                book.remove(book.active)
                first = office._excel_blocks(book, 0, blocks(), options)
                office._excel_blocks(book, 1, blocks(**{key: .79}), options, first)
                # Ordinary flagged data rows can safely continue the same sheet.
                self.assertEqual(len(book.worksheets), 1 if key == "amount" else 2)
                cell = book.worksheets[-1][coord]
                self.assertEqual(cell.fill.fgColor.rgb[-6:], "FFE1B3")
                self.assertEqual(cell.data_type, "s")

    def test_solid_backgrounds_require_coverage_and_respect_paint_order(self):
        from types import SimpleNamespace
        from backend.pdf_table_styles import cell_fills, ink_color

        rows = [SimpleNamespace(cells=[(0, 0, 80, 30), (80, 0, 200, 30)])]
        rects = [dict(x0=x, top=y, x1=right, bottom=bottom, non_stroking_color=color, fill=True)
                 for x, y, right, bottom, color in [
                     (0, 0, 200, 30, (.4,)), (80, 0, 200, 30, (1, 0, 0, 0)),
                     (0, 0, 200, 1, (1, 0, 0)), (105, 2, 165, 29, (0, 0, 1))]]
        self.assertEqual(cell_fills(rects, rows, [0, 80, 200], [0, 30], office._style),
                         {(0, 0): "666666", (0, 1): "00FFFF"})
        self.assertEqual(ink_color("FFFFFF", "123456"), "FFFFFF")
        self.assertEqual(ink_color("FFFFFF", None), "000000")


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--measure"]:
        for rotation in (0, 90, 180, 270):
            sheet, table = _outputs(rotation)
            print(rotation, _matches(sheet, table), [sheet.column_dimensions[c].width for c in "ABC"],
                  repr(sheet["B3"].value), sheet["C3"].value)
    else:
        unittest.main()
