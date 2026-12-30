"""Offline checks for field-level PDF supplement requests and their evidence."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

from tests.isolated_runtime import load_test_app, offline_network


KEY, SALES, COST, STAFF, PROFIT = HEADERS = ["项目名称", "收入（万元）", "成本（万元）", "员工（人）", "净利（万元）"]
ROWS = [
    dict(zip(HEADERS, ("金港", "3", "0", "11", "3"))),
    dict(zip(HEADERS, ("南川", "7", "5", "28", "2"))),
    dict(zip(HEADERS, ("河东", "4", "6", "35", "-2"))),
]


class TargetedReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_COMPLETENESS_RETRY": "1", "PDF_COMPLETENESS_ALWAYS": "0",
            "PDF_COMPLETENESS_PAGE_THRESHOLD": "2", "PDF_COMPLETENESS_CHUNK_MAX_PAGES": "3",
            "PDF_COMPLETENESS_CHUNK_CHARS": "5000", "PDF_COMPLETENESS_MAX_CHUNKS": "5",
        }))
        from backend.embedded import pdf_backend as pdf
        self.pdf = pdf
        self.lines = ["金港收入3万元，成本0万元，员工11人，净利3万元。",
                      "南川收入7万元，成本5万元，员工28人，净利2万元。",
                      "河东收入4万元，成本6万元，员工35人，净利-2万元。"]
        self.base = deepcopy(ROWS)

    def snapshot(self):
        snapshot = self.pdf.PdfSnapshot()
        for i, line in enumerate(self.lines, 1):
            snapshot.remember(i, len(self.lines), line, [], line, clean=False)
        return snapshot

    def review(self, *responses):
        raw = [item if isinstance(item, Exception) else json.dumps(item) for item in responses]
        with patch.object(self.pdf, "pdf__analyze_pdf_text_chunk_with_openai_sdk", side_effect=raw) as calls:
            result = self.pdf.pdf_maybe_improve_pdf_completeness(
                "test.pdf", "test.pdf", "offline", "提取项目明细", HEADERS, {},
                dict(rows=self.base, mode="rows", columns=HEADERS), snapshot=self.snapshot())
        self.calls = [call.kwargs for call in calls.call_args_list]
        self.diag = result["pdf_completeness_diagnostics"]
        return result["rows"]

    def test_same_schema_uses_only_key_and_blanks_in_one_compact_request(self):
        del self.base[0][COST]
        self.base[1][COST] = ""
        rows = self.review([{KEY: "金港", COST: 0}, {KEY: "南川", COST: "5"}])
        self.assertEqual(rows, [{**ROWS[0], COST: 0}, *ROWS[1:]])
        self.assertNotIn(COST, self.base[0])
        self.assertEqual(len(self.calls), 1)
        request = self.calls[0]["user_requirement"]
        self.assertEqual(request.headers, (KEY, COST))
        self.assertNotIn(SALES, request)
        self.assertNotIn(PROFIT, request)
        self.assertNotIn("河东", self.calls[0]["chunk_text"])
        self.assertEqual((self.diag["targeted_rows"], self.diag["requested_fields"]), (2, 4))
        self.assertEqual((self.diag["filled_cells"], self.diag["added_rows"]), (2, 0))

    def test_multiple_schemas_include_full_fields_only_for_the_missing_record(self):
        self.base[0][STAFF] = ""
        self.base[2][PROFIT] = ""
        del self.base[1]
        rows = self.review([{KEY: "河东", PROFIT: "-2"}, ROWS[1], {KEY: "金港", STAFF: "11"}])
        self.assertEqual(rows, ROWS)
        self.assertEqual(len(self.calls), 1)
        request = self.calls[0]["user_requirement"]
        self.assertIs(type(request), str)
        self.assertIn(json.dumps([[KEY, STAFF], HEADERS, [KEY, PROFIT]], ensure_ascii=False), request)
        self.assertEqual((self.diag["added_rows"], self.diag["filled_cells"]), (1, 2))

    def test_compact_reply_is_decoded_with_the_reduced_schema(self):
        from backend import llm_controller

        self.base[2][PROFIT] = ""
        payload = {"columns": [KEY, PROFIT], "rows": [["河东", "-2"]]}
        with patch.dict(os.environ, {"A23_COMPACT_ROWS": "1"}), patch.object(
                llm_controller, "_extract_one_chunk", return_value=json.dumps(payload)) as model:
            result = self.pdf.pdf_maybe_improve_pdf_completeness(
                "test.pdf", "test.pdf", "offline", "提取项目明细", HEADERS, {},
                dict(rows=self.base, mode="rows", columns=HEADERS), snapshot=self.snapshot())
        model.assert_called_once()
        self.assertEqual(model.call_args.args[1].headers, (KEY, PROFIT))
        self.assertEqual(result["rows"], ROWS)

    def test_a_partial_reply_fills_verified_cells_but_keeps_the_record_pending(self):
        self.base[1].update({COST: "", PROFIT: ""})
        rows = self.review([{KEY: "南川", PROFIT: "2"}])
        self.assertEqual(rows[1], {**ROWS[1], COST: ""})
        self.assertEqual(self.calls[0]["user_requirement"].headers, (KEY, COST, PROFIT))
        self.assertEqual((self.diag["filled_cells"], self.diag["pending_fragments"]), (1, 1))

    def test_no_unlabelled_borrowed_or_ambiguous_values(self):
        self.base[1][COST] = ""
        for text in ["成本未披露，维护费5万元", "成本预计约5万元", "预计成本5万元", "成本5亿元",
                     "成本5万元，成本调整为8万元", "成本-5万元", "成本5.0万元", "成本5万元至8万元",
                     "成本5万元/月", "成本5万元（预估）"]:
            with self.subTest(text=text):
                self.lines[1] = f"南川收入7万元，{text}，员工28人，净利2万元。"
                self.assertEqual(self.review([{KEY: "南川", COST: "5"}]), self.base)
                self.assertEqual(self.diag["pending_fragments"], 1)
                self.assertEqual(self.diag["rejected_rows"], 1)

    def test_missing_record_requires_full_payload_and_existing_values_are_read_only(self):
        self.base[0][STAFF] = ""
        del self.base[1]
        for bad in ({KEY: "南川", COST: "5"}, {STAFF: "11"}, {KEY: "金港", STAFF: "11", SALES: "33"},
                    {KEY: "金港", STAFF: "11", "附加字段": "未知"}, {KEY: "河东", STAFF: "11"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.review([bad]), self.base)
                self.assertEqual(self.diag["pending_fragments"], 2)

    def test_other_chunk_evidence_does_not_authorize_a_fill(self):
        self.base[0][COST] = self.base[1][COST] = ""
        with patch.dict(os.environ, {"PDF_COMPLETENESS_CHUNK_MAX_PAGES": "1"}):
            rows = self.review([{KEY: "南川", COST: "5"}], [{KEY: "金港", COST: "0"}])
        self.assertEqual(rows, self.base)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.diag["rejected_rows"], 2)

    def test_timeout_preserves_base_and_pending_count(self):
        self.base[0][COST] = ""
        self.assertEqual(self.review(TimeoutError("private content")), self.base)
        self.assertEqual(self.diag["pending_fragments"], 1)
        self.assertEqual(len(self.diag["chunk_errors"]), 1)
        self.assertNotIn("private content", str(self.diag))
