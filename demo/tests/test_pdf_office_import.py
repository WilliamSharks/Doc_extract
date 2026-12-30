"""Use generated fixtures only. Set PDF_TOOLS_TEST_NATIVE=1 for real Office round trips."""
from datetime import date
from io import BytesIO
import os
import unittest
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.styles import PatternFill
from PIL import Image
from pptx import Presentation
from pypdf import PdfReader

from backend import pdf_office_import as office


def _save(obj):
    stream = BytesIO()
    obj.save(stream)
    return stream.getvalue()


def _sample():
    book = Workbook()
    sheet = book.active
    sheet.title = "Visible"
    sheet.column_dimensions["A"].width = 22
    sheet.append(["Quarterly report", None, None, "HIDDEN-COLUMN"])
    sheet.merge_cells("A1:C1")
    sheet["A1"].fill = PatternFill("solid", fgColor="ECECEC")
    sheet.append([date(2025, 5, 4), 0.375, 7])
    sheet["B2"].number_format = "0.0%"
    sheet["C2"].number_format = "0000"
    sheet.append(["=40+2", "=20+3"])
    sheet.append(["HIDDEN-ROW"])
    sheet.row_dimensions[4].hidden = True
    sheet.column_dimensions["D"].hidden = True
    picture = BytesIO()
    with Image.new("RGB", (50, 26), "green") as image:
        image.save(picture, "PNG")
    picture.seek(0)
    sheet.add_image(ExcelImage(picture), "A5")
    sheet.page_setup.orientation = "landscape"
    hidden = book.create_sheet("Hidden")
    hidden["A1"] = "HIDDEN-SHEET"
    hidden.sheet_state = "hidden"
    return _save(book)


def _table():
    book = Workbook()
    for row in range(1, 111):
        book.active.append([f"R{row}C{column}" for column in range(1, 15)])
    return _save(book)


def _replace_part(source, name, edit):
    result = BytesIO()
    with ZipFile(BytesIO(source)) as src, ZipFile(result, "w") as dst:
        for filename in src.namelist():
            data = src.read(filename)
            dst.writestr(filename, edit(data) if filename == name else data)
    return result.getvalue()


def _render(data, mode, direction, engine="simple"):
    result = office.export_pdf("a.xlsx", data, {
        "sheetMode": mode, "orientation": direction, "officeEngine": engine,
    })
    return PdfReader(BytesIO(result)).pages


