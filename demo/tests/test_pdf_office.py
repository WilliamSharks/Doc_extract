"""Round-trip offline samples without desktop Office, network or persistent output."""
from io import BytesIO
from datetime import datetime
import unittest
from unittest.mock import patch

from docx import Document
from docx.shared import Inches as WordInches
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as ExcelImage
import pdfplumber
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_office as office


def _save(doc):
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def _picture():
    stream = BytesIO()
    with Image.new("RGB", (120, 60), "#106B79") as im:
        im.save(stream, "PNG")
    stream.seek(0)
    return stream


def _source():
    stream = BytesIO()
    pdf = Canvas(stream, pagesize=(420, 360))
    pdf.setFont(office._font(), 14)
    pdf.drawString(30, 310, "季度销售")
    pdf.grid([30, 170, 310], [200, 240, 280])
    for y, row in ((255, ("项目", "记录")), (215, ("销售一组", "=1+2"))):
        for x, text in zip((38, 178), row):
            pdf.drawString(x, y, text)
    pdf.drawString(30, 160, "制表人")
    pdf.showPage()
    pdf.setFont(office._font(), 14)
    pdf.drawString(30, 300, "下一页")
    pdf.showPage()
    pdf.drawImage(ImageReader(_picture()), 30, 50, width=320, height=160)
    pdf.save()
    return stream.getvalue()


def _merged_report():
    stream = BytesIO()
    c = Canvas(stream, pagesize=(420, 300))
    c.setFont("Helvetica-Bold", 18)
    c.setFillColorRGB(0, .2, .4)
    c.drawString(28, 262, "Quarterly report")
    c.drawImage(ImageReader(_picture()), 320, 240, width=62, height=31)
    c.setFillColorRGB(0, 0, 0)
    c.setFont("Helvetica", 12)
    c.grid([30, 230, 340], [100, 140, 180, 220])
    c.line(130, 100, 130, 180)
    for x, y, value in [(40, 193, "Merged title"), (240, 193, "Total"),
                        (40, 153, "Group"), (140, 153, "ID"), (240, 153, "Amount"),
                        (40, 113, "A"), (140, 113, "0009"), (240, 113, "98.70")]:
        c.drawString(x, y, value)
    c.save()
    return stream.getvalue()


