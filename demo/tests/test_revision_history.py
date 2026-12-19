"""Recoverable versions, review deltas and atomic rollback on disposable SQLite databases."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
import zlib

from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, result_revisions as revisions, revision_history, storage_cleanup
from backend.database import ParseTask, ResultRevision, ResultRevisionHistory as History


def edit(version, value, task_id='a', **options):
    return dict(task_id=task_id, version=version, changes=[dict(row=0, field='Amount', value=value)], **options)


def target(version, number, task_id='a'):
    return dict(task_id=task_id, version=version, target_version=number)


class RevisionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.root / 'files'),
                                                  'A23_REVISION_HISTORY_LIMIT': '10'}))
        self.engine = create_engine(f"sqlite:///{self.root / 'versions.db'}", connect_args={'check_same_thread': False})
        self.addCleanup(self.engine.dispose)
        self.factory = sessionmaker(bind=self.engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        # Upgrade from R13: old summaries contain no materialized intermediate versions.
        ParseTask.__table__.create(self.engine)
        ResultRevision.__table__.create(self.engine)
        self.data = dict(mode='rows', columns=['Amount', 'City'], rows=[{'Amount': 0}, {'City': 'B'}, {'City': 'C'}],
                         preview_rows=[{'Amount': 0}], source_document={'html': 'private-source' * 50000},
                         trace_items=[dict(row_index=0, field='Amount', value=0, display_value=0,
                                           quote='private-quote' * 5000, source_selector='A1')])
        with self.factory() as db:
            db.add(ParseTask(task_id='a', file_name='a.txt', status='parsed', result_json=json.dumps(self.data)))
            db.add(ParseTask(task_id='b', file_name='b.txt', status='parsed',
                             result_json='{"mode":"rows","rows":[{"Amount":0}]}'))
            db.add(ParseTask(task_id='old', status='completed', result_json='{"fields":{"City":"Rome"}}'))
            previous = dict(at='2026-01-01T00:00:00+00:00', action='save', changed=1, confirmed=1, samples=[])
            state = dict(confirmed=[0], pending=[], rules_key='old', history=[previous] * 3)
            db.add(ResultRevision(task_id='old', version=3, original_json='{"fields":{"City":"Paris"}}',
                                  metadata_json=json.dumps(state)))
            db.commit()
        database.initialize_schema(self.engine)
        self.client = self.enterContext(api_client(self.app))

    def versions(self, key='a'):
        response = self.client.get(f'/task/{key}/versions').raise_for_status()
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertNotIn('private', response.text)
        return response.json()

    def numbers(self, key='a'):
        return [item['version'] for item in self.versions(key)['versions']]

    def submit(self, *items, action='revisions', status=200):
        response = self.client.post('/results/' + action, json={'items': items})
        self.assertEqual(response.status_code, status, response.text[:450])
        if status == 200:
            return response.json()['items'][0]['revision']
        return response.json()['detail']

    def rollback(self, version, number, *, task='a', status=200):
        return self.submit(target(version, number, task), action='rollback', status=status)

    def test_versions_are_private_and_old_summaries_are_not_claimed_as_snapshots(self):
        with api_client(self.app, authenticated=False) as guest:
            self.assertEqual(guest.get('/task/a/versions').status_code, 401)
            self.assertEqual(guest.post('/results/rollback', json={}).status_code, 401)
        self.assertEqual(self.client.get('/task/missing/versions').status_code, 404)
        self.assertEqual(self.numbers(), [0])
        self.assertEqual(self.numbers('old'), [3, 0])
        self.rollback(3, 1, task='old', status=409)
        self.submit(dict(task_id='old', version=3, changes=[dict(row=0, field='City', value='Tokyo')]))
        self.assertEqual(self.numbers('old'), [4, 3, 0])
        with self.factory() as db:
            version, data, state = revision_history.read_snapshot(db, 'old', 3)
            self.assertEqual((version, data['fields']['City'], state['rules_key']), (3, 'Rome', 'old'))
            self.assertEqual(revision_history.read_snapshot(db, 'old', 0)[1]['fields']['City'], 'Paris')
        with self.factory() as db:
            db.get(ParseTask, 'b').status = 'processing'
            db.commit()
        self.assertEqual(self.client.get('/task/b/versions').status_code, 409)
        self.rollback(1, 0, task='b', status=409)

    def test_safe_rollback_preserves_review_types_and_evidence_without_duplicating_the_source(self):
        self.submit(edit(0, False, confirmed=[0], pending=[1], rules_key='set1'))
        self.submit(edit(1, 'new', confirmed=[1], pending=[0], rules_key='set2'))
        with self.factory() as db:
            raw = zlib.decompress(db.get(History, ('a', 1)).snapshot)
            self.assertLess(len(raw), 1200)
            self.assertNotIn(b'private-', raw)
            statements = []

            @event.listens_for(db.connection(), 'before_cursor_execute')
            def record(conn, cursor, statement, params, context, executemany):
                statements.append(statement.lower())

            listed = revision_history.versions(db, 'a')
            self.assertEqual((listed['version'], listed['limit']), (2, 10))
            for name in ('result_json', 'original_json', 'snapshot'):
                self.assertNotIn(name, ' '.join(statements))
        self.assertEqual(self.numbers(), [2, 1, 0])
        state = self.rollback(2, 1)
        self.assertEqual((state['version'], state['rules_key']), (3, 'set1'))
        self.assertEqual((state['confirmed'], state['pending']), ([0], [1]))
        self.assertEqual(state['history'][0]['target_version'], 1)
        self.assertEqual(self.versions()['versions'][0]['action'], 'rollback')
        with self.factory() as db:
            version, data, review = revision_history.read_snapshot(db, 'a')
            self.assertEqual((version, review['confirmed']), (3, [0]))
            self.assertIs(data['rows'][0]['Amount'], False)
            self.assertIs(data['preview_rows'][0]['Amount'], False)
            self.assertIs(data['trace_items'][0]['value'], False)
            self.assertIs(data['trace_items'][0]['display_value'], False)
            self.assertEqual(data['trace_items'][0]['quote'], self.data['trace_items'][0]['quote'])
            self.assertEqual(data['source_document'], self.data['source_document'])
            self.assertEqual(revision_history.read_snapshot(db, 'a', 2)[1]['rows'][0]['Amount'], 'new')
        self.submit(dict(task_id='a', version=3), action='restore')
        self.assertEqual(self.rollback(4, 3)['confirmed'], [0])
        self.assertEqual(self.rollback(5, 0)['confirmed'], [])
        with self.factory() as db:
            self.assertEqual(revision_history.read_snapshot(db, 'a')[1], self.data)
            self.assertEqual(revision_history.read_snapshot(db, 'a', 4)[1], self.data)

    def test_review_delta_is_exclusive_and_supports_explicit_reconfirmation_and_clear(self):
        self.submit(dict(task_id='a', version=0, confirmed=[0, 1], pending=[2], rules_key='first'))
        state = self.submit(edit(1, 'changed', review_delta=dict(confirmed=[0], pending=[1], cleared=[2])))
        self.assertEqual((state['confirmed'], state['pending'], state['rules_key']), ([0], [1], 'first'))
        state = self.submit(edit(2, 'next', review_delta={'confirmed': [1]}, rules_key='first'))
        self.assertEqual((state['confirmed'], state['pending']), ([1], [0]))
        for delta in ({'confirmed': [1, 1]}, {'cleared': [1], 'confirmed': [1]}, {'pending': [True]},
                      {'pending': [-1]}, {'cleared': [3]}, {'extra': []}, 'bad'):
            self.submit(edit(3, 22, review_delta=delta), status=400)
        self.submit(edit(3, 22, review_delta={'confirmed': [0]}, pending=[]), status=400)
        self.submit(edit(3, 22, review_delta={'pending': [0]}, rules_key='other'), status=409)
        state = self.submit(dict(task_id='a', version=3, review_delta={'cleared': [0, 1]}))
        self.assertEqual((state['confirmed'], state['pending']), ([], []))
        state = self.submit(edit(4, 0, confirmed=[0], pending=[], rules_key='second'))
        self.assertEqual(state['rules_key'], 'second')
        self.assertEqual(self.submit(edit(5, 10, rules_key='second'))['pending'], [0])

    def test_retention_limits_only_intermediate_versions_and_handles_eviction_during_rollback(self):
        for raw in ('0', '51', '01', '-2', '1.5', ' '):
            with patch.dict(os.environ, {'A23_REVISION_HISTORY_LIMIT': raw}):
                self.assertEqual(revision_history.history_limit(), 10)
        with patch.dict(os.environ, {'A23_REVISION_HISTORY_LIMIT': '50'}):
            self.assertEqual(revision_history.history_limit(), 50)
        with patch.dict(os.environ, {'A23_REVISION_HISTORY_LIMIT': '2'}):
            for version in range(4):
                self.submit(edit(version, version + 1, task_id='b'))
            self.assertEqual(self.numbers('b'), [4, 3, 2, 0])
            self.rollback(4, 1, task='b', status=409)
            self.rollback(4, 2, task='b')
            self.assertEqual(self.numbers('b'), [5, 4, 3, 0])
            with self.factory() as db:
                self.assertEqual(set(db.scalars(select(History.version))), {3, 4})
                self.assertEqual(revision_history.read_snapshot(db, 'b')[1]['rows'][0]['Amount'], 2)
                self.assertEqual(revision_history.read_snapshot(db, 'b', 0)[1]['rows'][0]['Amount'], 0)
            for bad in (5, 6, 1.5, -1, True, '4'):
                self.rollback(5, bad, task='b', status=400)

    def test_legacy_replacements_keep_field_order_and_cannot_overwrite_rollback(self):
        payload = {'task_id': 'b', 'mode': 'fields', 'fields': {'First': 0, 'Second': False}}
        self.client.post('/save', json=payload).raise_for_status()
        self.client.post('/save', json={**payload, 'fields': {'Second': False, 'First': 0}}).raise_for_status()
        self.rollback(2, 1, task='b')
        with self.factory() as db:
            current = revision_history.read_snapshot(db, 'b')[1]
            self.assertEqual(list(current['fields']), ['First', 'Second'])
            self.assertEqual(list(revision_history.read_snapshot(db, 'b', 2)[1]['fields']), ['Second', 'First'])
            self.assertNotIn('rows', current)
        self.assertEqual(self.client.post('/save', json=payload).status_code, 409)

    def test_corrupt_snapshot_rolls_back_all_writes_and_pruning(self):
        with patch.dict(os.environ, {'A23_REVISION_HISTORY_LIMIT': '1'}):
            for version in range(2):
                self.submit(edit(version, version + 1), edit(version, version + 1, 'b'))
            with self.factory() as db:
                db.get(History, ('b', 1)).snapshot = b'private-damaged'
                db.commit()
            error = self.submit(target(2, 1), target(2, 1, 'b'), action='rollback', status=409)
            self.assertEqual(error, 'The saved version is damaged and cannot be used.')
            self.assertEqual(self.numbers(), [2, 1, 0])
            with self.factory() as db:
                self.assertEqual(revision_history.read_snapshot(db, 'a')[1]['rows'][0]['Amount'], 2)
                self.assertEqual(revision_history.read_snapshot(db, 'a', 1)[1]['rows'][0]['Amount'], 1)

    def test_saved_delta_is_not_applied_to_a_replaced_original(self):
        self.submit(edit(0, 'v1', 'b'))
        self.submit(edit(1, 'v2', 'b'))
        with self.factory() as db:
            db.get(ResultRevision, 'b').original_json = '{"mode":"rows","rows":[{"Amount":0,"City":"wrong"}]}'
            db.commit()
        self.assertEqual(self.rollback(2, 1, task='b', status=409),
                         'The saved version is damaged and cannot be used.')
        with self.factory() as db:
            version, data, _ = revision_history.read_snapshot(db, 'b')
            self.assertEqual((version, data['rows']), (2, [{'Amount': 'v2'}]))

    def test_simultaneous_rollback_and_save_only_commit_one_new_version(self):
        self.submit(edit(0, 'v1'), edit(0, 'v1', 'b'))
        self.submit(edit(1, 'v2'))
        barrier = Barrier(2)

        def attempt(rollback):
            with self.factory() as db:
                item = target(2, 1) if rollback else edit(2, 'v3')
                barrier.wait(timeout=10)
                try:
                    revisions.apply(db, {'items': [item]}, rollback=rollback)
                    return 200
                except HTTPException as error:
                    return error.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(attempt, [True, False])), [200, 409])
        self.assertEqual(self.numbers(), [3, 2, 1, 0])
        self.assertEqual(self.numbers('b'), [1, 0])
