"""Regression coverage for spreadsheet sources, including the Word template route."""
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.parser import DocumentReadError


def workbook_bytes(book):
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    return buffer.getvalue()


def grouped_workbook():
    book = Workbook()
    sheet = book.active
    sheet.append(["报告标题"])
    sheet.merge_cells("A1:F1")
    sheet.append(["区域", "门店", "上月", None, "本月", None])
    sheet.append([None, None, "收入", "达标", "收入", "达标"])
    for span in ("A2:A3", "B2:B3", "C2:D2", "E2:F2"):
        sheet.merge_cells(span)
    sheet.append(["华北", "一店", 0, False, 15, True])
    sheet.append([None, "二店", 12, True, 0, False])
    sheet.append([])
    sheet.append([None, "三店", 1, True, 2, True])
    sheet.merge_cells("A4:A6")
    return workbook_bytes(book)


class ExcelBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        self.readers = (self.main.excel_extract_excel_rows, self.main.docx_extract_excel_rows)
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": folder}))
        self.path = Path(folder) / "private.xlsx"

    def test_grouped_headers_and_vertical_values_stop_at_merge_boundary(self):
        self.path.write_bytes(grouped_workbook())
        expected = ["区域", "门店", "上月 / 收入", "上月 / 达标", "本月 / 收入", "本月 / 达标"]
        for read in self.readers:
            with self.subTest(reader=read.__name__):
                payload = read(str(self.path))
                self.assertEqual(payload["columns"], expected)
                self.assertEqual(payload["sheets"][0]["headers"], expected)
                self.assertEqual(payload["sheets"][0]["header_row_index"], 3)
                self.assertEqual([list(row.values()) for row in payload["rows"]], [
                    ["华北", "一店", "0", "False", "15", "True"],
                    ["华北", "二店", "12", "True", "0", "False"],
                    ["", "三店", "1", "True", "2", "True"],
                ])
                limited = read(BytesIO(self.path.read_bytes()), max_rows=1)
                self.assertTrue(limited["truncated"])
                self.assertEqual(limited["rows"], payload["rows"][:1])

    def test_duplicate_headers_leave_real_suffixes_and_merged_title_alone(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["报告标题"])
        sheet.merge_cells("A1:D1")
        sheet.append(["门店", "金额", "金额 ", "金额 (2)"])
        sheet.append(["一店", 100, 0, 3])
        sheet.append(["二店", 11])
        self.path.write_bytes(workbook_bytes(book))
        for read in self.readers:
            with self.subTest(reader=read.__name__):
                payload = read(str(self.path))
                self.assertEqual(payload["columns"], ["门店", "金额", "金额 (3)", "金额 (2)"])
                self.assertEqual(payload["rows"][0], {"门店": "一店", "金额": "100", "金额 (3)": "0", "金额 (2)": "3"})
                self.assertEqual(payload["rows"][1]["金额 (3)"], "")

    def test_one_column_group_beside_a_lower_level_identifier(self):
        book = Workbook()
        sheet = book.active
        sheet.append([None, "本季"])
        sheet.merge_cells("B1:C1")
        sheet.append(["门店", "收入", "成本"])
        sheet.append(["一店", 10, 3])
        self.path.write_bytes(workbook_bytes(book))
        for read in self.readers:
            with self.subTest(reader=read.__name__):
                rows = read(str(self.path))["rows"]
                self.assertEqual(rows, [{"门店": "一店", "本季 / 收入": "10", "本季 / 成本": "3"}])

    def test_explicit_values_within_declared_merge_are_never_overwritten(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["分组", "记录"])
        sheet.append(["华北", 1])
        sheet.append([False, 2])
        sheet.append([0, 3])
        sheet.append([None, 4])
        # Some producers keep values in covered cells. Declare the range without
        # using merge_cells(), which would erase them while building the fixture.
        sheet.merged_cells.add("A2:A5")
        self.path.write_bytes(workbook_bytes(book))
        for read in self.readers:
            with self.subTest(reader=read.__name__):
                rows = read(str(self.path))["rows"]
                self.assertEqual([row["分组"] for row in rows], ["华北", "False", "0", "华北"])

    def test_large_merge_is_rejected_before_materializing_covered_cells(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["城市", "金额"])
        sheet.append(["武汉", 10])
        sheet.merged_cells.add("C3:Z10000")
        self.path.write_bytes(workbook_bytes(book))
        for read in self.readers:
            with self.subTest(reader=read.__name__):
                with self.assertRaisesRegex(DocumentReadError, "too many merged cells"):
                    read(str(self.path))

    def test_blank_and_damaged_sources_report_no_local_paths(self):
        for content in (workbook_bytes(Workbook()), b"damaged"):
            self.path.write_bytes(content)
            for read in self.readers:
                with self.subTest(reader=read.__name__, size=len(content)):
                    with self.assertRaisesRegex(DocumentReadError, "Excel workbook") as error:
                        read(str(self.path))
                    self.assertNotIn(self.path.name, str(error.exception))

    def test_batch_api_preserves_valid_rows_when_other_workbooks_fail(self):
        broken = BytesIO()
        with ZipFile(broken, "w") as archive:
            archive.writestr("[Content_Types].xml", "damaged")
            archive.writestr("xl/workbook.xml", "damaged")
        files = [("files", ("source.xlsx", grouped_workbook())),
                 ("files", ("blank.xlsx", workbook_bytes(Workbook()))),
                 ("files", ("damaged.xlsx", broken.getvalue()))]
        with api_client(self.main.app) as client:
            batch = client.post("/llm/parse/batch", files=files)
            batch.raise_for_status()
            valid, blank, damaged = [
                client.get(f"/task/{item['task_id']}/result").json() for item in batch.json()["tasks"]
            ]
        self.assertEqual(valid["status"], "parsed")
        self.assertEqual(valid["rows"][1]["区域"], "华北")
        self.assertEqual(valid["rows"][1]["本月 / 收入"], "0")
        for result, message in ((blank, "No readable data rows"), (damaged, "Could not read")):
            self.assertEqual(result["status"], "error")
            self.assertIn(message, json.loads(result["details"])["error"])
            self.assertNotIn(str(self.path.parent), str(result))

    def test_no_matching_dates_is_a_successful_empty_result(self):
        book = Workbook()
        book.active.append(["日期", "金额"])
        book.active.append(["2024-01-01", 14])
        with api_client(self.main.app) as client:
            uploaded = client.post("/upload", files={"file": ("dated.xlsx", workbook_bytes(book))})
            task_id = uploaded.json()["task_id"]
            client.post("/llm/parse", data={"task_id": task_id, "user_requirement": "2025-01-01 到 2025-12-31"}).raise_for_status()
            result = client.get(f"/task/{task_id}/result").json()
        self.assertEqual(result["status"], "parsed")
        self.assertTrue(result["date_filter"]["applied"])
        self.assertEqual(result["rows"], [])
