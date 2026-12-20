"""Exercise file output boundaries using local documents and the isolated test DB."""
import csv
import errno
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from docx import Document
from docx.document import Document as WordDocument
from openpyxl import Workbook, load_workbook
from sqlalchemy.exc import OperationalError

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.database import ParseTask, SessionLocal, save_batch_result
from backend.data_writer import save_json_to_excel
from backend import file_storage, result_exports, storage_errors, word_template


class OutputSafetyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root)}))
        self.client = self.enterContext(api_client(load_test_app().app))

    def task(self, row, columns=None):
        key = uuid4().hex
        result = {"mode": "rows", "columns": columns or list(row), "rows": [row]}
        with SessionLocal() as db:
            db.add(ParseTask(task_id=key, file_name="source.txt", file_path=str(self.root / "source.txt"),
                             status="parsed", result_json=json.dumps(result)))
            db.commit()
        return key

    def sheet(self, content):
        book = load_workbook(BytesIO(content), data_only=False)
        self.addCleanup(book.close)
        return book.active

    def get_file(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        result = self.client.get(response.json()["download_url"])
        result.raise_for_status()
        return result.content

    def test_csv_prefixes_preserve_json_and_xlsx_literal_values(self):
        marks = ["\u2066=1+1", "\u00ad+1", "﹦1", "\ufeff＠user", "  −2", "\ttext", " =2"]
        row = dict(zip(["=Head", "B", "C", "D", "E", "F", "G"], marks))
        row.update({"literal": "=2+2", "error": "#REF!", "number": -5, "plain": "a,b"})
        key = self.task({**row, "other": "excluded"}, list(row))
        params = {"task_id": key}
        data = self.client.get("/export/json", params=params)
        self.assertEqual(data.json()["rows"], [row])
        text = self.client.get("/export/csv", params=params)
        text.raise_for_status()
        header, values = csv.reader(StringIO(text.content.decode("utf-8-sig")))
        self.assertEqual(header[0], "'=Head")
        self.assertEqual(values, ["'" + mark for mark in marks] + ["'=2+2", "#REF!", "-5", "a,b"])
        for suffix, query in (("", params), ("/batch", {"task_ids": key})):
            with self.subTest(suffix=suffix):
                excel = self.client.get("/export/excel" + suffix, params=query)
                excel.raise_for_status()
                self.assertIn("no-store", excel.headers["cache-control"])
                ws = self.sheet(excel.content)
                self.assertEqual(list(ws.values), [tuple(row), tuple(row.values())])
                for cell in (ws["A1"], ws["H2"], ws["I2"]):
                    self.assertEqual(cell.data_type, "s")

    def test_legacy_json_conversion_writes_literal_data_and_rejects_unsafe_names(self):
        obj = {"=1+1": "=2+2", "error": "#REF!", "number": 0, "flag": False}
        payload = json.dumps(obj)
        path, message = save_json_to_excel(payload, "safe.xlsx")
        self.assertEqual(message, "Success")
        ws = self.sheet(Path(path).read_bytes())
        self.assertEqual(list(ws.values), [tuple(obj), tuple(obj.values())])
        self.assertEqual([ws[key].data_type for key in ("A1", "A2", "B2", "C2", "D2")],
                         ["s", "s", "s", "n", "b"])
        for name in ("../outside.xlsx", "bad.html", "bad.docx"):
            path, message = save_json_to_excel(payload, name)
            self.assertIsNone(path)
            self.assertNotIn(str(self.root), message)
        self.assertEqual([file.name for file in self.root.iterdir()], ["safe.xlsx"])

    def test_embedded_excel_downloads_retain_source_column_and_never_infer_formulas(self):
        main = load_test_app()
        key = self.task({"=Field": "=1+1", "Code": "#REF!"})
        batch_id = uuid4().hex
        with SessionLocal() as db:
            task = db.get(ParseTask, key)
            task.file_name = "=sample.txt"
            save_batch_result(db, batch_id, json.dumps([key]), task.result_json)
        for app, query in ((main.pdf_app, {"batch_id": batch_id}), (main.docx_app, {"task_ids": key})):
            with api_client(app) as client:
                for path, params in (("/export/excel", {"task_id": key}), ("/export/excel/batch", query)):
                    with self.subTest(app=app.title, path=path):
                        response = client.get(path, params=params)
                        response.raise_for_status()
                        self.assertIn("no-store", response.headers["cache-control"])
                        ws = self.sheet(response.content)
                        expected = [("=Field", "Code"), ("=1+1", "#REF!")]
                        if app is main.docx_app and path.endswith("/batch"):
                            expected = [("Source file", *expected[0]), ("=sample.txt", *expected[1])]
                        self.assertEqual(list(ws.values), expected)
                        self.assertTrue(all(cell.data_type == "s" for row in ws for cell in row))

    def test_embedded_template_writers_protect_formulas_and_legacy_keys(self):
        main = load_test_app()
        key = self.task({"Name": "=1+1"})
        workbook = Workbook()
        self.addCleanup(workbook.close)
        workbook.active.append(["Name", "Total"])
        workbook.active["B2"] = "=2+2"
        data = BytesIO()
        workbook.save(data)
        files = {"template_file": ("表#100%.xlsx", data.getvalue())}
        for app in (main.pdf_app, main.docx_app):
            with api_client(app) as client:
                for path, params in (("/autofill", {"task_id": key}), ("/autofill/batch", {"task_ids": key})):
                    with self.subTest(app=app.title, path=path):
                        filled = client.post(path, data=params, files=files)
                        self.assertEqual(filled.status_code, 200, filled.text)
                        if app is main.pdf_app or path.endswith("/batch"):
                            self.assertEqual(set(filled.json()), {"message", "download_url"})
                        download = client.get(filled.json()["download_url"])
                        download.raise_for_status()
                        ws = self.sheet(download.content)
                        self.assertEqual((ws["A2"].value, ws["A2"].data_type), ("=1+1", "s"))
                        self.assertEqual((ws["B2"].value, ws["B2"].data_type), ("=2+2", "f"))

    def test_default_sheet_edit_keeps_coordinates_formulas_and_typed_values(self):
        path = self.root / "台账#100%.xlsx"
        book = Workbook()
        try:
            ws = book.active
            ws.append(["Name", "Computed", "Count"])
            ws["A3"], ws["B3"], ws["C3"] = "Before", "=C3+2", 0
            ws.merge_cells("A4:B4")
            ws["A4"] = "Note"
            book.save(path)
        finally:
            book.close()
        source = self.client.get("/table/edit/source", params={"filename": path.name})
        self.assertEqual(self.get_file(source), path.read_bytes())
        self.assertIn("%23100%25", source.json()["download_url"])
        body = source.json()["html"].replace("Before", "=1+1").replace("=C3+2", "=3")
        saved = self.client.post("/table/edit/save", json={"source_filename": path.name, "html": body})
        ws = self.sheet(self.get_file(saved))
        self.assertIsNone(ws["A2"].value)
        self.assertEqual((ws["A3"].value, ws["A3"].data_type), ("=1+1", "s"))
        self.assertEqual((ws["B3"].value, ws["B3"].data_type), ("=C3+2", "f"))
        self.assertEqual((ws["C3"].value, ws["C3"].data_type), (0, "n"))
        self.assertIn("A4:B4", ws.merged_cells)
        short = "<table><tr><td>Only</td></tr></table>"
        rejected = self.client.post("/table/edit/save", json={"source_filename": path.name, "html": short})
        self.assertEqual(rejected.status_code, 409)

    def test_new_table_literals_and_oversized_cells(self):
        markup = '<table><tr><td style="font-weight:700">=1+1</td><td>#REF!</td></tr></table>'
        saved = self.client.post("/table/edit/save", json={"html": markup})
        ws = self.sheet(self.get_file(saved))
        self.assertEqual([(cell.value, cell.data_type) for cell in ws[1]], [("=1+1", "s"), ("#REF!", "s")])
        self.assertTrue(ws["A1"].font.bold)
        response = self.client.post("/table/edit/save", json={"html": markup.replace("=1+1", "x" * 32768)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_ai_table_ranges_are_bounded_before_rendering_and_browser_replay(self):
        from backend.unified import application

        # Fail immediately if a regression tries to enumerate the model's
        # supplied extent, without relying on a timing threshold.
        def bounded_range(*args):
            span = range(*args)
            self.assertLessEqual(abs(span.stop - span.start), 100)
            return span

        huge = 10**40
        styles = [
            {"target": "range", "startRow": str(huge), "endRow": 1, "startCol": 1, "endCol": -huge,
             "style": {"color": "#112233", "unknown": "ignored"}},
            {"target": "range", "row_start": 0, "row_end": huge, "col_start": huge, "col_end": huge,
             "style": {"color": "#dead00"}},
            {"target": "range", "row_start": [], "row_end": 1, "col_start": 0, "col_end": 1,
             "style": {"color": "#dead01"}},
        ]
        rows = [["Name", "Code", "Other"], ["A", "1", "X"], ["B", "2", "Y"]]
        model = json.dumps({"rows": rows, "styles": styles})
        payload = {"html": "<table><tr><td>Name</td></tr></table>", "command": "Add two rows",
                   "llm_config": {"provider_type": "local", "provider": "ollama", "llm_model": "offline"}}
        with patch.object(application, "_call_openai_compatible_chat", return_value=model), \
                patch.object(application, "range", bounded_range, create=True):
            data = self.client.post("/table/edit/ai-adjust", json=payload).raise_for_status().json()
            # Direct grid callers must also be safe without the HTTP sanitizer.
            raw = application._sanitize_ai_style_updates(styles)
            grid = application._build_style_grid(rows, raw)
        self.assertEqual(data["style_updates"], [{
            "target": "range", "row_start": 2, "row_end": 1, "col_start": 1, "col_end": 0,
            "style": {"color": "#112233"},
        }])
        self.assertEqual(data["table_html"].count("#112233"), 4)
        self.assertNotIn("#dead", data["html"])
        self.assertEqual([(r, c) for r, line in enumerate(grid) for c, cell in enumerate(line) if cell],
                         [(1, 0), (1, 1), (2, 0), (2, 1)])

    def test_table_style_targets_preserve_order_and_skip_bad_indices(self):
        from backend.unified import application

        rows = [["Name", "Code"], ["10", "North"], ["50%"]]
        selection = {"cells": [{"row": "1", "col": "1"}, {"row": -1, "col": 0}, {"row": {}, "col": 0}]}
        selected = application._selection_style_updates_from_payload(selection, {"color": "green"})
        self.assertEqual(selected, [{"target": "cell", "row": 1, "col": 1, "style": {"color": "green"}}])
        updates = [
            {"target": "header", "style": {"color": "gray"}},
            {"target": "body", "style": {"backgroundColor": "pink"}},
            {"target": "data", "style": {"textAlign": "right"}},
            {"target": "numeric", "style": {"fontWeight": "700"}},
            {"target": "numbers", "style": {"color": "blue"}},
            {"target": "column", "col": "1", "style": {"color": "orange"}},
            {"target": "row", "row": "1", "style": {"color": "red"}},
            {"target": "col", "col": float("inf"), "style": {"color": "invalid"}},
            {"target": "row", "row": "invalid", "style": {"color": "invalid"}},
            *selected,
        ]
        with patch.object(application, "_is_number_like_text", wraps=application._is_number_like_text) as numeric:
            grid = application._build_style_grid(rows, updates)
        self.assertEqual(numeric.call_count, 3)  # one scan for both consecutive numeric updates
        self.assertEqual([[cell.get("color") for cell in row] for row in grid],
                         [["gray", "orange"], ["red", "green"], ["blue", "orange"]])
        self.assertEqual(grid[2][0], {"backgroundColor": "transparent", "textAlign": "right",
                                     "fontWeight": "700", "color": "blue"})
        self.assertNotIn("fontWeight", grid[2][1])

    def test_template_downloads_encode_filename_and_keep_formulas_only_in_template(self):
        key = self.task({"Name": "=1+1"})
        workbook = Workbook()
        workbook.active.append(["Name", "Total"])
        workbook.active["B2"] = "=2+2"
        document = Document()
        document.add_paragraph("{Name}")
        self.addCleanup(workbook.close)
        for suffix, template in (("xlsx", workbook), ("docx", document)):
            with self.subTest(suffix=suffix):
                data = BytesIO()
                template.save(data)
                files = {"template_file": ("报表#100%." + suffix, data.getvalue())}
                filled = self.client.post("/autofill", data={"task_id": key}, files=files)
                content = self.get_file(filled)
                self.assertIn("%23100%25", filled.json()["download_url"])
                if suffix == "xlsx":
                    ws = self.sheet(content)
                    self.assertEqual((ws["A2"].value, ws["A2"].data_type), ("=1+1", "s"))
                    self.assertEqual((ws["B2"].value, ws["B2"].data_type), ("=2+2", "f"))
                else:
                    self.assertEqual(Document(BytesIO(content)).paragraphs[0].text, "=1+1")

    def test_document_html_retains_passive_formatting_only_on_open_and_save(self):
        markup = ('<h2 style="color:#112233;background:url(ignored)">Report &amp; totals</h2>'
                  '<script type="application/json">omitted</script><img src="ignored">'
                  '<p title="ignored"><strong>正文</strong></p>')
        path = self.root / "旧稿.html"
        path.write_text("<html><body>" + markup + "</body></html>", encoding="utf-8")
        source = self.client.get("/document/edit/source", params={"filename": path.name})
        source.raise_for_status()
        saved = self.client.post("/document/edit/save", json={"html": markup})
        for text in (source.json()["html"], self.get_file(saved).decode("utf-8-sig")):
            self.assertIn("color:#112233", text)
            self.assertIn("Report &amp; totals", text)
            self.assertIn("<strong>正文</strong>", text)
            for token in ("omitted", "ignored", "<script", "<img"):
                self.assertNotIn(token, text)

    def test_malformed_or_sparse_history_never_expands_or_holds_open_files(self):
        for ext in ("xlsx", "docx"):
            path = self.root / ("bad." + ext)
            path.write_bytes(b"incomplete")
            response = self.client.get("/document/edit/source", params={"filename": path.name})
            self.assertEqual(response.status_code, 415)
            self.assertNotIn(str(self.root), response.text)
            path.unlink()
        path = self.root / "sparse.xlsx"
        book = Workbook()
        try:
            book.active["XFD66"] = 1
            book.save(path)
        finally:
            book.close()
        response = self.client.get("/table/edit/source", params={"filename": path.name})
        self.assertEqual(response.status_code, 413)
        path.unlink()

    def test_disk_full_mid_archive_cleans_excel_xml_and_never_publishes_partial_files(self):
        from openpyxl.worksheet._writer import ALL_TEMP_FILES

        key = self.task({"Name": "新记录", "Amount": 100})
        factory = result_exports.NamedTemporaryFile
        writes = []

        def short_disk(*args, **kwargs):
            handle = factory(*args, **kwargs)
            write = handle.write

            def limited(data):
                if handle.tell() >= 256:
                    writes.append(handle.tell())
                    raise OSError(errno.ENOSPC, "private details", str(self.root))
                return write(data)

            handle.write = limited
            return handle

        for route in ("excel", "excel/batch", "word", "word/batch"):
            with self.subTest(route=route):
                url = "/export/" + route
                params = {"task_ids" if route.endswith("/batch") else "task_id": key}
                self.client.get(url, params=params).raise_for_status()
                before = {p.name: p.read_bytes() for p in self.root.iterdir()}
                prior = list(ALL_TEMP_FILES)
                with patch.object(result_exports, "NamedTemporaryFile", short_disk):
                    response = self.client.get(url, params=params)
                self.assertEqual(response.status_code, 507, response.text)
                self.assertEqual(response.json(), {"detail": storage_errors.FULL})
                self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)
                self.assertEqual(ALL_TEMP_FILES, prior)
        self.assertEqual(len(writes), 4)

    def test_failed_batch_worksheet_footer_is_closed_and_discarded_without_retry(self):
        from openpyxl.worksheet._writer import ALL_TEMP_FILES, WorksheetWriter

        key = self.task({"Name": "sample"})
        prior = list(ALL_TEMP_FILES)
        with patch.object(WorksheetWriter, "write_tail", side_effect=OSError(errno.ENOSPC, "private")) as tail:
            result = self.client.get("/export/excel/batch", params={"task_ids": key})
        tail.assert_called_once()
        self.assertEqual(result.status_code, 507, result.text)
        self.assertEqual(result.json(), {"detail": storage_errors.FULL})
        self.assertEqual(ALL_TEMP_FILES, prior)
        self.assertFalse(list(self.root.iterdir()))

    def test_sync_read_only_and_busy_failures_preserve_previous_outputs(self):
        from fastapi import HTTPException

        target = self.root / "合同.docx"
        doc = Document()
        doc.add_paragraph("original")
        word_template.save_template(doc, target)
        original = target.read_bytes()
        doc.add_paragraph("new")
        for method, code, status, message in (
            ("fsync", errno.ENOSPC, 507, storage_errors.FULL),
            ("replace", errno.EROFS, 503, storage_errors.READ_ONLY),
            ("replace", errno.EBUSY, 423, storage_errors.BUSY),
        ):
            with self.subTest(method=method, code=code):
                error = OSError(code, "private path", str(target))
                with patch.object(os, method, side_effect=error), self.assertRaises(HTTPException) as raised:
                    word_template.save_template(doc, target)
                self.assertEqual((raised.exception.status_code, raised.exception.detail), (status, message))
                self.assertEqual(list(self.root.iterdir()), [target])
                self.assertEqual(target.read_bytes(), original)
        word_template.save_template(doc, target)
        self.assertEqual(Document(target).paragraphs[-1].text, "new")

    def test_api_failed_upload_and_revision_commit_keep_original_results_and_hide_error_details(self):
        from backend.llm_gateway import public_task_result, task_error_message

        key = self.task({"Name": "original"})
        payload = {"items": [{"task_id": key, "version": 0, "changes": [
            {"row": 0, "field": "Name", "value": "edited"}]}]}
        for code, status, message in ((errno.ENOSPC, 507, storage_errors.FULL),
                                      (errno.EACCES, 503, storage_errors.READ_ONLY),
                                      (errno.EBUSY, 423, storage_errors.BUSY)):
            error = OSError(code, "private details", str(self.root))
            with patch.object(file_storage, "copy_upload", side_effect=error):
                result = self.client.post("/upload", files={"file": ("数据.txt", b"data")})
            self.assertEqual(result.status_code, status, result.text)
            self.assertEqual(result.json(), {"detail": message})
            self.assertFalse(list(self.root.iterdir()))
            public = task_error_message(error, "")
            self.assertEqual(json.loads(public_task_result(json.dumps({"error": public}), error=True))["error"], message)
        for failure, status, message in (
            ("database or disk is full", 507, storage_errors.FULL),
            ("attempt to write a readonly database", 503, storage_errors.READ_ONLY),
            ("database is locked", 423, storage_errors.BUSY),
        ):
            error = OperationalError("sensitive SQL", {}, sqlite3.OperationalError(failure))
            with patch.object(SessionLocal.class_, "commit", side_effect=error):
                result = self.client.post("/results/revisions", json=payload)
            self.assertEqual(result.status_code, status, result.text)
            self.assertEqual(result.json(), {"detail": message})
            with SessionLocal() as db:
                saved = db.get(ParseTask, key)
                self.assertEqual(saved.status, "parsed")
                self.assertEqual(json.loads(saved.result_json)["rows"], [{"Name": "original"}])
        self.client.post("/results/revisions", json=payload).raise_for_status()
        self.assertEqual(self.client.get("/export/json", params={"task_id": key}).json()["rows"], [{"Name": "edited"}])

    def test_failed_export_does_not_truncate_or_leave_a_partial_file(self):
        key = self.task({"Name": "Example"})

        def fail_save(_document, stream):
            stream.write(b"unfinished")
            raise OSError("private details")

        for route, kind in (("excel", Workbook), ("word", WordDocument)):
            with self.subTest(route=route):
                url = "/export/" + route
                self.client.get(url, params={"task_id": key}).raise_for_status()
                before = {item.name: item.read_bytes() for item in self.root.iterdir()}
                self.assertTrue(before)
                with patch.object(kind, "save", fail_save):
                    response = self.client.get(url, params={"task_id": key})
                self.assertEqual(response.status_code, 500)
                self.assertNotIn("private details", response.text)
                self.assertEqual({item.name: item.read_bytes() for item in self.root.iterdir()}, before)