class OfflineOfficeTests(unittest.TestCase):
    def test_font_diagnostics_prioritize_text_and_ignore_word_style_names(self):
        from backend.pdf_tool_inspect import _source_metrics
        doc = Document()
        doc.styles["Normal"].font.name = "AStyleFont"
        doc.add_paragraph().add_run("body").font.name = "MissingTestTypeface"
        doc.sections[0].header.paragraphs[0].add_run("label").font.name = "HeaderFont"
        fonts, _, _ = _source_metrics("document.docx", _save(doc))
        self.assertEqual(fonts[:2], ["HeaderFont", "MissingTestTypeface"])
        self.assertIn("AStyleFont", fonts)
        self.assertNotIn("Body Text", fonts)
        self.assertIn("Calibri", _source_metrics("print.xlsx", _sample())[0])

    def setUp(self):
        network = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.addCleanup(network.assert_not_called)

    def test_builtin_one_page_preserves_data_images_and_hides_private_cells(self):
        data = _replace_part(_sample(), "xl/worksheets/sheet1.xml",
                             lambda xml: xml.replace(b"<f>40+2</f><v></v>", b"<f>40+2</f><v>42</v>"))
        with patch.object(office, "_soffice", return_value=None):
            [page] = _render(data, "single", "auto", "auto")
        self.assertGreater(page.mediabox.width, page.mediabox.height)
        text = page.extract_text()
        for value in ("Visible", "Quarterly report", "2025-05-04", "37.5%", "0007", "42", "=20+3"):
            self.assertIn(value, text)
        self.assertNotIn("HIDDEN", text)
        self.assertTrue(page.images)

    def test_builtin_auto_width_single_and_paper_directions(self):
        data = _table()
        auto, width, single = [_render(data, mode, "portrait") for mode in ("auto", "width", "single")]
        self.assertGreater(len(auto), len(width))
        self.assertGreater(len(width), len(single))
        self.assertEqual(len(single), 1)
        for pages in (auto, width, single):
            text = "".join(p.extract_text() for p in pages)
            for value in ("R1C1", "R1C14", "R110C1", "R110C14"):
                self.assertIn(value, text)
            self.assertTrue(all(p.mediabox.width < p.mediabox.height for p in pages))
        [page] = _render(data, "single", "landscape")
        self.assertGreater(page.mediabox.width, page.mediabox.height)

    def test_width_override_keeps_drawing_and_disables_external_targets(self):
        book = Workbook()
        book.active["B4"] = "Click"
        book.active["B4"].hyperlink = "https://example.invalid/"
        data = office._prepare(_save(book), ".xlsx", "portrait", "width")
        with ZipFile(BytesIO(data)) as archive:
            self.assertFalse(any(b"example.invalid" in archive.read(p) for p in archive.namelist()))
        book = load_workbook(BytesIO(office._prepare(_sample(), ".xlsx", "portrait", "width")))
        try:
            sheet = book.active
            self.assertTrue(sheet.sheet_properties.pageSetUpPr.fitToPage)
            self.assertEqual(sheet.page_setup.orientation, "portrait")
            self.assertEqual((sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight), (1, 0))
            self.assertEqual(len(sheet._images), 1)
            self.assertNotEqual(sheet["A3"].data_type, "f")
        finally:
            book.close()

    def test_builtin_auto_preserves_saved_page_size_and_fit(self):
        book = load_workbook(BytesIO(_table()))
        sheet = book.active
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth = sheet.page_setup.fitToHeight = 1
        sheet.page_setup.orientation = "portrait"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_LETTER
        [page] = _render(_save(book), "auto", "auto")
        book.close()
        self.assertEqual((page.mediabox.width, page.mediabox.height), (612, 792))

    def test_block_external_field_instructions_only(self):
        doc = Document()
        doc.add_paragraph("DDE and macro notes")
        data = _save(doc)
        self.assertTrue(office._prepare(data, ".docx", "auto", "auto"))
        field = _replace_part(data, "word/document.xml", lambda xml: xml.replace(
            b"<w:t>DDE and macro notes</w:t>",
            b"<w:instrText>INCLUDE</w:instrText><w:instrText>TEXT example</w:instrText>"))
        with self.assertRaisesRegex(ValueError, "活动内容"):
            office._prepare(field, ".docx", "auto", "auto")

    @patch.object(office, "_soffice", return_value=None)
    def test_unavailable_renderer_and_invalid_options(self, _):
        for ext in (".docx", ".pptx"):
            self.assertIsNone(office.export_pdf("sample" + ext, b"", {"officeEngine": "auto"}))
            with self.assertRaisesRegex(ValueError, "LibreOffice"):
                office.export_pdf("sample" + ext, b"", {"officeEngine": "native"})
        for ext, stream in office._OLD.items():
            sample = office._OLE + stream.encode("utf-16le")
            with self.assertRaisesRegex(ValueError, "LibreOffice"):
                office.export_pdf("a" + ext, sample, {})
            with self.assertRaisesRegex(ValueError, "自动或高保真"):
                office.export_pdf("a" + ext, sample, {"officeEngine": "simple"})
            with self.assertRaisesRegex(ValueError, "旧版"):
                office.export_pdf("a" + ext, b"unrelated format", {})
        for key in ("sheetMode", "orientation", "officeEngine"):
            with self.assertRaisesRegex(ValueError, "选项"):
                office.export_pdf("a.xlsx", b"", {key: "--invalid"})

    def test_oversized_sheet_and_macros_are_rejected_before_rendering(self):
        book = Workbook()
        book.active["XFD10000"] = "sparse"
        with self.assertRaisesRegex(ValueError, "过多"):
            _render(_save(book), "single", "auto")
        stream = BytesIO(_sample())
        with ZipFile(stream, "a") as archive:
            archive.writestr("xl/vbaProject.bin", b"placeholder")
        with self.assertRaisesRegex(ValueError, "活动内容"):
            _render(stream.getvalue(), "single", "auto")

    def test_isolated_profile_environment_and_cleanup_on_cancellation(self):
        captured = {}

        def inspect(cmd, **kwargs):
            work = kwargs["cwd"]
            captured["work"] = work
            self.assertIn("--headless", cmd)
            self.assertEqual(cmd[-1], str(work / "source.docx"))
            self.assertIn("-env:UserInstallation=" + (work / "p").as_uri(), cmd)
            settings = (work / "p/user/registrymodifications.xcu").read_text("utf-8")
            self.assertIn('oor:name="DisableMacrosExecution" oor:op="fuse"><value>true', settings)
            self.assertIn('oor:name="DisableActiveContent" oor:op="fuse"><value>true', settings)
            self.assertNotIn("PRIVATE_TOKEN", kwargs["env"])
            self.assertEqual(kwargs["env"]["USERPROFILE"], str(work))
            return process

        process = MagicMock()
        process.__enter__.return_value = process
        process.poll.return_value = None
        with patch.dict(os.environ, PRIVATE_TOKEN="private"), \
                patch.object(office.subprocess, "Popen", side_effect=inspect), \
                patch.object(office, "_stop") as stop, \
                patch.object(office, "checkpoint", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                office._convert("soffice", b"sample", ".docx", "pdf:writer_pdf_Export")
        stop.assert_called_once_with(process)
        self.assertFalse(captured["work"].exists())

    def test_timeout_stops_only_the_private_process(self):
        with patch.object(office.subprocess, "Popen") as popen, \
                patch.object(office, "_stop") as stop, patch.object(office, "_TIMEOUT", -1):
            child = popen.return_value.__enter__.return_value
            child.poll.return_value = None
            with self.assertRaisesRegex(ValueError, "超时"):
                office._convert("soffice", b"sample", ".ppt", "pdf:impress_pdf_Export")
            stop.assert_called_once_with(child)
            self.assertFalse(popen.call_args.kwargs["cwd"].exists())


@unittest.skipUnless(os.getenv("PDF_TOOLS_TEST_NATIVE") == "1", "opt in to local LibreOffice round trips")
class LibreOfficeTests(unittest.TestCase):
    def test_slide_proof_uses_requested_source_slide(self):
        from base64 import b64decode
        from PIL import Image
        from pptx.dml.color import RGBColor

        deck = Presentation()
        for color in (RGBColor(255, 100, 0), RGBColor(255, 100, 200)):
            fill = deck.slides.add_slide(deck.slide_layouts[6]).background.fill
            fill.solid()
            fill.fore_color.rgb = color
        original = _save(deck)
        result = office.slide_proof("slides.pptx", original, 1)
        self.assertEqual(result["total"], 2)
        with Image.open(BytesIO(b64decode(result["image"]))) as proof:
            self.assertEqual(proof.getpixel((10,10)), (255, 100, 200))

    def test_old_and_modern_files(self):
        program = office._soffice()
        self.assertIsNotNone(program)
        doc = Document()
        doc.add_heading("OFFLINE", level=1)
        workbook = Workbook()
        workbook.active["A1"] = "OFFLINE"
        slides = Presentation()
        slides.slides.add_slide(slides.slide_layouts[0]).shapes.title.text = "OFFLINE"
        for obj, ext, fmt in ((doc, ".docx", "doc:MS Word 97"),
                              (workbook, ".xlsx", "xls:MS Excel 97"),
                              (slides, ".pptx", "ppt:MS PowerPoint 97")):
            with self.subTest(ext=ext):
                modern = _save(obj)
                old = office._convert(program, modern, ext, fmt)
                self.assertTrue(old.startswith(office._OLE))
                for suffix, data in ((ext, modern), (ext[:-1], old)):
                    output = office.export_pdf("示例" + suffix, data, {
                        "officeEngine": "auto", "sheetMode": "single", "orientation": "landscape",
                    })
                    [page] = PdfReader(BytesIO(output)).pages
                    self.assertIn("OFFLINE", page.extract_text())
                    if suffix.startswith(".xls"):
                        self.assertGreater(page.mediabox.width, page.mediabox.height)


if __name__ == "__main__":
    unittest.main()
