"""Excel format golden cases, generated offline and read from real OOXML."""
from datetime import date, datetime, time
from decimal import localcontext
from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.styles.numbers import BUILTIN_FORMATS, FORMAT_CURRENCY_EUR_SIMPLE
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from tests.test_excel_boundaries import workbook_bytes
from tests.test_excel_layout import rewrite_xml
from backend.excel_layout import percent_format, source_value
from backend.layout import capture
from backend.template_matching import formula_value, restore_measures


EXPECTED_COLUMNS = ["结算日期", "批次", "费用 / 金额", "费用 / 折扣率", "编号", "时间"]
EXPECTED_ROWS = [dict(zip(EXPECTED_COLUMNS, values, strict=True)) for values in (
    ("2024-02-29", "000007", "1,234.50", "12.50%", "SKU-0003", "2024-02-29 08:30:00"),
    ("2024-02-29", "000007", "-1,200.75", "0.00%", "SKU-0000", "2024-02-29 00:00:00"),
    ("", "", "0.00", "-0.125%", "SKU-123456", "2024-03-01 11:03:04"),
)]
_FORMATS = ('yyyy"年"m"月"d"日"', '000000', '#,##0.00', '0.00%', '"SKU-"0000', 'yyyy-mm-dd hh:mm:ss')

CURRENCY_COLUMNS = ["编号", "金额", "收入", "成本", "税率", "小计"]
CURRENCY_ROWS = [dict(zip(CURRENCY_COLUMNS, values, strict=True)) for values in (
    ("0007", "¥1,234.50", "$2,000.00", "€300.00", "12.50%", "99.90"),
    ("0008", "(¥1,234.50)", "($2,000.00)", "(€300.00)", "(12.50%)", "(99.90)"),
    ("0009", "¥0.00", "$0.00", "€0.00", "0.00%", "0.00"),
)]
_CURRENCY_FORMATS = (
    '0000', '[$¥-804]#,##0.00;[Red]([$¥-804]#,##0.00);"-";@', BUILTIN_FORMATS[44],
    '[$€-407]#,##0.00;([$€-407]#,##0.00)', '0.00%;[Red](0.00%)', '#,##0.00;(#,##0.00)',
)


def currency_workbook():
    book = Workbook()
    sheet = book.active
    sheet.title = "明细"
    sheet.append(CURRENCY_COLUMNS)
    for row, sign in enumerate((1, -1, 0), 2):
        sheet.append([row + 5, sign * 1234.5, sign * 2000, sign * 300, sign * 0.125, sign * 99.9])
        for col, mask in enumerate(_CURRENCY_FORMATS, 1):
            sheet.cell(row, col).number_format = mask
    return workbook_bytes(book)


def currency_template():
    book = Workbook()
    sheet = book.active
    sheet.title = "明细"
    sheet.append(CURRENCY_COLUMNS)
    summary = book.create_sheet("汇总")
    for col, mask in enumerate(_CURRENCY_FORMATS, 1):
        cell = sheet.cell(2, col)
        cell.number_format = mask
        if col > 1:
            letter = cell.column_letter
            summary.cell(1, col, f"=SUM('明细'!{letter}2:{letter}4)").number_format = mask
    return workbook_bytes(book)


def formatted_workbook():
    book = Workbook()
    sheet = book.active
    sheet.title = "结算"
    sheet.append(["月度结算"])
    sheet.append(["结算日期", "批次", "费用", None, "编号", "时间"])
    sheet.append([None, None, "金额", "折扣率"])
    sheet.append([date(2024, 2, 29), 7, 1234.5, 0.125, 3, datetime(2024, 2, 29, 8, 30)])
    sheet.append([None, None, -1200.75, 0, 0, datetime(2024, 2, 29)])
    sheet.append([None, None, 0, -0.00125, 123456, datetime(2024, 3, 1, 11, 3, 4)])
    for row in range(4, 7):
        for col, mask in enumerate(_FORMATS, 1):
            sheet.cell(row, col).number_format = mask
    for span in ("A1:F1", "A2:A3", "B2:B3", "C2:D2", "E2:E3", "F2:F3", "A4:A5", "B4:B5"):
        sheet.merge_cells(span)
    return workbook_bytes(book)


