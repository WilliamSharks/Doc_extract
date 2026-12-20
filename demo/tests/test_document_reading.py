"""Offline checks for document content, previews and model input."""
import codecs
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
import httpx
from openpyxl import Workbook, load_workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.parser import DocumentReadError, READ_ERROR, extract_all_text, read_docx_file


def blank_pdf():
    """Build a one-page PDF with no text layer using only the standard library."""
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in (b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << >> >>"):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (len(offsets), obj))
    xref = len(data)
    data.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n%d\n" % xref + b"%%EOF\n")
    return bytes(data)


class DocumentReadingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root), "PDF_TRACE_ENABLED": "1"}))
        self.client = self.enterContext(api_client(self.app.app))
        self.readers = (self.app.excel__read_file_for_langchain,
                        self.app.docx__read_file_for_langchain, self.app.pdf__read_file_for_langchain)

    def test_broken_office_xml_releases_owned_streams_even_while_error_is_held(self):
        for suffix, member, loader, original in (
            ("docx", "word/document.xml", "backend.parser.Document", Document),
            ("xlsx", "xl/workbook.xml", "backend.embedded.excel_backend.excel_openpyxl.load_workbook", load_workbook),
        ):
            with self.subTest(suffix=suffix):
                path = self.root / ("broken." + suffix)
                with ZipFile(path, "w") as archive:
                    archive.writestr("[Content_Types].xml", "<Types>")
                    archive.writestr(member, "invalid")
                with patch(loader, wraps=original) as opened:
                    with self.assertRaises(DocumentReadError) as error:
                        self.app.excel__read_file_for_langchain(str(path))
                    self.assertIsNotNone(error.exception.__cause__)
                    self.assertTrue(opened.call_args.args[0].closed)
                with path.open("rb") as borrowed:
                    with self.assertRaises(DocumentReadError):
                        self.app.excel__read_file_for_langchain(borrowed)
                    self.assertFalse(borrowed.closed)
                path.unlink()

    def test_office_readers_leave_caller_streams_open_after_success(self):
        doc = Document()
        doc.add_paragraph("Sample")
        with BytesIO() as stream:
            doc.save(stream)
            stream.seek(0)
            self.assertEqual(read_docx_file(stream), "Sample")
            self.assertFalse(stream.closed)
        book = Workbook()
        self.addCleanup(book.close)
        book.active.append(["Sample", 0])
        with BytesIO() as stream:
            stream.name = "sample.xlsx"
            book.save(stream)
            stream.seek(0)
            self.assertIn("Sample | 0", self.app.excel__read_file_for_langchain(stream))
            self.assertFalse(stream.closed)
        with BytesIO() as stream:
            stream.name = "unrelated.pdf"
            with self.assertRaisesRegex(DocumentReadError, "Unsupported file format"):
                self.app.excel__read_file_for_langchain(stream)
            self.assertFalse(stream.closed)

    def test_word_merged_cells_repeated_rows_and_blank_tables(self):
        path = self.root / "report.docx"
        doc = Document()
        table = doc.add_table(rows=4, cols=3)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "地区"
        table.cell(0, 2).text = "收入"
        table.cell(1, 0).merge(table.cell(3, 0)).text = "湖北"
        for row in (1, 2):
            table.cell(row, 1).text = "武汉"
            table.cell(row, 2).text = "0"
        doc.add_table(rows=1, cols=2)
        doc.save(path)
        for read in self.readers + (extract_all_text,):
            with self.subTest(reader=read.__name__):
                text = read(str(path))
                self.assertIn("地区 | | 收入", text.replace("  ", " "))
                self.assertEqual(text.count("湖北 | 武汉 | 0"), 2)
                self.assertEqual(text.count("湖北"), 2)
                self.assertNotIn("【表格 2】", text)
        for preview in (self.app.docx_build_source_trace_document, self.app.excel_build_source_trace_document):
            cells = preview(str(path), path.name)["cell_index"]["__cells__"]
            self.assertEqual([c["selector"] for c in cells if c["value"] == "地区"], ["t0-r0-c0"])
            self.assertEqual([c["selector"] for c in cells if c["value"] == "0"], ["t0-r1-c2", "t0-r2-c2"])

    def test_header_footer_and_textbox_reach_all_adapters(self):
        path = self.root / "header.docx"
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "报告页眉"
        doc.sections[0].footer.paragraphs[0].text = "页脚"
        box = OxmlElement("w:txbxContent")
        doc.add_paragraph()._p.append(box)
        box.append(doc.add_paragraph("文本框内容")._p)
        doc.add_section()
        doc.save(path)
        for read in self.readers + (extract_all_text,):
            with self.subTest(reader=read.__name__):
                text = read(str(path))
                self.assertEqual(text.count("报告页眉"), 1)
                self.assertIn("页脚", text)
                self.assertIn("文本框内容", text)

    def test_invalid_or_empty_documents_fail_before_model_transport(self):
        blank = BytesIO()
        doc = Document()
        doc.add_table(rows=2, cols=2)
        doc.save(blank)
        damaged = BytesIO()
        with ZipFile(damaged, "w") as archive:
            archive.writestr("[Content_Types].xml", b"private diagnostic")
            archive.writestr("word/document.xml", b"broken")
        cases = [
            ("empty.docx", blank.getvalue(), "no readable content"),
            ("broken.docx", damaged.getvalue(), "Could not read the Word document"),
            ("empty.pdf", blank_pdf(), "Run OCR"),
            ("broken.pdf", b"%PDF-1.4\nprivate diagnostic\n%%EOF", "Could not read the PDF"),
            ("empty.txt", b" \n\t", "No readable text"),
            ("broken.txt", codecs.BOM_UTF8 + b"\xff", "Save it as UTF-8"),
        ]
        with patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError) as transport:
            for name, content, expected in cases:
                with self.subTest(name=name):
                    response = self.client.post("/llm/parse/batch", files={"files": (name, content)},
                                                data={"provider_type": "local", "provider": "ollama"})
                    response.raise_for_status()
                    task = response.json()["tasks"][0]["task_id"]
                    result = self.client.get(f"/task/{task}/result").json()
                    self.assertEqual(result["status"], "error")
                    details = json.loads(result["details"])
                    self.assertIn(expected, details["error"])
                    self.assertNotIn("private diagnostic", str(details))
                    self.assertNotIn(str(self.root), details["error"])
            transport.assert_not_called()

    def test_pdf_plain_text_fallback_and_table_only_pages_keep_page_numbers(self):
        empty, plain, table = Mock(), Mock(), Mock()
        empty.extract_text.return_value = "\n "
        empty.extract_tables.return_value = [[[None, " "]]]
        plain.extract_text.side_effect = lambda **opts: "   " if opts else "Report"
        plain.extract_tables.side_effect = ValueError("private diagnostic")
        table.extract_text.side_effect = ValueError("private diagnostic")
        table.extract_tables.return_value = [[["City", "Value"], ["Wuhan", 0]]]
        with patch("pdfplumber.open") as opened:
            opened.return_value.__enter__.return_value.pages = [empty, plain, table]
            for read in self.readers:
                text = read("source.pdf")
                self.assertIn("Report", text)
                self.assertIn("Wuhan | 0", text)
                self.assertNotIn("第 1 页", text)
                self.assertNotIn("private diagnostic", text)
            pages = self.app.pdf__extract_pdf_pages_for_completeness("source.pdf")
            self.assertEqual([p["page"] for p in pages], [2, 3])
            self.assertIn("Wuhan | 0", pages[1]["text"])
            trace = self.app.pdf_build_pdf_source_trace("source.pdf", "source.pdf")["source_trace"]
            self.assertEqual(trace["pages"][1]["text_blocks"][0]["text"], "Report")
            self.assertEqual(self.app.pdf_extract_pdf_rows("source.pdf")["rows"], [{"City": "Wuhan", "Value": "0"}])

    def test_mixed_batch_keeps_workbook_and_retries_word_with_the_same_parser(self):
        from backend.embedded import docx_backend

        word, excel = BytesIO(), BytesIO()
        doc = Document()
        doc.add_paragraph("City: Shanghai")
        doc.save(word)
        book = Workbook()
        book.active.append(["City", "Total"])
        book.active.append(["Wuhan", 0])
        book.save(excel)
        book.close()
        word_part = ("files", ("source.docx", word.getvalue()))
        parts = [word_part, ("files", ("source.xlsx", excel.getvalue())), ("files", ("blank.pdf", blank_pdf()))]
        with patch.object(docx_backend, "docx_analyze_document",
                          side_effect=[TimeoutError("Request timed out"), '[{"City":"Shanghai","Total":"1"}]']) as analyze:
            response = self.client.post("/llm/parse/batch", files=parts)
            response.raise_for_status()
            tasks = response.json()["tasks"]
            self.assertEqual([task["filename"] for task in tasks], [part[1][0] for part in parts])
            word_result, excel_result, pdf_result = [
                self.client.get(f"/task/{task['task_id']}/result").json() for task in tasks
            ]
            self.assertEqual(word_result["status"], "error")
            self.assertEqual(excel_result["rows"], [{"City": "Wuhan", "Total": "0"}])
            self.assertIn("Run OCR", pdf_result["details"])
            retry = self.client.post("/llm/parse/batch", files=[word_part])
            retry.raise_for_status()
            retry_id = retry.json()["tasks"][0]["task_id"]
            self.assertNotEqual(retry_id, tasks[0]["task_id"])
            self.assertEqual(analyze.call_count, 2)
        ids = ",".join([retry_id, tasks[1]["task_id"], tasks[2]["task_id"]])
        download = self.client.get("/export/excel/batch", params={"task_ids": ids})
        download.raise_for_status()
        self.assertEqual(json.loads(download.headers["X-A23-Export-Summary"])["reasons"], {"failed": 1})
        result = load_workbook(BytesIO(download.content), read_only=True)
        try:
            self.assertEqual(list(result.active.values), [("City", "Total"), ("Shanghai", "1"), ("Wuhan", "0")])
        finally:
            result.close()

    def test_text_encoding_is_consistent_for_models_and_previews(self):
        path = self.root / "notes.txt"
        for encoding in ("utf-8-sig", "utf-16", "gb18030"):
            with self.subTest(encoding=encoding):
                path.write_bytes("武汉\r\n上海".encode(encoding))
                for read in self.readers + (extract_all_text,):
                    self.assertEqual(read(str(path)), "武汉\n上海")
                response = self.client.get("/document/edit/source", params={"filename": path.name})
                self.assertEqual(response.json()["html"], "<p>武汉</p>\n<p>上海</p>")
        path.write_bytes(codecs.BOM_UTF16_LE + b"\xff")
        self.assertRaises(DocumentReadError, self.readers[0], str(path))
        self.assertEqual(self.client.get("/document/edit/source", params={"filename": path.name}).status_code, 400)

    def test_paths_and_private_diagnostics_stay_out_of_results(self):
        path = self.root / "private-diagnostic.docx"
        path.write_bytes(b"not an Office document")
        error = extract_all_text(str(path))
        self.assertTrue(error.startswith(READ_ERROR))
        self.assertNotIn(path.name, error)
        self.assertRaises(DocumentReadError, read_docx_file, str(path))
        for preview in (self.app.docx_build_source_trace_document, self.app.excel_build_source_trace_document):
            self.assertNotIn(path.name, preview(str(path), "word.docx")["html"])
        with patch("pdfplumber.open", side_effect=OSError(str(path))):
            with self.assertLogs("backend.embedded.pdf_backend", "WARNING"):
                result = self.app.pdf_attach_pdf_trace_to_result({}, str(path), "source.pdf")
            self.assertNotIn(path.name, str(result))
            self.assertNotIn(path.name, str(self.app.pdf_extract_pdf_rows(str(path))))

    def test_model_adapters_only_send_the_basename(self):
        path = self.root / "source.txt"
        path.write_text("offline content", encoding="utf-8")
        prompts = []

        def respond(transport, request):
            prompts.append(json.loads(request.content)["messages"][-1]["content"])
            return httpx.Response(200, json={
                "model": "offline", "choices": [{"index": 0, "message": {"role": "assistant", "content": "[]"},
                                                 "finish_reason": "stop"}],
            })

        with patch.object(httpx.HTTPTransport, "handle_request", respond):
            for analyze in (self.app.excel__analyze_document_with_langchain,
                            self.app.docx__analyze_document_with_langchain,
                            self.app.pdf__analyze_document_with_openai_sdk):
                analyze(str(path), "ollama", "extract")
        self.assertEqual(len(prompts), 3)
        for text in prompts:
            self.assertNotIn(str(self.root), text)
            self.assertIn(path.name, text)
            self.assertIn("offline content", text)
