"""Generated Word stories exercise nested grids and the read-only final view."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Inches
from openpyxl import Workbook, load_workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend.layout import capture
from backend.parser import DocumentReadError, MAX_WORD_TABLE_DEPTH, WordLayout, extract_all_text, read_docx_file


def wrapped(element, tag):
    change = OxmlElement("w:" + tag)
    element.addprevious(change)
    change.append(element)


def revised_document():
    doc = Document()
    paragraph = doc.add_paragraph("Before:")
    doc.add_comment(paragraph.runs[0], text="private-note", author="private-author")
    wrapped(paragraph.add_run("private-old")._r, "del")
    wrapped(paragraph.add_run("new")._r, "ins")
    paragraph.add_run(":after")
    wrapped(doc.add_paragraph("private-moved")._p, "moveFrom")
    wrapped(doc.add_paragraph("destination")._p, "moveTo")
    outer = doc.add_table(1, 1)
    inner = outer.cell(0, 0).add_table(2, 1)
    inner.cell(0, 0).text = "private-row"
    inner.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:del"))
    wrapped(inner.cell(1, 0).paragraphs[0].add_run("inserted-value")._r, "ins")
    header = doc.sections[0].header
    wrapped(header.paragraphs[0].add_run("inserted-header")._r, "ins")
    return doc


class WordLayoutTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "source.docx"
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(root / "history")}))

    def previews(self):
        for preview in (self.main.docx_build_source_trace_document, self.main.excel_build_source_trace_document):
            yield preview(str(self.path), self.path.name)

    def test_nested_tables_in_merged_cells_keep_order_and_real_repetitions(self):
        doc = Document()
        outer = doc.add_table(2, 3)
        cell = outer.cell(0, 0).merge(outer.cell(1, 1))
        cell.text = "start"
        inner = cell.add_table(3, 2)
        for row in (0, 1):
            inner.cell(row, 0).text = "same"
            inner.cell(row, 1).text = "0"
        inner.cell(2, 0).add_table(1, 1).cell(0, 0).text = "deep"
        cell.paragraphs[-1].text = "end"
        outer.cell(1, 2).text = "second"
        header = doc.sections[0].header.add_table(1, 1, Inches(3))
        header.cell(0, 0).add_table(1, 1).cell(0, 0).text = "nested-header"
        doc.add_section()
        doc.save(self.path)
        with capture() as notices:
            for read in (extract_all_text, self.main.docx__read_file_for_langchain,
                         self.main.excel__read_file_for_langchain, self.main.pdf__read_file_for_langchain):
                text = read(str(self.path))
                self.assertIn("start\nsame | 0\nsame | 0\ndeep", text)
                self.assertLess(text.index("deep"), text.index("end"))
                self.assertEqual(text.count("same | 0"), 2)
                self.assertEqual(text.count("deep"), 1)
                self.assertEqual(text.count("nested-header"), 1)
            self.assertEqual(notices, [])
        for trace in self.previews():
            cells = trace["cell_index"]["__cells__"]
            self.assertEqual([c["selector"] for c in cells if "deep" in c["value"]], ["t0-r0-c0"])
            self.assertEqual([c["selector"] for c in cells if c["value"] == "second"], ["t0-r1-c2"])

    def test_nested_tables_in_content_controls_and_text_boxes_are_read_once(self):
        doc = Document()
        outer = doc.add_table(1, 1)
        inner = outer.cell(0, 0).add_table(1, 1)
        inner.cell(0, 0).text = "controlled"
        control = OxmlElement("w:sdt")
        inner._tbl.addprevious(control)
        metadata = OxmlElement("w:sdtPr")
        metadata.append(doc.add_paragraph("private-label")._p)
        control.append(metadata)
        content = OxmlElement("w:sdtContent")
        content.append(inner._tbl)
        control.append(content)
        box = OxmlElement("w:txbxContent")
        doc.add_paragraph()._p.append(box)
        boxed = doc.add_table(1, 1)
        boxed.cell(0, 0).add_table(1, 1).cell(0, 0).text = "boxed"
        box.append(boxed._tbl)
        doc.save(self.path)
        with capture() as notices:
            self.assertEqual(read_docx_file(self.path).splitlines(), ["boxed", "controlled"])
            self.assertEqual(notices, [])

    def test_depth_limit_retains_readable_rows_and_does_not_follow_deeper_content(self):
        doc = Document()
        cell = doc.add_table(1, 1).cell(0, 0)
        for _ in range(MAX_WORD_TABLE_DEPTH - 1):
            cell = cell.add_table(1, 1).cell(0, 0)
        cell.text = "at-limit"
        cell.add_table(1, 1).cell(0, 0).text = "too-deep"
        cell.add_table(1, 1).cell(0, 0).text = "also-too-deep"
        doc.save(self.path)
        with capture() as notices:
            self.assertEqual(read_docx_file(self.path), "at-limit")
            for trace in self.previews():
                self.assertIn("at-limit", trace["html"])
                self.assertNotIn("too-deep", trace["html"])
            self.assertEqual(notices, [{"code": "word_depth"}])
        cell.paragraphs[0].text = ""
        doc.save(self.path)
        with self.assertRaisesRegex(DocumentReadError, "Word tables exceed 8 levels"):
            read_docx_file(self.path)

    def test_revisions_and_comments_are_isolated_from_trace_and_model_text(self):
        revised_document().save(self.path)
        original = self.path.read_bytes()
        with capture() as notices:
            text = read_docx_file(self.path)
            self.assertEqual(text, "Before:new:after\ndestination\ninserted-value\ninserted-header")
            for trace in self.previews():
                self.assertIn("Before:new:after", trace["html"])
                self.assertIn("inserted-value", trace["html"])
                self.assertNotIn("private-", str(trace))
            self.assertCountEqual(notices, [{"code": "word_revisions"}, {"code": "word_comments"}])
        self.assertEqual(self.path.read_bytes(), original)

    def test_only_deleted_text_or_comment_is_not_model_input(self):
        doc = Document()
        para = doc.add_paragraph()
        doc.add_comment(para.add_run(""), text="private-comment", author="private-user")
        wrapped(para.add_run("private-deleted")._r, "del")
        doc.save(self.path)
        with self.assertRaisesRegex(DocumentReadError, "excluding deleted text and comments"):
            read_docx_file(self.path)
        self.assertNotIn("private-", extract_all_text(str(self.path)))

    def test_untrusted_grid_span_is_rejected_before_expansion(self):
        doc = Document()
        cell = doc.add_table(1, 1).cell(0, 0)
        cell.text = "bounded"
        cell._tc.grid_span = 2**30
        doc.save(self.path)
        with self.assertRaisesRegex(DocumentReadError, "safety limit"):
            read_docx_file(self.path)
        for trace in self.previews():
            self.assertEqual(trace["cell_index"], {})

    def test_merged_rows_share_grid_and_text_budgets_across_nested_tables(self):
        doc = Document()
        outer = doc.add_table(1, 1)
        inner = outer.cell(0, 0).add_table(2, 2)
        inner.cell(0, 0).merge(inner.cell(1, 0)).text = "same-label"
        inner.cell(1, 1).text = "row"
        for budget in ("remaining_cells", "remaining_repeats"):
            layout = WordLayout(doc)
            setattr(layout, budget, 4)
            with self.subTest(budget=budget), self.assertRaisesRegex(DocumentReadError, "safety limit"):
                layout.table_lines(outer)

    def test_word_adapter_excel_fill_never_infers_a_hidden_target(self):
        from backend.embedded import docx_backend

        template = self.path.with_suffix(".xlsx")
        output = self.path.with_name("filled.xlsx")
        with closing(Workbook()) as wb:
            wb.active.sheet_state = "hidden"
            wb.active["A1"] = "{private}"
            wb.create_sheet("Public").append(["Name", "City"])
            wb.create_sheet("Details").sheet_state = "veryHidden"
            wb["Details"]["A1"] = "{Name}"
            wb.save(template)
        data = {"mode": "fields", "flat_data": {"Name": "A", "City": "B"}}

        def classify(names, fields, engine):
            self.assertNotIn("private", names)
            return {name: name for name in names if name in fields}

        with patch.object(docx_backend, "docx_classify_labels_by_ai", classify):
            for selected in ("", "Details"):
                result = docx_backend.docx_autofill_excel_flex(template, output, data, "offline", sheet_name=selected)
                self.assertEqual(result["target_sheet_name"], selected or "Public")
                with closing(load_workbook(output)) as filled:
                    self.assertEqual(filled["Sheet"]["A1"].value, "{private}")
                    self.assertEqual(filled["Public"]["A2"].value, None if selected else "A")
                    self.assertEqual(filled["Details"]["A1"].value, "A" if selected else "{Name}")

    def test_batch_and_page_retain_notices_separate_from_extracted_rows(self):
        from backend.embedded import docx_backend

        revised_document().save(self.path)

        def model(path, **_kwargs):
            text = read_docx_file(path)
            self.assertNotIn("private-", text)
            self.assertIn("inserted-value", text)
            return '[{"item":"inserted-value"}]'

        with api_client(self.main.app) as client, patch.object(docx_backend, "docx_analyze_document", model):
            response = client.post("/llm/parse/batch", files={"files": ("input.docx", self.path.read_bytes())})
            response.raise_for_status()
            task = response.json()["tasks"][0]["task_id"]
            for suffix in ("", "/page"):
                result = client.get(f"/task/{task}/result{suffix}")
                result.raise_for_status()
                body = result.json()
                self.assertEqual(body["rows"], [{"item": "inserted-value"}])
                self.assertCountEqual(body["reading_notices"], [{"code": "word_revisions"}, {"code": "word_comments"}])
                self.assertNotIn("private-", str(body))
