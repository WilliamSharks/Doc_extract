"""Exercise Excel worksheet selection through the preview and fill HTTP routes."""
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.workbook.defined_name import DefinedName

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.database import ParseTask, SessionLocal


class ExcelSheetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        main = load_test_app()
        self.history = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.history)}))
        self.client = self.enterContext(api_client(main.app))
        self.book = Workbook()
        self.addCleanup(self.book.close)
        self.cover = self.book.active
        self.cover.title = "封面"
        self.detail = self.book.create_sheet("O'Brien 明细")
        self.detail.append(["City", "Amount", "Calculated"])
        self.detail["C2"] = "=B2*'Rates'!$A$1"
        self.detail["A3"] = "合计"
        self.detail["C3"] = "=SUM(C2:C2)"
        self.rates = self.book.create_sheet("Rates")
        self.rates["A1"] = 2
        self.book.active = 1
        self.task = self.create_task("杭州", "42")

    def create_task(self, city, amount):
        task_id = uuid4().hex
        data = {"mode": "rows", "rows": [{"City": city, "Amount": amount}],
                "format_instructions": {"enabled": True, "rules": [{"target": "header", "style": {"bold": True}}]}}
        with SessionLocal() as db:
            db.add(ParseTask(task_id=task_id, status="parsed", file_name="source.xlsx", result_json=json.dumps(data)))
            db.commit()
        return task_id

    def post(self, route, **data):
        content = BytesIO()
        self.book.save(content)
        if not data.get("task_ids"):
            data["task_id"] = self.task
        return self.client.post("/autofill" + route, data=data, files={"template_file": ("template.xlsx", content.getvalue())})

    def download(self, response):
        response.raise_for_status()
        result = self.client.get(response.json()["download_url"])
        result.raise_for_status()
        book = load_workbook(BytesIO(result.content))
        self.addCleanup(book.close)
        return book

    def test_preview_can_switch_from_a_blank_first_sheet_and_excludes_formula_columns(self):
        preview = self.post("/preview").json()
        self.assertEqual(preview["sheets"], self.book.sheetnames)
        self.assertEqual(preview["sheet_name"], "封面")
        self.assertEqual(preview["targets"], [])
        self.assertEqual(self.post("").status_code, 400)
        preview = self.post("/preview", sheet_name=self.detail.title).json()
        self.assertEqual(preview["sheet_name"], self.detail.title)
        self.assertEqual([item["target"] for item in preview["targets"]], ["City", "Amount"])
        self.assertNotIn("杭州", str(preview))
        self.assertFalse(list(self.history.iterdir()))

    def test_formatting_and_placeholder_mapping_apply_only_to_selected_sheet(self):
        self.cover["A1"] = "{{City}}"
        form = self.book.create_sheet(" 表单 ")
        form["A1"] = "{{Location}}"
        response = self.post("", sheet_name=form.title, mapping=json.dumps({"Location": "City"}))
        book = self.download(response)
        self.assertEqual(response.json()["sheet_name"], form.title)
        self.assertEqual(book[form.title]["A1"].value, "杭州")
        self.assertTrue(book[form.title]["A1"].font.bold)
        self.assertEqual(book[self.cover.title]["A1"].value, "{{City}}")
        self.assertFalse(book[self.cover.title]["A1"].font.bold)
        self.assertIsNone(book[self.detail.title]["A2"].value)
        self.assertEqual(book[self.detail.title]["C2"].value, self.detail["C2"].value)
        default = self.download(self.post(""))
        self.assertEqual(default[self.cover.title]["A1"].value, "杭州")
        self.assertEqual(default[form.title]["A1"].value, "{{Location}}")

    def test_batch_expands_target_and_updates_only_dependent_references(self):
        prefix = "'O''Brien 明细'!"
        self.cover["A1"] = f"={prefix}$C$3"
        self.cover["A2"] = f"=SUM({prefix}$C$2:{prefix}$C$2)"
        self.cover["A3"] = f'=IF({prefix}B3>0,"{prefix}B3",Rates!A3)'
        self.cover["A4"] = f"=SUM({prefix}B:B)"
        self.cover["A5"] = "=OFFSET(A1,2,0)"
        self.cover["A6"] = "=OFFSET(Rates!A1,1,0)"
        self.cover.column_dimensions["A"].width = 36
        self.rates.sheet_state = "hidden"
        self.rates["C3"] = "=A1*3"
        ids = f"{self.task},{self.create_task('上海', '0')}"
        response = self.post("/batch", task_ids=ids, sheet_name=self.detail.title)
        book = self.download(response)
        self.assertEqual(response.json()["sheet_name"], self.detail.title)
        self.assertEqual(response.json()["fill_summary"]["written_rows"], 2)
        cover, detail, rates = book.worksheets
        self.assertEqual(list(detail.values)[1:], [
            ("杭州", 42, "=B2*'Rates'!$A$1"), ("上海", 0, "=B3*'Rates'!$A$1"), ("合计", None, "=SUM(C2:C3)"),
        ])
        self.assertEqual(cover["A1"].value, f"={prefix}$C$4")
        self.assertEqual(cover["A2"].value, f"=SUM({prefix}$C$2:{prefix}$C$3)")
        self.assertEqual(cover["A3"].value, f'=IF({prefix}B4>0,"{prefix}B3",Rates!A3)')
        self.assertEqual(cover["A4"].value, self.cover["A4"].value)
        self.assertEqual(cover["A5"].value, self.cover["A5"].value)
        self.assertEqual(cover["A6"].value, self.cover["A6"].value)
        self.assertEqual(cover.column_dimensions["A"].width, 36)
        self.assertEqual(rates.sheet_state, "hidden")
        self.assertEqual(rates["C3"].value, "=A1*3")

    def test_cross_sheet_sum_uses_numeric_values_without_local_formula_columns(self):
        destination = self.book.create_sheet("Data")
        destination.append(["City", "Amount"])
        self.cover["A1"] = '=IF(Rates!A1>0,"Data!B2","")'
        original = self.download(self.post("", sheet_name=destination.title))
        self.assertEqual(original["Data"]["B2"].value, "42")
        self.cover["A2"] = "=SUM(Data!B:B)"
        book = self.download(self.post("", sheet_name=destination.title))
        self.assertEqual(book["Data"]["B2"].value, 42)
        self.assertEqual(book[self.cover.title]["A2"].value, "=SUM(Data!B:B)")

    def test_invalid_sheet_or_stale_mapping_never_falls_back_to_first_sheet(self):
        self.cover["A1"] = "{{Location}}"
        for route in ("/preview", "", "/batch"):
            with self.subTest(route=route):
                kwargs = {"task_ids": self.task} if route == "/batch" else {}
                result = self.post(route, sheet_name="missing-private-name", **kwargs)
                self.assertEqual(result.status_code, 400)
                self.assertIn("worksheet", result.json()["detail"])
                self.assertNotIn("missing-private-name", result.text)
        stale = self.post("", sheet_name=self.detail.title, mapping=json.dumps({"Location": "City"}))
        self.assertEqual(stale.status_code, 400)
        self.assertFalse(list(self.history.iterdir()))

    def test_unsafe_three_dimensional_reference_rejected_before_export(self):
        self.cover["A1"] = "=SUM('封面:Rates'!C3)"
        ids = f"{self.task},{self.create_task('上海', '0')}"
        result = self.post("/batch", task_ids=ids, sheet_name=self.detail.title)
        self.assertEqual(result.status_code, 400)
        self.assertIn("formula", result.json()["detail"])
        self.assertFalse(list(self.history.iterdir()))

    def test_batch_shifts_absolute_defined_names_across_workbook_and_sheet_scopes(self):
        prefix = "'O''Brien 明细'!"
        self.book.defined_names.add(DefinedName("ReportTotal", attr_text=prefix + "$C$3", comment="Total"))
        self.book.defined_names.add(DefinedName("Rows", attr_text=f"{prefix}$B$2:{prefix}$C$2"))
        self.book.defined_names.add(DefinedName("Rate", attr_text="'Rates'!$A$1"))
        self.book.defined_names.add(DefinedName("Scale", attr_text="2"))
        self.detail.defined_names.add(DefinedName("Revenue", attr_text="$B$2:$B$2"))
        self.cover.defined_names.add(DefinedName("Notes", attr_text=f"{prefix}$A$4:$B$5"))
        self.rates.defined_names.add(DefinedName("Revenue", attr_text="$B$2:$B$2"))
        self.detail["C2"] = "=B2*Rate*Scale"
        self.detail["C3"] = "=SUM(revenue)"
        self.cover["A1"] = "=ReportTotal"
        self.cover["A2"] = f"=SUM({prefix}Revenue)+SUM(Rows)"
        self.cover["A3"] = "=COUNTA(Notes)"
        self.rates["A2"] = "=SUM(Revenue)"
        ids = ",".join([self.task, self.create_task("上海", "0"), self.create_task("北京", "8")])
        book = self.download(self.post("/batch", task_ids=ids, sheet_name=self.detail.title))
        cover, detail, rates = book.worksheets
        self.assertEqual(book.defined_names["ReportTotal"].attr_text, prefix + "$C$5")
        self.assertEqual(book.defined_names["ReportTotal"].comment, "Total")
        self.assertEqual(book.defined_names["Rows"].attr_text, f"{prefix}$B$2:{prefix}$C$4")
        self.assertEqual(book.defined_names["Rate"].attr_text, "'Rates'!$A$1")
        self.assertEqual(book.defined_names["Scale"].attr_text, "2")
        self.assertEqual(detail.defined_names["Revenue"].attr_text, "$B$2:$B$4")
        self.assertEqual(cover.defined_names["Notes"].attr_text, f"{prefix}$A$6:$B$7")
        self.assertEqual(rates.defined_names["Revenue"].attr_text, "$B$2:$B$2")
        self.assertEqual(detail["C4"].value, "=B4*Rate*Scale")
        self.assertEqual(detail["C5"].value, "=SUM(revenue)")
        self.assertEqual(list(cover.values), list(self.cover.values))
        self.assertEqual(rates["A2"].value, "=SUM(Revenue)")

    def test_cross_sheet_aggregate_resolves_local_names_before_workbook_names(self):
        data = self.book.create_sheet("Data")
        data.append(["City", "Amount"])
        data["A3"] = "Total"
        self.book.defined_names.add(DefinedName("Revenue", attr_text="Data!$B$2:$B$2"))
        self.cover.defined_names.add(DefinedName("revenue", attr_text="Rates!$B$2:$B$2"))
        self.cover["A1"] = "=SUM(Revenue)"
        untouched = self.download(self.post("", sheet_name="Data"))
        self.assertEqual(untouched["Data"]["B2"].value, "42")
        self.rates["A2"] = "=SUM(REVENUE)"
        ids = f"{self.task},{self.create_task('上海', '0')}"
        book = self.download(self.post("/batch", task_ids=ids, sheet_name="Data"))
        self.assertEqual([book["Data"][f"B{row}"].value for row in (2, 3)], [42, 0])
        self.assertEqual(book.defined_names["Revenue"].attr_text, "Data!$B$2:$B$3")
        self.assertEqual(book[self.cover.title].defined_names["revenue"].attr_text, "Rates!$B$2:$B$2")
        self.assertEqual(book["Rates"]["A2"].value, "=SUM(REVENUE)")

    def test_unlabelled_named_total_is_moved_instead_of_becoming_a_data_row(self):
        data = self.book.create_sheet("Data")
        data.append(["City", "Amount"])
        data.defined_names.add(DefinedName("Amounts", attr_text="Data!$B$2:$B$2"))
        data["B3"] = "=SUM(amounts)"
        ids = f"{self.task},{self.create_task('上海', '0')}"
        book = self.download(self.post("/batch", task_ids=ids, sheet_name="Data"))
        self.assertEqual(list(book["Data"].values)[1:], [("杭州", 42), ("上海", 0), (None, "=SUM(amounts)")])
        self.assertEqual(book["Data"].defined_names["Amounts"].attr_text, "Data!$B$2:$B$3")

    def test_sheet_qualified_total_is_never_used_as_a_detail_row(self):
        data = self.book.create_sheet("Data")
        data.append(["City", "Amount"])
        ids = f"{self.task},{self.create_task('上海', '12')}"
        for reference in ("Data!$B$2", "Data!$B$2:$B$2"):
            with self.subTest(reference=reference):
                data["B3"] = f"=SUM({reference})"
                book = self.download(self.post("/batch", task_ids=ids, sheet_name="Data"))
                self.assertEqual(list(book["Data"].values)[1:],
                                 [("杭州", 42), ("上海", 12), (None, "=SUM(Data!$B$2:$B$3)")])

    def test_named_single_cell_total_cannot_silently_drop_new_amounts(self):
        data = self.book.create_sheet("Data")
        data.append(["City", "Amount"])
        self.book.defined_names.add(DefinedName("AmountCell", attr_text="Data!$B$2"))
        data["B3"] = "=SUM(AmountCell)"
        ids = f"{self.task},{self.create_task('上海', '12')}"
        response = self.post("/batch", task_ids=ids, sheet_name="Data")
        self.assertEqual(response.status_code, 400)
        self.assertIn("named range", response.json()["detail"])
        self.assertFalse(list(self.history.iterdir()))

    def test_named_destination_cannot_exceed_excel_row_limit(self):
        self.book.defined_names.add(DefinedName("LastRow", attr_text="'O''Brien 明细'!$C$1048576"))
        ids = f"{self.task},{self.create_task('上海', '0')}"
        result = self.post("/batch", task_ids=ids, sheet_name=self.detail.title)
        self.assertEqual(result.status_code, 400)
        self.assertIn("1,048,576", result.json()["detail"])
        self.assertFalse(list(self.history.iterdir()))

    def test_print_area_follows_inserted_rows_and_moving_footer_on_selected_sheet(self):
        self.detail.print_area = ["A1:C2", "A3:C4"]
        self.detail.print_title_rows = "1:1"
        self.cover.print_area = "A1:B3"
        ids = f"{self.task},{self.create_task('上海', '0')}"
        book = self.download(self.post("/batch", task_ids=ids, sheet_name=self.detail.title))
        detail = book[self.detail.title]
        self.assertEqual(detail.print_area, "'O''Brien 明细'!$A$1:$C$3,'O''Brien 明细'!$A$4:$C$5")
        self.assertEqual(detail.print_title_rows, self.detail.print_title_rows)
        self.assertEqual(book[self.cover.title].print_area, self.cover.print_area)

    def test_unsafe_named_regions_reject_insertion_but_leave_single_row_usable(self):
        ids = f"{self.task},{self.create_task('上海', '0')}"
        prefix = "'O''Brien 明细'!"
        for expression in (
            f"OFFSET({prefix}$B$2,0,0,2)", f'INDIRECT("{prefix}C3")', f"{prefix}$B$2,{prefix}$C$3",
            f"{prefix}C3", f"{prefix}$C$3:$C$2", f"{prefix}$C$2:$B$2", "$C$3",
            "'封面:Rates'!$C$3", f"{prefix}$XFE$3",
        ):
            with self.subTest(expression=expression):
                self.book.defined_names.add(DefinedName("PrivateName", attr_text=expression))
                result = self.post("/batch", task_ids=ids, sheet_name=self.detail.title)
                self.assertEqual(result.status_code, 400)
                self.assertIn("named range", result.json()["detail"])
                self.assertNotIn("PrivateName", result.text)
                self.assertFalse(list(self.history.iterdir()))
        self.book.defined_names.add(DefinedName("PrivateName", attr_text=f"OFFSET({prefix}$B$2,0,0,2)"))
        book = self.download(self.post("", sheet_name=self.detail.title))
        self.assertEqual(book.defined_names["PrivateName"].attr_text, f"OFFSET({prefix}$B$2,0,0,2)")

    def test_validation_precedes_moving_cells_formulas_or_defined_names(self):
        from backend.excel_template import fill_rows

        total = "'O''Brien 明细'!$C$3"
        self.book.defined_names.add(DefinedName("ReportTotal", attr_text=total))
        self.cover["A1"] = "=" + total
        self.cover["B1"] = "=OFFSET(ReportTotal,-1,0)"
        with self.assertRaises(HTTPException) as raised:
            fill_rows(self.detail, [{"City": "A"}, {"City": "B"}], ["City"], 1, [1])
        self.assertIn("formula", raised.exception.detail)
        self.assertEqual(self.book.defined_names["ReportTotal"].attr_text, total)
        self.assertEqual(self.cover["A1"].value, "=" + total)
        self.assertEqual(self.detail["A3"].value, "合计")
        self.assertIsNone(self.detail["A2"].value)
