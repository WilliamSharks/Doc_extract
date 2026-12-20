"""Synthetic ruled PDF tables with real horizontal and vertical cell spans."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import layout
from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from tests.test_pdf_golden import grid, pdf_bytes
from tests.test_pdf_margins import label


FIELDS = ["Code", "Sales / Net", "Sales / Tax", "Region"]
DATA = [("B100", "10", "21", "North"), ("B101", "12", "7", "East")]
MORE = [("B102", "15", "4", "West"), ("B103", "9", "3", "South")]


def merged(rows=DATA, children=("Net", "Tax"), parent="Sales"):
    raw = grid([("Code", parent, "", "Region"), ("", *children, ""), *rows])
    return (raw.replace(b"240 300 m", b"240 276 m")
            .replace(b"20 276 m 460 276", b"130 276 m 350 276"))


def three_levels():
    raw = grid([("Code", "Ledger", "", ""), ("", "Sales", "", "Region"), ("", "Net", "Tax", ""), *DATA])
    return (raw.replace(b"240 300 m", b"240 252 m").replace(b"350 300 m", b"350 276 m")
            .replace(b"20 276 m 460 276", b"130 276 m 460 276")
            .replace(b"20 252 m 460 252", b"130 252 m 350 252"))


class PdfHeaderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_ALIGNED_TABLE_SUPPLEMENT": "1", "PDF_TABLE_HEADER_MATCH_SCORE": "60",
            "PDF_TABLE_MIN_MATCHED_HEADERS": "2", "PDF_TRACE_MAX_HTML_CHARS": "1200000",
        }))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "合并表头.pdf"

    def test_span_geometry_repeats_and_headerless_continuations_keep_real_locations(self):
        self.path.write_bytes(pdf_bytes(merged(), merged(MORE[:1], parent="SALES"), grid(MORE[1:])))
        repeats = set()
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path, repeated_headers=repeats)
            text = self.app.pdf__read_file_for_langchain(self.path)
            chunks = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
            aligned, stats = self.app.pdf__extract_aligned_pdf_table_rows(self.path, FIELDS)
        expected = [dict(zip(FIELDS, row, strict=True)) for row in DATA + MORE]
        self.assertEqual(result["columns"], FIELDS)
        self.assertEqual(result["rows"], expected)
        positions = [(1, 3), (1, 4), (2, 3), (3, 1)]
        self.assertEqual(result["row_sources"], [dict(page=p, table=1, row=r) for p, r in positions])
        self.assertEqual(stats["rows"], 4)
        self.assertEqual(aligned, [dict(item, 来源页码=str(p)) for item, (p, _) in zip(expected, positions)])
        self.assertEqual(notices, [dict(code="pdf_multilevel_header", total=3, count=2, pages=[1, 2])])
        self.assertEqual(text.count(" | ".join(FIELDS)), 1)
        self.assertEqual(text.count("列名承自第 1 页：" + "、".join(FIELDS)), 2)
        self.assertTrue(text.endswith("\n\n".join(chunk["text"] for chunk in chunks)))
        self.assertEqual(repeats, {frozenset(("code", "sales/net", "sales/tax", "region"))})
        self.app.pdf_attach_pdf_trace_to_result(result, self.path, self.path.name)
        selectors = [item["source_selector"] for item in result["trace_items"] if item["field"] == FIELDS[2]]
        self.assertEqual(selectors, [f"pdf:p{p}:t1:r{r}:c3" for p, r in positions])
        preview = result["source_document"]["html"]
        for row, col in ((1, 2), (2, 3)):
            self.assertIn(f'<th data-source-cell="pdf:p1:t1:r{row}:c{col}"', preview)
        self.assertIn('<td data-source-cell="pdf:p2:t1:r3:c3"', preview)
        self.assertIn('<td data-source-cell="pdf:p3:t1:r1:c3"', preview)
        physical = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]["pages"]
        self.assertEqual([(p["tables"][0]["header_page"], p["tables"][0]["header_row"]) for p in physical],
                         [(1, 2), (1, 2), (1, 0)])

    def test_two_hierarchies_on_one_page_count_once_in_diagnostics(self):
        second = b"\nq 1 0 0 1 0 -145 cm\n" + merged(MORE) + b"\nQ"
        self.path.write_bytes(pdf_bytes(merged() + second))
        with layout.capture() as notices:
            rows = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(notices, [dict(code="pdf_multilevel_header", total=1, count=1, pages=[1])])
        self.assertEqual([src["table"] for src in rows["row_sources"]], [1, 1, 2, 2])

    def test_nested_groups_and_same_leaf_names_use_full_paths(self):
        twins = grid([("East", "", "West", ""), ("Qty", "Tax", "Qty", "Tax"), ("4", "1", "9", "2")])
        twins = twins.replace(b"130 300 m", b"130 276 m").replace(b"350 300 m", b"350 276 m")
        cases = [
            (three_levels(), ["Code", "Ledger / Sales / Net", "Ledger / Sales / Tax", "Ledger / Region"], DATA),
            (twins, ["East / Qty", "East / Tax", "West / Qty", "West / Tax"], [("4", "1", "9", "2")]),
        ]
        for source, fields, records in cases:
            with self.subTest(fields=fields), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(source))
                result = self.app.pdf_extract_pdf_rows(self.path)
                self.assertEqual(result["columns"], fields)
                self.assertEqual(result["rows"], [dict(zip(fields, values, strict=True)) for values in records])
                self.assertEqual(notices, [dict(code="pdf_multilevel_header", total=1, count=1, pages=[1])])

    def test_uncertain_spans_do_not_create_fields_drop_values_or_carry_a_header(self):
        # The middle cell on the second tier crosses the boundary between East and West.
        crossing = grid([("East", "", "West", ""), ("Qty", "Total", "", "Tax"), *DATA])
        crossing = (crossing.replace(b"130 300 m", b"130 276 m").replace(b"350 300 m", b"350 276 m")
                    .replace(b"240 300 m", b"240 300 m 240 276 l S\n240 252 m"))
        for name, stream in (("crossed", crossing), ("duplicate", merged(children=("Tax", "T AX"))),
                             ("blank", merged(children=("Net", ""))), ("numeric", merged(children=("3", "Tax")))):
            with self.subTest(name=name), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(stream, grid(MORE[:1])))
                result = self.app.pdf_extract_pdf_rows(self.path)
                text = self.app.pdf__read_file_for_langchain(self.path)
                aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, FIELDS)
                self.assertEqual(notices, [dict(code="pdf_header_uncertain", total=2, count=1, pages=[1])])
                self.assertEqual(result["rows"], [])
                self.assertEqual(aligned, [])
                self.assertNotIn("续表", text)
                self.assertIn("原始网格", text)
                for row in DATA + MORE[:1]:
                    self.assertIn(" | ".join(row), text)
                preview = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
                self.assertEqual(preview["pages"][0]["tables"][0]["headers"], [])

    def test_template_alignment_requires_unambiguous_paths_even_on_headerless_pages(self):
        twins = grid([("East", "", "West", ""), ("Qty", "Tax", "Qty", "Tax"), ("4", "1", "9", "2")])
        twins = twins.replace(b"130 300 m", b"130 276 m").replace(b"350 300 m", b"350 276 m")
        self.path.write_bytes(pdf_bytes(twins, grid([("5", "3", "8", "6")])))
        repeats = set()
        plain = self.app.pdf_extract_pdf_rows(self.path, repeated_headers=repeats)
        self.assertEqual(len(plain["rows"]), 2)
        self.assertEqual(repeats, set())
        ambiguous, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, ["Qty", "Tax"])
        self.assertEqual(ambiguous, [])
        exact, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, ["West / Tax", "East / Qty"])
        self.assertEqual(exact, [
            {"West / Tax": "2", "East / Qty": "4", "来源页码": "1"},
            {"West / Tax": "6", "East / Qty": "5", "来源页码": "2"},
        ])
        self.path.write_bytes(pdf_bytes(merged()))
        unique, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, ["Tax", "Net"])
        self.assertEqual(unique, [{"Tax": "21", "Net": "10", "来源页码": "1"},
                                  {"Tax": "7", "Net": "12", "来源页码": "1"}])

    def test_full_width_title_and_blank_cells_are_not_merge_evidence(self):
        simple = [("Code", "Net", "Tax", "Region"), *DATA]
        titled = grid([("Statement", "", "", ""), *simple])
        for x in (130, 240, 350):
            titled = titled.replace(f"{x} 300 m".encode(), f"{x} 276 m".encode())
        with layout.capture() as notices:
            self.path.write_bytes(pdf_bytes(titled))
            result = self.app.pdf_extract_pdf_rows(self.path)
            self.assertEqual(result["rows"], [dict(zip(simple[0], values)) for values in DATA])
            self.assertEqual(result["row_sources"][0]["row"], 3)
            self.path.write_bytes(pdf_bytes(grid([("Code", "Sales", "", "Region"), *DATA])))
            self.assertNotIn("Sales /", self.app.pdf__read_file_for_langchain(self.path))
        self.assertEqual(notices, [])

    def test_new_heading_blocks_parent_inheritance(self):
        self.path.write_bytes(pdf_bytes(merged(), label("New statement", 28, 308) + grid(MORE[:1])))
        with layout.capture() as notices:
            text = self.app.pdf__read_file_for_langchain(self.path)
        self.assertNotIn("续表", text)
        self.assertIn("New statement", text)
        self.assertIn("B102 | 15 | 4 | West", text)
        self.assertIn(dict(code="pdf_table_uncertain", total=2, count=1, pages=[2]), notices)
