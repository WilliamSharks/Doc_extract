"""Synthetic, offline mixed PDF pages for editable Word export."""
from io import BytesIO
import unittest

from docx import Document
from docx.oxml.ns import qn
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office


def _mixed_report():
    stream = BytesIO()
    c = Canvas(stream, pagesize=(600, 720), invariant=True)

    def picture(x, y, w, h, color):
        with Image.new("RGB", (120, 80), color) as image:
            c.drawImage(ImageReader(image), x, y, w, h)

    def grid(x, y, name):
        c.setFont("Helvetica", 11)
        c.grid([x, x+138, x+232], [y+30*i for i in range(5)])
        for i in range(4):
            c.drawString(x+6, y+101-30*i, f"{name}{i}")
            c.drawRightString(x+226, y+101-30*i, f"{(i+1)*73}.00")

    c.setFont("Helvetica-Bold", 18)
    c.drawString(36, 675, "Quarterly figures")
    picture(36, 480, 196, 150, "#196780")
    picture(362, 280, 196, 150, "#B36D15")
    c.setFont("Helvetica", 11)
    for i in range(7):
        c.drawString(254, 609-18*i, f"East{i} Product demand in the coastal region.")
        c.drawString(36, 408-18*i, f"West{i} New orders in the western region.")
    grid(36, 90, "EastNet")
    grid(326, 90, "WestNet")
    c.drawString(36, 36, "CloseOne")
    c.showPage()

    grid(36, 535, "Spring")
    grid(326, 326, "Summer")
    grid(36, 117, "Autumn")
    picture(326, 535, 232, 120, "#5C6F93")
    picture(36, 326, 232, 120, "#08725A")
    picture(326, 117, 232, 120, "#D03851")
    c.drawString(36, 36, "CloseTwo")
    c.showPage()

    c.setPageSize((600, 1080))
    c.setFont("Helvetica", 6.5)
    for i in range(128):
        for x, label in [(36, "Left"), (310, "Right")]:
            c.drawString(x, 1040-8*i, f"{label}{i:03d} Commercial shipments by district and date of sale.")
    c.save()
    return stream.getvalue()


def _word(source, **options):
    [(_, package)] = office.process("pdf-word", [("mixed.pdf", source)], options)
    return Document(BytesIO(package))


class TestMixedWordLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = _mixed_report()
        cls.doc = _word(cls.source)

    def test_multiple_tables_and_pictures_keep_original_page_coordinates(self):
        self.assertEqual(len(self.doc.sections), 3)
        self.assertEqual([table.cell(0, 0).text for table in self.doc.tables],
                         ["EastNet0", "WestNet0", "Spring0", "Summer0", "Autumn0"])
        self.assertEqual(len(self.doc.inline_shapes), 5)
        grid_positions = []
        for table in self.doc.tables:
            pos, = table._tbl.xpath("./w:tblPr/w:tblpPr")
            grid_positions.append(tuple(int(pos.get(qn("w:tblp"+k))) / 20 for k in "XY"))
            self.assertEqual([c.width.pt for c in table.columns], [138, 94])
            look, = table._tbl.xpath("./w:tblPr/w:tblLook")
            self.assertEqual(dict(look.attrib), {qn("w:val"): "04A0"})
        self.assertEqual(grid_positions, [(36, 510), (326, 510), (36, 65), (326, 274), (36, 483)])
        pictures = self.doc._element.xpath(".//w:p[w:r/w:drawing]/w:pPr/w:framePr")
        self.assertEqual([tuple(int(p.get(qn("w:"+k))) / 20 for k in "xy") for p in pictures],
                         [(36, 90), (362, 290), (326, 65), (36, 274), (326, 483)])
        prose = [p for p in self.doc.paragraphs if p.text.startswith(("East", "West"))]
        self.assertEqual(len(prose), 14)
        for p in prose:
            frame, = p._p.xpath("./w:pPr/w:framePr")
            self.assertEqual(int(frame.get(qn("w:x"))) / 20, 254 if p.text.startswith("East") else 36)

    def test_dense_prose_preserves_spaces_order_and_line_pitch(self):
        columns = [p for p in self.doc.paragraphs if p.text.startswith(("Left", "Right"))]
        self.assertEqual(len(columns), 8)
        lines = [line for p in columns for line in p.text.splitlines()]
        self.assertEqual(lines, [f"{label}{i:03d} Commercial shipments by district and date of sale."
                                 for label in ("Left", "Right") for i in range(128)])
        for p in columns:
            self.assertEqual(p.runs[0].font.size.pt, 6.5)
            self.assertEqual(p.paragraph_format.line_spacing.pt, 8)
            self.assertTrue(p._p.xpath("./w:pPr/w:framePr"))
        editable = _word(self.source, pages="3", conversionMode="editable")
        self.assertFalse(editable.tables)
        self.assertFalse(editable._element.xpath(".//w:framePr"))
        self.assertEqual([p.text for p in editable.paragraphs], lines)

    def test_small_borderless_numeric_table_still_yields_real_cells(self):
        stream = BytesIO()
        c = Canvas(stream, pagesize=(400, 250), invariant=True)
        c.setFont("Helvetica", 6.5)
        for i in range(5):
            c.drawString(20, 220-10*i, f"Budget by region for city {i}")
            c.drawString(200, 220-10*i, f"000{i}")
            c.drawString(290, 220-10*i, "11.50")
        c.save()
        table, = _word(stream.getvalue()).tables
        self.assertEqual(len(table.rows), 5)
        self.assertEqual([cell.text for cell in table.rows[3].cells],
                         ["Budget by region for city 3", "0003", "11.50"])
        self.assertFalse(table._tbl.xpath("./w:tblPr/w:tblpPr"))

    def test_unsafe_anchors_preserve_flow_and_do_not_combine_unrelated_runs(self):
        box = (0, 0, 600, 720)

        def grid(top, rows):
            return office._Table([["Code", "Value"] for _ in range(rows)], [30, 120, 230],
                                 [top+18*i for i in range(rows+1)], ruled=True)

        self.assertFalse(office._word_anchors([grid(30, 4), grid(40, 4)], box, "auto", False))
        self.assertFalse(office._word_anchors([grid(30, 14), grid(350, 12)], box, "auto", False))
        self.assertFalse(office._word_anchors([grid(30, 4), grid(300, 4)], box, "editable", False))
        lines = [office._Text("Unit", (30, n*14, 104, n*14+11), prose_column=True) for n in range(8)]
        lines[3].confidence = .80
        lines[5].style = office._Style(bold=True)
        self.assertEqual(list(office._word_columns(lines)), lines)

    def test_multiline_table_needs_space_and_flowing_tables_stay_separate(self):
        box = (0, 0, 600, 720)
        grids = [office._Table([["Item", "Kind"], ["A", "Heavy\nsteel"]], [x, x+80, x+210],
                               [50, 90, 140], ruled=True) for x in (20, 310)]
        self.assertTrue(office._word_anchors(grids, box, "auto", False))
        grids[0].ys[-1] = 110
        self.assertFalse(office._word_anchors(grids, box, "auto", False))
        doc = Document()
        office._word_blocks(doc, grids, box, True, mode="editable")
        self.assertEqual([node.tag for node in doc._element.body][:3],
                         [qn("w:tbl"), qn("w:p"), qn("w:tbl")])
        self.assertEqual(doc.paragraphs[0].paragraph_format.line_spacing.pt, 4)
        self.assertEqual(doc.tables[1].cell(1, 1).text, "Heavy\nsteel")

    def test_frame_follows_style_and_pagination_but_precedes_spacing(self):
        doc = Document()
        paragraph = doc.add_paragraph("Body", style="Body Text")
        paragraph.paragraph_format.keep_with_next = True
        office._position_word_paragraph(paragraph, (20, 30, 120, 45), (0, 0, 350, 260))
        self.assertEqual([item.tag for item in paragraph._p.pPr],
                         [qn("w:"+s) for s in ("pStyle", "keepNext", "framePr", "spacing", "ind")])


if __name__ == "__main__":
    unittest.main()
