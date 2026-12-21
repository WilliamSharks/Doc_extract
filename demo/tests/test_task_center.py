"""Authenticated, metadata-only task queries and cumulative model use across retries."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine, delete, event
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, file_storage, model_usage, storage_cleanup
from backend.database import BatchResult, ParseTask, TaskModelUsage


class TaskCenterTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.history = self.root / 'history'
        self.history.mkdir()
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.history)}))
        engine = create_engine(f"sqlite:///{self.root / 'tasks.db'}", connect_args={'check_same_thread': False})
        self.addCleanup(engine.dispose)
        database.Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.session))
        self.enterContext(patch.object(file_storage, '_parse_queue', file_storage._ParseQueue()))
        self.client = self.enterContext(api_client(app))
        self.app = app

    def page(self, **params):
        response = self.client.get('/tasks', params=params).raise_for_status()
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertNotIn('private', response.text)
        self.assertNotIn('file_path', response.text)
        return response.json()

    def tasks(self, **params):
        return {row['task_id']: row for row in self.page(**params)['tasks']}

    def batch(self, *, template='', sheet=''):
        sources = []
        for key in ('aabbcc01', 'aabbcc02'):
            name = key + '.txt'
            path = self.history / (key + '_' + name)
            path.write_bytes(b'private source')
            sources.append((key, name, str(path)))
        with self.session() as db:
            return batch_history.register(db, sources, 'pro', template, 'private instructions', sheet_name=sheet)

    def test_authorization_limits_filters_and_daily_summary(self):
        with api_client(self.app, authenticated=False) as guest:
            for path in ('/tasks', '/usage/today'):
                self.assertEqual(guest.get(path).status_code, 401)
        for query in ('limit=0', 'limit=101', 'limit=text', 'offset=-1', 'offset=99999999999999999999',
                      'status=uploaded', 'status=', 'error_category=invalid', 'error_category='):
            with self.subTest(query=query):
                self.assertEqual(self.client.get('/tasks?' + query).status_code, 422)
        with patch.dict(os.environ, {'A23_DAILY_REQUEST_BUDGET': '11'}):
            today = self.client.get('/usage/today').raise_for_status()
            self.assertEqual(today.headers['cache-control'], 'private, no-store')
            self.assertEqual(today.json()['request_limit'], 11)
            self.assertIsNone(today.json()['total_tokens'])
            self.assertEqual(self.page(), dict(tasks=[], total=0, limit=20, offset=0, has_active=False,
                                               daily_usage=today.json()))

    def test_active_order_pagination_and_legacy_category_filters(self):
        states = ('queued', 'processing', 'parsed', 'completed', 'error', 'cancelled',
                  'timed_out', 'interrupted', 'error', 'uploaded')
        with self.session() as db:
            for i, state in enumerate(states):
                body = {'rows': [{'private': 'x' * 100000}]}
                if i == 4:
                    body = {'error': 'Model service request failed (HTTP 429).', 'raw_preview': 'private'}
                if i == 8:
                    body = {'error': 'The model service request timed out.'}
                db.add(ParseTask(task_id=str(i), file_name='private/old.txt' if i == 3 else 'record.txt',
                                 file_path='private', status=state, result_json=json.dumps(body),
                                 created_at=datetime(2025, 1, 1) + timedelta(seconds=i)))
            db.commit()
            rows, total = batch_history._task_rows(db, 100, 0, None, None)
            self.assertEqual(total, 9)
            for row in rows:
                self.assertNotIn('result_json', row._mapping)
                if row.status != 'error':
                    self.assertIsNone(row.legacy_error)
        self.assertEqual(list(self.tasks(limit=3)), ['1', '0', '8'])
        self.assertEqual(list(self.tasks(limit=3, offset=3)), ['7', '6', '5'])
        self.assertEqual(self.tasks(offset=9), {})
        self.assertEqual(self.tasks(status='completed')['3']['filename'], 'Document')
        self.assertEqual(self.tasks(status='queued')['0']['queue_scope'], 'unknown')
        self.assertEqual(list(self.tasks(status='failed')), ['8', '7', '6', '5', '4'])
        self.assertEqual(list(self.tasks(error_category='rate_limit')), ['4'])
        self.assertEqual(list(self.tasks(error_category='cancelled')), ['5'])
        self.assertEqual(list(self.tasks(error_category='timeout', status='error')), ['8'])
        page = self.page(error_category='timeout', status='failed', limit=1, offset=1)
        self.assertEqual((page['total'], page['tasks'][0]['task_id']), (2, '6'))
        self.assertEqual(self.tasks(error_category='timeout', status='parsed'), {})
        self.assertTrue(self.page(status='parsed', q='absent', offset=100)['has_active'])
        self.assertEqual(self.tasks(q='private'), {})

    def test_keyword_search_is_literal_case_insensitive_and_limited_to_public_metadata(self):
        batch = self.batch(template='sensitive.xlsx', sheet='sensitive')
        with self.session() as db:
            for key, name in [('alpha', 'Päris_利润%年报.txt'), ('other', 'report.txt')]:
                db.add(ParseTask(task_id=key, file_name=name, file_path='sensitive', status='parsed',
                                 result_json='{"rows":[{"sensitive":1}]}'))
            db.commit()
        for query in ('  päRIS  ', '利润', '_', '%', '_利润%', 'ALphA'):
            with self.subTest(query=query):
                self.assertEqual(list(self.tasks(q=query)), ['alpha'])
        self.assertEqual(list(self.tasks(q='BBcc01')), ['aabbcc01'])
        self.assertEqual(self.tasks(q='sensitive'), {})
        self.assertEqual(self.tasks(q='private'), {})
        self.assertEqual(self.tasks(q='%.txt'), {})
        self.assertEqual(self.page(q='  ')['total'], 4)
        self.assertEqual(self.page(q='x' * 128)['total'], 0)
        invalid = self.client.get('/tasks', params={'q': 'x' * 129})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()['detail'], 'Search text must be at most 128 characters.')
        visible = self.tasks(q=batch.upper())
        self.assertEqual(set(visible), {'aabbcc01', 'aabbcc02'})
        result = self.page(q=batch, status='queued', offset=1, limit=1)
        self.assertEqual((result['total'], result['tasks'][0]['task_id']), (2, list(visible)[1]))
        self.assertEqual(self.tasks(q=batch, status='failed'), {})

    def test_large_modern_page_fetches_usage_in_bulk_and_does_not_scan_legacy_exports(self):
        with self.session() as db:
            for i in range(55):
                batch = f'b{i:03d}'
                jobs = []
                for key in (batch + 'a', batch + 'b'):
                    jobs.append(dict(task_id=key, source_id=key, filename='file.txt'))
                    db.add(ParseTask(task_id=key, file_name='file.txt', status='parsed'))
                    db.add(TaskModelUsage(task_id=key, batch_id=batch, requests=2))
                db.add(database.ParseBatch(batch_id=batch, jobs_json=json.dumps(jobs), mode='pro', template_name=''))
            db.commit()
            statements = []

            @event.listens_for(db.connection(), 'before_cursor_execute')
            def track_sql(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement)

            page = batch_history.task_page(db, 100, 5)
            self.assertEqual((page['total'], len(page['tasks'])), (110, 100))
            self.assertEqual({row['batch_usage']['requests'] for row in page['tasks']}, {4})
            self.assertLessEqual(len(statements), 8)
            self.assertNotIn('batch_results', ' '.join(statements))

    def test_deep_page_reads_source_metadata_only_for_selected_ids(self):
        with self.session() as db:
            db.add_all(ParseTask(task_id=f't{i:03d}', file_name='ledger.xlsx', file_path='private',
                                 status='error' if i % 2 else 'parsed', created_at=datetime(2025, 1, 1))
                       for i in range(200))
            db.commit()
            # Count actual evaluations of the non-indexed source field. A
            # LIMIT outside the metrics join and global sort reads every row.
            seen = []
            connection = db.connection()
            raw = connection.connection.driver_connection
            raw.create_function('probe_path', 1, lambda key: seen.append(key) or 'private')
            connection.exec_driver_sql('CREATE TEMP VIEW parse_tasks AS SELECT task_id, file_name, '
                                       'probe_path(task_id) AS file_path, status, result_json, created_at '
                                       'FROM main.parse_tasks')
            try:
                for status, count, keys in [(None, 200, ['t002', 't001', 't000']),
                                            ('failed', 100, ['t005', 't003', 't001'])]:
                    seen.clear()
                    rows, total = batch_history._task_rows(db, 3, count - 3, status, None)
                    self.assertEqual(total, count)
                    self.assertEqual([row.task_id for row in rows], keys)
                    self.assertCountEqual(seen, keys)
            finally:
                connection.exec_driver_sql('DROP VIEW temp.parse_tasks')
                raw.create_function('probe_path', 1, None)

    def test_batch_metadata_filter_and_unavailable_or_legacy_sources(self):
        batch = self.batch(template='guide.xlsx', sheet='Data')
        waiting = self.tasks(status='queued')['aabbcc02']
        self.assertEqual((waiting['queue_scope'], waiting['batch_position']), ('batch', 2))
        self.assertEqual((waiting['template_name'], waiting['sheet_name']), ('guide.xlsx', 'Data'))
        self.assertTrue(database.start_queued_task('aabbcc01'))
        with self.session() as db:
            database.update_task(db, 'aabbcc01', 'error', '{"error_category":"budget_exceeded"}')
            # No task ledger or batch ID index existed on installations before this upgrade.
            db.execute(delete(TaskModelUsage))
            db.commit()
        row = self.tasks(q=batch, error_category='budget_exceeded')['aabbcc01']
        self.assertEqual(row['batch_id'], batch)
        self.assertIsNone(row['usage'])
        self.assertIsNone(row['batch_usage'])
        self.assertTrue(row['retryable'])
        (self.history / 'aabbcc01_aabbcc01.txt').unlink()
        self.assertFalse(self.tasks()['aabbcc01']['retryable'])
        retry = self.client.post(f'/batches/{batch}/retry', data={'task_ids': 'aabbcc01'})
        self.assertEqual(retry.status_code, 409)
        with self.session() as db:
            db.add_all([ParseTask(task_id=key, status='error', file_name='file.txt') for key in ('x', 'y')])
            db.add(BatchResult(batch_id='legacy', task_ids_json='["x","y"]', result_json='{"private":"data"}'))
            db.add(BatchResult(batch_id='invalid', task_ids_json='["x","missing"]',
                               created_at=datetime(2099, 1, 1)))
            db.commit()
        legacy = self.tasks()['x']
        self.assertEqual(legacy['batch_id'], 'legacy')
        self.assertFalse(legacy['retryable'])
        self.assertEqual(set(self.tasks(q='LEGACY')), {'x', 'y'})
        self.assertEqual(self.tasks(q='invalid'), {})
        self.assertEqual(self.client.post('/batches/legacy/retry', data={'task_ids': 'x'}).status_code, 409)

    def test_retry_preserves_cumulative_usage_and_detaches_the_old_task(self):
        from backend.embedded import excel_backend

        batch = self.batch()
        raw = json.dumps({'mode': 'rows', 'rows': [{'usage': 'private source column'}],
                          'usage': {'requests': 1000}, 'batch_usage': {'requests': 1000}})

        def attempt(task_id, *, retry=False, tokens=None):
            reservation = model_usage.reserve(task_id, retry=retry, check_active=lambda: None)
            if tokens is not None:
                reservation.record(httpx.Response(200, json={'usage': {'total_tokens': tokens}}))

        def worker(task_id, *_):
            attempt(task_id, tokens=5)
            with self.session() as db:
                database.update_task(db, task_id, 'parsed', raw)

        for key in ('aabbcc01', 'aabbcc02'):
            self.assertTrue(database.start_queued_task(key))
        attempt('aabbcc01')
        attempt('aabbcc01', retry=True, tokens=3)
        attempt('aabbcc02', tokens=7)
        with self.session() as db:
            database.update_task(db, 'aabbcc01', 'error', '{"error_category":"network"}')
            database.update_task(db, 'aabbcc02', 'parsed', raw)
        failed = self.tasks(error_category='network')['aabbcc01']
        self.assertTrue(failed['retryable'])
        self.assertEqual(failed['batch_usage']['requests'], 3)
        self.assertEqual(failed['usage']['retries'], 1)
        retry = f'/batches/{batch}/retry'
        with patch.object(excel_backend, 'excel_background_parse_task', worker):
            response = self.client.post(retry, data={'task_ids': 'aabbcc01'}).raise_for_status()
            new_id = response.json()['tasks'][0]['task_id']
            self.assertEqual(self.client.post(retry, data={'task_ids': 'aabbcc01'}).status_code, 409)
        tasks = self.tasks()
        old = tasks['aabbcc01']
        self.assertFalse(self.page()['has_active'])
        self.assertEqual(self.tasks(q='aabbcc01', status='error')['aabbcc01']['retried_as'], new_id)
        self.assertEqual(self.tasks(q=new_id)[new_id]['retry_of'], 'aabbcc01')
        self.assertEqual(set(self.tasks(q=batch)), {new_id, 'aabbcc02'})
        self.assertIsNone(tasks['aabbcc02']['retry_of'])
        self.assertIsNone(tasks['aabbcc02']['retried_as'])
        self.assertEqual(old['usage'], failed['usage'])
        self.assertFalse(old['retryable'])
        self.assertIsNone(old['batch_id'])
        self.assertIsNone(old['batch_usage'])
        self.assertEqual(tasks[new_id]['status'], 'parsed')
        self.assertEqual(tasks[new_id]['batch_id'], batch)
        self.assertEqual(tasks[new_id]['usage']['requests'], 1)
        total = tasks[new_id]['batch_usage']
        self.assertEqual((total['requests'], total['retries'], total['total_tokens']), (4, 1, 15))
        self.assertEqual(total['unreported_requests'], 1)
        today = self.client.get('/usage/today').json()
        self.assertEqual(self.page()['daily_usage'], today)
        self.assertEqual({k: today[k] for k in total}, total)
        detail = self.client.get('/batches/' + batch).json()
        self.assertEqual(self.client.get('/batches').json()['batches'], [detail])
        self.assertEqual(detail['usage'], total)
        self.assertEqual(detail['tasks'][0]['usage'], tasks[new_id]['usage'])
        result = self.client.get(f'/task/{new_id}/result').raise_for_status().json()
        self.assertEqual(result['usage'], tasks[new_id]['usage'])
        self.assertNotIn('batch_usage', result)
        self.assertEqual(result['rows'], json.loads(raw)['rows'])
        with self.session() as db:
            self.assertEqual(db.get(ParseTask, new_id).result_json, raw)
        self.client.delete('/batches/' + batch).raise_for_status()
        self.assertEqual(self.tasks(q=batch), {})
        for task in self.tasks().values():
            self.assertIsNone(task['retry_of'])
            self.assertIsNone(task['retried_as'])
            self.assertIsNone(task['batch_id'])
            self.assertIsNone(task['batch_usage'])
            self.assertFalse(task['retryable'])

    def test_retry_chains_follow_each_slot_across_upgrades_and_retention(self):
        batch = self.batch()
        originals = ['aabbcc01', 'aabbcc02']
        with self.session() as db:
            for key in originals:
                database.update_task(db, key, 'error', '{"error_category":"network"}')
            db.execute(delete(TaskModelUsage))
            db.commit()
            # Select both slots in reverse order. The replacement IDs must
            # still point to their own originals, even without old ledgers.
            with batch_history.prepare_retry(db, batch, ','.join(reversed(originals)), '', None) as retry:
                first, second = [source[0] for source in retry[0]]
            database.update_task(db, first, 'error', '{"error_category":"network"}')
            database.update_task(db, second, 'parsed', '{"rows":[]}')
            with batch_history.prepare_retry(db, batch, first, '', None) as retry:
                latest = retry[0][0][0]
            database.update_task(db, latest, 'parsed', '{"rows":[]}')
        tasks = self.tasks()
        self.assertEqual(tasks[originals[0]]['retried_as'], first)
        self.assertEqual(tasks[originals[1]]['retried_as'], second)
        self.assertIsNone(tasks[originals[0]]['usage'])
        self.assertEqual(tasks[first]['retry_of'], originals[0])
        self.assertEqual(tasks[first]['retried_as'], latest)
        self.assertIsNone(tasks[first]['batch_id'])
        self.assertEqual(self.tasks(q=latest)[latest]['retry_of'], first)
        self.assertEqual(set(self.tasks(q=batch)), {latest, second})
        with self.session() as db, patch.dict(os.environ, {'A23_BATCH_HISTORY_LIMIT': '1'}):
            db.add(BatchResult(batch_id=batch, task_ids_json=json.dumps([latest, second])))
            db.get(database.ParseBatch, batch).created_at = datetime(2001, 1, 1)
            newer = [('ccdd0001', 'one.txt', ''), ('ccdd0002', 'two.txt', '')]
            batch_history.register(db, newer, 'pro', '', '')
            for key, *_ in newer:
                database.update_task(db, key, 'parsed', '{"rows":[]}')
            self.assertEqual(batch_history.prune_history(db), 1)
        self.assertEqual(self.tasks(q=batch), {})
        for key, row in self.tasks().items():
            if key in tasks:
                self.assertIsNone(row['retry_of'])
                self.assertIsNone(row['retried_as'])
                self.assertIsNone(row['batch_id'])
                self.assertFalse(row['retryable'])
