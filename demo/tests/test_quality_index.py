"""Offline cache hits, SQLite snapshot isolation and bounded index storage."""
from array import array
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, delete, update
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, quality_index, quality_rules, result_pages, result_quality, storage_cleanup
from backend.database import ParseTask


class QualityIndexTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, A23_QUALITY_CACHE_MIB='16', HISTORY_FILE_DIR=str(self.root / 'files')))
        quality_index.clear()
        self.addCleanup(quality_index.clear)
        self.engine = self.database('one.db')
        self.factory = sessionmaker(bind=self.engine)

    def database(self, name):
        engine = create_engine(f'sqlite:///{self.root / name}', connect_args={'check_same_thread': False})
        self.addCleanup(engine.dispose)
        database.initialize_schema(engine)
        return engine

    def put(self, data, task='sample', factory=None):
        with (factory or self.factory)() as db:
            db.add(ParseTask(task_id=task, file_name='private.xlsx', status='parsed', result_json=json.dumps(data)))
            db.commit()

    def check(self, task='sample', *, factory=None, **params):
        with (factory or self.factory)() as db:
            return result_quality.check(db, task, {'version': 0, **params})

    def rejected(self, status, **params):
        with self.assertRaises(HTTPException) as error:
            self.check(**params)
        self.assertEqual(error.exception.status_code, status)

    def test_sequential_pages_after_parallel_reads_use_the_same_idle_connection(self):
        # Exercise the application's file database pool policy with two idle slots.
        engine = create_engine(f'sqlite:///{self.root / "pool.db"}', **database._engine_kwargs)
        self.addCleanup(engine.dispose)
        database.initialize_schema(engine)
        factory = sessionmaker(bind=engine)
        self.put(dict(rows=[{'Amount': 'bad'}, {'Amount': 'bad'}]), factory=factory)
        with engine.connect(), engine.connect():
            pass
        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            self.assertEqual(self.check(factory=factory, limit=1)['rows'][0]['row'], 0)
            self.assertEqual(self.check(factory=factory, code='amount', offset=1)['rows'][0]['row'], 1)
            self.assertEqual(scan.call_count, 1)

    def test_hit_reads_just_the_requested_records_for_each_filter(self):
        self.put(dict(rows=[{'Name': f'person {i}', 'Amount': 'bad'} for i in range(1500)]
                           + [{'Name': 'person 400', 'Amount': 'bad'}, {'Name': 'manual', 'Amount': 3}]))
        options = dict(review_delta={'confirmed': [0, 1000, 1501]})
        first = self.check(offset=900, limit=1, code='amount', pending_only=True, **options)
        self.assertEqual(first['rows'][0]['row'], 901)
        first['rows'][0]['issues'].clear()
        with patch.object(result_pages, 'iter_rows', side_effect=AssertionError('row scan')), \
             patch.object(result_pages, 'read_page', side_effect=AssertionError('column scan')), \
             patch.object(quality_index, '_issue', wraps=quality_index._issue) as decode:
            result = self.check(limit=1, offset=1300, **options)
            self.assertEqual(decode.call_count, 1)
            self.assertEqual(result['rows'][0]['row'], 1300)
            self.assertEqual((result['total'], result['pending'], result['confirmed']), (1502, 1499, 3))
            again = self.check(offset=900, limit=1, code='amount', pending_only=True, **options)
            self.assertEqual(again['rows'][0]['issues'], [dict(code='amount', column='Amount')])
            copy = self.check(code='duplicate', **options)
            self.assertEqual(copy['rows'][0]['issues'][-1], dict(code='duplicate', column='', matchRow=400))
            self.assertEqual(self.check(code='manual', **options)['rows'][0]['row'], 1501)
            self.assertEqual(self.check(code='manual', pending_only=True, **options)['total'], 0)
            self.assertEqual(self.check(offset=2**63 - 1, **options)['rows'], [])
            self.rejected(400, code='invalid', **options)

    def test_wide_rows_keep_truncated_issue_matches_and_business_labels(self):
        self.put(dict(columns=[f'Col {i}*' for i in range(45)] + ['Price'], rows=[{'Price': 'bad'}] * 3))
        options = dict(rules=[dict(type='range', column='Price', min=12345678)], rules_key='r')
        filters = ('', 'duplicate', 'missing', 'amount', 'business', 'empty')
        with patch.dict(os.environ, A23_QUALITY_CACHE_MIB='0'):
            baseline = [self.check(code=code, **options) for code in filters]
        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            actual = [self.check(code=code, **options) for code in filters]
            scan.assert_called_once()
        self.assertEqual(actual, baseline)
        self.assertTrue(actual[1]['rows'][0]['truncated'])
        self.assertIn('12345678', actual[4]['rows'][0]['issues'][-1]['en'])

    def test_financial_overrides_share_only_equivalent_review_indexes(self):
        self.put(dict(rows=[dict(CCY='CNY', Base='1.005', Rate='10%', Tax='0.1005',
                                 ID='A', Paid=0, Total=100, Planned=100, Due='2028-02-29')]))
        tax = dict(type='tax', base='Base', rate='Rate', column='Tax', precision={'rmb': 4})
        schedule = dict(type='installments', column='Total', contract='ID', payment='Paid',
                        as_of='2028-03-01', grace_days=2)

        def issues(a, b):
            page = self.check(code='business', rules_key='fixed', rules=[a, b])
            return [x['column'] for row in page['rows'] for x in row['issues'] if x['code'] == 'business']

        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            self.assertEqual(issues(tax, schedule), [])
            self.assertEqual(issues(dict(tax, precision={'CNY': 4}, rounding='HALF_UP'), schedule), [])
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(issues(dict(tax, precision={}), schedule), ['Tax'])
            self.assertEqual(issues(tax, dict(schedule, grace_days=1)), ['Total'])
            self.assertEqual(scan.call_count, 6)

    def test_holiday_order_shares_a_cached_check_but_allocation_and_calendar_changes_rebuild(self):
        self.put(dict(rows=[dict(CCY='CNY', ID='A', Total=100, Paid=0, Planned=60, Due='2026-07-03'),
                            dict(CCY='CNY', ID='A', Paid=80, Planned=40, Due='2026-07-07')]))
        plan = dict(type='installments', contract='ID', payment='Paid', column='Total',
                    due='Due', planned='Planned', as_of='2026-07-07', grace_days=2, grace_mode='business')
        holidays = ['2026-07-06', '2026-07-05']

        def warnings(**changes):
            data = self.check(rules=[{**plan, **changes}], rules_key='fixed', code='business')
            return [row['row'] for row in data['rows']]

        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            self.assertEqual(warnings(holidays=holidays), [1])
            self.assertEqual(warnings(holidays=holidays[::-1], allocation='direct'), [1])
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(warnings(), [0, 1])
            self.assertEqual(warnings(allocation='fifo'), [])
            self.assertEqual(warnings(allocation='fifo', grace_mode='calendar', grace_days=0), [1])
            self.assertEqual(scan.call_count, 8)

    def test_makeup_days_and_ledger_bindings_invalidate_the_index_but_calendar_order_does_not(self):
        self.put(dict(rows=[dict(CCY='CNY', ID='A', Total=100, Paid=100, Planned=100, Due='2026-07-03',
                                 Posted='2026-07-02', Refund=0),
                            dict(CCY='CNY', ID='A', Posted='2026-07-08', Refund=30)]))
        plan = dict(type='installments', contract='ID', payment='Paid', column='Total',
                    due='Due', planned='Planned', as_of='2026-07-07', grace_days=2, grace_mode='business',
                    allocation='fifo', holidays=['2026-07-06'], refund='Refund')
        opened = ['2026-07-04', '2026-07-11']

        def findings(**changes):
            result = self.check(rules=[dict(plan, **changes)], code='business', rules_key='fixed')
            return [(row['row'], issue['zh']) for row in result['rows'] for issue in row['issues']
                    if issue['code'] == 'business']

        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            self.assertEqual(findings(), [])
            self.assertEqual(findings(workdays=[]), [])
            self.assertEqual(scan.call_count, 2)
            marked, = findings(workdays=opened)
            self.assertEqual(marked[0], 0)
            self.assertIn('宽限', marked[1])
            self.assertEqual(findings(workdays=opened[::-1]), [marked])
            self.assertEqual(scan.call_count, 4)
            self.assertEqual(findings(workdays=opened, payment_date='Posted'), [])
            self.assertEqual(findings(workdays=opened, payment_date='Posted', as_of='2026-07-08'), [marked])
            self.assertEqual(scan.call_count, 8)
            self.rejected(400, rules=[dict(plan, workdays=plan['holidays'])], rules_key='fixed')
            self.assertEqual(scan.call_count, 8)

    def test_rule_definitions_drafts_and_decisions_never_share_different_candidates(self):
        self.put(dict(rows=[{'A': 3}, {'A': 6}]))

        def check(bound, **params):
            return self.check(rules_key='same', rules=[dict(type='range', column='A', min=bound)], **params)

        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            self.assertEqual(check(4)['pending'], 1)
            self.assertEqual(check(1)['pending'], 0)
            before = check(4, review_delta={'confirmed': [0]})
            self.assertEqual(before['confirmed'], 1)
            change = dict(row=1, field='A', value='secret-edited-value')
            self.assertEqual(check(4, changes=[change])['pending'], 2)
            self.assertEqual(check(4, changes=[dict(change, value=7)])['pending'], 2)
            self.assertEqual(check(4, changes=[dict(change, value=7)], code='business')['total'], 1)
            self.assertEqual(check(4, changes=[change], code='business')['total'], 2)
            self.assertEqual(check(1)['pending'], 0)
            self.assertEqual(check(4, review_delta={'confirmed': [0]}), before)
            self.assertEqual(scan.call_count, 5)
        self.rejected(400, review_delta={'confirmed': [2]})
        self.rejected(400, changes=[dict(change, field='Other')])
        args = dict(rules=[dict(type='regex', pattern='[0-9]+', column='A')])
        self.check(**args)
        with patch.object(quality_rules, '_MAX_PATTERN_WORK', 0):
            self.rejected(413, **args)

    def test_vertical_rules_keep_no_plaintext_rules_values_or_source_in_cache(self):
        task = 'private-document-id'
        self.put(dict(fields={'PrivateField': {'value': 'private-value', 'quote': 'verbatim'},
                              'Other': 'secret-edited-value'}, source_document={'html': 'source text'}), task)
        options = dict(rules_key='private-tag', changes=[dict(row=1, field='Other', value='draft-value')],
                       rules=[dict(type='regex', column='PrivateField', pattern='privateregex'),
                              dict(type='range', column='Other', min=123456789)])
        expected = self.check(task, **options)
        with patch.object(result_pages, 'read_page', side_effect=AssertionError('full field scan')):
            again = self.check(task, **options)
            self.assertEqual(again, expected)
            again['rows'][0]['issues'][0]['zh'] = 'mutated'
            self.assertEqual(self.check(task, **options), expected)
        self.assertTrue(quality_index._entries)
        for text in (task, 'PrivateField', 'private-value', 'verbatim', 'secret-edited-value', 'source text',
                     'private-tag', 'draft-value', 'privateregex', '123456789', 'private.xlsx'):
            self.assertNotIn(text, repr(quality_index._entries))

    def test_same_id_separate_stores_reconnect_and_deleted_or_reused_task(self):
        second = sessionmaker(bind=self.database('two.db'))
        self.put(dict(rows=[{'Amount': 'bad'}]))
        self.put(dict(rows=[{'Amount': 1}]), factory=second)
        self.put(dict(rows=[{'Amount': 1}]), task='other')
        self.assertEqual(self.check()['pending'], 1)
        self.assertEqual(self.check(factory=second)['pending'], 0)
        self.assertEqual(self.check('other')['pending'], 0)
        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            self.assertEqual(self.check()['pending'], 1)
            scan.assert_not_called()
            with self.engine.connect() as connection:
                connection.invalidate()
            self.check()
            self.engine.dispose()
            self.check()
            self.assertEqual(scan.call_count, 2)
        with self.engine.begin() as connection:
            connection.execute(delete(ParseTask).where(ParseTask.task_id == 'sample'))
        self.rejected(404)
        self.put(dict(rows=[{'Amount': 10}]))
        self.assertEqual(self.check()['pending'], 0)
        with self.engine.begin() as connection:
            connection.execute(update(ParseTask).values(status='processing'))
        self.rejected(409)

    def test_uncommitted_results_never_survive_a_rollback_or_bypass_a_rewrite(self):
        self.put(dict(rows=[{'Amount': 1}]))
        self.assertEqual(self.check()['pending'], 0)
        stmt = update(ParseTask).values(result_json=json.dumps(dict(rows=[{'Amount': 'bad'}])))
        with self.factory() as writer:
            writer.execute(stmt)
            self.assertEqual(result_quality.check(writer, 'sample', {'version': 0})['pending'], 1)
            writer.rollback()
        self.assertEqual(self.check()['pending'], 0)
        with self.engine.begin() as connection:
            connection.execute(stmt)
        self.assertEqual(self.check()['pending'], 1)

    def test_parallel_connections_reuse_their_own_committed_snapshot(self):
        self.put(dict(rows=[{'Amount': 'bad'}]))
        ready = Barrier(2, timeout=10)

        def pages(approved):
            with self.engine.connect() as connection:
                factory = sessionmaker(bind=connection)
                delta = dict(confirmed=[0] if approved else [])
                ready.wait()
                initial = self.check(factory=factory, review_delta=delta)
                ready.wait()
                filtered = self.check(factory=factory, review_delta=delta, pending_only=True)
                return initial['confirmed'], filtered['total']

        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan, \
             ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(pages, [False, True])), [(0, 1), (1, 0)])
            self.assertEqual(scan.call_count, 2)

    def test_wal_concurrent_same_version_replacement_invalidates_snapshot(self):
        self.put(dict(rows=[{'Amount': 1}]))
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar(), 'wal')
        original = result_pages.iter_rows

        def write_during_scan(*args):
            external = sqlite3.connect(self.engine.url.database)
            try:
                with external:
                    external.execute('UPDATE parse_tasks SET result_json=?', (json.dumps(dict(rows=[{'Amount': 'bad'}])),))
            finally:
                external.close()
            return original(*args)

        with patch.object(result_pages, 'iter_rows', side_effect=write_during_scan):
            self.assertEqual(self.check()['pending'], 0)
        self.assertEqual(self.check()['pending'], 1)
        with patch.object(result_pages, 'iter_rows', side_effect=AssertionError('unnecessary rescan')):
            self.assertEqual(self.check()['pending'], 1)

    def test_legacy_save_revisions_rollback_and_restore(self):
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        client = self.enterContext(api_client(self.app))
        data = dict(mode='rows', columns=['Amount'], rows=[{'Amount': 1}])
        self.put(data)
        self.assertEqual(self.check()['pending'], 0)
        client.post('/save', json=dict(data, task_id='sample', rows=[{'Amount': 'bad'}])).raise_for_status()
        self.rejected(409)
        self.assertEqual(self.check(version=1)['pending'], 1)
        edit = dict(task_id='sample', version=1, changes=[dict(row=0, field='Amount', value=2)],
                    rules_key='old', confirmed=[0])
        client.post('/results/revisions', json={'items': [edit]}).raise_for_status()
        self.rejected(409, version=1)
        self.assertEqual(self.check(version=2, rules_key='old')['confirmed'], 1)
        changed = self.check(version=2, rules_key='new')
        self.assertTrue(changed['rules_changed'])
        self.assertEqual(changed['pending'], 1)
        self.assertEqual(self.check(version=2, rules_key='old')['confirmed'], 1)
        previous = dict(task_id='sample', version=2, target_version=1)
        client.post('/results/rollback', json={'items': [previous]}).raise_for_status()
        self.rejected(409, version=2)
        self.assertEqual(self.check(version=3, code='amount')['total'], 1)
        client.post('/results/restore', json={'items': [dict(task_id='sample', version=3)]}).raise_for_status()
        self.rejected(409, version=3)
        self.assertEqual(self.check(version=4)['total'], 0)

    def test_only_superseded_keys_on_the_same_sqlite_connection_are_released(self):
        self.put(dict(rows=[{'Amount': 'bad'}]))
        with self.engine.connect() as physical, self.factory(bind=physical) as session, self.factory() as peer:
            connection, _ = quality_index.read_snapshot(session)
            other, _ = quality_index.read_snapshot(peer)
            stamp = quality_index.snapshot_stamp(connection)
            token, version, changes = stamp
            peer_key = ('quality', quality_index.snapshot_stamp(other), b'peer')
            keys = [('quality', stamp, b'one'), ('duplicates', stamp, b'two'),
                    ('legacy-duplicates', stamp, b'three', b'scope')]
            # A duplicate decision may prime the exact post-write key.
            future = ('duplicates', (token, version, changes + 1), b'two')
            for key in [*keys, peer_key, future]:
                self.assertTrue(quality_index.cache_put(key, b'data'))
            self.assertEqual(quality_index.snapshot_stamp(connection), stamp)
            self.assertEqual(len(quality_index._entries), 5)
            peer.rollback()
            connection.exec_driver_sql("UPDATE parse_tasks SET file_name='changed.xlsx'")
            session.commit()
            connection, _ = quality_index.read_snapshot(session)
            self.assertEqual(quality_index.snapshot_stamp(connection), future[1])
            self.assertEqual(set(quality_index._entries), {peer_key, future})
            self.assertEqual(token.keys, {future})
            self.assertEqual(quality_index._used, sum(cost for _, cost in quality_index._entries.values()))
            quality_index.clear()
            self.assertEqual(quality_index._used, 0)
            self.assertFalse(token.keys)

    def test_repeated_commits_do_not_fill_the_quality_cache_with_unreachable_versions(self):
        self.put(dict(rows=[{'Amount': 'bad'}]))
        for i in range(12):
            with self.factory() as db:
                db.execute(update(ParseTask).values(result_json=json.dumps({'rows': [{'Amount': f'bad{i}'}]})))
                db.commit()
            self.assertEqual(self.check(code='amount')['total'], 1)
            self.assertEqual(len(quality_index._entries), 1)

    def test_capacity_limits_apply_across_index_types_and_lru_eviction(self):
        for raw, size in [('0', 0), ('1', 1), ('128', 128), ('129', 16), ('-1', 16), (' 5', 16), ('01', 16)]:
            with patch.dict(os.environ, A23_QUALITY_CACHE_MIB=raw):
                self.assertEqual(quality_index.capacity_bytes(), size * 1024 * 1024)
        with patch.dict(os.environ, A23_QUALITY_CACHE_MIB='1'):
            self.assertTrue(quality_index.cache_put('rows', bytes(400000)))
            shared = (3, array('I', [0]) * 100000)
            token = quality_index._ConnectionKeys()
            batch = ('duplicates', token.stamp(1, 0), b'batch')
            self.assertTrue(quality_index.cache_put(batch, shared))
            self.assertEqual(token.keys, {batch})
            self.assertIsNotNone(quality_index.cache_get('rows'))
            self.assertTrue(quality_index.cache_put('fresh', bytes(400000)))
            self.assertIsNone(quality_index.cache_get(batch))
            self.assertFalse(token.keys)
            self.assertFalse(quality_index.cache_put('huge', bytes(1024 * 1024)))
            self.assertIsNotNone(quality_index.cache_get('rows'))
            self.assertLessEqual(quality_index._used, 1024 * 1024)
            with patch.dict(os.environ, A23_QUALITY_CACHE_MIB='0'):
                self.assertIsNone(quality_index.cache_get('rows'))
                self.assertEqual(quality_index._used, 0)

    def test_disabled_oversized_and_sensitive_headers_use_normal_scan(self):
        labels = [f'{"x" * 100} {i}*' for i in range(22)]
        self.put(dict(columns=labels, rows=[{'Name': str(i)} for i in range(600)]))
        self.put(dict(columns=['sk-1234567890*'], rows=[{'Name': 'Private'}]), task='sensitive')
        with patch.dict(os.environ, A23_QUALITY_CACHE_MIB='0'):
            expected = self.check(limit=1)
            self.assertFalse(quality_index._entries)
        with patch.dict(os.environ, A23_QUALITY_CACHE_MIB='1'), \
             patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as scan:
            self.assertEqual(self.check(limit=1), expected)
            self.assertEqual(self.check(limit=1), expected)
            self.check('sensitive')
            self.check('sensitive')
            self.assertEqual(scan.call_count, 4)
            self.assertFalse(quality_index._entries)
