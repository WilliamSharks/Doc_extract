"""Concurrent ASGI batches with real SQLite, templates and the shared model HTTP client."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from openpyxl import Workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, file_storage, local_config, model_endpoint


class ModelPressureTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {
            'HISTORY_FILE_DIR': str(self.root), 'A23_MAX_CONCURRENT_TASKS': '4',
            'A23_TASK_TIMEOUT_SECONDS': '30', 'A23_MODEL_MAX_CONCURRENCY': '2',
            'A23_MODEL_MIN_INTERVAL_MS': '0', 'A23_MODEL_MAX_RETRIES': '1',
        }))
        self.enterContext(patch.object(local_config, 'CONFIG_PATH', self.root / 'models.json'))
        app = load_test_app().app
        self.clients = [self.enterContext(api_client(app)) for _ in range(3)]
        self.observer = self.enterContext(api_client(app))
        self.connections = database.engine.pool.checkedout()
        book, data = Workbook(), BytesIO()
        book.active.append(['city'])
        book.save(data)
        book.close()
        self.template = ('fields.xlsx', data.getvalue())

        self.changed = threading.Condition()
        self.release = threading.Event()
        self.ids = {}
        self.submitted = set()
        self.finished = set()
        self.received = Counter()
        self.responses = []
        self.active = self.peak = 0
        self.retry_first = False
        self.expired = False
        from backend.embedded import excel_backend
        self.enterContext(patch.object(excel_backend, 'excel_classify_template_headers_by_ai',
                                       return_value=(['city'], {})))
        self.enterContext(patch.object(excel_backend, 'excel_analyze_document', self.analyze))
        self.enterContext(patch.object(httpx.HTTPTransport, 'handle_request',
                                       lambda transport, request: self.respond(request)))
        self.requests = self.enterContext(ThreadPoolExecutor(max_workers=len(self.clients)))
        self.addCleanup(self.release.set)

    def analyze(self, file_path, **kwargs):
        task_id = file_storage.current_parse.get().task_id
        with self.changed:
            self.ids[Path(file_path).read_text(encoding='utf-8')] = task_id
        try:
            with ThreadPoolExecutor(max_workers=2) as chunks:
                jobs = [chunks.submit(copy_context().run, self.chunk, task_id, i) for i in range(2)]
                return json.dumps([job.result() for job in jobs])
        finally:
            with self.changed:
                self.finished.add(task_id)
                self.changed.notify_all()

    def chunk(self, task_id, index):
        with model_endpoint.model_http_client() as client:
            with self.changed:
                self.submitted.add((task_id, index))
                self.changed.notify_all()
            response = client.post('http://127.0.0.1/v1/chat/completions', json=[task_id, index])
            return response.raise_for_status().json()

    def respond(self, request):
        key = tuple(json.loads(request.content))
        with self.changed:
            status = 429 if self.retry_first and not self.received else 200
            if status == 429:
                self.retry_key = key
            self.received[key] += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.changed.notify_all()
        try:
            if not self.release.wait(15):
                self.expired = True
            # A streaming body exposes any retry response left unclosed.
            data = json.dumps({'city': f'{key[0]}-{key[1]}'}).encode()
            response = httpx.Response(status, headers={'Retry-After': '0'}, stream=httpx.ByteStream(data))
            with self.changed:
                self.responses.append(response)
            return response
        finally:
            with self.changed:
                self.active -= 1

    def submit(self, client, names):
        files = [('files', (name + '.txt', name.encode())) for name in names]
        files.append(('template_file', self.template))
        return self.requests.submit(client.post, '/llm/parse/batch', files=files, data={'user_requirement': 'city'})

    def wait_for(self, condition):
        with self.changed:
            self.assertTrue(self.changed.wait_for(condition, timeout=6), (self.ids, self.submitted, self.received))

    def check_waiting_connections(self):
        # The watcher briefly checks durable task status while the transport is blocked.
        deadline = time.monotonic() + 2
        while database.engine.pool.checkedout() > self.connections:
            if time.monotonic() >= deadline:
                self.fail('Waiting model requests kept SQLite connections checked out')
            time.sleep(0.01)

    def check_complete(self, completed, stopped=None):
        expected = dict.fromkeys(completed, 'parsed')
        expected.update(stopped or {})
        with database.SessionLocal() as db:
            for task_id, status in expected.items():
                row = db.get(database.ParseTask, task_id)
                self.assertEqual(row.status, status, task_id)
                self.assertIsNone(db.get(database.ParseTaskOwner, task_id))
                if status == 'parsed':
                    values = [item['city'] for item in json.loads(row.result_json)['rows']]
                    self.assertEqual(values, [f'{task_id}-0', f'{task_id}-1'])
        self.assertEqual(self.finished, set(expected))
        self.assertEqual(self.active, 0)
        self.assertFalse(self.expired)
        self.assertTrue(all(response.is_closed for response in self.responses))
        self.assertFalse(list(self.root.glob('batch_template_*')))
        self.assertEqual(database.engine.pool.checkedout(), self.connections)

    def test_overlapping_batches_share_capacity_and_replay_only_the_throttled_chunk(self):
        self.retry_first = True
        requests = [self.submit(client, (f'{i}-first', f'{i}-last')) for i, client in enumerate(self.clients)]
        # Each batch processes its own files in order. Six chunks now contend for two slots.
        self.wait_for(lambda: len(self.submitted) == 6 and self.active >= 2)
        for task in list(self.ids.values()):
            status = self.observer.get(f'/task/{task}/result').raise_for_status().json()['status']
            self.assertEqual(status, 'processing')
        self.assertEqual(len(list(self.root.glob('batch_template_*'))), 3)
        self.check_waiting_connections()
        self.release.set()
        completed = [job['task_id'] for request in requests
                     for job in request.result(timeout=10).raise_for_status().json()['tasks']]
        self.assertEqual(len(completed), 6)
        self.assertEqual(self.peak, 2)
        self.assertEqual(self.received, Counter(self.submitted) + Counter([self.retry_key]))
        self.check_complete(completed)

    def test_stopped_waiters_do_not_call_the_model_or_block_a_manual_retry(self):
        os.environ['A23_MODEL_MAX_CONCURRENCY'] = '1'
        busy = self.submit(self.clients[0], ('busy', 'next'))
        self.wait_for(lambda: len(self.submitted) == 2 and self.active == 1)
        waiting = self.submit(self.clients[1], ('cancel', 'timeout'))
        self.wait_for(lambda: len(self.submitted) == 4)
        self.check_waiting_connections()
        # Existing workers already have their own deadlines. Only the next file gets a short one.
        os.environ['A23_TASK_TIMEOUT_SECONDS'] = '1.2'
        cancelled = self.ids['cancel']
        reply = self.observer.post(f'/task/{cancelled}/cancel').raise_for_status()
        self.assertEqual(reply.json()['status'], 'cancelled')
        self.wait_for(lambda: len(self.submitted) == 6)
        timed_out = self.ids['timeout']
        batch = waiting.result(timeout=6).raise_for_status().json()
        self.wait_for(lambda: {cancelled, timed_out} <= self.finished)
        url = '/batches/' + batch['batch_id']
        jobs = self.observer.get(url).raise_for_status().json()['tasks']
        self.assertEqual([job['status'] for job in jobs], ['cancelled', 'timed_out'])
        self.assertTrue(all(job['retryable'] for job in jobs))
        self.assertEqual({task for task, _ in self.received}, {self.ids['busy']})
        self.assertEqual(len(list(self.root.glob('batch_template_*'))), 1)

        os.environ['A23_TASK_TIMEOUT_SECONDS'] = '30'
        retry = self.requests.submit(self.clients[2].post, url + '/retry',
                                     data={'task_ids': f'{cancelled},{timed_out}'},
                                     files={'template_file': self.template})
        self.wait_for(lambda: len(self.submitted) == 8)
        self.check_waiting_connections()
        self.release.set()
        original = busy.result(timeout=8).raise_for_status().json()['tasks']
        replacements = retry.result(timeout=8).raise_for_status().json()['tasks']
        completed = [job['task_id'] for job in original + replacements]
        self.assertEqual(len(set(completed) - {cancelled, timed_out}), 4)
        self.assertEqual(self.peak, 1)
        self.assertEqual(self.received, Counter((task, i) for task in completed for i in range(2)))
        self.check_complete(completed, {cancelled: 'cancelled', timed_out: 'timed_out'})