class OfficeConversionTests(unittest.TestCase):
    def setUp(self):
        network = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.addCleanup(network.assert_not_called)

    def convert(self, action, name, content, **options):
        [(filename, output)] = office.process(action, [(name, content)], options)
        self.assertTrue(filename.endswith(office._FORMATS[action][1]))
        return output

    def pdf_contents(self, data):
        self.assertTrue(data.startswith(b"%PDF-"))
        with pdfplumber.open(BytesIO(data)) as book:
            return [(p.extract_text(), len(p.images)) for p in book.pages]

    def test_word_native_tables_and_page_selection_without_ocr(self):
        with patch.object(office, "_ocr") as ocr:
            result = self.convert("pdf-word", "报表.PDF", _source(), pages="2,1", ocr=True)
            ocr.assert_not_called()
        word = Document(BytesIO(result))
        lines = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertEqual(lines, ["下一页", "季度销售", "制表人"])
        self.assertEqual(word.tables[0].cell(1, 0).text, "销售一组")
        self.assertEqual(word.tables[0].cell(1, 1).text, "=1+2")

    def test_excel_tables_and_literal_formulas(self):
        data = self.convert("pdf-excel", "报表.pdf", _source(), pages="2,1")
        result = load_workbook(BytesIO(data))
        self.assertEqual(result.sheetnames, ["第2页", "第1页"])
        self.assertEqual(result.active["A1"].value, "下一页")
        self.assertEqual(result["第1页"]["A3"].value, "销售一组")
        val = result["第1页"]["B3"]
        self.assertEqual((val.value, val.data_type), ("=1+2", "s"))
        result.close()

    def test_ppt_preserves_one_picture_per_selected_page(self):
        data = self.convert("pdf-ppt", "报表.pdf", _source(), pages="1,3")
        result = Presentation(BytesIO(data))
        self.assertEqual(len(result.slides), 2)
        for slide in result.slides:
            self.assertEqual(len(slide.shapes), 1)
            self.assertGreater(len(slide.shapes[0].image.blob), 100)

    def test_editable_powerpoint_contains_native_cells_text_and_graphics(self):
        output = self.convert("pdf-ppt", "slides.pdf", _merged_report(), editable=True)
        slide = Presentation(BytesIO(output)).slides[0]
        [title] = [shape for shape in slide.shapes if shape.has_text_frame]
        self.assertEqual(title.text, "Quarterly report")
        font = title.text_frame.paragraphs[0].runs[0].font
        self.assertTrue(font.bold)
        self.assertEqual((font.name, str(font.color.rgb)), ("Arial", "003366"))
        [grid] = [shape.table for shape in slide.shapes if shape.has_table]
        self.assertEqual((grid.cell(0, 0).span_width, grid.cell(0, 0).text), (2, "Merged title"))
        self.assertEqual(grid.cell(2, 2).text, "98.70")
        with Image.open(BytesIO(slide.shapes[0].image.blob)) as image:
            # The title was removed from the background. Its adjacent figure remains.
            self.assertGreater(image.crop((54, 40, 420, 85)).convert("L").getextrema()[0], 245)
            self.assertLess(image.crop((650, 65, 750, 104)).convert("L").getextrema()[1], 185)

    def test_word_and_excel_retain_merged_headers_fonts_and_images(self):
        pdf = _merged_report()
        word = Document(BytesIO(self.convert("pdf-word", "data.pdf", pdf)))
        self.assertEqual(len(word.inline_shapes), 1)
        self.assertEqual(word.tables[0].cell(0, 1).text, "Merged title")
        self.assertEqual(word.tables[0].cell(2, 1).text, "0009")
        [title] = [p for p in word.paragraphs if p.text]
        font = title.runs[0].font
        self.assertEqual((font.name, font.size.pt, font.bold, str(font.color.rgb)), ("Arial", 18, True, "003366"))
        self.assertTrue(word.sections[0].page_width > word.sections[0].page_height)
        sheet = load_workbook(BytesIO(self.convert("pdf-excel", "data.pdf", pdf))).active
        self.assertEqual(len(sheet._images), 1)
        [merged] = sheet.merged_cells.ranges
        self.assertEqual((merged.min_col, merged.max_col), (1, 2))
        self.assertEqual(sheet.cell(merged.min_row + 2, 2).value, "0009")

    def test_borderless_columns_use_position_instead_of_guessing_from_spaces(self):
        source = BytesIO()
        c = Canvas(source, pagesize=(420, 300))
        for y, row in ((260, ["Office name", "Postal code", "Total"]),
                       (241, ["New York", "00205", "=1+2"]), (221, ["San Diego", "90001", "3.40"])):
            for x, text in zip((30, 165, 300), row):
                c.drawString(x, y, text)
        c.save()
        sheet = load_workbook(BytesIO(self.convert("pdf-excel", "t.pdf", source.getvalue()))).active
        self.assertEqual(sheet["A2"].value, "New York")
        self.assertEqual(sheet["B2"].value, "00205")
        self.assertEqual((sheet["C2"].value, sheet["C2"].data_type), ("=1+2", "s"))

    def test_ocr_geometry_to_native_table_in_all_editable_formats(self):
        lines = [office._Text(val, (x, y, x+140, y+32)) for y, row in (
            (150, ("合同编号", "金额")), (201, ("0008", "=1+2"))) for x, val in zip((110, 510), row)]
        with patch.object(office, "_ocr", return_value=lines) as ocr:
            def read(action):
                return BytesIO(self.convert(action, "scan.pdf", _source(), pages="3", ocr=True, editable=True))
            ws = load_workbook(read("pdf-excel")).active
            self.assertEqual((ws["A2"].value, ws["B2"].value, ws["B2"].data_type), ("0008", "=1+2", "s"))
            self.assertEqual(Document(read("pdf-word")).tables[0].cell(0, 1).text, "金额")
            shapes = Presentation(read("pdf-ppt")).slides[0].shapes
            self.assertEqual(next(s.table for s in shapes if s.has_table).cell(1, 0).text, "0008")
            self.assertEqual(ocr.call_count, 3)

    def test_scan_falls_back_to_image_unless_ocr_enabled_for_ppt(self):
        with patch.object(office, "_ocr") as ocr:
            ppt = Presentation(BytesIO(self.convert("pdf-ppt", "scan.pdf", _source(), pages="3", editable=True)))
            self.assertGreater(len(ppt.slides[0].shapes[0].image.blob), 100)
            ocr.assert_not_called()

    def test_scan_without_ocr_and_missing_engine(self):
        source = _source()
        word = self.convert("pdf-word", "报表.pdf", source, pages="3")
        self.assertEqual(len(Document(BytesIO(word)).inline_shapes), 1)
        excel = self.convert("pdf-excel", "报表.pdf", source, pages="3")
        self.assertEqual(len(load_workbook(BytesIO(excel)).active._images), 1)
        with patch.object(office, "_rapid_engine", return_value=None), \
                patch.object(office.shutil, "which", return_value=None), patch.object(office, "warn") as notes:
            result = self.convert("pdf-word", "报表.pdf", source, pages="3", ocr=True)
            word = Document(BytesIO(result))
            self.assertEqual(len(word.inline_shapes), 1)
            self.assertIn("OCR 引擎", word.paragraphs[-1].text)
            self.assertIn("第 3 页", notes.call_args.args[0])

    def test_ocr_only_for_scanned_pages(self):
        with patch.object(office, "_ocr", return_value=["扫描内容", "=SUM(A1:A2)"]) as ocr:
            word = self.convert("pdf-word", "报表.pdf", _source(), pages="2-3", ocr=True)
            book = self.convert("pdf-excel", "报表.pdf", _source(), pages="2-3", ocr=True)
            self.assertEqual(ocr.call_count, 2)
        self.assertIn("扫描内容", [p.text for p in Document(BytesIO(word)).paragraphs])
        self.assertEqual(load_workbook(BytesIO(book))["第3页"]["A2"].data_type, "s")

    def test_word_pdf_with_chinese_image_and_table(self):
        word = Document()
        word.add_heading("合同内容", 1)
        word.add_picture(_picture(), width=WordInches(1))
        table = word.add_table(2, 2)
        table.cell(0, 0).text = "名称"
        table.cell(1, 1).text = "125.50"
        word.add_page_break()
        word.add_paragraph("第二页")
        result = self.convert("word-pdf", "合同.docx", _save(word))
        pages = self.pdf_contents(result)
        self.assertEqual(len(pages), 2)
        self.assertIn("合同内容", pages[0][0])
        self.assertIn("名称", pages[0][0])
        self.assertIn("125.50", pages[0][0])
        self.assertIn("第二页", pages[1][0])
        self.assertEqual(pages[0][1], 1)
        editable = Document(BytesIO(self.convert("pdf-word", "合同.pdf", result)))
        self.assertEqual(len(editable.inline_shapes), 1)

    def test_word_explicit_break_inside_a_paragraph(self):
        from docx.enum.text import WD_BREAK
        doc = Document()
        p = doc.add_paragraph("第一页")
        p.add_run().add_break(WD_BREAK.PAGE)
        p.add_run("第二页")
        pages = self.pdf_contents(self.convert("word-pdf", "多页.docx", _save(doc)))
        self.assertEqual([p[0] for p in pages], ["第一页", "第二页"])

    def test_excel_pdf_with_sheets_pagination_image_and_formula(self):
        book = Workbook()
        book.active.title = "业务表"
        book.active.append(["编号", "销售额"])
        book.active.append(["0007", "=1+2"])
        book.active.append([123, .086])
        book.active["A3"].number_format = "00000"
        book.active["B3"].number_format = "0.0%"
        book.active.add_image(ExcelImage(_picture()), "D3")
        for i in range(40):
            book.active.append([i, f"明细{i}"])
        book.create_sheet("汇总").append(["本年合计", 0])
        book.create_sheet("内部").sheet_state = "hidden"
        pages = self.pdf_contents(self.convert("excel-pdf", "核算.xlsx", _save(book)))
        text = "\n".join(p[0] for p in pages)
        for literal in ("业务表", "0007", "=1+2", "00123", "8.6%", "明细39", "本年合计", "汇总"):
            self.assertIn(literal, text)
        self.assertNotIn("内部", text)
        self.assertEqual(sum(p[1] for p in pages), 1)

    def test_powerpoint_pdf_with_slide_table_and_picture(self):
        slides = Presentation()
        one = slides.slides.add_slide(slides.slide_layouts[0])
        one.shapes.title.text = "季度展示"
        two = slides.slides.add_slide(slides.slide_layouts[6])
        shape = two.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(6), Inches(2))
        shape.table.cell(1, 0).text = "进展"
        two.shapes.add_picture(_picture(), Inches(1), Inches(4))
        pages = self.pdf_contents(self.convert("ppt-pdf", "演示.pptx", _save(slides)))
        self.assertEqual(len(pages), 2)
        self.assertIn("季度展示", pages[0][0])
        self.assertIn("进展", pages[1][0])
        self.assertEqual(pages[1][1], 1)

    def test_neutral_errors_and_size_guards(self):
        with self.assertRaisesRegex(ValueError, "页码"):
            self.convert("pdf-word", "报表.pdf", _source(), pages="4")
        with self.assertRaisesRegex(ValueError, "转换失败"):
            self.convert("word-pdf", "报表.docx", b"not a real file")
        with self.assertRaisesRegex(ValueError, "图片过大"):
            office._Budget().image(12000, 12000)
        with patch.object(office, "_MAX_OUTPUT", 100):
            with self.assertRaisesRegex(ValueError, "超过"):
                self.convert("pdf-excel", "报表.pdf", _source(), pages="1")

    def test_multiple_files_safe_distinct_names(self):
        file = ("../../明细.pdf", _source())
        result = office.process("pdf-word", [file, file], {"pages": "2"})
        self.assertEqual([name for name, _ in result], ["明细.docx", "明细_2.docx"])

    def test_visible_boxes_respect_offsets_rotation_and_sliced_streams(self):
        source = BytesIO()
        c = Canvas(source, pagesize=(600, 440))
        c.drawString(30, 290, "LEFT_123")
        c.drawString(360, 290, "RIGHT_789")
        c.grid([320, 410, 520], [110, 145, 180])
        c.drawString(330, 150, "PRIVATE")
        c.drawImage(ImageReader(_picture()), 390, 55, 64, 32)
        c.save()
        for angle in (0, 90, 180, 270):
            writer = PdfWriter()
            page = writer.add_page(PdfReader(BytesIO(source.getvalue())).pages[0])
            page.mediabox.lower_left = (-40, -50)
            page.cropbox.lower_left = (0, 0)
            page.cropbox.upper_right = (300, 440)
            page.rotate(angle)
            data = BytesIO()
            writer.write(data)
            with self.subTest(angle=angle):
                word = Document(BytesIO(self.convert("pdf-word", "a.pdf", data.getvalue())))
                self.assertEqual([p.text for p in word.paragraphs], ["LEFT_123"])
                self.assertEqual((len(word.tables), len(word.inline_shapes)), (0, 0))
                slide = Presentation(BytesIO(self.convert("pdf-ppt", "a.pdf", data.getvalue(), editable=True)))
                self.assertEqual([s.text for s in slide.slides[0].shapes], ["LEFT_123"])
                ws = load_workbook(BytesIO(self.convert("pdf-excel", "a.pdf", data.getvalue()))).active
                self.assertEqual(list(ws.values), [("LEFT_123",)])

    def test_equal_media_and_crop_clipped_with_half_open_boundary(self):
        source = BytesIO()
        c = Canvas(source, pagesize=(600, 440))
        c.setFont("Courier", 20)
        c.drawString(282, 300, "ABCD")
        c.save()
        writer = PdfWriter()
        for start in (0, 300):
            page = writer.add_page(PdfReader(BytesIO(source.getvalue())).pages[0])
            page.mediabox.lower_left = (start, 0)
            page.mediabox.upper_right = (start+300, 440)
        data = BytesIO()
        writer.write(data)
        output = self.convert("pdf-word", "split.pdf", data.getvalue())
        self.assertEqual([p.text for p in Document(BytesIO(output)).paragraphs if p.text], ["A", "BCD"])

    def test_mixed_page_ocr_deduplicates_page_number_and_preserves_blank(self):
        source = BytesIO()
        c = Canvas(source, pagesize=(600, 440))
        c.drawImage(ImageReader(_picture()), 0, 0, 600, 440)
        c.drawString(300, 20, "1")
        c.showPage()
        c.showPage()
        c.drawString(80, 380, "Last")
        c.save()
        content = source.getvalue()
        lines = [office._Text("Invoice 1234.50", (100, 250, 460, 288)),
                 office._Text("1", (780, 1071, 796, 1097))]
        with patch.object(office, "_ocr", return_value=lines) as ocr:
            def read(action):
                return BytesIO(self.convert(action, "mixed.pdf", content, ocr=True, conversionMode="auto"))
            doc = Document(read("pdf-word"))
            self.assertEqual(len(doc.sections), 3)
            self.assertEqual([p.text for p in doc.paragraphs if p.text], ["Invoice 1234.50", "1", "Last"])
            book = load_workbook(read("pdf-excel"))
            self.assertEqual(list(book.worksheets[0].values), [("Invoice 1234.50",), ("1",)])
            self.assertEqual(list(book.worksheets[1].values), [])
            self.assertEqual(book.worksheets[2]["A1"].value, "Last")
            slides = Presentation(read("pdf-ppt")).slides
            self.assertEqual(len(slides), 3)
            self.assertCountEqual([s.text for s in slides[0].shapes if s.has_text_frame], ["Invoice 1234.50", "1"])
            self.assertEqual(len(slides[1].shapes), 0)
            self.assertEqual(ocr.call_count, 3)

    def test_failed_scan_retains_image_warning_and_other_pages(self):
        with patch.object(office, "_ocr", return_value=[]), patch.object(office, "warn") as notes:
            def read(action):
                return BytesIO(self.convert(action, "mixed.pdf", _source(), pages="3,2", ocr=True, editable=True))
            word = Document(read("pdf-word"))
            self.assertEqual(len(word.inline_shapes), 1)
            self.assertIn("第 3 页", word.paragraphs[1].text)
            self.assertEqual(word.paragraphs[-1].text, "下一页")
            book = load_workbook(read("pdf-excel"))
            self.assertEqual(len(book.active._images), 1)
            self.assertIn("保留原图", book.active.cell(book.active.max_row, 1).value)
            slides = Presentation(read("pdf-ppt")).slides
            self.assertEqual(len(slides), 2)
            self.assertIn("第 3 页", slides[0].notes_slide.notes_text_frame.text)
            self.assertTrue(notes.called)
        with patch.object(office, "_ocr", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.convert("pdf-word", "mixed.pdf", _source(), pages="3", ocr=True)

    def test_dual_columns_vector_figures_and_layout(self):
        source = BytesIO()
        c = Canvas(source, pagesize=(600, 440))
        for i in range(3):
            for x, label in [(30, "left"), (320, "right")]:
                c.drawString(x, 410-i*20, f"Example text in the {label} column, line {i}")
        c.showPage()
        c.drawString(20, 390, "Quarterly totals")
        c.setFillColorRGB(.1, .3, .8)
        for i in range(3):
            c.rect(30+120*i, 45, 60, 50*(i+1), stroke=0, fill=1)
        c.save()
        def read(action, **kw):
            return BytesIO(self.convert(action, "report.pdf", source.getvalue(), **kw))
        doc = Document(read("pdf-word", conversionMode="editable"))
        self.assertFalse(doc.tables)
        self.assertEqual([p.text.split()[4] for p in doc.paragraphs[:6]], ["left"]*3 + ["right"]*3)
        self.assertEqual(len(doc.inline_shapes), 1)
        sheet = load_workbook(read("pdf-excel", pages="2")).active
        self.assertEqual(len(sheet._images), 1)
        slide = Presentation(read("pdf-ppt", pages="2", conversionMode="auto")).slides[0]
        self.assertEqual([s.shape_type.name for s in slide.shapes], ["AUTO_SHAPE"]*3 + ["TEXT_BOX"])
        with patch.object(office, "_ocr") as ocr:
            doc = Document(read("pdf-word", conversionMode="layout", ocr=True))
            self.assertEqual(len(doc.inline_shapes), 2)
            self.assertFalse(any(p.text for p in doc.paragraphs))
            self.assertEqual(len(load_workbook(read("pdf-excel", conversionMode="layout")).active._images), 1)
            slide = Presentation(read("pdf-ppt", conversionMode="layout")).slides[0]
            self.assertEqual([s.shape_type.name for s in slide.shapes], ["PICTURE"])
            ocr.assert_not_called()

    def test_excel_opt_in_typed_columns_and_repeated_header_merge(self):
        source = BytesIO()
        c = Canvas(source, pagesize=(600, 440))
        for i, (amount, rate) in enumerate([("1,234.50", "23.0%"), ("89.42", "18.0%")]):
            c.grid([20, 120, 220, 320, 420, 540], [250, 285, 320])
            for j, row in enumerate([["Code", "Amount", "Percent", "Date", "Unsafe"],
                                     [f"0012{i}", amount, rate, "2026-12-27", "=1+2"]]):
                for k, val in enumerate(row):
                    c.drawString(28+100*k, 301-35*j, val)
            c.showPage()
        c.save()
        def read(**options):
            return load_workbook(BytesIO(self.convert("pdf-excel", "amounts.pdf", source.getvalue(), **options)))
        raw = read()
        self.assertEqual(len(raw.sheetnames), 2)
        self.assertEqual(raw.active["B2"].value, "1,234.50")
        book = read(inferTypes=True, mergeTables=True)
        self.assertEqual(len(book.sheetnames), 1)
        ws = book.active
        self.assertEqual(ws.max_row, 3)
        self.assertAlmostEqual(ws["B2"].value + ws["B3"].value, 1323.92)
        self.assertEqual((ws["A2"].value, ws["C2"].value, ws["C2"].number_format), ("00120", .23, "0.0%"))
        self.assertEqual(ws["D2"].value, datetime(2026, 12, 27))
        self.assertEqual((ws["E2"].value, ws["E2"].data_type), ("=1+2", "s"))
