"""Cloud-only form plans on verified single-column PDF text, with no live I/O."""
import json
import os
import re
import unittest
from unittest.mock import patch

import httpx

from tests.isolated_runtime import offline_network
from tests.test_value_references import CHOICES, EXPECTED, HEADERS, LINES
from backend import llm_controller as ctl
from backend.embedded import pdf_backend as pdf
from backend.extraction import model_instruction
from backend.llm_gateway import encode_llm_config
from backend.pdf_text_flow import numerical_report, single_page_records


POLICY = "【PDF解析说明】保留完整约束，勿跨表拼接。"
PAGE = "【总页数：1】\n[--- 第 1 页 / 共 1 页 ---]\n【文本】\n"
SHORT = PAGE + "\n        ".join(line.replace("入库", "入\n        库") for line in LINES)


def report():
    rows = []
    for i in range(100):
        row = (f"第{i:03}号仓，库存重量为    1,234.500吨，盘点损益-12.30万元，\n"
               "        入库件数为0007件，在岗人数100人，交接情况及设备安装情况已检查，"
               "本季度全部库存按期盘点完毕。")
        rows.append(row)
    rows[0] = "【总页数：2】\n[--- 第 1 页 / 共 2 页 ---]\n【文本】\n" + rows[0]
    rows[40] = rows[40].replace("入库", "[--- 第 2 页 / 共 2 页 ---]\n【文本】\n入库")
    return "\n        ".join(rows)


class PdfFormBatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(patch.dict(os.environ, A23_COMPACT_ROWS="1", A23_MODEL_MIN_INTERVAL_MS="0"))
        self.enterContext(patch.multiple(
            ctl, PARA_MAX_CHARS=4000, _PROSE_MAX_CHARS=1800, PARA_ADAPTIVE_TABLES=True,
            STRUCTURE_FIRST_CHUNKING=True, PARA_USE_PROCESS_POOL=False, PARA_TARGET_CHARS=1400,
            PARA_REQUEST_WORKERS=1, PARA_MAX_OUTPUT_TOKENS=4096))
        self.engine = encode_llm_config(provider_type="cloud", provider="deepseek", llm_model="deepseek-chat",
                                        base_url="https://api.deepseek.com", api_key="offline-test")
        self.task = model_instruction("请按模板填表", HEADERS)
        self.requests = []

    def run_pdf(self, text, *, safe=True, task=None, replies=()):
        # The geometry inspector has separate physical-PDF coverage. Inject its
        # verdict here, after reading and before any model-only formatting.
        def read(path, *, full, snapshot, flow):
            flow.safe = safe
            flow.widths = {8}
            flow.sentences = text.count("。")
            return POLICY + "\n\n" + text

        self.requests.clear()
        responses = iter(replies)

        def respond(_, request):
            system, prompt = [m["content"] for m in json.loads(request.content)["messages"]]
            self.requests.append((system, prompt))
            return httpx.Response(200, json={"model": "offline", "choices": [{
                "index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps(next(responses, []))}}]})

        with patch.object(pdf, "pdf__read_file_for_langchain", read), \
                patch.object(httpx.HTTPTransport, "handle_request", respond):
            return json.loads(pdf.pdf_analyze_document("report.pdf", self.engine, task or self.task))

    def test_one_page_references_restore_exact_values_and_retain_pdf_policy(self):
        self.assertEqual(self.run_pdf(SHORT, replies=[CHOICES]), EXPECTED)
        self.assertEqual(len(self.requests), 1)
        system, prompt = self.requests[0]
        self.assertEqual(system, ctl.REFERENCE_FORMAT)
        self.assertIn(POLICY, prompt)
        self.assertIn("@A", prompt)

    def test_bad_markers_retry_original_page_including_its_physical_wraps(self):
        self.assertEqual(self.run_pdf(SHORT, replies=[["ABCD", *CHOICES[1:]], EXPECTED]), EXPECTED)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0][0], ctl.REFERENCE_FORMAT)
        self.assertNotEqual(self.requests[1][0], ctl.REFERENCE_FORMAT)
        self.assertIn(POLICY, self.requests[1][1])
        self.assertTrue(self.requests[1][1].endswith(SHORT))

    def test_no_single_page_shortcut_when_untrusted_or_ambiguous(self):
        self.assertIsNone(single_page_records(SHORT.replace("总页数：1", "总页数：2")))
        self.assertIsNone(single_page_records(SHORT[:-1]))
        for text, opts in [
            (SHORT, dict(safe=False)), (SHORT, dict(task=self.task + "\n只提取东仓")),
            (SHORT.replace("0007件", "00\n        07件"), {}),
            (SHORT.replace("0007件", "0007吨"), {}),
            (SHORT.replace("盘点损益", "盘点损益不低于"), {}),
        ]:
            with self.subTest(options=tuple(opts)):
                self.run_pdf(text, **opts)
                self.assertEqual(len(self.requests), 1)
                self.assertNotEqual(self.requests[0][0], ctl.REFERENCE_FORMAT)
                self.assertTrue(self.requests[0][1].endswith(text))
        with patch.dict(os.environ, A23_COMPACT_ROWS="0"):
            self.run_pdf(SHORT)
            self.assertTrue(self.requests[0][1].endswith(SHORT))

    def test_long_form_keeps_all_records_and_page_banners_with_no_wrap_cuts(self):
        source = report()
        self.run_pdf(source)
        chunks = []
        for system, prompt in self.requests:
            self.assertEqual(system, ctl._FORM_FORMAT)
            self.assertIn(POLICY, prompt)
            chunks.append(prompt.partition("当前正文：\n")[2])
        self.assertTrue(all(len(chunk) <= 4000 for chunk in chunks))
        self.assertTrue(all(chunk.endswith("。\n") for chunk in chunks[:-1]))
        self.assertLess(len(chunks), len(ctl._prose_chunks(source, pack_prose=True)))
        self.assertFalse(any(ctl._contexts(chunks)))
        combined = "".join(chunks)
        self.assertEqual(re.sub(" +", "", combined), re.sub(" +", "", source))
        self.assertEqual(combined.count("1,234.500吨"), 100)
        self.assertEqual(combined.count("【文本】"), 2)

    def test_long_form_respects_budget_and_does_not_enlarge_unknown_layouts(self):
        text = report()
        safe = numerical_report(text, HEADERS)
        self.assertIsNotNone(safe)
        self.assertIsNone(numerical_report(text.replace("盘点损益", "损益").replace("入库", "入场"), HEADERS))
        self.assertIsNone(numerical_report(text, ("仓库名称", "经理", *HEADERS[2:])))
        self.assertLess(len(ctl._pack_paragraphs(safe, 3072, HEADERS, pdf=True)),
                        len(ctl._pack_paragraphs(safe, 1536, HEADERS, pdf=True)))
        with patch.object(ctl, "PARA_MAX_CHARS", 1200):
            self.run_pdf(text)
            self.assertTrue(all(len(p.partition("当前正文：\n")[2]) <= 1200 for _, p in self.requests))
            self.assertTrue(all(s != ctl._FORM_FORMAT for s, _ in self.requests))
