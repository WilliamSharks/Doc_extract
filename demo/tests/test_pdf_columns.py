"""Deterministic physical columns, page rotations and bilingual table grids."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import layout
from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from tests.test_pdf_golden import SCAN, grid, pdf_bytes
from tests.test_pdf_margins import decorated, label


LEFT = ["The morning shipment arrived.", "Every parcel was checked.",
        "The depot reopened at dawn.", "No items were left behind."]
RIGHT = ["The evening train departed.", "All tickets were counted.",
         "The platform was empty.", "The station closed at dusk."]

# Built-in CJK character map. No host font, OCR engine or network is required.
CJK = (b"/F2 << /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H "
       b"/DescendantFonts [<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
       b"/FontDescriptor << /Type /FontDescriptor /FontName /STSong-Light /Flags 6 /ItalicAngle 0 "
       b"/FontBBox [-10 -200 1000 900] /Ascent 900 /Descent -200 /CapHeight 700 /StemV 80 >> "
       b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> /DW 1000 >>] >> ")
LEDGER = [("Code", "城市", "Amount"), ("A100", "北京", "75"), ("A101", "西安", "80"),
          ("A102", "上海", "140"), ("A103", "南京", "50")]


def columns(left=LEFT, right=RIGHT, shift=0):
    return b"".join(label(a, 24, 252 - i * 24) + label(b, 260, 252 - i * 24 - shift)
                    for i, (a, b) in enumerate(zip(left, right, strict=True)))


def ledger(rows=LEDGER, spacing=14, ruled=True):
    parts = []
    if ruled:
        bottom = 300 - len(rows) * spacing
        parts.extend(f"{x} 300 m {x} {bottom} l S\n".encode("ascii") for x in (20, 130, 240, 350))
        parts.extend(f"20 {y} m 350 {y} l S\n".encode("ascii") for y in range(300, bottom - 1, -spacing))
    for index, (code, city, amount) in enumerate(rows):
        y = 290 - index * spacing
        parts.extend((label(code, 28, y), label(amount, 248, y)))
        parts.append(f"BT /F2 8 Tf 138 {y} Td <{city.encode('utf-16be').hex()}> Tj ET\n".encode("ascii"))
    return b"".join(parts)


def layout_pdf():
    return pdf_bytes(columns(), label("Two separate reports", 208, 296) + columns(),
                     label("Rotated source", 30, 230), ledger(), rotations={3: 90}, extra_fonts=CJK)


class PdfColumnTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_ALIGNED_TABLE_SUPPLEMENT": "1", "PDF_TABLE_HEADER_MATCH_SCORE": "60",
            "PDF_TABLE_MIN_MATCHED_HEADERS": "2", "PDF_TRACE_TEXT_BLOCKS_PER_PAGE": "300",
        }))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "版面.pdf"

    def read(self, data):
        self.path.write_bytes(data)
        return self.app.pdf__read_file_for_langchain(self.path)

    def test_dual_columns_and_bilingual_cells_survive_model_supplement_and_preview(self):
        with layout.capture() as notices:
            text = self.read(layout_pdf())
            pages = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
            rows = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(notices, [dict(code=code, total=4, count=1, pages=[page])
                                   for page, code in enumerate(("pdf_columns", "pdf_columns_uncertain",
                                                                "pdf_rotation", "pdf_dense_table"), 1)])
        self.assertTrue(text.endswith("\n\n".join(p["text"] for p in pages)))
        self.assertTrue(pages[0]["text"].endswith("\n".join(LEFT) + "\n\n" + "\n".join(RIGHT)))
        self.assertIn("Two separate reports", pages[1]["text"])
        self.assertLess(pages[1]["text"].index(RIGHT[0]), pages[1]["text"].index(LEFT[1]))
        self.assertIn("Rotated", pages[2]["text"])
        self.assertIn("A103 | 南京 | 50", pages[3]["text"])
        self.assertEqual(rows["rows"], [dict(zip(LEDGER[0], row)) for row in LEDGER[1:]])
        self.assertEqual(rows["row_sources"], [dict(page=4, table=1, row=r) for r in range(2, 6)])
        preview = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]["pages"]
        self.assertIn(RIGHT[0], preview[0]["text_blocks"][0]["text"])
        self.assertEqual(preview[3]["tables"][0]["rows"][4]["cells"], list(LEDGER[4]))

    def test_staggered_columns_keep_every_line_after_running_margins_are_removed(self):
        data = pdf_bytes(*(decorated(columns(shift=6), page) for page in range(1, 4)))
        with layout.capture() as notices:
            text = self.read(data)
        self.assertEqual(notices, [dict(code="pdf_columns", total=3, count=3, pages=[1, 2, 3])])
        self.assertNotIn("Quarterly Report", text)
        self.assertNotIn("Page ", text)
        self.assertEqual(text.count("\n".join(LEFT) + "\n\n" + "\n".join(RIGHT)), 3)

    def test_incomplete_column_extraction_falls_back_to_original_text(self):
        with patch("pdfplumber.utils.extract_text", return_value="partial"), layout.capture() as notices:
            text = self.read(pdf_bytes(columns()))
        self.assertEqual(notices, [dict(code="pdf_columns_uncertain", total=1, count=1, pages=[1])])
        self.assertLess(text.index(RIGHT[0]), text.index(LEFT[1]))
        for line in LEFT + RIGHT:
            self.assertEqual(text.count(line), 1)

    def test_single_column_numeric_pairs_and_ruled_rows_are_not_reordered(self):
        body = b"".join(label(line, 26, 265 - 18 * i) for i, line in enumerate(LEFT + RIGHT))
        values = ["1", "0", "125.50", "20"]
        ruled = grid([("Office", "Manager"), ("East", "Joe"), ("South", "Sam"), ("West", "Roy")])
        with layout.capture() as notices:
            self.read(pdf_bytes(body, columns(LEFT, values), ruled))
            pages = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
        self.assertEqual(notices, [])
        self.assertLess(pages[0]["text"].index(LEFT[-1]), pages[0]["text"].index(RIGHT[0]))
        self.assertLess(pages[1]["text"].index("125.50"), pages[1]["text"].index(LEFT[-1]))
        self.assertIn("South | Sam", pages[2]["text"])

    def test_declared_rotations_keep_the_grid_without_guessing_headers_or_continuations(self):
        tail = ledger([("A104", "长沙", "60")])
        for angle in (90, 180, 270):
            with self.subTest(angle=angle), layout.capture() as notices:
                text = self.read(pdf_bytes(ledger(), ledger(), tail, rotations={2: angle}, extra_fonts=CJK))
                rows = self.app.pdf_extract_pdf_rows(self.path)
                aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, list(LEDGER[0]))
                self.assertIn(dict(code="pdf_rotation", total=3, count=1, pages=[2]), notices)
                self.assertNotIn("续表", text)
                self.assertIn("旋转页原始网格", text)
                self.assertIn("A104", text)
                self.assertEqual([r["Code"] for r in rows["rows"]], [r[0] for r in LEDGER[1:]])
                self.assertEqual([r["来源页码"] for r in aligned], ["1"] * 4)
                trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
                physical = trace["pages"][1]["tables"][0]
                self.assertFalse(physical["headers"])
                self.assertTrue(physical["rows"])

    def test_inline_rotation_and_rotated_scan_keep_other_evidence(self):
        stamp = b"q 0 1 -1 0 450 25 cm\n" + label("SIDE", 0, 0) + b"\nQ\n"
        inverted = b"q -1 0 0 -1 470 265 cm\n" + columns() + b"\nQ"
        with layout.capture() as notices:
            text = self.read(pdf_bytes(stamp + ledger(spacing=24), inverted, SCAN,
                                       rotations={3: 270}, extra_fonts=CJK))
            rows = self.app.pdf_extract_pdf_rows(self.path)
        self.assertIn(dict(code="pdf_rotation", total=3, count=3, pages=[1, 2, 3]), notices)
        self.assertIn(dict(code="pdf_ocr", total=3, count=1, pages=[3]), notices)
        self.assertNotIn("pdf_columns", [item["code"] for item in notices])
        self.assertIn("A100 | 北京 | 75", text)
        self.assertEqual([r["城市"] for r in rows["rows"]], [r[1] for r in LEDGER[1:]])

    def test_dense_unruled_table_keeps_both_warnings_and_no_inferred_records(self):
        with layout.capture() as notices:
            text = self.read(pdf_bytes(ledger(ruled=False), ledger(spacing=24), extra_fonts=CJK))
        self.assertEqual(notices, [dict(code=code, total=2, count=1, pages=[1])
                                   for code in ("pdf_borderless", "pdf_dense_table")])
        self.assertIn("上海", text.split("第 2 页")[0])
        self.assertEqual(text.count("A102 | 上海 | 140"), 1)

    def test_dense_tail_requires_counter_evidence_or_explicit_header(self):
        first = b"q 1 0 0 1 0 -165 cm\n" + ledger() + b"\nQ"
        for code, header, expected in (("A104", False, True), ("A220", False, False), ("A220", True, True)):
            with self.subTest(code=code, header=header), layout.capture() as notices:
                tail = [LEDGER[0]] if header else []
                text = self.read(pdf_bytes(first, ledger([*tail, (code, "长沙", "60")]), extra_fonts=CJK))
                rows = self.app.pdf_extract_pdf_rows(self.path)
                self.assertIn(f"{code} | 长沙 | 60", text)
                self.assertEqual("续表" in text, expected)
                self.assertEqual(any(r["Code"] == code for r in rows["rows"]), expected)
                self.assertEqual("pdf_table_uncertain" in [item["code"] for item in notices], not expected)
