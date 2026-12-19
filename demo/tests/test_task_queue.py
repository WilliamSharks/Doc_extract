"""Exercise the process-wide parse queue with real HTTP routes and gated offline workers."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, file_storage, local_config


class TaskQueueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {
            'HISTORY_FILE_DIR': str(self.root), 'A23_TASK_TIMEOUT_SECONDS': '20',
            'A23_MAX_CONCURRENT_TASKS': '2', 'A23_BATCH_HISTORY_LIMIT': '100',
        }))
        self.enterContext(patch.object(local_config, 'CONFIG_PATH', self.root / 'settings.json'))
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.client = self.enterContext(api_client(self.app))
        self.peer = self.enterContext(api_client(self.app))
        self.prefix = uuid4().hex[:10] + '-'
        self.changed = threading.Condition()
        self.blocked = set()
        self.active = set()
        self.peak = 0
        self.calls = []
        self.writes = {}
        self.failures = []
        from backend.embedded import excel_backend, pdf_backend
        self.enterContext(patch.object(excel_backend, 'excel_background_parse_task', self.worker))
        self.enterContext(patch.object(pdf_backend, 'pdf_background_parse_task', self.worker))
        # TestClient waits for ASGI background tasks after sending the response.
        # Drive the POSTs separately so GET and cancellation can run concurrently.
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=6))
        self.addCleanup(self.release_all)

    def worker(self, task_id, path, engine, requirement, template):
        with database.SessionLocal() as db:
            task = db.get(database.ParseTask, task_id)
            name = task.file_name.removeprefix(self.prefix)
            status = task.status
        with self.changed:
            if status != 'processing' or not Path(path).is_file() or (template and not Path(template).is_file()):
                self.failures.append((name, status, 'worker started without an active task or file'))
            self.calls.append((name, task_id, requirement))
            self.active.add(task_id)
            self.peak = max(self.peak, len(self.active))
            self.changed.notify_all()
            if not self.changed.wait_for(lambda: name not in self.blocked, timeout=12):
                self.failures.append((name, 'worker gate expired'))
        try:
            with database.SessionLocal() as db:
                written = database.update_task(db, task_id, 'parsed', '{"fields":{"city":{"value":"North"}}}',
                                               unless_cancelled=True)
        finally:
            with self.changed:
                self.active.remove(task_id)
                self.changed.notify_all()
        with self.changed:
            self.writes[task_id] = written
            self.changed.notify_all()

    def release_all(self):
        with self.changed:
            self.blocked.clear()
            self.changed.notify_all()

    def wait_started(self, name):
        with self.changed:
            self.assertTrue(self.changed.wait_for(lambda: any(c[0] == name for c in self.calls), timeout=4),
                            (name, self.calls))

    def eventually(self, read, ready):
        deadline = time.monotonic() + 4
        while True:
            value = read()
            if ready(value):
                return value
            if time.monotonic() >= deadline:
                self.fail(f'Queue state did not change as expected. Last response: {value!r}')
            time.sleep(0.02)

    def single(self, name):
        # A second TestClient owns a separate ASGI event loop in the same process.
        uploaded = self.peer.post('/upload', files={'file': (self.prefix + name, b'North')})
        uploaded.raise_for_status()
        task = uploaded.json()['task_id']
        request = self.pool.submit(self.peer.post, '/llm/parse', data={'task_id': task, 'user_requirement': 'city'})
        return task, request

    def batch(self, names, template=None):
        files = [('files', (self.prefix + name, b'%PDF-1.4\n%%EOF' if name.endswith('.pdf') else b'North'))
                 for name in names]
        if template:
            files.append(('template_file', template))
        return self.pool.submit(self.client.post, '/llm/parse/batch', files=files, data={'user_requirement': 'city'})

    def find_batch(self, names):
        target = [self.prefix + name for name in names]

        def lookup():
            entries = self.client.get('/batches?limit=100').raise_for_status().json()['batches']
            return next((entry for entry in entries if [t['filename'] for t in entry['tasks']] == target), None)

        return self.eventually(lookup, bool)

    def status(self, task):
        return self.client.get('/task/' + task + '/result').raise_for_status().json()['status']

    def test_config_accepts_only_concurrency_limits_from_one_to_sixteen(self):
        del os.environ['A23_MAX_CONCURRENT_TASKS']
        self.assertEqual(file_storage.max_concurrent_tasks(), 4)
        for value, expected in [('1', 1), ('5', 5), ('16', 16), ('0', 4), ('17', 4), ('-1', 4),
                                ('2.5', 4), ('invalid', 4), ('', 4)]:
            with self.subTest(value=value):
                os.environ['A23_MAX_CONCURRENT_TASKS'] = value
                self.assertEqual(file_storage.max_concurrent_tasks(), expected)

    def test_worker_start_failure_releases_slot_for_the_next_file(self):
        os.environ['A23_MAX_CONCURRENT_TASKS'] = '1'
        start = threading.Thread.start
        rejected = []

        def reject_first(thread):
            if thread.name == 'a23-parse' and not rejected:
                rejected.append(thread.name)
                raise RuntimeError('simulated thread exhaustion')
            return start(thread)

        with patch.object(threading.Thread, 'start', reject_first):
            reply = self.batch(('reject.txt', 'next.txt')).result(timeout=5)
        reply.raise_for_status()
        first, second = [item['task_id'] for item in reply.json()['tasks']]
        self.assertEqual([self.status(first), self.status(second)], ['error', 'parsed'])
        self.assertEqual([call[1] for call in self.calls], [second])
        with database.SessionLocal() as db:
            self.assertIsNone(db.get(database.ParseTaskOwner, first))

    def test_single_and_mixed_batches_share_one_limit_and_keep_each_batch_in_order(self):
        groups = [('one.txt', 'two.pdf'), ('three.pdf', 'four.txt'), ('five.txt', 'six.txt')]
        self.blocked.update(('one.txt', 'three.pdf', 'five.txt', 'single.txt'))
        requests = [self.batch(group) for group in groups[:2]]
        self.wait_started('one.txt')
        self.wait_started('three.pdf')
        requests.append(self.batch(groups[2]))
        single_id, request = self.single('single.txt')
        requests.append(request)
        batches = [self.find_batch(group) for group in groups]
        self.eventually(lambda: self.status(single_id), lambda status: status == 'queued')
        for index, batch in enumerate(batches):
            expected = ['processing', 'queued'] if index < 2 else ['queued', 'queued']
            self.assertEqual([job['status'] for job in batch['tasks']], expected)
            self.assertEqual([self.status(job['task_id']) for job in batch['tasks']], expected)
        self.assertEqual(len(self.calls), 2)
        self.release_all()
        for request in requests:
            request.result(timeout=5).raise_for_status()
        self.assertFalse(self.failures)
        self.assertEqual(self.peak, 2)
        order = [call[0] for call in self.calls]
        self.assertCountEqual(order, [name for group in groups for name in group] + ['single.txt'])
        for first, second in groups:
            self.assertLess(order.index(first), order.index(second))
        self.assertEqual([self.status(call[1]) for call in self.calls], ['parsed'] * 7)

    def test_queued_batch_can_be_reopened_cancelled_and_partially_retried_while_saturated(self):
        from openpyxl import Workbook
        book, data = Workbook(), BytesIO()
        book.active.append(['city'])
        book.save(data)
        book.close()
        template = ('guide.xlsx', data.getvalue())
        os.environ['A23_MAX_CONCURRENT_TASKS'] = '1'
        self.blocked.add('busy.txt')
        busy_id, busy_request = self.single('busy.txt')
        self.wait_started('busy.txt')
        names = ('later.txt', 'skip.txt')
        request = self.batch(names, template)
        batch = self.find_batch(names)
        url = '/batches/' + batch['batch_id']
        ids = [t['task_id'] for t in batch['tasks']]
        with api_client(self.app) as reopened:
            current = reopened.get(url).raise_for_status().json()
            self.assertEqual([job['status'] for job in current['tasks']], ['queued', 'queued'])
            self.assertFalse(current['can_remove'])
            self.assertFalse(any(job['retryable'] for job in current['tasks']))
            self.assertEqual(reopened.delete(url).status_code, 409)
            self.assertEqual(reopened.post('/save', json={'task_id': ids[0]}).status_code, 409)
            self.assertEqual(reopened.post(url + '/retry', data={'task_ids': ids[0]}).status_code, 409)
            self.assertTrue(list(self.root.glob('batch_template_*')))
            for task in reversed(ids):
                self.assertEqual(reopened.post('/task/' + task + '/cancel').json()['status'], 'cancelled')
        request.result(timeout=4).raise_for_status()
        self.assertEqual(self.status(busy_id), 'processing')
        self.assertFalse(list(self.root.glob('batch_template_*')))
        cancelled = self.client.get(url).json()['tasks']
        self.assertEqual([t['status'] for t in cancelled], ['cancelled', 'cancelled'])
        self.assertTrue(all(t['retryable'] for t in cancelled))
        with database.SessionLocal() as db:
            for task in ids:
                self.assertIsNone(db.get(database.ParseTaskOwner, task))
                self.assertTrue(Path(db.get(database.ParseTask, task).file_path).is_file())
        retry = self.pool.submit(self.client.post, url + '/retry', data={'task_ids': ids[0]},
                                 files={'template_file': template})
        replaced = self.eventually(lambda: self.client.get(url).json()['tasks'],
                                   lambda tasks: tasks[0]['task_id'] != ids[0])
        self.assertEqual([t['status'] for t in replaced], ['queued', 'cancelled'])
        self.assertEqual(replaced[1]['task_id'], ids[1])
        self.assertEqual(self.calls, [('busy.txt', busy_id, 'city')])
        self.release_all()
        busy_request.result(timeout=4).raise_for_status()
        retry.result(timeout=4).raise_for_status()
        self.assertFalse(self.failures)
        self.assertEqual(self.calls[1:], [('later.txt', replaced[0]['task_id'], 'city')])
        self.assertEqual(self.status(replaced[0]['task_id']), 'parsed')
        self.assertFalse(list(self.root.glob('batch_template_*')))

    def test_late_workers_hold_the_slot_and_waiting_does_not_use_the_next_deadline(self):
        os.environ['A23_MAX_CONCURRENT_TASKS'] = '1'
        os.environ['A23_TASK_TIMEOUT_SECONDS'] = '0.4'
        for terminal in ('timed_out', 'cancelled'):
            with self.subTest(terminal=terminal):
                slow, next_file = terminal + '.txt', terminal + '-next.txt'
                self.blocked.add(slow)
                slow_id, slow_request = self.single(slow)
                self.wait_started(slow)
                if terminal == 'cancelled':
                    self.client.post('/task/' + slow_id + '/cancel').raise_for_status()
                slow_request.result(timeout=4).raise_for_status()
                self.assertEqual(self.status(slow_id), terminal)
                next_id, request = self.single(next_file)
                self.eventually(lambda: self.status(next_id), lambda status: status == 'queued')
                # Hold the original call past a complete deadline of the waiting task.
                with self.changed:
                    self.assertFalse(self.changed.wait_for(lambda: any(c[1] == next_id for c in self.calls),
                                                           timeout=0.5))
                self.assertEqual(self.status(next_id), 'queued')
                self.release_all()
                request.result(timeout=4).raise_for_status()
                self.assertEqual(self.status(next_id), 'parsed')
                self.assertEqual(self.status(slow_id), terminal)
                self.assertEqual(self.writes[slow_id], 0)
                self.assertEqual(self.writes[next_id], 1)
                self.assertEqual(self.peak, 1)
                self.assertFalse(self.failures)

    def test_queued_only_cancel_cannot_stop_a_task_that_started_after_polling(self):
        os.environ['A23_MAX_CONCURRENT_TASKS'] = '1'
        self.blocked.update(('first.txt', 'started.txt'))
        first, running = self.single('first.txt')
        self.wait_started('first.txt')
        started, pending = self.single('started.txt')
        skipped, cancelled = self.single('skipped.txt')
        for task in (started, skipped):
            self.eventually(lambda: self.status(task), lambda status: status == 'queued')

        def cancel_if_queued(task):
            response = self.client.post('/task/' + task + '/cancel', params={'queued_only': 'true'})
            self.assertEqual(response.status_code, 200)
            return response.json()['status']

        self.assertEqual(cancel_if_queued(skipped), 'cancelled')
        cancelled.result(timeout=4).raise_for_status()
        with self.changed:
            self.blocked.remove('first.txt')
            self.changed.notify_all()
        self.wait_started('started.txt')
        self.assertEqual(cancel_if_queued(started), 'processing')
        self.assertEqual(self.status(started), 'processing')
        with database.SessionLocal() as db:
            self.assertIsNotNone(db.get(database.ParseTaskOwner, started))
            self.assertIsNone(db.get(database.ParseTaskOwner, skipped))
        self.release_all()
        for request in (running, pending):
            request.result(timeout=4).raise_for_status()
        self.assertEqual(cancel_if_queued(started), 'parsed')
        self.assertEqual(self.status(skipped), 'cancelled')
        self.assertEqual([call[1] for call in self.calls], [first, started])
        self.assertFalse(self.failures)
