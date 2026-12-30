"""Offline checks for wrapped prose and the boundary between prose and tables."""

import unittest
from unittest.mock import patch

from tests.isolated_runtime import offline_network
from backend import llm_controller as controller


PAGE = "[--- 第 2 页 / 共 3 页 ---]\n【文本】\n"


class ProseChunkTests(unittest.TestCase):
    def test_compact_intact_paragraphs_obey_output_and_configured_limits(self):
        report = "".join(f"项目{i:03} " + "按期交付全部设备，" * 8 + "及时结清。\n" for i in range(104))
        with patch.multiple(controller, PARA_MIN_CHARS=700, PARA_TARGET_CHARS=1400,
                            PARA_MAX_CHARS=4000, _PROSE_MAX_CHARS=1800):
            chunks = controller._prepare_chunks(report, 4096)
            self.assertLess(len(chunks), len(controller._prose_chunks(report)))
            self.assertEqual("".join(chunks), report)
            self.assertTrue(all(c.endswith("。\n") and len(c) <= 2400 and
                                controller._token_estimate(c) <= 3072 for c in chunks))
            self.assertGreater(len(controller._prepare_chunks(report, 2048)), len(chunks))
            self.assertIsNone(controller._pack_paragraphs(PAGE + report, 3072))
            with patch.object(controller, "PARA_MAX_CHARS", 1120):
                self.assertTrue(all(len(c) <= 1120 for c in controller._prepare_chunks(report)))

    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(patch.multiple(
            controller, PARA_MIN_CHARS=68, PARA_TARGET_CHARS=145, PARA_MAX_CHARS=195,
            PARA_OVERLAP_CHARS=12, PARA_ADAPTIVE_TABLES=True, STRUCTURE_FIRST_CHUNKING=True,
        ))

    def test_wrapped_records_remain_intact_across_lines_and_page_banners(self):
        records = [
            f"   车间{i:03}完成产值 2,346.00 万元，全年新增节能减排\n"
            + (f"[--- 第 {i // 6 + 1} 页 / 共 8 页 ---]\n【文本】\n" if i and i % 6 == 0 else "")
            + f"   项目 {i + 2} 个，预计节约电费 1,250.60 万元。\n"
            for i in range(48)
        ]
        report = "年度报告。\n" + "".join(records)
        self.assertEqual(list(controller._table_rows(report)), [])
        for adaptive in (False, True):
            with self.subTest(adaptive=adaptive), patch.object(controller, "PARA_ADAPTIVE_TABLES", adaptive):
                chunks = controller._prepare_chunks(report)
                self.assertEqual("".join(chunks), report)
                self.assertTrue(all(len(c) <= 195 for c in chunks))
                self.assertTrue(all(c.endswith("。\n") for c in chunks))
                for record in records:
                    self.assertEqual(sum(record in chunk for chunk in chunks), 1)
                self.assertFalse(any(controller._contexts(chunks)))

    def test_page_break_and_physical_wrap_are_weaker_than_sentence_ends(self):
        first = "完整的上条记录已经结束。”\n"
        last = "另一条记录。\n" * 12
        for marker in ("", PAGE):
            row = "本条记录包含一笔金额，合计人\n" + marker + "民币 301.80 元。\n"
            for minimum in (8, 700):
                with self.subTest(marker=marker, minimum=minimum), patch.multiple(
                    controller, PARA_MAX_CHARS=len(row) + 1, PARA_MIN_CHARS=minimum,
                    PARA_TARGET_CHARS=len(first) + row.index("\n") + 1,
                ):
                    chunks = controller._prepare_chunks(first + row + last)
                    self.assertEqual(chunks[:2], [first, row])

    def test_grouped_amounts_in_prose_are_not_headers_but_csv_is_unchanged(self):
        for line in ("季度销量 127,384 台，含出口 21,200 台。", "Sales reached 1,234,568.00 dollars."):
            self.assertEqual(controller._table_header(line), ("", ""))
        for header in ("项目,2024,2025", "指标1,指标2", 'Code,"Sales in 1,000 USD"'):
            self.assertEqual(controller._table_header(header), (",", header))
        chunks = ["产品,数量\n1,234\n", " 2,345\n"]
        self.assertEqual(list(controller._contexts(chunks)), ["", "前文可能的表头（仅用于列对齐）：产品,数量"])

    def test_unavoidable_wrap_shares_only_bounded_read_only_context(self):
        left = "前条不应出现。\n当前记录统计口径为年度一般公共\n"
        for marker in ("", PAGE):
            right = marker + "   预算支出 3,456.20 万元，情况属实。\n后条不应出现。\n"
            before, after = controller._contexts([left, right])
            self.assertTrue(before.endswith("预算支出 3,456.2"))
            self.assertTrue(after.endswith("一般公共"))
            for context in (before, after):
                self.assertNotIn("不应出现", context)
                self.assertNotIn("【文本】", context)
                self.assertLessEqual(len(context.partition("：")[2]), 12)
            with patch.object(controller, "PARA_OVERLAP_CHARS", 0):
                self.assertFalse(any(controller._contexts([left, right])))
        for pair in (["甲公司\n", "乙公司\n"], ["第一条。\n", PAGE + "下一条。\n"],
                     ["甲 | 45\n", " 乙 | 61\n"], ["甲金额\n\n", " 下一段。"]):
            self.assertFalse(any(controller._contexts(pair)))

    def test_retry_splits_between_records_and_preserves_page_marker(self):
        first = "第一项完成。\n"
        second = "第二项完成总工程\n" + PAGE + "量的 85%，预期达标。\n"
        self.assertEqual(controller._retry_parts(first + second), [first, second])
