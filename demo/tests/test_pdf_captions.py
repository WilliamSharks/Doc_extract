"""Offline PDF goldens for spanning titles, captions and physical page boundaries."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import layout
from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from tests.test_pdf_columns import CJK, LEFT, RIGHT, columns
from tests.test_pdf_golden import CONTINUATION, EXPECTED, FIRST, grid, pdf_bytes
from tests.test_pdf_margins import decorated, label, move_grid


def title(text, y, size=16):
    x = 240 - len(text) * size * .3  # Center a Courier line in the 480pt media box.
    return f"BT /F1 {size} Tf {x:g} {y} Td ({text}) Tj ET\n".encode("ascii")


def chinese(text, x, y, size=8):
    return f"BT /F2 {size} Tf {x} {y} Td <{text.encode('utf-16be').hex()}> Tj ET\n".encode("ascii")


def reading_order(left, right):
    return "\n".join(left) + "\n\n" + "\n".join(right)


class PdfCaptionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "跨栏标题与图表说明.pdf"

    def read(self, *pages):
        self.path.write_bytes(pdf_bytes(*pages, extra_fonts=CJK))
        return self.app.pdf__read_file_for_langchain(self.path)

    def test_title_stays_intact_above_staggered_columns_after_margin_filter(self):
        heading = "Freight and Passenger Reports"
        body = title(heading, 280) + columns(shift=6)
        with layout.capture() as notices:
            text = self.read(*(decorated(body, n) for n in range(1, 4)))
            supplement = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
        self.assertEqual(notices, [dict(code=code, total=3, count=3, pages=[1, 2, 3])
                                   for code in ("pdf_spanning_title", "pdf_columns")])
        self.assertTrue(text.endswith("\n\n".join(p["text"] for p in supplement)))
        self.assertEqual(text.count(heading + "\n\n" + reading_order(LEFT, RIGHT)), 3)
        self.assertNotIn("Quarterly Report", text)
        self.assertNotIn("pdf_spanning_title", text)
        preview = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
        physical = [" ".join(block["text"].split()) for block in preview["pages"][0]["text_blocks"]]
        self.assertIn("Quarterly Report", physical)
        self.assertIn(heading, physical)

    def test_midpage_title_preserves_each_pair_of_columns_and_every_line(self):
        heading = "晚间客货运输情况"
        lower = b"q 1 0 0 1 0 -144 cm\n" + columns(RIGHT, LEFT) + b"\nQ\n"
        with layout.capture() as notices:
            text = self.read(columns() + chinese(heading, 176, 142, 16) + lower)
        self.assertEqual([item["code"] for item in notices], ["pdf_spanning_title", "pdf_columns"])
        self.assertEqual(text.split("【文本】\n")[1], "\n\n".join(
            [reading_order(LEFT, RIGHT), heading, reading_order(RIGHT, LEFT)]))

    def test_small_touching_or_unverifiable_heading_keeps_original_order(self):
        heading = "Freight and Passenger Reports"
        cases = [(title(heading, 280, 8), False), (title(heading, 263), False), (title(heading, 280), True)]
        for fixture, incomplete in cases:
            with self.subTest(fixture=fixture), layout.capture() as notices:
                if incomplete:
                    with patch("pdfplumber.utils.extract_text", return_value="partial"):
                        text = self.read(fixture + columns())
                else:
                    text = self.read(fixture + columns())
                self.assertEqual([item["code"] for item in notices], ["pdf_columns_uncertain"])
                self.assertLess(text.index(RIGHT[0]), text.index(LEFT[1]))
                normalized = " ".join(text.split())
                for line in (heading, *LEFT, *RIGHT):
                    self.assertEqual(normalized.count(line), 1)
        with layout.capture() as notices:
            text = self.read(title(heading, 280) + label("Single-column text.", 30, 228))
        self.assertEqual(notices, [])
        self.assertIn(heading, " ".join(text.split()))
        with layout.capture() as notices:
            text = self.read(title("123456789", 280) + columns())
        self.assertEqual([item["code"] for item in notices], ["pdf_columns_uncertain"])
        self.assertLess(text.index(RIGHT[0]), text.index(LEFT[1]))

    def test_numbered_labels_and_explicit_notes_keep_text_and_table_provenance(self):
        figure = b"q 240 0 0 140 120 140 cm /Im1 Do Q\n" + label("Fig. 2-1: Dispatch", 172, 112)
        figure += chinese("图注：货运分布", 186, 86)
        table = chinese("表二：分区台账", 190, 280) + move_grid(FIRST, -60)
        with layout.capture() as notices:
            text = self.read(figure, table, grid(CONTINUATION) + b"\n" + label("Note: Local amounts", 26, 238))
            result = self.app.pdf_extract_pdf_rows(self.path)
            supplement = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
        self.assertEqual(notices, [dict(code="pdf_figure_caption", count=1, pages=[1], total=3),
                                   dict(code="pdf_table_caption", count=2, pages=[2, 3], total=3)])
        self.assertTrue(text.endswith("\n\n".join(p["text"] for p in supplement)))
        for caption in ("Fig. 2-1: Dispatch", "图注：货运分布", "表二：分区台账", "Note: Local amounts"):
            self.assertEqual(text.count(caption), 1)
        self.assertEqual(result["rows"], EXPECTED)
        self.assertEqual(result["row_sources"][2], {"page": 3, "table": 1, "row": 1})
        self.assertIn("续表，列名承自第 2 页", text)

    def test_caption_between_two_grids_remains_a_barrier_to_header_inheritance(self):
        for mark in (label("Table 4. New section", 65, 284), chinese("表注：单独核对", 65, 284)):
            with self.subTest(mark=mark), layout.capture() as notices:
                text = self.read(grid(FIRST), mark + move_grid(CONTINUATION, -50))
                self.assertEqual([item["code"] for item in notices], ["pdf_table_caption", "pdf_table_uncertain"])
                self.assertNotIn("续表", text)
                self.assertIn("A102 | East", text)

    def test_english_and_chinese_labels_are_counted_once_per_page_and_not_as_titles(self):
        with layout.capture() as notices:
            text = self.read(title("Figure 3.1: Network map", 280) + columns(),
                             label("Fig. 2-1 Dispatch", 26, 130),
                             chinese("图一：分区图", 26, 130) + chinese("图注：示意图", 26, 100),
                             label("Table 3: Network costs", 26, 215) + chinese("表1：收费", 26, 180))
        self.assertEqual(notices, [dict(code="pdf_figure_caption", count=3, pages=[1, 2, 3], total=4),
                                   dict(code="pdf_columns_uncertain", count=1, pages=[1], total=4),
                                   dict(code="pdf_table_caption", count=1, pages=[4], total=4)])
        self.assertIn("Figure 3.1: Network map", " ".join(text.split()))
        self.assertLess(text.index(RIGHT[0]), text.index(LEFT[1]))

    def test_prose_references_generic_notes_and_values_inside_grids_are_not_captions(self):
        body = (label("Figure 1 shows daily variation.", 25, 280)
                + label("Table 3 lists dispatches.", 25, 254)
                + chinese("图1所示数据为示例", 25, 220)
                + label("Note: This is prose.", 25, 190))
        rows = [("Code", "Label"), ("Figure 1: West", ""), ("A100", "East")]
        with layout.capture() as notices:
            text = self.read(body, grid(rows) + b"\n" + label("Note: Unrelated", 30, 40))
        self.assertEqual(notices, [])
        self.assertIn("Figure 1: West |", text)
