"""Offline export tests for clipped text, currency safety and receipt layout."""
from io import BytesIO
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image
from pptx import Presentation
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office


class FieldOfficeTests(unittest.TestCase):
    def setUp(self):
        net = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.addCleanup(net.assert_not_called)

    def convert(self, pdf, action, **options):
        settings = dict(conversionMode="auto", inferTypes=True)
        settings.update(options)
        return BytesIO(office.process("pdf-" + action, [("source.pdf", pdf)], settings)[0][1])

    def test_nested_clip_in_transformed_form_excludes_outside_text(self):
        stream = BytesIO()
        c = Canvas(stream, pagesize=(540, 360))
        c.beginForm("payslip", 0, 0, 440, 170)
        c.drawString(10, 95, "Visible left 100")
        c.drawString(250, 95, "Private right 200")
        c.drawString(30, 176, "Outside form 300")
        c.endForm()
        c.saveState()
        c.translate(48, 65)
        c.scale(.9, .9)
        path = c.beginPath()
        path.rect(0, 0, 200, 230)
        c.clipPath(path, stroke=0)
        c.doForm("payslip")
        c.restoreState()
        c.drawString(330, 40, "Normal footer")
        c.save()
        data = stream.getvalue()
        word = Document(self.convert(data, "word"))
        book = load_workbook(self.convert(data, "excel"))
        ppt = Presentation(self.convert(data, "ppt"))
        for lines in ([p.text for p in word.paragraphs], [r[0] for r in book.active.values],
                      [s.text for s in ppt.slides[0].shapes if s.has_text_frame]):
            self.assertEqual(lines, ["Visible left 100", "Normal footer"])

    def test_non_rectangular_clip_uses_only_rendered_content(self):
        stream = BytesIO()
        c = Canvas(stream, pagesize=(420, 300))
        p = c.beginPath()
        p.circle(108, 150, 90)
        c.clipPath(p, stroke=0)
        c.drawString(70, 150, "Visible")
        c.drawString(320, 105, "Private")
        c.save()
        with patch.object(office, "_ocr", return_value=["Visible"]) as ocr:
            raw = stream.getvalue()
            no_ocr = Document(self.convert(raw, "word", ocr=False))
            self.assertEqual(len(no_ocr.inline_shapes), 1)
            self.assertNotIn("Private", no_ocr.element.xml)
            result = Presentation(self.convert(raw, "ppt", ocr=True))
            self.assertEqual([s.text for s in result.slides[0].shapes if s.has_text_frame], ["Visible"])
            ocr.assert_called_once()

    def test_accounting_signs_reject_duplicate_signs_and_long_identifiers(self):
        for text, expected in [("¥(1,650.23)", -1650.23), ("2,500.03-", -2500.03),
                               ("RMB 900.67", 900.67), ("504.80−", -504.80),
                               ("(CNY 11.10)", -11.1)]:
            self.assertEqual(office._excel_scalar(text, accounting=True)[0], expected)
            self.assertIsNone(office._excel_scalar(text))
        for invalid in ["RMB ¥22", "(-5)", "1,-", "CNY 010", "12%-", "1,230.0--",
                        "USD 12.34%", "1234567890123456-", "XYZ 3", "−312.05-"]:
            self.assertIsNone(office._excel_scalar(invalid, accounting=True))

    def test_mixed_currency_values_stay_text_and_flagged(self):
        for rows in [[["ID", "Amount"], ["1", "USD 15"], ["2", "RMB 100"]],
                     [["Currency", "Amount"], ["CAD", "10.00"], ["USD", "9.00"]]]:
            book = Workbook()
            book.remove(book.active)
            grid = office._Table(rows, [0, 1, 2], [0, 1, 2, 3])
            with patch.object(office, "warn") as warn:
                office._excel_blocks(book, 0, [grid], {"inferTypes": True})
            for cell in list(book.active["B"])[1:]:
                self.assertEqual((cell.data_type, cell.fill.patternType), ("s", "solid"))
            self.assertIn("待核对 2 笔", str(warn.call_args_list))

    def test_independent_panels_preserve_association_and_position(self):
        stream = BytesIO()
        c = Canvas(stream, pagesize=(500, 300))
        # Reverse the stream order on purpose. The right and left panels
        # still need to be associated by their physical location.
        for x, color in [(260, "#ddddee"), (20, "#eeeeee")]:
            image = Image.new("RGB", (420, 280), color)
            c.drawImage(ImageReader(image), x, 70, 210, 140)
        c.save()

        def ocr(image):
            self.assertLess(image.width, 600)
            right = image.getpixel((0, 0))[0] < 230
            return [office._Text(value, (x, y, x+90, y+26)) for x, y, value in (
                (20, 70, "ID"), (240, 72, "0012" if right else "0011"),
                (20, 140, "Amount"), (240, 144, "22.30" if right else "11.90"))]
        with patch.object(office, "_ocr", side_effect=ocr):
            pdf = stream.getvalue()
            sheet = load_workbook(self.convert(pdf, "excel", ocr=True)).active
            self.assertEqual([row[1:] for row in list(sheet.values)[1:3]], [("0011", 11.9), ("0012", 22.3)])
            self.assertEqual(sheet["C3"].comment.text, "原文 22.30")
            ppt = Presentation(self.convert(pdf, "ppt", ocr=True))
            shapes = {s.text: s.left for s in ppt.slides[0].shapes if s.has_text_frame}
            self.assertLess(shapes["11.90"], ppt.slide_width/2)
            self.assertGreater(shapes["22.30"], ppt.slide_width/2)
            word = Document(self.convert(pdf, "word", ocr=True))
            self.assertFalse(word.tables)
            self.assertTrue(all(p._p.xpath("./w:pPr/w:framePr") for p in word.paragraphs if p.text))
