"""Read real ruled PDFs with a deterministic offline model, including lost records."""
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from tests.test_pdf_golden import grid, pdf_bytes
from tests.test_pdf_margins import label
from tests.test_unified_extraction import word_bytes


class PdfReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_COMPLETENESS_RETRY": "1", "PDF_ALIGNED_TABLE_SUPPLEMENT": "1",
            "PDF_COMPLETENESS_ALWAYS": "0", "PDF_TRACE_ENABLED": "1",
        }))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.source = self.folder / "ledger.pdf"
        self.guide = self.folder / "guide.docx"
        self.cols = ("Code", "Region", "Amount", "Date")
        self.guide.write_bytes(word_bytes([self.cols, ["{" + k + "}" for k in self.cols]]))
        self.rows = [("A%04d" % i, "North", str(i * 7) + ".10", "2026-04-%02d" % (i % 30 + 1))
                     for i in range(96)]

    def parse(self, rows, *, missing="", extra_page=None, template=True, requirement=None, override=None):
        import pdfplumber
        from backend import extraction, layout, llm_controller
        from backend.embedded import pdf_backend as pdf
        from backend.pdf_tables import TableReader

        bodies = [grid([self.cols, *rows[i:i + 8]]) for i in range(0, len(rows), 8)]
        if extra_page:
            bodies.append(extra_page)
        self.source.write_bytes(pdf_bytes(*bodies))
        self.requests = []
        self.retry = []
        removed = []

        def model(body, instruction, engine, **options):
            retry = bool(options.get("max_output_tokens"))
            (self.retry if retry else self.requests).append(body)
            records = []
            for line in body.splitlines():
                if not re.match(r"^A\d{4} *\|", line):
                    continue
                row = dict(zip(self.cols, map(str.strip, line.split("|")), strict=True))
                if not retry and row["Code"] == missing and not removed:
                    removed.append(row)
                    continue
                if not retry and override and row["Code"] == "A0002":
                    row.update(override)
                records.append(row)
            return json.dumps(records)

        with patch.object(pdfplumber, "open", wraps=pdfplumber.open) as opens, \
                patch.object(TableReader, "read", autospec=True, side_effect=TableReader.read) as reads, \
                patch.object(llm_controller, "_extract_one_chunk", model), layout.capture() as notices:
            result = extraction.extract_source(str(self.source), self.source.name, "ollama",
                requirement or "Extract Code, Region, Amount, Date", str(self.guide) if template else "",
                "", pdf.pdf_analyze_document)
            self.notices = notices
        self.assertEqual(opens.call_count, 1)
        self.assertEqual(reads.call_count, len(bodies))
        self.assertTrue(self.requests)
        return result

    def assert_rows(self, result, rows):
        expected = [dict(zip(self.cols, row)) for row in rows]
        self.assertEqual(result["rows"], expected)
        self.assertEqual(result["row_count"], len(rows))

    def test_complete_grid_needs_no_second_pass(self):
        result = self.parse(self.rows)
        self.assert_rows(result, self.rows)
        self.assertFalse(self.retry)
        self.assertEqual(result["pdf_completeness_diagnostics"]["verified_pages"], 12)

    def test_missing_middle_row_recovers_in_place_with_trace(self):
        result = self.parse(self.rows, missing="A0043")
        self.assert_rows(result, self.rows)
        self.assertFalse(self.retry)
        self.assertEqual(result["pdf_completeness_diagnostics"]["added_rows"], 1)
        match = next(item for item in result["trace_items"]
                     if item["row_index"] == 43 and item["field"] == "Code")
        self.assertEqual(match["source_selector"], "pdf:p6:t1:r5:c1")

    def test_two_identical_physical_records_survive_a_missing_copy(self):
        rows = [*self.rows[:4], self.rows[3], *self.rows[4:7]]
        result = self.parse(rows, missing="A0003", template=False)
        self.assert_rows(result, rows)
        self.assertFalse(self.retry)

    def test_only_unverified_pages_are_rechecked(self):
        result = self.parse(self.rows[:24], extra_page=label("Additional terms", 28, 200))
        self.assert_rows(result, self.rows[:24])
        self.assertEqual(len(self.retry), 1)
        self.assertIn("Additional", self.retry[0])
        self.assertNotIn("A0001", self.retry[0])

    def test_model_repair_reorders_only_source_confirmed_rows(self):
        with patch.dict(os.environ, {"PDF_ALIGNED_TABLE_SUPPLEMENT": "0"}):
            result = self.parse(self.rows[:32], missing="A0013")
        self.assert_rows(result, self.rows[:32])
        self.assertEqual(len(self.retry), 1)
        self.assertIn("A0013", self.retry[0])
        self.assertNotIn("A0001", self.retry[0])

    def test_confirmed_numeric_correction_uses_physical_precision_and_no_duplicate(self):
        result = self.parse(self.rows[:8], override={"Amount": "14"})
        self.assert_rows(result, self.rows[:8])
        self.assertEqual(result["pdf_completeness_diagnostics"]["numeric_source_repairs"], 1)
        self.assertEqual(result["pdf_completeness_diagnostics"]["added_rows"], 0)
        self.assertFalse(self.retry)

    def test_ambiguous_repair_warns_and_does_not_add_contradictory_rows(self):
        result = self.parse(self.rows[:8], override={"Region": "South", "Amount": "14"})
        self.assertEqual(len(result["rows"]), 8)
        self.assertTrue(result["pdf_completeness_diagnostics"]["reason"].startswith("conflicting"))
        self.assertIn("pdf_grid_conflict", [item["code"] for item in self.notices])

    def test_explicit_always_still_forces_model(self):
        with patch.dict(os.environ, {"PDF_COMPLETENESS_ALWAYS": "1"}):
            result = self.parse(self.rows[:8])
        self.assert_rows(result, self.rows[:8])
        self.assertEqual(len(self.retry), 1)
