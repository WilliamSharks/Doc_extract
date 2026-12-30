"""Coverage and non-destructive repair of repeated narrative records."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

from tests.isolated_runtime import load_test_app, offline_network


HEADERS = ["项目名称", "收入（万元）", "成本（万元）", "员工（人）"]
ROWS = [dict(zip(HEADERS, (name, str(n), str(n - 1), str(n * 10))))
        for name, n in zip(("海港", "北岭", "信城", "新湾"), range(1, 5))]


class ProseReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_COMPLETENESS_RETRY": "1", "PDF_COMPLETENESS_ALWAYS": "0",
            "PDF_COMPLETENESS_PAGE_THRESHOLD": "2", "PDF_COMPLETENESS_CHUNK_MAX_PAGES": "3",
        }))
        from backend.embedded import pdf_backend as pdf
        self.pdf = pdf
        self.snap = pdf.PdfSnapshot()
        for i, body in enumerate((
            "海港收入1万元，成本0万元，员工10人。北岭收入2万元，成",
            "本1万元，员工20人。信城收入3万元，成本2万元，员工30人。",
            "新湾收入4万元，成本3万元，员工40人。"), 1):
            self.snap.remember(i, 3, body, [], f"[--- 第 {i} 页 / 共 3 页 ---]\n【文本】\n{body}", clean=False)

    def extract(self, base, extra):
        with patch.object(self.pdf, "pdf__analyze_pdf_text_chunk_with_openai_sdk",
                          return_value=json.dumps(extra)) as self.calls:
            return self.pdf.pdf_maybe_improve_pdf_completeness(
                "x.pdf", "x.pdf", "offline", "", HEADERS, {}, dict(mode="rows", rows=base, columns=HEADERS),
                snapshot=self.snap)

    def test_full_coverage_including_page_break_and_zero_skips_retry(self):
        result = self.extract(ROWS, [])
        self.calls.assert_not_called()
        self.assertEqual(result["pdf_completeness_diagnostics"]["verified_prose_rows"], 4)

    def test_one_incomplete_sentence_and_one_missing_record(self):
        first = deepcopy(ROWS)
        first[1][HEADERS[2]] = ""
        del first[2]
        extra = dict(ROWS[1])
        extra[HEADERS[1]] += " 万元"
        result = self.extract(first, [extra, ROWS[2]])
        self.assertEqual(result["rows"], ROWS)
        self.assertEqual(first[1][HEADERS[2]], "")
        self.calls.assert_called_once()
        text = self.calls.call_args.kwargs["chunk_text"]
        self.assertIn("信城", text)
        self.assertIn("北岭", text)
        self.assertNotIn("海港", text)
        self.assertNotIn("新湾", text)
        diag = result["pdf_completeness_diagnostics"]
        self.assertEqual((diag["added_rows"], diag["filled_cells"], diag["pending_fragments"]), (1, 1, 0))

    def test_fill_only_never_appends_duplicate_row(self):
        base = deepcopy(ROWS)
        base[1][HEADERS[2]] = ""
        result = self.extract(base, [ROWS[1], ROWS[1]])
        self.assertEqual(result["rows"], ROWS)
        self.assertEqual(result["pdf_completeness_diagnostics"]["added_rows"], 0)

    def test_no_cross_record_or_unverified_numeric_repairs(self):
        first = deepcopy(ROWS)
        first[1][HEADERS[2]] = ""
        for bad in ("9", "-1", "01", "1亿元", "3", ""):
            with self.subTest(bad=bad):
                result = self.extract(first, [{**ROWS[1], HEADERS[2]: bad}])
                self.assertEqual(result["rows"], first)
                self.assertEqual(result["pdf_completeness_diagnostics"]["pending_fragments"], 1)

    def test_ambiguous_record_identity_keeps_page_review(self):
        for rows in ([*ROWS, ROWS[2]], [{**ROWS[0], "日期": "2025-12-01"}, *ROWS[1:]],
                     [dict(ROWS[0], 项目名称="北岭"), *ROWS[1:]]):
            result = self.extract(rows, [])
            self.assertTrue(self.calls.called)
            self.assertNotIn("verified_prose_rows", result["pdf_completeness_diagnostics"])

    def test_same_currency_column_swap_does_not_skip_review(self):
        rows = deepcopy(ROWS)
        rows[1].update({HEADERS[1]: "1", HEADERS[2]: "2"})
        self.extract(rows, [])
        self.assertTrue(self.calls.called)

    def test_unit_equivalence_only_for_declared_unit(self):
        base = [ROWS[0], ROWS[0]]
        same = {**ROWS[0], HEADERS[1]: "1 万元"}
        wrong = {**ROWS[0], HEADERS[1]: "1元"}
        rows, count = self.pdf.pdf__merge_rows_additive(base, [same, wrong], HEADERS)
        self.assertEqual((rows, count), ([*base, wrong], 1))

    def test_review_hints_preserve_records_and_zero(self):
        from backend import layout
        from backend.extraction import _check_coverage
        rows = [{"Cost": 0}, {"Cost": 0}, {"Cost": ""}]
        result = dict(mode="rows", rows=rows, columns=["Cost"], template_header_map={"成本": "Cost"},
                      parse_validation={}, pdf_completeness_diagnostics={"pending_fragments": 2})
        with layout.capture() as notices:
            _check_coverage(result, ["成本", "税率"], "应提取 4 行", model_rows=True)
        self.assertEqual(result["parse_validation"], dict(
            expected_rows=4, pending_fragments=2, repeated_rows=1, blank_cells=1,
            blank_fields={"成本": 1}, unmapped_fields=["税率"]))
        self.assertEqual({r["code"] for r in notices},
                         {"template_blanks", "pdf_pending_records", "repeated_rows", "row_count_mismatch"})
        self.assertEqual(len(result["rows"]), 3)
