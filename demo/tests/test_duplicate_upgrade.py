"""Reopen pre-currency SQLite reviews using historical inputs, not today's index builder."""
from contextlib import closing
import csv
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_duplicates, database, duplicate_review, quality_index


# Round 19 had neither selection metadata nor an expiration timestamp.
_SCHEMA = """
CREATE TABLE parse_tasks (
    task_id VARCHAR PRIMARY KEY, file_name VARCHAR, file_path VARCHAR, status VARCHAR,
    result_json TEXT, created_at DATETIME);
CREATE TABLE duplicate_reviews (
    snapshot VARCHAR(64) NOT NULL PRIMARY KEY, revision BIGINT NOT NULL, updated_at DATETIME NOT NULL);
CREATE TABLE duplicate_decisions (
    snapshot VARCHAR(64) NOT NULL, group_number INTEGER NOT NULL, member INTEGER NOT NULL,
    status VARCHAR(6) NOT NULL, PRIMARY KEY (snapshot, group_number, member));
"""
_ITEMS = [{'task_id': name, 'version': 0} for name in ('purchase', 'receipt')]


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


class DuplicateUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, HISTORY_FILE_DIR=str(root / 'files')))
        self.path = root / '历史账单.db'
        self.engine = create_engine(f'sqlite:///{self.path}', connect_args={'check_same_thread': False})
        self.addCleanup(self.engine.dispose)
        self.addCleanup(quality_index.clear)
        self.enterContext(patch.object(database, 'SessionLocal', sessionmaker(bind=self.engine)))

    def install(self, records, decisions, *, v1=False, currency=True, multiple=False):
        tasks = [(item['task_id'], 0) for item in _ITEMS]
        fields = ['amount', 'contract total'] if multiple else ['amount']
        signature = hashlib.sha256(_encoded([tasks, fields]))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_SCHEMA)
            if v1:
                db.executescript("""
                    ALTER TABLE duplicate_reviews ADD COLUMN selection_hash VARCHAR(64);
                    ALTER TABLE duplicate_reviews ADD COLUMN tasks_json TEXT;
                    ALTER TABLE duplicate_reviews ADD COLUMN superseded_at DATETIME;
                """)
            for (name, _), entries in zip(tasks, records, strict=True):
                rows = [dict(Amount=value, CCY=unit) if currency else dict(Amount=value) for value, unit in entries]
                if multiple:
                    for row in rows:
                        row['Contract Total'] = '$100' if row['Amount'] == 1 else '100'
                result = dict(mode='rows', columns=list(rows[0]), rows=rows)
                db.execute("INSERT INTO parse_tasks VALUES (?,?,NULL,'completed',?,NULL)",
                           (name, name + '.xlsx', json.dumps(result, ensure_ascii=False)))
                signature.update(_encoded(['rows', result['columns'], len(rows)]))
                if v1:
                    signature.update(b'currency-key-v1')
                for row in rows:
                    signature.update(_encoded(row))
            old = signature.hexdigest()
            db.execute("INSERT INTO duplicate_reviews(snapshot,revision,updated_at) VALUES (?,7,'2024-01-01')", (old,))
            if v1:
                selection = hashlib.sha256(_encoded([['purchase', 'receipt'], fields])).hexdigest()
                db.execute('UPDATE duplicate_reviews SET selection_hash=?, tasks_json=?',
                           (selection, _encoded(tasks).decode()))
            db.executemany('INSERT INTO duplicate_decisions VALUES (?,?,?,?)', [(old, *d) for d in decisions])
        database.initialize_schema(self.engine)
        self.client = self.enterContext(api_client(self.app))
        return old

    def request(self, action='groups', expected=200, **params):
        payload = dict(items=_ITEMS, fields=['Amount'])
        response = self.client.post('/results/duplicates/' + action, json={**payload, **params})
        self.assertEqual(response.status_code, expected, response.text[:300])
        if params.get('format') == 'csv':
            return list(csv.DictReader(StringIO(response.content.decode('utf-8-sig'))))
        return response.json()

    def decide(self, scope, revision, member, status, expected=200):
        return self.request('decide', expected, snapshot=scope, revision=revision, group=0,
                            changes=[dict(index=member, status=status)])

    def test_unmarked_review_preserves_only_exact_groups_after_currency_split(self):
        rows = [[(1, 'CNY'), (2, 'CNY'), (3, 'USD')], [(1, 'USD'), (2, 'RMB'), (3, 'USD')]]
        # Mixed group 0 disappears. Decisions for old groups 1 and 2 must shift with their members.
        old = self.install(rows, [(0, 0, 'ignore'), (1, 0, 'keep'), (1, 1, 'ignore'), (2, 0, 'keep')])
        info = self.request(limit=1)
        current = info['snapshot']
        self.assertNotEqual(current, old)
        self.assertEqual((info['revision'], info['total'], info['kept'], info['ignored']), (7, 2, 2, 1))
        self.assertEqual(info['groups'][0]['row'], 1)
        with patch.object(batch_duplicates, '_scan', side_effect=AssertionError('repeated scan')):
            detail = self.request('detail', snapshot=current, group=0, offset=1)
            self.assertEqual((detail['first']['status'], detail['rows'][0]['status']), ('keep', 'ignore'))
            self.assertEqual(self.request(offset=1)['groups'][0]['kept'], 1)
            for fmt in ('csv', 'json'):
                report = self.request('export', snapshot=current, revision=7, format=fmt)
                entries = report[1:] if fmt == 'csv' else report['records']
                self.assertEqual([r['status'] for r in entries], ['keep', 'ignore', 'keep', 'pending'])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT snapshot FROM duplicate_reviews').fetchall(), [(old,)])
        self.decide(old, 7, 0, 'ignore', 409)
        self.decide(current, 0, 0, 'ignore', 409)
        self.assertEqual(self.request(items=list(reversed(_ITEMS)))['revision'], 0)
        self.assertEqual(self.request(fields=[])['revision'], 0)

        # Losing the transaction after copying the old markers must leave no partial migration.
        with patch.object(duplicate_review, '_counts', side_effect=OperationalError('', {}, Exception())):
            self.decide(current, 7, 0, 'pending', 503)
        self.assertEqual(self.request()['revision'], 7)
        self.assertEqual(self.decide(current, 7, 0, 'pending')['revision'], 8)
        self.decide(current, 7, 1, 'keep', 409)
        self.decide(current, 8, 1, 'pending')
        self.engine.dispose()
        database.initialize_schema(self.engine)
        newest = self.request()
        self.assertEqual((newest['revision'], newest['kept'], newest['ignored']), (9, 1, 0))
        self.assertEqual(newest['groups'][0]['kept'], 0)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM duplicate_decisions WHERE snapshot=?',
                                        (old,)).fetchone(), (4,))
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def test_v1_replays_original_yen_interpretation_before_restoring_marks(self):
        # Older versions excluded ¥ in JPY rows. Newer versions insert a new group at ordinal zero.
        ledger = [('¥100', 'JPY'), (200, 'CNY')]
        old = self.install([ledger, ledger], [(0, 0, 'keep'), (0, 1, 'ignore')], v1=True)
        info = self.request()
        self.assertNotEqual(info['snapshot'], old)
        self.assertEqual([(x['kept'], x['ignored']) for x in info['groups']], [(0, 0), (1, 1)])
        self.assertEqual(self.decide(info['snapshot'], 7, 0, 'keep')['kept'], 1)
        restored = self.request()
        self.assertEqual((restored['revision'], restored['kept'], restored['ignored']), (8, 2, 1))

    def test_ambiguous_v1_amount_alias_does_not_move_a_decision_to_another_group(self):
        # The earlier v1 accepted '$100' on a CNY contract total, the later
        # v1 excludes it. The persisted marker alone cannot distinguish them.
        ledger = [(1, 'CNY'), (2, 'CNY')]
        old = self.install([ledger, ledger], [(0, 0, 'ignore')], v1=True, multiple=True)
        info = self.request(fields=['Amount', 'Contract Total'])
        self.assertNotEqual(info['snapshot'], old)
        self.assertEqual((info['total'], info['ignored'], info['groups'][0]['row']), (1, 0, 1))

    def test_changed_membership_never_inherits_or_resurrects_a_decision(self):
        old = self.install([[(1, 'CNY'), (1, 'USD')], [(1, 'CNY'), (1, 'USD')]], [(0, 0, 'ignore')])
        info = self.request()
        self.assertEqual((info['total'], info['ignored']), (2, 0))
        self.request('detail', 409, snapshot=old, group=0)
        with self.engine.begin() as db:
            db.exec_driver_sql("UPDATE parse_tasks SET result_json=replace(result_json,'USD','EUR')")
        self.assertEqual(self.request()['revision'], 0)
        self.decide(info['snapshot'], 7, 0, 'keep', 409)

    def test_unmarked_ledger_without_currency_needs_no_conversion_and_resets_stay_reset(self):
        ledger = [(100, '')]
        old = self.install([ledger, ledger], [(0, 1, 'ignore')], currency=False)
        info = self.request()
        self.assertEqual((info['snapshot'], info['revision'], info['ignored']), (old, 7, 1))
        self.decide(old, 7, 1, 'pending')
        self.engine.dispose()
        self.assertEqual(self.request()['ignored'], 0)

    def test_cold_migration_replays_outside_writer_and_preserves_a_full_reset(self):
        rows = [[(100, 'CNY')], [(100, 'RMB')]]
        old = self.install(rows, [(0, 0, 'keep')])
        info = self.request()
        scan = batch_duplicates._scan
        legacy_reads = []

        def verify_read(*args, **kwargs):
            if kwargs.get('generation') == 0:
                with closing(sqlite3.connect(self.path, timeout=0)) as other:
                    other.execute('BEGIN IMMEDIATE')
                    other.rollback()
                legacy_reads.append(True)
            return scan(*args, **kwargs)

        with patch.dict(os.environ, A23_QUALITY_CACHE_MIB='0'), patch.object(batch_duplicates, '_scan', verify_read):
            self.decide(info['snapshot'], 7, 0, 'pending')
            self.assertEqual(legacy_reads, [True])
            self.engine.dispose()
            restored = self.request()
            self.assertEqual((restored['kept'], restored['ignored'], restored['revision']), (0, 0, 8))
            self.assertEqual(legacy_reads, [True])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT status FROM duplicate_decisions WHERE snapshot=?',
                                        (old,)).fetchone(), ('keep',))
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_upgrade_must_recheck_revision_if_an_old_client_writes_before_claim(self):
        old = self.install([[(20, 'USD')], [(20, 'USD')]], [(0, 0, 'ignore')])
        current = self.request()['snapshot']
        prepare = duplicate_review._prepare_upgrade

        def race(*args):
            markers = prepare(*args)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE duplicate_reviews SET revision=8 WHERE snapshot=?', (old,))
                db.execute("UPDATE duplicate_decisions SET status='keep' WHERE snapshot=?", (old,))
            return markers

        with patch.object(duplicate_review, '_prepare_upgrade', race):
            self.decide(current, 7, 1, 'ignore', 409)
        fresh = self.request()
        self.assertEqual((fresh['kept'], fresh['ignored'], fresh['revision']), (1, 0, 8))
