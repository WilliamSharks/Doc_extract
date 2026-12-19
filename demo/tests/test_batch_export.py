"""Exercise batch exports through the same routes used by the browser."""
from io import BytesIO
from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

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

    def fill_excel(self, ids, book):
        if isinstance(book, Workbook):
            buffer = BytesIO()
            book.save(buffer)
            book.close()
            book = buffer.getvalue()
        path = "/autofill" if len(ids) == 1 else "/autofill/batch"
        data = {"task_id" if len(ids) == 1 else "task_ids": ",".join(ids)}
        return self.client.post(path, data=data, files={"template_file": ("form.xlsx", book)})

    def read_filled(self, response):
        response.raise_for_status()
        result = self.client.get(response.json()["download_url"])
        result.raise_for_status()
        book = load_workbook(BytesIO(result.content))
        self.addCleanup(book.close)
        return book.active

    def test_template_summary_tracks_actual_rows_and_original_task_positions(self):
        rows = [{"城市": "A", "数量": 0}, {}, None, {"城市": "B", "数量": None}, {"Not a match": 12}]
        task = self.create_task("parsed", {"mode": "rows", "rows": rows})
        unrelated = self.create_task("parsed", {"fields": {"OldQty": 10}})
        field = self.create_task("completed", {"fields": {"City": {"value": "C"}, "QTY": False}})
        book = Workbook()
        book.active.append(["City", "Qty.", "Amount", "Notes"])
        book.active["C2"] = "=B2*3"
        response = self.fill_excel([unrelated, task, "old", field], book)
        sheet = self.read_filled(response)
        self.assertEqual([sheet[f"A{index}"].value for index in range(2, 5)], ["A", "B", "C"])
        self.assertEqual(sheet["C4"].value, "=B4*3")
        summary = response.json()["export_summary"]
        self.assertEqual(summary["exported"], 2)
        self.assertEqual(summary["reasons"], {"missing": 1, "template_mismatch": 1})
        self.assertEqual(summary["items"], [{"index": 1, "reason": "template_mismatch"}, {"index": 3, "reason": "missing"}])
        self.assertEqual(response.json()["fill_summary"], {
            "written_rows": 3, "skipped_rows": 4, "incomplete_rows": 3, "missing_fields": ["Notes"], "protected_cells": 0,
        })

    def test_field_tasks_become_distinct_rows_or_reject_conflicting_single_placeholder(self):
        tasks = [self.create_task("parsed", {"fields": {"城市": city, "值": 0}}) for city in ["A", "B"]]
        form = Workbook()
        form.active["A1"] = "City = { City }"
        response = self.fill_excel(tasks, form)
        self.assertEqual(response.status_code, 400)
        self.assertIn("different values", response.json()["detail"])
        self.assertEqual(os.listdir(os.environ["HISTORY_FILE_DIR"]), [])
        table = Workbook()
        table.active.append(["City", "Value"])
        sheet = self.read_filled(self.fill_excel(tasks, table))
        self.assertEqual(list(sheet.values), [("City", "Value"), ("A", "0"), ("B", "0")])

    def test_placeholder_styles_missing_fields_and_formula_literals(self):
        task = self.create_task("completed", {"fields": {"客户名称": "=B2", "数量": 0}})
        form = Workbook()
        ws = form.active
        ws.merge_cells("A1:B1")
        ws["A1"] = "{{ Customer Name }}"
        ws["A1"].style = "Headline 1"
        ws["A2"] = "Q=｛QTY｝ / {Missing}"
        ws["B2"] = '="{QTY}"'
        response = self.fill_excel([task], form)
        sheet = self.read_filled(response)
        self.assertEqual(sheet["A1"].value, "=B2")
        self.assertEqual(sheet["A1"].data_type, "s")
        self.assertEqual(sheet["A1"].style, "Headline 1")
        self.assertEqual(sheet["A2"].value, "Q=0 / {Missing}")
        self.assertEqual(sheet["B2"].value, '="{QTY}"')
        self.assertIn("A1:B1", sheet.merged_cells)
        self.assertEqual(response.json()["fill_summary"]["missing_fields"], ["Missing"])

    def test_source_to_template_keeps_detail_order_numeric_operands_and_shared_title(self):
        source = Workbook()
        source.active.append(["订单号", "客户名称", "数量", "单价"])
        source.active.append(["0007", "Lee", 0, 5])
        source.active.append(["0008", "Lee", 2, 1.5])
        source.active.append(["0007", "Lee", 3, 4])
        form = Workbook()
        sheet = form.active
        sheet["A1"] = "Customer: {Customer Name}"
        sheet.merge_cells("A1:D1")
        sheet.append(["Order No.", "Qty", "Unit Price", "Amount"])
        sheet["D3"] = "=B3*C3"
        sheet["A4"] = "合计"
        sheet["D4"] = "=SUM(D3:D3)"
        buffers = [BytesIO(), BytesIO()]
        for book, stream in zip((source, form), buffers):
            book.save(stream)
            book.close()
        result = self.client.post("/llm/parse/batch", files=[
            ("files", ("source.xlsx", buffers[0].getvalue())), ("template_file", ("orders.xlsx", buffers[1].getvalue()))])
        result.raise_for_status()
        task_id = result.json()["tasks"][0]["task_id"]
        task = self.client.get(f"/task/{task_id}/result").json()
        self.assertEqual(task["status"], "parsed")
        response = self.fill_excel([task_id], buffers[1].getvalue())
        filled = self.read_filled(response)
        self.assertEqual(filled["A1"].value, "Customer: Lee")
        self.assertEqual(list(filled.values)[2:], [
            ("0007", 0, 5, "=B3*C3"), ("0008", 2, 1.5, "=B4*C4"), ("0007", 3, 4, "=B5*C5"),
            ("合计", None, None, "=SUM(D3:D5)")])
        self.assertEqual(response.json()["fill_summary"]["incomplete_rows"], 0)

    def test_rejected_template_does_not_leave_downloads_or_temporary_files(self):
        task = self.create_task("parsed", {"mode": "rows", "rows": [{"City": "A"}]})
        damaged = BytesIO()
        with ZipFile(damaged, "w") as archive:
            archive.writestr("[Content_Types].xml", "private diagnostic")
            archive.writestr("xl/workbook.xml", "broken")
        for template in [damaged.getvalue(), Workbook()]:
            response = self.fill_excel([task], template)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("private", response.text)
        form = Workbook()
        form.active.append(["城市", "数量"])
        data = BytesIO()
        form.save(data)
        form.close()
        with patch.object(Workbook, "save", side_effect=OSError("private path")):
            response = self.fill_excel([task], data.getvalue())
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("private", response.text)
        self.assertEqual(os.listdir(os.environ["HISTORY_FILE_DIR"]), [])

    def test_streaming_export_preserves_literal_strings_and_cleans_up_on_failure(self):
        task = self.create_task("parsed", {"mode": "rows", "rows": [{"Item": "=A1", "Flag": False},
                                                                     {"Item": "#REF!", "Flag": 0}]})
        self.assertEqual(self.export_rows({"task_ids": task}), [("Item", "Flag"), ("=A1", False), ("#REF!", 0)])
        bad = self.create_task("parsed", {"fields": {"Item": "x" * 32768}})
        output = Path(os.environ["HISTORY_FILE_DIR"])
        before = set(output.iterdir())
        from openpyxl.worksheet._writer import ALL_TEMP_FILES
        prior = list(ALL_TEMP_FILES)
        result = self.client.get("/export/excel/batch", params={"task_ids": f"{task},{bad}"})
        self.assertEqual(result.status_code, 400)
        self.assertIn("32,767", result.json()["detail"])
        self.assertEqual(set(output.iterdir()), before)
        self.assertEqual(ALL_TEMP_FILES, prior)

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
