"""Check page diagnostics independently of SDK calls, network and OCR software."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from tests.isolated_runtime import load_test_app, offline_network
from backend import layout
from backend.llm_gateway import task_result_json
from backend.parser import DocumentReadError


def page(text="", *, image=False, rows=None):
    item = Mock(images=[{"name": "sample"}] if image else [])
    item.extract_text.return_value = text
    item.extract_tables.return_value = rows or []
    return item


class PdfLayoutTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        self.reader = self.main.pdf__read_file_for_langchain
        self.pdf = self.enterContext(patch("pdfplumber.open")).return_value.__enter__.return_value

    def test_table_only_image_only_and_failed_pages_are_distinct(self):
        broken = page()
        broken.extract_text.side_effect = OSError("private diagnostic")
        broken.extract_tables.side_effect = ValueError("private diagnostic")
        self.pdf.pages = [page(image=True), page(rows=[[["A", "B"], ["data", 0]]]),
                          page("   "), broken, page("Readable", image=True), page(image=True)]
        with layout.capture() as notices:
            text = self.reader("mixed.pdf")
            for reader in (self.main.docx__read_file_for_langchain, self.main.excel__read_file_for_langchain):
                self.assertEqual(reader("mixed.pdf"), text)
        self.assertIn("data | 0", text)
        self.assertIn("Readable", text)
        self.assertNotIn("private", text + str(notices))
        self.assertNotIn("OCR", text)
        self.assertEqual(notices, [
            dict(code="pdf_ocr", total=6, pages=[1, 6], count=2),
            dict(code="pdf_empty", total=6, pages=[3], count=1),
            dict(code="pdf_unreadable", total=6, pages=[4], count=1),
        ])
        self.assertTrue(all(p.close.call_count == 3 for p in self.pdf.pages))

    def test_diagnostics_continue_past_initial_text_limit_and_bound_page_numbers(self):
        self.pdf.pages = [page("body" * 25000)] + [page(image=True) for _ in range(65)] + [page("late text")]
        with layout.capture() as notices:
            text = self.reader("large.pdf")
        self.assertNotIn("late text", text)
        self.assertEqual(notices, [
            dict(code="pdf_limit", first=2, total=67),
            dict(code="pdf_ocr", total=67, pages=list(range(2, 62)), count=65),
        ])

    def test_all_images_fail_before_calling_a_model(self):
        self.pdf.pages = [page(image=True), page(image=True)]
        with layout.capture() as notices, self.assertRaisesRegex(DocumentReadError, "Run OCR"):
            self.reader("no-text.pdf")
        self.assertEqual(notices, [dict(code="pdf_ocr", total=2, pages=[1, 2], count=2)])

    def test_concurrent_reads_and_retries_do_not_mix_metadata(self):
        barrier = Barrier(2)

        def read(sheet):
            with layout.capture(sheet) as notices:
                barrier.wait(timeout=5)
                layout.notice("excel_uncached", sheet=layout.source_sheet(), count=1, cells=["C2"])
                self.assertEqual(notices[0]["sheet"], sheet)
                with layout.capture():
                    layout.notice("pdf_empty", total=1, count=1, pages=[1])
                self.assertEqual(layout.source_sheet(), sheet)
                result = json.loads(task_result_json({"reading_notices": ["model"]}, "ollama"))
            self.assertEqual(layout.source_sheet(), "")
            return result["reading_notices"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(read, ["A", "B"])
        self.assertEqual([n[0]["sheet"] for n in (first, second)], ["A", "B"])
        with layout.capture() as notices:
            self.assertEqual(json.loads(task_result_json({"reading_notices": ["model"]}, "ollama")), {})
            for number in range(100):
                layout.notice("excel_uncached", sheet=str(number), count=1, cells=[])
        self.assertEqual(len(notices), 33)
        self.assertEqual(notices[-1], {"code": "layout_limit"})
