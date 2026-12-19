"""Offline checks of direct downloads, saved revisions and template output."""
import csv
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from docx import Document
from openpyxl import Workbook, load_workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.database import ParseTask, SessionLocal


def workbook(*rows):
    data = BytesIO()
    book = Workbook()
    try:
        for row in rows:
            book.active.append(row)
        book.save(data)
    finally:
        book.close()
    return data.getvalue()


def xlsx_rows(data):
    # Formula cells without a cached value would read back as None, not text.
    book = load_workbook(BytesIO(data), read_only=True, data_only=True)
    try:
        return list(book.active.values)
    finally:
        book.close()


def csv_rows(data):
    return list(csv.reader(StringIO(data.decode("utf-8-sig"), newline="")))


class RevisionExportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root)}))
        self.client = self.enterContext(api_client(load_test_app().app))

    def task(self, data, status="parsed"):
        task_id = uuid4().hex
        with SessionLocal() as db:
            db.add(ParseTask(task_id=task_id, file_name="private.txt", file_path=str(self.root / f"{task_id}_private.txt"),
                             status=status, result_json=json.dumps(data)))
            db.commit()
        return task_id

    def download(self, fmt, **params):
        response = self.client.get("/export/" + fmt, params=params)
        response.raise_for_status()
        if fmt in ("csv", "json"):
            mime = "text/csv" if fmt == "csv" else "application/json"
            self.assertTrue(response.headers["content-type"].startswith(mime))
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(response.headers["content-disposition"], f'attachment; filename="Extraction_Results.{fmt}"')
            if fmt == "csv":
                self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))
        return response

    def test_sparse_rows_fields_and_skips_share_the_excel_column_contract(self):
        rows = self.task({"mode": "rows", "columns": ["名称", "Tax", "Amount"],
                          "rows": [{"名称": '北京,\n"南"', "Amount": -2.5, "Tax": None, "Hidden": "private"}],
                          "preview_rows": [{"名称": "private"}], "revision": {"version": 3},
                          "source_file": "private/path", "trace": {"quote": "private"}})
        fields = self.task({"mode": "fields", "fields": {
            "Hidden": {"value": False, "quote": "private", "source_file": "private/path"},
            "Amount": {"value": 0}, "备注": {"value": ["ok", 1]}}})
        failed = self.task({"error": "private"}, "error")
        params = {"task_ids": ",".join([rows, "absent", fields, rows, failed])}
        data = self.download("json", **params)
        csv_data = self.download("csv", **params)
        labels = ["名称", "Tax", "Amount", "Hidden", "备注"]
        self.assertEqual(data.json(), {"columns": labels, "rows": [
            dict(zip(labels, ['北京,\n"南"', None, -2.5, None, None])),
            dict(zip(labels, [None, None, 0, False, ["ok", 1]])),
        ]})
        self.assertIs(data.json()["rows"][1]["Hidden"], False)
        self.assertEqual(csv_rows(csv_data.content), [
            labels, ['北京,\n"南"', "", "-2.5", "", ""], ["", "", "0", "False", '["ok",1]']])
        self.assertFalse(list(self.root.iterdir()))
        excel = self.download("excel/batch", **params)
        self.assertEqual(list(xlsx_rows(excel.content)[0]), labels)
        for response in (data, csv_data):
            header = response.headers["X-A23-Export-Summary"]
            self.assertEqual(header, excel.headers["X-A23-Export-Summary"])
            self.assertEqual(json.loads(header)["items"], [
                {"index": 2, "reason": "missing"}, {"index": 4, "reason": "failed"}])
            for secret in ("private", "revision", rows, fields, failed):
                self.assertNotIn(secret, response.text + header)

    def assert_office_and_text_downloads(self, ids, cities, batch_id):
        params = {"task_ids": ",".join(ids)} if batch_id else {"task_id": ids[0]}
        labels = ["City", "Contact"]
        rows = [[city, "Lin"] for city in cities]
        self.assertEqual(csv_rows(self.download("csv", **params).content), [labels, *rows])
        self.assertEqual(self.download("json", **params).json(), {
            "columns": labels, "rows": [dict(zip(labels, row)) for row in rows]})
        suffix = "/batch" if batch_id else ""
        excel = self.download("excel" + suffix, **params)
        expected = [tuple(labels), *map(tuple, rows)]
        self.assertEqual(xlsx_rows(excel.content), expected)
        if batch_id:
            for query in ({"batch_id": batch_id}, {"batch_id": batch_id, **params}):
                self.assertEqual(xlsx_rows(self.download("excel/batch", **query).content), expected)
        word = Document(BytesIO(self.download("word" + suffix, **params).content))
        self.assertEqual([[c.text for c in table.rows[1].cells] for table in word.tables], rows)

        template = Document()
        table = template.add_table(rows=2, cols=2)
        for cell, title in zip(table.rows[0].cells, labels):
            cell.text = title
        data = BytesIO()
        template.save(data)
        for filename, content in (("form.docx", data.getvalue()), ("form.xlsx", workbook(labels))):
            filled = self.client.post("/autofill" + suffix, data=params, files={"template_file": (filename, content)})
            self.assertEqual(filled.status_code, 200, filled.text)
            download = self.client.get(filled.json()["download_url"])
            download.raise_for_status()
            if filename.endswith(".xlsx"):
                self.assertEqual(xlsx_rows(download.content), expected)
            else:
                result = Document(BytesIO(download.content)).tables[0]
                self.assertEqual([tuple(c.text for c in row.cells) for row in result.rows], expected)

    def test_revision_and_restore_replace_stale_aggregate_in_all_downloads_and_templates(self):
        original = ["North", "South"]
        edited = ["南京", "广州"]
        files = [("files", (city + ".xlsx", workbook(["City", "Contact"], [city, "Lin"]))) for city in original]
        batch = self.client.post("/llm/parse/batch", files=files)
        batch.raise_for_status()
        batch_id = batch.json()["batch_id"]
        ids = [job["task_id"] for job in batch.json()["tasks"]]
        self.assertEqual(len(ids), 2)
        self.client.post("/batch/save", json={
            "batch_id": batch_id, "task_ids": ids, "mode": "rows",
            "columns": ["City"], "rows": [{"City": "stale"}],
        }).raise_for_status()
        self.assertEqual(xlsx_rows(self.download("excel/batch", batch_id=batch_id).content), [("City",), ("stale",)])

        changes = [{"task_id": task, "version": 0, "confirmed": [0],
                    "changes": [{"row": 0, "field": "City", "value": city}]}
                   for task, city in zip(ids, edited)]
        saved = self.client.post("/results/revisions", json={"items": changes})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual([item["revision"]["version"] for item in saved.json()["items"]], [1, 1])
        self.assert_office_and_text_downloads(ids[:1], edited[:1], None)
        self.assert_office_and_text_downloads(ids, edited, batch_id)
        restore = self.client.post("/results/restore", json={"items": [
            {"task_id": task, "version": 1} for task in ids]})
        self.assertEqual(restore.status_code, 200, restore.text)
        self.assertEqual([item["revision"]["version"] for item in restore.json()["items"]], [2, 2])
        self.assert_office_and_text_downloads(ids[:1], original[:1], None)
        self.assert_office_and_text_downloads(ids, original, batch_id)

    def test_spreadsheet_formula_guard_applies_to_csv_labels_and_cells_only(self):
        label = "=A1"
        unsafe = ["=1+1", " +1", "-1", "@SUM(A1)", "\t1", "\r=1", "\n+2", "\ufeff -2", "　＝1", "＋2", "－3", "＠X"]
        safe = ['a,"x",=5', "line\n=2", "'=3", "中" * 66000, "last"]
        rows = [{label: text} for text in unsafe + safe]
        task = self.task({"mode": "rows", "columns": [label], "rows": rows})
        result = self.download("csv", task_id=task)
        self.assertEqual(csv_rows(result.content), [["'" + text] for text in [label, *unsafe]] + [[text] for text in safe])
        self.assertEqual(self.download("json", task_id=task).json(), {"columns": [label], "rows": rows})

    def test_revised_wrapped_values_are_exported_without_evidence_or_history(self):
        wrapped = {"Name": {"value": "old", "source_file": "private/path", "quote": "private text"}}
        for data in ({"mode": "rows", "rows": [wrapped]}, {"mode": "fields", "fields": wrapped}):
            with self.subTest(mode=data["mode"]):
                task = self.task(data)
                self.client.post("/results/revisions", json={"items": [{
                    "task_id": task, "version": 0,
                    "changes": [{"row": 0, "field": "Name", "value": "=new"}],
                }]}).raise_for_status()
                self.assertEqual(self.download("json", task_id=task).json(),
                                 {"columns": ["Name"], "rows": [{"Name": "=new"}]})
                self.assertEqual(csv_rows(self.download("csv", task_id=task).content), [["Name"], ["'=new"]])
                self.assertEqual(xlsx_rows(self.download("excel", task_id=task).content), [("Name",), ("=new",)])
                self.assertEqual(xlsx_rows(self.download("excel/batch", task_ids=task).content), [("Name",), ("=new",)])
                table = Document(BytesIO(self.download("word", task_id=task).content)).tables[0]
                self.assertEqual(table.rows[1].cells[0 if "rows" in data else 1].text, "=new")
                original = self.client.get("/task/" + task + "/result?original=true").json()
                self.assertEqual(original["rows"][0] if "rows" in data else original["fields"], wrapped)

    def test_invalid_downloads_are_rejected_before_sending_partial_data(self):
        good = self.task({"fields": {"Name": "valid"}})
        preview = self.task({"mode": "rows", "preview_rows": [{"Name": "preview"}]})
        damaged = self.task({"mode": "rows", "rows": [{"Amount": float("nan")}]})
        for fmt in ("csv", "json"):
            path = "/export/" + fmt
            for params in ({}, {"task_id": good, "task_ids": good}, {"task_id": good + ",another"}):
                self.assertEqual(self.client.get(path, params=params).status_code, 400)
            self.assertEqual(self.client.get(path, params={"task_ids": good + "," + preview}).status_code, 409)
            response = self.client.get(path, params={"task_ids": damaged + ",absent"})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["detail"]["summary"]["reasons"], {"invalid_result": 1, "missing": 1})
            partial = self.download(fmt, task_ids=damaged + "," + good)
            self.assertEqual(json.loads(partial.headers["X-A23-Export-Summary"])["skipped"], 1)
            self.assertIn("valid", partial.text)
        self.assertFalse(list(self.root.iterdir()))
