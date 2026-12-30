"""Business print cases with local-only renderers and generated samples."""
from io import BytesIO
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from openpyxl import Workbook
from pptx import Presentation
from pptx.chart.data import ChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.oxml.xmlchemy import OxmlElement as Drawing
from pptx.util import Inches
from pypdf import PdfReader

from backend import pdf_office_import as office
from backend.pdf_print_slides import _chart_number


def save(document):
    out = BytesIO()
    document.save(out)
    return out.getvalue()


def redline():
    doc = Document()
    p = doc.add_paragraph("PRICE ")
    for i, (action, text) in enumerate((("del", "OLD"), ("ins", "CURRENT"), ("moveTo", "TERMS"))):
        tag = OxmlElement("w:" + action)
        tag.set(qn("w:id"), str(i))
        run = OxmlElement("w:r")
        value = OxmlElement("w:delText" if action == "del" else "w:t")
        value.text = text
        run.append(value)
        tag.append(run)
        p._p.append(tag)
    grid = doc.add_table(rows=2, cols=1)
    grid.cell(0, 0).text = "REMOVED-ROW"
    grid.cell(1, 0).text = "KEPT-ROW"
    grid.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:del"))
    return save(doc)


def chart_source(*, labels=False, legend=False, axis=True, line=False, adjust=None):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    chart_data = ChartData()
    chart_data.categories = ["NORTH", "SOUTH", "EAST", "WEST"]
    chart_data.add_series("COST-INTERNAL", [.165, .255, .115, .175] if line else [173264,195147,187634,257831])
    kind = XL_CHART_TYPE.LINE_MARKERS if line else XL_CHART_TYPE.COLUMN_CLUSTERED
    chart = slide.shapes.add_chart(kind, Inches(1), Inches(1), Inches(8), Inches(5), chart_data).chart
    chart.has_legend = legend
    if not axis:
        chart._chartSpace.find(".//{*}valAx/{*}delete").set("val", "1")
    chart.plots[0].has_data_labels = labels
    if labels and line:
        chart.plots[0].data_labels.number_format = "0.0%"
        chart.plots[0].data_labels.number_format_is_linked = False
    if adjust:
        adjust(chart._chartSpace)
    return save(deck)


class PrintBusinessRules(unittest.TestCase):
    def test_final_accepts_inline_and_row_revisions_in_private_copy_only(self):
        source = redline()
        for final in (True, False):
            features = set()
            result = office._prepare(source, ".docx", "auto", "auto", final=final, features=features)
            self.assertIn("Word 修订", features)
            with ZipFile(BytesIO(result)) as archive:
                xml = archive.read("word/document.xml")
            for token in (b"CURRENT", b"TERMS", b"KEPT-ROW"):
                self.assertIn(token, xml)
            for token in (b"OLD", b"REMOVED-ROW", b"<w:ins", b"<w:del", b"<w:moveTo"):
                self.assertEqual(token in xml, not final)
        with self.assertRaisesRegex(ValueError, "选项"):
            office.export_pdf("case.docx", source, {"revisionMode": "invalid"})

    @patch.object(office, "_soffice", return_value=None)
    def test_unavailable_renderer_does_not_print_unsafe_values_or_drop_required_fields(self, _):
        def blocked(filename, source):
            with self.assertRaisesRegex(ValueError, "LibreOffice"):
                office.export_pdf(filename, source, {"officeEngine": "simple"})

        blocked("contract.docx", redline())
        for tag in ("footnoteReference", "endnoteReference", "fldSimple"):
            doc = Document()
            doc.sections[0].footer.paragraphs[0].add_run()._r.append(OxmlElement("w:" + tag))
            blocked("foot.docx", save(doc))
        for pattern in (";;;", "#,##0.00,", "0,,", "0.00;[Red](0.00)"):
            book = Workbook()
            book.active["A1"].value = 1250000
            book.active["A1"].number_format = pattern
            blocked("ledger.xlsx", save(book))
        book = Workbook()
        book.active.print_title_rows = "1:1"
        book.active["A1"] = "TOP"
        blocked("ledger.xlsx", save(book))
        deck = Presentation()
        page = deck.slides.add_slide(deck.slide_layouts[6])
        group = page.shapes.add_group_shape()
        group.shapes.add_textbox(0, 0, Inches(2), Inches(1)).text = "Review"
        group.left = Inches(4)
        blocked("board.pptx", save(deck))

    def print_chart(self, **options):
        pdf = office.export_pdf("chart.pptx", chart_source(**options), {"officeEngine": "simple"})
        return PdfReader(BytesIO(pdf)).pages[0]

    def test_visible_and_hidden_shapes_on_master_are_filtered_before_rendering(self):
        deck = Presentation()
        page = deck.slides.add_slide(deck.slide_layouts[6])
        master = deck.slide_master._element.find("{*}cSld/{*}spTree")
        for i, text in enumerate(("MASTER-REQUIRED", "MASTER-HIDDEN")):
            shape = page.shapes.add_textbox(0, 0, Inches(2), Inches(1))
            shape.text = text
            props = shape._element.find(".//{*}cNvPr")
            props.set("id", str(100+i))
            props.set("hidden", str(i))
            master.append(shape._element)
        features = set()
        data = office._prepare(save(deck), ".pptx", "auto", "auto", lightweight=True, features=features)
        self.assertIn("母版或版式图形", features)
        with ZipFile(BytesIO(data)) as archive:
            xml = archive.read("ppt/slideMasters/slideMaster1.xml")
        self.assertIn(b"MASTER-REQUIRED", xml)
        self.assertNotIn(b"MASTER-HIDDEN", xml)

    def test_disabled_labels_and_legend_do_not_expose_cache_even_with_visible_axis(self):
        for visible in (True, False):
            with self.subTest(axis=visible):
                text = self.print_chart(axis=visible).extract_text()
                for cached in ("COST-INTERNAL", "173264", "195147", "187634", "257831"):
                    self.assertNotIn(cached, text)
                self.assertIn("NORTH", text)

    def test_deleted_point_and_legend_entry_override_enabled_labels(self):
        def suppress(root):
            for parent, tag in (("legend", "legendEntry"), ("dLbls", "dLbl")):
                entry = Drawing("c:" + tag)
                for prop, value in (("idx", "0"), ("delete", "1")):
                    node = Drawing("c:" + prop)
                    node.set("val", value)
                    entry.append(node)
                root.find(".//{*}" + parent).insert(0, entry)

        text = self.print_chart(labels=True, legend=True, adjust=suppress).extract_text()
        self.assertNotIn("173264", text)
        self.assertNotIn("COST-INTERNAL", text)
        self.assertIn("257831", text)

    def test_percentage_line_chart_has_vector_segments_and_formatted_labels(self):
        page = self.print_chart(labels=True, legend=True, line=True)
        text = page.extract_text()
        for token in ("COST-INTERNAL", "16.5%", "25.5%", "11.5%", "17.5%"):
            self.assertIn(token, text)
        self.assertNotIn("0.165", text)
        self.assertGreaterEqual(sum(op == b"l" for _, op in page.get_contents().operations), 3)

    def test_format_section_scaling_rounding_and_hidden_values(self):
        self.assertEqual(_chart_number(0.1445, "0.0%"), "14.5%")
        self.assertEqual(_chart_number(1250000, "#,##0.00,"), "1,250.00")
        self.assertEqual(_chart_number(-51.75, "0.00;(0.00)"), "(51.75)")
        self.assertEqual(_chart_number(1234, ";;;"), "")


if __name__ == "__main__":
    unittest.main()
