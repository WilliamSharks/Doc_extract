from copy import copy
from io import BytesIO
from pathlib import Path
import unittest

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network


class ExcelTemplateTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.book = Workbook()
        self.addCleanup(self.book.close)
        self.ws = self.book.active

    def read_headers(self):
        path = Path(TEST_ROOT) / "template_test.xlsx"
        self.book.save(path)
        self.addCleanup(path.unlink, missing_ok=True)
        return self.app.excel_extract_template_headers_from_workbook(str(path))

    def fill(self, rows):
        info = self.read_headers()
        return self.app.excel_fill_rows_into_template_by_ai_mapping(
            self.ws, rows, info["headers"], info["row_index"], "offline",
            column_indices=info["column_indices"],
        )

    def reopen(self):
        buffer = BytesIO()
        self.book.save(buffer)
        book = load_workbook(buffer)
        self.addCleanup(book.close)
        return book.active

    def test_grouped_headers_keep_physical_columns_and_real_suffixes(self):
        self.ws.append(["Report"])
        self.ws.merge_cells("A1:H1")
        self.ws.append([" City ", None, "Last month", None, "This month"])
        self.ws.append([None, None, "Revenue", "Cost", "Revenue", "Cost", "Cost", "Cost (2)"])
        for span in ("A2:A3", "C2:D2", "E2:H2"):
            self.ws.merge_cells(span)
        info = self.read_headers()
        self.assertEqual(info["row_index"], 3)
        self.assertEqual(info["column_indices"], [1, 3, 4, 5, 6, 7, 8])
        self.assertEqual(info["headers"], ["City", "Last month / Revenue", "Last month / Cost",
                                          "This month / Revenue", "This month / Cost",
                                          "This month / Cost (3)", "This month / Cost (2)"])
        fields = {"城市": "北京", "上月 / 收入": 0, "This month / Cost (3)": 12}
        result = self.app.excel_fill_fields_by_header_row(self.ws, fields, "offline")
        ws = self.reopen()
        self.assertEqual(result["header_hits"], 3)
        self.assertEqual((ws["A4"].value, ws["B4"].value, ws["C4"].value, ws["G4"].value),
                         ("北京", None, 0, 12))

    def test_filled_rows_preserve_styles_and_extend_formulas_above_totals(self):
        ws = self.ws
        ws.append(["City", "Quantity", "Unit price", "Amount", "Missing"])
        ws["D2"] = "=B2*C2+$G$1"
        ws["C2"].number_format = '#,##0.00'
        ws["B2"].fill = PatternFill("solid", fgColor="0000FF")
        ws.row_dimensions[2].height = 26
        ws.column_dimensions["C"].width = 19
        ws["A3"] = "合计"
        ws.merge_cells("A3:C3")
        ws["D3"] = "=SUM($D$2:$D$2)"
        ws["D3"].font = Font(bold=True)
        ws.row_dimensions[3].height = 30
        ws["A4"] = "Note: keep this text."
        ws.merge_cells("A4:E4")
        result = self.fill([{"City": "A", "Quantity": 0, "Unit price": 3, "Amount": 99},
                            {"City": " "}, {"City": "B", "Quantity": 2, "Unit price": 4},
                            {"City": "C", "Quantity": 5, "Unit price": 6}])
        self.assertEqual(result["written_indices"], [0, 2, 3])
        self.assertEqual(result["skipped_rows"], 1)
        self.assertEqual(result["written_rows"], 3)
        self.assertEqual(result["incomplete_rows"], 3)
        self.assertEqual(result["missing_fields"], ["Missing"])
        self.assertGreaterEqual(result["protected_cells"], 1)
        ws = self.reopen()
        self.assertEqual([ws[f"D{row}"].value for row in range(2, 6)],
                         ["=B2*C2+$G$1", "=B3*C3+$G$1", "=B4*C4+$G$1", "=SUM($D$2:$D$4)"])
        self.assertEqual([ws[f"A{row}"].value for row in range(2, 7)], ["A", "B", "C", "合计", "Note: keep this text."])
        self.assertEqual({str(span) for span in ws.merged_cells.ranges}, {"A5:C5", "A6:E6"})
        self.assertEqual(ws["B3"].fill, copy(ws["B2"].fill))
        self.assertEqual(ws["C4"].number_format, '#,##0.00')
        self.assertEqual(ws.row_dimensions[4].height, 26)
        self.assertEqual(ws.row_dimensions[5].height, 30)
        self.assertEqual(ws.column_dimensions["C"].width, 19)
        self.assertTrue(ws["D5"].font.bold)

    def test_skips_unmatched_rows_and_preserves_literal_text_false_and_existing_cells(self):
        self.ws.append(["Item", None, "Flag", "Fixed", "Amount"])
        self.ws["D2"] = "constant"
        self.ws["E2"] = "=C2*10"
        self.ws["E3"] = "=C3*20"
        result = self.fill([{"Absent": 7}, {"Item": "=A9", "Flag": False, "Fixed": "new"},
                            {"Item": "#REF!", "Amount": 7}])
        ws = self.reopen()
        self.assertEqual(result["written_indices"], [1, 2])
        self.assertEqual(result["incomplete_rows"], 1)
        self.assertEqual(result["missing_fields"], [])
        self.assertEqual(ws["A2"].value, "=A9")
        self.assertEqual(ws["A2"].data_type, "s")
        self.assertEqual(ws["A3"].data_type, "s")
        self.assertIs(ws["C2"].value, False)
        self.assertEqual(ws["D2"].value, "constant")
        self.assertEqual(ws["E3"].value, "=C3*20")

    def test_merged_destination_conflict_is_reported_before_writing(self):
        self.ws.append(["City", "Amount"])
        self.ws.merge_cells("A2:A3")
        with self.assertRaises(HTTPException) as caught:
            self.fill([{"City": "A"}, {"City": "B"}])
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("merged cells", caught.exception.detail)
        self.assertIsNone(self.ws["A2"].value)

    def test_excel_limits_reject_instead_of_silent_truncation(self):
        self.ws.append(["City", "Amount"])
        with self.assertRaises(HTTPException) as caught:
            self.fill([{"City": "A"}, {"City": "x" * 32768}])
        self.assertIn("32,767", caught.exception.detail)
        self.assertIsNone(self.ws["A2"].value)
        with self.assertRaises(HTTPException) as caught:
            self.app.excel_fill_rows_into_template_by_ai_mapping(
                self.ws, [{"City": "A"}], ["City"], 1048576, "offline", column_indices=[1])
        self.assertIn("1,048,576", caught.exception.detail)

    def test_no_headers_for_blank_or_placeholder_only_sheets(self):
        self.assertEqual(self.read_headers()["headers"], [])
        self.ws.append(["{name}", "Email: {email}"])
        self.assertEqual(self.read_headers()["headers"], [])
        self.ws.append([100, 200])
        self.ws.append(["合计", "=SUM(B2:B2)"])
        self.assertEqual(self.read_headers()["headers"], [])

    def test_records_without_formula_input_do_not_warn_or_expand_match_details(self):
        self.ws.append(["Name", "Value", "Total"])
        self.ws["C2"] = "=B2*2"
        rows = [{"Name": f"item{index}", "Value": index} for index in range(70)]
        result = self.fill(rows)
        self.assertEqual(result["written_indices"], list(range(70)))
        self.assertEqual(len(result["row_matches"]), 50)
        self.assertEqual(result["protected_cells"], 0)
        self.assertEqual(result["incomplete_rows"], 0)
        self.assertEqual(result["missing_fields"], [])
        self.assertEqual(self.ws["C71"].value, "=B71*2")

    def test_adjacent_merged_notes_and_unlabelled_total_move_together(self):
        self.ws.append(["City", "Amount"])
        self.ws["B3"] = "=SUM(B2:B2)"
        self.ws["A4"] = "first footnote"
        self.ws["A5"] = "second footnote"
        self.ws.merge_cells("A4:B4")
        self.ws.merge_cells("A5:B5")
        self.book.create_sheet("Summary")["A1"] = "='Sheet'!B3"
        self.fill([{"City": "A", "Amount": 0}, {"City": "B", "Amount": 9}])
        ws = self.reopen()
        self.assertEqual(ws["B4"].value, "=SUM(B2:B3)")
        self.assertEqual(ws.parent["Summary"]["A1"].value, "='Sheet'!B4")
        self.assertEqual({str(span) for span in ws.merged_cells.ranges}, {"A5:B5", "A6:B6"})
        self.assertEqual(ws["A5"].value, "first footnote")
        self.assertEqual(ws["A6"].value, "second footnote")

    def test_rejects_unsupported_formula_before_moving_totals(self):
        self.ws.append(["City", "Amount"])
        self.ws["A3"] = "Total"
        self.ws["B3"] = '=INDIRECT("B2")'
        with self.assertRaises(HTTPException) as caught:
            self.fill([{"City": "A"}, {"City": "B"}])
        self.assertIn("formula", caught.exception.detail)
        self.assertEqual(self.ws["A3"].value, "Total")
        self.assertEqual(self.ws["B3"].value, '=INDIRECT("B2")')
        self.assertIsNone(self.ws["A2"].value)

    def test_multiple_header_layers_are_kept_distinct(self):
        self.ws.append(["Store", "2026"])
        self.ws.append([None, "Q1", None, "Q2"])
        self.ws.append([None, "Revenue", "Cost", "Revenue", "Cost"])
        for span in ("A1:A3", "B1:E1", "B2:C2", "D2:E2"):
            self.ws.merge_cells(span)
        self.assertEqual(self.read_headers()["headers"], [
            "Store", "2026 / Q1 / Revenue", "2026 / Q1 / Cost", "2026 / Q2 / Revenue", "2026 / Q2 / Cost"
        ])

    def test_control_characters_are_rejected_before_any_data_is_written(self):
        self.ws.append(["City", "Amount"])
        with self.assertRaises(HTTPException) as caught:
            self.fill([{"City": "A"}, {"City": "invalid\x00"}])
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIsNone(self.ws["A2"].value)

    def test_vertically_merged_headers_and_an_initial_one_cell_sum(self):
        self.ws.append(["City", "Amount"])
        self.ws.merge_cells("A1:A2")
        self.ws.merge_cells("B1:B2")
        self.ws["B4"] = "=SUM(B3)"
        self.fill([{"City": "A", "Amount": 1}, {"City": "B", "Amount": 2}])
        ws = self.reopen()
        self.assertEqual(ws["A3"].value, "A")
        self.assertEqual(ws["B4"].value, 2)
        self.assertEqual(ws["B5"].value, "=SUM(B3:B4)")
