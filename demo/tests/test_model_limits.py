"""Offline model admission, retry bounds and cancellation through real SDK clients."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
import httpx
from backend import llm_controller, local_config, model_limits as limits
from backend.model_endpoint import ModelRequestError, model_http_client


URL = 'http://127.0.0.1/v1/chat/completions'


def completion():
    return httpx.Response(200, json={
        'id': 'offline', 'object': 'chat.completion', 'created': 0, 'model': 'offline',
        'choices': [{'index': 0, 'finish_reason': 'stop',
                     'message': {'role': 'assistant', 'content': '[{"city":"North"}]'}}],
    })


class ModelLimitsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.object(local_config, 'CONFIG_PATH', self.root / 'settings.json'))
        self.enterContext(patch.dict(os.environ, {
            'HISTORY_FILE_DIR': str(self.root), 'A23_MODEL_MAX_CONCURRENCY': '1',
            'A23_MODEL_MIN_INTERVAL_MS': '0', 'A23_MODEL_MAX_RETRIES': '2',
        }))
        self.enterContext(patch.object(limits, '_gate', limits.RequestGate()))
        self.enterContext(patch.object(llm_controller, 'PARA_USE_PROCESS_POOL', False))
        self.enterContext(patch.object(llm_controller, 'RULE_ALLOW_SKIP_LLM', False))

    def test_config_rejects_out_of_range_or_malformed_numbers(self):
        keys = ['A23_MODEL_MAX_CONCURRENCY', 'A23_MODEL_MIN_INTERVAL_MS', 'A23_MODEL_MAX_RETRIES']
        for key in keys:
            del os.environ[key]
        defaults = limits.ModelLimits(4, .2, 2)
        self.assertEqual(limits.ModelLimits.configured(), defaults)
        for value in ('', 'NaN', '1.1', '-1', ' 1', '+1', '01', '２', '9' * 5000):
            with patch.dict(os.environ, dict.fromkeys(keys, value)):
                self.assertEqual(limits.ModelLimits.configured(), defaults)
        for values, expected in [
            (('0', '60001', '4'), defaults),
            (('1', '0', '0'), limits.ModelLimits(1, 0, 0)),
            (('16', '60000', '3'), limits.ModelLimits(16, 60, 3)),
        ]:
            with patch.dict(os.environ, dict(zip(keys, values))):
                self.assertEqual(limits.ModelLimits.configured(), expected)

    def test_start_interval_is_shared_across_clients_and_retries(self):
        os.environ.update(A23_MODEL_MAX_CONCURRENCY='4', A23_MODEL_MIN_INTERVAL_MS='45')
        starts = []

        def respond(transport, request):
            starts.append(time.monotonic())
            if len(starts) == 1:
                raise httpx.ConnectError('offline')
            return completion()

        with patch.object(httpx.HTTPTransport, 'handle_request', respond), \
                patch.object(limits, '_backoff', return_value=.001), \
                model_http_client() as first, model_http_client(probe=True) as second, \
                ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(client.post, URL, json={}) for client in (first, second)]
            self.assertTrue(all(job.result(timeout=3).is_success for job in jobs))
        self.assertEqual(len(starts), 3)
        self.assertTrue(all(b - a >= .04 for a, b in zip(starts, starts[1:])), starts)

    def test_retry_after_and_transient_failure_replay_same_body_with_bounded_backoff(self):
        payloads = []
        waits = []

        def respond(transport, request):
            payloads.append(request.content)
            if len(payloads) == 1:
                return httpx.Response(429, headers={'Retry-After': '2'})
            if len(payloads) == 2:
                raise httpx.ReadError('offline')
            return completion()

        # A fake monotonic clock exercises long waits without sleeping.
        class Clock:
            now = 0.0

            @classmethod
            def monotonic(cls):
                return cls.now

        def advance(duration):
            waits.append(duration)
            Clock.now += duration

        with patch.object(limits, 'time', Clock), patch.object(limits, '_wait', advance), \
                patch.object(limits.random, 'uniform', return_value=0), \
                patch.object(httpx.HTTPTransport, 'handle_request', respond), model_http_client() as client:
            reply = client.post(URL, json={'input': 'sample'})
        self.assertTrue(reply.is_success)
        self.assertEqual(waits, [2, 1])
        self.assertEqual(json.loads(payloads[0]), {'input': 'sample'})
        self.assertEqual(payloads, [payloads[0]] * 3)

    def test_retry_after_accepts_http_dates_and_ignores_invalid_values(self):
        with patch.object(limits.time, 'time', return_value=100):
            for header, seconds in (('Thu, 01 Jan 1970 00:01:50 GMT', 10), ('invalid', 0),
                                    ('-10', 0), ('Infinity', 0), ('NaN', 0)):
                with self.subTest(header=header):
                    response = httpx.Response(429, headers={'Retry-After': header})
                    self.assertEqual(limits._retry_after(response), seconds)

    def test_unbuffered_request_is_never_replayed(self):
        with patch.object(httpx.HTTPTransport, 'handle_request', side_effect=httpx.WriteError('offline')) as send, \
                model_http_client() as client, self.assertRaises(httpx.WriteError):
            client.post(URL, content=iter([b'input']))
        self.assertEqual(send.call_count, 1)

    def test_no_retry_for_permanent_errors_quota_or_excessive_retry_after(self):
        for status, headers, body in [
            (400, {}, {}), (401, {}, {}), (403, {}, {}), (500, {}, {}),
            (429, {}, {'error': {'code': 'insufficient_quota'}}),
            (429, {'Retry-After': '120'}, {}),
        ]:
            with self.subTest(status=status, headers=headers), patch.object(limits, '_gate', limits.RequestGate()), \
                    patch.object(httpx.HTTPTransport, 'handle_request', return_value=httpx.Response(
                        status, headers=headers, json=body)) as send, model_http_client() as client:
                self.assertEqual(client.post(URL, json={}).status_code, status)
                self.assertEqual(send.call_count, 1)

        def tls_error(*_):
            raise httpx.ConnectError('certificate verification failed') from ssl.SSLError()

        with patch.object(httpx.HTTPTransport, 'handle_request', side_effect=tls_error) as send, \
                model_http_client() as client, self.assertRaises(httpx.ConnectError):
            client.post(URL, json={})
        self.assertEqual(send.call_count, 1)

    def test_exhausted_429_avoids_parser_fallback_and_private_diagnostics(self):
        from backend.embedded import excel_backend, docx_backend, pdf_backend
        source = self.root / 'source.txt'
        source.write_text('North', encoding='utf8')
        for analyze in (excel_backend.excel_analyze_document, docx_backend.docx_analyze_document,
                        pdf_backend.pdf_analyze_document):
            with self.subTest(parser=analyze.__name__), redirect_stdout(StringIO()), \
                    patch.object(limits, '_backoff', return_value=.01), \
                    patch.object(httpx.HTTPTransport, 'handle_request',
                                 side_effect=lambda *_: httpx.Response(429, text='private diagnostic')) as send:
                with self.assertRaises(ModelRequestError) as caught:
                    analyze(str(source), 'ollama', 'city')
                self.assertEqual(caught.exception.category, 'rate_limit')
                self.assertNotIn('private', str(caught.exception))
                self.assertEqual(send.call_count, 3)

    def test_exhausted_network_failure_is_safe_in_public_result_and_history(self):
        os.environ['A23_MODEL_MAX_RETRIES'] = '1'
        with api_client(load_test_app().app) as client, redirect_stdout(StringIO()), \
                patch.object(limits, '_backoff', return_value=.01), \
                patch.object(httpx.HTTPTransport, 'handle_request',
                             side_effect=httpx.ConnectError('secret server address')) as send:
            batch = client.post('/llm/parse/batch', files=[
                ('files', ('one.txt', b'North')), ('files', ('two.txt', b'South')),
            ], data={'provider_type': 'local', 'provider': 'ollama', 'llm_model': 'offline'}).raise_for_status().json()
            history = client.get('/batches/' + batch['batch_id']).json()
            for task in history['tasks']:
                result = client.get('/task/' + task['task_id'] + '/result').json()
                self.assertEqual((task['status'], task['error_category']), ('error', 'network'))
                self.assertEqual(result['error_category'], 'network')
                self.assertNotIn('secret server address', str(result))
            self.assertEqual(send.call_count, 4)

    def test_service_limit_reaches_public_result_without_retrying_exhausted_quota(self):
        failure = {'error': {'type': 'insufficient_quota', 'message': 'private billing details'}}
        with api_client(load_test_app().app) as client, patch.object(
                httpx.HTTPTransport, 'handle_request', side_effect=lambda *_: httpx.Response(429, json=failure)) as send:
            task = client.post('/upload', files={'file': ('source.txt', b'North')}).json()['task_id']
            client.post('/llm/parse', data={'task_id': task, 'provider_type': 'local', 'provider': 'ollama',
                                            'llm_model': 'offline', 'user_requirement': 'city'}).raise_for_status()
            response = client.get('/task/' + task + '/result').raise_for_status()
            self.assertEqual(response.json()['error_category'], 'rate_limit')
            self.assertNotIn('private billing details', response.text)
            self.assertIn('HTTP 429', response.text)
            self.assertEqual(send.call_count, 1)

    def test_cancel_during_backoff_does_not_resubmit_and_preserves_global_cooldown(self):
        from backend.embedded import excel_backend
        entered = threading.Event()
        wait = limits._wait

        def observe_backoff(delay):
            entered.set()
            wait(delay)

        # Exercise the chunk executor with request-scoped model credentials.
        # Explicit settings normally select the non-chunked LangChain path.
        with api_client(load_test_app().app) as client, \
                patch.object(excel_backend, 'excel__primary_analyze_document', llm_controller.analyze_document), \
                patch.object(limits, '_wait', observe_backoff), \
                patch.object(httpx.HTTPTransport, 'handle_request', side_effect=lambda *_: httpx.Response(
                    429, headers={'Retry-After': '10'})) as send, \
                ThreadPoolExecutor(max_workers=1) as worker, redirect_stdout(StringIO()):
            task = client.post('/upload', files={'file': ('source.txt', b'North')}).json()['task_id']
            job = worker.submit(client.post, '/llm/parse', data={
                'task_id': task, 'provider_type': 'local', 'provider': 'ollama',
                'llm_model': 'offline', 'user_requirement': 'city'})
            self.assertTrue(entered.wait(5))
            self.assertEqual(client.post('/task/' + task + '/cancel').json()['status'], 'cancelled')
            job.result(timeout=3).raise_for_status()
            self.assertEqual(client.get('/task/' + task + '/result').json()['status'], 'cancelled')
            with model_http_client() as http, limits.chunk_budget(time.monotonic() + .15, threading.Event()), \
                    self.assertRaises(TimeoutError):
                http.post(URL, json={})
            self.assertEqual(send.call_count, 1)

    def test_timed_out_chunk_cannot_dispatch_another_request(self):
        with patch.object(httpx.HTTPTransport, 'handle_request', side_effect=httpx.ReadTimeout('offline')) as send, \
                model_http_client() as client, limits.chunk_budget(time.monotonic() + .2, threading.Event()):
            with self.assertRaises(TimeoutError):
                client.post(URL, json={})
            self.assertEqual(send.call_count, 1)
        os.environ['A23_MODEL_MAX_RETRIES'] = '0'
        with patch.object(httpx.HTTPTransport, 'handle_request', side_effect=httpx.ConnectError('offline')) as send, \
                model_http_client() as client, self.assertRaises(httpx.ConnectError):
            client.post(URL, json={})
        self.assertEqual(send.call_count, 1)
