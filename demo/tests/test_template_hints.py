"""Offline tests for field guidance before a source document is parsed."""

from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from fastapi import HTTPException

from backend import word_template
from backend.template_hints import template_hint, word_template_headers


def headers(document):
    stream = BytesIO()
    document.save(stream)
    return word_template_headers(stream)


def table_with_headers(document, *labels):
    table = document.add_table(rows=2, cols=len(labels))
    for cell, label in zip(table.rows[0].cells, labels):
        cell.text = label
    return table


class WordTemplateHintTests(unittest.TestCase):
    def test_form_fields_span_runs_nested_tables_and_shared_parts(self):
        doc = Document()
        p = doc.add_paragraph("联系人 ")
        p.add_run("{{ 姓").bold = True
        p.add_run("名 }} 和 ${部门}，｛姓名｝")
        outer = doc.add_table(rows=1, cols=1)
        inner = outer.cell(0, 0).add_table(rows=1, cols=1)
        inner.cell(0, 0).text = "{地址}"
        doc.sections[0].first_page_header.paragraphs[0].text = "{单号}"
        doc.sections[0].even_page_footer.paragraphs[0].text = "{日期} {部门}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "收件单.docx"
            doc.save(path)
            original = path.read_bytes()
            self.assertEqual(word_template_headers(path), ["姓名", "部门", "地址", "单号", "日期"])
            self.assertEqual(path.read_bytes(), original)

    def test_label_value_form_keeps_every_token_without_static_labels(self):
        doc = Document()
        for name, token in [("成员", "{Name}"), ("件数", "{Qty}")]:
            table = doc.add_table(rows=2, cols=2)
            table.cell(0, 0).text = name
            table.cell(0, 1).text = token
            table.cell(1, 1).text = "{编号}"
        self.assertEqual(headers(doc), ["Name", "编号", "Qty"])

    def test_detail_tokens_override_only_their_column_and_keep_physical_order(self):
        doc = Document()
        table = table_with_headers(doc, "Name", "说明", "Qty", "合计")
        p = table.cell(1, 1).paragraphs[0]
        p.add_run("项目 {活").italic = True
        p.add_run("动} · {{备注}}")
        table.cell(1, 3).text = "=SUM(LEFT)"
        self.assertEqual(headers(doc), ["Name", "活动", "备注", "Qty"])

    def test_grouped_headings_skip_protected_columns_and_total_labels(self):
        doc = Document()
        table = doc.add_table(rows=4, cols=4)
        table.cell(0, 0).merge(table.cell(1, 0)).text = "项目"
        table.cell(0, 1).merge(table.cell(0, 2)).text = "当期"
        table.cell(1, 1).text = "收入"
        table.cell(1, 2).text = "支出"
        table.cell(0, 3).merge(table.cell(1, 3)).text = "利润"
        formula = OxmlElement("w:fldSimple")
        formula.set(qn("w:instr"), "=SUM(LEFT)")
        table.cell(2, 3).paragraphs[0]._p.append(formula)
        table.cell(3, 0).merge(table.cell(3, 3)).text = "总计"
        self.assertEqual(headers(doc), ["项目", "当期 / 收入", "当期 / 支出"])

    def test_grouped_tables_skip_duplicate_labels_and_prefilled_values(self):
        doc = Document()
        doc.add_paragraph("上海市")
        table = table_with_headers(doc, "姓名", "金额", "金额", "数量")
        table.cell(1, 0).text = "张三"
        doc.add_paragraph("杭州市")
        table_with_headers(doc, "数量", "姓名", "部门")
        self.assertEqual(headers(doc), ["姓名", "数量", "部门"])

    def test_sparse_heading_never_promotes_populated_rows(self):
        doc = Document()
        table = table_with_headers(doc, "人员", "")
        table.cell(1, 0).text = "姓名"
        table.cell(1, 1).text = "模板中的个人信息"
        self.assertEqual(headers(doc), ["人员"])

    def test_plain_style_or_unsupported_layout_provides_no_guidance(self):
        doc = Document()
        doc.add_paragraph("样式示范")
        self.assertEqual(headers(doc), [])
        doc.add_paragraph("{姓名}")
        doc.add_section()
        self.assertEqual(headers(doc), [])

    def test_bad_and_oversized_documents_retain_safe_reader_errors(self):
        with self.assertRaises(HTTPException) as raised:
            word_template_headers(BytesIO(b"invalid"))
        self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(raised.exception.detail, word_template.UNREADABLE)
        with patch.object(word_template, "MAX_BYTES", 10), self.assertRaises(HTTPException) as raised:
            headers(Document())
        self.assertEqual(raised.exception.status_code, 413)


class TemplateHintTests(unittest.TestCase):
    def test_no_headers_leave_the_prompt_unchanged(self):
        for values in (None, [], [None, "  "]):
            self.assertEqual(template_hint(values), "")

    def test_guidance_preserves_names_and_filters_without_adding_sample_values(self):
        names = ["日期", '区域 "A"\n金额（元）', "数量"]
        hint = template_hint([" 日期 ", names[1], "日期", None, "", "数量"])
        self.assertIn(json.dumps(names, ensure_ascii=False), hint)
        for instruction in ("原名", "筛选", "不得截断", "禁止跨行", "禁止编造", "空字符串"):
            self.assertIn(instruction, hint)


if __name__ == "__main__":
    unittest.main()
