from copy import copy
from io import BytesIO
from pathlib import Path
import unittest

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.formula import ArrayFormula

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

    def test_unlabelled_nested_subtotal_moves_with_dependent_formulas_and_styles(self):
        self.ws.title = "O'Brien 明细"
        self.ws.append(["City", "Amount", "Computed"])
        self.ws["B2"].number_format = "#,##0.00;(#,##0.00)"
        self.ws["C2"] = "=B2*Rates!$A$1"
        self.ws["B3"] = "=IFERROR(ROUND(SUBTOTAL(109, $B$2),2),0)"
        self.ws["B3"].font = Font(bold=True)
        self.ws["B3"].number_format = "#,##0.000"
        self.ws["C3"] = '=SUMIF(A2,"East",C2)'
        self.ws["B4"] = "=_xlfn.AGGREGATE(9,3,B2)"
        self.ws["C4"] = "=SUMIFS(C2,A2,B2)"
        self.book.create_sheet("Rates")["A1"] = 2
        prefix = "'O''Brien 明细'!"
        summary = self.book.create_sheet("Dashboard")
        summary["A1"] = f'=IFERROR(SUM({prefix}$B$2),"{prefix}B3")'
        summary["A2"] = f"={prefix}B3"
        summary["A3"] = f"=COUNTIF({prefix}B2,{prefix}B2)"
        self.fill([{"City": "West", "Amount": "(1,200.25)", "Computed": 99},
                   {"City": "East", "Amount": "0.00", "Computed": 50}])
        ws = self.reopen()
        self.assertEqual([c.value for c in ws[2]], ["West", -1200.25, "=B2*Rates!$A$1"])
        self.assertEqual([c.value for c in ws[3]], ["East", 0, "=B3*Rates!$A$1"])
        self.assertEqual(ws["B3"].number_format, "#,##0.00;(#,##0.00)")
        self.assertEqual(ws["B4"].value, "=IFERROR(ROUND(SUBTOTAL(109, $B$2:$B$3),2),0)")
        self.assertEqual(ws["B4"].number_format, "#,##0.000")
        self.assertTrue(ws["B4"].font.bold)
        self.assertEqual(ws["C4"].value, '=SUMIF(A2:A3,"East",C2:C3)')
        self.assertEqual(ws["B5"].value, "=_xlfn.AGGREGATE(9,3,B2:B3)")
        self.assertEqual(ws["C5"].value, "=SUMIFS(C2:C3,A2:A3,B2)")
        dashboard = ws.parent["Dashboard"]
        self.assertEqual(dashboard["A1"].value, f'=IFERROR(SUM({prefix}$B$2:$B$3),"{prefix}B3")')
        self.assertEqual(dashboard["A2"].value, f"={prefix}B4")
        self.assertEqual(dashboard["A3"].value, f"=COUNTIF({prefix}B2:B3,{prefix}B2)")

    def test_cross_sheet_aggregates_follow_appended_rows_without_moving_unrelated_references(self):
        self.ws.title = "Data"
        self.ws.append(["City", "Amount"])
        self.ws["B2"].number_format = "0.00"
        self.book.defined_names.add(DefinedName("Sales", attr_text="Data!$B$2:$B$2"))
        self.book.defined_names.add(DefinedName("Fixed", attr_text="Data!$A$2:$A$2"))
        summary = self.book.create_sheet("Totals")
        summary.append(["=SUM(Data!$B$2:Data!$B$2)", "=ROUND(AVERAGE(Data!B2),2)", "=Data!B2",
                        "=SUM(Data!B2:B9)", "=SUM(Data!B2)+Data!B2", "=MAX(Sales)", "=Data!$B$3"])
        self.fill([{"City": str(i), "Amount": str(i)} for i in range(3)])
        ws = self.reopen()
        self.assertEqual([r.value for r in ws["B"][1:]], [0, 1, 2])
        self.assertEqual([c.value for c in ws.parent["Totals"][1]], [
            "=SUM(Data!$B$2:Data!$B$4)", "=ROUND(AVERAGE(Data!B2:B4),2)", "=Data!B2",
            "=SUM(Data!B2:B9)", "=SUM(Data!B2:B4)+Data!B2", "=MAX(Sales)", "=Data!$B$3"])
        self.assertEqual(ws.parent.defined_names["Sales"].attr_text, "Data!$B$2:$B$4")
        self.assertEqual(ws.parent.defined_names["Fixed"].attr_text, "Data!$A$2:$A$2")

    def test_aggregates_ignore_distant_styles_and_extend_short_reservations(self):
        self.ws.title = "Data"
        self.ws.append(["City", "Amount"])
        self.ws["Z30"].number_format = "0.00"
        self.book.defined_names.add(DefinedName("Planned", attr_text="Data!$B$2:$B$3"))
        summary = self.book.create_sheet("Totals")
        summary.append(["=SUM(Data!B2:B2)", "=SUM(Data!B2:B3)", "=SUM(Data!B2:B9)",
                        '=SUMIFS(Planned,Data!A2:A3,"E")'])
        self.fill([{"City": "E", "Amount": str(i)} for i in range(3)])
        book = self.reopen().parent
        self.assertEqual([c.value for c in book["Totals"][1]], [
            "=SUM(Data!B2:B4)", "=SUM(Data!B2:B4)", "=SUM(Data!B2:B9)", '=SUMIFS(Planned,Data!A2:A4,"E")'])
        self.assertEqual(book.defined_names["Planned"].attr_text, "Data!$B$2:$B$4")
        self.assertEqual(book["Data"]["Z30"].number_format, "0.00")

    def test_mismatched_aggregate_ranges_abort_before_writing_or_moving_totals(self):
        self.ws.title = "Data"
        self.ws.append(["City", "Amount"])
        self.book.create_sheet("Criteria")["A2"] = "East"
        summary = self.book.create_sheet("Totals")
        summary["A1"] = "=SUM(Data!B2:B2)"
        for footer in (None, "Total"):
            self.ws["A3"] = footer
            for formula in ('=SUMIFS(Data!B2:B2,Criteria!A2:A2,"East")',
                            '=ROUND(SUMIF(Criteria!A2:A2,"East",Data!B2:B2),2)',
                            '=COUNTIFS(Data!B2:B2,1,Criteria!A2:A2,"East")',
                            '=SUMPRODUCT(Data!B2:B2,Criteria!A2:A2)'):
                with self.subTest(formula=formula, footer=footer):
                    summary["A2"] = formula
                    with self.assertRaises(HTTPException) as err:
                        self.fill([{"City": "E", "Amount": str(i)} for i in range(3)])
                    self.assertIn("formula", err.exception.detail)
                    self.assertIsNone(self.ws["A2"].value)
                    self.assertEqual(self.ws["A3"].value, footer)
                    self.assertEqual(summary["A1"].value, "=SUM(Data!B2:B2)")
                    self.assertEqual(summary["A2"].value, formula)

    def test_cross_sheet_scalar_name_cannot_be_promoted_to_a_range(self):
        self.ws.append(["City", "Amount"])
        self.book.defined_names.add(DefinedName("AmountCell", attr_text="Sheet!$B$2"))
        summary = self.book.create_sheet("Totals")
        summary["A1"] = "=SUM(Sheet!B2)"
        summary["B1"] = "=ROUND(SUM(AmountCell),2)"
        with self.assertRaises(HTTPException) as error:
            self.fill([{"City": "A", "Amount": "1"}, {"City": "B", "Amount": "2"}])
        self.assertIn("named range", error.exception.detail)
        self.assertEqual(summary["A1"].value, "=SUM(Sheet!B2)")
        self.assertEqual(self.book.defined_names["AmountCell"].attr_text, "Sheet!$B$2")
        self.assertIsNone(self.ws["A2"].value)

    def test_per_row_formats_follow_the_real_destination_after_skipped_rows(self):
        self.ws.append(["City", "Amount", "Rate", "Computed"])
        self.ws["B2"].number_format = '"$"#,##0.00;("$"#,##0.00)'
        self.ws["B3"].number_format = '"€"#,##0.00;("€"#,##0.00)'
        self.ws["C2"].number_format = "0.00%"
        self.ws["C3"].number_format = "0.00"
        self.ws["D2"] = "=B2*C2"
        self.ws["D2"].number_format = "0.00"
        self.ws["D3"] = "=B3*100"
        result = self.fill([
            {"City": "A", "Amount": "$1,204.50", "Rate": "20.00%", "Computed": "0"},
            {"Unknown": 1}, {"City": "B", "Amount": "(€20.25)", "Rate": "0.00%"},
            {"City": "C", "Amount": "$123,456,789,012,345.67", "Rate": "0.25%"},
        ])
        ws = self.reopen()
        self.assertEqual(result["written_indices"], [0, 2, 3])
        self.assertEqual([c.value for c in ws[2]], ["A", 1204.5, 0.2, "=B2*C2"])
        self.assertEqual([c.value for c in ws[3]], ["B", -20.25, "0.00%", "=B3*100"])
        self.assertEqual([c.value for c in ws[4]], ["C", "$123,456,789,012,345.67", 0.0025, "=B4*C4"])
        self.assertEqual(ws["B4"].number_format, ws["B2"].number_format)
        self.assertEqual(ws["B3"].number_format, '"€"#,##0.00;("€"#,##0.00)')
        self.assertEqual(ws["D3"].number_format, "General")
        self.assertEqual(ws["D4"].number_format, "0.00")

    def test_array_non_anchor_destinations_are_protected_before_any_data_is_written(self):
        self.ws.append(["City", "Computed", "Amount"])
        self.ws["B2"] = ArrayFormula("B2:C3", "=D2:E3*2")
        with self.assertRaises(HTTPException) as error:
            self.fill([{"City": "A"}, {"City": "B", "Amount": "100"}])
        self.assertIn("formula", error.exception.detail)
        self.assertIsNone(self.ws["A2"].value)
        self.assertIsNone(self.ws["C3"].value)
        with self.assertRaises(HTTPException):
            self.fill([{"City": name} for name in ("A", "B", "C")])
        self.assertIsNone(self.ws["A2"].value)
        self.fill([{"City": "A"}, {"City": "B"}])
        ws = self.reopen()
        self.assertEqual(ws["B2"].value.ref, "B2:C3")
        self.assertEqual(ws["B2"].value.text, "=D2:E3*2")
        self.assertEqual(ws["A3"].value, "B")

    def test_only_a_whole_cell_placeholder_can_become_a_formula_input(self):
        self.ws.append(["{{Amount}}", "Billed {{Amount}}", "=A1*2"])
        self.ws["A1"].number_format = self.ws["B1"].number_format = '"$"#,##0.00'
        self.app.excel_replace_placeholders_in_workbook(self.book, {"Amount": "$1,200.25"}, "offline")
        ws = self.reopen()
        self.assertEqual([c.value for c in ws[1]], [1200.25, "Billed $1,200.25", "=A1*2"])
        self.assertEqual(ws["A1"].number_format, '"$"#,##0.00')