def formatted_template():
    book = Workbook()
    sheet = book.active
    sheet.title = "结算"
    sheet.append(EXPECTED_COLUMNS)
    for col, mask in enumerate(_FORMATS, 1):
        sheet.cell(2, col).number_format = mask
    return workbook_bytes(book)


class ExcelFormatTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT))
        self.path = Path(folder) / "合并数字.xlsx"

    def test_merged_headers_dates_and_numeric_masks_in_both_readers(self):
        self.path.write_bytes(formatted_workbook())
        for read in (self.main.excel_extract_excel_rows, self.main.docx_extract_excel_rows):
            with self.subTest(reader=read.__name__):
                payload = read(str(self.path))
                self.assertEqual(payload["columns"], EXPECTED_COLUMNS)
                self.assertEqual(payload["sheets"][0]["header_row_index"], 3)
                self.assertEqual(payload["rows"], EXPECTED_ROWS)
                limited = read(BytesIO(self.path.read_bytes()), max_rows=2)
                self.assertTrue(limited["truncated"])
                self.assertEqual(limited["rows"], EXPECTED_ROWS[:2])
                filtered, info = self.main.excel_filter_rows_by_requirement_date_range(
                    payload["rows"], ["结算日期"], "2024-02-29 到 2024-02-29")
                self.assertTrue(info["applied"])
                self.assertEqual(filtered, EXPECTED_ROWS[:2])

    def test_formula_templates_restore_numeric_inputs_once_and_keep_identifiers(self):
        payload = self.main.excel_extract_excel_rows(BytesIO(formatted_workbook()))
        template = load_workbook(BytesIO(formatted_template()))
        self.addCleanup(template.close)
        template.create_sheet("汇总")["A1"] = "=SUM('结算'!C2:C4)+SUM('结算'!D2:D4)"
        template.save(self.path)
        output = self.path.with_name("结果.xlsx")
        self.main.excel_autofill_excel_flex(str(self.path), str(output), payload, "offline")
        book = load_workbook(output)
        self.addCleanup(book.close)
        sheet = book["结算"]
        self.assertEqual(book["汇总"]["A1"].value, "=SUM('结算'!C2:C4)+SUM('结算'!D2:D4)")
        self.assertEqual([c.value for c in sheet["C"][1:]], [1234.5, -1200.75, 0])
        self.assertEqual([c.value for c in sheet["D"][1:]], [0.125, 0, -0.00125])
        self.assertEqual([c.number_format for c in sheet["D"][1:]], ["0.00%"] * 3)
        self.assertEqual([c.value for c in sheet["B"][1:]], ["000007", "000007", None])
        self.assertEqual([c.value for c in sheet["E"][1:]], ["SKU-0003", "SKU-0000", "SKU-123456"])
        self.assertEqual(payload["rows"], EXPECTED_ROWS)
        with capture(sheet="结算"):
            self.assertEqual(self.main.excel_extract_excel_rows(str(output))["rows"], EXPECTED_ROWS)

    def test_measure_restoration_skips_ambiguous_formats_and_protects_precision(self):
        row = {"Amount": "1,20", "Price": "0123", "Qty": "123,456,789,012,345.1",
               "ID": "123,456", "Rate": "12.00%", "Description": "0.125"}
        revised = row.copy()
        restore_measures([revised], list(row), percent_headers={"Description"})
        self.assertEqual(revised, row)

    def test_currency_and_accounting_signs_round_trip_into_cross_sheet_formulas(self):
        payload = self.main.excel_extract_excel_rows(BytesIO(currency_workbook()))
        self.assertEqual(payload["columns"], CURRENCY_COLUMNS)
        self.assertEqual(payload["rows"], CURRENCY_ROWS)
        self.path.write_bytes(currency_template())
        output = self.path.with_name("金额明细.xlsx")
        self.main.excel_autofill_excel_flex(str(self.path), str(output), payload, "offline", sheet_name="明细")
        book = load_workbook(output)
        self.addCleanup(book.close)
        sheet = book["明细"]
        self.assertEqual(list(sheet.values)[1:], [
            ("0007", 1234.5, 2000, 300, 0.125, 99.9),
            ("0008", -1234.5, -2000, -300, -0.125, -99.9),
            ("0009", 0, 0, 0, 0, 0),
        ])
        for col, mask in zip("ABCDEF", _CURRENCY_FORMATS):
            self.assertEqual([cell.number_format for cell in sheet[col][1:]], [mask] * 3)
            if col != "A":
                total = book["汇总"][f"{col}1"]
                self.assertEqual(total.value, f"=SUM('明细'!{col}2:{col}4)")
                self.assertEqual(total.number_format, mask)
        with capture(sheet="明细"):
            self.assertEqual(self.main.excel_extract_excel_rows(str(output))["rows"], CURRENCY_ROWS)

    def test_builtin_accounting_currency_and_multisection_masks(self):
        book = Workbook()
        self.addCleanup(book.close)
        cell = book.active["A1"]
        for fmt in (5, 6, 7, 8, 37, 38, 39, 40, 41, 42, 43, 44):
            with self.subTest(format_id=fmt):
                cell.number_format = BUILTIN_FORMATS[fmt]
                prefix = "$" if fmt in (5, 6, 7, 8, 42, 44) else ""
                decimals = ".00" if fmt in (7, 8, 39, 40, 43, 44) else ""
                for value in (1250, -1250, 0):
                    cell.value = value
                    expected = prefix + ("1,250" if value else "0") + decimals
                    shown = source_value(cell)
                    self.assertEqual(shown, f"({expected})" if value < 0 else expected)
                    self.assertEqual(formula_value("Amount", shown, cell.number_format), value)
        for mask, value, expected in (
            (FORMAT_CURRENCY_EUR_SIMPLE, -7.8, "-EUR 7.80"),
            ('[$$-409]#,##0.00_);[Red]([$$-409]#,##0.00)', -7.8, "($7.80)"),
            ('#,##0.00 [$€-407];(#,##0.00 [$€-407])', -7.8, "(7.80 €)"),
            (r'_("￥"* #,##0.00_);_("￥"* \(#,##0.00\);_("￥"* "-"??_);_(@_)', 0, "￥0.00"),
            ('_-[$¥-804]* #,##0.00_-;_-[$¥-804]* -#,##0.00_-;_-[$¥-804]* "-"??_-;_-@_-', -7.8, "-¥7.80"),
            ('#,##0.00;[Red]#,##0.000;0;@', -7.8, "-7.800"),
            ('#,##0.00;[Red]#,##0.000;0;@', 0, "0"),
            ('0.0%;[Red](0.00%);"-";@', -0.00125, "(0.125%)"),
            ('0.0%;[Red](0.00%);"-";@', 0, "0.0%"),
            ('0.00%;(0.00%);0;@', 0.125, "12.50%"),
            ('¥#,##0.00;￥(#,##0.00);0', -7.8, "(￥7.80)"),
        ):
            with self.subTest(mask=mask, value=value):
                cell.number_format, cell.value = mask, value
                self.assertEqual(source_value(cell), expected)
                self.assertEqual(formula_value("Amount", expected, mask), value)

    def test_ambiguous_masks_and_unsafe_numeric_coercions_fall_back(self):
        book = Workbook()
        self.addCleanup(book.close)
        cell = book.active["A1"]
        cell.value = -0.125
        for mask in ("[>=1]0.00%;0.00", "$0.00;(€0.00)", "0.00%;(0.00)", "0.00;(0.00);0;@;@",
                     "0.00;(0.00", "0.00;[unknown]0.00", "0.00%;[Red]0.00;0.00%", "$0.00€", "¥0.00%"):
            with self.subTest(mask=mask):
                cell.number_format = mask
                self.assertEqual(source_value(cell), -0.125)
                self.assertFalse(percent_format(mask))
        self.assertTrue(percent_format("0.00%;[Red](0.00%)"))
        self.assertFalse(percent_format('0.00"%"'))
        for value, mask in (
            ("($12.50)", "€0.00"), ("€12.50", "General"), ("€$12.50", "€0.00"),
            ("12.50%", '0.00"%"'), ("($-12.00)", "$0.00"), ("(12.00%)", "$0.00"),
            ("12,34.50", "#,##0.00"), ("-(-12.50)", "0.00"), ("=9*99", "#,##0.00"),
            ("$123,456,789,012,345.67", "$#,##0.00"), ("12.345678901234567%", "0.00%"),
        ):
            with self.subTest(value=value, mask=mask):
                self.assertEqual(formula_value("Amount", value, mask), value)
        self.assertEqual(formula_value("Amount", "$123,456,789,012,345.00", "$#,##0.00"), 123456789012345)
        self.assertEqual(formula_value("Amount", 12345678901234567, "$#,##0.00"), "12345678901234567")
        self.assertEqual(formula_value("Rate", "(0.000000000123456%)", "0.00%"), -0.00000000000123456)

    def test_explicit_units_survive_early_mapping_and_protect_forms_and_pivots(self):
        rows = [{"Currency": "CNY", "Amount": "23"}]
        parsed = self.main.excel_parse_excel_with_llm(
            {"rows": rows}, "中国.xlsx", "", "", ["金额"], {})
        self.assertEqual(parsed["rows"], rows)
        self.assertEqual(parsed["columns"], ["Currency", "Amount"])
        for raw, mask, currency in (("USD 23", "$0.00", "USD"), ("¥23", '"CNY"0.00', "CNY"),
                                    ("EUR 23", "€0.00", "EUR"), ("RMB 23", "¥0.00", "CNY")):
            self.assertEqual(formula_value("Amount", raw, mask, currency=currency), 23)
        for form, source in ((True, rows), (False, rows),
                             (False, [{"Metric": "Amount", "Value": "23", "Currency": "CNY"}])):
            with self.subTest(form=form, source=source):
                book = Workbook()
                book.active["A1"] = "{{金额}}" if form else "金额"
                book.active["A1" if form else "A2"].number_format = '"USD"0.00'
                book.active["B3"] = "=A1" if form else "=A2"
                self.path.write_bytes(workbook_bytes(book))
                output = self.path.with_name("错币种.xlsx")
                with self.assertRaises(HTTPException) as caught:
                    self.main.excel_autofill_excel_flex(str(self.path), str(output),
                                                      {"mode": "rows", "rows": source}, "")
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIn("amount currency conflicts", caught.exception.detail)
                self.assertFalse(output.exists())

    def test_ratio_fields_and_signed_currency_inputs_use_target_units(self):
        for label in ("Rate", "Tax rate", "Rate (%)", "税率", "税率（%）", "费用 / 折扣率", "占比"):
            with self.subTest(header=label):
                for raw in (0.125, "0.125", "12.50%"):
                    self.assertEqual(formula_value(label, raw, "0.00%;(0.00%)"), 0.125)
                self.assertEqual(formula_value(label, "(12.50%)", "0.00%;(0.00%)"), -0.125)
        self.assertEqual(formula_value("编号", "0.125", "0.00%"), "0.125")
        self.assertEqual(formula_value("Amount", "¥(1,234.50)", "￥#,##0.00"), -1234.5)
        self.assertEqual(formula_value("Amount", "(1,234.50)￥", "¥#,##0.00"), -1234.5)
        self.assertEqual(formula_value("Amount", "-€1.3", "€#,##0.00"), -1.3)
        self.assertEqual(formula_value("Amount", "$-1.3", BUILTIN_FORMATS[44]), -1.3)

    def test_formatted_text_and_physical_cell_trace(self):
        self.path.write_bytes(formatted_workbook())
        text = self.main.excel__read_file_for_langchain(str(self.path))
        self.assertEqual(text.splitlines()[-3:], [
            " | ".join(EXPECTED_ROWS[0].values()),
            " |  | -1,200.75 | 0.00% | SKU-0000 | 2024-02-29 00:00:00",
            " |  | 0.00 | -0.125% | SKU-123456 | 2024-03-01 11:03:04",
        ])
        trace = self.main.excel__build_xlsx_trace_source(str(self.path), self.path.name)
        fields = {c["selector"]: c["value"] for c in trace["cell_index"]["__cells__"]}
        self.assertEqual([fields[f"结算!{col}4"] for col in "ABCDEF"], list(EXPECTED_ROWS[0].values()))
        self.assertNotIn("结算!A5", fields)
        self.assertNotIn("结算!B5", fields)

    def test_styled_numbers_are_not_promoted_to_child_headers(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["区域", "上月", None, "阶段"])
        sheet.merge_cells("B1:C1")
        sheet.append(["南", 3, 4, "继续"])
        sheet["B2"].number_format = sheet["C2"].number_format = '"SKU-"0000'
        sheet.append(["区域", "批次一", "批次二", "阶段"])
        sheet.append(["北", 5, 6, "完成"])
        payload = self.main.excel_extract_excel_rows(BytesIO(workbook_bytes(book)))
        self.assertEqual(payload["header_row_index"], 3)
        self.assertEqual(payload["rows"], [{"区域": "北", "批次一": "5", "批次二": "6", "阶段": "完成"}])

    def test_formula_cache_with_percent_format_and_missing_cache(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["编号", "折扣率"])
        for code in (7, 8):
            sheet.append([code, "=1/8" if code == 7 else "=1/4"])
            sheet.cell(sheet.max_row, 1).number_format = "0000"
            sheet.cell(sheet.max_row, 2).number_format = "0.00%"
        data = rewrite_xml(workbook_bytes(book), "xl/worksheets/sheet1.xml",
                           b"<f>1/8</f><v></v>", b"<f>1/8</f><v>0.125</v>")
        with capture() as notices:
            payload = self.main.excel_extract_excel_rows(BytesIO(data))
        self.assertEqual(payload["rows"], [{"编号": "0007", "折扣率": "12.50%"}, {"编号": "0008", "折扣率": ""}])
        self.assertEqual(notices, [{"code": "excel_uncached", "sheet": "Sheet", "count": 1, "cells": ["B3"]}])

    def test_1904_epoch_and_non_midnight_time_are_preserved(self):
        book = Workbook()
        book.epoch = CALENDAR_MAC_1904
        sheet = book.active
        sheet.append(["日期", "时间", "时刻"])
        sheet.append([date(2024, 2, 29), datetime(2024, 2, 29, 12, 15), time(8, 30)])
        sheet["A2"].number_format = sheet["B2"].number_format = "yyyy-mm-dd"
        payload = self.main.excel_extract_excel_rows(BytesIO(workbook_bytes(book)))
        self.assertEqual(payload["rows"], [{"日期": "2024-02-29", "时间": "2024-02-29 12:15:00", "时刻": "08:30:00"}])

    def test_simple_masks_keep_precision_and_unknown_or_literal_formats_are_not_scaled(self):
        book = Workbook()
        self.addCleanup(book.close)
        cell = book.active["A1"]
        for value, mask, expected in (
            (0.1, "0.00%", "10.00%"),
            (-0.00125, "0.00%", "-0.125%"),
            (0.07, "0.##%", "7%"),
            (123.45, "000000", "000123.45"),
            (-1234.5678, '￥#,##0.00', '-￥1,234.5678'),
            (7, '0.00"元"', "7.00元"),
            (0.125, '0.00"%"', "0.125%"),
            (0.125, r"0.00\%", 0.125),
            (-0.125, "0.00%;[Red]-0.00%", "-12.50%"),
            (0.125, "0.00E+00", 0.125),
            (1, "0" * 256, 1),
            (0.125, "General", 0.125),
            ("12.50%", "0.00%", "12.50%"),
            (False, "0.00%", False),
            (None, "0.00%", None),
        ):
            with self.subTest(mask=mask, value=value), localcontext() as context:
                context.prec = 2
                cell.value, cell.number_format = value, mask
                self.assertEqual(source_value(cell), expected)
