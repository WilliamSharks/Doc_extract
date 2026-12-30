"""Local print regressions with synthetic OOXML inputs and no active Office process."""
from io import BytesIO
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from lxml import etree
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation
from pptx.chart.data import ChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches
from pypdf import PdfReader

from backend.pdf_office import process
from backend.pdf_office_import import slide_proof
from backend.pdf_tool_common import current_job


def _save(obj):
    buffer = BytesIO()
    obj.save(buffer)
    return buffer.getvalue()


def _modify(data, path, change):
    stream = BytesIO()
    with ZipFile(BytesIO(data)) as before, ZipFile(stream, "w", ZIP_DEFLATED) as after:
        for name in before.namelist():
            entry = before.read(name)
            if name == path:
                root = etree.fromstring(entry)
                change(root)
                entry = etree.tostring(root)
            after.writestr(name, entry)
    return stream.getvalue()


def _presentation(chart_type=XL_CHART_TYPE.COLUMN_CLUSTERED):
    deck = Presentation()
    for i in range(3):
        page = deck.slides.add_slide(deck.slide_layouts[6])
        page.shapes.add_textbox(0, 0, Inches(3), Inches(.75)).text = f"SLIDE-{i+1}"
        if i == 0:
            chart = ChartData()
            chart.categories = ["NORTH", "SOUTH", "EAST", "WEST"]
            chart.add_series("Amount", [412, 653, 937, 1482])
            frame = page.shapes.add_chart(chart_type, Inches(1), Inches(1), Inches(8), Inches(5), chart)
            frame.chart.plots[0].has_data_labels = True
        if i == 1:
            page._element.set("show", "0")
    return _save(deck)


