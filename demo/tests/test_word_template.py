"""Offline Word template tests through the public save, fill and download APIs."""
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import word_template
from backend.database import SessionLocal, update_task


def template_bytes(document):
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def table_with_headers(doc, *headers, rows=2):
    table = doc.add_table(rows=rows, cols=len(headers))
    for cell, label in zip(table.rows[0].cells, headers):
        cell.text = label
    return table


def add_formula(cell, formula):
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), formula)
    cell.paragraphs[0]._p.append(field)


class WordTemplateTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root)}))
        self.client = self.enterContext(api_client(self.app.app))
        self.task = self.client.post("/upload", files={"file": ("report.txt", b"test")}).json()["task_id"]

    def save(self, **payload):
        mode = "rows" if "rows" in payload else "fields"
        self.client.post("/save", json={"task_id": self.task, "mode": mode, **payload}).raise_for_status()

    def fill(self, template, filename="模板.docx"):
        data = template if isinstance(template, bytes) else template_bytes(template)
        return self.client.post("/autofill", data={"task_id": self.task},
                                files={"template_file": (filename, data)})

    def result(self, doc):
        response = self.fill(doc)
        self.assertEqual(response.status_code, 200, response.text)
        info = response.json()
        result = self.client.get(info["download_url"])
        result.raise_for_status()
        return Document(BytesIO(result.content)), info["fill_summary"]

    def test_placeholders_across_formatted_runs_headers_and_nested_tables(self):
        self.save(fields={"姓名": {"value": "王{Qty}"}, "数量": 0, "开票": False, "地址": None})
        doc = Document()
        para = doc.add_paragraph()
        para.add_run("收件人 {{ Na").bold = True
        para.add_run("me ").italic = True
        para.add_run("}}；$" + "{Qty}件，｛开票｝，{地址}。").underline = True
        doc.sections[0].header.paragraphs[0].text = "{Name}"
        outer = doc.add_table(rows=1, cols=2)
        inner = outer.cell(0, 0).merge(outer.cell(0, 1)).add_table(rows=1, cols=1)
        inner.cell(0, 0).text = "{姓名}收到{Qty}件"
        result, summary = self.result(doc)
        para = result.paragraphs[0]
        self.assertEqual(para.text, "收件人 王{Qty}；0件，False，{地址}。")
        self.assertTrue(para.runs[0].bold)
        self.assertTrue(para.runs[1].italic)
        self.assertTrue(para.runs[2].underline)
        self.assertEqual(result.sections[0].header.paragraphs[0].text, "王{Qty}")
        self.assertEqual(result.tables[0].cell(0, 0).tables[0].cell(0, 0).text, "王{Qty}收到0件")
        self.assertEqual(summary["written_rows"], 1)
        self.assertEqual(summary["missing_fields"], ["地址"])

    def test_single_record_can_use_a_form_or_matching_detail_headers(self):
        self.save(rows=[{"姓名": "Alice", "数量": 0}])
        doc = Document()
        doc.add_paragraph("{Name} / {Qty}")
        form, summary = self.result(doc)
        self.assertEqual(form.paragraphs[0].text, "Alice / 0")
        self.assertEqual(summary["written_rows"], 1)
        self.save(fields={"Name": "Bob", "Qty": 2})
        doc = Document()
        table_with_headers(doc, "姓名", "数量")
        filled, summary = self.result(doc)
        self.assertEqual([c.text for c in filled.tables[0].rows[1].cells], ["Bob", "2"])
        self.assertEqual(summary["skipped_rows"], 0)

    def test_merged_multilevel_headers_styles_and_formulas_survive_growth(self):
        self.save(rows=[{"姓名": "甲", "上月/收入": 10, "本月/收入": 0, "本月/成本": 4, "利润": 90},
                        {"姓名": "乙", "上月/收入": 20, "本月/收入": 21, "本月/成本": 2},
                        {"姓名": ""}, None, {"其他": "不写入"}])
        doc = Document()
        table = doc.add_table(rows=5, cols=6)
        table.cell(0, 0).merge(table.cell(1, 0)).text = "Name"
        table.cell(0, 1).merge(table.cell(0, 2)).text = "Last month"
        table.cell(0, 3).merge(table.cell(0, 4)).text = "本月"
        table.cell(0, 5).merge(table.cell(1, 5)).text = "利润"
        for col, text in enumerate(["Revenue", "Cost", "收入", "成本"], 1):
            table.cell(1, col).text = text
        table.cell(2, 0).paragraphs[0].add_run("").bold = True
        add_formula(table.cell(2, 5), "=SUM(LEFT)")
        table.cell(3, 0).merge(table.cell(3, 4)).text = "合计"
        add_formula(table.cell(3, 5), "=SUM(ABOVE)")
        table.cell(4, 0).merge(table.cell(4, 5)).text = "注：按月填报"
        result, summary = self.result(doc)
        table = result.tables[0]
        self.assertEqual(len(table.rows), 6)
        self.assertEqual(table.cell(0, 1)._tc.grid_span, 2)
        self.assertEqual(table.rows[1]._tr.tc_lst[0].vMerge, "continue")
        self.assertEqual([c.text for c in table.rows[2].cells], ["甲", "10", "", "0", "4", ""])
        self.assertEqual([c.text for c in table.rows[3].cells], ["乙", "20", "", "21", "2", ""])
        for row in (2, 3):
            self.assertTrue(table.cell(row, 0).paragraphs[0].runs[0].bold)
            self.assertIn("=SUM(LEFT)", table.cell(row, 5)._tc.xml)
        self.assertIn("=SUM(ABOVE)", table.cell(4, 5)._tc.xml)
        self.assertEqual(table.cell(4, 0).text, "合计")
        self.assertEqual(table.cell(5, 0).text, "注：按月填报")
        self.assertEqual(summary["written_rows"], 2)
        self.assertEqual(summary["skipped_rows"], 3)
        self.assertEqual(summary["missing_fields"], ["Last month / Cost"])
        self.assertEqual(summary["incomplete_rows"], 2)
        self.assertGreaterEqual(summary["protected_cells"], 3)

    def test_placeholder_row_repeats_preserving_static_text_and_formula(self):
        self.save(rows=[{"产品名称": "A", "数量": 0}, {"产品名称": "B", "数量": 2}])
        doc = Document()
        table = table_with_headers(doc, "Product", "数量", "金额", rows=3)
        p = table.cell(1, 0).paragraphs[0]
        p.add_run("品名 {Pr").italic = True
        p.add_run("oduct}").bold = True
        table.cell(1, 1).text = "{Qty} 件"
        table.cell(1, 2).text = "=SUM(LEFT)"
        table.cell(2, 0).text = "Total"
        result, info = self.result(doc)
        rows = result.tables[0].rows
        self.assertEqual([[c.text for c in r.cells] for r in rows[1:]],
                         [["品名 A", "0 件", "=SUM(LEFT)"], ["品名 B", "2 件", "=SUM(LEFT)"],
                          ["Total", "", ""]])
        self.assertTrue(rows[2].cells[0].paragraphs[0].runs[0].italic)
        self.assertEqual(info["written_rows"], 2)
        self.assertEqual(info["protected_cells"], 2)
        self.assertEqual(info["blocked_values"], 0)

    def test_different_layout_per_city_and_skipped_unmatched_groups(self):
        self.save(rows=[{"城市": "北京市", "姓名": "甲", "数量": 1}, {"城市": "上海市", "姓名": "乙", "数量": 2},
                        {"城市": "南京市", "姓名": "丙", "数量": 3}])
        doc = Document()
        doc.add_paragraph("上海市")
        table_with_headers(doc, "Qty", "Name")
        doc.add_paragraph("北京市")
        table_with_headers(doc, "姓名", "数量")
        result, summary = self.result(doc)
        self.assertEqual([c.text for c in result.tables[0].rows[1].cells], ["2", "乙"])
        self.assertEqual([c.text for c in result.tables[1].rows[1].cells], ["甲", "1"])
        self.assertEqual(summary["skipped_rows"], 1)

    def test_prefilled_identities_are_not_overwritten_or_matched_by_order(self):
        self.save(rows=[{"姓名": "乙", "数量": 2}, {"姓名": "甲", "数量": 0}, {"姓名": "丙", "数量": 7}])
        doc = Document()
        table = table_with_headers(doc, "姓名", "Qty", rows=4)
        table.cell(1, 0).text = "甲"
        table.cell(2, 0).text = "乙"
        table.cell(3, 0).text = "小计"
        result, summary = self.result(doc)
        self.assertEqual([[c.text for c in r.cells] for r in result.tables[0].rows[1:]],
                         [["甲", "0"], ["乙", "2"], ["小计", ""]])
        self.assertEqual(summary["skipped_rows"], 1)

    def test_reject_conflicting_detail_merges_and_fixed_formula_references(self):
        self.save(rows=[{"姓名": "A", "数量": 1}, {"姓名": "B", "数量": 2}])
        before = set(self.root.iterdir())
        doc = Document()
        table = table_with_headers(doc, "姓名", "数量", rows=3)
        table.cell(1, 0).merge(table.cell(2, 0))
        response = self.fill(doc)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], word_template.MERGE_CONFLICT)
        doc = Document()
        table = table_with_headers(doc, "姓名", "数量", "金额")
        add_formula(table.cell(1, 2), "=B2*10")
        response = self.fill(doc)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], word_template.FORMULA_CONFLICT)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_mixed_row_keys_and_summary_formula_without_label(self):
        self.save(rows=[{"姓名": "A", "数量": 1}, {"Name": "B", "Qty": {"value": False}}])
        doc = Document()
        table = table_with_headers(doc, "姓名", "数量")
        add_formula(table.cell(1, 1), "=SUM(ABOVE)")
        result, summary = self.result(doc)
        table = result.tables[0]
        self.assertEqual(summary["written_rows"], 2)
        self.assertEqual([c.text for c in table.rows[2].cells], ["B", "False"])
        self.assertIn("=SUM(ABOVE)", table.cell(3, 1)._tc.xml)

    def test_reject_unrelated_duplicate_and_ambiguous_tables_without_side_effects(self):
        self.save(rows=[{"总金额": 8, "产品名称": "item"}])
        before = set(self.root.iterdir())
        for headers in [("金额", "数量"), ("item", "other"), ("", ""), ("产品名称", "产品名称")]:
            with self.subTest(headers=headers):
                doc = Document()
                table_with_headers(doc, *headers)
                response = self.fill(doc)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["detail"], word_template.NO_MATCH)
        doc = Document()
        for _ in range(2):
            table_with_headers(doc, "总金额", "产品名称")
        self.assertEqual(self.fill(doc).status_code, 400)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_corrupt_template_empty_or_invalid_results_preview_and_limits(self):
        self.save(fields={"姓名": "甲"})
        doc = Document()
        doc.add_paragraph("{姓名}")
        before = set(self.root.iterdir())
        self.assertEqual(self.fill(b"not Word").status_code, 415)
        broken = BytesIO()
        with ZipFile(broken, "w") as archive:
            archive.writestr("[Content_Types].xml", b"bad")
            archive.writestr("word/document.xml", b"bad")
        self.assertEqual(self.fill(broken.getvalue()).status_code, 422)
        with patch.object(word_template, "MAX_BYTES", 10):
            self.assertEqual(self.fill(doc).status_code, 413)
        for raw, code in [("{", 409), ("[]", 409), ('{"mode":"fields","fields":{"x":{}}}', 409),
                          ('{"mode":"rows","rows":[null]}', 409), ('{"mode":"rows","rows":[]}', 404),
                          ('{"mode":"rows","preview_rows":[{"x":"preview"}]}', 409),
                          (json.dumps({"fields": {"姓名": "bad\x00value"}}), 409)]:
            with self.subTest(raw=raw):
                with SessionLocal() as db:
                    update_task(db, self.task, "completed", raw)
                self.assertEqual(self.fill(doc).status_code, code)
        self.save(rows=[{"姓名": "甲"}, {"姓名": "乙"}])
        with patch.object(word_template, "MAX_ROWS", 1):
            self.assertEqual(self.fill(doc).status_code, 413)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_failed_save_keeps_prior_result_and_no_temporary_files(self):
        self.save(fields={"姓名": "甲"})
        doc = Document()
        doc.add_paragraph("{姓名}")
        url = self.fill(doc).json()["download_url"]
        before = set(self.root.iterdir())
        with patch.object(word_template.os, "replace", side_effect=OSError("private path")):
            response = self.fill(doc)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("private path", response.text)
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(Document(BytesIO(self.client.get(url).content)).paragraphs[0].text, "甲")

    def test_text_row_alignment_keeps_unmapped_values_and_uses_aliases(self):
        rows, mapping = self.app.docx__align_text_rows_to_template_headers(
            [{"姓名": "甲", "数量": 0, "总金额": 102}, {"总金额": 1}], ["Name", "Qty", "金额"])
        self.assertEqual(mapping, {"Name": "姓名", "Qty": "数量"})
        self.assertEqual(rows, [{"Name": "甲", "Qty": 0, "金额": "", "总金额": 102},
                                {"Name": "", "Qty": "", "金额": "", "总金额": 1}])
