"""Word source matches must survive filtering without hiding conflicts."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from tests.isolated_runtime import offline_network
from backend.embedded import docx_backend as word


def source(*paragraphs):
    blocks = [dict(selector=f"p{i}", text=text) for i, text in enumerate(paragraphs)]
    return dict(type="docx", html="", cell_index={"__blocks__": blocks, "__cells__": []})


def rows(*records):
    return dict(mode="rows", columns=list(records[0]), rows=list(records))


def attach(result, prepared):
    return word.docx_attach_trace_bundle_to_result(
        result, "sample.docx", "sample.docx", prepared=prepared, repair=False)


class WordTraceReuseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())

    def test_reordered_filtered_and_repeated_rows_reuse_only_their_matches(self):
        prepared = source("Alpha 123.45", "Beta 234.56", "Delta 345.67")
        original = deepcopy(prepared)
        first = {"Name": "Alpha", "Amount": "123.45"}
        second = {"Name": "Beta", "Amount": "234.56"}
        result = rows(first, second, {"Name": "Delta", "Amount": "345.67"})
        with patch.object(word, "docx__trace_score_source_block_for_pairs",
                          wraps=word.docx__trace_score_source_block_for_pairs) as score:
            word.docx_repair_numbers(result, prepared)
            self.assertEqual(score.call_count, 3)
            result["rows"] = [second, first, first.copy()]
            attach(result, prepared)
            self.assertEqual(score.call_count, 3)
        self.assertEqual([t["source_block"] for t in result["trace_items"]], ["p1"] * 2 + ["p0"] * 4)
        self.assertEqual([t["row_index"] for t in result["trace_items"]], [0, 0, 1, 1, 2, 2])
        self.assertEqual(prepared, original)
        self.assertNotIn("_paragraphs", json.dumps(result))

    def test_rounded_amount_repaired_then_recomputed_with_full_confidence(self):
        prepared = source("Alpha amount 1,234.56 units 652")
        result = rows({"Name": "Alpha", "Amount": "1234.5", "Units": "652"})
        word.docx_repair_numbers(result, prepared)
        self.assertEqual(result["rows"][0]["Amount"], "1234.56")
        original_score = result["numeric_source_repair"]["items"][0]["confidence"]
        expected = word.docx_build_trace_items_for_result(result, "sample.docx", prepared["cell_index"])
        attach(result, prepared)
        self.assertEqual(result["trace_items"], expected)
        self.assertGreater(expected[0]["source_block_confidence"], original_score)

    def test_changed_columns_inherited_fields_and_edited_source_invalidate_reuse(self):
        for scenario in ("value", "column", "inherited", "source"):
            with self.subTest(change=scenario):
                prepared = source("First Province Alpha 123.45", "Second Province Alpha 456.78")
                row = {"Name": "Alpha", "Region": "First Province", "Amount": "123.45"}
                result = rows(row)
                word.docx_repair_numbers(result, prepared)
                if scenario == "value":
                    row.update(Region="Second Province", Amount="456.78")
                elif scenario == "column":
                    result["columns"] = ["Name"]
                elif scenario == "inherited":
                    prepared["_inherited_blocks"] = {id(row): {"Region": "p1"}}
                else:
                    prepared["cell_index"]["__blocks__"].reverse()
                    prepared["cell_index"]["__blocks__"][1]["selector"] = "p9"
                expected = word.docx_build_trace_items_for_result(
                    result, "sample.docx", prepared["cell_index"], inherited_blocks=prepared.get("_inherited_blocks"))
                attach(result, prepared)
                self.assertTrue(expected)
                self.assertEqual(result["trace_items"], expected)

    def test_index_matches_full_scan_with_signed_values_and_repeated_paragraphs(self):
        texts = ("Alpha amount +1，200.00 and -10.5%", "Alpha amount +1，200.00 and -10.5%",
                 "Beta 1200.00 and 10.5%", "A B 0001", "XYZ 1137", "甲 乙 1234.567")
        index = source(*texts)["cell_index"]
        blocks = index["__blocks__"]
        paragraphs = word._ParagraphIndex(index)
        for value in ("Alpha", "甲乙", "ab", "1200", "1200.00", "1,200.00", "+1 200.00", "10.5%",
                      "-10.5%", "10.5", "137", "1", "0001", 0, "1234.567", "234.5", None, ",", " "):
            with self.subTest(value=value):
                expected = [b for b in blocks if word.docx__trace_text_contains_value(b["text"], value)]
                self.assertEqual(list(paragraphs.candidates([value])), expected)
        repeated = {"Name": "Alpha", "Rate": "-10.5%", "Amount": "1200.00"}
        for row in (repeated, {"Amount": "1200.00", "Rate": "+10.5%"}, {"Name": "A", "Code": "0001"},
                    {"Name": "Alpha", "City": "Beta", "Value": "10.5%"}, {"Code": "137"}):
            pairs = [dict(field=k, value=v) for k, v in row.items()]
            expected = word._rank_paragraphs(blocks, pairs)
            self.assertEqual(paragraphs.match(pairs), expected)
        tied = word.docx__trace_find_block_for_result_row(index, repeated, list(repeated))
        self.assertTrue(tied["ambiguous"])
        self.assertEqual(tied["confidence"], tied["second_confidence"])
        self.assertEqual(tied["selector"], "")

    def test_table_rows_grouped_once_for_all_results(self):
        prepared = source()
        prepared["cell_index"]["__cells__"] = [
            dict(selector=f"t0-r{i}-c0", row=i + 1, col=1, norm=name.lower(), value=name, header="Name")
            for i, name in enumerate(("Name", "Alpha", "Beta"))
        ]
        result = rows({"Name": "Alpha"}, {"Name": "Beta"})
        with patch.object(word, "docx__trace_source_rows_from_index",
                          wraps=word.docx__trace_source_rows_from_index) as group:
            attach(result, prepared)
            self.assertEqual(group.call_count, 1)
        self.assertEqual([item["source_row_selector"] for item in result["trace_items"]], ["t0-r1", "t0-r2"])
