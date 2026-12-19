"""Exercise batch exports through the same routes used by the browser."""
from io import BytesIO
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx
from openpyxl import Workbook, load_workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.database import SessionLocal, update_task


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
