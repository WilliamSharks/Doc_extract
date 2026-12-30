"""Lossless compression, budget limits and exact coverage for repeated warehouse records."""
from copy import deepcopy
from itertools import product
import unittest

from tests.isolated_runtime import offline_network
from backend.llm_controller import _token_estimate
from backend.prose_batch import plan


HEADERS = ("仓库名称", "入库总量（件）", "出库件数（件）", "库存重量（吨）", "盘点损益（万元）",
           "在岗人数（人）", "占地面积（平方米）", "包装成本（元）")
NAMES = [a + b + "仓" for a, b in product("甲乙丙丁戊", "一二三四五六七八")]
DEFAULT = HEADERS[:5]


def warehouse_report(count=24, width=5, line_length=174):
    lines = ["仓储运营年报", "", "盘点由第三方复核。非营业库位的库存不作换算。"]
    rows = []
    for i, name in enumerate(NAMES[:count]):
        values = [name, f"{1200 + i:,}", str(i), f"{i + 1}.0500", f"-{i + 1}.20",
                  str(45 + i), f"{2600 + i:,}.00", "+0.00"]
        rows.append(dict(zip(HEADERS[:width], values[:width])))
        # An unrequested rate between two template measures and digits in the
        # trailing commentary must remain in place and outside the answer.
        fields = [
            f"{name}2023年入库总量为 {values[1]} 件，",
            f"出库件数达到{values[2]}件；与上期相比周转率上升{i}.3%，",
            f"库存重量约为{values[3]}吨，",
            f"盘点损益：{values[4]}万元；",
            f"在岗人数{values[5]}人，",
            f"占地面积达{values[6]}平方米，",
            f"包装成本{values[7]}元。",
        ]
        prefix = "".join(fields[:width - 1])
        tail = f"复核单号 K-{i:04d}。  "
        note = "货位与出入库记录一致，仓管员和复核人员已签字。"
        lines.append(prefix + (note * 24)[:line_length - len(prefix) - len(tail)] + tail)
    lines.extend(["", "附注：纸质记录保留三年。", ""])
    return "\n".join(lines), rows


def planned(text, headers=DEFAULT, *, budget=3072, limit=5200):
    return plan(text, headers, budget=budget, limit=limit, estimate=_token_estimate)


def reconstruct(view):
    """Decode the published slots independently, including spaces and empty lines."""
    lines = iter(view.split("\n"))
    literal = None
    output = []
    for line in lines:
        if line.startswith("【同句式明细】"):
            if literal is not None:
                raise AssertionError("More than one layout")
            literal = next(lines).split("□")
        elif line.startswith("◆"):
            values = line[1:].split("│")
            output.append("".join(a + b for a, b in zip(literal, [*values, ""], strict=True)))
        else:
            output.append(line)
    return "\n".join(output)


class ProseBatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.text, self.rows = warehouse_report()

    def test_round_trip_preserves_title_rate_suffix_interleaved_text_and_blank_lines(self):
        for width in (4, 5, 8):
            with self.subTest(width=width):
                text, rows = warehouse_report(width=width, line_length=205)
                text = text.replace("乙一仓", "中期小结：覆盖两个班组。  \n\n乙一仓", 1)
                batch = planned(text, HEADERS[:width])
                self.assertIsNotNone(batch)
                self.assertEqual(reconstruct(batch.text), text)
                self.assertLessEqual(len(batch.text), 0.9 * len(text))
                self.assertEqual(batch.headers, HEADERS[:width])
                self.assertEqual(len(batch.expected), 24)
                self.assertTrue(batch.matches(rows))
                self.assertEqual(batch.expected[0], tuple(rows[0].values()))
                self.assertEqual(batch.expected[-1], tuple(rows[-1].values()))

    def test_source_and_factored_input_limits_are_independent_of_output_budget(self):
        for size, accepted in [(4000, False), (4001, True), (6800, True), (6801, False)]:
            with self.subTest(size=size):
                text, _ = warehouse_report(line_length=163 if size <= 4001 else 278)
                text += "注" * (size - len(text))
                self.assertEqual(len(text), size)
                batch = planned(text, limit=7000, budget=6000)
                self.assertEqual(batch is not None, accepted)
                if accepted:
                    self.assertEqual(reconstruct(batch.text), text)
        batch = planned(self.text)
        self.assertIsNotNone(planned(self.text, limit=len(batch.text)))
        self.assertIsNone(planned(self.text, limit=len(batch.text) - 1))
        self.assertIsNone(planned(self.text, budget=1024))
        self.assertIsNone(plan(self.text, DEFAULT, budget=3072, limit=5200, estimate=lambda _: 8192))

    def test_row_bounds_apply_even_with_large_budgets(self):
        for count in (7, 8, 32, 33):
            with self.subTest(count=count):
                if count < 10:
                    text, rows = warehouse_report(count, 8, 435)
                    text = text.replace("与上期相比", "本报告以交接凭证入库时刻为统计基准，未经复核的凭证"
                                        "在次月核验后入账，所有货品按批号登记。与上期相比")
                    text += "附注" * 119
                    if count == 7:
                        text += "\n" + "附表" * 235
                    headers = HEADERS
                else:
                    text, rows = warehouse_report(count, 5, 155)
                    headers = DEFAULT
                self.assertTrue(4000 < len(text) <= 6800)
                self.assertLessEqual(max(map(len, text.split("\n"))), 512)
                batch = planned(text, headers, limit=6800, budget=6000)
                if count in (8, 32):
                    self.assertIsNotNone(batch)
                    self.assertTrue(batch.matches(rows))
                    self.assertEqual(reconstruct(batch.text), text)
                else:
                    self.assertIsNone(batch)

    def test_matching_allows_only_same_unit_and_exact_signed_decimal_digits(self):
        batch = planned(self.text)
        rows = deepcopy(self.rows)
        rows[0].update({DEFAULT[1]: "1200 件", DEFAULT[2]: 0,
                        DEFAULT[3]: " 1.0500吨 ", DEFAULT[4]: "-1.20 万元"})
        self.assertTrue(batch.matches(rows))
        for index, values in [(1, ("12,00", "1200吨", "1,200.0", "01200", -1200)),
                              (2, ("", None, False, "0.0", "-0", "零", [])),
                              (3, ("1.05", 1.05, "1.0500公斤", "约1.0500", "1.0500至1.0700")),
                              (4, ("1.20", "+1.20", "-1.2", "-1.20元", "-12000元", "-1.20万元（估算）"))]:
            for value in values:
                with self.subTest(column=index, value=value):
                    changed = [{**rows[0], DEFAULT[index]: value}, *rows[1:]]
                    self.assertFalse(batch.matches(changed))

    def test_missing_reordered_duplicate_malformed_or_extra_results_fail_verification(self):
        batch = planned(self.text)
        rows = self.rows
        incomplete = dict(rows[0])
        del incomplete[DEFAULT[-1]]
        for value in (None, {}, [], rows[:-1], rows[1:] + rows[:1], [rows[1], *rows[1:]],
                      [*rows, rows[-1]], [None, *rows[1:]], [incomplete, *rows[1:]],
                      [dict(rows[0], 备注=""), *rows[1:]], [dict(rows[0], 仓库名称="其他仓"), *rows[1:]]):
            self.assertFalse(batch.matches(value))
        self.assertTrue(batch.matches(rows))

    def test_unrelated_ambiguous_or_unordered_headers_do_not_enter_the_plan(self):
        for headers in [(), DEFAULT[:3], (*HEADERS, "入库费用（元）"),
                        (DEFAULT[1], DEFAULT[0], *DEFAULT[2:]),
                        (DEFAULT[0], DEFAULT[2], DEFAULT[1], *DEFAULT[3:]),
                        (*DEFAULT, "客户名称"), (*DEFAULT, "备注"),
                        (*DEFAULT, "盘点损益（元）"), (*DEFAULT, "未知数量（件）")]:
            with self.subTest(headers=headers):
                self.assertIsNone(planned(self.text, headers))

    def test_mixed_layout_ambiguous_details_and_inconsistent_periods_are_rejected(self):
        for before, after in [
            ("甲一仓", "甲二仓"), ("2023年", "2022年"), ("2023年", ""),
            ("盘点损益：-1.20万元", "盘点损益：-1.20元"), ("盘点损益：-1.20万元", "未披露"),
            ("出库件数达到0件", "出库件数达到0件，出库件数达到2件"),
            ("库存重量约为1.0500吨", "库存重量约为1.05~1.20吨"),
            ("周转率上升", "周转率降低"), ("甲一仓", "无"),
        ]:
            with self.subTest(after=after):
                self.assertIn(before, self.text)
                self.assertIsNone(planned(self.text.replace(before, after, 1)))

    def test_untrusted_markers_and_dense_other_paragraphs_prevent_factoring(self):
        for tail in ["编号\t内容", "甲|乙", "□", "◆", "│", "<p>", "【表格 2】",
                     "【同句式明细】", "[--- 第 1 页 / 共 2 页 ---]", "备注" * 257, "仓、" * 25, "1、2、3、4",
                     "乙西仓入库总量超过二十件，库存重量不足4吨。", "总经理复核后更正，纸质记录作废。",
                     "甲南仓为150件。", "甲、乙分别为3件、5件。", "另列未统计的仓库。"]:
            with self.subTest(tail=tail):
                self.assertIsNone(planned(self.text + tail))

    def test_conflicting_period_or_unaccounted_measure_inside_record_prevents_factoring(self):
        for text in [
            self.text.replace("与上期相比", "与2022年同期相比"),
            self.text.replace("复核单号", "重量还有5吨，复核单号", 1),
            self.text.replace("复核单号", "盘点损益尚未核准，复核单号", 1),
            self.text.replace("复核单号", "相关凭证为11、12、13，复核单号", 1),
            self.text.replace("与上期相比", "核验编号11、12、13、14、15、16、17，与上期相比"),
        ]:
            self.assertIsNone(planned(text, limit=6800, budget=6000))
