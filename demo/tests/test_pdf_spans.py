"""Actual vector grids for repeated header tiers and vertical data cells."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import layout
from backend.pdf_tables import drop_header_echoes
from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from tests.test_pdf_columns import CJK
from tests.test_pdf_golden import grid, pdf_bytes
from tests.test_pdf_headers import FIELDS, merged, three_levels
from tests.test_pdf_margins import label


LEAVES = ("Code", "Net", "Tax", "Region")
VALUES = [("B100", "10", "1", "North"), ("B101", "12", "2", "North"),
          ("B102", "15", "4", "East"), ("B103", "9", "3", "West"),
          ("B104", "18", "3", "South"), ("B105", "", "5", "East")]
EXPECTED = [dict(zip(FIELDS, row, strict=True)) for row in VALUES]
RENAMED = ["Code", "Sales / Net", "Sales / Fee", "Region"]
SUMMARY = ("Level 2 Summary", "24", "7", "")
CHANGED_FIELDS = FIELDS + ["Sales / Fee"]
CHANGED_ROWS = [*EXPECTED[:3], dict(zip(FIELDS, SUMMARY, strict=True)), dict(zip(RENAMED, VALUES[4], strict=True))]


def changed_pdf():
    # Page two has the same visible names, printed literally in one tier.
    flat = grid([FIELDS, VALUES[2], SUMMARY]).replace(b"20 252 m 460 252", b"20 252 m 350 252")
    return pdf_bytes(merged(VALUES[:2]), flat, grid([RENAMED, VALUES[4]]))


def span_pdf():
    region = merged([VALUES[0], (*VALUES[1][:3], "")]).replace(b"20 228 m 460 228", b"20 228 m 350 228")
    amount = merged(VALUES[4:]).replace(b"20 228 m 460 228", b"20 228 m 130 228 l S\n240 228 m 460 228")
    return pdf_bytes(region, grid([LEAVES, *VALUES[2:4]]), amount)


def internal_header(first=True, parent="Sales"):
    # A complete merged header inside a single physical grid after a record.
    tiers = [("Code", "Sales", "", "Region"), ("", "Net", "Tax", "")]
    rows = [*tiers, VALUES[0]] if first else [VALUES[2]]
    top = 300 - len(rows) * 24
    rows.extend([(tiers[0][0], parent, "", "Region"), tiers[1], VALUES[1 if first else 3]])
    start = 276 if first else 300
    data = grid(rows).replace(b"240 300 m", f"240 {start} m 240 {top} l S\n240 {top - 24} m".encode())
    for y in ([276, top - 24] if first else [top - 24]):
        data = data.replace(f"20 {y} m 460 {y}".encode(), f"130 {y} m 350 {y}".encode())
    return data


class PdfSpanTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app()
        self.enterContext(patch.dict(os.environ, {
            "PDF_ALIGNED_TABLE_SUPPLEMENT": "1", "PDF_TABLE_HEADER_MATCH_SCORE": "60",
            "PDF_TABLE_MIN_MATCHED_HEADERS": "2", "PDF_TRACE_MAX_HTML_CHARS": "1200000",
        }))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / "分页明细.pdf"

    def test_same_flattened_names_and_renamed_field_start_independent_tables(self):
        self.path.write_bytes(changed_pdf())
        repeated = set()
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path, repeated_headers=repeated)
            text = self.app.pdf__read_file_for_langchain(self.path)
            trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
        self.assertEqual(result["rows"], CHANGED_ROWS)
        self.assertEqual(result["columns"], CHANGED_FIELDS)
        self.assertEqual([(p["tables"][0]["header_page"], p["tables"][0]["header_row"])
                          for p in trace["pages"]], [(1, 2), (2, 1), (3, 1)])
        self.assertNotIn("续表", text)
        self.assertEqual(text.count(" | ".join(FIELDS)), 2)
        self.assertIn(" | ".join(RENAMED), text)
        self.assertEqual(repeated, set())
        self.assertEqual(notices, [
            dict(code="pdf_multilevel_header", count=1, pages=[1], total=3),
            dict(code="pdf_header_changed", count=2, pages=[2, 3], total=3),
            dict(code="pdf_rowspan_uncertain", count=1, pages=[2], total=3),
        ])

    def test_tiers_are_compared_even_when_display_paths_are_identical(self):
        two_levels = merged([VALUES[2]], parent="Ledger / Sales").replace(b"(Region)", b"(Ledger / Region)")
        for name, first, second in (
                ("flat to merged", grid([FIELDS, *VALUES[:2]]), merged([VALUES[2]])),
                ("three to two", three_levels(), two_levels),
                ("different parent", merged(VALUES[:2], parent="Q / Sales"),
                 merged([VALUES[2]], parent="Q", children=("Sales / Net", "Sales / Tax")))):
            with self.subTest(name=name), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(first, second))
                self.assertNotIn("续表", self.app.pdf__read_file_for_langchain(self.path))
                trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
                tables = [p["tables"][0] for p in trace["pages"]]
                self.assertEqual(tables[0]["headers"], tables[1]["headers"])
                self.assertEqual(tables[1]["header_page"], 2)
                self.assertIn(dict(code="pdf_header_changed", count=1, pages=[2], total=2), notices)

    def test_change_after_leaf_continuation_withdraws_ambiguous_echo_evidence(self):
        self.path.write_bytes(pdf_bytes(merged(VALUES[:2]), merged([VALUES[2]]), grid([LEAVES, VALUES[3]]),
                                        grid([FIELDS, VALUES[4]]), grid([FIELDS, VALUES[5]])))
        repeated = set()
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path, repeated_headers=repeated)
            trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
        self.assertEqual(result["rows"], EXPECTED)
        self.assertEqual([p["tables"][0]["header_page"] for p in trace["pages"]], [1, 1, 1, 4, 4])
        self.assertIn(dict(code="pdf_header_changed", count=1, pages=[4], total=5), notices)
        self.assertEqual(repeated, set())
        echo = dict(zip(FIELDS, FIELDS))
        model = dict(mode="rows", rows=[echo, EXPECTED[0]])
        drop_header_echoes(model, repeated)
        self.assertEqual(model["rows"], [echo, EXPECTED[0]])

    def test_literal_slash_in_a_child_label_does_not_create_an_extra_level(self):
        first = merged(VALUES[:2], parent="Q", children=("Sales / Net", "Sales / Tax"))
        for second, continued in ((FIELDS, True), (LEAVES, False)):
            with self.subTest(fields=second), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(first, grid([second, VALUES[2]])))
                trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
                header_page = trace["pages"][1]["tables"][0]["header_page"]
                self.assertEqual(header_page, 1 if continued else 2)
                aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, LEAVES)
                self.assertEqual([r["Tax"] for r in aligned], ["", "", "" if continued else "4"])
                code = "pdf_header_inherited" if continued else "pdf_header_changed"
                self.assertIn(dict(code=code, pages=[2], count=1, total=2), notices)

    def test_changed_key_and_width_disable_stale_template_guesses_on_following_pages(self):
        old = ["Code", "Tax", "Region"]
        self.path.write_bytes(pdf_bytes(
            grid([old, ("B1", "3", "North")]),
            grid([("Code", "Tax USD", "Region"), ("B2", "5", "West")]),
            grid([("B3", "6", "West")]),
            grid([("Code", "Tax EUR", "Net", "Region"), ("B4", "7", "9", "East")]),
        ))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
            aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, old)
        self.assertEqual([r["Tax USD"] for r in result["rows"][1:3]], ["5", "6"])
        self.assertEqual(result["rows"][3]["Tax EUR"], "7")
        self.assertEqual([(r["Code"], r["Tax"], r["Region"]) for r in aligned], [
            ("B1", "3", "North"), ("B2", "", "West"), ("B3", "", "West"), ("B4", "", "East")])
        self.assertEqual(notices, [dict(code="pdf_header_changed", count=1, pages=[2], total=4),
                                   dict(code="pdf_table_width", count=1, pages=[4], total=4)])

    def test_multilingual_group_summaries_invalidate_the_whole_region_span(self):
        markers = ["二级小计", "部门合计", "区域总计", "本区汇总", "組別彙總", "全部總計",
                   "Level 1 Sub-Total", "Section SUM", "GrandTotal", "L2_Summary",
                   "2.1 S U M M A R Y", "Net Totals", "Group Roll-Up", "L2 Aggregate"]
        regular = ["Summer", "Summaryville"]
        body = grid([("Code", "Amount", "Region"), ("A1", "8", "East"), ("", "15", ""), ("A3", "7", "")])
        for y in (252, 228):
            body = body.replace(f"20 {y} m 350 {y}".encode(), f"20 {y} m 240 {y}".encode())
        pages = []
        for marker in markers + regular:
            word = (label(marker, 28, 236) if marker.isascii() else
                    f"BT /F2 8 Tf 28 236 Td <{marker.encode('utf-16be').hex()}> Tj ET\n".encode("ascii"))
            pages.append(body + b"\n" + word)
        self.path.write_bytes(pdf_bytes(*pages, extra_fonts=CJK))
        with layout.capture() as notices:
            rows = self.app.pdf_extract_pdf_rows(self.path)["rows"]
        self.assertEqual([r["Code"] for r in rows[1::3]], markers + regular)
        self.assertEqual([r["Region"] for r in rows],
                         ["East", "", ""] * len(markers) + ["East"] * (3 * len(regular)))
        self.assertIn(dict(code="pdf_rowspan_uncertain", count=len(markers),
                           pages=list(range(1, 1 + len(markers))), total=len(pages)), notices)

    def test_merged_summary_protects_lower_rows_of_overlapping_spans(self):
        rows = [("Code", "Group", "Region", "Amount"), ("A1", "Summary", "North", "8"),
                ("A2", "", "East", "10"), ("A3", "", "", "11")]
        sheet = grid(rows).replace(b"20 252 m 460 252", b"20 252 m 130 252 l S\n240 252 m 460 252")
        sheet = sheet.replace(b"20 228 m 460 228", b"20 228 m 130 228 l S\n350 228 m 460 228")
        self.path.write_bytes(pdf_bytes(sheet))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual([tuple(r.values()) for r in result["rows"]], rows[1:])
        self.assertEqual(notices, [dict(code="pdf_rowspan_uncertain", count=1, pages=[1], total=1)])

    def test_leaf_continuation_group_sources_and_no_amount_fill(self):
        self.path.write_bytes(span_pdf())
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
            text = self.app.pdf__read_file_for_langchain(self.path)
            pages = self.app.pdf__extract_pdf_pages_for_completeness(self.path)
            aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, FIELDS)
        self.assertEqual(result["rows"], EXPECTED)
        positions = [(1, 3), (1, 4), (2, 2), (2, 3), (3, 3), (3, 4)]
        self.assertEqual(result["row_sources"], [dict(page=p, table=1, row=r) for p, r in positions])
        self.assertEqual(aligned, [dict(row, 来源页码=str(p)) for row, (p, _) in zip(EXPECTED, positions)])
        self.assertEqual(notices, [
            dict(code="pdf_multilevel_header", count=2, pages=[1, 3], total=3),
            dict(code="pdf_rowspan", count=1, pages=[1], total=3),
            dict(code="pdf_header_inherited", count=1, pages=[2], total=3),
            dict(code="pdf_rowspan_uncertain", count=1, pages=[3], total=3),
        ])
        self.assertTrue(text.endswith("\n\n".join(page["text"] for page in pages)))
        self.assertEqual(text.count(" | ".join(FIELDS)), 1)
        self.assertNotIn(" | ".join(LEAVES), text)
        for row in VALUES:
            self.assertEqual(text.count(" | ".join(row)), 1)
        trace = self.app.pdf_build_pdf_source_trace(self.path, self.path.name)["source_trace"]
        self.assertEqual(trace["pages"][0]["tables"][0]["rows"][3]["cells"][3], "")
        self.assertEqual(trace["pages"][1]["tables"][0]["header_page"], 1)
        self.app.pdf_attach_pdf_trace_to_result(result, self.path, self.path.name)
        selectors = {(t["row_index"], t["field"]): t["source_selector"] for t in result["trace_items"]}
        self.assertEqual(selectors[1, "Region"], "pdf:p1:t1:r3:c4")
        self.assertEqual(selectors[1, "Code"], "pdf:p1:t1:r4:c1")
        self.assertNotIn((5, "Sales / Net"), selectors)

    def test_internal_repeats_skip_all_tiers_only_in_the_logical_view(self):
        self.path.write_bytes(pdf_bytes(internal_header(), internal_header(False)))
        repeated = set()
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path, repeated_headers=repeated)
            text = self.app.pdf__read_file_for_langchain(self.path)
            aligned, _ = self.app.pdf__extract_aligned_pdf_table_rows(self.path, FIELDS)
        self.assertEqual(notices, [dict(code="pdf_multilevel_header", count=1, pages=[1], total=2),
                                   dict(code="pdf_header_inherited", count=2, pages=[1, 2], total=2)])
        self.assertEqual(result["rows"], EXPECTED[:4])
        self.assertEqual(result["row_sources"], [dict(page=p, table=1, row=r)
                                                 for p, r in [(1, 3), (1, 6), (2, 1), (2, 4)]])
        self.assertEqual([item["Code"] for item in aligned], [r[0] for r in VALUES[:4]])
        self.assertEqual(text.count(" | ".join(FIELDS)), 1)
        self.assertNotIn("Code | Sales |", text)
        self.assertIn(frozenset(("code", "region", "sales/net", "sales/tax")), repeated)
        self.app.pdf_attach_pdf_trace_to_result(result, self.path, self.path.name)
        self.assertIn('<th data-source-cell="pdf:p2:t1:r2:c2"', result["source_document"]["html"])
        self.assertIn('<td data-source-cell="pdf:p2:t1:r4:c2"', result["source_document"]["html"])

    def test_different_group_names_are_not_discarded_as_repeats(self):
        self.path.write_bytes(pdf_bytes(internal_header(parent="Costs")))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
            text = self.app.pdf__read_file_for_langchain(self.path)
        self.assertEqual(result["rows"], [])
        self.assertIn("Code | Sales |", text)
        self.assertIn("Code | Costs |", text)
        self.assertEqual(notices, [dict(code="pdf_header_uncertain", count=1, pages=[1], total=1)])

    def test_leaf_evidence_is_not_proof_of_a_model_header_echo(self):
        self.path.write_bytes(pdf_bytes(merged(VALUES[:2]), grid([LEAVES, VALUES[2]])))
        repeated = set()
        result = self.app.pdf_extract_pdf_rows(self.path, repeated_headers=repeated)
        self.assertEqual(result["rows"], EXPECTED[:3])
        self.assertEqual(repeated, set())
        echo = dict(zip(FIELDS, FIELDS))
        model = dict(mode="rows", rows=[echo, EXPECTED[0]])
        drop_header_echoes(model, repeated)
        self.assertEqual(model["rows"], [echo, EXPECTED[0]])
        self.path.write_bytes(pdf_bytes(merged(VALUES[:2]), grid([("", "Net", "Tax", ""), VALUES[2]])))
        with layout.capture() as notices:
            rows = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(rows["rows"], EXPECTED[:2])
        self.assertIn(dict(code="pdf_header_uncertain", count=1, pages=[2], total=2), notices)

    def test_leaf_repetition_requires_sequence_compatible_types_and_clear_boundaries(self):
        for note, row in ((b"", ("B900", "12", "4", "West")),
                          (b"", ("B102", "unknown", "4", "West")),
                          (label("Other business", 25, 308), VALUES[2])):
            with self.subTest(row=row, note=note), layout.capture() as notices:
                self.path.write_bytes(pdf_bytes(merged(VALUES[:2]), note + grid([LEAVES, row])))
                text = self.app.pdf__read_file_for_langchain(self.path)
                self.assertNotIn("续表", text)
                self.assertIn(" | ".join(row), text)
                self.assertIn(dict(code="pdf_header_uncertain", count=1, pages=[2], total=2), notices)

    def test_only_explicit_text_group_spans_propagate_within_their_box(self):
        for name, value, expected in (("Region", "North", "North"), ("Group", "Office", "Office"),
                                      ("Region", "A101", ""), ("Department", "Total", ""),
                                      ("ID", "Unique", ""), ("Amount", "100", ""), ("City", "", "")):
            with self.subTest(name=name, value=value), layout.capture() as notices:
                sheet = grid([(name, "Code", "Units"), (value, "A1", "5"),
                              ("", "A2", "8"), ("", "A3", "2"), ("", "A4", "9")])
                for y in (252, 228):
                    sheet = sheet.replace(f"20 {y} m".encode(), f"130 {y} m".encode())
                self.path.write_bytes(pdf_bytes(sheet))
                result = self.app.pdf_extract_pdf_rows(self.path)
                self.assertEqual([record[name] for record in result["rows"]], [value, expected, expected, ""])
                code = "pdf_rowspan" if expected else "pdf_rowspan_uncertain"
                self.assertEqual(notices, [dict(code=code, count=1, pages=[1], total=1)])

    def test_group_does_not_cross_totals_or_continue_into_next_page(self):
        header = ("Code", "Amount", "Region")
        first = grid([header, ("B1", "20", "West"), ("B2", "5", "")])
        first = first.replace(b"20 252 m 350 252", b"20 252 m 240 252")
        self.path.write_bytes(pdf_bytes(first, grid([("B3", "7", "")])))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual([record["Region"] for record in result["rows"]], ["West", "West", ""])
        self.assertEqual(notices, [dict(code="pdf_rowspan", count=1, pages=[1], total=2)])
        self.path.write_bytes(pdf_bytes(first.replace(b"(B2)", b"(Total)")))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual(result["rows"][1]["Region"], "")
        self.assertEqual(notices, [dict(code="pdf_rowspan_uncertain", count=1, pages=[1], total=1)])
        for word in ("本组小计", "本区合计", "总计"):
            with self.subTest(word=word), layout.capture() as notices:
                raw = first.replace(b"(B2)", b"()") + (
                    f"\nBT /F2 8 Tf 28 236 Td <{word.encode('utf-16be').hex()}> Tj ET\n").encode("ascii")
                self.path.write_bytes(pdf_bytes(raw, extra_fonts=CJK))
                rows = self.app.pdf_extract_pdf_rows(self.path)["rows"]
                self.assertEqual(rows[-1], {"Code": word, "Amount": "5", "Region": ""})
                self.assertEqual(notices, [dict(code="pdf_rowspan_uncertain", count=1, pages=[1], total=1)])

    def test_staggered_overlapping_spans_have_independent_starts_and_ends(self):
        rows = [("Code", "City", "Region", "Amount"), ("A1", "Town", "North", "8"),
                ("A2", "", "East", ""), ("A3", "Other", "", "11"), ("A4", "Next", "West", "12")]
        sheet = grid(rows).replace(b"20 252 m 460 252", b"20 252 m 130 252 l S\n240 252 m 350 252")
        sheet = sheet.replace(b"20 228 m 460 228", b"20 228 m 240 228 l S\n350 228 m 460 228")
        self.path.write_bytes(pdf_bytes(sheet))
        with layout.capture() as notices:
            result = self.app.pdf_extract_pdf_rows(self.path)
        self.assertEqual([list(r.values()) for r in result["rows"]], [
            list(rows[1]), ["A2", "Town", "East", ""], ["A3", "Other", "East", "11"], list(rows[4])])
        self.assertEqual(notices, [dict(code=code, count=1, pages=[1], total=1)
                                   for code in ("pdf_rowspan_uncertain", "pdf_rowspan")])
        self.app.pdf_attach_pdf_trace_to_result(result, self.path, self.path.name)
        refs = {(i["row_index"], i["field"]): i["source_selector"] for i in result["trace_items"]}
        self.assertEqual(refs[1, "City"], "pdf:p1:t1:r2:c2")
        self.assertEqual(refs[2, "Region"], "pdf:p1:t1:r3:c3")
