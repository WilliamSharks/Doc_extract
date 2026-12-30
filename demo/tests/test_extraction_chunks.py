"""Offline coverage of the shared document controller, including the SDK envelope."""

import json
import threading
import unittest
from unittest.mock import patch

from tests.isolated_runtime import offline_network
from backend import llm_controller as controller
from backend.model_endpoint import ModelRequestError
import httpx


class ExtractionChunkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(patch.multiple(controller, PARA_USE_PROCESS_POOL=False,
                                         PARA_ADAPTIVE_TABLES=True, PARA_MAX_OUTPUT_TOKENS=4096,
                                         PARA_REQUEST_WORKERS=2, PARA_OVERLAP_CHARS=12,
                                         PARA_MAX_CHARS=52, PARA_TARGET_CHARS=42, PARA_MIN_CHARS=24))

    def test_contiguous_ownership_includes_preamble_long_lines_and_tail(self):
        report = "导言也有数据：001\n" + "\n".join(f"{i}. 城市{i} 产值 1,200.00 元" for i in range(20))
        for source in (report, "甲" * 161 + "END", "甲" * 80 + "。" + "乙" * 100,
                       "标题\n\n" + "一、这是一个段落。\n\n" * 40 + "尾部", "A" * 52 + "\nB"):
            for grouping in [False, True]:
                with self.subTest(grouping=grouping, length=len(source)), \
                        patch.object(controller, "STRUCTURE_FIRST_CHUNKING", grouping):
                    chunks = controller._prepare_chunks(source)
                    self.assertEqual("".join(chunks), source)
                    self.assertTrue(all(0 < len(chunk) <= 52 for chunk in chunks))
                    if source == report:
                        self.assertTrue(all(chunk.endswith("\n") for chunk in chunks[:-1]))

    def test_table_headers_are_read_only_and_body_spans_do_not_overlap(self):
        for sep in (" | ", ",", "\t"):
            with self.subTest(sep=sep):
                header = sep.join(["编号", "金额"])
                source = header + "\n" + "".join(f"ID{i:03}{sep}001.20\n" for i in range(12))
                chunks = controller._prepare_chunks(source)
                self.assertGreater(len(chunks), 1)
                self.assertEqual("".join(chunks), source)
                self.assertEqual(sum(t.count(header) for t in chunks), 1)
                first, *rest = controller._contexts(chunks)
                self.assertFalse(first)
                self.assertTrue(all(header in extra and "ID" not in extra for extra in rest))
        self.assertFalse(list(controller._contexts(["名称 | 金额\n甲 | 3\n\n", "另表 | 名称\n"]))[-1])

    def test_pdf_continuation_preserves_cost_and_column_context(self):
        marker = "[续表，列名承自第 1 页：Code、Region、Amount、Date]\n"
        line = "A001 | North | 0.10 | 2026-04-01\n"
        text = marker + line * 60
        with patch.multiple(controller, PARA_MAX_CHARS=4000, PARA_MAX_OUTPUT_TOKENS=512):
            spans = controller._prepare_chunks(text)
            self.assertEqual("".join(spans), text)
            self.assertEqual(len(list(controller._table_rows(text))), 60)
            self.assertGreater(len(spans), 1)
            for context in list(controller._contexts(spans))[1:]:
                self.assertIn("Code | Region | Amount | Date", context)

    def test_numbered_and_year_headers_follow_only_matching_columns(self):
        for cols in (["城市", "2024", "2025"], ["序号", "2025年GDP（亿元）", "指标2"], ["ID", "Q1", "Q2"]):
            for sep in (" | ", ",", "\t"):
                with self.subTest(cols=cols, sep=sep):
                    header = sep.join(cols)
                    source = header + "\n" + (sep.join(["北京", "20", "30"]) + "\n") * 15
                    chunks = controller._prepare_chunks(source)
                    first, *others = controller._contexts(chunks)
                    self.assertFalse(first)
                    self.assertTrue(others)
                    self.assertTrue(all(header in context for context in others))
                    self.assertNotEqual(chunks[0].strip(), header)
                    self.assertEqual("".join(chunks), source)
                    self.assertTrue(all(len(chunk) <= 52 for chunk in chunks))
        self.assertEqual(controller._table_header("100 | 12.30"), ("", ""))
        self.assertFalse(list(controller._contexts(["ID | Amount\n", "New | A | B\n"]))[-1])

    def test_dynamic_budget_limits_short_rows_and_packs_long_rows(self):
        compact = "项目代码 | 数量\n" + "A | 1\n" * 1000
        long = "ID | Comments\n" + ("A0001 | " + "Example text for the shipping department. " * 3 + "\n") * 1000
        with patch.multiple(controller, PARA_MAX_CHARS=4000, PARA_TARGET_CHARS=1400, PARA_MIN_CHARS=700):
            with patch.object(controller, "PARA_ADAPTIVE_TABLES", False):
                old_compact = controller._prepare_chunks(compact)
                old_long = controller._prepare_chunks(long)
                old_prose = controller._prepare_chunks("报告。\n" * 2000)
            dense = controller._prepare_chunks(compact)
            verbose = controller._prepare_chunks(long)
            self.assertGreater(len(dense), len(old_compact))
            self.assertLess(len(verbose), len(old_long) // 2)
            self.assertGreater(len(dense), len(controller._prepare_chunks(compact, max_output_tokens=8192)))
            self.assertLess(len(dense), len(controller._prepare_chunks(compact, max_output_tokens=2048)))
            self.assertEqual(controller._prepare_chunks("报告。\n" * 2000), old_prose)
            self.assertTrue(all(t.count("A | 1\n") <= 122 for t in dense))
            self.assertEqual("".join(dense), compact)
            self.assertEqual("".join(verbose), long)
            self.assertTrue(all(len(t) <= 4000 and t.endswith("\n") for t in verbose))

    def test_projected_json_includes_repeated_keys_and_respects_per_call_limit(self):
        rows = "A | 1\n" * 100
        short = "ID | Q1\n" + rows
        wide = "项目唯一识别编号 | 2025年第一季度统计数量\n" + rows
        with patch.object(controller, "PARA_MAX_CHARS", 4000):
            chunks = controller._prepare_chunks(wide, max_output_tokens=512)
            self.assertGreater(len(chunks), len(controller._prepare_chunks(short, max_output_tokens=512)))
            self.assertGreater(len(chunks), len(controller._prepare_chunks(wide)))
            with patch.object(controller, "_extract_one_chunk", return_value="[]") as model:
                self.assertEqual(controller.analyze_text(wide, max_output_tokens=512), "[]")
            self.assertEqual(model.call_count, len(chunks))
            self.assertTrue(all(call.kwargs["max_output_tokens"] == 512 for call in model.call_args_list))

    def test_mixed_prose_multiple_tables_and_oversized_rows_obey_character_limit(self):
        text = ("前言\n" * 120 + "【表格 1】\nID | 金额\n" + "AA | 12\n" * 12
                + "BB | " + "长" * 100 + "\nCC | 0\n"
                + "\n【表格 2】\nCity,2025\n" + '"East, West",001\n' * 20 + "结尾。\n" * 120)
        for limit in (10, 52, 94, 200, 4000):
            with self.subTest(limit=limit), patch.object(controller, "PARA_MAX_CHARS", limit):
                chunks = controller._prepare_chunks(text, max_output_tokens=128)
                self.assertEqual("".join(chunks), text)
                self.assertTrue(all(0 < len(chunk) <= limit for chunk in chunks))

    def test_retry_keeps_header_with_data_and_supplies_read_only_copy(self):
        header = "ID | 2025年金额"
        source = header + "\nAAA | 5\nBBB | 6"
        self.assertEqual(controller._retry_parts(source), [header + "\nAAA | 5\n", "BBB | 6"])
        self.assertEqual(controller._retry_parts(header + "\nAAA | 5"), [header + "\nAAA | 5"])
        with patch.object(controller, "_extract_one_chunk",
                          side_effect=[controller._TruncatedReply(), '[{"ID":"AAA"}]', '[{"ID":"BBB"}]']) as model:
            result = controller.analyze_text(source)
        self.assertEqual(json.loads(result), [{"ID": "AAA"}, {"ID": "BBB"}])
        self.assertEqual(model.call_args.args[0], "BBB | 6")
        self.assertIn(header, model.call_args.args[1])
        self.assertNotIn("AAA", model.call_args.args[1])

    def test_long_document_reaches_last_record_and_keeps_equal_source_rows(self):
        source = "ID | Amount\n" + "A001 | 001.20\n" * 9000 + "LAST | 0"
        self.assertGreater(len(source), 120000)

        def extract(body, instruction, engine):
            if not body.startswith("ID | Amount"):
                self.assertIn("ID | Amount", instruction)
            lines = body.splitlines()
            return json.dumps([dict(zip(("ID", "Amount"), line.split(" | "), strict=True))
                               for line in lines if line != "ID | Amount"])

        with patch.multiple(controller, PARA_MAX_CHARS=1800, PARA_TARGET_CHARS=1400, PARA_MIN_CHARS=700), \
                patch.object(controller, "extract_all_text", return_value=source), \
                patch.object(controller, "_extract_one_chunk", extract):
            rows = json.loads(controller.analyze_document("offline.txt"))
        self.assertEqual(len(rows), 9001)
        self.assertEqual(rows[8999], {"ID": "A001", "Amount": "001.20"})
        self.assertEqual(rows[-1], {"ID": "LAST", "Amount": "0"})

    def test_candidates_are_local_to_one_row_and_ignore_learned_examples(self):
        requirement = ("【用户要求】\n提取金额、日期\n===== A23 系统学习：人工确认标准样本 =====\n"
                       "电话、数量\n【输出示例】\n区域、价格")
        self.assertEqual(controller._extract_field_names(requirement), ["金额", "日期"])
        self.assertEqual(controller._build_rule_prefill_record("金额：1,234.50；日期：2025-01-02", requirement),
                         {"金额": "1,234.50", "日期": "2025-01-02"})
        for text in ("金额：\n日期：2025-01-02", "金额：10\n金额：12", "电话：123456789", "数量：5"):
            self.assertEqual(controller._build_rule_prefill_record(text, requirement), {})

    def test_parallel_replies_merge_in_source_order_with_distinct_and_identical_rows(self):
        early_finished = threading.Event()
        values = [
            [{"城市": "甲", "日期": "一", "金额": "约 10.00 万元", "单位": "元"}],
            [{"城市": "甲", "日期": "一", "金额": "20.00 万元", "单位": "元"}] * 2,
            [{"城市": "乙", "日期": "二", "金额": "0.000", "单位": ""}],
        ]

        def model(body, requirement, engine):
            i = int(body.strip())
            if i == 0:
                self.assertTrue(early_finished.wait(3))
            if i == 1:
                early_finished.set()
            return json.dumps({"rows": values[i]})

        with patch.object(controller, "_prepare_chunks", return_value=["0\n", "1\n", "2"]), \
                patch.object(controller, "_extract_one_chunk", model):
            result = json.loads(controller.analyze_text("source"))
        self.assertEqual(result, values[0] + values[1] + values[2])

    def test_preserve_fields_number_precision_empty_array_and_wrapped_lists(self):
        merge = controller._merge_json_texts_locally
        field = {"金额": {"value": "009.0100", "quote": "约 009.0100 元"}}
        for payload in [field, {"mode": "fields", "fields": field}]:
            self.assertEqual(json.loads(merge(["[]", json.dumps(payload), "[]"])), field)
        wrapped = [json.dumps({key: [{"key": key}]}) for key in ("data", "items", "records", "rows", "result")]
        self.assertEqual([d["key"] for d in json.loads(merge(wrapped))], ["data", "items", "records", "rows", "result"])
        numeric = '[{"a":0,"b":-12.5,"c":0.1234567890123456789,"d":1234.500,"e":"001","f":false}]'
        self.assertEqual(json.loads(merge([numeric])), [
            dict(a=0, b=-12.5, c="0.1234567890123456789", d="1234.500", e="001", f=False)])
        self.assertEqual(merge(["[]", '{"rows":[]}']), "[]")

    def test_malformed_partial_and_ambiguous_replies_cannot_hide_a_failed_chunk(self):
        for bad in ('[{"partial":1},', '[{"a":1}] [{"b":2}]', '[{"a":1}, 2]', '{"a":1,"a":2}',
                    '{"amount":NaN}', '{"rows":[],"items":[{"a":1}]}', '{}', ''):
            with self.subTest(reply=bad), patch.object(controller, "PARA_REQUEST_WORKERS", 1), \
                    patch.object(controller, "_prepare_chunks", return_value=["good\n", "bad\n", "later"]), \
                    patch.object(controller, "_extract_one_chunk", side_effect=['[{"ok":1}]', bad, bad]) as model:
                with self.assertRaisesRegex(ModelRequestError, "invalid JSON twice"):
                    controller.analyze_text("nonempty")
                self.assertEqual(model.call_count, 3)

    def test_retry_only_bad_output_once_and_accept_empty_chunks(self):
        for answer in ["[]", '```json\n[{"value":"ok"}]\n```']:
            with patch.object(controller, "_extract_one_chunk", side_effect=["broken", answer]) as model:
                result = controller.analyze_text("source")
                self.assertEqual(json.loads(result), [] if answer == "[]" else [{"value": "ok"}])
                self.assertEqual(model.call_count, 2)
                self.assertEqual(model.call_args.args[0], "source")

    def test_gateway_failure_and_unexpected_error_never_retry_or_return_partial_data(self):
        for failure in [ModelRequestError("quota", "rate_limit"), TimeoutError(), RuntimeError("private")]:
            with self.subTest(failure=type(failure)), patch.object(controller, "PARA_REQUEST_WORKERS", 1), \
                    patch.object(controller, "_prepare_chunks", return_value=["first\n", "second\n", "last"]), \
                    patch.object(controller, "_extract_one_chunk", side_effect=['[{"a":1}]', failure]) as model:
                with self.assertRaises((TimeoutError, ModelRequestError)) as error:
                    controller.analyze_text("source")
                if isinstance(failure, ModelRequestError):
                    self.assertIs(error.exception, failure)
                self.assertNotIn("private", str(error.exception))
                self.assertEqual(model.call_count, 2)

    def test_length_even_on_valid_json_retries_in_two_disjoint_parts_via_gateway(self):
        observed = []

        def respond(_, request):
            message = json.loads(request.content)
            self.assertEqual(message["max_tokens"], 2345)
            body = message["messages"][-1]["content"].split("当前正文：\n")[-1]
            observed.append(body)
            data = [{"text": "partial" if len(observed) == 1 else body.strip()}]
            return httpx.Response(200, json={
                "id": "fixture", "object": "chat.completion", "created": 1, "model": "offline",
                "choices": [{"index": 0, "finish_reason": "length" if len(observed) == 1 else "stop",
                             "message": {"role": "assistant", "content": json.dumps(data)}}],
            })

        with patch.object(httpx.HTTPTransport, "handle_request", respond), \
                patch.object(controller, "RULE_ALLOW_SKIP_LLM", True):
            result = controller.analyze_text("one\ntwo", "ollama", "extract text", max_output_tokens=2345)
        self.assertEqual(observed, ["one\ntwo", "one\n", "two"])
        self.assertEqual(json.loads(result), [{"text": "one"}, {"text": "two"}])

    def test_second_truncation_discards_successful_first_half(self):
        with patch.object(controller, "_extract_one_chunk",
                          side_effect=[controller._TruncatedReply(), '[{"a":1}]', controller._TruncatedReply()]) as model:
            with self.assertRaisesRegex(ModelRequestError, "truncated"):
                controller.analyze_text("one\ntwo")
        self.assertEqual(model.call_count, 3)

    def test_clients_are_reused_within_one_document_and_closed_between_tasks(self):
        opened = []
        real = controller.build_openai_client

        def create(engine):
            client, config = real(engine)
            opened.append(client)
            return client, config

        def respond(*args):
            return httpx.Response(200, json={"model": "offline", "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "[]"}}]})

        with patch.object(controller, "build_openai_client", create), \
                patch.object(controller, "PARA_REQUEST_WORKERS", 1), \
                patch.object(controller, "_prepare_chunks", return_value=["a\n", "b\n", "c\n"]), \
                patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond) as send:
            for count in (1, 2):
                self.assertEqual(controller.analyze_text("rows", "ollama"), "[]")
                self.assertEqual(len(opened), count)
                self.assertTrue(opened[-1].is_closed())
                self.assertEqual(send.call_count, count * 3)
                self.assertIsNone(controller._requests.get())

    def test_cancelled_pool_closes_in_flight_clients_only_on_return(self):
        pool = controller._DocumentRequests("ollama")
        with pool.lease() as (client, _):
            pool.close()
            self.assertFalse(client.is_closed())
            with self.assertRaises(TimeoutError), pool.lease():
                self.fail("cancelled worker obtained a client")
        self.assertTrue(client.is_closed())

    def test_throttle_reduces_only_current_document_concurrency_and_recovers(self):
        import os
        with patch.dict(os.environ, {"A23_MODEL_MAX_CONCURRENCY": "2", "A23_DAILY_TOKEN_BUDGET": "0"}):
            pool = controller._DocumentRequests("ollama")
            pool.throttled()
            self.assertEqual(pool.limit, 1)
            self.assertEqual(controller._DocumentRequests("ollama").limit, 2)
            for _ in range(4):
                pool.completed()
            self.assertEqual(pool.limit, 2)
            with patch.dict(os.environ, {"A23_DAILY_TOKEN_BUDGET": "20000"}):
                self.assertEqual(controller._DocumentRequests("ollama").maximum, 1)
