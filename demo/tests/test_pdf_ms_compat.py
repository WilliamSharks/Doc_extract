"""Verify exported Office parts without requiring Microsoft Office on the test host."""
from io import BytesIO
import unittest
from zipfile import ZipFile

from lxml import etree
from openpyxl import load_workbook
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office


def _drawing(*, overlap=False):
    stream = BytesIO()
    draw = Canvas(stream, pagesize=(500, 340), invariant=True)
    draw.drawString(29, 300, "Illustrations")
    for x, color in [(30, "#01705B"), (125 if overlap else 300, "#BB500A")]:
        with Image.new("RGB", (140, 100), color) as image:
            draw.drawImage(ImageReader(image), x, 175, 135, 90)
    draw.drawString(30, 130, "Photo A")
    draw.drawString(300, 130, "Photo B")
    draw.save()
    return stream.getvalue()


def _report():
    stream = BytesIO()
    c = Canvas(stream, pagesize=(700, 480), invariant=True)
    c.setFont("Helvetica-Bold", 19)
    c.drawString(25, 426, "December register 2026")
    c.setStrokeColorRGB(.2, .4, .6)
    c.grid([25, 90, 530, 658], [225, 265, 305, 345])
    c.setFont("Helvetica-Bold", 13)
    for x, label, val in [(30, "ID", "0023"), (99, "Item", "Paper"), (550, "Amount", "125.00")]:
        c.drawString(x, 322, label)
        c.drawString(x, 282, val)
        c.drawString(x, 242, val)
    c.save()
    return stream.getvalue()


def _file(action, data, mode="auto"):
    package = office.process(action, [("sample.pdf", data)], {"conversionMode": mode, "inferTypes": True})
    return BytesIO(package[0][1])


class MicrosoftOfficeExport(unittest.TestCase):
    def test_excel_print_settings_titles_values_and_legacy_comments(self):
        data = _file("pdf-excel", _report())
        sheet = load_workbook(data).active
        self.assertTrue(sheet.sheet_properties.pageSetUpPr.fitToPage)
        self.assertEqual((sheet.page_setup.orientation, sheet.page_setup.fitToWidth,
                          sheet.page_setup.fitToHeight), ("landscape", 1, 0))
        self.assertEqual(sheet["A1"].value, "December register 2026")
        self.assertFalse(sheet["A1"].alignment.wrap_text)
        self.assertGreater(sheet.row_dimensions[1].height, 19)
        self.assertEqual((sheet["A3"].value, sheet["C3"].value), ("0023", 125))
        self.assertEqual(sheet["B3"].border.left.color.rgb[-6:], "336699")
        self.assertIn("125.00", sheet["C3"].comment.text)
        with ZipFile(data) as archive:
            self.assertNotIn(b"shapeId=", archive.read("xl/comments/comment1.xml"))
            self.assertIn("xl/drawings/commentsDrawing1.vml", archive.namelist())
            styles = etree.fromstring(archive.read("xl/styles.xml"))
            expected = "b i strike condense extend outline shadow u vertAlign sz color name family charset scheme".split()
            for font in styles.findall(".//{*}fonts/{*}font"):
                indices = [expected.index(etree.QName(node).localname) for node in font]
                self.assertEqual(indices, sorted(indices))

    def test_merged_borders_remain_outside_the_span(self):
        stream = BytesIO()
        draw = Canvas(stream, pagesize=(440, 260), invariant=True)
        draw.setStrokeColorRGB(.2, .4, .6)
        draw.grid([30, 270, 400], [50, 100, 150, 200])
        draw.line(150, 50, 150, 150)
        draw.drawString(50, 172, "Merged")
        draw.drawString(50, 122, "Item")
        draw.drawString(170, 122, "Code")
        draw.save()
        data = stream.getvalue()
        sheet = load_workbook(_file("pdf-excel", data)).active
        self.assertEqual(str(sheet.merged_cells), "A1:B1")
        self.assertEqual(sheet["B1"].border.right.color.rgb[-6:], "336699")
        self.assertIsNone(sheet["B1"].border.left.style)
        with ZipFile(_file("pdf-ppt", data)) as archive:
            root = etree.fromstring(archive.read("ppt/slides/slide1.xml"))
            props = root.findall(".//{*}tr")[0].findall("{*}tc/{*}tcPr")
            self.assertEqual(props[0].find("{*}lnL/{*}solidFill/{*}srgbClr").get("val"), "336699")
            self.assertEqual(props[0].find("{*}lnR/{*}solidFill/{*}srgbClr").get("val"), "336699")
            self.assertIsNotNone(props[1].find("{*}lnL/{*}noFill"))
            self.assertEqual(props[1].find("{*}lnR/{*}solidFill/{*}srgbClr").get("val"), "336699")

    def test_powerpoint_independent_photos_stay_in_position(self):
        data = _file("pdf-ppt", _drawing())
        show = Presentation(data)
        shapes = list(show.slides[0].shapes)
        photos = [s for s in shapes if s.shape_type == MSO_SHAPE_TYPE.PICTURE]
        self.assertEqual(len(photos), 2)
        for photo, x in zip(sorted(photos, key=lambda s: s.left), (30, 300)):
            self.assertAlmostEqual(photo.left/show.slide_width, x/500, places=4)
            self.assertAlmostEqual(photo.top/show.slide_height, 75/340, places=4)
            self.assertAlmostEqual(photo.width/show.slide_width, 135/500, places=4)
        self.assertTrue(any(s.has_text_frame and s.text == "Illustrations" for s in shapes))
        with ZipFile(data) as z:
            self.assertFalse(any(b"smtClean=" in z.read(n) for n in z.namelist() if n.endswith(".xml")))

    def test_overlaps_and_full_appearance_remain_composited(self):
        for mode, overlap in [("auto", True), ("layout", False)]:
            with self.subTest(mode=mode):
                show = Presentation(_file("pdf-ppt", _drawing(overlap=overlap), mode))
                photos = [s for s in show.slides[0].shapes if s.shape_type == MSO_SHAPE_TYPE.PICTURE]
                self.assertEqual(len(photos), 1)
                self.assertAlmostEqual(photos[0].width/show.slide_width, 1, places=4)

    def test_powerpoint_chinese_run_has_an_explicit_east_asian_font(self):
        slides = Presentation()
        slide = slides.slides.add_slide(slides.slide_layouts[6])
        frame = slide.shapes.add_textbox(0, 0, 400000, 120000).text_frame
        office._slide_text(frame, "对账单 2026", office._Style(face="Arial"), 1)
        data = BytesIO()
        slides.save(data)
        with ZipFile(data) as archive:
            slide_xml = etree.fromstring(archive.read("ppt/slides/slide1.xml"))
            self.assertEqual(slide_xml.find(".//{*}rPr/{*}ea").get("typeface"), "Microsoft YaHei")
            self.assertEqual(slide_xml.find(".//{*}rPr/{*}latin").get("typeface"), "Arial")
