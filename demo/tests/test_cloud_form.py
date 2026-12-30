"""Offline request-level checks for automatic form filling and its fallbacks."""
import json
import os
import unittest
from unittest.mock import patch

import httpx

from backend import llm_controller as ctl
from backend.extraction import model_instruction
from backend.llm_gateway import encode_llm_config
from backend.model_endpoint import ModelRequestError
from tests.isolated_runtime import offline_network
from tests.test_prose_batch import DEFAULT, warehouse_report


class CloudFormTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(patch.dict(os.environ, A23_COMPACT_ROWS="1", A23_MODEL_MIN_INTERVAL_MS="0"))
        os.environ.pop("PARA_MAX_CHARS", None)
        self.enterContext(patch.multiple(ctl, PARA_MAX_CHARS=4000, PARA_ADAPTIVE_TABLES=True,
                                         STRUCTURE_FIRST_CHUNKING=True, PARA_USE_PROCESS_POOL=False,
                                         PARA_REQUEST_WORKERS=1, PARA_MAX_OUTPUT_TOKENS=4096))
        self.engine = encode_llm_config(provider_type="cloud", provider="deepseek", llm_model="deepseek-chat",
                                        base_url="https://api.deepseek.com", api_key="offline-test")
        self.text, self.rows = warehouse_report()
        self.task = model_instruction("请按模板填表", DEFAULT)
        self.calls = []

    def extract(self, respond, *, task=None, engine=None, **limits):
        def handle(text, instruction, config, **options):
            self.calls.append(text)
            return respond(text)
        with patch.object(ctl, "_extract_one_chunk", side_effect=handle):
            return json.loads(ctl.analyze_text(self.text, engine or self.engine, task or self.task, **limits))

    def test_verified_batch_needs_one_reply(self):
        def respond(text):
            self.assertIn("【同句式明细】", text)
            return json.dumps(dict(columns=DEFAULT, rows=[list(r.values()) for r in self.rows]))
        self.assertEqual(self.extract(respond), self.rows)
        self.assertEqual(len(self.calls), 1)

    def test_any_invalid_batch_reverts_to_the_original_spans_without_double_counting(self):
        def source(text):
            return json.dumps([row for row in self.rows if row[DEFAULT[0]] in text])
        for bad in ("[]", "invalid json", json.dumps(self.rows[1:]), json.dumps(list(reversed(self.rows))),
                    json.dumps([dict(self.rows[0], **{DEFAULT[2]: "1000000"}), *self.rows[1:]])):
            with self.subTest(reply=bad[:10]):
                self.calls.clear()
                def respond(text):
                    return bad if "【同句式明细】" in text else source(text)
                self.assertEqual(self.extract(respond), self.rows)
                self.assertIn("【同句式明细】", self.calls[0])
                self.assertEqual("".join(self.calls[1:]), self.text)

    def test_network_and_quota_failures_are_never_resent_as_smaller_jobs(self):
        def fail(text):
            raise ModelRequestError("budget reached", "quota")
        with self.assertRaises(ModelRequestError):
            self.extract(fail)
        self.assertEqual(len(self.calls), 1)

    def test_filters_samples_context_and_explicit_limits_preserve_original_input(self):
        for options in (dict(task=model_instruction("请按模板填表，保留所有未列明的仓库", DEFAULT)),
                        dict(task=self.task + "\n样例只用于字段对齐"), dict(engine="ollama"),
                        dict(max_output_tokens=1024), dict(pack_prose=True)):
            with self.subTest(keys=tuple(options)):
                self.calls.clear()
                self.extract(lambda _: "[]", **options)
                self.assertEqual("".join(self.calls), self.text)
        with patch.dict(os.environ, PARA_MAX_CHARS="4000"):
            self.calls.clear()
            self.text, _ = warehouse_report(line_length=230)
            self.extract(lambda _: "[]")
            self.assertEqual("".join(self.calls), self.text)
            self.assertLessEqual(max(map(len, self.calls)), 4000)

    def test_short_prompt_does_not_remove_custom_instructions(self):
        def respond(_, request):
            messages = json.loads(request.content)["messages"]
            self.calls.append([m["content"] for m in messages])
            return httpx.Response(200, json={"model": "offline", "choices": [{
                "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "[]"}}]})
        special = "只提取一季度并保留原始日期"
        with patch.object(httpx.HTTPTransport, "handle_request", respond):
            for task in (self.task, model_instruction("智能填表，" + special, DEFAULT), self.task + "\n" + special):
                ctl.analyze_text("document", self.engine, task)
        self.assertEqual(self.calls[0][0], ctl._FORM_FORMAT)
        self.assertIn("请按模板填表", self.calls[0][1])
        self.assertIn(DEFAULT[-1], self.calls[0][1])
        for system, prompt in self.calls[1:]:
            self.assertNotEqual(system, ctl._FORM_FORMAT)
            self.assertIn(special, prompt)

    def test_matrix_compatibility_rejects_unrelated_objects(self):
        for reply in ('{"error":"invalid"}', '[{"message":"failed"}]'):
            with self.assertRaises(ctl._InvalidReply):
                ctl._parse_reply(reply, headers=DEFAULT)
        raw = {DEFAULT[0]: "甲仓"}
        self.assertEqual(ctl._parse_reply(json.dumps(raw), headers=DEFAULT), raw)

    def test_reference_codes_restore_original_spans_or_retry_the_full_text(self):
        headers = ["仓库名称", "在岗人数（人）", "入库件数（件）", "盘点损益（万元）", "库存重量（吨）"]
        task = model_instruction("自动填表", headers)
        names = ["北仓", "南仓", "东仓", "西仓"]
        text = "\n".join(f"{name}，库存重量为1,234.500吨，盘点损益-12.30万元，入库件数为0007件，在岗人数{n}人。"
                         for n, name in enumerate(names))
        values = [[name, str(i), "0007", "-12.30", "1,234.500"] for i, name in enumerate(names)]
        rows = [dict(zip(headers, row)) for row in values]
        for code, expected_calls in [("DCBA", 1), ("ABCD", 2)]:
            with self.subTest(code=code):
                self.calls.clear()

                def respond(_, request):
                    messages = json.loads(request.content)["messages"]
                    self.calls.append(messages[1]["content"].split("当前正文：\n")[-1])
                    if messages[0]["content"] == ctl.REFERENCE_FORMAT:
                        answer = [code, *names]
                    else:
                        answer = dict(columns=headers, rows=values)
                    return httpx.Response(200, json={"model": "offline", "choices": [{"index": 0,
                        "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(answer)}}]})

                with patch.object(httpx.HTTPTransport, "handle_request", respond):
                    got = json.loads(ctl.analyze_text(text, self.engine, task))
                self.assertEqual(got, rows)
                self.assertEqual(len(self.calls), expected_calls)
                self.assertIn("@A吨", self.calls[0])
                self.assertNotIn("0007", self.calls[0])
                if expected_calls > 1:
                    self.assertEqual(self.calls[1], text)
