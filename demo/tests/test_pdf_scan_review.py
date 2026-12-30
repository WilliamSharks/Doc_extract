"""Bounded scan reuse, region selection and page-specific OCR review."""
from io import BytesIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException, UploadFile
from openpyxl import load_workbook
from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office, pdf_tools


def _pages(count=1, title=False):
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(400, 320))
    with Image.new("RGB", (400, 320), "white") as image:
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 45, 230, 57), fill="black")
        draw.ellipse((320, 270, 360, 310), outline="red", width=3)
        for _ in range(count):
            canvas.drawImage(ImageReader(image), 0, 0, 400, 320)
            if title:
                canvas.drawString(20, 300, "Native text")
            canvas.showPage()
    canvas.save()
    return stream.getvalue()


def _convert(pdf, **options):
    return pdf_tools.run_tool("pdf-excel", [UploadFile(file=BytesIO(pdf), filename="scan.pdf")],
                              json.dumps(dict(ocr=True, inferTypes=True, **options)), None)


class ScanReview(unittest.TestCase):
    def test_white_margins_offset_and_empty_crop_fallback(self):
        response = SimpleNamespace(txts=["ID"], boxes=[[(32, 32), (132, 32), (132, 62), (32, 62)]],
                                   scores=[.81])
        with Image.new("RGB", (1200, 1000), "white") as image:
            ImageDraw.Draw(image).rectangle((120, 500, 310, 579), fill="black")
            engine = Mock(return_value=response)
            with patch.object(office, "_rapid_engine", return_value=engine):
                word, = office._ocr(image)
                self.assertEqual(word.box, (120, 500, 220, 530))
                self.assertTrue(word.uncertain)
                engine.side_effect = [SimpleNamespace(txts=None), response]
                word, = office._ocr(image)
                self.assertEqual(word.box, (32, 32, 132, 62))
                self.assertEqual(engine.call_count, 3)
                self.assertIs(engine.call_args.args[0], image)
            image.putpixel((0, 0), (255, 254, 255))
            self.assertEqual(office._ink_window(image)[:2], (0, 0))

    def test_cache_reprojects_coordinates_and_tracks_pixel_changes(self):
        budget = office._Budget()
        budget.cache_scans = True
        with Image.new("RGB", (100, 100), "white") as image, patch.object(
                office, "_ocr", return_value=[office._Text("ID", (2, 3, 5, 7), confidence=.82)]) as engine:
            def read(pixel, offset=0):
                image.putpixel((99, 99), (255, 255, pixel))
                return office._scan(image, budget, 0, (offset, 0, offset + 200, 200))[0]
            self.assertEqual(read(0).box, (4, 6, 10, 14))
            moved = read(0, 150)
            self.assertEqual(moved.box, (154, 6, 160, 14))
            self.assertTrue(moved.uncertain)
            self.assertEqual(engine.call_count, 1)
            for i in range(1, 8):
                read(i)
            read(0)
            read(8)
            read(0)
            self.assertEqual(engine.call_count, 9)
            read(1)
            self.assertEqual(engine.call_count, 10)
            self.assertEqual(len(budget.ocr_cache), 8)
            self.assertEqual(budget.cells, 13)

    def test_small_print_uses_engine_pixels_and_survives_line_grouping(self):
        words = [office._Text("Tiny", (0, 0, 20, 15), confidence=.93),
                 office._Text("ID", (22, 0, 36, 15), confidence=.99),
                 office._Text("Clear", (0, 30, 40, 46), confidence=.93),
                 office._Text("Other", (0, 60, 40, 74), confidence=.95)]
        with Image.new("RGB", (100, 100), "white") as image, patch.object(
                office, "_ocr", return_value=words):
            for scale in (50, 300):
                lines = office._scan(image, office._Budget(), 0, (0, 0, scale, scale))
                self.assertEqual([w.uncertain for w in lines], [True, False, False])
                self.assertEqual(lines[0].confidence, .93)

    def test_separate_documents_and_unread_pages(self):
        data = _pages(2)
        with patch.object(office, "_ocr", return_value=["OK"]) as engine:
            office.process("pdf-word", [("a.pdf", data), ("b.pdf", data)], {"ocr": True})
            self.assertEqual(engine.call_count, 2)
        with patch.object(office, "_ocr", side_effect=[[], ["OK"]]) as engine:
            response = _convert(data)
            self.assertEqual(engine.call_count, 2)
            self.assertEqual(json.loads(response.headers["X-PDF-Review"])["unread"], [0, 1])

    def test_only_region_does_not_send_whole_page_even_on_failure(self):
        regions = {"1": [.25, .25, .75, .75]}
        for pages in ([2], [True], "1", None):
            with self.assertRaises(HTTPException):
                pdf_tools._options(json.dumps({"ocrRegions": regions, "ocrOnlyPages": pages}))
        sizes = []
        def read(image):
            sizes.append(image.size)
            return []
        with patch.object(office, "_ocr", side_effect=read):
            response = _convert(_pages(title=True), ocrRegions=regions, ocrOnlyPages=[1])
        self.assertEqual(sizes, [(520, 416)])
        self.assertEqual(json.loads(response.headers["X-PDF-Review"])["unread"], [0, 1])
        sheet = load_workbook(BytesIO(response.body)).active
        self.assertTrue(any("Native text" in row for row in sheet.values))
        self.assertTrue(sheet._images)

    def test_replayed_uncertain_amount_is_text_with_page_specific_review(self):
        words = [office._Text(v, (x, y, x+140, y+32), confidence=score) for v, x, y, score in [
            ("ID", 60, 105, .9), ("Amount", 520, 105, .99),
            ("0007", 60, 155, .98), ("123.50", 520, 155, .71)]]
        with patch.object(office, "_ocr", return_value=words) as engine:
            response = _convert(_pages(2))
        self.assertEqual(engine.call_count, 1)
        self.assertEqual(json.loads(response.headers["X-PDF-Review"])["ocr"], [0, 1, 1])
        self.assertEqual(json.loads(response.headers["X-PDF-OCR-Boxes"]),
                         [[p, 500, 186, 635, 225] for p in (1, 2)])
        book = load_workbook(BytesIO(response.body))
        self.assertEqual(len(book.worksheets), 2)
        for sheet in book:
            amount = sheet["B2"]
            self.assertEqual(amount.value, "123.50")
            self.assertEqual(sheet["A2"].value, "0007")
            self.assertTrue(sheet._images)
            self.assertTrue(amount.fill.fgColor.rgb.endswith("FFE1B3"))

    def test_review_caps_locations_but_keeps_counts_and_combined_confidence(self):
        words = [office._Text(str(i), (i*40, 1, i*40+10, 9), confidence=.78) for i in range(14)]
        combined, = office._tabulate(words)
        self.assertTrue(combined.uncertain)
        self.assertIsNone(office._confidence(float("nan")))
        self.assertIsNone(office._confidence(-1, 100))
        self.assertEqual(office._confidence("90", 100), .9)
        with patch.object(office, "_ocr", return_value=words):
            response = _convert(_pages(6))
        self.assertEqual(json.loads(response.headers["X-PDF-Review"])["ocr"], [0]+[14]*6)
        locations = json.loads(response.headers["X-PDF-OCR-Boxes"])
        self.assertEqual(len(locations), 64)
        self.assertEqual(sum(p == 1 for p, *_ in locations), 12)
