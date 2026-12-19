"""Select a worksheet before submitting sources, including mixed batches and retries."""
from io import BytesIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network


SHEET = " O'Brien 明细 "


def template(name=SHEET, *, placeholders=False):
    book = Workbook()
    book.active.title = "Cover"
    book.active.append(["CoverOnly", "IgnoreMe"])
    sheet = book.create_sheet(name)
    sheet.append(["{OrderField} {{ActualValue}}"] if placeholders else ["OrderField", "ActualValue"])
    sheet["A2"] = "private template data"
    out = BytesIO()
    book.save(out)
    book.close()
    return "guide.xlsx", out.getvalue()


def word_source():
    doc = Document()
    doc.add_paragraph("Order 31")
    stream = BytesIO()
    doc.save(stream)
    return "source.docx", stream.getvalue()


class ParseSheetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.directory)}))
        self.client = self.enterContext(api_client(self.app))
        from backend.embedded import docx_backend, excel_backend, pdf_backend

        self.word = docx_backend
        self.calls = {}
        for kind, module in [("excel", excel_backend), ("docx", docx_backend), ("pdf", pdf_backend)]:
            self.calls[kind] = self.enterContext(patch.object(
                module, kind + "_analyze_document", return_value='[{"OrderField":"A","ActualValue":31}]'))
            if kind != "docx":
                self.enterContext(patch.object(module, kind + "_classify_template_headers_by_ai",
                                               side_effect=lambda labels, _: (labels, {h: h for h in labels})))
        self.enterContext(patch.object(pdf_backend, "pdf_extract_pdf_rows", return_value={"rows": [], "columns": []}))
        self.enterContext(patch.object(pdf_backend, "pdf_attach_pdf_trace_to_result", side_effect=lambda data, *_: data))
        self.enterContext(patch.dict(os.environ, {"PDF_COMPLETENESS_RETRY": "0"}))

    def upload(self):
        response = self.client.post("/upload", files={"file": ("input.txt", b"Order 31")})
        response.raise_for_status()
        return response.json()["task_id"]

    def assert_selected(self, kind):
        prompt = self.calls[kind].call_args.kwargs["user_requirement"]
        self.assertIn("OrderField", prompt)
        self.assertIn("ActualValue", prompt)
        self.assertNotIn("CoverOnly", prompt)

    def test_list_sheet_titles_is_private_read_only_and_rejects_invalid_inputs(self):
        files = {"template_file": template()}
        with api_client(self.app, authenticated=False) as public:
            self.assertEqual(public.post("/autofill/sheets", files=files).status_code, 401)
        response = self.client.post("/autofill/sheets", files=files)
        self.assertEqual(response.json(), {"sheets": ["Cover", SHEET], "sheet_name": "Cover"})
        for invalid in [word_source(), ("bad.xlsx", b"broken"), ("empty.xlsx", b"")]:
            with self.subTest(name=invalid[0]):
                response = self.client.post("/autofill/sheets", files={"template_file": invalid})
                self.assertIn(response.status_code, (400, 415))
        self.assertFalse(list(self.directory.iterdir()))
        for model in self.calls.values():
            model.assert_not_called()

    def test_single_sheet_selection_and_legacy_first_sheet_default(self):
        for selected in [SHEET, ""]:
            task = self.upload()
            data = {"task_id": task, "user_requirement": "extract"}
            if selected:
                data["sheet_name"] = selected
            response = self.client.post("/llm/parse", files={"template_file": template()}, data=data)
            response.raise_for_status()
            result = self.client.get("/task/" + task + "/result").json()
            self.assertEqual(result["status"], "parsed", result)
            self.assertEqual(result["template_headers"], ["OrderField", "ActualValue"] if selected else ["CoverOnly", "IgnoreMe"])
            if selected:
                self.assert_selected("excel")
        self.assertFalse(list(self.directory.glob("template_*")))

    def test_rejected_sheet_enqueues_nothing_and_upload_remains_retryable(self):
        task = self.upload()
        for files in [{}, {"template_file": word_source()}, {"template_file": template()}]:
            response = self.client.post("/llm/parse", data={
                "task_id": task, "user_requirement": "test", "sheet_name": SHEET.strip()}, files=files)
            self.assertEqual(response.status_code, 400, response.text)
        before = list(self.directory.iterdir())
        self.assertEqual(len(before), 1)
        response = self.client.post("/llm/parse/batch", data={"sheet_name": "missing"}, files=[
            ("files", ("one.txt", b"test")), ("files", ("two.txt", b"test")), ("template_file", template())])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(list(self.directory.iterdir()), before)
        for model in self.calls.values():
            model.assert_not_called()
        self.client.post("/llm/parse", data={"task_id": task, "sheet_name": SHEET, "user_requirement": "test"},
                         files={"template_file": template()}).raise_for_status()
        self.assert_selected("excel")

    def test_mixed_workers_use_selected_placeholders_and_release_metadata(self):
        guide = template(placeholders=True)
        before = dict(self.word.docx__TEMPLATE_CACHE)
        response = self.client.post("/llm/parse/batch", data={"sheet_name": SHEET}, files=[
            ("files", ("order.txt", b"order")), ("files", word_source()), ("files", ("item.pdf", b"%PDF-1.5\n%%EOF")),
            ("template_file", guide)])
        response.raise_for_status()
        batch = self.client.get("/batches/" + response.json()["batch_id"]).json()
        self.assertEqual(batch["sheet_name"], SHEET)
        self.assertEqual([t["status"] for t in batch["tasks"]], ["parsed"] * 3)
        for kind in self.calls:
            self.assert_selected(kind)
        self.assertEqual(self.word.docx__TEMPLATE_CACHE, before)
        self.assertFalse(list(self.directory.glob("batch_template_*")))

    def test_one_file_batch_uses_selected_sheet(self):
        response = self.client.post("/llm/parse/batch", data={"sheet_name": SHEET}, files=[
            ("files", word_source()), ("template_file", template())])
        response.raise_for_status()
        self.assert_selected("docx")

    def test_retry_keeps_original_sheet_even_when_omitted_and_rejects_changed_template(self):
        self.calls["docx"].side_effect = TimeoutError("offline")
        response = self.client.post("/llm/parse/batch", data={"sheet_name": SHEET}, files=[
            ("files", ("order.txt", b"order")), ("files", word_source()), ("template_file", template())])
        response.raise_for_status()
        batch = response.json()
        url = "/batches/" + batch["batch_id"]
        first, failed = [t["task_id"] for t in batch["tasks"]]
        self.calls["docx"].side_effect = None
        for name, guide in [("Cover", template()), ("", template("Renamed"))]:
            response = self.client.post(url + "/retry", files={"template_file": guide},
                                        data={"task_ids": failed, "sheet_name": name})
            self.assertIn(response.status_code, (400, 409))
            self.assertEqual(self.client.get(url).json()["tasks"][1]["task_id"], failed)
            self.assertFalse(list(self.directory.glob("batch_template_*")))
        response = self.client.post(url + "/retry", files={"template_file": template()}, data={"task_ids": failed})
        response.raise_for_status()
        self.assertEqual(response.json()["sheet_name"], SHEET)
        self.assertEqual(response.json()["tasks"][0]["task_id"], first)
        self.assertNotEqual(response.json()["tasks"][1]["task_id"], failed)
        self.assertEqual(self.calls["docx"].call_count, 2)
        self.assert_selected("docx")
        self.assertEqual(self.client.get(url).json()["tasks"][1]["status"], "parsed")
