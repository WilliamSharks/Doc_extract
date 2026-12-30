"""Verify references against synthetic warehouse and company forms, entirely offline."""
import json
import unittest

from tests.isolated_runtime import offline_network
from backend.extraction import model_instruction
from backend.value_references import plan_references


HEADERS = ("仓库名称", "在岗人数（人）", "入库件数（件）", "盘点损益（万元）", "库存重量（吨）")
LINES = [
    "北仓，库存重量为1,234.500吨，盘点损益-12.30万元，入库件数为0007件，在岗人数100人。",
    "东仓，盘点损益+13.20万元，库存重量为800.500吨，在岗人数为125人，入库件数为0020件。",
    "南仓，退货数量010件，在岗人数120人，库存重量为500.900吨，盘点损益0.00万元，入库件数为0014件。",
    "西仓，入库件数为0035件，盘点损益200.50万元，在岗人数为123人，库存重量900.600吨。",
]
NAMES = ["北仓", "东仓", "南仓", "西仓"]
CHOICES = ["DCBA", *NAMES]
EXPECTED = [
    dict(zip(HEADERS, ("北仓", "100", "0007", "-12.30", "1,234.500"))),
    dict(zip(HEADERS, ("东仓", "125", "0020", "+13.20", "800.500"))),
    dict(zip(HEADERS, ("南仓", "120", "0014", "0.00", "500.900"))),
    dict(zip(HEADERS, ("西仓", "123", "0035", "200.50", "900.600"))),
]


def planned(lines=LINES, headers=HEADERS, *, budget=3072, limit=1800):
    return plan_references("\n".join(lines), headers, budget=budget, limit=limit)


class ValueReferenceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())

    def test_padding_changes_only_the_model_view_after_all_original_guards(self):
        headers = ("仓库名称", "在岗人数（人）", "入库件数（件）", "盘点损益（万元）", "SKU库存重量（吨）")
        lines = [f"{name} SKU 库存重量为 1,234.500 吨，盘点损益 -12.30 万元，"
                 "入库件数为 0007 件，在岗人数 100 人。" for name in NAMES]
        plan = planned(lines, headers)
        self.assertEqual(plan.text.splitlines(), [
            f"{name} SKU库存重量为@A吨，盘点损益@B万元，入库件数为@C件，在岗人数@D人。"
            for name in NAMES])
        self.assertEqual([line for line, _ in plan.evidence], lines)
        self.assertEqual(plan.restore(json.dumps(CHOICES)), [
            dict(zip(headers, (name, "100", "0007", "-12.30", "1,234.500"))) for name in NAMES])
        self.assertIsNone(planned(lines, headers, limit=len("\n".join(lines)) - 1))
        for bad in ("1 234.500", "1,23 4.500", "1,234. 500", "- 1234.500", "约 1234.500"):
            with self.subTest(bad=bad):
                self.assertIsNone(planned([lines[0].replace("1,234.500", bad), *lines[1:]], headers))

    def test_other_metrics_qualifiers_and_context_remain_available_to_model(self):
        extra = ("2025 年成本 2.10 万元，同比下降 2.8 %，此项未结算，"
                 "与当日的 3.25 万元收入对比，应按其原有口径核对")
        lines = [line[:-1] + "，" + extra + "。" for line in LINES]
        plan = planned(lines)
        self.assertIsNotNone(plan)
        for view, (source, _) in zip(plan.text.splitlines(), plan.evidence):
            self.assertTrue(view.replace(" ", "").endswith(extra.replace(" ", "") + "。"))
            self.assertTrue(source.endswith(extra + "。"))
        self.assertEqual(plan.restore(json.dumps(CHOICES)), EXPECTED)
        self.assertIsNone(plan.restore(json.dumps(["DCAB", *NAMES])))

    def test_shared_markers_follow_the_first_paragraph_and_restore_exact_literals(self):
        plan = planned(["【段落】", LINES[0], "", *LINES[1:]])
        self.assertIsNotNone(plan)
        self.assertEqual(plan.headers, HEADERS)
        self.assertEqual(plan.text.splitlines()[0],
                         "北仓，库存重量为@A吨，盘点损益@B万元，入库件数为@C件，在岗人数@D人。")
        self.assertEqual(plan.text, planned().text)
        self.assertEqual(plan.text, planned([line + "\n" for line in LINES]).text)
        self.assertEqual(plan.text.splitlines()[1:], [
            "东仓，盘点损益@B万元，库存重量为@A吨，在岗人数为@D人，入库件数为@C件。",
            "南仓，退货数量010件，在岗人数@D人，库存重量为@A吨，盘点损益@B万元，入库件数为@C件。",
            "西仓，入库件数为@C件，盘点损益@B万元，在岗人数为@D人，库存重量@A吨。",
        ])
        rows = plan.restore(json.dumps(CHOICES))
        self.assertEqual(rows, EXPECTED)
        self.assertTrue(all(tuple(row) == HEADERS for row in rows))
        rows[0][HEADERS[1]] = "99"
        self.assertEqual(plan.restore(json.dumps(CHOICES)), EXPECTED)

    def test_non_template_values_do_not_consume_letters_even_in_the_first_paragraph(self):
        first = LINES[0].replace("北仓，", "北仓，退货数量009件，").replace("入库件数", "保险费9.00万元，入库件数")
        plan = planned([first, *LINES[1:]])
        self.assertIsNotNone(plan)
        self.assertEqual(plan.text.splitlines()[0],
                         "北仓，退货数量009件，库存重量为@A吨，盘点损益@B万元，保险费9.00万元，入库件数为@C件，在岗人数@D人。")
        self.assertEqual(plan.restore(json.dumps(CHOICES)), EXPECTED)
        self.assertIsNone(plan.restore(json.dumps(["FECB", *NAMES])))

    def test_changing_the_first_paragraph_changes_the_shared_order(self):
        order = (1, 0, 3, 2)
        plan = planned([LINES[i] for i in order])
        names = [NAMES[i] for i in order]
        self.assertIsNone(plan.restore(json.dumps(["DCBA", *names])))
        self.assertEqual(plan.restore(json.dumps(["CDAB", *names])), [EXPECTED[i] for i in order])
        self.assertIn("北仓，库存重量为@B吨，盘点损益@A万元，入库件数为@D件，在岗人数@C人。", plan.text)

    def test_reordering_template_requires_the_corresponding_code_order(self):
        headers = (HEADERS[0], *reversed(HEADERS[1:]))
        plan = planned(headers=headers)
        self.assertIsNone(plan.restore(json.dumps(CHOICES)))
        reply = ["ABCD", *NAMES]
        rows = plan.restore(json.dumps(reply))
        self.assertEqual(rows, EXPECTED)
        self.assertTrue(all(tuple(row) == headers for row in rows))

    def test_company_headcount_preserves_scale_without_converting_numbers(self):
        names = ["星河企业", "明霖实业", "思澜股份", "海建集团"]
        headers = ["企业名称", "总部面积（平方米）", "在岗人数（万）", "经营成本（万元）"]
        lines = [f"{name}，在岗人数达2.{i}0万人，经营成本为3,5{i}0.50万元，总部面积为712.{i}5平方米。"
                 for i, name in enumerate(names)]
        plan = planned(lines, headers)
        self.assertIsNotNone(plan)
        self.assertIn("在岗人数达@A万人", plan.text)
        rows = plan.restore(json.dumps(["CAB", *names], ensure_ascii=False))
        self.assertEqual(rows, [dict(zip(headers, (name, f"712.{i}5", f"2.{i}0", f"3,5{i}0.50")))
                                for i, name in enumerate(names)])
        for unit in ["人", "千人", "亿人", "万元"]:
            self.assertIsNone(planned([lines[0].replace("万人", unit), *lines[1:]], headers))

    def test_eight_columns_require_distinct_markers_even_for_the_same_unit(self):
        extra = ("工位数量（个）", "占地面积（平方米）", "出库件数（件）")
        lines = [line[:-1] + "，工位数量210个，占地面积1,350.20平方米，出库件数0099件。" for line in LINES]
        plan = planned(lines, (*HEADERS, *extra))
        self.assertIsNotNone(plan)
        reply = ["DCBAEFG", *NAMES]
        rows = plan.restore(json.dumps(reply))
        for row, expected in zip(rows, EXPECTED, strict=True):
            self.assertEqual(row, {**expected, **dict(zip(extra, ("210", "1,350.20", "0099")))})
        reply[0] = "DGBAEFC"  # Swap incoming and outgoing quantities.
        self.assertIsNone(plan.restore(json.dumps(reply)))

    def test_separators_do_not_change_the_required_marker_sequence(self):
        plan = planned()
        for code in ("D C B A", "D, C, B, A", "D、C、B、A", "D， C， B， A", "@D@C@B@A", list("DCBA")):
            with self.subTest(code=code):
                self.assertEqual(plan.restore(json.dumps([code, *NAMES])), EXPECTED)

    def test_invalid_codes_or_subjects_reject_the_entire_reply(self):
        plan = planned()
        for bad in ("", "ACBD", "abcd", "D A B C", "ABC", "DCBAA", "DCBZ", "DDDA",
                    "@D@C@A@B", ["D", "C", "A", "B"], "D,,C,B,A", "D C B A?", None, 123):
            with self.subTest(code=bad):
                self.assertIsNone(plan.restore(json.dumps([bad, *NAMES])))
        for bad in ("东仓", "西仓", "北", "北仓，库存重量", " 北仓 ", "北仓集团", "不存在", 123):
            with self.subTest(name=bad):
                self.assertIsNone(plan.restore(json.dumps(["DCBA", bad, *NAMES[1:]])))
        for names in (["北仓", "南仓", "东仓", "西仓"], ["北仓", "东仓", "南仑", "西仓"],
                      ["北仓", "东仓", "南仓", "东仓"], ["北仓", "南仓", "西仓"]):
            self.assertIsNone(plan.restore(json.dumps(["DCBA", *names])))
        for name in ("北仓在建库", "北仓以西公司"):
            ambiguous = planned([LINES[0].replace("北仓", name), *LINES[1:]])
            self.assertTrue(ambiguous is None or ambiguous.restore(json.dumps(CHOICES)) is None)

    def test_omissions_duplicates_and_malformed_payloads_never_partially_restore(self):
        plan = planned()
        for invalid in (None, "", "{", "not JSON", "[] trailing"):
            self.assertIsNone(plan.restore(invalid))
        for wrong in (None, [], {}, {"rows": CHOICES}, CHOICES[:-1], [*CHOICES, CHOICES[0]],
                      [CHOICES[0], *CHOICES[:-1]], [None, *CHOICES[1:]], [*reversed(CHOICES)],
                      [["北仓", "DCBA", "备注"], *NAMES], [[name, "DCBA"] for name in NAMES],
                      ["DCBA", "北仓", ["东仓", "CDAB"], "南仓", "西仓"]):
            self.assertIsNone(plan.restore(json.dumps(wrong)))
        ambiguous = planned([LINES[0], LINES[1].replace("东仓", "北仓"), *LINES[2:]])
        repeated = ["DCBA", "北仓", "北仓", *NAMES[2:]]
        self.assertTrue(ambiguous is None or ambiguous.restore(json.dumps(repeated)) is None)

    def test_inconsistent_later_paragraph_is_not_bound_by_the_first_paragraph(self):
        for old, new in [("入库件数", "入库件教"), ("入库件数", "退货数量"),
                         ("0014件", "0014吨"), ("120人", "120人及115人"),
                         ("盘点损益0.00万元，", ""), ("在岗人数", "在岗人数待核实")]:
            with self.subTest(new=new):
                lines = list(LINES)
                self.assertIn(old, lines[2])
                lines[2] = lines[2].replace(old, new)
                self.assertIsNone(planned(lines))

    def test_missing_competing_or_incompatible_measures_disable_the_plan(self):
        for old, new in [
            ("100人", "100户"), ("100人", "1.0万人"), ("1,234.500吨", "1,234.500公斤"),
            ("-12.30万元", "-12.30元"), ("-12.30万元", "-12.30万美元"),
            ("盘点损益-12.30万元", "盘点损益未披露"), ("盘点损益-12.30万元", "仓储费用12.30万元"),
            ("在岗人数100人", "在岗人数100人，另报在岗人数95人"),
            ("在岗人数100人", "在岗人数100人和105人"), ("入库件数为", "入库件数增长"),
            ("在岗人数100人", "在岗人数和其他人数分别为80人和20人"),
            ("在岗人数100人", "在岗人数至少100人"), ("100人", "100至110人"),
            ("100人", "逾100人"), ("100人", "约为100人"), ("100人", "超过100人"),
            ("100人", "不高于100人"), ("100人", "将近100人"), ("100人", "100人待核实"),
            ("盘点损益", "非盘点损益"), ("库存重量为", "上年库存重量为"),
            ("100人", "100人次"), ("100人", "100人/天"), ("100人", "100人以上"),
            ("0007件", "0007件次"), ("0007件", "0007件/小时"),
        ]:
            with self.subTest(new=new):
                self.assertIn(old, LINES[0])
                self.assertIsNone(planned([LINES[0].replace(old, new), *LINES[1:]]))

    def test_no_signed_number_suffixes_fractions_estimates_or_annotations(self):
        for amount in ("负12.30万元", "− 12.30万元", "- 12.30万元", "1.2e3万元", "1/2万元", "1 200万元",
                       "12.30万元/年", "12.30万元（估算）", "12.30万元（最终值）", "约12.30万元",
                       "12.30万元（核定值）", "12.30万元（调整后）", "12.30万元（修正值）"):
            with self.subTest(amount=amount):
                self.assertIsNone(planned([LINES[0].replace("-12.30万元", amount), *LINES[1:]]))

    def test_layout_untrusted_annotations_and_mixed_years_disable_the_plan(self):
        for content in ("【说明】", "@A", "＠B", "原数作废", "修订值", "更正", "预测", "折合",
                        "不同币种", "不含税", "另附", "合计", "第一次。第二次", "预算数", "缺口区间"):
            with self.subTest(content=content):
                self.assertIsNone(planned([LINES[0][:-1] + "，" + content + "。", *LINES[1:]]))
        mixed = [line.replace("，", f"，{year}年", 1) for line, year in zip(LINES, (2022, 2023, 2023, 2023))]
        self.assertIsNone(planned(mixed))
        self.assertIsNone(planned(["企业库存报告", *LINES]))
        self.assertIsNone(planned([LINES[0].rstrip("。"), *LINES[1:]]))

    def test_limits_and_schema_guards(self):
        budget = len(LINES) * (12 + 11 * len(HEADERS))
        size = len("\n".join(LINES))
        self.assertIsNotNone(planned(budget=budget, limit=size))
        self.assertIsNone(planned(budget=budget - 1))
        self.assertIsNone(planned(limit=size - 1))
        self.assertIsNone(planned(LINES[:3]))
        self.assertIsNone(planned(LINES * 5))
        self.assertIsNone(planned([LINES[0][:-1] + "附" * 320 + "。", *LINES[1:]]))
        for headers in ((), HEADERS[:3], (*HEADERS, "备注"), (*HEADERS, "负责人姓名"),
                        (*HEADERS, "库存重量（公斤）"), tuple(reversed(HEADERS)),
                        (*HEADERS, "成本（元）", "收入（元）", "利润（元）", "人数（人）")):
            with self.subTest(headers=headers):
                self.assertIsNone(planned(headers=headers))

    def test_only_unmodified_form_filling_can_omit_user_specific_filters(self):
        fill = model_instruction("请按模板填表", HEADERS)
        self.assertTrue(fill.fill_task)
        self.assertFalse((fill + "\n仅保留在岗人数超过100人的仓库").fill_task)
        for task in ("按模板填表，只要北仓", "只提取盘点损益为负数的记录", "保留所有备注后智能填表",
                     "填表并按人数排序", "请按模板填表，注明数据来源", "智能填表，且金额换算为元"):
            with self.subTest(task=task):
                self.assertFalse(model_instruction(task, HEADERS).fill_task)
