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

    def parse_workbooks(self, template=None):
        files = []
        for name, metric, city, value in (("one.xlsx", "收入", "武汉", 12), ("two.xlsx", "增幅", "北京", 0)):
            workbook = Workbook()
            workbook.active.append(["城市", metric])
            workbook.active.append([city, value])
            content = BytesIO()
            workbook.save(content)
            workbook.close()
            files.append(("files", (name, content.getvalue())))
        if template:
            files.append(("template_file", template))
        response = self.client.post("/llm/parse/batch", files=files)
        response.raise_for_status()
        batch = response.json()
        task_ids = [task["task_id"] for task in batch["tasks"]]
        self.assertEqual(len(task_ids), 2)
        return batch["batch_id"], task_ids

    def test_new_client_restores_real_workbook_batch_and_fills_word_without_reparsing(self):
        form = Document()
        form.add_paragraph("Office: {City}")
        buffer = BytesIO()
        form.save(buffer)
        template = ("letters.docx", buffer.getvalue())
        batch_id, ids = self.parse_workbooks(template)
        with api_client(load_test_app().app) as other:
            batch = other.get("/batches/" + batch_id).json()
            self.assertEqual(batch["template_name"], template[0])
            self.assertEqual([job["task_id"] for job in batch["tasks"]], ids)
            self.assertTrue(all(job["status"] in ("parsed", "completed") for job in batch["tasks"]))
            form_data = {"task_ids": ",".join(ids), "batch": "true"}
            files = {"template_file": template}
            preview = other.post("/autofill/preview", data=form_data, files=files)
            preview.raise_for_status()
            self.assertEqual(preview.json()["targets"][0]["source"], "城市")
            response = other.post("/autofill/batch", data=form_data, files=files)
            response.raise_for_status()
            self.assertEqual(response.json()["export_summary"]["exported"], 2)
            document = Document(BytesIO(other.get(response.json()["download_url"]).content))
            self.assertEqual([p.text for p in document.paragraphs if p.text], ["Office: 武汉", "Office: 北京"])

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

    def fill_excel(self, ids, book, *, mapping=None, preview=False):
        if isinstance(book, Workbook):
            buffer = BytesIO()
            book.save(buffer)
            book.close()
            book = buffer.getvalue()
        path = "/autofill/preview" if preview else "/autofill" if len(ids) == 1 else "/autofill/batch"
        data = {"task_id" if len(ids) == 1 else "task_ids": ",".join(ids)}
        if mapping is not None:
            data["mapping"] = mapping if isinstance(mapping, str) else json.dumps(mapping)
        return self.client.post(path, data=data, files={"template_file": ("form.xlsx", book)})

    def test_template_preview_explains_matches_and_does_not_write_or_leak_values(self):
        fields = {"城市": "private city", "Amount": 12, "Order No.": "private order",
                  "Customer name": "Alice", "Client name": "Bob", "Extra": 42}
        task = self.create_task("parsed", {"fields": fields})
        form = Workbook()
        form.active.append(["City", "Amount", "ORDER_NO", "客户", "项目", "Computed"])
        form.active["F2"] = "=B2*2"
        file = BytesIO()
        form.save(file)
        form.close()
        response = self.fill_excel([task], file.getvalue(), preview=True)
        response.raise_for_status()
        info = response.json()
        self.assertEqual(info["sources"], list(fields))
        self.assertEqual(info["format"], "xlsx")
        self.assertEqual([(t["target"], t["source"], t["status"]) for t in info["targets"]], [
            ("City", "城市", "synonym"), ("Amount", "Amount", "exact"), ("ORDER_NO", "Order No.", "normalized"),
            ("客户", "", "ambiguous"), ("项目", "", "unmatched")])
        self.assertEqual(info["targets"][3]["candidates"], ["Customer name", "Client name"])
        self.assertNotIn("Alice", response.text)
        self.assertNotIn("private", response.text)
        self.assertEqual(os.listdir(os.environ["HISTORY_FILE_DIR"]), [])
        result = self.fill_excel([task], file.getvalue(), mapping={"客户": "Client name", "项目": "Extra", "Amount": ""})
        sheet = self.read_filled(result)
        self.assertEqual(list(sheet.values)[1], ("private city", None, "private order", "Bob", "42", "=B2*2"))
        self.assertEqual(result.json()["fill_summary"]["missing_fields"], [])
        self.assertEqual(self.fill_excel([task], file.getvalue(), preview=True).json(), info)

    def test_custom_placeholder_mapping_handles_false_zero_and_explicit_skip(self):
        task = self.create_task("parsed", {"fields": {"X": 0, "Y": {"value": False}, "City": "old"}})
        template = Workbook()
        template.active["B1"] = "{City} · {{自定义}} · ｛开票｝"
        template.active.merge_cells("B1:D1")
        file = BytesIO()
        template.save(file)
        template.close()
        info = self.fill_excel([task], file.getvalue(), preview=True).json()
        self.assertEqual([t["target"] for t in info["targets"]], ["City", "自定义", "开票"])
        sheet = self.read_filled(self.fill_excel([task], file.getvalue(), mapping={"City": "", "自定义": "X", "开票": "Y"}))
        self.assertEqual(sheet["B1"].value, "{City} · 0 · False")
        self.assertIn("B1:D1", sheet.merged_cells)

    def test_invalid_or_stale_mapping_cannot_write_an_export(self):
        task = self.create_task("parsed", {"fields": {"City": "Wuhan", "Name": "private"}})
        for bad in ["{", "[]", '{"City": "Name", "City": "City"}', {"Absent": "Name"},
                    {"City": "Not in source"}, {"City": False}, {"City": "Name", "Total": "Name"}]:
            with self.subTest(mapping=bad):
                template = Workbook()
                template.active.append(["City", "Total"])
                response = self.fill_excel([task], template, mapping=bad)
                self.assertEqual(response.status_code, 400)
                self.assertIn("Invalid field mapping", response.json()["detail"])
                self.assertNotIn("private", response.text)
        self.assertEqual(os.listdir(os.environ["HISTORY_FILE_DIR"]), [])

    def test_preview_distinguishes_per_row_sources_from_ambiguous_choices(self):
        ids = [self.create_task("parsed", {"fields": fields}) for fields in [
            {"City": "A", "Customer name": "One"}, {"城市": "B", "Client name": "Two"},
            {"城市": "C", "Customer name": "Three", "Client name": "Four"}]]
        form = Workbook()
        form.active.append(["City", "客户"])
        file = BytesIO()
        form.save(file)
        form.close()
        info = self.fill_excel(ids, file.getvalue(), preview=True).json()
        self.assertEqual(info["targets"], [
            {"target": "City", "source": "", "status": "mixed", "candidates": ["City", "城市"]},
            {"target": "客户", "source": "", "status": "ambiguous", "candidates": ["Customer name", "Client name"]}])
        sheet = self.read_filled(self.fill_excel(ids, file.getvalue()))
        self.assertEqual(list(sheet.values)[1:], [("A", "One"), ("B", "Two"), ("C", None)])

    def test_batch_override_matches_only_chosen_source_in_original_order(self):
        first = self.create_task("parsed", {"fields": {"Name": "not selected", "Owner": "A"}})
        second = self.create_task("parsed", {"fields": {"Name": "not selected"}})
        third = self.create_task("parsed", {"mode": "rows", "rows": [{"Owner": "B"}, {"Owner": "C"}]})
        ids = [first, "missing", second, third]
        template = Workbook()
        template.active.append(["Name", "Notes"])
        file = BytesIO()
        template.save(file)
        template.close()
        preview = self.fill_excel(ids, file.getvalue(), preview=True).json()
        self.assertEqual(preview["sources"], ["Name", "Owner"])
        self.assertEqual(preview["skipped_tasks"], 1)
        result = self.fill_excel(ids, file.getvalue(), mapping={"Name": "Owner"})
        sheet = self.read_filled(result)
        self.assertEqual([cell.value for cell in sheet["A"]], ["Name", "A", "B", "C"])
        self.assertEqual(result.json()["export_summary"]["items"],
                         [{"index": 2, "reason": "missing"}, {"index": 3, "reason": "template_mismatch"}])

    def test_model_rows_retain_original_labels_and_single_values_for_correction(self):
        from backend.embedded.excel_backend import excel_coerce_parsed_template_result_to_rows
        from backend.embedded.pdf_backend import pdf_coerce_parsed_template_result_to_rows

        rows = [{"城市": "Wuhan", "Raw": {"value": 0, "quote": "private quote"}},
                None, {"Raw": False}, {"Raw": None}]
        ids = []
        for convert, data in [(excel_coerce_parsed_template_result_to_rows, rows),
                              (pdf_coerce_parsed_template_result_to_rows, {"records": rows})]:
            record = convert(data, ["City", "Total"], "test")
            self.assertEqual(record["columns"], ["城市", "Raw"])
            self.assertEqual(record["rows"], [{"城市": "Wuhan", "Raw": "0"}, {"Raw": "False"}])
            self.assertEqual(record["template_skipped_rows"], 2)
            ids.append(self.create_task("parsed", record))
        template = Workbook()
        template.active.append(["City", "Total"])
        response = self.fill_excel(ids, template, mapping={"Total": "Raw"})
        sheet = self.read_filled(response)
        self.assertEqual(list(sheet.values)[1:], [("Wuhan", "0"), (None, "False")] * 2)
        self.assertEqual(response.json()["fill_summary"]["skipped_rows"], 4)

    def test_pdf_supplement_keeps_correctable_columns_and_compares_aliases(self):
        from backend.embedded import pdf_backend

        pages = [{"page": 3, "text": "城市 武汉 收入 1234 城市 上海 收入 5678"}]
        base = [{"城市": "武汉", "收入": "1234", "原始列": "retain"}, {"原始列": "A"}, {"原始列": "B"}]
        extra = [{"城市": "武汉", "收入": "1234"}, {"城市": "上海", "收入": "5678"}]
        with patch.dict(os.environ, {"PDF_COMPLETENESS_ALWAYS": "1"}), \
             patch.object(pdf_backend, "pdf__extract_pdf_pages_for_completeness", return_value=pages), \
             patch.object(pdf_backend, "pdf__extract_aligned_pdf_table_rows", return_value=([], {})), \
             patch.object(pdf_backend, "pdf__analyze_pdf_text_chunk_with_openai_sdk", return_value=json.dumps(extra)):
            result = pdf_backend.pdf_maybe_improve_pdf_completeness(
                "source.pdf", "source.pdf", "offline", "", ["City", "Revenue"], {}, {"mode": "rows", "rows": base})
        self.assertEqual(result["rows"], [*base, {"City": "上海", "Revenue": "5678"}])
        self.assertIn("原始列", result["columns"])

    def test_extraction_with_template_preserves_unmatched_columns_for_mapping(self):
        source, form = Workbook(), Workbook()
        source.active.append(["城市", "原始值", "另一个值"])
        source.active.append(["北京", 20, 30])
        form.active.append(["City", "Value"])
        files = []
        for key, book in [("files", source), ("template_file", form)]:
            buffer = BytesIO()
            book.save(buffer)
            book.close()
            files.append((key, (key + ".xlsx", buffer.getvalue())))
        batch = self.client.post("/llm/parse/batch", files=files)
        batch.raise_for_status()
        task = batch.json()["tasks"][0]["task_id"]
        template = files[1][1][1]
        preview = self.fill_excel([task], template, preview=True)
        preview.raise_for_status()
        self.assertEqual(preview.json()["sources"], ["城市", "原始值", "另一个值"])
        sheet = self.read_filled(self.fill_excel([task], template, mapping={"Value": "另一个值"}))
        self.assertEqual(list(sheet.values)[1], ("北京", "30"))

    def read_filled(self, response):
        response.raise_for_status()
        result = self.client.get(response.json()["download_url"])
        result.raise_for_status()
        book = load_workbook(BytesIO(result.content))
        self.addCleanup(book.close)
        return book.active

    def test_editor_loads_and_saves_the_selected_sheet_without_flattening_formulas(self):
        book = Workbook()
        book.active.title = "Summary"
        book.active["A1"] = "='Order items'!B3"
        items = book.create_sheet("Order items")
        items.append(["Name", "Qty", "From summary"])
        items.append([None, None, None])
        items.append(["Apple", 2, "=Summary!A1"])
        items.merge_cells("A4:B4")
        items["A4"] = "Footer"
        book.save(Path(os.environ["HISTORY_FILE_DIR"]) / "multi.xlsx")
        book.close()
        params = {"filename": "multi.xlsx", "sheet_name": "Order items"}
        response = self.client.get("/table/edit/source", params=params)
        response.raise_for_status()
        data = response.json()
        self.assertEqual(data["sheet_name"], "Order items")
        self.assertIn("=Summary!A1", data["html"])
        self.assertIn("Apple", data["html"])
        payload = {"source_filename": "multi.xlsx", "sheet_name": "Order items",
                   "html": data["html"].replace("Apple", "Orange")}
        updated = self.read_filled(self.client.post("/table/edit/save", json=payload)).parent
        self.assertEqual(updated["Summary"]["A1"].value, "='Order items'!B3")
        self.assertEqual(updated["Order items"]["A3"].value, "Orange")
        self.assertEqual(updated["Order items"]["B3"].value, 2)
        self.assertEqual(updated["Order items"]["C3"].value, "=Summary!A1")
        self.assertIn("A4:B4", updated["Order items"].merged_cells)
        payload["html"] = "<table><tr><td>oops</td></tr></table>"
        self.assertEqual(self.client.post("/table/edit/save", json=payload).status_code, 409)
        params["sheet_name"] = "missing"
        self.assertEqual(self.client.get("/table/edit/source", params=params).status_code, 400)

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
        ids = [good, "missing-id", self.create_task("queued", fields), self.create_task("processing", fields),
               self.create_task("parsed", "sensitive, broken JSON"),
               self.create_task("error", {"error": "internal diagnostics"}),
               self.create_task("cancelled", fields), self.create_task("uploaded", None),
               self.create_task("parsed", {"mode": "rows", "rows": []}),
               self.create_task("parsed", {"mode": "rows", "rows": [{"City": "武汉", "Value": 5}]}),
               good]
        expected = ["missing", "not_ready", "not_ready", "invalid_result", "failed", "cancelled", "not_ready", "empty_result"]
        for ext in ("excel", "word"):
            with self.subTest(ext=ext):
                response = self.client.get(f"/export/{ext}/batch", params={"task_ids": ",".join(ids)},
                                           headers={"Origin": "http://localhost:8000"})
                response.raise_for_status()
                self.assertIn("X-A23-Export-Summary", response.headers["access-control-expose-headers"])
                summary = json.loads(response.headers["X-A23-Export-Summary"])
                self.assertEqual(summary, {
                    "requested": 10, "exported": 2, "skipped": 8,
                    "reasons": {"missing": 1, "not_ready": 3, "invalid_result": 1, "failed": 1,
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
