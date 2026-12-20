"""Run with python -B -W default -m unittest -v tests.test_revision_performance."""
import gc
import json
from pathlib import Path
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch
import zlib

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from backend import database, result_revisions as revisions, revision_history as history
from backend import revision_merge as merge, revision_windows as windows
from backend.database import ParseTask, ResultRevision, ResultRevisionHistory


def cell(row, value, name='Amount'):
    return dict(row=row, value=value, field=name)


def edit(task_id, version, *changes, **delta):
    return dict(task_id=task_id, version=version, changes=list(changes), review_delta=delta)


class RevisionPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        load_test_app()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = root / 'performance.db'
        self.engine = create_engine(f'sqlite:///{self.path}')
        self.addCleanup(self.engine.dispose)
        self.factory = sessionmaker(bind=self.engine)
        database.initialize_schema(self.engine)
        with self.engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA journal_mode=WAL')
            conn.exec_driver_sql('PRAGMA wal_autocheckpoint=0')

    def put(self, key, data):
        with self.factory() as db:
            db.add(ParseTask(task_id=key, status='parsed', file_name='report.xlsx',
                             result_json=json.dumps(data, ensure_ascii=False)))
            db.commit()

    def apply(self, *items, **kwargs):
        with self.factory() as db:
            return revisions.apply(db, dict(items=list(items)), **kwargs)

    def plan(self, *items):
        with self.factory() as db:
            return merge.plan(db, dict(items=list(items)))

    def read(self, key, version=None):
        with self.factory() as db:
            return history.read_snapshot(db, key, version)

    def measure(self, operation):
        bound = 0

        def binds(conn, cursor, statement, params, context, many):
            nonlocal bound
            if not statement.lstrip().upper().startswith(('UPDATE', 'INSERT', 'DELETE')):
                return
            # The benchmark fixture and edits are ASCII only. Counting characters
            # avoids allocating a second encoded document during the measurement.
            bound += sum(len(p) for p in params if isinstance(p, (str, bytes, memoryview)))

        with self.engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA wal_checkpoint(TRUNCATE)')
        event.listen(self.engine, 'before_cursor_execute', binds)
        gc.collect()
        own = not tracemalloc.is_tracing()
        if own:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            start = tracemalloc.get_traced_memory()[0]
            result = operation()
            peak = tracemalloc.get_traced_memory()[1] - start
        finally:
            if own:
                tracemalloc.stop()
            event.remove(self.engine, 'before_cursor_execute', binds)
        return result, (peak, bound, Path(str(self.path) + '-wal').stat().st_size)

    def test_projection_reduces_allocations_and_write_bindings_against_full_reader(self):
        rows = [dict(Amount=i, City='Town', Paid=False) for i in range(6000)]
        data = dict(mode='rows', columns=['Amount', 'City', 'Paid'], rows=rows, preview_rows=rows[:10],
                    source_document={'html': 'evidence' * 262144},
                    trace_items=[dict(row_index=i, field='Amount', value=i, display_value=i, quote='source' * 10)
                                 for i in range(len(rows))])
        print('\nRevision fixture bytes:', len(json.dumps(data)))
        previous = {}
        for key, threshold in [('generic', 2**63), ('windows', windows._MIN_BYTES)]:
            self.put(key, data)
            with patch.object(windows, '_MIN_BYTES', threshold):
                actions = {
                    'first': lambda: self.apply(edit(key, 0, cell(5999, 'first'), confirmed=[5999])),
                    'next': lambda: self.apply(edit(key, 1, cell(5999, 'other'), pending=[5999])),
                    'review': lambda: self.apply(edit(key, 2, confirmed=[41])),
                    'merge': lambda: self.plan(edit(key, 1, cell(5999, 'local'), confirmed=[5999])),
                    'later': lambda: self.apply(edit(key, 3, cell(5999, 'third'), pending=[5999])),
                }
                for name, operation in actions.items():
                    result, stats = self.measure(operation)
                    print(f'{key:7} {name:6} peak={stats[0]} bound={stats[1]} wal={stats[2]} bytes')
                    if name == 'merge':
                        self.assertEqual(result['items'][0]['conflicts'], [
                            dict(row=5999, field='Amount', local='local', server='other')])
                    if key == 'generic':
                        previous[name] = stats
                    else:
                        # Compare on the same interpreter and database. WAL allocation
                        # depends on SQLite's page layout, so report it without a gate.
                        self.assertLess(stats[0], previous[name][0] * 0.5, name)
                        if name in ('first', 'next', 'later'):
                            self.assertLess(stats[1], previous[name][1] * 0.1, name)
        for version in (0, 1, 2, 3, 4):
            self.assertEqual(self.read('generic', version), self.read('windows', version))
        with self.factory() as db:
            record = zlib.decompress(db.get(ResultRevisionHistory, ('windows', 2)).snapshot)
            self.assertLess(len(record), 1200)
            self.assertNotIn(b'evidence', record)
            self.assertNotIn(b'sourcesource', record)

    def test_json_paths_types_quotes_sparse_rows_restore_and_atomic_rejection(self):
        name = '列."x"[5].$'
        integer = 123456789012345678901234
        data = dict(mode='rows', columns=[name, 'Paid', 'Amount'],
                    rows=[{name: {'value': False, 'quote': 'keep'}, 'Paid': False, 'Amount': integer}, None],
                    preview_rows=[{}], source_document={'html': '证据' * 50000},
                    trace_items=[dict(row_index=0, field=name, value=False, display_value=False, quote='foo'),
                                 dict(row_index=1, field=name, value=None, quote='bar')])
        self.put('a', data)
        self.put('b', data)
        with patch.object(revisions, '_load', side_effect=AssertionError('read entire task')):
            self.apply(edit('a', 0, cell(0, 0, name), cell(1, integer, name), confirmed=[1]))
            self.apply(edit('a', 1, cell(0, True, 'Paid'), cell(1, 'text', name)))
            with self.assertRaises(HTTPException) as error:
                self.apply(edit('a', 2, cell(0, 'rolled back', name)), edit('b', 0, cell(2, 0)))
            self.assertEqual(error.exception.status_code, 400)
        version, current, state = self.read('a')
        self.assertEqual(version, 2)
        self.assertEqual(state['pending'], [0, 1])
        self.assertEqual(current['rows'][0]['Amount'], integer)
        self.assertIs(current['rows'][0]['Paid'], True)
        first = self.read('a', 1)[1]
        self.assertIs(type(first['rows'][0][name]['value']), int)
        self.assertEqual(first['rows'][0][name]['quote'], 'keep')
        self.assertEqual(first['rows'][1][name], integer)
        self.assertEqual(first['preview_rows'], first['rows'][:1])
        self.assertEqual(first['trace_items'][1], dict(row_index=1, field=name, value=integer, quote='bar'))
        self.assertEqual(first['source_document'], data['source_document'])
        self.assertEqual(self.read('a', 0)[1], data)
        self.apply(dict(task_id='a', version=2, target_version=1), rollback=True)
        self.assertEqual(self.read('a')[1], first)
        self.apply(dict(task_id='a', version=3), restore=True)
        self.assertEqual(self.read('a')[1], data)
        self.assertEqual(self.read('b')[0], 0)

    def test_three_way_checks_all_columns_and_refuses_damaged_archives(self):
        self.put('a', dict(mode='rows', rows=[{'Amount': 1, 'Paid': False}, {'Amount': 2}],
                           source_document={'html': 'private' * 40000}))
        self.apply(edit('a', 0, cell(1, 3), confirmed=[0]))
        self.apply(edit('a', 1, cell(0, True, 'Paid'), confirmed=[0]))
        with patch.object(history, 'read_snapshot', side_effect=AssertionError('read entire task')):
            for version in (0, 1):
                plan = self.plan(edit('a', version, cell(0, 4), confirmed=[0]))['items'][0]
                self.assertEqual(plan['changes'], [cell(0, 4)])
                self.assertEqual(plan['skipped_reviews'], 1)
                self.assertEqual(plan['review_delta']['confirmed'], [])
                self.assertNotIn('private', str(plan))
            plain = dict(task_id='a', version=1, changes=[cell(0, 7)])
            self.assertEqual(self.plan(plain)['items'][0]['changes'], plain['changes'])
        with self.factory() as db:
            db.get(ResultRevision, 'a').original_json += ' '
            db.commit()
        with self.assertRaises(HTTPException) as error:
            self.plan(edit('a', 1, cell(0, 5)))
        self.assertEqual(error.exception.status_code, 409)

    def test_driver_without_json1_and_legacy_replacement_use_safe_fallback(self):
        data = dict(mode='rows', rows=[dict(Amount=1)], source_document={'html': 'doc' * 100000})
        self.put('old', data)

        def unavailable(conn, cursor, statement, params, context, many):
            if 'json_each(' in statement:
                raise OperationalError(statement, params, Exception('no such table: json_each'))

        event.listen(self.engine, 'before_cursor_execute', unavailable)
        try:
            self.apply(edit('old', 0, cell(0, 2)))
            self.assertEqual(self.plan(edit('old', 0, cell(0, 3)))['items'][0]['conflicts'][0]['server'], 2)
        finally:
            event.remove(self.engine, 'before_cursor_execute', unavailable)
        # A pre-existing replacement changed the length. A zip without an end
        # check would lose the tail from the retained snapshot.
        replacement = dict(data, rows=[dict(Amount=2), dict(Amount=42)])
        with self.factory() as db:
            db.get(ParseTask, 'old').result_json = json.dumps(replacement)
            db.commit()
        self.apply(edit('old', 1, cell(1, 'new')))
        self.assertEqual(self.read('old', 1)[1], replacement)
        self.assertEqual(self.read('old', 0)[1], data)
        with self.assertRaises(HTTPException) as error:
            self.plan(edit('old', 0, cell(0, 3)))
        self.assertEqual(error.exception.status_code, 409)

    def test_review_only_baseline_and_merge_compare_raw_values_before_redaction(self):
        previous = '__A23_LLM_CONFIG__:old'
        updated = '__A23_LLM_CONFIG__:new'
        self.put('guard', dict(mode='rows', rows=[dict(Amount=previous)], source_document={'html': 'x' * 300000}))
        self.apply(edit('guard', 0, confirmed=[0]))
        self.apply(edit('guard', 1, cell(0, updated), pending=[0]))
        with self.factory() as db:
            blob = db.get(ResultRevisionHistory, ('guard', 1)).snapshot
            self.assertIsNone(json.loads(zlib.decompress(blob))['patch'])
        compared = self.plan(edit('guard', 1, cell(0, 'mine')))['items'][0]
        self.assertEqual(compared['conflicts'][0]['server'], '[Configuration redacted]')
        self.assertEqual(self.read('guard', 1)[1]['rows'][0]['Amount'], previous)
        self.assertEqual(self.read('guard')[1]['rows'][0]['Amount'], updated)

    def test_roll_back_partial_writes_when_later_window_fails_or_archive_is_corrupt(self):
        data = dict(mode='rows', rows=[dict(Amount=0)], source_document={'html': 'doc' * 100000})
        for key in ('a', 'b'):
            self.put(key, data)
        self.apply(edit('a', 0, cell(0, 1)), edit('b', 0, cell(0, 1)))
        self.apply(edit('a', 1, cell(0, 2)), edit('b', 1, cell(0, 2)))
        with self.assertRaises(HTTPException) as conflict:
            self.apply(edit('a', 2, cell(0, 3)), edit('b', 1, cell(0, 3)))
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertEqual(self.read('a')[0], 2)
        with self.factory() as db:
            self.assertIsNone(db.get(ResultRevisionHistory, ('a', 2)))
            db.get(ResultRevisionHistory, ('b', 1)).snapshot = b'broken'
            db.commit()
        with self.assertRaises(HTTPException) as damaged:
            self.plan(edit('b', 1, cell(0, 4)))
        self.assertEqual(damaged.exception.status_code, 409)
        with self.assertRaises(HTTPException) as failed:
            self.apply(*(dict(task_id=key, version=2, target_version=1) for key in ('a', 'b')), rollback=True)
        self.assertEqual(failed.exception.status_code, 409)
        self.assertEqual(self.read('a')[1]['rows'][0]['Amount'], 2)
