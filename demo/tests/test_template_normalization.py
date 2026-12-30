"""Offline regression tests for daily reports and unrelated templates."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from docx import Document

from tests.isolated_runtime import TEST_ROOT, offline_network
from backend.requirement_filters import apply_filters
from backend.template_normalization import normalize_template_rows, separate_measure_notes


HEADERS = ["地区", "大洲", "人口", "每日检测数", "病例数"]


class MeasureNotesTests(unittest.TestCase):
    def test_review_status_is_kept_outside_a_matching_scalar_column(self):
        name = "产值（万元）"
        values = ["-2,058.00（修订值）", "39万元(核定值)", "1亿元（修正值）",
                  "35（含税）", "105（备注 20）", "约1（调整后）"]
        result = dict(mode="rows", rows=[{name: v, "说明": v} for v in values],
                      template_header_map={name: name, "说明": "说明"})
        unchanged = deepcopy(result)
        separate_measure_notes(result, "请保留原文")
        self.assertEqual(result, unchanged)
        separate_measure_notes(result, "")
        self.assertEqual([r[name] for r in result["rows"]], ["-2,058.00", "39万元", *values[2:]])
        self.assertEqual([r["说明"] for r in result["rows"]], values)
        self.assertEqual([n["original"] for n in result["template_normalization"]["measure_notes"]], values[:2])


def fixture():
    rows = [
        {"地区": "海岚国", "大洲": "Europe（欧洲）", "日期": "2024 年 2 月 29 日", "病例数": "11 例"},
        {"地区": "晴川省", "大洲": "", "日期": "2 月 29 日", "病例数": "新增 6 例本土确诊病例",
         "人口": "约 15 万", "每日检测数": "约 600 份"},
        {"地区": "湖滨市", "日期": "2 月 29 日", "病例数": "无本土新增确诊病例，新增 7 例境外输入无症状感染者",
         "人口": "12 万余人", "每日检测数": "400份"},
        {"地区": "青桥州", "大洲": "欧洲", "日期": "2024-02-29", "病例数": "新增2例境外输入、3例内港疫情关联本土病例",
         "人口": "9 万", "每日检测数": "80 份"},
    ]
    paragraphs = [
        "2024 年 2 月 29 日，地处Europe（欧洲）的海岚国各地报告，全国新增确诊病例 11 例。",
        "晴川省当日检测约 600 份，2 月 29 日新增 6 例本土确诊病例。",
        "湖滨市 2 月 29 日无本土新增确诊病例，新增 7 例境外输入无症状感染者。",
        "青桥州 2 月 29 日新增2例境外输入、3例内港疫情关联本土病例。",
    ]
    result = dict(mode="rows", columns=[*HEADERS, "日期"], rows=rows, row_count=len(rows))
    source = {"cell_index": {"__blocks__": [dict(type="paragraph", text=p) for p in paragraphs]}}
    return result, source


def compact_fixture():
    result, source = fixture()
    for row, scalar in zip(result["rows"], ["11", 6, "0", "5例"]):
        row["病例数"] = scalar
    result["rows"][1].update({"大洲": "Europe（欧洲）", "日期": "2024-02-29"})
    blocks = source["cell_index"]["__blocks__"]
    for i, block in enumerate(blocks):
        block["selector"] = f"p{i}"
    blocks[1]["text"] = "晴川省2月29日报告6例本土确诊病例，当日核酸检测量达600份。"
    blocks[2]["text"] = ("湖滨市2月29日无本土新增确诊病例，新增7例境外输入无症状感染者"
                         "（均为本市报告，来自甲地、乙地），单日检测量400份。")
    return result, source


class TemplateNormalizationTests(unittest.TestCase):
    def test_disputed_heading_or_subregion_never_rewrites_a_detail(self):
        for scenario in ("negative", "correction", "conflict", "county", "shared_anchor"):
            with self.subTest(scenario=scenario):
                result, source = compact_fixture()
                blocks = source["cell_index"]["__blocks__"]
                result["rows"][2]["病例数"] = "7"
                if scenario == "negative":
                    blocks[0]["text"] = blocks[0]["text"].replace("全国", "并非全国")
                elif scenario == "correction":
                    blocks.append({"type": "paragraph", "text": "更正，新增7例确诊病例。"})
                elif scenario == "conflict":
                    blocks[0]["text"] += "实际新增确诊病例18例。"
                elif scenario == "county":
                    blocks[1]["text"] = blocks[1]["text"].replace("晴川省", "晴川省北桥县")
                else:
                    result["rows"][3]["地区"] = "晴川省北桥县"
                    blocks[1]["text"] = blocks[1]["text"].replace("晴川省", "晴川省北桥县")
                before = deepcopy(result)
                normalize_template_rows(result, HEADERS, source=source)
                self.assertEqual(result, before)

    def test_other_category_only_corrected_with_an_independent_matching_total(self):
        for value, total, expected in (("7", "11", True), ("6", "11", False),
                                       ("7", "10", False), ("7", "18", False)):
            with self.subTest(value=value, total=total):
                result, source = compact_fixture()
                heading = source["cell_index"]["__blocks__"][0]
                heading["text"] = heading["text"].replace("11", total)
                result["rows"][0]["病例数"] = total
                result["rows"][2]["病例数"] = value
                before = deepcopy(result)
                normalize_template_rows(result, HEADERS, source=source)
                if expected:
                    self.assertEqual(len(result["rows"]), 3)
                    self.assertEqual(result["rows"][1]["病例数"], "0例")
                    self.assertEqual(result["template_normalization"]["excluded_other_count"],
                                     {"row_index": 1, "original": "7"})
                else:
                    self.assertEqual(result, before)

    def test_split_country_and_region_require_unique_source_anchors(self):
        for auxiliary in ("晴川省", "湖滨市", "异地省", ""):
            with self.subTest(auxiliary=auxiliary):
                result, source = compact_fixture()
                headers = ["国家/地区", *HEADERS[1:]]
                result["columns"] = [*headers, "日期", "地区"]
                for row in result["rows"]:
                    row["国家/地区"] = row.pop("地区")
                result["rows"][1].update({"国家/地区": "海岚国", "地区": auxiliary})
                before = deepcopy(result)
                normalize_template_rows(result, headers, source=source)
                if auxiliary == "晴川省":
                    self.assertEqual(result["rows"][0]["国家/地区"], "晴川省")
                    self.assertEqual(result["template_normalization"]["regional_names"], 1)
                else:
                    self.assertEqual(result, before)

    def test_corrected_count_follows_filtered_detail(self):
        from backend.extraction import _filter_result
        for predicate, retained in (("人口 < 13", True), ("人口 > 13", False)):
            with self.subTest(predicate=predicate):
                result, source = compact_fixture()
                result["rows"][2]["病例数"] = "7"
                for row, value in zip(result["rows"][1:], ("15", "12", "9")):
                    row["人口"] = value
                normalize_template_rows(result, HEADERS, source=source)
                _filter_result(result, predicate)
                audit = result["template_normalization"].get("excluded_other_count")
                if retained:
                    self.assertEqual(audit["row_index"], 0)
                    self.assertEqual(result["rows"][0]["地区"], "湖滨市")
                else:
                    self.assertIsNone(audit)

    def test_compact_counts_are_proved_by_the_dated_descriptions(self):
        result, source = compact_fixture()
        normalize_template_rows(result, HEADERS, source=source)
        self.assertEqual([r["病例数"] for r in result["rows"]], [6, "0", "5例"])
        self.assertEqual([r["大洲"] for r in result["rows"]], ["Europe（欧洲）", "欧洲", "欧洲"])
        self.assertEqual(result["template_normalization"]["completed_dates"], 1)
        for row in result["rows"]:
            self.assertEqual(source["_inherited_blocks"][id(row)], {"大洲": "p0", "日期": "p0"})
        for description in ["无疫情新增", "实现新增确诊、新增疑似、新增死亡、境外输入病例“全零报告”",
                            "无新增确诊病例，仅存3例疑似病例", "零新增确诊病例"]:
            with self.subTest(description=description):
                result, source = compact_fixture()
                source["cell_index"]["__blocks__"][2]["text"] = f"湖滨市2月29日{description}。"
                normalize_template_rows(result, HEADERS, source=source)
                self.assertEqual(len(result["rows"]), 3)

    def test_compact_counts_cannot_match_incidental_or_contradictory_numbers(self):
        for statement in [
            "新增16例本土确诊病例", "累计确诊6例", "报告6例疑似病例", "新增6例无症状感染者",
            "新增确诊病例7例，检测6份", "新增6例确诊病例，更正为7例", "新增6例确诊病例。另有1例确诊病例",
            "新增6例本土病例，另有1例境外输入确诊病例", "新增6例确诊病例，检测6份。该数字待核实",
            "检测6份", "6例", "新增6至8例确诊病例", "无新增确诊病例，仅存6例疑似病例",
        ]:
            with self.subTest(statement=statement):
                result, source = compact_fixture()
                source["cell_index"]["__blocks__"][1]["text"] = f"晴川省人口6万，2月29日{statement}。"
                snapshot = deepcopy(result)
                normalize_template_rows(result, HEADERS, source=source)
                self.assertEqual(result, snapshot)
                self.assertNotIn("_inherited_blocks", source)

    def test_inherited_fields_point_to_the_report_paragraph_after_filtering(self):
        from backend.embedded import docx_backend as word

        result, source = fixture()
        with offline_network(), tempfile.TemporaryDirectory(dir=TEST_ROOT) as folder:
            path = Path(folder) / "report.docx"
            document = Document()
            document.add_paragraph("日报")
            document.add_paragraph()  # Paragraph IDs differ from list offsets.
            for block in source["cell_index"]["__blocks__"]:
                document.add_paragraph(block["text"])
            document.save(path)
            prepared = word.docx_build_source_trace_document(str(path), path.name)
            normalize_template_rows(result, HEADERS, source=prepared)
            detail = result["rows"][1]
            self.assertEqual(prepared["_inherited_blocks"][id(detail)], {"大洲": "p2", "日期": "p2"})
            self.assertNotIn("_inherited_blocks", result)
            result["rows"] = [detail]
            # A matching table value must not override an inherited paragraph.
            prepared["cell_index"]["欧洲"] = "t0-r1-c1"
            word.docx_attach_trace_bundle_to_result(result, str(path), path.name, prepared=prepared, repair=False)
        self.assertNotIn("_inherited_blocks", prepared)
        self.assertNotIn("_inherited_blocks", result["source_document"])
        traces = {item["field"]: item for item in result["trace_items"]}
        for field in ("大洲", "日期"):
            self.assertEqual(traces[field]["row_index"], 0)
            self.assertEqual(traces[field]["source_block"], "p2")
            self.assertEqual(traces[field]["source_selector"], "")
            self.assertEqual(traces[field]["source_row_selector"], "")
            self.assertEqual(traces[field]["source_context"], "")
        self.assertEqual(traces["地区"]["source_block"], "p4")

    def test_single_day_report_and_filtering(self):
        result, source = fixture()
        details = result["rows"][1:]
        result["numeric_source_repair"] = {"items": [{"row_index": 0}, {"row_index": 2}]}
        normalize_template_rows(result, HEADERS, source=source)
        self.assertEqual(result["row_count"], 3)
        self.assertEqual(result["numeric_source_repair"]["items"], [{"row_index": 1}])
        self.assertEqual(result["template_normalization"], {
            "case_counts": 3, "inherited_continents": 2, "completed_dates": 2, "summaries_removed": 1,
        })
        self.assertEqual([r["病例数"] for r in details], ["6例", "0例", "5例"])
        self.assertEqual([r["人口"] for r in details], ["约 15 万", "12 万余人", "9 万"])
        for i, row in enumerate(result["rows"]):
            self.assertIs(row, details[i])
            self.assertEqual(row["日期"], "2024-02-29")
            self.assertEqual(row["大洲"], "欧洲")
        filtered, diag = apply_filters(details, "只提取2024/3/1到2024/3/2的数据")
        self.assertEqual(filtered, [])
        self.assertEqual(diag["warnings"], [])
        snapshot = deepcopy(result)
        normalize_template_rows(result, HEADERS, source=source)
        self.assertEqual(result, snapshot)

    def test_clear_case_descriptions(self):
        examples = {
            "零新增确诊、疑似与无症状感染者，仅 3 例境外输入无症状感染者解除隔离": "0例",
            "无新增确诊病例，仅存 1 例疑似病例": "0例",
            "新增确诊、新增疑似、新增死亡、境外输入病例 “全零报告”": "0例",
            "无疫情新增": "0例",
            "无新增确诊与疑似病例": "0例",
            "新增确诊病例 12 例，新增 9 例无症状感染者": "12例",
            "新增4例确诊病例": "4例",
            "新增2例本土确诊病例、1例境外输入确诊病例": "3例",
        }
        rows = [{"新增确诊病例数": text} for text in examples]
        normalize_template_rows(dict(mode="rows", rows=rows), ["新增确诊病例数"])
        self.assertEqual([r["新增确诊病例数"] for r in rows], list(examples.values()))

    def test_ambiguous_or_partial_counts_are_not_totals(self):
        examples = ["疑似4例", "无症状感染者5例", "累计确诊23例", "新增约3例", "1至3例", "新增3例或5例",
                    "无本土新增确诊病例，新增4例境外输入无症状感染者", "无新增确诊病例，新增2例确诊病例",
                    "2例境外输入确诊病例", "新增3例本土确诊病例（另有2例正在核实）",
                    "新增1例本土确诊病例、2例本土病例", "新增2例本土病例，其中1例重症",
                    "新增2例境外输入无症状感染者、3例本土病例", "", None, 0, 17, "0", "0004", "6例"]
        result = {"mode": "rows", "rows": [{"新增确诊数": text} for text in examples]}
        before = deepcopy(result)
        normalize_template_rows(result, ["新增确诊数"])
        self.assertEqual(result, before)

    def test_preserve_summary_when_source_or_group_is_uncertain(self):
        for scenario in ("absent", "different_day", "different_year", "invalid_day", "multiple_years",
                         "multiple_days", "other_country", "conflicting_continent", "two_totals",
                         "unrelated_heading", "missing_quote", "sum_mismatch", "repeated_region",
                         "full_parent", "requested_summary", "ambiguous_case"):
            with self.subTest(scenario=scenario):
                result, source = fixture()
                rows = result["rows"]
                blocks = source["cell_index"]["__blocks__"]
                requirement = ""
                if scenario == "absent":
                    source = None
                elif scenario == "different_day":
                    rows[1]["日期"] = "2 月 28 日"
                elif scenario == "different_year":
                    rows[-1]["日期"] = "2020-02-29"
                elif scenario == "invalid_day":
                    rows[-1]["日期"] = "2024-02-30"
                elif scenario == "multiple_years":
                    blocks[1]["text"] += "另附 2020 年 2 月 29 日数据。"
                elif scenario == "multiple_days":
                    blocks[1]["text"] += "另附 3 月 1 日资料。"
                elif scenario == "other_country":
                    rows[1]["地区"] = "海洋国"
                elif scenario == "conflicting_continent":
                    rows[1]["大洲"] = "南美洲"
                elif scenario == "two_totals":
                    blocks.append(blocks[0])
                elif scenario == "unrelated_heading":
                    blocks[0]["text"] = "2024年2月29日，海岚国新闻报道，欧洲某国全国新增确诊病例11例。"
                elif scenario == "missing_quote":
                    blocks[1]["text"] = "晴川省2月29日新增16例本土确诊病例。"
                elif scenario == "sum_mismatch":
                    rows[0]["病例数"] = "12例"
                    blocks[0]["text"] = blocks[0]["text"].replace("11", "12")
                elif scenario == "repeated_region":
                    rows[2]["地区"] = rows[1]["地区"]
                elif scenario == "full_parent":
                    rows[0]["每日检测数"] = "30000份"
                elif scenario == "requested_summary":
                    requirement = "全国汇总也要保留"
                elif scenario == "ambiguous_case":
                    rows[2]["病例数"] = "疑似7例"
                dates = [r["日期"] for r in rows]
                normalize_template_rows(result, HEADERS, requirement, source=source)
                self.assertEqual(len(result["rows"]), 4)
                self.assertEqual([r["日期"] for r in rows], dates)
                self.assertFalse(rows[2].get("大洲"))
                self.assertEqual(rows[1]["病例数"], "新增 6 例本土确诊病例")

    def test_unrelated_templates_and_explicit_requests_are_untouched(self):
        for headers, requirement in [
            ([], ""), (["病例数"], ""), (["病例说明"], ""), (["每日检测数"], ""),
            (HEADERS, "保留原文"), (HEADERS, "提取累计病例数"), (HEADERS, "仅统计本土病例"),
        ]:
            result, source = fixture()
            snapshot = deepcopy(result)
            normalize_template_rows(result, headers, requirement, source=source)
            self.assertEqual(result, snapshot)
        fields = {"mode": "fields", "fields": {"新增确诊数": {"value": "无新增病例"}}}
        before = deepcopy(fields)
        normalize_template_rows(fields, ["新增确诊数"])
        self.assertEqual(fields, before)
