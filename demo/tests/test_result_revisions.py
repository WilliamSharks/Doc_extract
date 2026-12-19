"""Version checks, original snapshots, review state and downstream result consumers."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from docx import Document
from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, result_revisions as revisions, storage_cleanup
from backend.database import ParseTask, ResultRevision


def edit(task_id, value, *, version=0, row=0, field='Amount', **options):
    return dict(task_id=task_id, version=version,
                changes=[dict(row=row, field=field, value=value)], **options)


class ResultRevisionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.root / 'files'),
                                                  'A23_REVISION_MAX_CHANGES': '10000'}))
        self.engine = create_engine(f"sqlite:///{self.root / 'tasks.db'}", connect_args={'check_same_thread': False})
        self.addCleanup(self.engine.dispose)
        # Existing parse_tasks rows gain the side table without any schema changes.
        ParseTask.__table__.create(self.engine)
        database.initialize_schema(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        self.client = self.enterContext(api_client(self.app))
        self.rows = dict(mode='rows', columns=['Amount', 'Paid', 'City'],
                         rows=[{'Amount': 7, 'Paid': False}, {'Amount': 0, 'City': 'Rome'}],
                         preview_rows=[{'Amount': 7, 'Paid': False}], row_count=2,
                         source_document={'html': 'source document'},
                         trace_items=[dict(row_index=0, field='Amount', value=7, display_value=7, quote='original quote',
                                           search_text='7', source_selector='A2')])
        self.fields = dict(mode='fields', fields={'Name': 'Original', 'Amount': {
            'value': 0, 'quote': 'source paragraph', 'source_file': 'proof.txt'}},
            trace_items=[dict(field='Amount', value=0, quote='source paragraph')])
        self.add('a', self.rows)
        self.add('b', self.fields)

    def add(self, key, data, status='parsed'):
        raw = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        with self.factory() as db:
            db.add(ParseTask(task_id=key, file_name=key + '.txt', file_path='', status=status, result_json=raw))
            db.commit()

    def get(self, key='a', original=False):
        response = self.client.get(f'/task/{key}/result', params={'original': original}).raise_for_status()
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        return response.json()

    def save(self, *items, restore=False, status=200):
        response = self.client.post('/results/' + ('restore' if restore else 'revisions'), json={'items': items})
        self.assertEqual(response.status_code, status, response.text[:800])
        if status == 200:
            return [item['revision'] for item in response.json()['items']]
        return response.json()['detail']

    def plan(self, *items, status=200):
        response = self.client.post('/results/revisions/plan', json={'items': items})
        self.assertEqual(response.status_code, status, response.text[:500])
        if status == 200:
            self.assertIn('no-store', response.headers['cache-control'])
            return response.json()['items']

    def test_read_only_merge_plan_preserves_unrelated_edits_and_rechecks_version_on_save(self):
        first = edit('a', 'Remote', confirmed=[1])
        first['changes'].append(dict(row=1, field='City', value='Paris'))
        self.save(first)
        local = edit('a', 'Local', confirmed=[0])
        local['changes'].extend([dict(row=0, field='Paid', value='Yes'), dict(row=1, field='City', value='Paris')])
        other = edit('b', 'Text', row=1)
        self.save(local, other, status=409)
        prepared, other_plan = self.plan(local, other)
        self.assertEqual(prepared.pop('conflicts'), [{'row': 0, 'field': 'Amount', 'local': 'Local', 'server': 'Remote'}])
        self.assertEqual(prepared.pop('skipped_reviews'), 1)
        self.assertEqual(prepared['changes'], [dict(row=0, field='Paid', value='Yes')])
        self.assertEqual(other_plan['version'], 0)
        self.assertNotIn('revision', self.get('b'))
        self.assertEqual(self.get()['revision']['version'], 1)
        self.assertNotIn('source document', str(prepared))
        self.assertNotIn('original quote', str(prepared))
        self.save(prepared)
        now = self.get()
        self.assertEqual(now['rows'], [dict(Amount='Remote', Paid='Yes'), dict(Amount=0, City='Paris')])
        self.assertEqual(now['revision']['confirmed'], [1])
        self.assertEqual(now['revision']['pending'], [0])
        self.save(prepared, other, status=409)
        self.assertNotIn('revision', self.get('b'))

    def test_merge_handles_wrapped_fields_typed_values_and_review_only_changes(self):
        self.save(edit('b', False, row=1), edit('a', 'New city', row=1, field='City'))
        vertical, detail = self.plan(edit('b', '0', row=1), dict(task_id='a', version=0,
                                    review_delta={'confirmed': [0, 1]}))
        self.assertEqual(vertical['conflicts'], [dict(row=1, field='Amount', local='0', server=False)])
        self.assertIs(vertical['conflicts'][0]['server'], False)
        self.assertEqual(detail['review_delta']['confirmed'], [0])
        self.assertEqual(detail['skipped_reviews'], 1)
        self.assertEqual(detail['changes'], [])
        self.assertNotIn('proof.txt', str(vertical))
        self.plan(edit('a', 'x', version=2), status=409)
        self.plan(edit('a', 'x', field='missing'), status=400)
        self.plan(edit('b', 'x', row=0), status=400)
        self.plan(edit('a', 'x', row=-1), status=400)
        self.plan(edit('a', 'x'), edit('a', 'y'), status=400)

    def test_reconfirmation_survives_independent_edits_but_not_an_unseen_column_change(self):
        self.save(dict(task_id='a', version=0, confirmed=[0], pending=[]))
        local = edit('a', '10', version=1, review_delta={'confirmed': [0]})
        self.save(edit('a', 'London', version=1, row=1, field='City', review_delta={'pending': [1]}))
        plan, = self.plan(local)
        self.assertEqual(plan['review_delta']['confirmed'], [0])
        self.save(edit('a', True, version=2, field='Paid', review_delta={'confirmed': [0]}))
        plan, = self.plan(local)
        self.assertEqual(plan['review_delta']['confirmed'], [])
        self.assertEqual(plan['skipped_reviews'], 1)
        self.assertEqual(plan['changes'], local['changes'])
        self.assertEqual(plan['conflicts'], [])

    def test_merge_never_guesses_an_evicted_base_or_a_new_schema(self):
        with patch.dict(os.environ, {'A23_REVISION_HISTORY_LIMIT': '1'}):
            for version in range(3):
                self.save(edit('a', str(version), version=version))
            self.plan(edit('a', 'stale', version=1), status=409)
        with self.factory() as db:
            task = db.get(ParseTask, 'a')
            task.result_json = json.dumps({'mode': 'fields', 'fields': {'Amount': 3}})
            db.commit()
        self.plan(edit('a', 'stale', version=2), status=409)
        self.assertEqual(self.get()['revision']['version'], 3)

    def test_preserves_original_evidence_and_types_across_clients_and_restore(self):
        original = self.get(original=True)
        self.assertNotIn('revision', original)
        current, vertical = self.save(edit('a', '42', confirmed=[0], pending=[1], rules_key='aaa'),
                                      edit('b', False, row=1))
        self.assertEqual(current['version'], 1)
        self.assertTrue(current['has_original'])
        self.assertEqual(current['confirmed'], [0])
        self.assertEqual(current['pending'], [1])
        self.assertEqual(current['history'][0]['samples'], [dict(row=0, field='Amount')])
        self.assertEqual(vertical['pending'], [1])
        self.assertNotIn('original quote', str(current))
        with api_client(self.app) as other:
            data = other.get('/task/a/result').raise_for_status().json()
            self.assertEqual(data['status'], 'completed')
            self.assertEqual(data['revision'], current)
            self.assertEqual(data['rows'][0], {'Amount': '42', 'Paid': False})
            self.assertIs(data['rows'][0]['Paid'], False)
            self.assertIs(type(data['rows'][1]['Amount']), int)
            self.assertEqual(data['preview_rows'], data['rows'][:1])
            self.assertEqual(data['source_document'], self.rows['source_document'])
            self.assertEqual(data['trace_items'][0], {**original['trace_items'][0], 'value': '42', 'display_value': '42'})
        field = self.get('b')
        self.assertEqual(field['fields']['Amount'], dict(value=False, quote='source paragraph', source_file='proof.txt'))
        self.assertIs(field['trace_items'][0]['value'], False)
        self.assertEqual(self.get(original=True)['rows'], self.rows['rows'])
        self.save(edit('a', 'new', version=1))
        with self.factory() as db:
            self.assertNotIn('revision', json.loads(db.get(ParseTask, 'a').result_json))
            self.assertEqual(db.get(ResultRevision, 'a').original_json, json.dumps(self.rows))
        (restored,) = self.save({'task_id': 'a', 'version': 2}, restore=True)
        self.assertEqual(restored['version'], 3)
        self.assertEqual(restored['history'][0]['action'], 'restore')
        self.assertEqual(restored['confirmed'] + restored['pending'], [])
        self.assertEqual(self.get()['rows'], original['rows'])
        with self.factory() as db:
            self.assertEqual(db.get(ParseTask, 'a').result_json, json.dumps(self.rows))
        self.save(edit('a', 'stale', version=2), status=409)

    def test_rules_change_and_reopening_reset_only_expected_review_state(self):
        self.save(dict(task_id='a', version=0, confirmed=[0, 1], rules_key='old'))
        state, = self.save(edit('a', 'corrected', version=1, rules_key='old'))
        self.assertEqual((state['confirmed'], state['pending']), ([1], [0]))
        state, = self.save(dict(task_id='a', version=2, confirmed=[0], pending=[], rules_key='old'))
        self.assertEqual((state['confirmed'], state['pending']), ([0], []))
        state, = self.save(dict(task_id='a', version=3, pending=[1], rules_key='new'))
        self.assertEqual((state['rules_key'], state['confirmed'], state['pending']), ('new', [], [1]))
        for version in range(4, 22):
            state, = self.save(edit('a', 'label' + str(version), version=version, field='City'))
        self.assertEqual(len(state['history']), 20)
        self.assertEqual(self.get()['rows'][0]['City'], 'label21')
        self.assertNotIn('label21', str(state['history']))

    def test_invalid_coordinates_payloads_and_oversized_edits_leave_no_history(self):
        with api_client(self.app, authenticated=False) as guest:
            for route in ('/results/revisions', '/results/restore'):
                self.assertEqual(guest.post(route, json={}).status_code, 401)
        self.save(status=400)
        self.save(edit('a', 1), edit('a', 2), status=400)
        for item in (edit('b', 2, row=0), edit('a', 1, field='unknown'), edit('a', 'x', row=True),
                     edit('a', 2, version=True), edit('a', 'x', row=2), edit('a', {'value': 2}),
                     edit('a', ['x']), edit('a', 'bad\x00text'), edit('a', 'x' * 32768),
                     edit('a', 1, pending=[-1]), edit('a', 1, confirmed=[0], pending=[0]),
                     edit('a', 1, confirmed=[1, 1]), edit('a', 1, rules_key='bad key'),
                     edit('a', 1, rules_key='x' * 65), edit('a', 1, source_document={}),
                     dict(task_id='a', version=0, changes=edit('a', 2)['changes'] * 2)):
            self.save(item, status=400)
        self.save({'task_id': 'a', 'version': 0}, restore=True, status=409)
        self.save(edit('missing', 'x'), status=404)
        with patch.object(revisions, '_MAX_BYTES', 16):
            self.save(edit('a', 2), status=413)
        for key, data, status in [('running', self.rows, 'processing'), ('stopped', self.rows, 'cancelled'),
                                  ('broken', '{', 'parsed'), ('empty', {}, 'completed'),
                                  ('preview', {'mode': 'rows', 'preview_rows': [{'Amount': 4}]}, 'parsed')]:
            self.add(key, data, status)
            self.save(edit(key, 1), status=409)
        self.assertNotIn('revision', self.get())

    def test_ten_thousand_changes_limit_and_configuration_fallback(self):
        count = 10000
        self.add('large', {'mode': 'rows', 'rows': [{'Amount': 0}] * count})
        item = dict(task_id='large', version=0,
                    changes=[{'row': i, 'field': 'Amount', 'value': i + 1} for i in range(count)])
        for invalid in ('-1', '0', '01', '1.5', '100001', 'x'):
            with patch.dict(os.environ, {'A23_REVISION_MAX_CHANGES': invalid}):
                self.assertEqual(revisions.max_changes(), count)
        with patch.dict(os.environ, {'A23_REVISION_MAX_CHANGES': '1'}):
            self.save(item, status=413)
        state, = self.save(item)
        self.assertEqual(state['history'][0]['changed'], count)
        self.assertEqual(len(state['history'][0]['samples']), 5)
        self.assertEqual(self.get('large')['rows'][-1]['Amount'], count)

    def test_atomic_batch_rejection_and_concurrent_first_save(self):
        self.save(edit('a', 4), edit('b', 8, row=1, version=1), status=409)
        self.assertNotIn('revision', self.get())
        self.assertEqual(self.get()['rows'][0]['Amount'], 7)
        wait = Barrier(2)

        def save(value):
            with self.factory() as db:
                wait.wait(timeout=10)
                try:
                    revisions.apply(db, {'items': [edit('a', value)]})
                    return 200, value
                except HTTPException as exc:
                    return exc.status_code, value

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = sorted(pool.map(save, [41, 42]))
        self.assertEqual([status for status, _ in attempts], [200, 409])
        self.assertEqual(self.get()['rows'][0]['Amount'], attempts[0][1])
        self.assertEqual(self.get(original=True)['rows'][0]['Amount'], 7)
        self.save(dict(task_id='a', version=1), dict(task_id='b', version=0), restore=True, status=409)
        self.assertEqual(self.get()['revision']['version'], 1)

    def test_legacy_save_works_until_review_but_invalidates_stale_version_zero(self):
        payload = dict(task_id='a', mode='rows', columns=['Amount'], rows=[{'Amount': 40}])
        self.client.post('/save', json=payload).raise_for_status()
        self.save(edit('a', 2), status=409)
        self.client.post('/save', json=payload).raise_for_status()
        self.assertEqual(self.get()['revision']['version'], 2)
        self.save(edit('a', 41, version=2))
        self.assertEqual(self.client.post('/save', json=payload).status_code, 409)
        self.assertEqual(self.get()['rows'][0]['Amount'], 41)
        self.assertEqual(self.get(original=True)['rows'], self.rows['rows'])

    def test_saved_aggregate_export_and_template_fill_read_current_values(self):
        with self.factory() as db:
            jobs = [dict(task_id=key, source_id=key, filename=key + '.txt') for key in ('a', 'b')]
            db.add(database.ParseBatch(batch_id='not-saved', jobs_json=json.dumps(jobs),
                                       mode='pro', template_name=''))
            db.commit()
        self.client.post('/batch/save', json=dict(batch_id='saved', task_ids=['a', 'b'], mode='rows',
                                                  columns=['Amount'], rows=[{'Amount': 'stale'}])).raise_for_status()
        self.save(edit('a', '=1+2'), edit('b', 'Revised', field='Name'))

        def sheet(response):
            book = load_workbook(BytesIO(response.raise_for_status().content))
            self.addCleanup(book.close)
            return book.active

        for params in ({'task_ids': 'a,b'}, {'batch_id': 'saved'}, {'batch_id': 'saved', 'task_ids': 'a,b'},
                       {'batch_id': 'not-saved'}):
            result = sheet(self.client.get('/export/excel/batch', params=params))
            self.assertEqual(result['A2'].value, '=1+2')
            self.assertEqual(result['A2'].data_type, 's')
            self.assertIn('Revised', list(result.values)[-1])
        single = sheet(self.client.get('/export/excel?task_id=a'))
        self.assertEqual((single['A2'].value, single['A2'].data_type), ('=1+2', 's'))
        self.assertEqual(sheet(self.client.get('/export/excel?task_id=b'))['A2'].value, 'Revised')
        doc = Document(BytesIO(self.client.get('/export/docx?task_id=b').raise_for_status().content))
        self.assertEqual(doc.tables[0].cell(1, 1).text, 'Revised')
        book, stream = Workbook(), BytesIO()
        book.active.append(['Name', 'Amount'])
        book.save(stream)
        book.close()
        response = self.client.post('/autofill', data={'task_id': 'b'},
                                    files={'template_file': ('form.xlsx', stream.getvalue())})
        filled = sheet(self.client.get(response.raise_for_status().json()['download_url']))
        self.assertEqual(filled['A2'].value, 'Revised')
        self.assertEqual(str(filled['B2'].value), '0')
        self.save(dict(task_id='a', version=1), dict(task_id='b', version=1), restore=True)
        restored = sheet(self.client.get('/export/excel/batch?batch_id=saved'))
        self.assertEqual(restored['A2'].value, 7)
