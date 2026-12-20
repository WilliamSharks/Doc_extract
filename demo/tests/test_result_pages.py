"""Private, snapshot-consistent result windows on disposable task databases."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, result_pages, result_revisions, storage_cleanup
from backend.database import ParseTask, ParseTaskMetrics, TaskModelUsage


PREVIEW = {'X-A23-Preview': '1'}


class ResultPageTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.root / 'files'),
                                                  'A23_RESULT_PAGE_SIZE': '10'}))
        self.engine = create_engine(f"sqlite:///{self.root / 'pages.db'}", connect_args={'check_same_thread': False})
        self.addCleanup(self.engine.dispose)
        database.initialize_schema(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        self.client = self.enterContext(api_client(self.app))

    def put(self, task, data, status='parsed', *, filename='报告.xlsx'):
        with self.factory() as db:
            db.add(ParseTask(task_id=task, status=status, file_name=filename,
                             result_json=data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)))
            db.commit()

    def get(self, task, suffix='', *, status=200, preview=False):
        response = self.client.get(f'/task/{task}/result{suffix}', headers=PREVIEW if preview else {})
        self.assertEqual(response.status_code, status, response.text[:300])
        if status == 200:
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
        return response.json()

    def test_large_sqlite_projection_keeps_sparse_columns_and_omits_document(self):
        rows = [{'No': i, 'City': '天津'} for i in range(301)]
        rows[1] = {'No': 1, 'Flag': {'value': False, 'quote': 'private', 'source_file': 'private'}}
        rows[299] = None
        rows[300] = {'No': 300, 'Final': None}
        self.put('big', dict(mode='rows', columns=['City', 'No', 'City'], rows=rows,
                             preview_rows=rows[:3], source_document={'html': 'private' * 250000},
                             trace_items=[{'quote': 'private'}], raw_preview='private'))
        with self.factory() as db:
            db.add(TaskModelUsage(task_id='big', requests=4, reported_requests=1, total_tokens=200))
            start = datetime(2026, 1, 1)
            db.add(ParseTaskMetrics(task_id='big', started_at=start, finished_at=start + timedelta(seconds=1.5)))
            db.commit()
        with patch.object(result_revisions, 'load_result', side_effect=AssertionError('decoded full task')):
            first = self.get('big', preview=True)
            self.assertEqual(first['result_page'], dict(offset=0, limit=10, total=301, version=0))
            self.assertEqual(first['rows'][0], rows[0])
            self.assertEqual(first['rows'][1], {'No': 1, 'Flag': {'value': False}})
            self.assertEqual(len(first['rows']), 10)
            self.assertEqual(first['source_file'], '报告.xlsx')
            self.assertEqual(first['usage']['total_tokens'], 200)
            self.assertEqual(first['elapsed_seconds'], 1.5)
            self.assertNotIn('revision', first)
            self.assertNotIn('private', json.dumps(first))
            for key in ('trace_items', 'preview_rows', 'raw_preview', 'source_document'):
                self.assertNotIn(key, first)
            last = self.get('big', '/page?offset=299&limit=200&version=0')
            self.assertEqual(last['rows'], [{}, rows[300]])
            self.assertEqual(last['columns'], first['columns'])
            self.assertEqual(first['columns'], ['City', 'No', 'Flag', 'Final'])
            self.assertEqual(self.get('big', '/page?offset=301')['rows'], [])
        full = self.get('big')
        self.assertEqual(full['rows'], rows)
        self.assertIn('source_document', full)
        self.assertNotIn('result_page', full)

    def test_thresholds_and_page_size_config_are_strict(self):
        for raw, expected in [('10', 10), ('200', 200), ('0', 100), ('9', 100), ('201', 100),
                              ('', 100), (' 20', 100), ('1e2', 100), ('20.0', 100), ('010', 100)]:
            with self.subTest(raw=raw), patch.dict(os.environ, A23_RESULT_PAGE_SIZE=raw):
                self.assertEqual(result_pages.page_size(), expected)
        columns = [f'C{i}' for i in range(20)]
        self.put('edge', dict(mode='rows', columns=columns, rows=[{'C0': 1}] * 300))
        self.assertEqual(self.get('edge', preview=True), self.get('edge'))
        self.put('wide', dict(mode='rows', template_headers=columns, rows=[{'extra': 1}] * 300))
        self.assertEqual(len(self.get('wide', preview=True)['rows']), 10)
        self.put('long', dict(mode='rows', rows=[{'x': 0}] * 301))
        self.assertEqual(len(self.get('long', preview=True)['rows']), 10)
        self.put('large', dict(fields={'Code': 0}, source_document={'html': '汉' * 400000}))
        self.assertEqual(self.get('large', preview=True)['result_page']['total'], 1)

    def test_fields_preserve_order_types_and_wrapper_values_only(self):
        data = dict(fields={'a': False, '城市': {'value': '大连', 'quote': 'secret' * 1000},
                            'b': {'value': 0}, 'n': None, 'd': 2.5, 'enabled': {'value': True},
                            'wrap': {'quote': 'secret'}, 'hidden': '__A23_LLM_CONFIG__:private'})
        self.put('fields', data, 'completed', filename='C:/private/path')
        first = self.get('fields', '/page?limit=3')
        self.assertEqual(first['mode'], 'fields')
        self.assertEqual(first['source_file'], 'Document')
        self.assertEqual(list(first['fields']), ['a', '城市', 'b'])
        self.assertIs(first['fields']['a'], False)
        self.assertEqual(first['fields']['城市'], {'value': '大连'})
        self.assertIs(type(first['fields']['b']['value']), int)
        last = self.get('fields', '/page?offset=3&limit=5&original=true')
        self.assertEqual(last['fields'], {'n': None, 'd': 2.5, 'enabled': {'value': True},
                                          'wrap': {'value': None}, 'hidden': '[Configuration redacted]'})
        self.assertIs(last['fields']['enabled']['value'], True)
        self.assertEqual(last['result_page'], dict(offset=3, limit=5, total=8, version=0))

    def test_large_field_identifiers_and_legacy_uploaded_save(self):
        identifier = 123456789012345678901234
        fields = {'a.b': identifier, '编号': {'value': identifier}, **{str(i): i for i in range(300)}}
        self.put('new', {}, 'uploaded')
        self.client.post('/save', json=dict(task_id='new', mode='fields', fields=fields)).raise_for_status()
        first = self.get('new', preview=True)
        self.assertEqual(first['result_page'], dict(offset=0, limit=10, total=302, version=0))
        self.assertNotIn('revision', first)
        self.assertEqual(first['fields']['a.b'], identifier)
        self.assertEqual(first['fields']['编号'], {'value': identifier})
        self.assertEqual(self.get('new', '/page?offset=300&version=0')['fields'], {'298': 298, '299': 299})

    def test_version_conflict_original_and_absolute_review_indices(self):
        self.put('task', dict(mode='rows', rows=[{'N': i} for i in range(301)]))
        item = dict(task_id='task', version=0, changes=[dict(row=12, field='N', value='edited')],
                    confirmed=[0, 10, 11, 15, 222], pending=[9, 12, 13, 256], rules_key='mine')
        self.client.post('/results/revisions', json={'items': [item]}).raise_for_status()
        for original in ('false', 'true'):
            stale = self.get('task', '/page?version=0&original=' + original, status=409)
            self.assertIn('Reload', stale['detail'])
        with patch.object(result_revisions, 'load_result', side_effect=AssertionError('decoded full task')):
            suffix = '/page?offset=10&limit=3&version=1'
            current = self.get('task', suffix)
            initial = self.get('task', suffix + '&original=true')
            self.assertEqual(current['rows'][-1]['N'], 'edited')
            self.assertEqual(initial['rows'][-1]['N'], 12)
            self.assertEqual(current['result_page'], initial['result_page'])
            self.assertEqual(current['revision'], initial['revision'])
            review = current['revision']
            self.assertEqual(review['version'], 1)
            self.assertEqual(review['rules_key'], 'mine')
            self.assertEqual(review['confirmed'], [10, 11])
            self.assertEqual(review['pending'], [12])
            self.assertTrue(review['history'])
            self.assertTrue(review['has_original'])
            self.assertEqual(self.get('task', preview=True)['revision']['confirmed'], [0])
        self.assertEqual(self.get('task')['revision']['confirmed'], item['confirmed'])

    def test_revision_during_projection_cannot_mix_new_rows_with_old_version(self):
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar(), 'wal')
        self.put('concurrent', dict(mode='rows', rows=[{'N': i} for i in range(301)]))
        original = result_pages._sqlite_window

        def save_after_head(*args):
            with self.factory() as writer:
                change = dict(row=200, field='N', value='edited')
                result_revisions.apply(writer, dict(items=[dict(task_id='concurrent', version=0, changes=[change])]))
            return original(*args)

        with patch.object(result_pages, '_sqlite_window', side_effect=save_after_head):
            first = self.get('concurrent', '/page?offset=200&limit=1&version=0')
        self.assertEqual(first['rows'], [{'N': 200}])
        self.assertEqual(first['result_page']['version'], 0)
        self.get('concurrent', '/page?offset=200&limit=1&version=0', status=409)
        second = self.get('concurrent', '/page?offset=200&limit=1&version=1')
        self.assertEqual(second['rows'], [{'N': 'edited'}])
        self.assertEqual(second['revision']['pending'], [200])

    def test_worker_completion_between_preview_check_and_response_keeps_paging(self):
        self.put('finishing', {}, 'processing')
        rows = [{'ID': i} for i in range(305)]
        read = result_pages.response_page

        def finish_after_check(*args, **kwargs):
            response = read(*args, **kwargs)
            with self.factory() as db:
                task = db.get(ParseTask, 'finishing')
                task.result_json = json.dumps(dict(mode='rows', rows=rows))
                task.status = 'parsed'
                db.commit()
            return response

        with patch.object(result_pages, 'response_page', finish_after_check), patch.object(
                storage_cleanup, 'release_source') as release:
            pending = self.get('finishing', preview=True)
            self.assertEqual(pending['status'], 'processing')
            self.assertNotIn('rows', pending)
            release.assert_not_called()
        self.assertEqual(self.get('finishing', preview=True)['rows'], rows[:10])

    def test_auth_validation_and_non_success_results(self):
        self.put('legacy', {'rows': [{'x': 0}]})
        with api_client(self.app, authenticated=False) as guest:
            self.assertEqual(guest.get('/task/legacy/result/page').status_code, 401)
        self.assertEqual(self.get('legacy', '/page?version=0')['rows'], [{'x': 0}])
        for params in ('limit=0', 'limit=201', 'limit=abc', 'offset=-1', 'offset=9223372036854775808',
                       'version=-1', 'version=bad', 'original=not-valid'):
            with self.subTest(params=params):
                self.get('legacy', '/page?' + params, status=422)
        self.get('missing', '/page', status=404)
        for status in ('queued', 'uploaded', 'processing', 'cancelled', 'timed_out', 'error', 'interrupted'):
            self.put(status, {'error': 'Invalid document.'}, status)
            self.assertEqual(self.get(status, preview=True), self.get(status))
            self.get(status, '/page', status=409)
        for key, raw in [('broken', '{'), ('preview', {'mode': 'rows', 'preview_rows': [{'x': 1}]})]:
            self.put(key, raw)
            self.assertEqual(self.get(key, preview=True), self.get(key))
            self.get(key, '/page', status=409)

    def test_stream_and_legacy_without_json1_preserve_projection(self):
        rows = [None, {'A': {'value': False, 'quote': 'secret'}}, {'B': '__A23_LLM_CONFIG__:private'}]
        self.put('legacy', dict(mode='rows', template_headers=['B', 'A'], rows=rows))
        expected = self.get('legacy', '/page?offset=1&limit=2')
        with self.factory() as db:
            self.assertEqual(list(result_pages.iter_rows(db, 'legacy', offset=1, limit=2)), expected['rows'])
            self.assertEqual(list(result_pages.iter_rows(db, 'legacy', raw=True))[-1], rows[-1])
            self.assertEqual(result_pages.read_page(db, 'legacy', raw=True)['rows'][-1], rows[-1])
        def no_json1(conn, cursor, statement, params, context, many):
            if 'json_each(' in statement or 'json_extract(' in statement:
                raise OperationalError(statement, params, Exception('no such function: json_extract'))
        event.listen(self.engine, 'before_cursor_execute', no_json1)
        self.addCleanup(event.remove, self.engine, 'before_cursor_execute', no_json1)
        self.assertEqual(self.get('legacy', '/page?offset=1&limit=2'), expected)
        with self.factory() as db:
            self.assertEqual(list(result_pages.iter_rows(db, 'legacy', offset=1)), expected['rows'])
