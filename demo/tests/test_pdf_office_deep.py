"""Complex PDFs for the standalone toolkit. No project fixture paths or network."""
from io import BytesIO
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import load_workbook
from PIL import Image, ImageDraw
from pptx import Presentation
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office


def _ledger(second_title="Ledger"):
    target = BytesIO()
    c = Canvas(target, pagesize=(480, 360))
    for n, title in enumerate(("Ledger", second_title)):
        c.drawString(20, 334, title)
        c.grid([20, 245, 450], [80, 120, 160, 200, 240, 280])
        c.line(138, 80, 138, 240)
        c.drawString(28, 252, "Details")
        c.drawString(252, 252, "Money")
        amounts = (("1,250.00", "(120.50)", "-300.00"), ("(1,230.00)", "2,000.00", "12.00"))
        rows = [["ID", "Code", "Amount"]]
        rows.extend([str(7650+n*3+i), "00"+str(i), val] for i, val in enumerate(amounts[n]))
        for i, row in enumerate(rows):
            for x, val in zip([28, 146, 252], row):
                c.drawString(x, 212-40*i, val)
        c.drawString(20, 30, f"Page {n+1} of 2")
        c.showPage()
    c.save()
    return target.getvalue()


def _scan(*, hidden="", small=False):
    target = BytesIO()
    c = Canvas(target, pagesize=(400, 320))
    c.drawString(20, 300, "Billing")
    image = Image.new("RGB", (720, 400), "white")
    ink = ImageDraw.Draw(image)
    ink.text((36, 31), "Total 109.00", fill="black")
    ink.ellipse((345, 205, 488, 358), outline="red", width=9)
    c.drawImage(ImageReader(image), 20, 90, 100 if small else 360, 36 if small else 200)
    if hidden:
        text = c.beginText(38, 268)
        text.setTextRenderMode(3)
        text.textOut(hidden)
        c.drawText(text)
    c.save()
    return target.getvalue()


