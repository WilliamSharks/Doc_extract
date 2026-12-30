"""Offline native-table routing, fidelity and resource limits."""

import codecs
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from tests.isolated_runtime import TEST_ROOT, offline_network
from backend import structured_input as native
from backend.extraction import extract_source, model_result, with_examples
from backend.parser import DocumentReadError
from backend.requirement_filters import apply_filters


class StructuredInputTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))

    def read(self, data, requirement="", headers=(), *, ext="csv"):
        path = self.directory / ("records." + ext)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return native.read_structured(path, requirement, headers)

    def test_csv_preserves_embedded_delimiters_quotes_newlines_and_identical_rows(self):
        text = '编号,项目,金额,备注\r\n001,"A, ""B""",009.500,"上\r\n下"\r\n001,"A, ""B""",009.500,"上\r\n下"\r\n002,,,0'
        row = {"编号": "001", "项目": 'A, "B"', "金额": "009.500", "备注": "上\r\n下"}
        expected = [row, row, {"编号": "002", "项目": "", "金额": "", "备注": "0"}]
        for encoding in ("utf-8-sig", "utf-16", "gb18030"):
            with self.subTest(encoding=encoding):
                rows = self.read(text.encode(encoding), "请提取所有记录", ext="CSV")
                self.assertEqual(rows, expected)
                self.assertEqual(rows[0].source_text, '001,"A, ""B""",009.500,"上\r\n下"')
                self.assertEqual(rows[0].source_header, "编号,项目,金额,备注")
                self.assertEqual(model_result(rows, "records.csv")["rows"], expected)

    def test_json_numbers_are_exact_and_null_cells_follow_the_common_result_contract(self):
        text = r'[{"ID":"001","Qty":0,"Gross":1.0223000000000000010,"Code":12345678901234567890123,' \
               r'"Value":null,"Ratio":1.700E-20,"Text":"line\n\"two\"\\","Other":-0}]'
        for container in (text, '{"records":' + text + '}'):
            rows = self.read(container.encode("utf-8-sig"), "Extract all rows", ext="json")
            result = model_result(rows, "records.json")
            self.assertEqual(result["rows"], [{
                "ID": "001", "Qty": 0, "Gross": "1.0223000000000000010", "Code": "12345678901234567890123",
                "Value": "", "Ratio": "1.700E-20", "Text": 'line\n"two"\\', "Other": "-0",
            }])

    def test_json_envelopes_preserve_escaped_keys_reordered_fields_and_repeats(self):
        rows = [{"Name": "赵", "Note": '[,"value"]'}, {"Note": '[,"value"]', "Name": "赵"}]
        for key in ("rows", "data", "records", "items", "result"):
            with self.subTest(key=key):
                actual = self.read(json.dumps({key: rows}).encode("utf-16"), "提取所有字段", ext="JSON")
                self.assertEqual(actual, rows)
                self.assertEqual(list(actual[0]), ["Name", "Note"])
                self.assertEqual([r.source_text for r in actual], [json.dumps(row) for row in rows])

    def test_json_source_preserves_escaped_braces_numbers_whitespace_and_keys(self):
        raw = '{\r\n "ID": "A\\\"}{", "Value" : 0.1010e2 , "备注" : "\\u4f60" }'
        data = '{"records": [ ' + raw + ', ' + raw + ' ]}'
        rows = self.read(data, "Extract ID", ext="json")
        self.assertEqual([r.source_text for r in rows], [raw, raw])
        self.assertEqual(rows, [{"ID": 'A"}{'}] * 2)

    def test_column_selection_in_both_languages_drops_unrequested_fields(self):
        data = "ID,Code,Amount,Region,Date\n01,A100,0,North,2026-05-01"
        rows = self.read(data, "Extract Code, Region, Amount, Date")
        self.assertEqual(list(rows[0]), ["Code", "Region", "Amount", "Date"])
        self.assertEqual(rows[0]["Amount"], "0")
        chinese = self.read('[{"城市":"西安","省份":"陕西","地区":"西北","金额":23}]',
                            "请只提取省份、城市和金额。", ext="json")
        self.assertEqual(list(chinese[0]), ["省份", "城市", "金额"])
        self.assertNotIn("地区", chinese[0])

    def test_projection_keeps_record_and_physical_line_numbers_out_of_data(self):
        csv = '"ID",Note\r\n\r\n01,"one\r\ntwo"\r\n02,"three"\r\n\r\n02,"three"'
        rows = self.read(csv, "Extract ID")
        self.assertEqual(rows[0].source_header, '"ID",Note')
        self.assertEqual(rows[0].source_text, '01,"one\r\ntwo"')
        self.assertEqual([(r.source_index, r.line_index) for r in rows], [(0, 2), (1, 4), (2, 6)])
        original = [{"ID": "01"}, {"ID": "02"}, {"ID": "02"}]
        self.assertEqual(json.loads(json.dumps(rows)), original)
        records = self.read(json.dumps(original), ext="json")
        self.assertEqual([(r.source_index, r.line_index) for r in records], [(0, None), (1, None), (2, None)])
        self.assertTrue(all(isinstance(row, native.StructuredRow) for row in records))

    def test_projection_preserves_real_rows_even_if_the_requested_field_is_empty(self):
        source = [{"ID": value, "Note": None} for value in (0, False, None, "", " ", "001")]
        records = self.read(json.dumps(source), "Extract Note", ext="json")
        self.assertEqual([row.has_data for row in records], [True, True, False, False, False, True])
        self.assertEqual(records, [{"Note": None}] * len(source))
        records = self.read('ID,Note\n0,\n,\n001,""', "Extract Note")
        self.assertEqual([row.has_data for row in records], [True, False, True])
        self.assertEqual(records, [{"Note": ""}] * 3)

    def test_template_and_date_filter_keep_fields_needed_after_extraction(self):
        request = "只提取 2025-02-01 至 2025-02-28 的明细，每笔一行"
        data = "ID,Date,Amount\n001,2025-01-31,2\n001,2025-02-15,2\n001,2025-03-01,3"
        rows = self.read(data, request, ["ID", "Amount"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(apply_filters(rows, request)[0], [{"ID": "001", "Date": "2025-02-15", "Amount": "2"}])
        self.assertIsNone(self.read(data, request, ["ID", "Contact"]))
        self.assertIsNone(self.read(data, "Extract ID", ["ID", "Amount"]))
        self.assertIsNone(self.read(data.replace("Date", "Label"), request))

    def test_plain_template_requests_keep_all_rows_and_trace_without_calling_model(self):
        template = self.directory / "template.xlsx"
        workbook = Workbook()
        workbook.active.append(["金额", "姓名"])
        workbook.save(template)
        workbook.close()
        expected = [{"Name": "甲", "ID": "001", "Amount": "007.500"}] * 2
        analyze = Mock(side_effect=AssertionError("Unexpected model request"))
        for ext, text in (("csv", "Name,ID,Amount\n甲,001,007.500\n甲,001,007.500"),
                          ("json", json.dumps({"rows": expected}))):
            path = self.directory / ("rows." + ext)
            path.write_text(text, encoding="utf-8")
            baseline = None
            for task in ("按模板提取", "请按模板提取", "请按模板填表", "自动填表", "请按照模板字段提取全部明细。",
                         "麻烦帮我按照模板自动填写表格！", "请按模板填表，每条一行", "Please fill in the template."):
                with self.subTest(ext=ext, task=task):
                    result = extract_source(str(path), path.name, "ollama", task, str(template), "", analyze)
                    self.assertEqual(result["extraction_method"], "native_" + ext)
                    self.assertEqual(result["rows"], expected)
                    self.assertEqual(result["columns"], ["Name", "ID", "Amount"])
                    self.assertEqual(result["template_header_map"], {"金额": "Amount", "姓名": "Name"})
                    self.assertEqual(result["parse_validation"]["blank_cells"], 0)
                    self.assertEqual([i["source_block"] for i in result["trace_items"]],
                                     ["record-0"] * 3 + ["record-1"] * 3)
                    if baseline is None:
                        baseline = result["trace_items"]
                    self.assertEqual(result["trace_items"], baseline)
        analyze.assert_not_called()

    def test_fill_shortcut_requires_unambiguous_mapping_and_a_complete_instruction(self):
        headers = ["姓名", "金额"]
        for task in ("请按模板提取", "请按模板填表", "自动填表"):
            with self.subTest(task=task):
                self.assertEqual(native.local_columns(task, headers, headers), headers)
                self.assertIsNone(native.local_columns(task, headers, headers, allow_template_fill=False))
                self.assertFalse(native.can_extract_locally(task, [], headers))
                self.assertFalse(native.can_extract_locally(task, headers, ["Name", "Full name", "金额"]))
                self.assertFalse(native.can_extract_locally(task, headers, ["姓名", "金额（美元）"]))
                self.assertFalse(native.can_extract_locally(task, ["姓名", "姓名"], headers))
                self.assertFalse(native.can_extract_locally(with_examples("其他要求", task), headers, headers))
                for suffix in ("，仅保留第一行", "，换算为万元", "后按金额排名", "并补齐缺失数据", "\n人工样本"):
                    self.assertFalse(native.can_extract_locally(task + suffix, headers, headers))
        self.assertFalse(native.can_extract_locally("Fill in the form and calculate totals", headers, headers))

    def test_local_route_needs_the_entire_filter_and_no_additional_semantics(self):
        columns = ["省份", "城市", "GDP（亿元）"]
        request = "只提取广东省 GDP 超过 5000 亿元的城市"
        self.assertTrue(native.can_extract_locally(request, [], columns))
        self.assertFalse(native.can_extract_locally(request, [], columns[1:]))
        for instruction in (request + "并排名", request + "，计算平均值", "筛选发达地区",
                            "提取城市、人口", "按城市汇总 GDP", "提取 GDP > 5000 或 GDP < 2000 的城市",
                            "Extract the top 10 records", "extract City then summarize", "Translate to French",
                            with_examples("提取所有记录", "提取所有记录\n人工样本")):
            with self.subTest(instruction=instruction):
                self.assertFalse(native.can_extract_locally(instruction, [], columns))

    def test_simple_period_status_and_parallel_places_use_the_shared_filter(self):
        data = ("日期,结论,省份,城市,GDP（亿元）\n2025-02-12,合格,广东省,广州市,5001\n"
                "2025-03-22,不合格,江苏省,苏州市,7000\n2025-04-01,待复核,福建省,厦门市,6500")
        for instruction, expected in (
            ("只保留2025年2月的记录", ["广州市"]),
            ("提取2025年第一季度记录", ["广州市", "苏州市"]),
            ("只保留合格记录", ["广州市"]),
            ("只提取结论为不合格的记录", ["苏州市"]),
            ("只提取广东省和江苏省 GDP 超过 5000 亿元的城市", ["广州市", "苏州市"]),
            ("城市：广州市、厦门市", ["广州市", "厦门市"]),
        ):
            with self.subTest(instruction=instruction):
                rows = self.read(data, instruction)
                self.assertIsNotNone(rows)
                filtered, _ = apply_filters(rows, instruction)
                self.assertEqual([r["城市"] for r in filtered], expected)
        for instruction in ("只提取广东省和江苏省并汇总", "提取2025年第一季度数据并按城市排名",
                            "筛选结论为合格或待复核", "只提取2025年13月的记录"):
            with self.subTest(instruction=instruction):
                self.assertIsNone(self.read(data, instruction))

    def test_uncertain_csv_or_unsupported_sources_defer_to_model(self):
        for text in ("ID,Name", "ID\n01\n02", "ID,ID\n01,02", "ID, id \n01,02", "ID,\n01,02",
                     'ID,Name\n01,"unterminated', 'ID,Name\n01,un"quoted', "01,12\n02,14",
                     "ID,Name\n01,A\n02,B,C", "ID,Name\n01,A\n02", "ID,Name\n01,A\x00",
                     "Alice,London\nBob,Paris", "A123,North\nA124,East"):
            with self.subTest(text=text):
                self.assertIsNone(self.read(text))
        self.assertIsNone(self.read("ID,Amount\n01,2", ext="txt"))

    def test_ambiguous_nested_and_malformed_json_are_never_partly_extracted(self):
        for text in ('[{"ID":1,"ID":2}]', '[{"ID":1," ID ":2}]', '[{"ID":1,"id":2}]',
                     '[{"ID":1},{"other":2}]', '[{"Amount":true},null]', '[{"key":NaN}]',
                     '[{"key":Infinity}]', '[{"ID":1},{"ID":{"value":"2"}}]', '[{"ID":[1,2]}]',
                     '{"rows":[{"ID":"001"}],"meta":4}', '{"unknown":[{"ID":"001"}]}',
                     '{"ID":"001"}', '[{"ID":1},', '[{"ID":"\\ud800"}]', '[{"":1}]'):
            with self.subTest(text=text):
                self.assertIsNone(self.read(text, ext="json"))

    def test_exceeding_limits_fails_without_truncation_or_model_fallback(self):
        data = {"csv": "ID,Name\n01,Foo\n02,Bar", "json": '[{"ID":"01","Name":"Foo"},{"ID":"02","Name":"Bar"}]'}
        for ext, text in data.items():
            for key, limit in (("MAX_BYTES", 4), ("MAX_COLUMNS", 1), ("MAX_ROWS", 1),
                               ("MAX_CELLS", 3), ("MAX_FIELD_CHARS", 2)):
                with self.subTest(key=key, ext=ext), patch.object(native, key, limit):
                    with self.assertRaisesRegex(DocumentReadError, "limit"):
                        self.read(text, ext=ext)
        with self.assertRaises(DocumentReadError):
            self.read(codecs.BOM_UTF16_LE + b"\xff")


if __name__ == "__main__":
    unittest.main()
