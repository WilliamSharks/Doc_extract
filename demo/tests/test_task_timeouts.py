"""Offline checks for blocking workers, cancellation, bounded waits and late writes."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, file_storage as storage


class TaskTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.main = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {
            'HISTORY_FILE_DIR': str(self.root), 'A23_TASK_TIMEOUT_SECONDS': '0.25',
        }))
        self.enterContext(offline_network())
        self.client = self.enterContext(api_client(self.main.app))

    @staticmethod
    def template():
        from docx import Document
        data = BytesIO()
        Document().save(data)
        return 'guide.docx', data.getvalue()

    def upload(self, client):
        return client.post('/upload', files={'file': ('source.txt', b'North')}).json()['task_id']

    def assert_released(self, task_id, status):
        with database.SessionLocal() as db:
            task = db.get(database.ParseTask, task_id)
            self.assertEqual(task.status, status)
            self.assertTrue(Path(task.file_path).is_file())
            self.assertIsNone(db.get(database.ParseTaskOwner, task_id))

    def test_timeout_configuration_has_a_finite_positive_default(self):
        for value in ('', 'bad', '-1', '0', 'inf', 'nan'):
            with self.subTest(value=value), patch.dict(os.environ, {'A23_TASK_TIMEOUT_SECONDS': value}):
                self.assertEqual(storage.task_timeout_seconds(), 1800)
        self.assertEqual(storage.task_timeout_seconds(), 0.25)

    def test_manual_saves_cannot_overwrite_running_or_stopped_tasks(self):
        allowed = ('uploaded', 'parsed', 'completed')
        blocked = ('queued', 'processing', 'timed_out', 'cancelled', 'interrupted', 'error')
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with api_client(app) as client:
                for status in (*allowed, *blocked):
                    with self.subTest(app=app.title, status=status):
                        task_id = self.upload(client)
                        with database.SessionLocal() as db:
                            task = db.get(database.ParseTask, task_id)
                            task.status = status
                            task.result_json = '{"prior":true}'
                            db.commit()
                        saved = client.post('/save', json={'task_id': task_id, 'fields': {'city': 'North'}})
                        self.assertEqual(saved.status_code, 200 if status in allowed else 409)
                        with database.SessionLocal() as db:
                            task = db.get(database.ParseTask, task_id)
                            if status in allowed:
                                self.assertEqual(task.status, 'completed')
                                self.assertEqual(json.loads(task.result_json)['fields']['city'], 'North')
                            else:
                                self.assertEqual((task.status, task.result_json), (status, '{"prior":true}'))

    def test_hung_model_exits_the_queue_and_late_workers_cannot_publish_or_delete(self):
        from backend.embedded import excel_backend, docx_backend, pdf_backend
        for kind, module in [('excel', excel_backend), ('docx', docx_backend), ('pdf', pdf_backend)]:
            entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
            original = getattr(module, kind + '_background_parse_task')

            def slow_model(*args, **kwargs):
                entered.set()
                resume.wait(5)
                return '[{"city":"North"},{"city":"South"}]'

            def observe(*args, **kwargs):
                try:
                    original(*args, **kwargs)
                finally:
                    finished.set()

            with self.subTest(kind=kind), api_client(getattr(self.main, kind + '_app')) as client, \
                    patch.object(module, kind + '_analyze_document', slow_model), \
                    patch.object(module, kind + '_background_parse_task', observe), \
                    patch.object(storage, 'write_debug_raw') as debug:
                task = self.upload(client)
                form = {'task_id': task, 'user_requirement': 'city'}
                try:
                    client.post('/llm/parse', data=form, files={'template_file': self.template()}).raise_for_status()
                    self.assertTrue(entered.is_set())
                    self.assertFalse(finished.is_set())
                    self.assert_released(task, 'timed_out')
                    result = client.get('/task/' + task + '/result').json()
                    self.assertEqual(result['status'], 'timed_out')
                    self.assertEqual(json.loads(result['details'])['code'], 'timed_out')
                    self.assertEqual(client.post('/task/' + task + '/cancel').json()['status'], 'timed_out')
                    self.assertEqual(client.post('/llm/parse', data=form).status_code, 409)
                    self.assertFalse(list(self.root.glob('template_*')))
                finally:
                    resume.set()
                    self.assertTrue(finished.wait(3))
                debug.assert_not_called()
                self.assert_released(task, 'timed_out')

    def test_cancel_active_and_queued_jobs_then_retry_only_those_ids(self):
        # A Word output template no longer overrides the source text reader.
        from backend.embedded import excel_backend
        started, resume, finished = threading.Event(), threading.Event(), threading.Event()
        calls, late_writes = [], []

        def worker(task_id, path, engine, requirement, template):
            calls.append((task_id, requirement, Path(template).is_file()))
            if len(calls) == 1:
                started.set()
                resume.wait(5)
                try:
                    with database.SessionLocal() as db:
                        late_writes.append(database.update_task(db, task_id, 'parsed', '{"late":true}'))
                finally:
                    finished.set()
            else:
                with database.SessionLocal() as db:
                    database.update_task(db, task_id, 'parsed', '{"fields":{}}')

        files = [('files', (name + '.txt', b'North')) for name in ('first', 'second', 'third')]
        files.append(('template_file', self.template()))
        with patch.dict(os.environ, {'A23_TASK_TIMEOUT_SECONDS': '20'}), \
                patch.object(excel_backend, 'excel_background_parse_task', worker), \
                ThreadPoolExecutor(max_workers=1) as executor:
            request = executor.submit(self.client.post, '/llm/parse/batch', data={'user_requirement': 'city'}, files=files)
            try:
                self.assertTrue(started.wait(3))
                batch = self.client.get('/batches?limit=1').json()['batches'][0]
                url = '/batches/' + batch['batch_id']
                ids = [job['task_id'] for job in batch['tasks']]
                self.assertEqual(ids[0], calls[0][0])
                duplicate = self.client.post('/llm/parse', data={'task_id': ids[0], 'user_requirement': 'different'})
                self.assertEqual(duplicate.status_code, 409)
                for task_id in (ids[1], ids[0]):
                    self.assertEqual(self.client.post('/task/' + task_id + '/cancel').json()['status'], 'cancelled')
                request.result(timeout=3).raise_for_status()
                self.assertEqual([item[0] for item in calls], [ids[0], ids[2]])
                self.assertFalse(list(self.root.glob('batch_template_*')))
                self.assertFalse(finished.is_set())
                jobs = self.client.get(url).json()['tasks']
                self.assertEqual([j['status'] for j in jobs], ['cancelled', 'cancelled', 'parsed'])
                self.assertEqual([j['retryable'] for j in jobs], [True, True, False])
                for task_id in ids[:2]:
                    self.assert_released(task_id, 'cancelled')
                retry = self.client.post(url + '/retry', data={'task_ids': ','.join(ids[:2])},
                                         files={'template_file': self.template()})
                retry.raise_for_status()
                new_ids = [j['task_id'] for j in retry.json()['tasks']]
                self.assertEqual(set(new_ids) & set(ids), {ids[2]})
                self.assertEqual([item[0] for item in calls[2:]], new_ids[:2])
                self.assertTrue(all(item[1:] == ('city', True) for item in calls))
            finally:
                resume.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(late_writes, [0])
            self.assert_released(ids[0], 'cancelled')
            self.assertEqual([j['status'] for j in self.client.get(url).json()['tasks']], ['parsed'] * 3)

    def test_timeout_applies_per_worker_and_keeps_instructions_for_a_manual_retry(self):
        from backend.embedded import excel_backend
        resume, finished = threading.Event(), threading.Event()
        calls = []

        def worker(task_id, path, engine, requirement, template):
            calls.append((task_id, requirement))
            if len(calls) == 1:
                resume.wait(5)
                finished.set()
                return
            with database.SessionLocal() as db:
                database.update_task(db, task_id, 'parsed', '{"fields":{"City":{"value":"North"}}}')

        with patch.object(excel_backend, 'excel_background_parse_task', worker):
            try:
                result = self.client.post('/llm/parse/batch', data={'user_requirement': 'city'}, files=[
                    ('files', ('a.txt', b'first')), ('files', ('b.txt', b'second')),
                ]).json()
                url = '/batches/' + result['batch_id']
                jobs = self.client.get(url).json()['tasks']
                self.assertEqual([j['status'] for j in jobs], ['timed_out', 'parsed'])
                self.assertTrue(jobs[0]['retryable'])
                ids = ','.join(job['task_id'] for job in jobs)
                for kind in ('excel', 'word'):
                    export = self.client.get(f'/export/{kind}/batch', params={'task_ids': ids})
                    export.raise_for_status()
                    summary = json.loads(export.headers['X-A23-Export-Summary'])
                    self.assertEqual(summary['exported'], 1)
                    self.assertEqual(summary['reasons'], {'timed_out': 1})
                    self.assertEqual(summary['items'], [{'index': 1, 'reason': 'timed_out'}])
                self.assertEqual(len(calls), 2)
                self.assertFalse(finished.is_set())
                response = self.client.post(url + '/retry', data={'task_ids': jobs[0]['task_id']})
                response.raise_for_status()
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[-1][1], 'city')
                self.assertNotEqual(calls[-1][0], jobs[0]['task_id'])
                self.assertEqual(response.json()['tasks'][1]['task_id'], jobs[1]['task_id'])
            finally:
                resume.set()
                self.assertTrue(finished.wait(3))

    def test_timed_out_chunk_cannot_schedule_more_work_or_exhaust_the_pool(self):
        from backend import llm_controller as controller
        from backend.embedded import excel_backend
        resume, finished = threading.Event(), threading.Event()
        calls = []
        self.enterContext(patch.dict(os.environ, {'A23_MAX_CONCURRENT_TASKS': '1'}))

        def slow_chunk(text, *_):
            calls.append(text)
            resume.wait(5)
            return '[{"city":"North"}]'

        def analyze(*args, **kwargs):
            try:
                return controller.analyze_document(*args, **kwargs)
            finally:
                finished.set()

        for obj, name, value in [
            (controller, 'PARA_USE_PROCESS_POOL', False), (controller, 'PARA_REQUEST_WORKERS', 1),
            (controller, '_prepare_chunks', lambda text: ['first', 'second']),
            (controller, '_extract_one_chunk', slow_chunk),
            (excel_backend, 'excel_analyze_document', analyze),
        ]:
            self.enterContext(patch.object(obj, name, value))
        try:
            task = self.upload(self.client)
            self.client.post('/llm/parse', data={'task_id': task, 'user_requirement': 'city'}).raise_for_status()
            self.assert_released(task, 'timed_out')
            other = self.upload(self.client)
            pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
            waiting = pool.submit(self.client.post, '/llm/parse', data={'task_id': other, 'user_requirement': 'city'})
            deadline = time.monotonic() + 2
            while not database.task_has_status(other, 'queued') and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.client.get('/task/' + other + '/result').json()['status'], 'queued')
            self.client.post('/task/' + other + '/cancel?queued_only=true').raise_for_status()
            waiting.result(timeout=3).raise_for_status()
            self.assert_released(other, 'cancelled')
        finally:
            resume.set()
            self.assertTrue(finished.wait(3))
        self.assertEqual(calls, ['first'])
        self.assert_released(task, 'timed_out')
