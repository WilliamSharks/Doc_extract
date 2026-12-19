import json
import unittest

from tests.isolated_runtime import load_test_app


class ModelJsonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = load_test_app()
        cls.parsers = {
            "excel": app.excel_parse_llm_json,
            "docx": app.docx_parse_llm_json,
            "pdf": app.pdf_parse_llm_json,
        }

    def test_valid_keys_and_quoted_values_survive_model_wrappers(self):
        expected = [{"标签：甲，乙": '报价："甲，乙",] ,} \\ 路径', "quote": "前\u200b中\ufeff后"}]
        raw = json.dumps(expected, ensure_ascii=False)
        for name, parse in self.parsers.items():
            for response in (raw, "\ufeff" + raw, f"说明\n```JSON\n{raw}\n```\n结束"):
                with self.subTest(parser=name, response=response):
                    self.assertEqual(parse(response), expected)

    def test_repair_only_changes_separators_outside_strings(self):
        raw = r'[{"名称"："张三，\"甲：乙\",}，]"，"路径"："C:\\"，"数量":0,  }， ]'
        expected = [{"名称": '张三，"甲：乙",}，]', "路径": "C:\\", "数量": 0}]
        for name, parse in self.parsers.items():
            with self.subTest(parser=name):
                self.assertEqual(parse(raw), expected)

    def test_invalid_responses_do_not_expose_model_text(self):
        for name, parse in self.parsers.items():
            for response in (None, "", "\u200b\ufeff ", "123", "private document excerpt"):
                with self.subTest(parser=name, response=response):
                    with self.assertRaises(ValueError) as error:
                        parse(response)
                    self.assertNotIn("private document excerpt", str(error.exception))

    def test_pdf_recovers_unescaped_newlines_and_truncated_tail(self):
        parse = self.parsers["pdf"]
        self.assertEqual(parse('[{"quote":"甲：乙，丙\n丁'), [{"quote": "甲：乙，丙\n丁"}])
