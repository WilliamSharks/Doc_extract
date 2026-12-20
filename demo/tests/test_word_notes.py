"""Real OOXML fixtures for repeated table headings and annotation markers."""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from docx import Document
from docx.opc.constants import CONTENT_TYPE as CT, RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from backend.layout import capture
from backend.parser import DocumentReadError, WordLayout, extract_all_text, read_docx_file


LEDGER_ROWS = [{"ID": "W001", "Amount": "12.50"}, {"ID": "W002", "Amount": "0"}]


def mark_header(row, value=None):
    element = OxmlElement("w:tblHeader")
    if value is not None:
        element.set(qn("w:val"), value)
    row._tr.get_or_add_trPr().append(element)


def note_part(doc, kind):
    """Attach an actual OPC note story without adding it to the document body."""
    data = (f'<w:{kind}s xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:{kind} w:id="1"><w:p><w:r><w:{kind}Ref/><w:t>private-{kind}</w:t></w:r></w:p>'
            f'</w:{kind}></w:{kind}s>').encode("utf-8")
    content_type, reltype = ((CT.WML_FOOTNOTES, RT.FOOTNOTES) if kind == "footnote"
                             else (CT.WML_ENDNOTES, RT.ENDNOTES))
    part = Part(PackURI(f"/word/{kind}s.xml"), content_type, data, doc.part.package)
    doc.part.relate_to(part, reltype)


def reference(run, kind="footnote", marker=None):
    ref = OxmlElement(f"w:{kind}Reference")
    ref.set(qn("w:id"), "1")
    run._r.append(ref)
    if marker is not None:
        ref.set(qn("w:customMarkFollows"), "1")
        run.add_text(marker)
    return ref


def noted_ledger():
    doc = Document()
    table = doc.add_table(4, 2)
    for row, pair in zip(table.rows, [("ID", "Amount"), ("W001", "12.50"),
                                      ("ID", "Amount"), ("W002", "0")], strict=True):
        for cell, value in zip(row.cells, pair, strict=True):
            cell.text = value
    mark_header(table.rows[0])
    mark_header(table.rows[2], "true")
    table.cell(2, 0).paragraphs[0].runs[0]._r.insert(0, OxmlElement("w:lastRenderedPageBreak"))
    amount = table.cell(1, 1).paragraphs[0]
    doc.add_comment(amount.runs[0], text="private-comment", author="private-author")
    reference(amount.add_run(), marker="1")
    reference(table.cell(3, 1).paragraphs[0].add_run(), "endnote", "†")
    note_part(doc, "footnote")
    note_part(doc, "endnote")
    with BytesIO() as stream:
        doc.save(stream)
        return stream.getvalue()


class WordNoteTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "跨页明细 #1.docx"

    def test_prompt_omits_confirmed_copies_but_trace_keeps_physical_rows(self):
        original = noted_ledger()
        self.path.write_bytes(original)
        expected = "ID | Amount\nW001 | 12.50\nW002 | 0"
        with capture() as notices:
            self.assertEqual(extract_all_text(str(self.path)), "【完整正文】\n【表格 1】\n" + expected)
            for read in (read_docx_file, self.main.docx__read_file_for_langchain,
                         self.main.excel__read_file_for_langchain, self.main.pdf__read_file_for_langchain):
                self.assertEqual(read(str(self.path)), expected)
            for preview in (self.main.docx_build_source_trace_document, self.main.excel_build_source_trace_document):
                trace = preview(str(self.path), self.path.name)
                self.assertNotIn("private-", str(trace))
                cells = trace["cell_index"]["__cells__"]
                self.assertEqual([(c["selector"], c["value"]) for c in cells if c["col"] == 2], [
                    ("t0-r0-c1", "Amount"), ("t0-r1-c1", "12.50"),
                    ("t0-r2-c1", "Amount"), ("t0-r3-c1", "0")])
        self.assertEqual(notices, [{"code": code} for code in
                                   ("word_comments", "word_notes", "word_repeated_header")])
        self.assertEqual(self.path.read_bytes(), original)

    def test_rendered_breaks_never_create_rows_or_hide_equal_details(self):
        doc = Document()
        for _ in range(2):
            table = doc.add_table(4, 2)
            mark_header(table.rows[0])
            for i, row in enumerate(table.rows):
                row.cells[0].text, row.cells[1].text = ("ID", "Amount") if i in (0, 2) else ("A", "0")
            table.cell(2, 0).paragraphs[0].runs[0]._r.insert(0, OxmlElement("w:lastRenderedPageBreak"))
            doc.add_page_break()
        doc.save(self.path)
        with capture() as notices:
            self.assertEqual(read_docx_file(self.path).splitlines(), ["ID | Amount", "A | 0"] * 4)
        self.assertEqual(notices, [])

    def test_missing_evidence_or_oversized_header_groups_preserve_all_rows(self):
        for size, first_marked, has_data in ((1, False, True), (1, True, False), (9, True, True)):
            with self.subTest(size=size, first_marked=first_marked, has_data=has_data), capture() as notices:
                doc = Document()
                table = doc.add_table(2 * size + 2, 2)
                for offset in (0, size + 1):
                    for j in range(size):
                        row = table.rows[offset + j]
                        if offset or first_marked:
                            mark_header(row)
                        row.cells[0].text, row.cells[1].text = "Item", f"Column {j}"
                if has_data:
                    table.cell(size, 0).text = "A"
                table.cell(-1, 0).text = "B"
                view = WordLayout(doc)
                self.assertEqual(list(view.logical_rows(table)), list(view.table_rows(table)))
                self.assertEqual(notices, [])

    def test_learning_selects_an_inserted_table_after_applying_revisions(self):
        from backend.learning.service import extract_target_table
        from tests.test_word_layout import wrapped

        doc = Document(BytesIO(noted_ledger()))
        wrapped(doc.tables[0]._tbl, "ins")
        old = doc.add_table(8, 3)
        old.cell(0, 0).text = "private-withdrawn"
        wrapped(old._tbl, "del")
        doc.save(self.path)
        self.assertEqual(extract_target_table(self.path)["rows"], LEDGER_ROWS)
        self.assertNotIn("private-", read_docx_file(self.path))

    def test_disabled_markers_changed_grids_and_non_headers_preserve_every_row(self):
        for flag, first, repeated, merge in (
                ("false", ["ID", "Amount"], ["ID", "Amount"], False),
                ("0", ["ID", "Amount"], ["ID", "Amount"], False),
                ("off", ["ID", "Amount"], ["ID", "Amount"], False),
                ("true", ["ID", "Amount"], ["Amount", "ID"], False),
                ("true", ["Code", "Amount"], ["Code", "Total"], False),
                ("true", ["Code", "Amount", ""], ["Code", "Amount", ""], True),
                ("true", ["A123", "0"], ["A123", "0"], False),
                ("true", ["Unit", "Unit"], ["Unit", "Unit"], False)):
            with self.subTest(flag=flag, first=first, repeated=repeated), capture() as notices:
                doc = Document()
                table = doc.add_table(4, len(first))
                for index, values in ((0, first), (2, repeated)):
                    mark_header(table.rows[index], flag if index else "1")
                    for cell, value in zip(table.rows[index].cells, values, strict=True):
                        cell.text = value
                if merge:
                    table.cell(2, 1).merge(table.cell(2, 2)).text = "Amount"
                table.cell(1, 0).text = table.cell(3, 0).text = "repeated detail"
                actual = list(WordLayout(doc).logical_rows(table))
                self.assertEqual(actual[::2], [first, repeated])
                self.assertEqual(actual[1], actual[3])
                self.assertEqual(notices, [])

    def test_multilevel_headings_are_compared_as_a_complete_block_in_each_nested_table(self):
        doc = Document()
        outer = doc.add_table(1, 1)
        table = outer.cell(0, 0).add_table(8, 3)
        for i in (0, 3, 6):
            mark_header(table.rows[i], "on")
            table.cell(i, 0).text = "编号"
            table.cell(i, 1).merge(table.cell(i, 2)).text = "销售额"
            if i != 6:
                mark_header(table.rows[i + 1])
                table.cell(i + 1, 1).text = "本月"
                table.cell(i + 1, 2).text = "上月"
        for i in (2, 5, 7):
            table.cell(i, 0).text = "保留"
        top, sub, data = ["编号", "销售额", ""], ["", "本月", "上月"], ["保留", "", ""]
        view = WordLayout(doc)
        with capture() as notices:
            self.assertEqual(list(view.logical_rows(table)), [top, sub, data, data, top, data])
            self.assertEqual(view.table_lines(outer)[0].count("编号"), 2)
            self.assertEqual(list(view.table_rows(outer))[0][0].count("编号"), 3)
        self.assertEqual(notices, [{"code": "word_repeated_header"}])

    def test_only_explicit_note_marks_are_removed_from_the_visible_final_view(self):
        doc = Document()
        para = doc.add_paragraph("Area ")
        value = para.add_run("12")
        reference(value, marker="*")
        value.add_text(" m")
        para.add_run("2").font.superscript = True
        reference(para.add_run()).set(qn("w:customMarkFollows"), "false")
        para.add_run(" retained")
        header = doc.sections[0].header.paragraphs[0]
        header.text = "USD"
        reference(header.add_run(), "endnote").set(qn("w:customMarkFollows"), "on")
        mark = header.add_run("1")
        style = OxmlElement("w:rStyle")
        style.set(qn("w:val"), "EndnoteReference")
        mark._r.get_or_add_rPr().append(style)
        header.add_run(" 0")
        footer = doc.sections[0].footer.paragraphs[0]
        reference(footer.add_run()).set(qn("w:customMarkFollows"), "true")
        footer.add_run("other text")
        doc.save(self.path)
        with capture() as notices:
            self.assertEqual(read_docx_file(self.path), "Area 12 m2 retained\nUSD 0\nother text")
        self.assertEqual(notices, [{"code": "word_notes"}])

    def test_note_only_story_is_not_model_input_and_unreferenced_parts_stay_silent(self):
        doc = Document()
        note_part(doc, "footnote")
        note_part(doc, "endnote")
        para = doc.add_paragraph("plain")
        doc.save(self.path)
        with capture() as notices:
            self.assertEqual(read_docx_file(self.path), "plain")
            self.assertEqual(notices, [])
        para.clear()
        reference(para.add_run(), marker="1")
        doc.save(self.path)
        with self.assertRaisesRegex(DocumentReadError, "no readable content"):
            read_docx_file(self.path)
        self.assertNotIn("private-", extract_all_text(str(self.path)))

    def test_coalesced_marker_keeps_following_text_and_ambiguous_numbers(self):
        doc = Document()
        for value in ("*retained", "†12.50", "[1]保留文字", "¹²kept", "100.20", "123", "ordinary text"):
            reference(doc.add_paragraph().add_run(), marker=value)
        doc.save(self.path)
        expected = ["retained", "12.50", "保留文字", "kept", "100.20", "123", "ordinary text"]
        self.assertEqual(read_docx_file(self.path).splitlines(), expected)
        trace = self.main.docx_build_source_trace_document(str(self.path), self.path.name)
        self.assertEqual([b["value"] for b in trace["cell_index"]["__blocks__"]], expected)
