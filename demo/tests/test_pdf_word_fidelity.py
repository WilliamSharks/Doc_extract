"""Exercise PDF → DOCX with synthetic sources and reopen the actual Word package."""
from io import BytesIO
import unittest
from unittest.mock import patch

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office


_PAGES = [(420, 595), (595, 420), (420, 595), (300, 390), (420, 595)]


def _booklet(pages=_PAGES):
    stream = BytesIO()
    pdf = Canvas(stream, invariant=True)
    for i, (width, height) in enumerate(pages):
        pdf.setPageSize((width, height))
        pdf.setFillColorRGB(.1, .3+.1*(i % 6), .4)
        pdf.rect(0, 0, width, height, fill=1, stroke=0)
        pdf.setFillColorRGB(.9, .4, .1)
        pdf.rect(0, height-8, 15, 8, stroke=0, fill=1)
        pdf.rect(width-15, 0, 15, 8, stroke=0, fill=1)
        pdf.setFillColorRGB(1, 1, 1)
        pdf.setFont("Helvetica", 22)
        pdf.drawString(20, 40, f"PAGE {i+1}")
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


def _report():
    stream = BytesIO()
    pdf = Canvas(stream, pagesize=(500, 400), invariant=True)
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(48, 350, "Quarterly report")
    with Image.new("RGB", (120, 60), "#106B79") as image:
        pdf.drawImage(ImageReader(image), 380, 340, width=62, height=31)
    pdf.setFillColorRGB(0, .2, .4)
    pdf.rect(95, 205, 225, 40, fill=1, stroke=0)
    pdf.setFillColorRGB(1, 1, 1)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawCentredString(207.5, 221, "Merged Header")
    pdf.grid([95, 320], [125, 165, 205, 245])
    pdf.line(205, 125, 205, 205)
    pdf.setFillColorRGB(0, 0, 0)
    pdf.setFont("Helvetica", 12)
    pdf.drawString(100, 181, "Amount")
    pdf.drawRightString(315, 181, "234.00")
    pdf.drawString(100, 141, "Fees")
    pdf.drawRightString(315, 141, "10.20")
    pdf.drawString(48, 60, "Footer summary")
    pdf.save()
    return stream.getvalue()


def _word(source, mode="auto", **options):
    data = office.process("pdf-word", [("source.pdf", source)], {"conversionMode": mode, **options})[0][1]
    return Document(BytesIO(data))