class OfficePrintRegression(unittest.TestCase):
    def setUp(self):
        job = SimpleNamespace(notes=[], cancelled=Event(), base=0, span=1, progress=0)
        token = current_job.set(job)
        self.addCleanup(current_job.reset, token)
        self.notes = job.notes

    def render(self, ext, data, options=None):
        action = {"docx": "word-pdf", "pptx": "ppt-pdf", "xlsx": "excel-pdf"}[ext]
        result = process(action, [("source." + ext, data)], options or {})
        return PdfReader(BytesIO(result[0][1])).pages

    def test_word_visibility_repeated_headers_and_sections(self):
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "HEAD"
        doc.sections[0].footer.paragraphs[0].text = "FOOT"
        hidden = doc.styles.add_style("Private", WD_STYLE_TYPE.CHARACTER)
        hidden.font.hidden = True
        inherited = doc.styles.add_style("InheritedPrivate", WD_STYLE_TYPE.CHARACTER)
        inherited.base_style = hidden
        doc.add_paragraph().add_run("SECRET-STYLE", style=inherited)
        doc.add_paragraph().add_run("SECRET-RUN").font.hidden = True
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "REPORT"
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for i in range(72):
            row = table.add_row()
            row.cells[0].text = f"ITEM-{i:03d}"
            row.cells[1].paragraphs[0].add_run("SECRET-CELL").font.hidden = True
        appendix = doc.add_section()
        appendix.orientation = WD_ORIENT.LANDSCAPE
        appendix.page_width, appendix.page_height = appendix.page_height, appendix.page_width
        doc.add_paragraph("APPENDIX")
        pages = self.render("docx", _save(doc))
        text = [p.extract_text() for p in pages]
        self.assertGreater(len(text), 2)
        self.assertTrue(all("HEAD" in value and "FOOT" in value for value in text))
        self.assertTrue(all(value.count("REPORT") == 1 for value in text[:-1]))
        self.assertNotIn("SECRET", "".join(text))
        self.assertEqual("".join(text).count("ITEM-"), 72)
        self.assertIn("APPENDIX", text[-1])
        self.assertGreater(pages[-1].mediabox.width, pages[-1].mediabox.height)

    def test_excel_formula_diagnostics_print_area_and_margins(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "A, B"
        sheet.oddHeader.left.text = "HEADER"
        sheet.oddFooter.right.text = "FOOTER"
        sheet["A1"] = "PRIVATE-FIRST"
        sheet["D4"] = "PRIVATE-LAST"
        sheet["B2"] = "=2+2"
        sheet["B3"] = "=2+2"
        sheet["C2"] = "VISIBLE"
        sheet.print_area = "B2:C3"
        data = _modify(_save(book), "xl/worksheets/sheet1.xml", lambda root: setattr(
            root.find(".//{*}c[@r='B3']/{*}v"), "text", "999"))
        [page] = self.render("xlsx", data)
        text = page.extract_text()
        for literal in ("VISIBLE", "HEADER", "FOOTER", "999", "=2+2"):
            self.assertIn(literal, text)
        self.assertNotIn("PRIVATE", text)
        self.assertTrue(any("B2" in note and "缺少缓存" in note for note in self.notes))
        self.assertTrue(any("B3" in note and "未核验" in note for note in self.notes))

    def test_multiple_print_areas_and_ambiguous_area(self):
        book = Workbook()
        sheet = book.active
        sheet["A1"], sheet["A2"], sheet["A3"] = "LEFT", "PRIVATE", "RIGHT"
        sheet.print_area = ["A1:A1", "A3:A3"]
        data = _save(book)
        output = self.render("xlsx", data, {"officeEngine": "simple"})
        first, last = [p.extract_text() for p in output]
        self.assertNotIn("PRIVATE", first + last)
        self.assertIn("LEFT", first)
        self.assertIn("RIGHT", last)
        bad = _modify(data, "xl/workbook.xml", lambda root: setattr(
            root.find(".//{*}definedName"), "text", "OFFSET(Sheet!$A$1,0,0,1,1)"))
        with self.assertRaisesRegex(ValueError, "打印区域"):
            self.render("xlsx", bad)

    def test_cached_chart_printed_as_text_and_vector_bars_without_hidden_slide(self):
        with patch("backend.pdf_office_import._soffice", return_value=None):
            pages = self.render("pptx", _presentation(), {"officeEngine": "auto"})
        first, last = pages
        self.assertIn("SLIDE-3", last.extract_text())
        self.assertNotIn("SLIDE-2", first.extract_text() + last.extract_text())
        for value in ("NORTH", "SOUTH", "EAST", "WEST", "412", "653", "937", "1482"):
            self.assertIn(value, first.extract_text())
        rgb = [operands for operands, op in first.get_contents().operations if op == b"rg"]
        self.assertEqual(sum(abs(float(v[0]) - 33/255) < .001 for v in rgb), 4)
        self.assertTrue(any("图表缓存" in note for note in self.notes))

    def test_unsupported_chart_does_not_silently_turn_into_an_icon(self):
        with self.assertRaisesRegex(ValueError, "第 1 张幻灯片"):
            self.render("pptx", _presentation(XL_CHART_TYPE.PIE))

    def test_hidden_chart_does_not_reappear_as_visible_drawings(self):
        def hide(root):
            root.find(".//{*}nvGraphicFramePr/{*}cNvPr").set("hidden", "1")

        data = _modify(_presentation(), "ppt/slides/slide1.xml", hide)
        first, last = self.render("pptx", data)
        self.assertIn("SLIDE-1", first.extract_text())
        self.assertNotIn("NORTH", first.extract_text())
        self.assertNotIn("1482", first.extract_text())
        self.assertIn("SLIDE-3", last.extract_text())

    def test_print_area_filters_images_and_rejects_crossing_pictures(self):
        from openpyxl.drawing.image import Image as SheetImage

        def sheet_data(width):
            book = Workbook()
            for addr in ("A1", "G1"):
                image = BytesIO()
                Image.new("RGB", (width, 12), "red").save(image, "PNG")
                image.seek(0)
                book.active.add_image(SheetImage(image), addr)
            book.active["B3"] = "END"
            book.active.print_area = "A1:B4"
            return _save(book)

        [page] = self.render("xlsx", sheet_data(25))
        self.assertEqual(len(page.images), 1)
        with self.assertRaisesRegex(ValueError, "可能跨越边界"):
            self.render("xlsx", sheet_data(1000))

    def test_slide_proof_uses_visible_order_and_reports_source_number(self):
        image = BytesIO()
        Image.new("RGB", (5, 3)).save(image, "PNG")

        def convert(_program, source, _ext, _filter):
            deck = Presentation(BytesIO(source))
            self.assertEqual(len(deck.slides), 1)
            self.assertEqual(deck.slides[0].shapes[0].text, "SLIDE-3")
            return image.getvalue()

        with patch("backend.pdf_office_import._soffice", return_value="local"), \
                patch("backend.pdf_office_import._convert", side_effect=convert):
            info = slide_proof("test.pptx", _presentation(), 1, visible_only=True)
            self.assertEqual((info["total"], info["sourcePage"], info["sourceTotal"]), (2, 3, 3))


if __name__ == "__main__":
    unittest.main()

