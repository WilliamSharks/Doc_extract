"""Offline coverage of compact replies, the object fallback and chunk budgets."""
import json
import os
import unittest
from unittest.mock import patch

import httpx

from backend import llm_controller as controller
from backend.extraction import model_instruction
from backend.llm_gateway import encode_llm_config
from backend.model_endpoint import ModelRequestError
from tests.isolated_runtime import offline_network


class CompactRowTests(unittest.TestCase):
    def test_blank_example_setting_preserves_default_format(self):
        with patch.dict(os.environ, A23_COMPACT_ROWS=""):
            self.assertEqual(controller._compact_headers(model_instruction("提取", ["编号", "金额"])), ("编号", "金额"))

    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(patch.dict(os.environ, {"A23_COMPACT_ROWS": "1"}))
        self.enterContext(patch.multiple(controller, PARA_USE_PROCESS_POOL=False,
                                         PARA_REQUEST_WORKERS=1, PARA_ADAPTIVE_TABLES=True))
        self.engine = encode_llm_config(provider_type="cloud", provider="deepseek", llm_model="deepseek-chat",
                                        base_url="https://api.deepseek.com", api_key="offline-test")
        self.headers = ["编号", "数量"]
        self.instruction = model_instruction("提取全部记录", self.headers) + "\n【PDF解析说明】"

    def generate(self, responses, instruction=None, spans=None):
        responses = iter(responses)
        self.requests = []

        def respond(_, request):
            info = json.loads(request.content)
            messages = info["messages"]
            self.requests.append(('"columns"' in messages[0]["content"],
                                  messages[1]["content"].split("当前正文：\n")[-1]))
            return httpx.Response(200, json={"model": "offline", "choices": [{
                "index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": next(responses)}}]})

        with patch.object(controller, "_prepare_chunks", return_value=spans or ["record"]), \
                patch.object(httpx.HTTPTransport, "handle_request", respond):
            return json.loads(controller.analyze_text("source", self.engine, instruction or self.instruction))

    def test_decoding_preserves_filter_columns_duplicate_rows_precision_and_zero(self):
        response = '{"columns":["编号","数量","日期"],"rows":[["007",1.200,"2000-01-01"],["008",0,""],["008",0,""]]}'
        got = self.generate([response])
        self.assertEqual(self.requests, [(True, "record")])
        self.assertEqual(got, [{"编号": "007", "数量": "1.200", "日期": "2000-01-01"},
                               {"编号": "008", "数量": 0, "日期": ""},
                               {"编号": "008", "数量": 0, "日期": ""}])

    def test_wrong_width_duplicate_columns_shift_and_partial_data_never_accepted(self):
        for bad in (
            '{"columns":["编号","数量"],"rows":[["a","1"],["b"]]}',
            '{"columns":["编号","数量"],"rows":[[1,2,3]]}',
            '{"columns":["编号","数量","数量"],"rows":[[1,2,3]]}',
            '{"columns":["数量","编号"],"rows":[[2,"007"]]}',
            '{"columns":["编号","数量"],"rows":[[["001"],1]]}',
            '{"columns":["编号","数量"],"rows":[["",""]]}',
            '{"columns":["编号","数量"],"rows":[["a",1]],"items":[]}',
            '{"columns":["编号","数量"],"rows":[["a",1]],"rows":[]}',
            '{"columns":["编号","数量"],"rows":[["b",NaN]]}',
        ):
            with self.subTest(payload=bad):
                with self.assertRaises(controller._InvalidReply):
                    controller._parse_reply(bad, headers=self.headers)

    def test_only_bad_span_retries_with_original_format(self):
        good = '{"columns":["编号","数量"],"rows":[["001","7"]]}'
        repaired = '[{"编号":"002","数量":"0"}]'
        got = self.generate([good, '{"columns":["编号","数量"],"rows":[["bad"]]}', repaired],
                            spans=["first\n", "second"])
        self.assertEqual(self.requests, [(True, "first\n"), (True, "second"), (False, "second")])
        self.assertEqual([r["编号"] for r in got], ["001", "002"])
        with self.assertRaises(ModelRequestError):
            self.generate([good, "bad", "bad"], spans=["first\n", "second"])

    def test_no_template_no_matrix_and_text_cannot_spoof_columns(self):
        self.assertEqual(self.generate(["[]"], str(self.instruction)), [])
        self.assertEqual(self.requests, [(False, "record")])
        with patch.dict(os.environ, {"A23_COMPACT_ROWS": "0"}):
            self.assertEqual(self.generate(["[]"]), [])
            self.assertEqual(self.requests, [(False, "record")])

    def test_dynamic_paragraph_and_column_cost_respects_limits_and_coverage(self):
        source = "".join(f"项目{i}年收入 1,111.20 万元、成本 200 万元，" + "本年度按计划交付，"*8 +
                         "经核实。\n" for i in range(108))
        with patch.multiple(controller, PARA_MAX_CHARS=4000, PARA_TARGET_CHARS=1400,
                            _PROSE_MAX_CHARS=1800, STRUCTURE_FIRST_CHUNKING=True):
            narrow = controller._prepare_chunks(source, 4096, headers=self.headers)
            wide = controller._prepare_chunks(source, 4096, headers=[f"measure{i}" for i in range(12)])
            low = controller._prepare_chunks(source, 1536, headers=self.headers)
            for chunks in (narrow, wide, low):
                self.assertEqual("".join(chunks), source)
                self.assertTrue(all(len(c) <= 4000 and c.endswith("。\n") for c in chunks))
            self.assertLess(len(narrow), len(wide))
            self.assertLess(len(narrow), len(low))
