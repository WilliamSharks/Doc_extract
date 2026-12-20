"""Read-only, authenticated duplicate summaries on a disposable local database."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_duplicates, batch_history, database, result_pages, result_revisions, storage_cleanup
from backend.database import ParseTask, ResultRevision


_URL = '/results/duplicates'


def _items(*names):
    return [dict(task_id=name, version=0) for name in names]


class BatchDuplicateTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, A23_QUALITY_CACHE_MIB='8', HISTORY_FILE_DIR=str(root / 'files')))
        self.engine = create_engine(f'sqlite:///{root / "batch.db"}', connect_args={'check_same_thread': False})
        self.addCleanup(self.engine.dispose)
        database.initialize_schema(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        self.client = self.enterContext(api_client(self.app))

    def put(self, name, data, status='parsed'):
        if isinstance(data, list):
            data = dict(mode='rows', rows=data)
        with self.factory() as db:
            db.add(ParseTask(task_id=name, file_name='private.xlsx', status=status,
                             result_json=data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)))
            db.commit()

    def check(self, *names, status=200, **params):
        response = self.client.post(_URL, json={'items': _items(*names), **params})
        self.assertEqual(response.status_code, status, response.text[:300])
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertNotIn('private', response.text)
        return response.json()

    def index(self, *names, fields=None, use_cache=True):
        tasks, fields = batch_duplicates.selection({'items': _items(*names), 'fields': fields or []})
        with self.factory() as db:
            batch_duplicates.quality_index.read_snapshot(db)
            return batch_duplicates.group_index(db, tasks, fields, use_cache=use_cache)

    def test_earliest_other_file_in_request_order_and_absolute_positions(self):
        self.put('z', [{}, {'ID': 1}, {'ID': 1}, {'ID': 2}])
        self.put('f', dict(mode='fields', fields={'ID': 1}))
        self.put('a', [{'ID': 2}, {'ID': 3}, {'ID': 3}, {'ID': 2}, {'ID': 1}], 'completed')
        self.put('m', [{'ID': 1}, {'ID': 2}, {'ID': 3}])
        result = self.check('z', 'f', 'a', 'm')
        expected = [('a', 0, 'z', 3), ('a', 3, 'z', 3), ('a', 4, 'z', 1),
                    ('m', 0, 'z', 1), ('m', 1, 'z', 3), ('m', 2, 'a', 1)]
        self.assertEqual(result, dict(files=3, skipped=1, total=6, limit=10, offset=0, rows=[
            dict(task_id=task, row=row, match_task_id=source, match_row=original)
            for task, row, source, original in expected]))
        reverse = self.check('m', 'a', 'f', 'z')
        self.assertEqual(reverse['total'], 8)
        self.assertEqual(reverse['rows'][-1], dict(task_id='z', row=3, match_task_id='m', match_row=1))
        self.assertEqual(self.check('z', 'f')['rows'], [])
        self.put('g', dict(fields={'ID': 1}))
        self.assertEqual(self.check('f', 'g'), dict(files=0, skipped=2, total=0, limit=10, offset=0, rows=[]))

    def test_equal_layout_and_nonempty_scalar_values_follow_browser_matching(self):
        left = {'Name': ' Ｐrivate  ', 'Amount (元)': {'value': 0, 'quote': 'private'}, '来源文件': 'private.txt'}
        right = {'amount (元)': '０', 'NAME': 'Private', 'Source file': 'different'}
        self.put('left', dict(mode='rows', columns=['Name', 'Amount (元)', 'Empty'],
                              rows=[None, left, {'Name': False}, {'Name': [1]}, {'Name': {'value': {'x': 1}}}]))
        self.put('right', dict(mode='rows', columns=['empty', 'NAME', 'amount (元)'],
                               rows=[{}, {'NAME': 'false'}, right, dict(right, NAME='private'),
                                     {'NAME': [1]}, {'NAME': {'value': {'x': 1}}}]))
        self.put('different', [right])
        self.put('unit', [{'name': 'Private', 'amount (USD)': 0, 'empty': ''}])
        self.assertEqual(self.check('left', 'right', 'different', 'unit')['rows'], [
            dict(task_id='right', row=1, match_task_id='left', match_row=2),
            dict(task_id='right', row=2, match_task_id='left', match_row=1)])

    def test_amount_keys_separate_currency_and_sign_without_changing_id_only_queries(self):
        def line(amount, name, value):
            return {'ID': 'PO-1', 'Amount': amount, name: value}

        self.put('order', [line('100', '币种', 'CNY')])
        self.put('bill', [line(a, 'Currency Code', code) for a, code in (
            (100, 'USD'), (100, 'EUR'), (-100, 'CNY'), ('(100)', 'RMB'),
            (100, ''), (100, 'ｃｎｙ'), (100, {'value': '人民币'}))])
        self.put('missing', [{'ID': 'PO-1', 'Amount': 100}])
        self.put('conflict', [{'ID': 'PO-1', 'Amount': 100, '币种': 'CNY', 'Currency': 'EUR'}])
        tasks = ('order', 'bill', 'missing', 'conflict')
        self.assertEqual(self.check(*tasks, fields=['ID'])['total'], 9)
        result = self.check(*tasks, fields=['ID', 'Amount'])
        self.assertEqual(result['rows'], [dict(task_id='bill', row=i, match_task_id='order', match_row=0)
                                         for i in (5, 6)])
        self.assertEqual(self.index(*tasks, fields=['ID', 'Amount']).rows, 3)
        # A pre-upgrade snapshot could assign different coordinates to group 0.
        with patch.object(batch_duplicates.finance, 'currency_columns', return_value=()):
            previous = self.index(*tasks, fields=['ID', 'Amount'], use_cache=False)
        now = self.index(*tasks, fields=['ID', 'Amount'], use_cache=False)
        self.assertGreater(previous.rows, now.rows)
        self.assertNotEqual(previous.snapshot, now.snapshot)

        # Explicit currency selection still validates other, contradictory evidence.
        self.put('invoice', [{'Amount': '$100', '币种': 'CNY'}, {'Amount': 100, '币种': 'CNY'}])
        self.put('credit', [{'Amount': '$100', '币种': 'CNY'}, {'Amount': 100, '币种': 'CNY', 'CCY': 'USD'}])
        for key in (['Amount'], ['Amount', '币种']):
            self.assertEqual(self.check('invoice', 'credit', fields=key)['total'], 0)

    def test_yen_symbol_respects_explicit_currency_in_amount_keys(self):
        self.put('yen', [{'Amount': '¥100', 'CCY': 'JPY'}])
        self.put('payments', [{'Amount': '¥100', 'CCY': currency} for currency in ('CNY', '日元', 'KRW')])
        rows = self.check('yen', 'payments', fields=['Amount'])['rows']
        self.assertEqual(rows, [dict(task_id='payments', row=1, match_task_id='yen', match_row=0)])

    def test_only_affected_currency_snapshots_reopen_after_adding_yen_support(self):
        cny = {'Amount': '¥200', 'CCY': 'CNY'}
        jpy = {'Amount': '¥100', 'CCY': 'JPY'}
        for name in ('a', 'b'):
            self.put(name, [jpy, cny])
            self.put(name + 'cny', [cny])

        def snapshots():
            return [self.index('a'+suffix, 'b'+suffix, fields=['Amount'], use_cache=False)
                    for suffix in ('', 'cny')]

        with patch.object(batch_duplicates, '_EXTENDED_UNITS', frozenset()), patch.object(
                batch_duplicates.finance, 'amount_currency', return_value='CNY'):
            old, old_cny = snapshots()
        new, new_cny = snapshots()
        self.assertEqual((old.total, new.total), (1, 2))
        self.assertNotEqual(old.snapshot, new.snapshot)
        self.assertEqual(old_cny.snapshot, new_cny.snapshot)

    def test_groups_include_all_occurrences_only_when_a_second_file_matches(self):
        self.put('z', [{'x': x} for x in [1, 2, 2, 7, 7, 1]])
        self.put('f', dict(fields={'x': 1}))
        self.put('a', [{'x': x} for x in [2, 2, 3, 1, 3]])
        self.put('b', [{'x': x} for x in [3, 1, 9, 9]])
        tasks = ('z', 'f', 'a', 'b')
        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as streamed:
            summary = self.check(*tasks)
            self.assertEqual(summary, self.check(*tasks, fields=[]))
            groups = self.index(*tasks)
            self.assertEqual(streamed.call_count, 3)
        self.assertEqual(summary['total'], 5)
        self.assertEqual([r['match_row'] for r in summary['rows']], [1, 1, 0, 2, 0])
        self.assertEqual((groups.files, groups.total, groups.rows), (3, 3, 11))
        self.assertEqual([groups.size(i) for i in range(groups.total)], [4, 4, 3])
        self.assertEqual(list(groups.members(0)), [(0, 0), (0, 5), (2, 3), (3, 1)])
        self.assertEqual(list(groups.members(1)), [(0, 1), (0, 2), (2, 0), (2, 1)])
        self.assertEqual(list(groups.members(2)), [(2, 2), (2, 4), (3, 0)])
        self.assertEqual(list(groups.members(2, offset=1, limit=1)), [(2, 4)])
        self.assertEqual(list(groups.members(2, offset=3, limit=1)), [])
        self.assertEqual(list(groups.members(0, limit=0)), [])
        for invalid in (-1, groups.total):
            with self.assertRaises(IndexError):
                list(groups.members(invalid))
        local = self.index('z', 'f')
        self.assertEqual((local.files, local.total, local.rows), (1, 0, 0))

    def test_selected_key_can_cross_layouts_and_requires_every_scalar(self):
        self.put('a', [{'ID': 0, 'Customer': False, 'Comment': {'value': ['private']}},
                       {'ID': 1, 'Customer': 'A'}, {'ID': 2, 'Customer': ''},
                       {'ID': 3}, {'ID': 4, 'Customer': ['X']}, {'ID': 5, 'Customer': {'value': {'x': 1}}}])
        self.put('v', {'fields': {'Other': 'ignored'}})
        self.put('b', [{' ＩＤ ': '0', 'CUSTOMER': {'value': ' false ', 'quote': 'private'}},
                       {' ＩＤ ': '1', 'CUSTOMER': 'a'}, {' ＩＤ ': 2, 'CUSTOMER': '  '},
                       {' ＩＤ ': 3}, {' ＩＤ ': 4, 'CUSTOMER': ['X']},
                       {' ＩＤ ': 5, 'CUSTOMER': {'value': {'x': 1}}}])
        tasks = ('a', 'v', 'b')
        self.assertEqual(self.check(*tasks)['total'], 0)
        self.assertEqual(self.check(*tasks, fields=['id'])['total'], 6)
        result = self.check(*tasks, fields=['Customer', ' ＩＤ '])
        self.assertEqual(result, dict(total=1, offset=0, limit=10, files=2, skipped=1,
                                      rows=[dict(task_id='b', row=0, match_task_id='a', match_row=0)]))
        groups = self.index(*tasks, fields=['id', 'CUSTOMER'])
        self.assertEqual((groups.files, groups.total, groups.rows), (2, 1, 2))
        self.assertEqual(list(groups.members(0)), [(0, 0), (2, 0)])

    def test_reject_source_missing_and_ambiguous_fields_without_echo(self):
        row = {'ID': 1, 'A': 'ok', 'Ａ': 'ambiguous', 'Source_File': 'private', '原文片段': 'private'}
        self.put('a', [row])
        self.put('b', [dict(row, Extra='not in first')])
        self.put('c', dict(mode='rows', rows=[], columns=['Another']))
        for fields in (True, None, {}, 'ID', [1], [None], [''], [' '], ['\x01private'], ['x' * 32768],
                       ['id', ' ＩＤ '], ['A'], ['Source_File'], ['原文片段'], ['Extra'], ['private'],
                       [str(i) for i in range(9)]):
            with self.subTest(fields=str(fields)[:20]):
                self.assertEqual(self.check('a', 'b', fields=fields, status=400)['detail'], batch_duplicates._FIELDS)
        self.check('a', 'c', fields=['id'], status=400)
        self.assertEqual(self.check('a', 'b', fields=['ID'])['total'], 1)
        _, fields = batch_duplicates.selection({'items': _items('a', 'b'), 'fields': list('HGFEDCBA'), 'group': 1})
        self.assertEqual(fields, tuple('abcdefgh'))

    def test_internal_sensitive_and_path_headers_cannot_be_selected(self):
        sensitive = ['task_id', 'Batch ID', 'filePath', 'SourcePath', 'trace.items', 'api_key',
                     '账户密码', 'ＡＰＩ Ｔｏｋｅｎ', 'Client-Secret', r'E:\private\file.xlsx',
                     '/home/private/work', 'sk-private-value', 'AKIA' + 'A' * 16]
        row = {name: 'private-value' for name in sensitive}
        row['Business ID'] = 'ok'
        self.put('a', [row])
        self.put('b', [row])
        for name in [*sensitive, sensitive[-1].lower()]:
            with self.subTest(name=name):
                # The final lowercased alias must also be checked against the
                # actual header, even though the request prefix looks harmless.
                reply = self.check('a', 'b', fields=[name], status=400)
                self.assertEqual(reply, {'detail': batch_duplicates._FIELDS})
        self.assertEqual(self.check('a', 'b', fields=['Business ID'])['total'], 1)

    def test_snapshot_binds_nonkey_cells_and_cache_contains_no_text(self):
        row = {'private_field': 'private_value', 'Code': 1, 'Price': 2}
        for name in ('private_task_a', 'private_task_b'):
            self.put(name, [row])
        names = ('private_task_a', 'private_task_b')
        fields = ['Code', 'private_field']
        cache = batch_duplicates.quality_index
        with patch.object(cache, 'cache_put', wraps=cache.cache_put) as put, \
             patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as streamed:
            original = self.index(*names, fields=fields)
            self.assertRegex(original.snapshot, '^[0-9a-f]{64}$')
            normalized = self.index(*names, fields=['PRIVATE_FIELD', ' Code '])
            self.assertEqual(normalized.snapshot, original.snapshot)
            self.assertEqual(streamed.call_count, 2)
            key, packed = put.call_args.args
            self.assertIsInstance(packed, bytes)
            self.assertNotIn('private', str(key))
            self.assertNotIn(b'private', packed)
            self.assertNotEqual(self.index(*names, fields=['Code']).snapshot, original.snapshot)
            self.assertNotEqual(self.index(*reversed(names), fields=fields).snapshot, original.snapshot)
        # Stamps invalidate the cache on unrelated writes. They never become part
        # of the logical snapshot used for subsequent disposition requests.
        self.put('extra', [row])
        fresh = self.index(*names, fields=fields, use_cache=False)
        self.assertEqual(fresh.snapshot, original.snapshot)
        with self.factory() as db:
            db.execute(update(ParseTask).where(ParseTask.task_id == names[0]).values(
                result_json=json.dumps(dict(mode='rows', rows=[dict(row, Price=3)]))))
            db.commit()
        changed = self.index(*names, fields=fields)
        self.assertEqual(list(changed.members(0)), [(0, 0), (1, 0)])
        self.assertNotEqual(changed.snapshot, original.snapshot)

    def test_many_groups_are_random_access_and_packed_by_coordinate(self):
        data = [{'x': i} for i in range(3000)]
        self.put('a', data)
        self.put('b', data[::-1])
        cache = batch_duplicates.quality_index
        with patch.object(cache, 'cache_put', wraps=cache.cache_put) as put:
            groups = self.index('a', 'b')
            self.assertLess(len(put.call_args.args[1]), 13 * groups.rows)
        self.assertEqual((groups.total, groups.rows), (3000, 6000))
        self.assertEqual(sum(groups.size(i) for i in range(groups.total)), groups.rows)
        for i in (2999, 1948, 0):
            self.assertEqual(list(groups.members(i)), [(0, i), (1, 2999 - i)])

    def test_page_navigation_reuses_only_coordinates_and_skips_full_decoding(self):
        rows = [{'Name': f'private {i}'} for i in range(1200)]
        self.put('a', dict(mode='rows', rows=rows, source_document={'html': 'private' * 200000}))
        self.put('b', rows[::-1])
        with patch.object(result_revisions, 'load_result', side_effect=AssertionError('Full read')), \
             patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as streamed:
            first = self.check('a', 'b')
            self.assertEqual((first['total'], len(first['rows'])), (1200, 10))
            last = self.check('a', 'b', offset=1199, limit=100)
            self.assertEqual(last['rows'], [dict(task_id='b', row=1199, match_task_id='a', match_row=0)])
            self.assertEqual(self.check('a', 'b', offset=2**63 - 1)['rows'], [])
            self.assertEqual(streamed.call_count, 2)
        with self.factory() as db:
            self.assertEqual(db.query(ResultRevision).count(), 0)
        with patch.dict(os.environ, A23_QUALITY_CACHE_MIB='0'), \
             patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as streamed:
            self.check('a', 'b')
            self.check('a', 'b', offset=1)
            self.assertEqual(streamed.call_count, 4)

    def test_cache_rejects_same_version_overwrites_and_outer_uncommitted_data(self):
        for name in ('a', 'b'):
            self.put(name, [{'x': 'old'}])
        self.assertEqual(self.check('a', 'b')['total'], 1)
        write = update(ParseTask).where(ParseTask.task_id == 'b').values(
            result_json=json.dumps(dict(mode='rows', rows=[{'x': 'new'}])))
        with self.factory() as db:
            db.execute(write)
            self.assertEqual(batch_duplicates.check(db, {'items': _items('a', 'b')})['total'], 0)
            self.assertTrue(db.in_transaction())
            db.rollback()
        self.assertEqual(self.check('a', 'b')['total'], 1)
        with self.factory() as db:
            db.execute(write)
            db.commit()
        self.assertEqual(self.check('a', 'b')['total'], 0)

    def test_pending_orm_autoflush_is_never_cached_and_caller_owns_rollback(self):
        for name in ('a','b'):
            self.put(name, [{'Amount': 10}])
        with self.factory() as db:
            task = db.get(ParseTask, 'b')
            task.result_json = json.dumps({'mode':'rows','rows':[{'Amount':'bad'}]})
            self.assertTrue(db.dirty)
            self.assertFalse(db.connection().connection.driver_connection.in_transaction)
            with patch.object(batch_duplicates.quality_index, 'cache_put', side_effect=AssertionError('dirty cache')):
                self.assertEqual(batch_duplicates.check(db, {'items': _items('a','b')})['total'], 0)
                self.assertTrue(db.in_transaction())
                review = batch_duplicates.result_quality.check(db, 'b', {'version':0})
                self.assertEqual(review['pending'], 1)
                self.assertTrue(db.in_transaction())
            db.rollback()
        self.assertEqual(self.check('a','b')['total'], 1)

    def test_read_snapshot_spans_files_and_rechecks_versions_including_fields(self):
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar(), 'wal')
        self.put('a', [{'x': 'old'}])
        self.put('b', [{'x': 'old'}])
        self.put('f', {'fields': {'x': 1}})
        original = result_pages.iter_rows

        def update_second(db, key, **kwargs):
            if key == 'a':
                with self.factory() as writer:
                    item = dict(task_id='b', version=0, changes=[dict(row=0, field='x', value='new')])
                    result_revisions.apply(writer, {'items': [item]})
            return original(db, key, **kwargs)

        with patch.object(result_pages, 'iter_rows', side_effect=update_second):
            self.assertEqual(self.check('a', 'b', 'f')['total'], 1)
        stale = self.client.post(_URL, json={'items': _items('a', 'f', 'b')})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers['X-A23-Stale-Index'], '2')
        self.assertEqual(stale.json()['detail'], result_pages._STALE)
        tasks = _items('a', 'b', 'f')
        tasks[1]['version'] = 1
        self.assertEqual(self.check(items=tasks)['total'], 0)
        tasks[2]['version'] = 1
        self.assertEqual(self.check(items=tasks, status=409)['detail'], result_pages._STALE)

    def test_invalid_private_requests_and_unavailable_results_never_leak_content(self):
        self.put('a', [{'x': 1}])
        self.put('b', [{'x': 1}])
        self.put('broken', '{private')
        self.put('preview', dict(mode='rows', rows=[], preview_rows=[{'x': 1}]))
        self.put('active', {}, status='processing')
        with api_client(self.app, authenticated=False) as guest:
            self.assertEqual(guest.post(_URL, json={'items': _items('a', 'b')}).status_code, 401)
        for data in (b'{"private"', b'\xffprivate'):
            response = self.client.post(_URL, content=data)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('private', response.text)
        self.check('a', 'absent', status=404)
        for name in ('broken', 'preview', 'active'):
            self.check('a', name, status=409)
        for bad in [dict(version=True), dict(version=-1), dict(version=2**63), dict(task_id='../private'),
                    dict(task_id=''), dict(changes=[]), dict(task_id=None), dict(task_id='b' * 65)]:
            tasks = _items('a', 'b')
            tasks[1].update(bad)
            self.check(items=tasks, status=400)
        for opts in [dict(limit=0), dict(limit=101), dict(limit=True), dict(offset=-1), dict(offset=1.0),
                     dict(offset=2**63), dict(extra=1), dict(items=[]), dict(items=None), dict(items=_items('a')),
                     dict(items=_items('a', 'a')), dict(items=_items(*map(str, range(101))))]:
            self.check('a', 'b', status=400, **opts)

    def test_limits_and_internal_errors_always_close_private_index(self):
        self.put('a', [{'x': 1}])
        self.put('b', [{'x': 1}])
        indexes, connect = [], sqlite3.connect

        def track(path):
            index = connect(path)
            indexes.append(index)
            return index

        with patch.object(batch_duplicates, '_MAX_BODY', 8):
            self.check('a', 'b', status=413)
        with patch.object(batch_duplicates.sqlite3, 'connect', side_effect=track):
            with patch.object(batch_duplicates, '_MAX_ROWS', 1):
                self.check('a', 'b', status=413)
            with patch.object(result_pages, 'iter_rows', side_effect=sqlite3.OperationalError('private')):
                self.assertEqual(self.check('a', 'b', status=503), {'detail': batch_duplicates._FAILED})
            self.assertEqual(self.check('a', 'b')['total'], 1)
        self.assertEqual(len(indexes), 3)
        for index in indexes:
            with self.assertRaises(sqlite3.ProgrammingError):
                index.execute('SELECT 1')
