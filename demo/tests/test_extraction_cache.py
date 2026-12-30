"""Offline tests of the authenticated, process-local extraction cache."""
from copy import deepcopy
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import extraction_cache as cache, layout, llm_gateway
from backend.api_security import create_app
from backend.extraction import extract_source, with_examples


class ExtractionCacheTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(llm_gateway.model_config_scope())
        self.enterContext(patch.dict(os.environ, A23_EXTRACTION_CACHE="1",
                                     A23_EXTRACTION_CACHE_TTL_SECONDS="900",
                                     A23_EXTRACTION_CACHE_MAX_ENTRIES="2",
                                     A23_EXTRACTION_CACHE_MIB="1",
                                     A23_EXTRACTION_CACHE_VERSION="1"))
        cache.clear()
        self.addCleanup(cache.clear)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT))) / "data.txt"
        self.path.write_text("项目：甲方；金额：12.50。\n项目：乙方；金额：37.50。", encoding="utf-8")
        self.analyze = Mock(return_value='[{"项目":"甲方","金额":"12.50"},{"项目":"乙方","金额":"37.50"}]')
        self.args = dict(path=str(self.path), filename=self.path.name, instruction="提取全部记录",
                         engine="ollama", template_path=None, sheet_name="")
        self.client_scope = "ab" * 16

    def key(self, **kwargs):
        return cache.make_key(**{**self.args, **kwargs})

    def read(self, **kwargs):
        with layout.capture():
            return extract_source(**{**self.args, **kwargs}, analyze=self.analyze)

    def test_off_by_default_and_disabling_skips_all_file_hashes_and_model_reuse(self):
        del os.environ["A23_EXTRACTION_CACHE"]
        with cache.request_scope(b"user", self.client_scope), patch.object(cache, "_fingerprint") as fingerprint:
            self.read()
            self.read()
            fingerprint.assert_not_called()
            self.assertEqual(self.analyze.call_count, 2)
        os.environ["A23_EXTRACTION_CACHE"] = "1"
        with cache.request_scope(b"user", "off"):
            self.assertIsNone(self.key())
        for field in ("A23_EXTRACTION_CACHE_TTL_SECONDS", "A23_EXTRACTION_CACHE_MAX_ENTRIES",
                      "A23_EXTRACTION_CACHE_MIB"):
            for value in ("0", "-1", "bad"):
                with patch.dict(os.environ, {field: value}), cache.request_scope(b"user", self.client_scope):
                    self.assertIsNone(self.key())

    def test_blank_optional_limits_use_deployment_defaults(self):
        with patch.dict(os.environ, A23_EXTRACTION_CACHE_TTL_SECONDS="", A23_EXTRACTION_CACHE_MAX_ENTRIES="",
                        A23_EXTRACTION_CACHE_MIB="", A23_EXTRACTION_CACHE_VERSION=""):
            self.assertEqual(cache._settings(), (900, 64, 32 << 20, "1"))

    def test_repeat_skips_model_and_preserves_independent_trace_and_rows(self):
        with cache.request_scope(b"user", self.client_scope):
            result = self.read()
            self.assertFalse(result.get("cache_hit"))
            result["rows"].clear()
        with cache.request_scope(b"user", self.client_scope):
            hit = self.read()
            self.assertTrue(hit["cache_hit"])
            self.assertEqual(hit["rows"][0]["金额"], "12.50")
            hit["trace_items"].clear()
            self.assertEqual(len(self.read()["trace_items"]), 4)
            self.assertEqual(self.analyze.call_count, 1)
            self.path.write_text("项目：甲方；金额：12.50。\n项目：乙方；金额：37.50。\n新增", encoding="utf-8")
            self.assertFalse(self.read().get("cache_hit"))
            self.assertEqual(self.analyze.call_count, 2)
            with patch.dict(os.environ, A23_EXTRACTION_CACHE="0"):
                self.assertFalse(self.read().get("cache_hit"))
            self.assertFalse(self.read().get("cache_hit"))
            self.assertEqual(self.analyze.call_count, 4)

    def test_keys_include_content_sheets_instructions_model_and_secret_without_leaking_values(self):
        self.enterContext(cache.request_scope(b"user", self.client_scope))
        config = dict(provider_type="local", provider="ollama", llm_model="example-model",
                      api_key="test-private-key", base_url="http://127.0.0.1:11434/v1")
        template = self.path.with_suffix(".xlsx")
        template.write_bytes(b"template")
        args = dict(instruction=with_examples("original", "enhanced"), template_path=template,
                    engine=llm_gateway.encode_llm_config(**config))
        key = self.key(**args)
        self.assertIsNotNone(key)
        for private in ("test-private-key", "example-model", "enhanced", self.path.name, self.client_scope):
            self.assertNotIn(private, repr(key))
        self.assertEqual(key, self.key(**dict(args, engine=llm_gateway.encode_llm_config(**config))))
        for changes in (dict(api_key="other-key"), dict(llm_model="other-model"),
                        dict(base_url="http://127.0.0.1:11435/v1")):
            engine = llm_gateway.encode_llm_config(**{**config, **changes})
            self.assertNotEqual(key, self.key(**dict(args, engine=engine)))
        for changes in (dict(instruction=with_examples("original", "other")),
                        dict(instruction=with_examples("other", "enhanced")),
                        dict(sheet_name="Other"), dict(filename="other.txt"), dict(template_path=None)):
            self.assertNotEqual(key, self.key(**{**args, **changes}))
        with layout.capture("Other"):
            self.assertNotEqual(key, self.key(**args))
        template.write_bytes(b"changed")
        self.assertNotEqual(key, self.key(**args))
        template.unlink()
        self.assertIsNone(self.key(**args))

    def test_never_share_across_users_clients_or_unscoped_requests(self):
        self.assertIsNone(self.key())
        with cache.request_scope(b"user", self.client_scope):
            key = self.key()
            result = self.read()
            self.assertIsNotNone(cache.get(key))
        self.assertIsNone(cache.get(key))
        for identity, scope in ((b"other", self.client_scope), (b"user", "de" * 16), (b"", self.client_scope),
                                (b"user", ""), (b"user", "bad"), (b"user", "off")):
            with cache.request_scope(identity, scope):
                self.assertIsNone(cache.get(key))
                self.assertFalse(cache.put(key, result))
                self.assertFalse(self.read().get("cache_hit"))
        with cache.request_scope(b"user", ""):
            self.assertFalse(self.read().get("cache_hit"))

    def test_ttl_eviction_byte_cap_and_late_writes(self):
        self.enterContext(cache.request_scope(b"user", self.client_scope))
        clock = self.enterContext(patch.object(cache, "monotonic", return_value=0))
        result = self.read()
        key = self.key()
        clock.return_value = 899
        self.assertIsNotNone(cache.get(key))
        clock.return_value = 900
        self.assertIsNone(cache.get(key))
        second = self.key(instruction="second")
        third = self.key(instruction="third")
        self.assertTrue(cache.put(key, result))
        self.assertTrue(cache.put(second, result))
        self.assertIsNotNone(cache.get(key))
        self.assertTrue(cache.put(third, result))
        self.assertIsNone(cache.get(second))
        self.assertIsNotNone(cache.get(key))
        self.assertFalse(cache.put(key, dict(result, extra="x" * (1 << 20))))
        large = dict(result, extra="x" * 600000)
        self.assertTrue(cache.put(key, large))
        self.assertTrue(cache.put(second, large))
        self.assertIsNone(cache.get(key))
        cache.clear()
        self.assertIsNone(cache.get(second))
        self.assertFalse(cache.put(second, result))
        key = self.key()
        self.assertTrue(cache.put(key, result))
        os.environ["A23_EXTRACTION_CACHE_VERSION"] = "new"
        self.assertIsNone(cache.get(key))
        self.assertFalse(cache.put(key, result))

    def test_reject_partial_unchecked_or_questionable_results(self):
        result = self.read()
        self.enterContext(cache.request_scope(b"user", self.client_scope))
        key = self.key()
        for change in (dict(mode="fields"), dict(rows=[]), dict(parse_validation={}), dict(truncated=True),
                       dict(row_count=1), dict(requirement_filter={"after_count": 1}), dict(source_document={}),
                       dict(reading_notices=[{"code": "layout_limit"}]), dict(requirement_filter={"warnings": ["x"]}),
                       dict(pdf_completeness_diagnostics={"chunk_errors": ["x"]}), dict(task_id="stale"),
                       dict(pdf_trace_diagnostics={"html_truncated": True}), dict(trace_items=[])):
            self.assertFalse(cache.put(key, {**result, **change}))
        for change in (dict(ok=False), dict(count=3), dict(expected_rows=3), dict(blank_cells=1),
                       dict(unmapped_fields=["地址"]), dict(pending_fragments=1), dict(repeated_rows=1)):
            check = dict(result["parse_validation"], **change)
            self.assertFalse(cache.put(key, dict(result, parse_validation=check)))
        for value in ("", "invalid amount", "12"):
            bad = deepcopy(result)
            bad["rows"][0]["金额"] = value
            bad["trace_items"][1]["value"] = value
            self.assertFalse(cache.put(key, bad))
        wrong_cell = deepcopy(result)
        for item in wrong_cell["trace_items"]:
            item.update(source_row_selector="Sheet!1", source_selector="Sheet!A2")
        self.assertFalse(cache.put(key, wrong_cell))
        with layout.capture():
            layout.notice("pdf_grid_conflict")
            self.assertFalse(cache.put(key, result))
        self.assertIsNone(cache.get(key))

    def test_middleware_propagates_only_authenticated_explicit_scopes(self):
        app = create_app(title="test")

        @app.post("/llm/parse")
        def parse():
            return {"hit": bool(self.read().get("cache_hit"))}

        headers = {"X-A23-Cache-Scope": self.client_scope}
        with api_client(app, authenticated=False) as client:
            response = client.post("/llm/parse", headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn("X-A23-Extraction-Cache", response.headers)
        with api_client(app) as client:
            response = client.post("/llm/parse", headers=headers)
            self.assertEqual(response.headers.get("X-A23-Extraction-Cache"), "1")
            self.assertFalse(response.json()["hit"])
            self.assertTrue(client.post("/llm/parse", headers=headers).json()["hit"])
            for scope in ("de" * 16, "", "", "off"):
                self.assertFalse(client.post("/llm/parse", headers={"X-A23-Cache-Scope": scope}).json()["hit"])
            with patch.dict(os.environ, A23_EXTRACTION_CACHE="0"):
                response = client.post("/llm/parse", headers=headers)
                self.assertNotIn("X-A23-Extraction-Cache", response.headers)
                self.assertFalse(response.json()["hit"])
        self.assertIsNone(self.key())

    def test_separate_uploaded_tasks_inherit_scope_in_real_background_worker(self):
        client = self.enterContext(api_client(load_test_app().app))
        self.enterContext(patch("backend.embedded.excel_backend.excel_analyze_document", self.analyze))

        def run(scope):
            upload = client.post("/upload", files={"file": (self.path.name, self.path.read_bytes())})
            task_id = upload.json()["task_id"]
            response = client.post("/llm/parse", headers={"X-A23-Cache-Scope": scope},
                                   data=dict(task_id=task_id, user_requirement=self.args["instruction"],
                                             provider_type="local", provider="ollama", llm_model="fixture"))
            response.raise_for_status()
            result = client.get(f"/task/{task_id}/result").json()
            self.assertEqual(result["status"], "parsed")
            return task_id, result

        first_id, first = run(self.client_scope)
        second_id, second = run(self.client_scope)
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(first["rows"], second["rows"])
        self.assertFalse(first.get("cache_hit"))
        self.assertTrue(second["cache_hit"])
        self.assertEqual(self.analyze.call_count, 1)
        self.assertFalse(run("cd" * 16)[1].get("cache_hit"))
        self.assertEqual(self.analyze.call_count, 2)
