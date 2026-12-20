"""Golden values for generated Office documents. No model or network is used."""
from contextlib import closing
import csv
from io import BytesIO, StringIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
from docx.oxml import OxmlElement
from openpyxl import load_workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from tests.test_excel_boundaries import grouped_workbook
from tests.test_excel_layout import rewrite_xml
from tests.test_word_layout import wrapped
from backend.layout import capture
from backend.parser import WordLayout, extract_all_text, read_docx_file


def purchase_order():
    doc = Document()
    heading = doc.add_paragraph("采购单 PO-0007")
    doc.add_comment(heading.runs[0], text="不应出现在正文", author="批注人")
    supplier = doc.add_paragraph("供应方：")
    wrapped(supplier.add_run("已撤回供应方")._r, "del")
    wrapped(supplier.add_run("示例甲厂")._r, "ins")
    doc.sections[0].header.paragraphs[0].text = "库房 A"
    doc.sections[0].footer.paragraphs[0].text = "币种 CNY"

    outer = doc.add_table(2, 3)
    outer.cell(0, 0).merge(outer.cell(0, 1)).text = "收货明细"
    outer.cell(0, 2).text = "批号"
    outer.cell(1, 0).text = "北仓"
    outer.cell(1, 2).text = "0007"
    detail = outer.cell(1, 1).add_table(5, 4)
    for cells, values in zip(detail.rows, [
        ("类别", "品名", "数量", "金额"),
        ("办公", "笔记本", "2", "35.80"),
        ("", "彩笔", "0", "0.00"),
        ("撤销", "作废品", "99", "999.99"),
        ("设备", "探头", "03", ""),
    ]):
        for cell, value in zip(cells.cells, values):
            cell.text = value
    detail.cell(1, 0).merge(detail.cell(2, 0))
    amount = detail.cell(4, 3).paragraphs[0]
    wrapped(amount.add_run("旧金额")._r, "moveFrom")
    wrapped(amount.add_run("18.50")._r, "moveTo")
    detail.rows[3]._tr.get_or_add_trPr().append(OxmlElement("w:del"))
    return doc


def monthly_workbook():
    # Reuse a title row, two levels of merged headers, a vertical label and a
    # blank row. Introduce hidden tabs on both sides of the first visible one.
    with closing(load_workbook(BytesIO(grouped_workbook()))) as book, BytesIO() as output:
        first = book.active
        first.title = "一月"
        second = book.copy_worksheet(first)
        second.title = "二月"
        second["A4"], second["B4"], second["B5"], second["B7"] = "华南", "四店", "五店", "六店"
        first["E5"] = "=C5*2"
        second["E4"] = "=SUM(C4,20)"
        for index, title, state, code in ((0, "备查", "hidden", "0012"), (2, "校对", "veryHidden", "0000")):
            private = book.create_sheet(title, index)
            private.sheet_state = state
            private.append(["编号", "标记"])
            private.append([code, title])
        book.active = 3
        book.save(output)
        # Excel can supply a cached value. Leave the other formula uncached.
        return rewrite_xml(output.getvalue(), "xl/worksheets/sheet4.xml",
                           b"<f>SUM(C4,20)</f><v></v>", b"<f>SUM(C4,20)</f><v>20</v>")


class OfficeGoldenTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root / "history")}))

    def test_office_reference_examples_preserve_labels_and_exclude_notes(self):
        from backend.learning.service import extract_source_text, extract_target_table
        from tests.test_excel_formats import EXPECTED_ROWS, formatted_workbook
        from tests.test_word_notes import LEDGER_ROWS, noted_ledger

        path = self.root / "格式与脚注.docx"
        path.write_bytes(noted_ledger())
        self.assertEqual(extract_source_text(path), "ID | Amount\nW001 | 12.50\nW002 | 0")
        self.assertEqual(extract_target_table(path)["rows"], LEDGER_ROWS)
        path = self.root / "结算.xlsx"
        path.write_bytes(formatted_workbook())
        sample = extract_source_text(path)
        text = extract_all_text(str(path))
        self.assertTrue(text.startswith("【工作表】结算\n【表格内容（CSV）】"))
        # Raw text keeps the physical blanks below the two merged anchors.
        physical = [list(row.values()) for row in EXPECTED_ROWS]
        physical[1][:2] = ["", ""]
        self.assertEqual(list(csv.reader(StringIO(text.split("\n", 2)[2])))[-3:], physical)
        for row in physical:
            self.assertIn(" | ".join(row), sample)

    def test_literal_excel_identifiers_survive_csv_and_sample_readers(self):
        from backend.learning.service import extract_target_table
        from openpyxl import Workbook

        path = self.root / "样本编号.xlsx"
        with closing(Workbook()) as book:
            book.active.append(["Code", "Rate", "Area"])
            book.active.append(["0001", 0.125, "NA"])
            book.active.append(["0002", 0, "东,西"])
            for cell in book.active["B"][1:]:
                cell.number_format = "0.00%"
            book.save(path)
        raw = extract_all_text(str(path)).split("\n", 2)[2]
        expected = [{"Code": "0001", "Rate": "12.50%", "Area": "NA"},
                    {"Code": "0002", "Rate": "0.00%", "Area": "东,西"}]
        self.assertEqual(list(csv.DictReader(StringIO(raw))), expected)
        self.assertEqual(extract_target_table(path)["rows"], expected)

    def test_word_final_view_nested_fields_and_parent_cell_anchors(self):
        path = self.root / "样例采购单.docx"
        purchase_order().save(path)
        expected = [
            ["类别", "品名", "数量", "金额"],
            ["办公", "笔记本", "2", "35.80"],
            ["办公", "彩笔", "0", "0.00"],
            ["设备", "探头", "03", "18.50"],
        ]
        detail = "\n".join(" | ".join(row) for row in expected)
        grid = f"收货明细 |  | 批号\n北仓 | {detail} | 0007"
        plain = "采购单 PO-0007\n供应方：示例甲厂\n" + grid + "\n库房 A\n币种 CNY"
        with capture() as notices:
            doc = Document(path)
            view = WordLayout(doc)
            outer = doc.tables[0]
            self.assertEqual(list(view.table_rows(outer.cell(1, 1).tables[0])), expected)
            self.assertEqual(list(view.table_rows(outer)),
                             [["收货明细", "", "批号"], ["北仓", detail, "0007"]])
            for reader in (read_docx_file, self.main.docx__read_file_for_langchain):
                self.assertEqual(reader(str(path)), plain)
            # The primary model input normalizes space runs, including the
            # padding between separators of a horizontally merged cell.
            self.assertEqual(extract_all_text(str(path)), (
                "【文档标题】\n采购单 PO-0007\n\n【完整正文】\n【页眉 1】\n库房 A\n\n"
                "【段落】\n采购单 PO-0007\n供应方：示例甲厂\n\n【表格 1】\n"
                f"收货明细 | | 批号\n北仓 | {detail} | 0007\n\n【页脚 1】\n币种 CNY"))
            trace = self.main.docx_build_source_trace_document(str(path), path.name)["cell_index"]
            self.assertEqual([(block["selector"], block["value"]) for block in trace["__blocks__"]],
                             [("p0", "采购单 PO-0007"), ("p1", "供应方：示例甲厂")])
            self.assertEqual([(cell["selector"], cell["value"]) for cell in trace["__cells__"]], [
                ("t0-r0-c0", "收货明细"), ("t0-r0-c2", "批号"),
                ("t0-r1-c0", "北仓"), ("t0-r1-c1", detail), ("t0-r1-c2", "0007"),
            ])
        self.assertCountEqual(notices, [{"code": "word_comments"}, {"code": "word_revisions"}])

    def test_excel_visible_sheet_order_merged_fields_paging_and_exports(self):
        from tests.test_revision_exports import csv_rows

        columns = ["Source sheet", "区域", "门店", "上月 / 收入", "上月 / 达标", "本月 / 收入", "本月 / 达标"]
        matrix = [
            ["一月", "华北", "一店", "0", "False", "15", "True"],
            ["一月", "华北", "二店", "12", "True", "", "False"],
            ["一月", "", "三店", "1", "True", "2", "True"],
            ["二月", "华南", "四店", "0", "False", "20", "True"],
            ["二月", "华南", "五店", "12", "True", "0", "False"],
            ["二月", "", "六店", "1", "True", "2", "True"],
        ]
        rows = [dict(zip(columns, row, strict=True)) for row in matrix]
        expected_notices = [
            {"code": "excel_hidden", "hidden": 1, "very_hidden": 1},
            {"code": "excel_uncached", "sheet": "一月", "count": 1, "cells": ["E5"]},
        ]
        with api_client(self.main.app) as client:
            response = client.post("/llm/parse/batch", files={"files": ("月报.xlsx", monthly_workbook())})
            response.raise_for_status()
            task = response.json()["tasks"][0]["task_id"]
            url = f"/task/{task}/result"
            full = client.get(url).json()
            self.assertEqual(full["status"], "parsed")
            self.assertEqual(full["sheet_names"], ["一月", "二月"])
            self.assertEqual(full["columns"], columns)
            self.assertEqual(full["rows"], rows)
            self.assertEqual(full["reading_notices"], expected_notices)
            # The page straddles two sheets, and diagnostics belong to the document.
            page = client.get(url + "/page", params={"offset": 2, "limit": 2}).json()
            self.assertEqual(page["columns"], columns)
            self.assertEqual(page["rows"], rows[2:4])
            self.assertEqual(page["reading_notices"], expected_notices)
            params = {"task_id": task}
            self.assertEqual(client.get("/export/json", params=params).json(), {"columns": columns, "rows": rows})
            self.assertEqual(csv_rows(client.get("/export/csv", params=params).content), [columns, *matrix])

    def test_excel_hidden_sheets_only_when_named_and_keep_zero_padded_ids(self):
        payload = monthly_workbook()
        for sheet, code in (("校对", "0000"), ("备查", "0012")):
            with self.subTest(sheet=sheet), capture(sheet) as notices:
                for read in (self.main.excel_extract_excel_rows, self.main.docx_extract_excel_rows):
                    result = read(BytesIO(payload))
                    self.assertEqual(result["sheet_names"], [sheet])
                    self.assertEqual(result["columns"], ["编号", "标记"])
                    self.assertEqual(result["rows"], [{"编号": code, "标记": sheet}])
                self.assertEqual(notices, [])
