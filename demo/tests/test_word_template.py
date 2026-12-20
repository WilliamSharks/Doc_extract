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
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt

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


def add_borders(cell):
    edges = OxmlElement("w:tcBorders")
    for side in ("top", "left", "bottom", "right"):
        edge = OxmlElement(f"w:{side}")
        for attr, value in (("val", "double"), ("sz", "8"), ("color", "2468A0")):
            edge.set(qn(f"w:{attr}"), value)
        edges.append(edge)
    cell._tc.get_or_add_tcPr().append(edges)


def add_formula(cell, formula):
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), formula)
    cell.paragraphs[0]._p.append(field)


def add_complex_field(paragraph, *instructions):
    def marker(kind):
        node = OxmlElement("w:fldChar")
        node.set(qn("w:fldCharType"), kind)
        paragraph.add_run()._r.append(node)

    marker("begin")
    for instruction in instructions:
        code = OxmlElement("w:instrText")
        code.text = instruction
        paragraph.add_run()._r.append(code)
    marker("separate")
    paragraph.add_run("1")
    marker("end")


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

    def preview(self, template):
        data = template if isinstance(template, bytes) else template_bytes(template)
        return self.client.post("/autofill/preview", data={"task_ids": self.task},
                                files={"template_file": ("模板.docx", data)})

    def fill(self, template, filename="模板.docx", mapping=None):
        data = template if isinstance(template, bytes) else template_bytes(template)
        payload = {"task_id": self.task}
        if mapping is not None:
            payload["mapping"] = json.dumps(mapping)
        return self.client.post("/autofill", data=payload, files={"template_file": (filename, data)})

    def result(self, doc, mapping=None):
        response = self.fill(doc, mapping=mapping)
        self.assertEqual(response.status_code, 200, response.text)
        info = response.json()
        result = self.client.get(info["download_url"])
        result.raise_for_status()
        return Document(BytesIO(result.content)), info["fill_summary"]

    def another_task(self, **payload):
        other = self.client.post("/upload", files={"file": ("other.txt", b"other")}).json()["task_id"]
        mode = "rows" if "rows" in payload else "fields"
        self.client.post("/save", json={"task_id": other, "mode": mode, **payload}).raise_for_status()
        return other

    def batch(self, doc, ids, *, preview=False, mapping=None):
        payload = {"task_ids": ",".join(ids)}
        if mapping is not None:
            payload["mapping"] = json.dumps(mapping)
        data = doc if isinstance(doc, bytes) else template_bytes(doc)
        return self.client.post("/autofill/preview" if preview else "/autofill/batch", data=payload,
                                files={"template_file": ("批量模板.docx", data)})

    def batch_result(self, doc, ids, mapping=None):
        response = self.batch(doc, ids, mapping=mapping)
        self.assertEqual(response.status_code, 200, response.text)
        info = response.json()
        download = self.client.get(info["download_url"])
        download.raise_for_status()
        return Document(BytesIO(download.content)), info

    def assert_layout_rejected(self, doc, other, message):
        before = set(self.root.iterdir())
        ids = [self.task, other]
        for response in (self.preview(doc), self.fill(doc), self.batch(doc, ids, preview=True), self.batch(doc, ids)):
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(response.json()["detail"], message)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_multi_section_forms_and_detail_tables_rejected_before_writing(self):
        self.save(fields={"姓名": "甲"})
        other = self.another_task(fields={"姓名": "乙"})
        doc = Document()
        doc.add_paragraph("{Name}")
        doc.add_section()
        doc.add_paragraph("{姓名}")
        self.assert_layout_rejected(doc, other, word_template.SECTION_CONFLICT)
        doc = Document()
        table_with_headers(doc, "姓名")
        doc.add_section()
        doc.add_paragraph("签名")
        self.assert_layout_rejected(doc, other, word_template.SECTION_CONFLICT)

    def test_dynamic_header_fields_include_first_and_even_parts_and_split_instructions(self):
        self.save(fields={"姓名": "甲"})
        other = self.another_task(fields={"姓名": "乙"})
        doc = Document()
        doc.add_paragraph("{Name}")
        doc.sections[0].different_first_page_header_footer = True
        add_formula(doc.sections[0].first_page_footer, " DOCPROPERTY Client ")
        self.assert_layout_rejected(doc, other, word_template.HEADER_CONFLICT)
        doc = Document()
        doc.settings.odd_and_even_pages_header_footer = True
        table_with_headers(doc, "姓名")
        add_complex_field(doc.sections[0].even_page_header.paragraphs[0], " MERGE", "FIELD Customer ")
        self.assert_layout_rejected(doc, other, word_template.HEADER_CONFLICT)

    def test_shared_header_tokens_are_never_left_in_single_task_detail_tables(self):
        self.save(rows=[{"姓名": "甲"}, {"姓名": "乙"}])
        other = self.another_task(fields={"姓名": "丙"})
        doc = Document()
        table_with_headers(doc, "Name")
        header = doc.sections[0].header.paragraphs[0]
        header.add_run("负责人 ｛姓")
        header.add_run("名｝")
        self.assert_layout_rejected(doc, other, word_template.HEADER_CONFLICT)
        # A field and an ordinary token in the same paragraph cannot be
        # rewritten independently without risking the field.
        self.save(fields={"姓名": "甲"})
        add_complex_field(header, " PAGE ")
        self.assert_layout_rejected(doc, other, word_template.HEADER_CONFLICT)

    def test_header_footer_parts_are_filled_once_and_preserve_separate_page_fields(self):
        self.save(fields={"姓名": "甲{Qty}", "数量": 0, "地址": "北京\r\n西城"})
        doc = Document()
        doc.add_paragraph("固定正文")
        section = doc.sections[0]
        section.different_first_page_header_footer = True
        doc.settings.odd_and_even_pages_header_footer = True
        for prefix in ("", "first_page_", "even_page_"):
            header = getattr(section, prefix + "header")
            header.paragraphs[0].add_run("｛姓").bold = True
            header.paragraphs[0].add_run("名｝ $" + "{Qty}").italic = True
            footer = getattr(section, prefix + "footer")
            add_complex_field(footer.paragraphs[0], " PA", "GE ")
            footer.add_table(1, 1, Inches(4)).cell(0, 0).text = "地址 {{地址}}"
        # A package can have two relationships pointing at one physical part.
        doc.part.rels.add_relationship(RT.HEADER, section.header.part, "rId999")
        self.assertEqual({t["target"] for t in self.preview(doc).json()["targets"]}, {"姓名", "Qty", "地址"})
        result, info = self.result(doc)
        self.assertEqual(info["written_rows"], 1)
        self.assertEqual(result.paragraphs[0].text, "固定正文")
        for prefix in ("", "first_page_", "even_page_"):
            header = getattr(result.sections[0], prefix + "header").paragraphs[0]
            self.assertEqual([r.text for r in header.runs], ["甲{Qty}", " 0"])
            self.assertTrue(header.runs[0].bold)
            self.assertTrue(header.runs[1].italic)
            footer = getattr(result.sections[0], prefix + "footer")
            self.assertEqual(footer.tables[0].cell(0, 0).text, "地址 北京\n西城")
            self.assertEqual(footer.paragraphs[0]._p.xpath(".//w:instrText/text()"), [" PA", "GE "])

    def test_header_token_crossing_a_break_or_hidden_in_a_field_cache_is_rejected(self):
        self.save(fields={"姓名": "甲"})
        other = self.another_task(fields={"姓名": "乙"})
        doc = Document()
        doc.add_paragraph("{Name}")
        header = doc.sections[0].header
        p = header.paragraphs[0]
        p.add_run("{姓").add_break(WD_BREAK.PAGE)
        p.add_run("名}")
        self.assert_layout_rejected(doc, other, word_template.HEADER_CONFLICT)
        p.clear()
        add_complex_field(p, " PAGE ")
        end = p.runs[-1]._r
        header.add_paragraph("{Name}")
        header.add_paragraph()._p.append(end)
        self.assert_layout_rejected(doc, other, word_template.HEADER_CONFLICT)

    def test_page_number_fields_and_static_headers_survive_repeated_forms(self):
        self.save(fields={"姓名": "甲"})
        other = self.another_task(fields={"姓名": "乙"})
        doc = Document()
        doc.add_paragraph("{Name}")
        doc.sections[0].header.paragraphs[0].text = "固定页眉"
        footer = doc.sections[0].footer
        add_formula(footer, " PAGE ")
        add_complex_field(footer.paragraphs[0], " NUM", "PAGES \\* MERGEFORMAT ")
        self.assertEqual(self.preview(doc).status_code, 200)
        output, _ = self.result(doc)
        repeated, _ = self.batch_result(doc, [self.task, other])
        for result in (output, repeated):
            self.assertEqual(result.sections[0].header.paragraphs[0].text, "固定页眉")
            xml = result.sections[0].footer.paragraphs[0]._p.xml
            self.assertIn('w:instr=" PAGE "', xml)
            self.assertIn("PAGES \\* MERGEFORMAT", xml)
        self.assertEqual([p.text for p in repeated.paragraphs if p.text], ["甲", "乙"])

    def test_single_task_mixed_body_and_summary_placeholders_cannot_be_silently_skipped(self):
        self.save(rows=[{"姓名": "甲"}, {"姓名": "乙"}])
        other = self.another_task(fields={"姓名": "丙"})
        doc = Document()
        doc.add_paragraph("负责人 {Name}")
        table_with_headers(doc, "姓名")
        self.assert_layout_rejected(doc, other, word_template.LAYOUT_CONFLICT)
        doc = Document()
        table = table_with_headers(doc, "姓名", rows=3)
        table.cell(1, 0).text = "{Name}"
        table.cell(2, 0).text = "注：签名 {Name}"
        self.assert_layout_rejected(doc, other, word_template.LAYOUT_CONFLICT)

    def test_single_record_form_can_have_multiple_label_value_tables(self):
        self.save(fields={"姓名": "甲", "数量": 0})
        doc = Document()
        for label, marker in (("成员", "{Name}"), ("数量", "{Qty}")):
            table = doc.add_table(rows=1, cols=2)
            table.cell(0, 0).text = label
            table.cell(0, 1).text = marker
        self.assertEqual(self.preview(doc).status_code, 200)
        result, _ = self.result(doc)
        self.assertEqual([table.cell(0, 1).text for table in result.tables], ["甲", "0"])

    def test_unwritable_body_control_does_not_produce_partially_filled_forms(self):
        self.save(fields={"姓名": "甲", "数量": 1})
        other = self.another_task(fields={"姓名": "乙", "数量": 2})
        doc = Document()
        doc.add_paragraph("{Name}")
        p = doc.add_paragraph()
        control = OxmlElement("w:sdt")
        content = OxmlElement("w:sdtContent")
        content.append(p.add_run("{Qty}")._r)
        control.append(content)
        p._p.append(control)
        self.assert_layout_rejected(doc, other, word_template.LAYOUT_CONFLICT)

    def test_unsafe_detail_row_expansion_never_returns_first_record_as_success(self):
        self.save(rows=[{"姓名": "甲"}, {"姓名": "乙"}])
        other = self.another_task(fields={"姓名": "丙"})
        doc = Document()
        table = table_with_headers(doc, "Name")
        p = table.cell(1, 0).paragraphs[0]._p
        for kind in ("bookmarkStart", "bookmarkEnd"):
            node = OxmlElement("w:" + kind)
            node.set(qn("w:id"), "1")
            if kind == "bookmarkStart":
                node.set(qn("w:name"), "record")
            p.append(node)
        before = set(self.root.iterdir())
        for response in (self.fill(doc), self.batch(doc, [self.task, other])):
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["detail"], word_template.ROW_REPEAT_CONFLICT)
        self.assertEqual(set(self.root.iterdir()), before)
        table.add_row()
        table.add_row()
        result, info = self.batch_result(doc, [self.task, other])
        self.assertEqual([row.cells[0].text for row in result.tables[0].rows[1:]], ["甲", "乙", "丙"])
        self.assertEqual(len(result.element.xpath(".//w:bookmarkStart")), 1)
        self.assertEqual(info["fill_summary"]["written_rows"], 3)

    def test_batch_detail_preview_matches_mixed_records_and_reports_exact_skips(self):
        self.save(rows=[{"姓名": "甲", "数量": 0}, None, {"姓名": "乙", "数量": 1}])
        other = self.another_task(fields={"Name": {"value": "丙"}, "Qty": False})
        unrelated = self.another_task(fields={"无关": "不可出现在预览中"})
        ids = [self.task, "unknown", unrelated, other]
        doc = Document()
        table = table_with_headers(doc, "Name", "Qty", "公式", rows=3)
        table.cell(1, 0).paragraphs[0].add_run().bold = True
        add_formula(table.cell(1, 2), "=SUM(LEFT)")
        table.cell(2, 0).merge(table.cell(2, 1)).text = "合计"
        add_formula(table.cell(2, 2), "=SUM(ABOVE)")

        before = set(self.root.iterdir())
        preview = self.batch(doc, ids, preview=True)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["format"], "docx")
        self.assertEqual(preview.json()["skipped_tasks"], 1)
        self.assertNotIn("不可出现在预览中", preview.text)
        self.assertEqual([(t["target"], t["status"]) for t in preview.json()["targets"]],
                         [("Name", "mixed"), ("Qty", "mixed")])
        self.assertEqual(set(self.root.iterdir()), before)
        result, info = self.batch_result(doc, ids)
        self.assertEqual(info["export_summary"]["exported"], 2)
        self.assertEqual(info["export_summary"]["items"],
                         [{"index": 2, "reason": "missing"}, {"index": 3, "reason": "template_mismatch"}])
        self.assertEqual(info["fill_summary"]["written_rows"], 3)
        self.assertEqual(info["fill_summary"]["skipped_rows"], 2)
        table = result.tables[0]
        self.assertEqual([[c.text for c in r.cells] for r in table.rows[1:4]],
                         [["甲", "0", ""], ["乙", "1", ""], ["丙", "False", ""]])
        for i in (1, 2, 3):
            self.assertTrue(table.cell(i, 0).paragraphs[0].runs[0].bold)
            self.assertIn("SUM(LEFT)", table.cell(i, 2)._tc.xml)
        self.assertEqual(table.cell(4, 0).text, "合计")
        self.assertIn("SUM(ABOVE)", table.cell(4, 2)._tc.xml)

    def test_batch_repeats_forms_on_separate_pages_without_sharing_prior_values(self):
        self.save(fields={"来访者": "甲", "数量": 0, "开票": False})
        other = self.another_task(rows=[{"来访者": "乙"}, {"来访者": "丙", "数量": 3}])
        unrelated = self.another_task(fields={"其他": "不产生空页"})
        ids = [self.task, unrelated, other]
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "登记处"
        p = doc.add_paragraph()
        p.add_run("{{ 姓").bold = True
        p.add_run("名 }} / {开票}").italic = True
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "计数"
        table.cell(0, 1).paragraphs[0].add_run("{Qty}").underline = True
        data = self.batch(doc, ids, preview=True).json()
        self.assertEqual([item["target"] for item in data["targets"]], ["姓名", "开票", "Qty"])

        result, info = self.batch_result(doc, ids, {"姓名": "来访者", "开票": ""})
        self.assertEqual(result.sections[0].header.paragraphs[0].text, "登记处")
        self.assertEqual(len(result.sections), 1)
        self.assertEqual(len(result.element.xpath('.//w:br[@w:type="page"]')), 2)
        forms = [p for p in result.paragraphs if p.text]
        self.assertEqual([p.text for p in forms], ["甲 / {开票}", "乙 / {开票}", "丙 / {开票}"])
        self.assertTrue(all(p.runs[0].bold and p.runs[1].italic for p in forms))
        self.assertEqual([t.cell(0, 1).text for t in result.tables], ["0", "{Qty}", "3"])
        self.assertTrue(all(t.cell(0, 1).paragraphs[0].runs[0].underline for t in result.tables))
        self.assertEqual(info["export_summary"]["items"], [{"index": 2, "reason": "template_mismatch"}])
        self.assertEqual(info["fill_summary"]["written_rows"], 3)
        self.assertEqual(info["fill_summary"]["skipped_rows"], 1)
        self.assertEqual(info["fill_summary"]["incomplete_rows"], 1)
        self.assertEqual(info["fill_summary"]["missing_fields"], [])

    def test_batch_preview_keeps_form_repetition_for_one_remaining_successful_task(self):
        self.save(rows=[{"Name": "A"}, {"Name": "B"}])
        doc = Document()
        doc.add_paragraph("Hello {Name}")
        preview = self.client.post("/autofill/preview", data={"batch": "true", "task_ids": self.task},
                                   files={"template_file": ("letter.docx", template_bytes(doc))})
        preview.raise_for_status()
        self.assertEqual(preview.json()["targets"][0]["source"], "Name")
        output, info = self.batch_result(doc, [self.task])
        self.assertEqual([para.text for para in output.paragraphs if para.text], ["Hello A", "Hello B"])
        self.assertEqual(info["fill_summary"]["written_rows"], 2)

    def test_batch_zero_match_custom_retry_and_placeholder_details(self):
        self.save(fields={"源列": "甲", "X": 0})
        other = self.another_task(fields={"源列": "乙", "X": 2})
        ids = [self.task, other]
        doc = Document()
        table = table_with_headers(doc, "成员", "数量")
        table.cell(1, 1).text = "{数目}件"
        before = set(self.root.iterdir())
        info = self.batch(doc, ids, preview=True).json()
        self.assertEqual([t["target"] for t in info["targets"]], ["成员", "数目"])
        self.assertEqual(self.batch(doc, ids).status_code, 400)
        self.assertEqual(self.batch(doc, ids, mapping={"不存在": "X"}).status_code, 400)
        self.assertEqual(set(self.root.iterdir()), before)
        mapping = {"成员": "源列", "数目": "X"}
        result, info = self.batch_result(doc, ids, mapping)
        self.assertEqual(len(result.tables), 1)
        self.assertEqual([[c.text for c in row.cells] for row in result.tables[0].rows[1:]],
                         [["甲", "0件"], ["乙", "2件"]])
        before = set(self.root.iterdir())
        with patch.object(word_template.os, "replace", side_effect=OSError("secret path")):
            failed = self.batch(doc, ids, mapping=mapping)
        self.assertEqual(failed.status_code, 500)
        self.assertNotIn("secret path", failed.text)
        self.assertEqual(set(self.root.iterdir()), before)
        retry, new_info = self.batch_result(doc, ids, mapping)
        self.assertNotEqual(new_info["download_url"], info["download_url"])
        self.assertEqual(retry.tables[0].cell(2, 1).text, "2件")
        self.assertEqual(self.client.get(info["download_url"]).status_code, 200)

    def test_batch_grouped_identity_writes_report_the_correct_task_after_reordering(self):
        self.save(rows=[{"城市": "北京市", "姓名": "甲", "数量": 5}])
        unmatched = self.another_task(fields={"城市": "上海市", "姓名": "丙", "数量": 9})
        second = self.another_task(fields={"城市": "上海市", "姓名": "乙", "数量": 2})
        doc = Document()
        for city, name in (("上海市", "乙"), ("北京市", "甲")):
            doc.add_paragraph(city)
            table = table_with_headers(doc, "Name", "Qty")
            table.cell(1, 0).text = name
        result, info = self.batch_result(doc, [self.task, unmatched, second])
        self.assertEqual([table.cell(1, 1).text for table in result.tables], ["2", "5"])
        self.assertEqual(info["export_summary"]["items"], [{"index": 2, "reason": "template_mismatch"}])
        self.assertEqual(info["fill_summary"]["skipped_rows"], 1)

    def test_batch_refuses_unsafe_forms_preview_only_and_aggregate_limits_before_writing(self):
        self.save(fields={"姓名": "甲"})
        other = self.another_task(fields={"姓名": "乙"})
        ids = [self.task, other]
        doc = Document()
        doc.add_paragraph("{Name}")
        doc.sections[0].header.paragraphs[0].text = "{姓名}"
        before = set(self.root.iterdir())
        for preview in (True, False):
            response = self.batch(doc, ids, preview=preview)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["detail"], word_template.HEADER_CONFLICT)
            self.assertEqual(self.batch(b"bad", ids, preview=preview).status_code, 415)
            with patch.object(word_template, "MAX_ROWS", 1):
                self.assertEqual(self.batch(doc, ids, preview=preview).status_code, 413)
        with SessionLocal() as db:
            update_task(db, other, "parsed", '{"mode":"rows","preview_rows":[{"x":1}]}')
        for preview in (True, False):
            self.assertEqual(self.batch(doc, ids, preview=preview).status_code, 409)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_batch_never_repeats_ambiguous_or_mixed_detail_tables_as_forms(self):
        self.save(fields={"姓名": "甲"})
        ids = [self.task, self.another_task(fields={"姓名": "乙"})]
        before = set(self.root.iterdir())
        for ambiguous in (False, True):
            doc = Document()
            table_with_headers(doc, "姓名").cell(1, 0).text = "{Name}"
            if ambiguous:
                table_with_headers(doc, "姓名").cell(1, 0).text = "{Name}"
            else:
                # Equal placeholder names in different locations are still
                # separate destinations with different repetition semantics.
                doc.add_paragraph("负责人 {Name}")
            for preview in (True, False):
                response = self.batch(doc, ids, preview=preview)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["detail"], word_template.LAYOUT_CONFLICT)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_preview_form_and_override_split_tokens_without_writing_preview_or_values(self):
        self.save(fields={"原始抬头": {"value": "机密公司"}, "姓名": "隐藏姓名", "数量": 0, "签字标记": False})
        doc = Document()
        p = doc.add_paragraph()
        p.add_run("{{ 抬").bold = True
        p.add_run("头 }} {Name}，{Qty}件").italic = True
        doc.sections[0].header.paragraphs[0].text = "｛签字｝"
        doc.add_paragraph("={不允许修改}")
        before = set(self.root.iterdir())
        response = self.preview(doc)
        self.assertEqual(response.status_code, 200, response.text)
        info = response.json()
        self.assertEqual(info["format"], "docx")
        self.assertEqual(info["sources"], ["原始抬头", "姓名", "数量", "签字标记"])
        self.assertEqual([(item["target"], item["source"]) for item in info["targets"]],
                         [("抬头", ""), ("Name", "姓名"), ("Qty", "数量"), ("签字", "")])
        self.assertNotIn("机密公司", response.text)
        self.assertNotIn("隐藏姓名", response.text)
        self.assertEqual(set(self.root.iterdir()), before)
        result, summary = self.result(doc, {"抬头": "原始抬头", "Name": "", "签字": "签字标记"})
        self.assertEqual(result.paragraphs[0].text, "机密公司 {Name}，0件")
        self.assertTrue(result.paragraphs[0].runs[0].bold)
        self.assertTrue(result.paragraphs[0].runs[1].italic)
        self.assertEqual(result.sections[0].header.paragraphs[0].text, "False")
        self.assertEqual(summary["missing_fields"], [])
        self.assertEqual(summary["incomplete_rows"], 0)
        # Neither the task nor the original template is changed by the override.
        self.assertEqual(self.preview(doc).json(), info)

    def test_repeated_placeholder_aliases_share_only_automatic_sources(self):
        self.save(fields={"姓名": "甲", "来访原因": "参观"})
        doc = Document()
        doc.add_paragraph("{Name} / {姓名} / {事由}")
        info = self.preview(doc).json()
        self.assertEqual([item["source"] for item in info["targets"]], ["姓名", "姓名", ""])
        filled, _ = self.result(doc, {"事由": "来访原因"})
        self.assertEqual(filled.paragraphs[0].text, "甲 / 甲 / 参观")
        filled, _ = self.result(doc, {"Name": "姓名"})
        self.assertEqual(filled.paragraphs[0].text, "甲 / {姓名} / {事由}")
        self.assertEqual(self.fill(doc, mapping={"Name": "姓名", "事由": "姓名"}).status_code, 400)
        self.assertEqual(self.fill(doc, mapping={"Name": "不存在的来源"}).status_code, 400)

    def test_embedded_form_keeps_legacy_upload_contract_and_accepts_mapping_json(self):
        self.save(fields={"姓名": "甲", "来访原因": "参观"})
        doc = Document()
        doc.add_paragraph("{Name} / {事由}")
        with api_client(self.app.docx_app) as client:
            for extra, expected in (({}, "甲 / {事由}"),
                                    ({"mapping": json.dumps({"事由": "来访原因"})}, "甲 / 参观")):
                response = client.post("/autofill", data={"task_id": self.task, **extra},
                                       files={"template_file": ("template.docx", template_bytes(doc))})
                self.assertEqual(response.status_code, 200, response.text)
                result = self.client.get(response.json()["download_url"])
                self.assertEqual(Document(BytesIO(result.content)).paragraphs[0].text, expected)

    def test_preview_unrelated_multilevel_headers_and_fill_explicitly(self):
        self.save(rows=[{"源名称": "甲", "X": 0, "Y": 7}, {"源名称": "乙", "X": 8, "Y": False}])
        doc = Document()
        table = doc.add_table(rows=4, cols=4)
        table.cell(0, 0).merge(table.cell(1, 0)).text = "对象"
        table.cell(0, 1).merge(table.cell(0, 2)).text = "当期"
        table.cell(1, 1).text = "支出"
        table.cell(1, 2).text = "收入"
        table.cell(0, 3).merge(table.cell(1, 3)).text = "固定公式"
        add_formula(table.cell(2, 3), "=SUM(LEFT)")
        table.cell(3, 0).merge(table.cell(3, 3)).text = "合计"
        info = self.preview(doc).json()
        self.assertEqual([item["target"] for item in info["targets"]], ["对象", "当期 / 支出", "当期 / 收入"])
        self.assertEqual({item["status"] for item in info["targets"]}, {"unmatched"})
        self.assertEqual(self.fill(doc).status_code, 400)
        result, summary = self.result(doc, {"对象": "源名称", "当期 / 收入": "X", "当期 / 支出": "Y"})
        rows = result.tables[0].rows
        self.assertEqual([[c.text for c in r.cells] for r in rows[2:4]],
                         [["甲", "7", "0", ""], ["乙", "False", "8", ""]])
        self.assertIn("=SUM(LEFT)", rows[3].cells[3]._tc.xml)
        self.assertEqual(rows[4].cells[0].text, "合计")
        self.assertEqual(summary["written_rows"], 2)

    def test_preview_detail_placeholders_override_column_titles_and_skip_automatic(self):
        self.save(rows=[{"姓名": "甲", "项目": "A", "数量": 2}, {"姓名": "乙", "项目": "B", "数量": 3}])
        doc = Document()
        table = table_with_headers(doc, "Name", "活动名称", "Qty")
        p = table.cell(1, 1).paragraphs[0]
        p.add_run("项目 {活")
        p.add_run("动}").bold = True
        info = self.preview(doc).json()
        self.assertEqual([item["target"] for item in info["targets"]], ["Name", "活动", "Qty"])
        result, summary = self.result(doc, {"活动": "项目", "Qty": ""})
        self.assertEqual([[c.text for c in r.cells] for r in result.tables[0].rows[1:]],
                         [["甲", "项目 A", ""], ["乙", "项目 B", ""]])
        self.assertEqual(summary["missing_fields"], [])
        self.assertEqual(summary["incomplete_rows"], 0)

    def test_preview_preserves_prefilled_identity_rows_and_rejects_unrelated_data_targets(self):
        self.save(rows=[{"编号": "乙", "甲": 0}, {"编号": "甲", "甲": 1}])
        doc = Document()
        table = table_with_headers(doc, "成员", "测量", rows=3)
        table.cell(1, 0).text = "甲"
        table.cell(2, 0).text = "乙"
        info = self.preview(doc).json()
        self.assertEqual([item["target"] for item in info["targets"]], ["成员", "测量"])
        self.assertEqual(self.fill(doc, mapping={"甲": "编号"}).status_code, 400)
        result, summary = self.result(doc, {"成员": "编号", "测量": "甲"})
        self.assertEqual([[c.text for c in r.cells] for r in result.tables[0].rows[1:]],
                         [["甲", "1"], ["乙", "0"]])
        self.assertEqual(summary["written_rows"], 2)

    def test_preview_does_not_promote_detail_values_below_a_sparse_heading(self):
        self.save(rows=[{"姓名": "甲", "数量": 3}])
        doc = Document()
        table = table_with_headers(doc, "人员", "")
        table.cell(1, 0).text = "姓名"
        table.cell(1, 1).text = "模板内已有的个人信息"
        response = self.preview(doc)
        self.assertNotIn("模板内已有的个人信息", response.text)
        self.assertEqual([item["target"] for item in response.json()["targets"]], ["人员"])
        self.assertEqual(self.fill(doc).status_code, 400)

    def test_preview_rejects_ambiguous_tables_and_validates_result_and_file(self):
        self.save(rows=[{"姓名": "甲", "数量": 1}])
        before = set(self.root.iterdir())
        doc = Document()
        table_with_headers(doc, "目标一", "目标二")
        table_with_headers(doc, "目标三", "目标四")
        response = self.preview(doc)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], word_template.LAYOUT_CONFLICT)
        self.assertEqual(self.fill(doc, mapping={"目标三": "数量"}).status_code, 400)
        self.assertEqual(self.preview(b"not a document").status_code, 415)
        doc = Document()
        table_with_headers(doc, "重复", "重复")
        self.assertEqual(self.preview(doc).status_code, 400)
        with SessionLocal() as db:
            update_task(db, self.task, "completed", '{"mode":"rows","preview_rows":[{"x":1}]}')
        self.assertEqual(self.preview(doc).status_code, 409)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_manual_city_bindings_cannot_redirect_groups(self):
        self.save(rows=[{"城市": "上海市", "代号": "甲"}, {"城市": "北京市", "代号": "乙"}])
        doc = Document()
        for city in ("北京市", "上海市"):
            doc.add_paragraph(city)
            table_with_headers(doc, "城市", "代码")
        info = self.preview(doc).json()
        self.assertEqual([item["target"] for item in info["targets"]], ["城市", "代码"])
        result, _ = self.result(doc, {"城市": "", "代码": "代号"})
        self.assertEqual([[c.text for c in t.rows[1].cells] for t in result.tables], [["", "乙"], ["", "甲"]])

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

    def test_adjacent_tokens_in_multiple_text_nodes_preserve_breaks_symbols_and_literal_values(self):
        self.save(fields={"姓名": "张{数量}", "数量": 0, "地址": "首行\r\n次行\r\n\r\n尾行\r末\t列", "开票": False})
        doc = Document()
        p = doc.add_paragraph()
        p.add_run("【{{姓").bold = True
        middle = p.add_run("名}}$" + "{数")
        middle.italic = True
        middle.add_text("量} / {姓名}{数量} ")
        middle.add_break(WD_BREAK.PAGE)
        symbol = OxmlElement("w:sym")
        symbol.set(qn("w:font"), "Symbol")
        symbol.set(qn("w:char"), "F0B7")
        middle._r.append(symbol)
        middle.add_text("｛地")
        p.add_run("址｝】{开票}。").underline = True
        result, summary = self.result(doc)
        p = result.paragraphs[0]
        self.assertEqual([r.text for r in p.runs], ["【张{数量}", "0 / 张{数量}0 首行\n次行\n\n尾行\n末\t列", "】False。"])
        self.assertEqual(summary["missing_fields"], [])
        self.assertTrue(p.runs[0].bold and p.runs[1].italic and p.runs[2].underline)
        self.assertEqual(p._p.xpath(".//w:br/@w:type"), ["page"])
        self.assertEqual(len(p._p.xpath(".//w:br[not(@w:type)]")), 4)
        self.assertEqual(len(p._p.xpath(".//w:tab")), 1)
        self.assertEqual(p._p.xpath(".//w:sym/@w:char"), ["F0B7"])
        self.assertEqual(p.runs[1]._r.xpath("./w:t")[1].get(qn("xml:space")), "preserve")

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

    def test_long_chinese_rows_keep_grid_styling_and_expand_only_where_needed(self):
        long_text = "中文长文本，保留标点与原有空格。 " * 260
        lines = "第一行\r\n 第二行\r\n\r\n第三行\r结尾\t附注"
        self.save(rows=[{"姓名": "甲", "内容": "短文"}, {"姓名": "乙", "内容": long_text}])
        other = self.another_task(fields={"姓名": "丙", "内容": lines})
        doc = Document()
        table = table_with_headers(doc, "Name", "内容", rows=3)
        table.style = "Table Grid"
        row = table.rows[1]
        row.height = Pt(18)
        row.height_rule = WD_ROW_HEIGHT_RULE.EXACTLY
        cell = row.cells[1]
        cell.width = Inches(3)
        add_borders(cell)
        props = cell._tc.get_or_add_tcPr()
        shade = OxmlElement("w:shd")
        shade.set(qn("w:fill"), "DDEEFF")
        props.extend([shade, OxmlElement("w:noWrap"), OxmlElement("w:tcFitText")])
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        p._p.set(qn("w14:paraId"), "0099AAEE")
        p._p.set(qn("w14:textId"), "11335577")
        p.add_run()
        styled = p.add_run()
        styled.bold = True
        styled.font.size = Pt(12)
        styled._r.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "宋体")
        table.cell(2, 0).text = "合计"
        add_formula(table.cell(2, 1), "=SUM(ABOVE)")
        result, info = self.batch_result(doc, [self.task, other])
        table = result.tables[0]
        self.assertEqual(info["fill_summary"]["written_rows"], 3)
        self.assertEqual(table.style.name, "Table Grid")
        for i, expected in enumerate(("短文", long_text, "第一行\n 第二行\n\n第三行\n结尾\t附注"), 1):
            row = table.rows[i]
            cell = row.cells[1]
            self.assertEqual(cell.text, expected)
            self.assertEqual(cell.width, Inches(3))
            self.assertEqual(cell.vertical_alignment, WD_CELL_VERTICAL_ALIGNMENT.CENTER)
            self.assertEqual(cell._tc.xpath("./w:tcPr/w:tcBorders/*/@w:color"), ["2468A0"] * 4)
            self.assertEqual(cell._tc.xpath("./w:tcPr/w:shd/@w:fill"), ["DDEEFF"])
            self.assertEqual(row.height, Pt(18))
            rule = WD_ROW_HEIGHT_RULE.EXACTLY if i == 1 else WD_ROW_HEIGHT_RULE.AT_LEAST
            self.assertEqual(row.height_rule, rule)
            for prop in ("noWrap", "tcFitText"):
                self.assertEqual(cell._tc.xpath(f"./w:tcPr/w:{prop}/@w:val"), [] if i == 1 else ["0"])
            paragraph = cell.paragraphs[0]
            self.assertEqual(paragraph.alignment, WD_ALIGN_PARAGRAPH.RIGHT)
            run = next(r for r in paragraph.runs if r.text)
            self.assertTrue(run.bold)
            self.assertEqual(run.font.size, Pt(12))
            self.assertEqual(run._r.xpath("./w:rPr/w:rFonts/@w:eastAsia"), ["宋体"])
        self.assertEqual(table._tbl.xpath(".//w:p/@w14:paraId"), ["0099AAEE"])
        self.assertEqual(table._tbl.xpath(".//w:p/@w14:textId"), ["11335577"])
        self.assertEqual(table.rows[4].cells[0].text, "合计")
        self.assertIn("=SUM(ABOVE)", table.rows[4].cells[1]._tc.xml)

    def test_spacer_after_placeholder_row_does_not_consume_partial_records(self):
        self.save(rows=[{"姓名": name, "数量": qty} for qty, name in enumerate("甲乙丙")])
        doc = Document()
        table = table_with_headers(doc, "成员", "Qty", rows=4)
        name = table.cell(1, 0)
        add_borders(name)
        name.paragraphs[0].add_run("客户：{Na").bold = True
        name.paragraphs[0].add_run("me}")
        table.rows[2].height = Pt(8)
        table.cell(3, 0).text = "合计"
        result, summary = self.result(doc)
        rows = result.tables[0].rows
        self.assertEqual(summary["written_rows"], 3)
        self.assertEqual([[c.text for c in row.cells] for row in rows[1:]], [
            ["客户：甲", "0"], ["客户：乙", "1"], ["客户：丙", "2"], ["", ""], ["合计", ""]])
        for row in rows[1:4]:
            self.assertTrue(row.cells[0].paragraphs[0].runs[0].bold)
            self.assertEqual(row.cells[0]._tc.xpath("./w:tcPr/w:tcBorders/*/@w:sz"), ["8"] * 4)
        self.assertEqual(rows[4].height, Pt(8))

    def test_no_blank_prototype_inherits_unambiguous_borders_without_repeating_header(self):
        self.save(rows=[{"姓名": "甲", "数量": 2}, {"姓名": "乙", "数量": 3}])
        doc = Document()
        table = table_with_headers(doc, "Name", "Qty")
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for cell in table.rows[0].cells:
            add_borders(cell)
            cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
        table.cell(1, 0).text = "总计"
        add_formula(table.cell(1, 1), "=SUM(ABOVE)")
        result, _ = self.result(doc)
        table = result.tables[0]
        self.assertEqual(len(table._tbl.xpath(".//w:tblHeader")), 1)
        self.assertEqual([[c.text for c in r.cells] for r in table.rows[1:]], [["甲", "2"], ["乙", "3"], ["总计", ""]])
        for row in table.rows[1:3]:
            for cell in row.cells:
                self.assertEqual(cell._tc.xpath("./w:tcPr/w:tcBorders/*/@w:val"), ["double"] * 4)
                self.assertEqual(cell.paragraphs[0].alignment, WD_ALIGN_PARAGRAPH.CENTER)

    def test_split_literal_formula_reference_cannot_be_repeated(self):
        self.save(rows=[{"姓名": "甲"}, {"姓名": "乙"}])
        doc = Document()
        table = table_with_headers(doc, "姓名", "金额")
        p = table.cell(1, 1).paragraphs[0]
        p.add_run("=B")
        p.add_run("2*10").bold = True
        before = set(self.root.iterdir())
        response = self.fill(doc)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"], word_template.FORMULA_CONFLICT)
        self.assertEqual(set(self.root.iterdir()), before)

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
