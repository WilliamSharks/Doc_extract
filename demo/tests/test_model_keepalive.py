"""Cloud HTTP transport reuse without sharing conversations or sending any data."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from threading import Barrier, Event
from time import monotonic
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, offline_network
import certifi
import httpx
from backend import llm_gateway, model_endpoint as endpoint, model_limits


BASE = "https://api.deepseek.com"
CONFIG = dict(provider_type="cloud", provider="deepseek", base_url=BASE,
              model="example", api_key="offline-credential-only")


def ok(*args):
    return httpx.Response(200, headers={"Set-Cookie": "session=isolated; Path=/"}, json={
        "model": "example", "choices": [{"index": 0, "finish_reason": "stop",
                                         "message": {"role": "assistant", "content": "[]"}}]})


class ModelKeepaliveTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(patch.dict(os.environ, A23_MODEL_KEEPALIVE="1", A23_MODEL_MAX_RETRIES="0",
                                     A23_MODEL_MIN_INTERVAL_MS="0", LLM_REQUEST_TIMEOUT="120"))
        self.enterContext(patch.object(model_limits, "_gate", model_limits.RequestGate()))
        self.enterContext(patch.object(endpoint, "_idle", []))
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", ok))
        self.addCleanup(endpoint._take_transport)

    def use(self, **changes):
        config = dict(CONFIG, **changes)
        with endpoint.model_http_client(config=config) as client:
            transport = client.lease.transport
            client.post(config["base_url"] + "/chat/completions", json={"model": "example"})
        return transport

    def test_fresh_sdk_clients_reuse_only_transport_and_keep_reply_timeouts(self):
        engine = llm_gateway.encode_llm_config(provider_type="cloud", provider="deepseek",
                                               llm_model="example", base_url=BASE, api_key=CONFIG["api_key"])
        seen = []

        def record(transport, request):
            seen.append(transport)
            self.assertNotIn("cookie", request.headers)
            self.assertEqual(request.extensions["timeout"], dict(connect=8, read=120, write=120, pool=120))
            return ok()

        with patch.object(httpx.HTTPTransport, "handle_request", record):
            for _ in range(2):
                client, _ = llm_gateway.build_openai_client(engine)
                with client:
                    client.chat.completions.create(model="example", messages=[])
                self.assertTrue(client.is_closed())
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0], seen[1])
        self.assertNotIn(CONFIG["api_key"], repr(endpoint._idle))

    def test_partitions_and_updated_roots_do_not_reuse_a_connection(self):
        first = self.use()
        for changes in (dict(api_key="another-test-only-key"), dict(provider="other"),
                        dict(base_url=BASE + "/v1"), dict(model="different")):
            self.assertIsNot(self.use(**changes), first)
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as tmp:
            file = Path(tmp) / "bundle.pem"
            file.write_bytes(Path(certifi.where()).read_bytes() + b"\n")
            with patch.object(certifi, "where", return_value=str(file)):
                self.assertIsNot(self.use(), first)
        self.assertIs(self.use(), first)

    def test_custom_local_probe_and_disabled_clients_have_independent_transports(self):
        self.use()
        for opts in (dict(), dict(config=CONFIG, probe=True),
                     dict(config=dict(CONFIG, provider_type="local", base_url="http://localhost")),
                     dict(config=dict(CONFIG, base_url="https://custom.invalid")),
                     dict(config=dict(CONFIG, base_url=BASE + ":9999")),
                     dict(config=dict(CONFIG, base_url="http://api.deepseek.com"))):
            with endpoint.model_http_client(**opts) as client:
                self.assertIsNone(client.lease)
                self.assertFalse(client.follow_redirects)
                self.assertFalse(client.trust_env)
        with patch.dict(os.environ, A23_MODEL_KEEPALIVE="0"), endpoint.model_http_client(config=CONFIG) as client:
            self.assertIsNone(client.lease)
            self.assertFalse(endpoint._idle)

    def test_blank_environment_template_uses_default(self):
        with patch.dict(os.environ, A23_MODEL_KEEPALIVE=""):
            self.assertIs(self.use(), self.use())

    def test_long_pause_retires_the_connection_before_sending_the_next_request(self):
        with patch.object(endpoint, "monotonic", return_value=100.0) as clock:
            first = self.use()
            clock.return_value += 14.5
            self.assertIs(self.use(), first)
            with patch.object(first, "close", wraps=first.close) as closed:
                clock.return_value += 15
                second = self.use()
                closed.assert_called_once()
                self.assertIsNot(second, first)
            clock.return_value += 29.07
            self.assertIsNot(self.use(), second)

    def test_exclusive_concurrent_leases_and_bounded_idle_eviction(self):
        first = self.use()
        barrier = Barrier(4)

        def use_together(index):
            with endpoint.model_http_client(config=CONFIG) as client:
                item = client.lease.transport
                barrier.wait(timeout=10)
                client.post(BASE + "/chat/completions", json={})
                return item

        with patch.object(endpoint, "_IDLE_LIMIT", 2), ThreadPoolExecutor(max_workers=4) as pool:
            leased = list(pool.map(use_together, range(4)))
        self.assertIn(first, leased)
        self.assertEqual(len(set(leased)), 4)
        self.assertEqual(len(endpoint._idle), 2)
        with patch.object(endpoint, "_IDLE_SECONDS", 0):
            self.assertNotIn(self.use(), leased)
            self.assertFalse(endpoint._idle)
        self.use()
        self.assertEqual(len(endpoint._idle), 1)

    def test_rotate_warm_leases_but_prefer_fresh_over_near_expiry(self):
        with patch.object(endpoint, "monotonic", return_value=100.) as clock:
            with endpoint.model_http_client(config=CONFIG) as a, endpoint.model_http_client(config=CONFIG) as b:
                first, second = a.lease.transport, b.lease.transport
                a.post(BASE, json={})
                clock.return_value += 1
                b.post(BASE, json={})
            clock.return_value += 2
            self.assertIs(self.use(), first)
            self.assertIs(self.use(), second)
            # One connection stays warm, the other is 13 seconds old.
            clock.return_value += 10
            self.assertIs(self.use(), first)
            clock.return_value += 3
            self.assertIs(self.use(), first)
            clock.return_value += 2
            self.assertIs(self.use(), first)
            self.assertEqual(len(endpoint._idle), 1)

    def test_wait_for_a_late_sibling_does_not_restart_the_idle_clock(self):
        with patch.object(endpoint, "monotonic", return_value=200.) as clock:
            with endpoint.model_http_client(config=CONFIG) as client:
                client.post(BASE, json={})
                clock.return_value += 15
            self.assertFalse(endpoint._idle)

    def test_parallel_handshake_can_fall_back_without_cutting_read_or_retry_timeout(self):
        seen = []

        def attempt(transport, request):
            seen.append(dict(request.extensions["timeout"]))
            if len(seen) == 1:
                raise httpx.ConnectTimeout("offline")
            return ok()

        with patch.dict(os.environ, A23_MODEL_MAX_RETRIES="1", A23_DAILY_REQUEST_BUDGET="0",
                        A23_DAILY_TOKEN_BUDGET="0"), patch.object(model_limits, "_wait"), \
                patch.object(httpx.HTTPTransport, "handle_request", attempt):
            with model_limits.chunk_budget(monotonic() + 20, Event(), parallel=True):
                self.use()
                with patch.dict(os.environ, LLM_REQUEST_TIMEOUT="1.25"):
                    self.use()
                with patch.dict(os.environ, A23_MODEL_MAX_RETRIES="0"):
                    self.use()
            with model_limits.chunk_budget(monotonic() + 20, Event()):
                self.use()
            self.use()
        self.assertEqual([s["connect"] for s in seen], [3, 8, 1.25, 8, 8, 8])
        self.assertEqual([s["read"] for s in seen], [120, 120, 1.25, 120, 120, 120])
        self.assertFalse(model_limits.first_parallel_attempt())

    def test_errors_and_streams_discard_leases_and_never_extend_short_deadlines(self):
        with patch.dict(os.environ, LLM_REQUEST_TIMEOUT="1.25"):
            with endpoint.model_http_client(config=CONFIG) as client:
                client.post(BASE, json={})
                with patch.object(httpx.HTTPTransport, "handle_request",
                                  side_effect=httpx.ReadTimeout("offline")) as send:
                    with self.assertRaises(httpx.ReadTimeout):
                        client.post(BASE, json={})
                    send.assert_called_once()
                    self.assertEqual(send.call_args.args[-1].extensions["timeout"]["connect"], 1.25)
        self.assertFalse(endpoint._idle)
        with endpoint.model_http_client(config=CONFIG) as client, client.stream("GET", BASE):
            pass
        self.assertFalse(endpoint._idle)
        with endpoint.model_http_client(config=CONFIG) as client, self.assertRaises(endpoint.InvalidModelURL):
            client.post("https://other.invalid", json={})
        self.assertFalse(endpoint._idle)