class OfficeDeepTests(unittest.TestCase):
    def setUp(self):
        net = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.addCleanup(net.assert_not_called)

    def read(self, source, action="pdf-excel", **custom):
        options = dict(conversionMode="auto", inferTypes=True, mergeTables=True)
        options.update(custom)
        [(name, data)] = office.process(action, [("sample.pdf", source)], options)
        self.assertTrue(name.startswith("sample."))
        return BytesIO(data)

    def test_grouped_columns_and_footers(self):
        wb = load_workbook(self.read(_ledger()))
        self.assertEqual(len(wb.worksheets), 1)
        ws = wb.active
        self.assertEqual(ws["C3"].value, "Amount")
        self.assertEqual([ws.cell(i, 3).value for i in range(4, 10)],
                         [1250, -120.50, -300, -1230, 2000, 12])
        self.assertTrue(all(ws.cell(i, 1).data_type == "s" for i in range(4,10)))
        self.assertEqual(ws["B8"].value, "001")
        self.assertEqual([r[0] for r in ws.values if str(r[0]).startswith("Page ")],
                         ["Page 1 of 2", "Page 2 of 2"])
        self.assertEqual(len(ws.merged_cells.ranges), 1)
        with patch.object(office, "warn") as warning:
            divided = load_workbook(self.read(_ledger("Different report")))
        self.assertEqual(len(divided.worksheets), 2)
        self.assertIn("单独建表", str(warning.call_args))

    def test_signed_numbers_and_preservation_of_ambiguous_values(self):
        self.assertEqual(office._excel_scalar("−300.00")[0], -300)
        self.assertEqual(office._excel_scalar("（1,230.00）", accounting=True)[0], -1230)
        for text in ["(1234)", "−012", "=1+2", "1234567890123456"]:
            self.assertIsNone(office._excel_scalar(text))
        data = BytesIO()
        c = Canvas(data, pagesize=(440, 300))
        c.grid([20, 150, 360], [40, 90, 140, 190])
        for i, (code, amount) in enumerate([("ID", "Amount"), ("123", "120"), ("124", "=1+2")]):
            c.drawString(40, 160-i*50, code)
            c.drawString(170, 160-i*50, amount)
        c.save()
        with patch.object(office, "warn") as note:
            ws = load_workbook(self.read(data.getvalue())).active
        self.assertEqual((ws["B3"].data_type, ws["B3"].value), ("s", "=1+2"))
        self.assertEqual(ws["B3"].fill.patternType, "solid")
        self.assertIn("B3", str(note.call_args))

    def test_rotated_grid_merges_stay_attached(self):
        for angle in (90, 180, 270):
            with self.subTest(angle=angle):
                data = BytesIO()
                writer = PdfWriter()
                writer.add_page(PdfReader(BytesIO(_ledger())).pages[0]).rotate(angle)
                writer.write(data)
                ws = load_workbook(self.read(data.getvalue())).active
                rows = list(ws.values)
                at = next(i for i, row in enumerate(rows) if row[0] == "Details")
                self.assertEqual(rows[at+1], ("ID", "Code", "Amount"))
                self.assertEqual(rows[at+2], ("7650", "000", 1250))
                self.assertEqual(len(ws.merged_cells.ranges), 1)

    def test_no_stale_text_layer_and_no_duplicate_fields(self):
        pdf = _scan(hidden="Total 909.00")
        words = [office._Text("Total 109.00", (98, 113, 330, 155))]
        with patch.object(office, "_ocr", return_value=words), patch.object(office, "warn") as notes:
            word = Document(self.read(pdf, "pdf-word", ocr=True))
            excel = load_workbook(self.read(pdf, ocr=True)).active
            ppt = Presentation(self.read(pdf, "pdf-ppt", ocr=True)).slides[0]
            outputs = [[p.text for p in word.paragraphs], [str(r[0]) for r in excel.values],
                       [s.text for s in ppt.shapes if s.has_text_frame]]
            for texts in outputs:
                self.assertEqual(texts.count("Total 109.00"), 1)
                self.assertNotIn("909.00", str(texts))
            self.assertGreaterEqual(str(notes.call_args_list).count("冲突"), 3)
            self.assertEqual((len(word.inline_shapes), len(excel._images)), (1, 1))
            no_ocr = Document(self.read(pdf, "pdf-word"))
            self.assertNotIn("909.00", str([p.text for p in no_ocr.paragraphs]))
            self.assertEqual(len(no_ocr.inline_shapes), 1)

    def test_masked_ocr_preserves_red_ink_and_handles_small_images(self):
        with patch.object(office, "_ocr", return_value=[office._Text("109", (98,113,330,155))]):
            ws = load_workbook(self.read(_scan(), ocr=True)).active
        self.assertEqual(len(ws._images), 1)
        with Image.open(ws._images[0].ref) as im:
            self.assertGreater(sum(n for n, (r,g,b) in im.convert("RGB").getcolors(1000000)
                                   if r > 180 and g < 100 and b < 100), 100)
        sizes = []
        def recognize(img):
            sizes.append(img.size)
            return [office._Text("109.00", (1, 1, 120, 26))]
        with patch.object(office, "_ocr", side_effect=recognize):
            ws = load_workbook(self.read(_scan(small=True), ocr=True)).active
        self.assertTrue(any("109.00" in str(r) for r in ws.values))
        self.assertEqual(len(sizes), 1)
        self.assertLess(sizes[0][0], 300)

    def test_ocr_box_prefers_crop_and_retains_other_regions(self):
        def recognize(image):
            if image.width < 800:
                return [office._Text("109.00", (110, 100, 260, 145))]
            return [office._Text("109.99", (110, 100, 260, 145)),
                    office._Text("Other", (550, 600, 710, 688))]
        with patch.object(office, "_ocr", side_effect=recognize), patch.object(office, "warn") as notes:
            doc = Document(self.read(_scan(), "pdf-word", ocr=True, ocrRegions={"1":[0,0,.5,.5]}))
        texts = [p.text for p in doc.paragraphs]
        self.assertIn("109.00", texts)
        self.assertIn("Other", texts)
        self.assertNotIn("109.99", texts)
        self.assertIn("选框", str(notes.call_args_list))

    def test_red_signature_crosses_ocr_box(self):
        with Image.new("RGB", (145, 140), "white") as im:
            draw = ImageDraw.Draw(im)
            draw.rectangle((49, 50, 53, 64), fill="black")
            draw.line((30, 60, 95, 60), fill="red", width=2)
            office._mask_scan(im, [office._Text("word", (40, 45, 85, 74))], (0, 0, 145, 140))
            self.assertEqual(im.getpixel((50, 60)), (255, 0, 0))
            self.assertEqual(im.getpixel((50, 53)), (255, 255, 255))

    def test_raster_powerpoint_includes_filled_form_appearance(self):
        target = BytesIO()
        c = Canvas(target, pagesize=(240, 225))
        c.drawString(20, 190, "Amount")
        c.acroForm.textfield(name="amount", value="18642.70", x=24, y=122, width=180, height=40,
                             fontSize=20, borderWidth=0)
        c.showPage()
        c.save()
        result = Presentation(self.read(target.getvalue(), "pdf-ppt", conversionMode="layout"))
        with Image.open(BytesIO(result.slides[0].shapes[0].image.blob)) as im:
            region = im.convert("L").crop((55, 132, 226, 198))
            self.assertGreater(sum(region.histogram()[:145]), 150)

    def test_chart_label_stays_with_figure_and_three_columns_read_in_order(self):
        data = BytesIO()
        c = Canvas(data, pagesize=(650, 430))
        c.setFont("Helvetica", 9)
        for n in range(4):
            for j, letter in enumerate("ABC"):
                c.drawString(20+j*205, 390-n*30, f"{letter}{n} A paragraph in this column.")
        c.circle(116, 80, 40)
        c.drawString(99, 78, "32%")
        c.save()
        result = Document(self.read(data.getvalue(), "pdf-word"))
        self.assertEqual([p.text[:2] for p in result.paragraphs if p.text],
                         [f"{k}{i}" for k in "ABC" for i in range(4)])
        self.assertEqual(result.inline_shapes[0]._inline.docPr.get("descr"), "32%")
        # Reading order and physical layout are independent. The first line
        # in each column must stay at the same height on the output page.
        starts = [p._p.xpath("./w:pPr/w:framePr") for p in result.paragraphs if p.text.endswith("column.") and p.text[1:2] == "0"]
        self.assertEqual([len(items) for items in starts], [1, 1, 1])
        self.assertEqual(len({items[0].xpath("./@w:y", namespaces=items[0].nsmap)[0] for items in starts}), 1)
        result = Presentation(self.read(data.getvalue(), "pdf-ppt"))
        self.assertIn("图表数据", result.slides[0].notes_slide.notes_text_frame.text)

