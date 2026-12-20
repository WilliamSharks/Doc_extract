"""Offline workbook metadata, formula cache and per-source selection checks."""
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import layout
from backend.parser import DocumentReadError, parse_xlsx_file


HIDDEN = " O'Brien 隐藏 "
VERY_HIDDEN = "内部"
VISIBLE = "Public"
INFO = [
    {"name": HIDDEN, "state": "hidden"},
    {"name": VERY_HIDDEN, "state": "veryHidden"},
    {"name": VISIBLE, "state": "visible"},
]
HIDDEN_NOTICE = {"code": "excel_hidden", "hidden": 1, "very_hidden": 1}
FORMULA_NOTICE = {"code": "excel_uncached", "sheet": VISIBLE, "count": 1, "cells": ["C2"]}


def workbook_bytes(*, template=False, oversized_hidden=False):
    with closing(Workbook()) as book, BytesIO() as output:
        for index, (item, value) in enumerate(zip(INFO, ("secret-a", "secret-b", "public-value"))):
            sheet = book.create_sheet() if index else book.active
            sheet.title = item["name"]
            sheet.sheet_state = item["state"]
            if template:
                sheet.append(["City", "Count" if index == 2 else "Internal"])
            else:
                sheet.append(["City", "Count", "Total"])
                sheet.append([value, 7, "=B2*2" if index == 2 else index])
                if index == 1:
                    sheet["C4"] = "sparse"
        if oversized_hidden:
            book[HIDDEN].merged_cells.add("D2:Z10000")
        book.active = 2
        book.save(output)
        return output.getvalue()


def rewrite_xml(data, member, before, after):
    with BytesIO() as out, ZipFile(BytesIO(data)) as old:
        with ZipFile(out, "w") as new:
            for name in old.namelist():
                content = old.read(name)
                if name == member:
                    if before not in content:
                        raise AssertionError("Unexpected test fixture")
                    content = content.replace(before, after, 1)
                new.writestr(name, content)
        return out.getvalue()


class ExcelLayoutTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root)}))

    def client(self):
        return self.enterContext(api_client(self.main.app))

    def test_all_readers_and_traces_share_the_selection_and_do_not_leak_hidden_cells(self):
        from backend.learning.service import extract_source_text

        path = self.root / "input.xlsx"
        path.write_bytes(workbook_bytes(oversized_hidden=True))
        for selected, expected, forbidden in [
            ("", "public-value", ("secret-a", "secret-b")),
            (VERY_HIDDEN, "secret-b", ("secret-a", "public-value")),
        ]:
            with self.subTest(selected=selected), layout.capture(selected) as notices:
                sample = extract_source_text(path)
                self.assertIn(expected, sample)
                for private in forbidden:
                    self.assertNotIn(private, sample)
                for read in (self.main.excel_extract_excel_rows, self.main.docx_extract_excel_rows,
                             self.main.excel__read_file_for_langchain, parse_xlsx_file):
                    output = str(read(str(path)))
                    self.assertIn(expected, output)
                    for private in forbidden:
                        self.assertNotIn(private, output)
                for trace in (self.main.excel__build_xlsx_trace_source, self.main.docx__build_xlsx_trace_source):
                    preview = trace(str(path), path.name)
                    self.assertIn(expected, preview["html"])
                    for private in forbidden:
                        self.assertNotIn(private, str(preview))
                    if selected:
                        self.assertEqual(preview["cell_index"]["sparse"], VERY_HIDDEN + "!C4")
                self.assertEqual(notices, [] if selected else [HIDDEN_NOTICE, FORMULA_NOTICE])
        with layout.capture(HIDDEN):
            with self.assertRaisesRegex(DocumentReadError, "too many merged cells"):
                self.main.excel_extract_excel_rows(str(path))

    def test_cached_zero_false_and_missing_shared_formula_values_are_distinguished(self):
        with closing(Workbook()) as book, BytesIO() as content:
            book.active.append(["City", "Zero", "Bool", "Amount"])
            for number in range(8):
                book.active.append([f"row-{number}", "=1-1", "=FALSE()", "=B2+C2"])
            book.save(content)
            data = content.getvalue()
        member = "xl/worksheets/sheet1.xml"
        data = rewrite_xml(data, member, b"<f>1-1</f><v></v>", b"<f>1-1</f><v>0</v>")
        data = rewrite_xml(data, member, b'r="C2"><f>FALSE()</f><v></v>',
                           b'r="C2" t="b"><f>FALSE()</f><v>0</v>')
        data = rewrite_xml(data, member, b"<f>B2+C2</f><v></v>", b'<f t="shared" si="1"/>')
        with layout.capture() as notices:
            result = self.main.excel_extract_excel_rows(BytesIO(data))
        self.assertEqual(result["rows"][0], {"City": "row-0", "Zero": "0", "Bool": "False", "Amount": ""})
        self.assertEqual(notices, [{"code": "excel_uncached", "sheet": "Sheet", "count": 22,
                                    "cells": ["D2", "B3", "C3", "D3", "B4"]}])
        self.assertNotIn("B2+C2", str(result) + str(notices))

    def test_formula_only_rows_or_no_visible_sheets_fail_with_actionable_messages(self):
        with closing(Workbook()) as book, BytesIO() as stream:
            book.active.append(["City", "Amount"])
            book.active.append(['="X"', "=1+1"])
            book.save(stream)
            with self.assertRaisesRegex(DocumentReadError, "no cached values.*Recalculate"):
                self.main.excel_extract_excel_rows(stream)
        hidden = rewrite_xml(workbook_bytes(), "xl/workbook.xml", b'state="visible"', b'state="hidden"')
        with self.assertRaisesRegex(DocumentReadError, "no visible worksheets"):
            self.main.excel_extract_excel_rows(BytesIO(hidden))
        with layout.capture("missing"), self.assertRaisesRegex(DocumentReadError, "source workbook"):
            self.main.excel_extract_excel_rows(BytesIO(hidden))
        with layout.capture(VERY_HIDDEN):
            self.assertEqual(self.main.excel_extract_excel_rows(BytesIO(hidden))["sheet_names"], [VERY_HIDDEN])

    def test_sheet_picker_is_private_metadata_only_and_rejects_bad_files(self):
        files = {"file": ("input.xlsx", workbook_bytes())}
        with api_client(self.main.app, authenticated=False) as public:
            self.assertEqual(public.post("/source/sheets", files=files).status_code, 401)
        client = self.client()
        with patch("openpyxl.reader.excel.ExcelReader.read_strings", side_effect=AssertionError), \
                patch("openpyxl.reader.excel.ExcelReader.read_worksheets", side_effect=AssertionError):
            self.assertEqual(client.post("/source/sheets", files=files).json(), {"sheet_info": INFO})
        for bad in [("empty.xlsx", b""), ("input.xlsx", b"broken"), ("invalid.txt", b"text")]:
            failure = client.post("/source/sheets", files={"file": bad})
            self.assertIn(failure.status_code, (400, 415))
            self.assertNotIn(str(self.root), failure.text)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_empty_visible_tabs_do_not_silently_fall_back_to_hidden_content(self):
        client = self.client()
        with closing(Workbook()) as book, BytesIO() as stream:
            sheet = book.create_sheet("Private")
            sheet.sheet_state = "veryHidden"
            sheet.append(["Name", "Value"])
            sheet.append(["secret", 42])
            book.save(stream)
            files = [("files", ("sample.xlsx", stream.getvalue()))]
            book.active.append(["City", "Amount"])
            book.active.append(['="X"', "=1+1"])
            with BytesIO() as output:
                book.save(output)
                files.append(("files", ("formulas.xlsx", output.getvalue())))
        response = client.post("/llm/parse/batch", files=files)
        response.raise_for_status()
        for job, hint in zip(response.json()["tasks"], ("Hidden worksheets were skipped", "no cached values")):
            result = client.get("/task/" + job["task_id"] + "/result").json()
            self.assertEqual(result["status"], "error")
            self.assertIn(hint, json.loads(result["details"])["error"])
            self.assertNotIn("secret", str(result))

    def test_single_source_and_template_choices_are_independent_and_previews_default_visible(self):
        client = self.client()
        data = client.post("/upload", files={"file": ("source.xlsx", workbook_bytes())}).json()
        task = data["task_id"]
        guide = {"template_file": ("template.xlsx", workbook_bytes(template=True))}
        options = client.post("/autofill/sheets", files=guide).json()
        self.assertEqual(options["sheet_name"], VISIBLE)
        self.assertEqual(options["sheet_info"], INFO)
        params = {"task_id": task, "user_requirement": "test", "source_sheet_name": HIDDEN.strip()}
        denied = client.post("/llm/parse", data=params, files=guide)
        self.assertEqual(denied.status_code, 400)
        self.assertNotIn(HIDDEN.strip(), denied.text)
        params["source_sheet_name"] = HIDDEN
        client.post("/llm/parse", data=params, files=guide).raise_for_status()
        result = client.get(f"/task/{task}/result").json()
        self.assertEqual(result["sheet_names"], [HIDDEN])
        self.assertEqual(result["template_headers"], ["City", "Count"])
        self.assertEqual(result["rows"][0]["City"], "secret-a")
        self.assertNotIn("public-value", str(result))
        self.assertNotIn("reading_notices", result)
        for choice in ("", VERY_HIDDEN):
            fields = {"task_id": task, "sheet_name": choice}
            preview = client.post("/autofill/preview", data=fields, files=guide).json()
            self.assertEqual(preview["sheet_name"], choice or VISIBLE)
            self.assertEqual(preview["sheet_info"], INFO)
            download = client.post("/autofill", data=fields, files=guide).json()["download_url"]
            with closing(load_workbook(BytesIO(client.get(download).content))) as workbook:
                self.assertEqual(workbook[choice or VISIBLE]["A2"].value, "secret-a")
                self.assertIsNone(workbook[HIDDEN]["A2"].value)
                self.assertEqual(workbook[VERY_HIDDEN].sheet_state, "veryHidden")

    def test_mixed_batch_retry_keeps_original_selection_and_notices_are_paged(self):
        from backend.embedded import excel_backend

        client = self.client()
        content = workbook_bytes()
        files = [("files", ("data.xlsx", content)), ("files", ("note.txt", b"sample")),
                 ("files", ("data.xlsx", content))]
        read = excel_backend.excel_extract_excel_rows

        def fail_only_selected(*args, **kwargs):
            if layout.source_sheet() == VERY_HIDDEN:
                raise DocumentReadError("Offline test")
            return read(*args, **kwargs)

        with patch.object(excel_backend, "excel_extract_excel_rows", side_effect=fail_only_selected), \
                patch.object(excel_backend, "excel_analyze_document", return_value='[{"City":"sample","N":1}]'):
            response = client.post("/llm/parse/batch", files=files,
                                   data={"source_sheets": json.dumps(["", "", VERY_HIDDEN])})
        response.raise_for_status()
        url = "/batches/" + response.json()["batch_id"]
        tasks = client.get(url).json()["tasks"]
        self.assertEqual([t["status"] for t in tasks], ["parsed", "parsed", "error"])
        self.assertEqual(tasks[-1]["source_sheet_name"], VERY_HIDDEN)
        self.assertTrue(tasks[-1]["retryable"])
        path = "/task/" + tasks[0]["task_id"] + "/result"
        self.assertEqual(client.get(path).json()["reading_notices"], [HIDDEN_NOTICE, FORMULA_NOTICE])
        self.assertEqual(client.get(path + "/page").json()["reading_notices"], [HIDDEN_NOTICE, FORMULA_NOTICE])
        self.assertNotIn("reading_notices", client.get("/task/" + tasks[1]["task_id"] + "/result").json())
        with api_client(self.main.app) as other:
            retry = other.post(url + "/retry", data={"task_ids": tasks[-1]["task_id"], "source_sheets": '["Public"]'})
            retry.raise_for_status()
            latest = other.get(url).json()["tasks"][-1]
            self.assertNotEqual(latest["task_id"], tasks[-1]["task_id"])
            self.assertEqual(latest["source_sheet_name"], VERY_HIDDEN)
            saved = other.get("/task/" + latest["task_id"] + "/result").json()
            self.assertEqual(saved["sheet_names"], [VERY_HIDDEN])
            self.assertEqual(saved["rows"][0]["City"], "secret-b")
            self.assertNotIn("reading_notices", saved)

    def test_batch_requires_one_exact_choice_per_file_and_no_selection_for_text(self):
        client = self.client()
        files = [("files", ("book.xlsx", workbook_bytes())), ("files", ("file.txt", b"note"))]
        for raw in ["[", "{}", '["Public"]', '[1,""]', '["","Public"]', '["private-name",""]',
                    json.dumps(["A" * 256, ""]), "[" * 1200 + "]" * 1200]:
            with self.subTest(length=len(raw)):
                denied = client.post("/llm/parse/batch", files=files, data={"source_sheets": raw})
                self.assertEqual(denied.status_code, 400)
                self.assertNotIn("private-name", denied.text)
                self.assertEqual(list(self.root.iterdir()), [])
        accepted = client.post("/llm/parse/batch", files=files[:1], data={"source_sheets": json.dumps([HIDDEN])})
        accepted.raise_for_status()
        job = accepted.json()["tasks"][0]["task_id"]
        self.assertEqual(client.get(f"/task/{job}/result").json()["sheet_names"], [HIDDEN])