class TestWordFidelity(unittest.TestCase):
    def test_layout_fills_each_section_without_extra_break_paragraphs(self):
        with patch.object(office, "_ocr") as ocr:
            doc = _word(_booklet(), "layout", ocr=True)
        ocr.assert_not_called()
        for i, (section, picture, paragraph, (w, h)) in enumerate(zip(
                doc.sections, doc.inline_shapes, doc.paragraphs, _PAGES, strict=True)):
            self.assertEqual(section.orientation, WD_ORIENT.LANDSCAPE if w > h else WD_ORIENT.PORTRAIT)
            self.assertEqual((section.page_width.pt, section.page_height.pt), (w, h))
            self.assertEqual((picture.width, picture.height), (section.page_width, section.page_height))
            self.assertEqual((section.left_margin, section.right_margin, section.top_margin,
                              section.bottom_margin, section.header_distance, section.footer_distance), (0,)*6)
            self.assertEqual([picture._inline.get("dist"+side) for side in "LTRB"], ["0"]*4)
            self.assertEqual(paragraph.paragraph_format.line_spacing, 1.0)
            self.assertEqual(paragraph.paragraph_format.space_after, 0)
            self.assertFalse(paragraph.text)
            self.assertEqual(bool(paragraph._p.xpath("./w:pPr/w:sectPr")), i < len(_PAGES)-1)

    def test_small_pages_keep_their_size_and_oversize_pages_scale_uniformly(self):
        source = _booklet([(90, 160), (1800, 900), (595.28, 841.89)])
        doc = _word(source, "layout", pages="2,1,3")
        for section, shape, size in zip(doc.sections, doc.inline_shapes,
                                        [(1584, 792), (90, 160), (595.3, 841.9)], strict=True):
            self.assertEqual((section.page_width.pt, section.page_height.pt), size)
            self.assertEqual((shape.width, shape.height), (section.page_width, section.page_height))

    def test_automatic_layout_retains_figure_and_merged_table_within_a_crop(self):
        writer = PdfWriter()
        page = writer.add_page(PdfReader(BytesIO(_report())).pages[0])
        page.cropbox.lower_left, page.cropbox.upper_right = (20, 20), (480, 390)
        source = BytesIO()
        writer.write(source)
        doc = _word(source.getvalue())
        table, = doc.tables
        self.assertEqual([c.width.pt for c in table.columns], [110, 115])
        self.assertEqual(table.cell(0, 0).width.pt, 225)
        self.assertEqual([r.height.pt for r in table.rows], [40]*3)
        prop, = table._tbl.xpath("./w:tblPr/w:tblpPr")
        self.assertEqual((prop.get(qn("w:tblpX")), prop.get(qn("w:tblpY"))), ("1500", "2900"))
        self.assertEqual(table.cell(0, 1).text, "Merged Header")
        self.assertEqual([p.text for p in doc.paragraphs if p.text], ["Quarterly report", "Footer summary"])
        image, = doc.inline_shapes
        self.assertEqual((image.width.pt, image.height.pt), (62, 31))
        frame, = doc._element.xpath(".//w:p[w:r/w:drawing]/w:pPr/w:framePr")
        self.assertEqual((frame.get(qn("w:x")), frame.get(qn("w:y"))), ("7200", "380"))

    def test_contrast_alignment_and_table_text_survive_rotation_and_editable_flow(self):
        for angle in (0, 90, 180, 270):
            writer = PdfWriter()
            writer.add_page(PdfReader(BytesIO(_report())).pages[0]).rotate(angle)
            stream = BytesIO()
            writer.write(stream)
            with self.subTest(angle=angle):
                doc = _word(stream.getvalue(), "editable")
                table, = doc.tables
                self.assertFalse(table._tbl.xpath("./w:tblPr/w:tblpPr"))
                self.assertFalse(doc._element.xpath(".//w:framePr"))
                self.assertTrue(all(r.height is None for r in table.rows))
                title = table.cell(0, 0)
                shading, = title._tc.xpath("./w:tcPr/w:shd")
                self.assertEqual(shading.get(qn("w:fill")), "003366")
                self.assertEqual(str(title.paragraphs[0].runs[0].font.color.rgb), "FFFFFF")
                self.assertEqual(title.paragraphs[0].alignment, WD_ALIGN_PARAGRAPH.CENTER)
                self.assertEqual(table.cell(1, 0).paragraphs[0].alignment, WD_ALIGN_PARAGRAPH.LEFT)
                self.assertEqual(table.cell(1, 1).paragraphs[0].alignment, WD_ALIGN_PARAGRAPH.RIGHT)
                self.assertEqual(table.cell(1, 1).text, "234.00")

    def test_large_grids_keep_horizontal_offset_but_can_reflow(self):
        grid = office._Table([["Item", str(i)] for i in range(25)], [95, 205, 320],
                             [50+20*i for i in range(26)], ruled=True)
        doc = Document()
        office._word_blocks(doc, [grid], (20, 20, 520, 680), True)
        table, = doc.tables
        self.assertEqual([c.width.pt for c in table.columns], [110, 115])
        self.assertFalse(table._tbl.xpath("./w:tblPr/w:tblpPr"))
        indent, = table._tbl.xpath("./w:tblPr/w:tblInd")
        self.assertEqual(int(indent.get(qn("w:w")))/20 + doc.sections[0].left_margin.pt, 75)
        self.assertEqual(table.cell(24, 1).text, "24")


if __name__ == "__main__":
    unittest.main()
