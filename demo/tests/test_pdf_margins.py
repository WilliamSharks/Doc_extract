"""Read small, genuine PDFs to check physical margins and uncertain boundaries."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import layout
from backend.parser import DocumentReadError
from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from tests.test_pdf_golden import CONTINUATION, EXPECTED, FIRST, SCAN, grid, pdf_bytes


def label(value, x, y):
    return f"BT /F1 8 Tf {x} {y} Td ({value}) Tj ET\n".encode("ascii")


def decorated(body, number):
    return label("Quarterly Report", 20, 308) + label(f"Page {number} of 3", 215, 7) + body


def move_grid(rows, dy):
    return f"q 1 0 0 1 0 {dy} cm\n".encode("ascii") + grid(rows) + b"\nQ\n"


class PdfMarginTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_ALIGNED_TABLE_SUPPLEMENT": "1", "PDF_TABLE_HEADER_MATCH_SCORE": "60",
            "PDF_TABLE_MIN_MATCHED_HEADERS": "2", "PDF_TRACE_MAX_HTML_CHARS": "1200000",
        }))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "页边界.pdf"

    def read(self, *pages):
        self.path.write_bytes(pdf_bytes(*pages))
        return self.app.pdf__read_file_for_langchain(self.path)

    def test_sample_reuses_only_bounded_plain_text_without_changing_input(self):
        from pdfplumber.page import Page
        from backend import pdf_margins
        pages = [label("Body", 32, 200)] * 3
        parse = Page.parse_objects
        parsed = []

        def count(page):
            parsed.append(page.page_number)
            return parse(page)

        with patch.object(Page, "parse_objects", count):
            text = self.read(*pages)
            self.assertEqual(parsed, [1, 2, 3])
            parsed.clear()
            with patch.object(pdf_margins, "_SAMPLE_GLYPHS", 8):
                self.assertEqual(self.read(*pages), text)
            self.assertEqual(parsed, [1, 2, 3, 3])
            parsed.clear()
            with patch.object(pdf_margins, "_SAMPLE_GLYPHS", 0):
                self.assertEqual(self.read(*pages), text)
            self.assertEqual(parsed, [1, 2, 3, 1, 2, 3])
            parsed.clear()
            self.read(pages[0], grid(FIRST), pages[2])
            self.assertEqual(parsed, [1, 2, 3, 2])
            parsed.clear()
            self.read(*pages[:2])
            self.assertEqual(parsed, [1, 2])

    def test_failed_main_pass_releases_unread_sample_pages(self):
        from pdfplumber.page import Page
        from backend.embedded import pdf_backend
        closed = []
        close = Page.close

        def record(page):
            if hasattr(page, "_objects"):
                closed.append(page.page_number)
            close(page)

        def stop(*args, **kwargs):
            self.assertEqual(closed, [])
            raise RuntimeError("stop")

        with patch.object(Page, "close", record), patch.object(pdf_backend, "pdf__page_content", stop):
            with self.assertRaises(DocumentReadError):
                self.read(*([label("Body", 32, 200)] * 3))
        self.assertEqual(closed, [1, 2, 3])

    def test_running_margins_do_not_block_continuation_or_erase_original_preview(self):
        pages = [decorated(grid(rows), n) for n, rows in enumerate(
            [FIRST, CONTINUATION[:1], CONTINUATION[1:]], 1)]
        with layout.capture() as notices:
            text = self.read(*pages)
            supplement = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
            structured = self.app.pdf_extract_pdf_rows(self.path)
            aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, list(EXPECTED[0]))
        self.assertEqual(notices, [])
        self.assertTrue(text.endswith("\n\n".join(p["text"] for p in supplement)))
        self.assertNotIn("Quarterly Report", text)
        self.assertNotIn("Page ", text)
        self.assertEqual(structured["rows"], EXPECTED)
        self.assertEqual(structured["row_sources"][-1], {"page": 3, "table": 1, "row": 1})
        self.assertEqual(aligned, [dict(r, 来源页码=n) for r, n in zip(EXPECTED, ("1", "1", "2", "3"))])
        trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
        for page in trace["pages"]:
            original = [b["text"] for b in page["text_blocks"]]
            self.assertIn("Quarterly Report", original)
            self.assertIn(f"Page {page['page']} of 3", original)
            self.assertEqual(page["tables"][0]["header_page"], 1)

    def test_equal_body_lines_and_table_cells_survive_physical_filtering(self):
        body = label("Quarterly Report", 20, 180) + label("Unit", 20, 115)
        pages = [label("Quarterly Report", 20, 308) + label("Internal use", 20, 7) + body] * 3
        text = self.read(*pages)
        self.assertEqual(text.count("Quarterly Report"), 3)
        self.assertEqual(text.count("Unit"), 3)
        self.assertNotIn("Internal use", text)
        short = self.read(*pages[:2])
        self.assertEqual(short.count("Quarterly Report"), 4)
        self.assertEqual(short.count("Internal use"), 2)
        # A repeated one-cell row lies entirely inside the header band.
        table = move_grid([("Quarterly Report", ""), ("City", "Amount"), ("Lima", "12")], 15)
        self.assertEqual(self.read(table, table, table).count("Quarterly Report"), 6)

    def test_bare_page_numbers_only_when_physical_sequence_and_position_agree(self):
        body = label("Body", 32, 200)
        numbered = [body + label(str(i), 240, 7) for i in range(1, 13)]
        self.read(*numbered)
        pages = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
        self.assertEqual([p["text"].split("【文本】\n")[1] for p in pages], ["Body"] * 12)
        for values, x in ((["1", "2", "3"], 28), (["1", "2", "4"], 240),
                          (["001", "002", "003"], 240), (["-1", "-2", "-3"], 240),
                          (["Total: 500"] * 3, 240), (["2026"] * 3, 240)):
            with self.subTest(values=values, x=x):
                self.read(*(body + label(v, x, 7) for v in values))
                pages = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
                for v, page in zip(values, pages, strict=True):
                    self.assertTrue(page["text"].endswith(v))

    def test_edge_paragraph_attached_to_business_text_is_kept(self):
        pages = [label(f"Account: {n}", 20, 312) + label("Active customer", 20, 302)
                 + label("Contents", 20, 130) for n in range(1, 4)]
        text = self.read(*pages)
        self.assertEqual(text.count("Active customer"), 3)
        self.assertEqual(text.count("Account:"), 3)

    def test_repeated_short_records_need_independent_evidence_to_be_removed(self):
        record = label("Local pickup", 22, 308)
        with layout.capture() as notices:
            self.assertEqual(self.read(record, record, record).count("Local pickup"), 3)
        self.assertEqual(notices, [])
        with layout.capture() as notices, self.assertRaisesRegex(DocumentReadError, "Run OCR"):
            self.read(*([SCAN + record] * 3))
        self.assertEqual(notices, [dict(code="pdf_ocr", pages=[1, 2, 3], count=3, total=3)])
        with layout.capture() as notices, self.assertRaisesRegex(DocumentReadError, "No readable text"):
            self.read(*(decorated(b"", i) for i in range(1, 4)))
        self.assertEqual(notices, [dict(code="pdf_empty", pages=[1, 2, 3], count=3, total=3)])

    def test_margin_only_pages_keep_ocr_and_blank_diagnostics(self):
        pages = [decorated(body, i) for i, body in enumerate([label("Visible", 28, 220), SCAN, b""], 1)]
        with layout.capture() as notices:
            text = self.read(*pages)
            supplement = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
        self.assertIn("Visible", text)
        self.assertEqual([p["page"] for p in supplement], [1])
        self.assertEqual(notices, [
            dict(code="pdf_ocr", pages=[2], count=1, total=3),
            dict(code="pdf_empty", pages=[3], count=1, total=3),
        ])
        with layout.capture() as notices, self.assertRaisesRegex(DocumentReadError, "Run OCR"):
            self.read(*(SCAN + label(str(i), 240, 7) for i in range(1, 4)))
        self.assertEqual(notices, [dict(code="pdf_ocr", pages=[1, 2, 3], count=3, total=3)])

    def test_new_subtitle_above_grid_still_blocks_inheritance(self):
        pages = [decorated(grid(FIRST), 1),
                 decorated(label("New division", 20, 275) + move_grid(CONTINUATION, -50), 2),
                 decorated(b"", 3)]
        with layout.capture() as notices:
            text = self.read(*pages)
        self.assertIn("New division", text)
        self.assertNotIn("续表", text)
        self.assertIn(dict(code="pdf_table_uncertain", total=3, count=1, pages=[2]), notices)

    def test_borderless_alignment_warns_without_imagining_a_grid(self):
        cells = [("Code", "City", "Amount"), ("A1", "Paris", "40"), ("A2", "Lima", "7")]
        lines = [b"".join(label(value, 28 + 110 * j, 235 - 24 * i)
                          for j, value in enumerate(row)) for i, row in enumerate(cells)]
        with layout.capture() as notices:
            text = self.read(b"".join(lines), b"".join(lines[:2]))
            structured = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(notices, [dict(code="pdf_borderless", total=2, count=1, pages=[1])])
        self.assertEqual(structured["rows"], [])
        self.assertIn("Lima", text)
        self.assertNotIn("结构化表格]", text.split("【文本】", 1)[1])

    def test_split_across_pages_preserves_fragments_and_independent_source_cells(self):
        header, first = ("Code", "Region", "Amount"), ("B1", "North", "")
        second = [("", "", "120"), ("B2", "East", "15")]
        for repeated in (False, True):
            with self.subTest(repeated=repeated), layout.capture() as notices:
                text = self.read(move_grid([header, first], -190), grid([header, *second] if repeated else second))
                rows = self.app.pdf_extract_pdf_rows(self.path)["rows"]
                self.assertEqual(notices, [dict(code="pdf_split_row", total=2, count=1, pages=[2])])
                self.assertIn("B1 | North | ", text)
                self.assertIn(" |  | 120", text)
                self.assertEqual(rows[0], dict(Code="B1", Region="North", Amount=""))
                self.assertFalse(any(r.get("Code") == "B1" and r.get("Amount") == "120" for r in rows))
                trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
                self.assertEqual(trace["pages"][1]["tables"][0]["rows"][int(repeated)]["cells"], list(second[0]))
        with layout.capture() as notices:
            self.read(move_grid([header, first], -190), grid([second[0], header, second[1]]))
            rows = self.app.pdf_extract_pdf_rows(self.path)
            self.assertEqual(rows["rows"][1:], [dict(Code="B2", Region="East", Amount="15")])
            self.assertEqual(rows["row_sources"][-1], dict(page=2, table=1, row=3))
        self.assertEqual(notices, [dict(code="pdf_split_row", total=2, count=1, pages=[2])])
        with layout.capture() as notices:
            text = self.read(label("unfin-", 22, 12), label("ished", 22, 302))
        self.assertEqual(notices, [dict(code="pdf_split_row", total=2, count=1, pages=[2])])
        self.assertIn("unfin-", text)
        self.assertIn("ished", text)
        self.assertNotIn("unfinished", text)
