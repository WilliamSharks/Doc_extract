"""Offline regression cases for the common post-extraction filters."""

from datetime import datetime
from decimal import localcontext
import json
import unittest
from unittest.mock import Mock

from backend.requirement_filters import apply_filters, user_instructions


class RequirementFilterTests(unittest.TestCase):
    def test_closed_range_preserves_middle_days_order_and_trace_objects(self):
        class LocatedRow(dict):
            pass

        rows = [LocatedRow(日期=v) for v in (
            "2025-01-15", "2025/1/1", "2025年1月31日", "2025-02-01", "2024-12-31",
            datetime(2025, 1, 31, 23, 59, 59))]
        for request in ("从2025年1月1日到2025年1月31日的记录，金额用亿元",
                        "2025/1/1 至 2025/1/31", "2025.1.1～2025.1.31",
                        "between 2025-01-01 and 2025-01-31", "from 2025-01-01 through 2025-01-31"):
            with self.subTest(request=request):
                kept, diag = apply_filters(rows, request)
                self.assertEqual([id(row) for row in kept], [id(rows[i]) for i in (0, 1, 2, 5)])
                self.assertTrue(diag["applied"] and diag["date_filtered"])
                self.assertEqual(diag["start"], "2025/01/01")
                self.assertEqual(diag["end"], "2025/01/31")
                self.assertEqual(diag["date_columns"], ["日期"])
                self.assertEqual((diag["before_count"], diag["input_row_count"]), (6, 6))
                self.assertEqual((diag["after_count"], diag["output_row_count"]), (4, 4))
                self.assertFalse(diag["filters"]["exact_datetimes"])
                self.assertFalse(diag["warnings"])
                json.dumps(diag)

    def test_single_day_and_open_bounds(self):
        rows = [{"Date": f"2024-02-{day}", "Comment": "2024-02-29"} for day in (27, 28, 29)]
        for request, expected in [("仅提取2024年2月28日的数据", [1]), ("date: 2024-02-29", [2]),
                                  ("截至2024-02-28", [0, 1]), ("2024-02-28起", [1, 2]),
                                  ("before 2024-02-28", [0]), ("after 2024-02-28", [2]),
                                  ("Date >= 2024-02-28", [1, 2]), ("2024-03-01", [])]:
            with self.subTest(request=request):
                kept, diag = apply_filters(rows, request)
                self.assertEqual(kept, [rows[i] for i in expected])
                self.assertTrue(diag["applied"])

    def test_select_date_field_and_scope_normalizer_cache_to_call(self):
        rows = [{"结算日期": "2024-02-29", "时间": "2024-03-01 09:30:00"},
                {"结算日期": "", "时间": "2024-02-29 11:42:00"}] * 50
        normalize = Mock(side_effect=lambda value: value)
        selected, diag = apply_filters(rows, "结算日期从2024-02-29到2024-02-29", date_normalizer=normalize)
        self.assertEqual(selected, rows[::2])
        self.assertEqual(diag["date_columns"], ["结算日期"])
        self.assertEqual(normalize.call_count, 1)
        selected, _ = apply_filters(rows, "2024-02-29", ["结算日期"], date_normalizer=normalize)
        self.assertEqual(selected, rows[::2])
        self.assertEqual(normalize.call_count, 2)

    def test_timestamp_filter_distinguishes_a_single_time_and_a_closed_range(self):
        rows = [{"交易时间": v} for v in (
            "2025-01-31 08:59:59", "2025/1/31 09:00:00", "2025-01-31T09:00:15",
            "2025-01-31 09:30:00", "2025-01-31 10:00:00", "2025-01-31 10:00:01",
        )]
        selected, diag = apply_filters(rows, "交易时间为2025-01-31 09:00:00")
        self.assertEqual(selected, rows[1:2])
        self.assertEqual(diag["filters"]["exact_datetimes"], ["2025-01-31 09:00:00"])
        selected, diag = apply_filters(rows, "交易时间从2025年1月31日 09:00至2025-01-31 10:00:00")
        self.assertEqual(selected, rows[1:5])
        self.assertFalse(diag["filters"]["exact_datetimes"])
        self.assertFalse(diag["warnings"])
        selected, diag = apply_filters(rows + [{"交易时间": "2025-01-31"}], "交易时间为2025-01-31 09:00")
        self.assertEqual(selected, rows[1:3] + [{"交易时间": "2025-01-31"}])
        self.assertTrue(diag["warnings"])
        self.assertSkipped(rows, "交易时间为2025-01-31 25:00:00")

    def test_invalid_or_ambiguous_dates_never_drop_rows(self):
        for request in ("2025-02-29", "2025-01-20至2025-01-10", "2025-01-01 和 2025-01-31", "2025-01-01 至 1/31"):
            self.assertSkipped([{"日期": "2024-01-01"}], request)
        self.assertSkipped([{"Update": "2024-01-01", "备注": "2024-01-02"}], "2025-01-01")
        self.assertSkipped([{"发票日期": "2024-01-01"}], "支付日期从2025-01-01到2025-01-31")
        self.assertSkipped([{"Invoice date": "2024-01-01"}], "Due date between 2025-01-01 and 2025-01-31")

    def test_three_air_tables_share_a_timestamp_and_preserve_all_stations(self):
        at = "2025-11-25 09:00:00.0"
        later = "2025-11-25 10:00:00.0"
        rows = [{"城市": city, "监测时间": stamp, "创建时间": at, "站点编码": code}
                for city, stamp, code in [
                    ("潍坊市", at, "001"), ("德州市", later, "002"), ("临沂市", at, "003"),
                    ("德州市", at, "004"), ("德州市", at, "005"), ("青岛市", at, "006")]]
        request = "完成填表工作。\r\n" + "\r\n".join(
            f"表{num}：\r\n\t监测时间：{at}\r\n\t城市：{city}"
            for num, city in zip("一二三", ["德州市", "潍坊市", "临沂市"]))
        kept, diag = apply_filters(rows, request)
        self.assertEqual([id(r) for r in kept], [id(rows[i]) for i in (0, 2, 3, 4)])
        self.assertEqual(diag["date_columns"], ["监测时间"])
        self.assertEqual(diag["filters"]["exact_datetimes"], ["2025-11-25 09:00:00"])
        self.assertEqual(diag["filters"]["cities"], ["德州市", "潍坊市", "临沂市"])
        self.assertTrue(diag["city_filtered"] and diag["date_filtered"])
        self.assertFalse(diag["warnings"])
        json.dumps(diag)

    def test_repeated_dates_normalize_without_turning_a_range_into_an_open_bound(self):
        rows = [{"监测时间": f"2025-11-25 {t}:00:00", "创建时间": "2025-11-25 09:00:00"}
                for t in ("08", "09", "10")]
        for request in ("提取监测时间：2025-11-25 09:00:00；监测时间：2025年11月25日 09:00:00",
                        "监测时间：2025-11-25 09:00:00，监测时间：2025/11/25 09:00:00"):
            selected, diag = apply_filters(rows, request)
            self.assertEqual(selected, rows[1:2])
            self.assertFalse(diag["warnings"])
            self.assertEqual(diag["filters"]["exact_datetimes"], ["2025-11-25 09:00:00"])
        selected, diag = apply_filters(rows, "监测时间从2025-11-25 09:00:00至2025-11-25 09:00:00")
        self.assertEqual(selected, rows[1:2])
        self.assertFalse(diag["filters"]["exact_datetimes"])
        dates = [{"日期": f"2025-11-{d}"} for d in (24, 25, 26)]
        self.assertEqual(apply_filters(dates, "日期：2025-11-25，日期：2025年11月25日")[0], dates[1:2])
        self.assertEqual(apply_filters(dates, "日期2025-11-25及以前，日期2025-11-25及以前")[0], dates[:2])
        self.assertEqual(apply_filters(dates, "日期2025-11-25之后，日期2025-11-25之后")[0], dates[-1:])
        self.assertSkipped(dates, "日期2025-11-25及以前，日期2025-11-25及以后")
        self.assertSkipped(rows, "监测时间：2025-11-25 09:00:00；创建时间：2025-11-25 09:00:00")

    def test_city_time_pairs_do_not_cross_match_or_duplicate_source_rows(self):
        a, b = "2025-11-25 09:00:00", "2025-11-25 10:00:00"
        rows = [{"城市": city, "监测时间": time} for city in ("德州市", "潍坊市", "临沂市") for time in (a, b)]
        for request in (f"表一：监测时间：{a}\n城市：德州市\n表二：监测时间：{b}\n城市：潍坊市",
                        f"表1：城市:德州，监测时间:{a}；表2：城市:潍坊，监测时间:{b}",
                        f"城市:德州市 监测时间:{a}；城市:潍坊市 监测时间:{b}",
                        f"监测时间:{a}\n城市:德州\n监测时间:{b}\n城市:潍坊",
                        f"城市:德州市，监测时间:{a}；城市:潍坊市，监测时间:{b}；城市:德州，监测时间:{a}"):
            with self.subTest(request=request):
                kept, diag = apply_filters(rows, request)
                self.assertEqual(kept, [rows[0], rows[3]])
                self.assertEqual(diag["filters"]["exact_datetimes"], [a, b])
                self.assertIsNone(diag["filters"]["date_range"])
                self.assertFalse(diag["warnings"])
        # A city can occur in several tables. Each selected source row still appears once.
        request = f"表一：城市:德州市，监测时间:{a}；表二：城市:德州，监测时间:{b}"
        self.assertEqual(apply_filters(rows, request)[0], rows[:2])

    def test_uncertain_groups_do_not_silently_drop_rows_or_use_creation_time(self):
        a, b = "2025-11-25 09:00:00", "2025-11-25 10:00:00"
        rows = [{"城市": "德州", "监测时间": a}, {"城市": "潍坊", "监测时间": a},
                {"城市": "临沂", "监测时间": b}, {"城市": "潍坊", "监测时间": "待核实"}]
        valid = f"表1：城市:德州，监测时间:{a}；表2：城市:潍坊，监测时间:{b}"
        kept, diag = apply_filters(rows, valid)
        self.assertEqual(kept, [rows[0], rows[3]])
        self.assertTrue(diag["warnings"])
        for request in (f"表1：城市:德州，监测时间:{a}；表2：城市:潍坊",
                        f"表1：城市:德州，监测时间:{a}；表2：监测时间:{b}",
                        f"城市：德州、潍坊，监测时间：{a}和{b}",
                        f"城市：德州\n城市：潍坊\n监测时间：{a}\n监测时间：{b}"):
            with self.subTest(request=request):
                self.assertSkipped(rows, request)
        self.assertSkipped([{"城市": "德州", "创建时间": b}], valid)
        self.assertSkipped([{"监测时间": b, "站点": "德州"}], valid)

    def test_natural_periods_are_closed_and_include_leap_day(self):
        rows = [{"日期": day} for day in (
            "2023-12-31", "2024-01-01", "2024-02-01", "2024-02-29 23:59:59",
            "2024-03-31", "2024-04-01", "2024-06-30", "2024-12-31", "2025-01-01")]
        for request, expected, start, end in [
            ("只提取2024年2月的数据", rows[2:4], "2024/02/01", "2024/02/29"),
            ("2024-02", rows[2:4], "2024/02/01", "2024/02/29"),
            ("提取2024年第一季度记录", rows[1:5], "2024/01/01", "2024/03/31"),
            ("只保留2024年2季度的数据", rows[5:7], "2024/04/01", "2024/06/30"),
            ("Q2 2024", rows[5:7], "2024/04/01", "2024/06/30"),
            ("2024Q4", rows[7:8], "2024/10/01", "2024/12/31"),
            ("提取2024年度的记录", rows[1:8], "2024/01/01", "2024/12/31"),
            ("只提取2024年数据", rows[1:8], "2024/01/01", "2024/12/31"),
            ("从2024年2月到2024年3月", rows[2:5], "2024/02/01", "2024/03/31"),
            ("截至2024年2月", rows[:4], "", "2024/02/29"),
        ]:
            with self.subTest(request=request):
                kept, info = apply_filters(rows, request)
                self.assertEqual(kept, expected)
                self.assertEqual((info["start"], info["end"]), (start, end))
                self.assertTrue(info["date_filtered"])
                self.assertFalse(info["warnings"])

    def test_period_cells_and_split_calendar_fields_respect_precision(self):
        rows = [{"年月": value} for value in ("2025-01", "2025年2月", "2025/03", "2025年", "2026年")]
        kept, info = apply_filters(rows, "只提取2025年2月的数据")
        self.assertEqual(kept, [rows[1], rows[3]])
        self.assertTrue(info["warnings"])  # A year alone may overlap February.
        split = [{"年份": y, "月份": m} for y, m in [(2024, 2), (2025, "2月"), (2025, 3)]]
        self.assertEqual(apply_filters(split, "只提取2025年2月的数据")[0], split[1:2])
        split = [{"Year": y, "Quarter": q} for y, q in [(2024, "Q1"), (2025, 1), (2025, "二季度")]]
        self.assertEqual(apply_filters(split, "2025Q1")[0], split[1:2])
        yearly = [{"年度": y} for y in (2024, 2025, 2026)]
        self.assertEqual(apply_filters(yearly, "提取2025年数据")[0], yearly[1:2])

    def test_field_names_and_format_instructions_do_not_constrain_calendar_dates(self):
        rows = [{"日期": "2024-03-01", "2025年GDP": 6000}, {"日期": "2026-03-01", "2025年GDP": 3000}]
        for instruction in ("输出2025年GDP和2024年GDP这两个字段", "提取2025年GDP", "日期格式为2025年2月",
                            "日期格式为2025年2月1日", "输出结果为 JSON",
                            "提取日期。示例：2025年2月", "字段：城市、2025年度、2024年度"):
            with self.subTest(instruction=instruction):
                selected, info = apply_filters(rows, instruction)
                self.assertEqual(selected, rows)
                self.assertFalse(info["applied"])
        selected, info = apply_filters(rows, "2025年GDP超过5000")
        self.assertEqual(selected, rows[:1])
        self.assertFalse(info["date_filtered"])
        for instruction in ("2025年13月", "2025Q5", "2025年2月至3月", "排除2025年2月的记录", "2025年或2026年"):
            self.assertSkipped(rows, instruction)

    def assertSkipped(self, rows, request):
        selected, info = apply_filters(rows, request)
        self.assertEqual(selected, rows)
        self.assertFalse(info["applied"])
        self.assertTrue(info["warnings"])

    def test_locations_use_the_right_columns(self):
        rows = [{"地区": "华南", "城市名称": "广州市", "省份": "广东", "备注": "北京市"},
                {"地区": "华北", "城市名称": "北京", "省份": "北京", "备注": "广州市"}]
        for request, index in [("城市：广州", 0), ("城市为北京市的记录", 1), ("所在地区:华南", 0),
                               ("省份：广东省", 0), ("只提取北京市的数据", 1)]:
            with self.subTest(request=request):
                selected, _ = apply_filters(rows, request)
                self.assertEqual(selected, [rows[index]])
        self.assertSkipped([{"城市": "深圳市", "备注": "广东省"}], "只保留广东省的数据")
        self.assertSkipped([{"城市排名": 1, "地址": "上海"}], "城市：上海")
        self.assertSkipped([{"地区": "华东", "备注": "上海市"}], "城市：上海市")

    def test_province_and_threshold_combined_with_unit_scaling(self):
        rows = [{"省份": place, "GDP总量（亿元）": value} for place, value in (
            ("广东省", "5,000.00"), ("广东", "5000.01"), ("江苏", "6000"),
            ("广东", "0.51万亿元"), ("广东", "49000000万元"))]
        for request in ("只提取广东省 GDP 超过 5000 亿元的城市", "提取广东省GDP大于5000亿元的记录",
                        "省份为广东省，地区生产总值 > 0.5 万亿元", "广东省GDP超过5000亿元的城市"):
            with self.subTest(request=request):
                selected, info = apply_filters(rows, request)
                self.assertEqual(selected, [rows[1], rows[3]])
                self.assertTrue(info["province_filtered"] and info["numeric_filtered"])
                self.assertFalse(info["warnings"])

    def test_region_union_then_intersection_with_other_conditions(self):
        rows = [{"省份": p, "城市": c, "地区": r, "GDP（亿元）": v} for p, c, r, v in (
            ("广东省", "广州", "华南", 6000), ("江苏", "南京市", "华东", 7000),
            ("福建省", "福州市", "华东", 6500), ("广东", "深圳市", "华南", 5000))]
        for instruction in ("只提取广东省和江苏省 GDP 超过 5000 亿元的城市", "广东省、江苏省GDP > 5000",
                            "仅保留广东省或江苏省，GDP超过5000亿元", "省份：广东省，江苏省，GDP大于5000亿元",
                            "城市：广州或南京，GDP > 5000", "城市：广州 和 南京", "只提取广州市与南京市", "城市：广州，南京"):
            with self.subTest(instruction=instruction):
                selected, info = apply_filters(rows, instruction)
                self.assertEqual(selected, rows[:2])
                self.assertFalse(info["warnings"])
        selected, _ = apply_filters(rows, "地区为华南和华东，省份：江苏省、福建省")
        self.assertEqual(selected, rows[1:3])
        self.assertSkipped(rows, "只提取广东省和南京市")
        self.assertSkipped(rows, "GDP > 8000 或 城市：广州")

    def test_percentage_and_exact_decimal_comparison(self):
        rows = [{"增长率": val} for val in ("12.5%", "0.13", "12.49%", "1.5%", "15%")]
        selected, _ = apply_filters(rows, "增长率至少12.5%且低于15%")
        self.assertEqual(selected, rows[:2])
        rows = [{"Amount": value} for value in ("1,000.01", "1000.0101", "(1,000.02)", 0)]
        with localcontext() as context:
            context.prec = 4
            selected, _ = apply_filters(rows, "only rows where Amount is greater than 1000.01")
            self.assertEqual(selected, [rows[1]])
            selected, _ = apply_filters(rows, "Amount <= 0")
            self.assertEqual(selected, rows[2:])

    def test_separate_unit_column_scales_each_value_without_modifying_the_source(self):
        rows = [{"GDP": "5001", "单位": "万元"}, {"GDP": "5001", "单位": "亿元"},
                {"GDP": "0.51", "单位": "万亿元"}, {"GDP": "5000", "单位": "亿元"}]
        selected, diag = apply_filters(rows, "GDP 超过 5000 亿元")
        self.assertEqual(selected, rows[1:3])
        self.assertFalse(diag["warnings"])
        self.assertEqual(selected[-1]["GDP"], "0.51")
        amounts = [{"金额": "1", "币种": c} for c in ("人民币", "USD")]
        selected, diag = apply_filters(amounts, "金额超过100元")
        self.assertEqual(selected, amounts[1:])
        self.assertTrue(diag["warnings"])

    def test_unrecognized_or_mixed_units_report_for_review(self):
        rows = [{"金额（万元）": value} for value in ("1.2", "待确认", "$12.50", "0.9")]
        selected, info = apply_filters(rows, "金额 >= 10000元")
        self.assertEqual(selected, rows[:3])
        self.assertTrue(info["warnings"])
        self.assertSkipped([{"金额（元）": 300, "金额（万元）": 2}], "金额大于10元")
        self.assertSkipped([{"人均GDP": 100}], "GDP大于500亿元")
        self.assertSkipped([{"GDP": 100}], "人均GDP大于500元")

    def test_include_exclude_searches_values_not_headers_or_provenance(self):
        rows = [{"名称": "采购计划", "备注": "", "来源文件": "取消.docx"},
                {"名称": "采购通知", "备注": "取消", "来源文件": "a.docx"},
                {"名称": "会议", "备注": "采购", "来源文件": "b.docx"}]
        for request in ("名称包含采购，排除取消记录", "名称包含“采购”的记录，并排除“取消”",
                        "名称 contains 采购 and exclude 取消"):
            with self.subTest(request=request):
                selected, _ = apply_filters(rows, request)
                self.assertEqual(selected, rows[:1])
        selected, _ = apply_filters(rows, "包含采购，排除取消")
        self.assertEqual(selected, [rows[0], rows[2]])
        selected, _ = apply_filters(rows, "名称包含关键词采购，排除关键字取消")
        self.assertEqual(selected, rows[:1])
        selected, _ = apply_filters(rows, "只保留会议记录")
        self.assertEqual(selected, rows[2:])
        self.assertSkipped([{"状态": "已审批"}, {"状态": "已付款"}], "备注包含已审批的记录")

    def test_status_shorthand_uses_exact_values_and_the_correct_column(self):
        rows = [{"结论": "合格"}, {"结论": "不合格"}, {"结论": "待复核", "备注": "合格后复检"}]
        for instruction in ("只保留合格记录", "仅提取合格的数据", "结论为合格", "只保留结论=合格的记录", "只提取结论为合格的记录"):
            with self.subTest(instruction=instruction):
                selected, info = apply_filters(rows, instruction)
                self.assertEqual(selected, rows[:1])
                self.assertFalse(info["warnings"])
        self.assertEqual(apply_filters(rows, "排除合格记录")[0], rows[1:])
        self.assertEqual(apply_filters(rows, "只保留不合格记录")[0], rows[1:2])
        self.assertEqual(apply_filters(rows, "结论包含合格")[0], rows[:2])
        self.assertEqual(apply_filters(rows[1:], "只保留合格记录")[0], [])
        self.assertSkipped(rows, "只保留合格或不合格记录")
        self.assertSkipped([{"审核状态": "合格", "复检结论": "不合格"}], "只保留合格记录")
        self.assertSkipped([{"备注": "合格"}], "只保留合格记录")

    def test_period_region_and_status_can_be_combined(self):
        rows = [{"日期": d, "检验结果": s, "省份": p} for d, s, p in (
            ("2025-01-01", "合格", "广东"), ("2025-02-15", "合格", "广东"),
            ("2025-02-15", "不合格", "江苏"), ("2025-02-16", "合格", "福建"))]
        selected, info = apply_filters(rows, "只保留2025年2月合格的记录，省份：广东省和江苏省")
        self.assertEqual(selected, rows[1:2])
        self.assertFalse(info["warnings"])

    def test_partial_or_missing_evidence_is_not_a_known_mismatch(self):
        rows = [{"省份": "广东", "GDP": 5100}, {"省份": "广东"}, {"GDP": "未知"},
                {"省份": "广东", "GDP": 5000}, {"省份": "江苏", "GDP": 5200}]
        result, diag = apply_filters(rows, "只提取广东省 GDP 超过 5000 亿元的城市")
        self.assertEqual(result, rows[:3])
        self.assertTrue(diag["warnings"])
        self.assertEqual(diag["after_count"], 3)

    def test_complex_or_negated_conditions_do_not_apply_the_opposite(self):
        rows = [{"城市": "北京", "日期": "2025-01-15", "GDP": "5000"},
                {"城市": "上海", "日期": "2025-02-15", "GDP": "9000"}]
        for instruction in ("排除城市为北京市的记录", "排除2025-01-01到2025-01-31的明细",
                            "GDP > 8000 或 GDP < 5500", "不要按日期过滤 2025-01-15"):
            with self.subTest(instruction=instruction):
                self.assertSkipped(rows, instruction)

    def test_samples_output_hints_and_field_names_are_not_filters(self):
        rows = [{"城市": "广州", "GDP": "100", "日期": "2025-01-15"}]
        instructions = "只提取城市、GDP、日期三个字段"
        for suffix in ("。例如：城市：北京，日期 2024-01-01，GDP > 200",
                       "\n===== A23 系统学习：人工确认标准样本 =====\n城市：北京，GDP > 200",
                       "\n【输出模板字段】\n[\"GDP > 200\",\"城市：北京\"]", "；字段包含：城市、GDP、日期",
                       "。Example: Date = 2024-01-01, GDP > 200", "，包含日期字段",
                       "。Include all rows", "，包含所属省份、城市、人口在内的字段"):
            with self.subTest(suffix=suffix):
                selected, info = apply_filters(rows, instructions + suffix)
                self.assertEqual(selected, rows)
                self.assertFalse(info["applied"])
        self.assertEqual(user_instructions("金额>50\n【输出模板字段】金额>100"), "金额>50")


if __name__ == "__main__":
    unittest.main()
