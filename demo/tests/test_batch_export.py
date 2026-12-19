"""Exercise batch exports through the same routes used by the browser."""
from io import BytesIO
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from docx import Document
from openpyxl import Workbook, load_workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.database import BatchResult, ParseTask, SessionLocal, update_task


class BatchExportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        main = load_test_app()
        history = self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": history}))
        self.client = self.enterContext(api_client(main.app))
        transport = self.enterContext(patch.object(httpx.HTTPTransport, "handle_request",
                                                   side_effect=AssertionError("Unexpected model request")))
        self.addCleanup(transport.assert_not_called)

    def parse_workbooks(self):
        files = []
        for name, metric, city, value in (("one.xlsx", "收入", "武汉", 12), ("two.xlsx", "增幅", "北京", 0)):
            workbook = Workbook()
            workbook.active.append(["城市", metric])
            workbook.active.append([city, value])
            content = BytesIO()
            workbook.save(content)
            workbook.close()
            files.append(("files", (name, content.getvalue())))
        response = self.client.post("/llm/parse/batch", files=files)
        response.raise_for_status()
        batch = response.json()
        task_ids = [task["task_id"] for task in batch["tasks"]]
        self.assertEqual(len(task_ids), 2)
        return batch["batch_id"], task_ids

    def export_rows(self, params):
        response = self.client.get("/export/excel/batch", params=params)
        response.raise_for_status()
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        try:
            return list(workbook.active.values)
        finally:
            workbook.close()

    def test_export_before_batch_save_combines_columns_in_task_order(self):
        batch_id, task_ids = self.parse_workbooks()
        params = {"batch_id": batch_id, "task_ids": ",".join(task_ids)}
        self.assertEqual(self.export_rows(params), [
            ("城市", "收入", "增幅"), ("武汉", "12", None), ("北京", None, "0"),
        ])

    def test_saved_batch_takes_priority_even_if_it_has_no_rows(self):
        batch_id, task_ids = self.parse_workbooks()
        payload = {"batch_id": batch_id, "task_ids": task_ids, "mode": "rows",
                   "columns": ["城市"], "rows": [{"城市": "上海"}]}
        self.client.post("/batch/save", json=payload).raise_for_status()
        params = {"batch_id": batch_id, "task_ids": ",".join(task_ids)}
        for query in (params, {"batch_id": batch_id}, {"task_ids": params["task_ids"]}):
            with self.subTest(query=query):
                self.assertEqual(self.export_rows(query), [("城市",), ("上海",)])
        self.client.post("/batch/save", json={**payload, "rows": []}).raise_for_status()
        self.assertEqual(self.client.get("/export/excel/batch", params=params).status_code, 404)

    def test_preview_only_task_blocks_incomplete_export(self):
        batch_id, task_ids = self.parse_workbooks()
        preview = {"mode": "rows", "preview_rows": [{"城市": "北京"}]}
        with SessionLocal() as db:
            update_task(db, task_ids[1], "parsed", json.dumps(preview))
        params = {"batch_id": batch_id, "task_ids": ",".join(task_ids)}
        response = self.client.get("/export/xlsx/batch", params=params)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["preview_row_count"], 1)

    def test_filtered_empty_task_does_not_block_other_rows(self):
        _, task_ids = self.parse_workbooks()
        empty = {"mode": "rows", "rows": [], "preview_rows": []}
        with SessionLocal() as db:
            update_task(db, task_ids[1], "parsed", json.dumps(empty))
        self.assertEqual(self.export_rows({"task_ids": ",".join(task_ids)}), [
            ("城市", "收入"), ("武汉", "12"),
        ])

    def test_unknown_batch_without_tasks_is_not_exported(self):
        response = self.client.get("/export/excel/batch", params={"batch_id": "unknown"})
        self.assertEqual(response.status_code, 404)

    def test_rejected_batch_identifies_file_and_rolls_back_other_uploads(self):
        files = [("files", ("valid.txt", b"hello")), ("files", ("broken.pdf", b"not a PDF"))]
        response = self.client.post("/llm/parse/batch", files=files)
        self.assertEqual(response.status_code, 415)
        self.assertEqual(response.json()["detail"], {
            "file_index": 2, "submitted": 0, "message": "The file contents do not match the PDF format."
        })
        self.assertEqual(os.listdir(os.environ["HISTORY_FILE_DIR"]), [])

    def create_task(self, status, result):
        task_id = uuid4().hex
        with SessionLocal() as db:
            db.add(ParseTask(task_id=task_id, status=status, file_name="中文报告.xlsx",
                             result_json=result if isinstance(result, str) else json.dumps(result)))
            db.commit()
        return task_id

    def test_partial_download_counts_only_usable_tasks_in_both_formats(self):
        fields = {"fields": {"City": {"value": "北京"}, "Value": {"value": 0}}}
        good = self.create_task("completed", fields)
        ids = [good, "missing-id", self.create_task("processing", fields),
               self.create_task("parsed", "sensitive, broken JSON"),
               self.create_task("error", {"error": "internal diagnostics"}),
               self.create_task("cancelled", fields), self.create_task("uploaded", None),
               self.create_task("parsed", {"mode": "rows", "rows": []}),
               self.create_task("parsed", {"mode": "rows", "rows": [{"City": "武汉", "Value": 5}]}),
               good]
        expected = ["missing", "not_ready", "invalid_result", "failed", "cancelled", "not_ready", "empty_result"]
        for ext in ("excel", "word"):
            with self.subTest(ext=ext):
                response = self.client.get(f"/export/{ext}/batch", params={"task_ids": ",".join(ids)},
                                           headers={"Origin": "http://localhost:8000"})
                response.raise_for_status()
                self.assertIn("X-A23-Export-Summary", response.headers["access-control-expose-headers"])
                summary = json.loads(response.headers["X-A23-Export-Summary"])
                self.assertEqual(summary, {
                    "requested": 9, "exported": 2, "skipped": 7,
                    "reasons": {"missing": 1, "not_ready": 2, "invalid_result": 1, "failed": 1,
                                "cancelled": 1, "empty_result": 1},
                    "items": [{"index": i, "reason": reason} for i, reason in enumerate(expected, 2)],
                })
                if ext == "excel":
                    wb = load_workbook(BytesIO(response.content), read_only=True)
                    try:
                        self.assertEqual(list(wb.active.values), [("City", "Value"), ("北京", 0), ("武汉", 5)])
                    finally:
                        wb.close()
                else:
                    first, second = Document(BytesIO(response.content)).tables
                    self.assertEqual(first.cell(1, 1).text, "北京")
                    self.assertEqual(first.cell(2, 1).text, "0")
                    self.assertEqual(second.cell(1, 0).text, "武汉")

    def test_all_skipped_returns_reasons_and_no_file(self):
        invalid = [[], {"mode": "rows", "rows": "wrong"}, {"mode": "rows", "rows": [None]},
                   {"mode": "rows", "preview_rows": "damaged"},
                   {"mode": "rows", "rows": [{"amount": "10\x00"}]},
                   {"fields": {"City": {"value": "北京", "quote": "\uffff"}}},
                   {"mode": "rows", "rows": [{"a": 0}], "columns": 12}, {"fields": "wrong"}]
        ids = [self.create_task("parsed", data) for data in invalid]
        for ext in ("xlsx", "docx"):
            with self.subTest(ext=ext):
                response = self.client.get(f"/export/{ext}/batch", params={"task_ids": ",".join(ids)})
                self.assertEqual(response.status_code, 404)
                summary = response.json()["detail"]["summary"]
                self.assertEqual(summary, json.loads(response.headers["X-A23-Export-Summary"]))
                self.assertEqual(summary["reasons"], {"invalid_result": len(invalid)})
                self.assertEqual(summary["exported"], 0)
                self.assertEqual(os.listdir(os.environ["HISTORY_FILE_DIR"]), [])

    def test_large_legacy_batch_bounds_details_but_keeps_total_counts(self):
        good = self.create_task("parsed", {"fields": {"Value": False}})
        ids = [good] + [f"absent-{i}" for i in range(120)]
        response = self.client.get("/export/excel/batch", params={"task_ids": ",".join(ids)})
        response.raise_for_status()
        header = response.headers["X-A23-Export-Summary"]
        self.assertLess(len(header), 4096)
        summary = json.loads(header)
        self.assertEqual(summary["reasons"], {"missing": 120})
        self.assertEqual(summary["requested"], 121)
        self.assertEqual(len(summary["items"]), 50)
        self.assertNotIn("absent-", header)

    def test_damaged_result_is_retryable_and_damaged_saved_batch_never_falls_back(self):
        task_id = self.create_task("parsed", "private corrupt content")
        result = self.client.get(f"/task/{task_id}/result")
        self.assertEqual(result.json()["status"], "error")
        self.assertIn("Retry extraction", result.json()["message"])
        self.assertNotIn("private", result.text)
        cancelled_id = self.create_task("cancelled", ["private"])
        self.assertEqual(self.client.get(f"/task/{cancelled_id}/result").json()["status"], "cancelled")
        batch_id, task_ids = self.parse_workbooks()
        for raw in ("private", '{"fields": "private"}', '{"mode": "rows", "rows": [null]}'):
            with self.subTest(raw=raw):
                with SessionLocal() as db:
                    db.merge(BatchResult(batch_id=batch_id, task_ids_json=json.dumps(task_ids), result_json=raw))
                    db.commit()
                params = {"batch_id": batch_id, "task_ids": ",".join(task_ids)}
                response = self.client.get("/export/excel/batch", params=params)
                self.assertEqual(response.status_code, 409)
                self.assertNotIn("private", response.text)

    def test_template_export_reports_skips_and_includes_row_and_field_tasks(self):
        field_id = self.create_task("parsed", {"mode": "fields", "fields": {"City": "Beijing", "Total": 0}})
        row_id = self.create_task("completed", {"mode": "rows", "rows": [{"City": "Wuhan", "Total": 15}]})
        ids = f"{field_id},missing,{row_id}"
        for merged in (False, True):
            with self.subTest(merged=merged):
                book = Workbook()
                book.active.append(["City", "Total"])
                if merged:
                    book.active.merge_cells("A2:A3")
                buffer = BytesIO()
                book.save(buffer)
                book.close()
                response = self.client.post("/autofill/batch", data={"task_ids": ids},
                                            files={"template_file": ("example.xlsx", buffer.getvalue())})
                if merged:
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("merged cells", response.json()["detail"])
                    continue
                response.raise_for_status()
                summary = response.json()["export_summary"]
                self.assertEqual(summary["exported"], 2)
                self.assertEqual(summary["items"], [{"index": 2, "reason": "missing"}])
                result = self.client.get(response.json()["download_url"])
                result.raise_for_status()
                workbook = load_workbook(BytesIO(result.content), read_only=True)
                try:
                    self.assertEqual(list(workbook.active.values), [("City", "Total"), ("Beijing", "0"), ("Wuhan", "15")])
                finally:
                    workbook.close()
