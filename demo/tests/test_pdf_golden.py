"""Offline, deterministic PDF goldens. Values below are independent of the parser."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from backend import layout


# A ruled ledger continues on the next page with reordered columns. A blank
# spacer is a real grid row, not a record. Repeated zeros require row context.
FIRST = [
    ("Code", "Region", "Amount", "Date"),
    ("A100", "North", "1,200.00", "2026-04-10"),
    ("", "", "", ""),
    ("A101", "South", "0", ""),
]
SECOND = [
    ("Date", "Region", "Code", "Amount"),
    ("2026-04-11", "East", "A102", "-3.50"),
    ("2026-04-12", "North", "A103", "0"),
]
CONTINUATION = [
    ("A102", "East", "-3.50", "2026-04-11"),
    ("A103", "North", "0", "2026-04-12"),
]
EXPECTED = [
    {"Code": "A100", "Region": "North", "Amount": "1,200.00", "Date": "2026-04-10"},
    {"Code": "A101", "Region": "South", "Amount": "0", "Date": ""},
    {"Code": "A102", "Region": "East", "Amount": "-3.50", "Date": "2026-04-11"},
    {"Code": "A103", "Region": "North", "Amount": "0", "Date": "2026-04-12"},
]
SCAN = b"q 480 0 0 320 0 0 cm /Im1 Do Q\n"


def grid(rows):
    """Draw actual vector lines and text, without a PDF generator dependency."""
    bottom = 300 - 24 * len(rows)
    right = 20 + len(rows[0]) * 110
    commands = [f"{x} 300 m {x} {bottom} l S" for x in range(20, right + 1, 110)]
    for index, row in enumerate(rows):
        y = 300 - 24 * index
        commands.append(f"20 {y} m {right} {y} l S")
        for col, text in enumerate(row):
            if text:
                commands.append(f"BT /F1 10 Tf {28 + col * 110} {y - 16} Td ({text}) Tj ET")
    commands.append(f"20 {bottom} m {right} {bottom} l S")
    return "\n".join(commands).encode("ascii")


def pdf_bytes(*pages, rotations=None, extra_fonts=b""):
    """Assemble a PDF with built-in Courier and a tiny synthetic raster."""
    refs = b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(pages), refs),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 4 >>\nstream\n\xff\xe0\xe0\xff\nendstream",
    ]
    for number, content in enumerate(pages, 1):
        rotate = b"/Rotate %d " % rotations[number] if rotations and number in rotations else b""
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 480 320] "
                       b"%s/Resources << /Font << /F1 3 0 R %s>> /XObject << /Im1 4 0 R >> >> "
                       b"/Contents %d 0 R >>" % (rotate, extra_fonts, len(objects) + 2))
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content))
    data = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    xref = len(data)
    size = len(objects) + 1
    data.extend(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for pos in offsets:
        data.extend(b"%010d 00000 n \n" % pos)
    data.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n" % (size, xref) + b"%%EOF\n")
    return bytes(data)


class PdfGoldenTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_ALIGNED_TABLE_SUPPLEMENT": "1", "PDF_TABLE_HEADER_MATCH_SCORE": "60",
            "PDF_TABLE_MIN_MATCHED_HEADERS": "2", "PDF_TRACE_ENABLED": "1",
            "PDF_TRACE_ROW_MIN_SCORE": "35", "PDF_TRACE_CELL_MIN_SCORE": "45",
            "PDF_TRACE_MAX_HTML_CHARS": "1200000", "PDF_TRACE_LINE_CHARS": "1800",
            "PDF_TRACE_TEXT_BLOCKS_PER_PAGE": "300", "PDF_COMPLETENESS_CHUNK_MAX_PAGES": "2",
            "PDF_COMPLETENESS_CHUNK_CHARS": "35000",
        }))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "跨页台账 #01.pdf"

    def test_continued_ledger_business_fields_and_cell_locations(self):
        self.path.write_bytes(pdf_bytes(grid(FIRST), grid(SECOND)))
        result = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(result["columns"], ["Code", "Region", "Amount", "Date"])
        self.assertEqual(result["rows"], EXPECTED)
        self.assertEqual(self.app.pdf_extract_pdf_rows(self.path, max_rows=3)["rows"], EXPECTED[:3])

        self.app.pdf_attach_pdf_trace_to_result(result, self.path, self.path.name)
        locations = result["trace_items"]
        self.assertEqual(len(locations), 15)
        by_field = {(item["row_index"], item["field"]): item for item in locations}
        # Physical row and column positions in canonical business-field order.
        positions = [(1, 2, (1, 2, 3, 4)), (1, 4, (1, 2, 3, 4)),
                     (2, 2, (3, 2, 4, 1)), (2, 3, (3, 2, 4, 1))]
        for index, (page, row, columns) in enumerate(positions):
            for (name, value), col in zip(EXPECTED[index].items(), columns, strict=True):
                with self.subTest(index=index, field=name):
                    if not value:
                        self.assertNotIn((index, name), by_field)
                        continue
                    item = by_field[index, name]
                    self.assertEqual(item["value"], value)
                    self.assertEqual(item["source_page"], page)
                    self.assertEqual(item["source_file"], self.path.name)
                    self.assertEqual(item["source_selector"], f"pdf:p{page}:t1:r{row}:c{col}")
                    self.assertIn(f'data-source-cell="{item["source_selector"]}"', result["source_document"]["html"])

    def test_headerless_first_rows_survive_multiple_pages_and_independent_model_chunks(self):
        self.path.write_bytes(pdf_bytes(grid(FIRST), grid(CONTINUATION[:1]), grid(CONTINUATION[1:])))
        with layout.capture() as notices:
            rows = self.app.pdf_extract_pdf_rows(self.path)
            text = self.app.pdf__read_file_for_langchain(self.path)
            pages = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
            aligned, stats = self.app.pdf__extract_aligned_pdf_table_rows(self.path, list(EXPECTED[0]))
        self.assertEqual(notices, [])
        self.assertEqual(rows["rows"], EXPECTED)
        self.assertEqual(rows["columns"], list(EXPECTED[0]))
        self.assertEqual(rows["row_sources"], [
            {"page": 1, "table": 1, "row": 2}, {"page": 1, "table": 1, "row": 4},
            {"page": 2, "table": 1, "row": 1}, {"page": 3, "table": 1, "row": 1},
        ])
        self.assertEqual(aligned, [dict(row, 来源页码=p) for row, p in
                                   zip(EXPECTED, ("1", "1", "2", "3"), strict=True)])
        self.assertEqual(stats["tables_used"], 3)
        self.assertTrue(text.endswith("\n\n".join(page["text"] for page in pages)))
        chunks = self.app.pdf__build_pdf_completeness_chunks(pages)
        self.assertEqual(chunks[1]["pages"], [3])
        self.assertIn("第 1 页：Code、Region、Amount、Date", chunks[1]["text"])
        self.assertIn("A103 | North | 0 | 2026-04-12", chunks[1]["text"])
        self.app.pdf_attach_pdf_trace_to_result(rows, self.path, self.path.name)
        locations = {item["value"]: item["source_selector"] for item in rows["trace_items"]}
        self.assertEqual(locations["A102"], "pdf:p2:t1:r1:c1")
        self.assertEqual(locations["A103"], "pdf:p3:t1:r1:c1")
        self.assertIn('<td data-source-cell="pdf:p2:t1:r1:c1"', rows["source_document"]["html"])

    def test_explicit_page_disambiguates_identical_rows_returned_in_reverse_order(self):
        self.path.write_bytes(pdf_bytes(grid(FIRST), grid(FIRST)))
        source = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
        for name, page in (("来源页码", "2"), ("Source page", "2-2"), ("source_page", 2)):
            with self.subTest(field=name):
                result = dict(mode="rows", columns=[*EXPECTED[0], name],
                              rows=[{**EXPECTED[0], name: page}, EXPECTED[0]])
                items = self.app.pdf_build_pdf_trace_items_for_result(result, source, self.path.name)
                self.assertEqual([(item["field"], item["source_selector"]) for item in items],
                                 [(field, f"pdf:p{p}:t1:r2:c{col}") for p in (2, 1)
                                  for col, field in enumerate(EXPECTED[0], 1)])

    def test_bottom_to_top_alignment_can_carry_non_sequential_rows(self):
        first = b"q 1 0 0 1 0 -190 cm\n" + grid([("City", "Amount"), ("Paris", "0")]) + b"\nQ"
        self.path.write_bytes(pdf_bytes(first, grid([("Lyon", "19.50")])))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(notices, [])
        self.assertEqual(result["rows"], [{"City": "Paris", "Amount": "0"}, {"City": "Lyon", "Amount": "19.50"}])

    def test_repeated_headers_are_removed_without_collapsing_equal_data_or_changing_provenance(self):
        repeated = [FIRST[0], FIRST[1], FIRST[0], FIRST[3]]
        self.path.write_bytes(pdf_bytes(grid(FIRST), grid(repeated)))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
            aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, list(EXPECTED[0]))
            text = self.app.pdf__read_file_for_langchain(self.path)
        self.assertEqual(notices, [])
        self.assertEqual(result["rows"], EXPECTED[:2] * 2)
        self.assertEqual([item["来源页码"] for item in aligned], ["1", "1", "2", "2"])
        self.assertEqual(text.count("Code | Region | Amount | Date"), 1)
        self.assertEqual(text.count("A100 | North | 1,200.00 | 2026-04-10"), 2)
        self.app.pdf_attach_pdf_trace_to_result(result, self.path, self.path.name)
        self.assertEqual([item["source_selector"] for item in result["trace_items"] if item["field"] == "Code"],
                         ["pdf:p1:t1:r2:c1", "pdf:p1:t1:r4:c1", "pdf:p2:t1:r2:c1", "pdf:p2:t1:r4:c1"])

    def test_normalized_repeat_and_mid_page_heading_do_not_split_columns_or_hide_first_data_row(self):
        updated = ("C ODE", "region", "AMOUNT", "Date")
        for continued in ([updated, *CONTINUATION], [CONTINUATION[0], updated, CONTINUATION[1]]):
            with self.subTest(first=continued[0]), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(grid(FIRST), grid(continued)))
                result = self.app.pdf_extract_pdf_rows(self.path)
                self.assertEqual(result["columns"], list(EXPECTED[0]))
                self.assertEqual(result["rows"], EXPECTED)
                self.assertEqual(result["row_sources"][2]["row"], 2 if continued[0] == updated else 1)
                self.assertEqual(result["row_sources"][-1]["row"], 3)
                aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, list(EXPECTED[0]))
                self.assertEqual(aligned[2:], [dict(row, 来源页码="2") for row in EXPECTED[2:]])
                self.assertEqual(notices, [])

    def test_only_full_model_header_echoes_on_confirmed_repeats_can_be_filtered(self):
        from backend.pdf_tables import drop_header_echoes

        self.path.write_bytes(pdf_bytes(grid(FIRST), grid([FIRST[0], *CONTINUATION])))
        verified = set()
        self.app.pdf_extract_pdf_rows(self.path, repeated_headers=verified)
        echo = dict(zip(FIRST[0], FIRST[0]))
        partial = dict(echo, Code="A108")
        records = [echo, partial, EXPECTED[0], EXPECTED[0]]
        result = dict(mode="rows", rows=records, preview_rows=records[:2], row_count=4)
        drop_header_echoes(result, set())
        self.assertEqual(result["rows"], records)
        drop_header_echoes(result, verified)
        self.assertEqual(result["rows"], records[1:])
        self.assertEqual(result["preview_rows"], records[1:3])
        self.assertEqual(result["row_count"], 3)
        result = dict(mode="rows", rows=[echo])
        drop_header_echoes(result, verified)
        self.assertEqual(result["rows"], [echo])

    def test_new_section_with_same_columns_keeps_its_own_header_and_title(self):
        title = b"BT /F1 10 Tf 28 308 Td (Code Region Amount Date) Tj ET\n"
        self.path.write_bytes(pdf_bytes(grid(FIRST), title + grid([FIRST[0], *CONTINUATION])))
        text = self.app.pdf__read_file_for_langchain(self.path)
        self.assertNotIn("续表", text)
        self.assertIn("Code Region Amount Date", text)
        self.assertEqual(text.count("Code | Region | Amount | Date"), 2)
        self.assertEqual(self.app.pdf_extract_pdf_rows(self.path)["rows"], EXPECTED)

    def test_incomplete_leading_row_and_unsupported_header_keep_the_raw_grid(self):
        merged_first = grid(FIRST).replace(b"130 300 m", b"130 276 m")
        year_header = [("Code", "Region", "2024", "2025"), FIRST[1]]
        for first, second in (
            (grid(FIRST), grid([("A102", "", "", ""), CONTINUATION[1]])),
            (grid(FIRST), grid([("A102", "", "", "")])),
            (grid(year_header), grid(CONTINUATION)),
            (merged_first, grid(CONTINUATION)),
        ):
            with self.subTest(start=second[:50]), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(first, second))
                text = self.app.pdf__read_file_for_langchain(self.path)
                self.assertNotIn("续表", text)
                self.assertIn("A102 | ", text)
                self.assertEqual(notices, [{"code": "pdf_table_uncertain", "total": 2, "count": 1, "pages": [2]}])

    def test_width_or_grid_or_type_changes_preserve_raw_tables_and_report_once(self):
        cases = [
            (grid([("Office", "City"), ("West", "Oslo")]), "pdf_table_width", "Office | City"),
            (b"q 1 0 0 1 8 0 cm\n" + grid(CONTINUATION) + b"\nQ", "pdf_table_uncertain", "A102 | East"),
            (grid([("A102", "East", "Unknown", "2026-04-11"), CONTINUATION[1]]),
             "pdf_table_uncertain", "A102 | East | Unknown"),
            (b"BT /F1 10 Tf 28 308 Td (New ledger) Tj ET\n" + grid(CONTINUATION),
             "pdf_table_uncertain", "A102 | East"),
        ]
        for second, code, raw in cases:
            with self.subTest(raw=raw, code=code), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(grid(FIRST), second))
                result = self.app.pdf_extract_pdf_rows(self.path)
                text = self.app.pdf__read_file_for_langchain(self.path)
                aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, list(EXPECTED[0]))
                self.assertEqual(notices, [{"code": code, "total": 2, "count": 1, "pages": [2]}])
                self.assertEqual(result["rows"][:2], EXPECTED[:2])
                self.assertFalse(any(row.get("Code") for row in result["rows"][2:]))
                if code == "pdf_table_width":
                    self.assertEqual(result["rows"][2:], [{"Office": "West", "City": "Oslo"}])
                self.assertEqual(aligned, [dict(row, 来源页码="1") for row in EXPECTED[:2]])
                self.assertIn(raw, text)
                self.assertNotIn("续表", text)
                self.assertNotIn(code, text)
                trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
                self.assertTrue(trace["pages"][1]["tables"][0]["rows"][0]["row_text"].startswith(raw))

    def test_image_only_and_blank_pages_break_header_inheritance(self):
        for middle, code in ((SCAN, "pdf_ocr"), (b"", "pdf_empty")):
            with self.subTest(code=code), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(grid(FIRST), middle, grid(CONTINUATION)))
                text = self.app.pdf__read_file_for_langchain(self.path)
                self.assertEqual(notices, [{"code": code, "total": 3, "count": 1, "pages": [2]}])
                self.assertNotIn("续表", text)
                self.assertIn("A102 | East | -3.50", text)

    def test_long_document_warning_keeps_only_first_sixty_physical_page_numbers(self):
        small = grid([("Office", "City"), ("West", "Oslo")])
        self.path.write_bytes(pdf_bytes(*([grid(FIRST), small] * 32)))
        with layout.capture() as notices:
            self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(notices, [{"code": "pdf_table_width", "total": 64, "count": 63,
                                    "pages": list(range(2, 62))}])

    def test_scan_and_blank_pages_preserve_original_numbers_and_readable_content(self):
        # Page 3 has a raster *and* readable data. Only pages 2 and 4 need an OCR hint.
        note = b"BT /F1 10 Tf 28 270 Td (End of ledger.) Tj ET"
        self.path.write_bytes(pdf_bytes(grid(FIRST), SCAN, SCAN + grid(SECOND), SCAN, b"", note))
        with layout.capture() as notices:
            text = self.app.pdf__read_file_for_langchain(self.path)
        self.assertEqual(notices, [
            {"code": "pdf_ocr", "total": 6, "count": 2, "pages": [2, 4]},
            {"code": "pdf_empty", "total": 6, "count": 1, "pages": [5]},
        ])
        pages = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
        self.assertEqual([page["page"] for page in pages], [1, 3, 6])
        chunks = self.app.pdf__build_pdf_completeness_chunks(pages)
        self.assertEqual([chunk["pages"] for chunk in chunks], [[1, 3], [6]])
        self.assertTrue(text.endswith("\n\n".join(chunk["text"] for chunk in chunks)))
        self.assertNotIn("pdf_ocr", text)
        self.assertNotIn("pdf_empty", text)
        for page in (2, 4, 5):
            self.assertNotIn(f"第 {page} 页", text)
        for page, rows in zip(pages[:2], (FIRST, SECOND), strict=True):
            block = "\n".join(" | ".join(row) for row in rows if any(row))
            self.assertIn(f"[第 {page['page']} 页 结构化表格] [表格 1] ---\n{block}\n---", page["text"])
        self.assertIn("End of ledger.", pages[2]["text"])
        aligned, stats = self.app.pdf__extract_aligned_pdf_table_rows(self.path, list(EXPECTED[0]))
        self.assertEqual(stats, {"enabled": True, "tables_seen": 2, "tables_used": 2, "rows": 4})
        expected = [dict(row, 来源页码=page) for row, page in zip(EXPECTED, ("1", "1", "3", "3"), strict=True)]
        self.assertEqual(aligned, expected)
        preview = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
        self.assertEqual([page["page"] for page in preview["pages"] if page["tables"]], [1, 3])
        self.assertEqual([page["page"] for page in preview["pages"] if page["text_blocks"]], [1, 3, 6])
