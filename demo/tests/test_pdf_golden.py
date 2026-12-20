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
    commands = [f"{x} 300 m {x} {bottom} l S" for x in range(20, 461, 110)]
    for index, row in enumerate(rows):
        y = 300 - 24 * index
        commands.append(f"20 {y} m 460 {y} l S")
        for col, text in enumerate(row):
            if text:
                commands.append(f"BT /F1 10 Tf {28 + col * 110} {y - 16} Td ({text}) Tj ET")
    commands.append(f"20 {bottom} m 460 {bottom} l S")
    return "\n".join(commands).encode("ascii")


def pdf_bytes(*pages):
    """Assemble a PDF with built-in Courier and a tiny synthetic raster."""
    refs = b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(pages), refs),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 4 >>\nstream\n\xff\xe0\xe0\xff\nendstream",
    ]
    for content in pages:
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 480 320] "
                       b"/Resources << /Font << /F1 3 0 R >> /XObject << /Im1 4 0 R >> >> "
                       b"/Contents %d 0 R >>" % (len(objects) + 2))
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
