"""Exercise the real startup migration on disposable, pre-upgrade SQLite files."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, offline_network


# Frozen SQL, independent of today's SQLAlchemy metadata. Early installations
# had only the task table and saved batch aggregates.
_ORIGINAL = """
CREATE TABLE parse_tasks (
    task_id VARCHAR NOT NULL PRIMARY KEY, file_name VARCHAR, file_path VARCHAR,
    status VARCHAR, result_json TEXT, created_at DATETIME);
CREATE INDEX ix_parse_tasks_task_id ON parse_tasks (task_id);
CREATE TABLE batch_results (
    batch_id VARCHAR(64) NOT NULL PRIMARY KEY, task_ids_json TEXT NOT NULL DEFAULT '[]',
    result_json TEXT NOT NULL DEFAULT '{}', created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP);
INSERT INTO parse_tasks VALUES
    ('one','收入表.xlsx','files/one.xlsx','completed','{"mode":"rows","rows":[{"收入":0,"flag":false}]}',
     '2024-02-29 11:20:30.123456'),
    ('two','text.txt',NULL,'error','{"error":"Parsing failed"}',NULL);
INSERT INTO batch_results VALUES
    ('b','["two","one"]','{"fields":{"备注":"保留"}}','2024-03-01 12:00:01','2024-03-02 12:00:01');
"""

# Round 10 introduced usage before the nullable retry link and metric indexes.
_USAGE = """
CREATE TABLE parse_task_metrics (
    task_id VARCHAR NOT NULL PRIMARY KEY, batch_position INTEGER, started_at DATETIME,
    finished_at DATETIME, error_category VARCHAR(24));
INSERT INTO parse_task_metrics VALUES ('two',2,'2024-03-01 12:00:00','2024-03-01 12:00:01','network');
CREATE TABLE task_model_usage (
    task_id VARCHAR NOT NULL PRIMARY KEY, batch_id VARCHAR(64), requests BIGINT NOT NULL,
    retries BIGINT NOT NULL, reported_requests BIGINT NOT NULL, total_tokens BIGINT NOT NULL,
    input_tokens BIGINT, output_tokens BIGINT);
CREATE INDEX ix_task_model_usage_batch_id ON task_model_usage(batch_id);
INSERT INTO task_model_usage VALUES ('one','b',4,1,3,4294967297,NULL,0);
"""

# Round 19 persisted decisions keyed by snapshot with no selection or expiry metadata.
_REVIEWS = """
ALTER TABLE task_model_usage ADD COLUMN retry_of VARCHAR(64);
UPDATE task_model_usage SET retry_of='earlier' WHERE task_id='one';
CREATE INDEX ix_usage_retry_of ON task_model_usage(retry_of) WHERE retry_of IS NOT NULL;
CREATE TABLE duplicate_reviews (
    snapshot VARCHAR(64) NOT NULL PRIMARY KEY, revision BIGINT NOT NULL, updated_at DATETIME NOT NULL);
CREATE TABLE duplicate_decisions (
    snapshot VARCHAR(64) NOT NULL, group_number INTEGER NOT NULL, member INTEGER NOT NULL,
    status VARCHAR(6) NOT NULL, PRIMARY KEY (snapshot, group_number, member));
INSERT INTO duplicate_reviews VALUES (lower(hex(zeroblob(32))),7,'2024-03-02 13:14:15.123456');
INSERT INTO duplicate_decisions VALUES
    (lower(hex(zeroblob(32))),0,0,'keep'),(lower(hex(zeroblob(32))),0,2,'ignore'),
    (lower(hex(zeroblob(32))),8,0,'ignore');
"""

_START = """
import os, sys
from tests.isolated_runtime import offline_network
with offline_network():
    os.environ['A23_DATABASE_URL'] = sys.argv[1]
    from backend import database
    database.engine.dispose()
"""


class SchemaUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = self.root / 'existing.db'

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def restart(self, *, stderr=None):
        # Import in a fresh process so a pre-populated pool or SQLAlchemy's
        # in-process metadata cannot hide incomplete startup migrations.
        subprocess.run([sys.executable, '-B', '-W', 'default', '-c', _START,
                        'sqlite:///' + self.path.as_posix()], cwd=Path(__file__).resolve().parents[1],
                       check=True, timeout=60, stderr=stderr)

    @staticmethod
    def schema(db):
        return (db.execute('PRAGMA schema_version').fetchone(),
                db.execute('SELECT type,name,sql FROM sqlite_master ORDER BY type,name').fetchall())

    def assert_indexes(self, db):
        expected = {
            'ix_parse_tasks_task_id': ['task_id'],
            'ix_task_model_usage_batch_id': ['batch_id'],
            'ix_tasks_status_created': ['status', 'created_at', 'task_id'],
            'ix_tasks_created': ['created_at', 'task_id'],
            'ix_metrics_category': ['error_category', 'task_id'],
            'ix_metrics_finished': ['finished_at', 'task_id'],
            'ix_usage_retry_of': ['retry_of'],
            'ix_duplicate_selection': ['selection_hash', 'superseded_at'],
            'ix_duplicate_expiry': ['superseded_at', 'snapshot'],
        }
        for name, columns in expected.items():
            actual = db.execute('SELECT name FROM pragma_index_info(?) ORDER BY seqno', (name,))
            self.assertEqual([row[0] for row in actual], columns, name)
        partial = db.execute("SELECT partial FROM pragma_index_list('task_model_usage') "
                             "WHERE name='ix_usage_retry_of'").fetchone()
        self.assertEqual(partial, (1,))
        self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])

    def test_saved_v1_review_survives_upgrade_day_change_delta_and_rollback(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from tests.isolated_runtime import api_client, load_test_app

        # Frozen pre-upgrade JSON and the rule key emitted by the 3a7b4c6 editor.
        sample = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))['legacy_review']
        rows = sample['rows']
        result = json.dumps(dict(mode='rows', columns=list(rows[0]), rows=rows), ensure_ascii=False)
        rule, = sample['set']['rules']
        key = sample['rules_key']
        state = dict(confirmed=[0, 3], pending=[1], rules_key=key, history=[
            dict(at='2028-02-29T10:00:00+00:00', action='save', changed=0, confirmed=2, samples=[])])
        raw = json.dumps(state)
        with self.connection() as db:
            db.executescript(_ORIGINAL + '''
                CREATE TABLE result_revisions (
                    task_id VARCHAR NOT NULL PRIMARY KEY, version INTEGER NOT NULL,
                    original_json TEXT NOT NULL, metadata_json TEXT NOT NULL, legacy_only INTEGER NOT NULL);
            ''')
            db.execute("INSERT INTO parse_tasks(task_id,status,result_json) VALUES('ledger','completed',?)", (result,))
            db.execute("INSERT INTO result_revisions VALUES('ledger',2,?,?,0)", (result, raw))
        self.restart()
        self.restart()
        app = load_test_app().app
        from backend import batch_history, database, quality_rules, storage_cleanup
        engine = create_engine('sqlite:///' + self.path.as_posix(), connect_args={'check_same_thread': False})
        self.addCleanup(engine.dispose)
        factory = sessionmaker(bind=engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', factory))
        client = self.enterContext(api_client(app))

        def check(day, version=2, **options):
            with patch.object(quality_rules, 'date') as clock:
                clock.today.return_value = day
                page = client.post('/task/ledger/result/quality', json={
                    'version': version, 'rules_key': key, 'rules': [rule], **options}).raise_for_status().json()
            return page

        before, after = date(2028, 2, 29), date(2028, 3, 1)
        first = check(before, code='business')
        self.assertEqual((first['confirmed'], first['pending'], first['total']), (2, 1, 1))
        self.assertEqual(first['rows'][0]['row'], 3)
        current = check(after, code='business')
        self.assertFalse(current['rules_changed'])
        self.assertEqual([(r['row'], r['confirmed']) for r in current['rows']], [(0, True), (2, False), (3, True)])
        self.assertEqual([r['row'] for r in check(after, pending_only=True)['rows']], [1, 2])
        self.assertTrue(check(after, rules_key='different', rules=[dict(rule, grace_days=1)])['rules_changed'])
        self.assertEqual(check(after, rules=[dict(rule, grace_days=0)], code='business'), current)
        with self.connection() as db:
            self.assertEqual(db.execute('SELECT version,original_json,metadata_json FROM result_revisions').fetchone(),
                             (2, result, raw))

        def submit(action, version, **changes):
            payload = dict(task_id='ledger', version=version, **changes)
            reply = client.post('/results/' + action, json={'items': [payload]}).raise_for_status()
            return reply.json()['items'][0]['revision']

        saved = submit('revisions', 2, rules_key=key, review_delta={'confirmed': [2]})
        self.assertEqual((saved['confirmed'], saved['pending']), ([0, 2, 3], [1]))
        restored = submit('rollback', 3, target_version=2)
        for field in ('confirmed', 'pending', 'rules_key'):
            self.assertEqual(restored[field], state[field])
        self.assertEqual(check(after, version=4, code='business'), dict(current, version=4))
        with self.connection() as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def test_blank_settings_choose_defaults_in_an_isolated_application_directory(self):
        # Run the real module from an empty application root. A blank URL must
        # never cause this test to open the developer's local database.
        source = Path(__file__).resolve().parents[1]
        copy = self.root / '演示 #1' / 'backend' / 'database.py'
        copy.parent.mkdir(parents=True)
        shutil.copyfile(source / 'backend' / 'database.py', copy)
        script = """
import os, runpy, sys
from tests.isolated_runtime import offline_network
with offline_network():
    os.environ.update(A23_DATABASE_URL='', A23_SQLITE_TIMEOUT='')
    module = runpy.run_path(sys.argv[1])
    module['engine'].dispose()
"""
        subprocess.run([sys.executable, '-B', '-W', 'default', '-c', script, str(copy)],
                       cwd=source, check=True, timeout=60)
        self.path = copy.parents[1] / 'A23_data.db'
        self.assertTrue(self.path.is_file())
        with self.connection() as db:
            self.assert_indexes(db)

    def test_initial_task_and_batch_tables_upgrade_without_touching_results(self):
        with self.connection() as db:
            db.executescript(_ORIGINAL)
            tasks = db.execute('SELECT * FROM parse_tasks ORDER BY task_id').fetchall()
            batch = db.execute('SELECT * FROM batch_results').fetchall()
        self.restart()
        with self.connection() as db:
            self.assertEqual(db.execute('SELECT * FROM parse_tasks ORDER BY task_id').fetchall(), tasks)
            self.assertEqual(db.execute('SELECT * FROM batch_results').fetchall(), batch)
            for table in ('parse_batches', 'result_revisions', 'result_revision_history', 'revision_finance_rules',
                          'task_model_usage',
                          'daily_model_usage', 'daily_model_breakdown', 'duplicate_reviews', 'duplicate_decisions'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone(), (0,))
            self.assert_indexes(db)

    def test_pre_retry_usage_keeps_counts_nulls_and_original_indexes(self):
        with self.connection() as db:
            db.executescript(_ORIGINAL + _USAGE)
            usage = db.execute('SELECT * FROM task_model_usage').fetchone()
            metrics = db.execute('SELECT * FROM parse_task_metrics').fetchone()
        self.restart()
        with self.connection() as db:
            self.assertEqual(db.execute('SELECT * FROM task_model_usage').fetchone(), (*usage, None))
            self.assertEqual(db.execute('SELECT * FROM parse_task_metrics').fetchone(), metrics)
            self.assert_indexes(db)
            db.execute("UPDATE task_model_usage SET retry_of='prior' WHERE task_id='one'")
            schema = self.schema(db)
        self.restart()
        with self.connection() as db:
            self.assertEqual(self.schema(db), schema)
            self.assertEqual(db.execute('SELECT * FROM task_model_usage').fetchone(), (*usage, 'prior'))

    def test_round_19_decisions_survive_and_new_metadata_persists_across_restart(self):
        decisions = 'SELECT * FROM duplicate_decisions ORDER BY snapshot,group_number,member'
        reviews = ('SELECT snapshot,revision,updated_at,selection_hash,tasks_json,superseded_at '
                   'FROM duplicate_reviews ORDER BY snapshot')
        with self.connection() as db:
            db.executescript(_ORIGINAL + _USAGE + _REVIEWS)
            original = db.execute('SELECT * FROM duplicate_reviews').fetchone()
            marks = db.execute(decisions).fetchall()
            usage = db.execute('SELECT * FROM task_model_usage').fetchone()
        self.restart()
        with self.connection() as db:
            self.assert_indexes(db)
            extras = db.execute("SELECT name,type,\"notnull\",dflt_value FROM pragma_table_info('duplicate_reviews') "
                                "WHERE name IN ('selection_hash','tasks_json','superseded_at') ORDER BY name")
            self.assertEqual(extras.fetchall(), [('selection_hash', 'VARCHAR(64)', 0, None),
                                                 ('superseded_at', 'DATETIME', 0, None),
                                                 ('tasks_json', 'TEXT', 0, None)])
            self.assertEqual(db.execute(reviews).fetchall(), [(*original, None, None, None)])
            self.assertEqual(db.execute(decisions).fetchall(), marks)
            new = ('a' * 64, 2, '2026-01-01 01:02:03', 'b' * 64, '[["one",0],["two",1]]', '2026-01-02 01:02:03')
            db.execute('INSERT INTO duplicate_reviews '
                       '(snapshot,revision,updated_at,selection_hash,tasks_json,superseded_at) VALUES (?,?,?,?,?,?)', new)
            db.execute('INSERT INTO duplicate_decisions VALUES (?,?,?,?)', (new[0], 0, 0, 'keep'))
            schema = self.schema(db)
        self.restart()
        with self.connection() as db:
            self.assertEqual(self.schema(db), schema)
            self.assertEqual(db.execute(reviews).fetchall(), [(*original, None, None, None), new])
            self.assertEqual(db.execute(decisions).fetchall(), [*marks, (new[0], 0, 0, 'keep')])
            self.assertEqual(db.execute('SELECT * FROM task_model_usage').fetchone(), usage)
            self.assert_indexes(db)

    def test_two_startups_complete_a_partial_upgrade_without_resetting_existing_columns(self):
        with self.connection() as db:
            db.execute('PRAGMA journal_mode=WAL').fetchone()
            db.executescript(_ORIGINAL + _USAGE + _REVIEWS)
            db.execute('ALTER TABLE duplicate_reviews ADD COLUMN selection_hash VARCHAR(64)')
            db.execute('UPDATE duplicate_reviews SET selection_hash=?', ('b' * 64,))
            db.execute('CREATE INDEX local_review_dates ON duplicate_reviews(updated_at)')
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = [pool.submit(self.restart) for _ in range(2)]
            for start in starts:
                start.result()
        with self.connection() as db:
            self.assert_indexes(db)
            self.assertEqual(db.execute('SELECT selection_hash,tasks_json,superseded_at,revision '
                                        'FROM duplicate_reviews').fetchall(), [('b' * 64, None, None, 7)])
            self.assertEqual(db.execute("SELECT name FROM pragma_index_info('local_review_dates')").fetchall(),
                             [('updated_at',)])

    def test_index_creation_failure_rolls_back_before_a_clean_retry(self):
        with self.connection() as db:
            db.executescript(_ORIGINAL + _USAGE + _REVIEWS)
            # Tables and indexes share a namespace. A conflict on the final
            # index makes startup fail after issuing the ADD COLUMN statements.
            db.execute('CREATE TABLE ix_duplicate_expiry (id INTEGER)')
            original = self.schema(db)
            marks = db.execute('SELECT * FROM duplicate_decisions ORDER BY group_number,member').fetchall()
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            self.restart(stderr=subprocess.PIPE)
        self.assertIn(b'ix_duplicate_expiry', failure.exception.stderr)
        with self.connection() as db:
            self.assertEqual(self.schema(db), original)
            db.execute('DROP TABLE ix_duplicate_expiry')
        self.restart()
        with self.connection() as db:
            self.assert_indexes(db)
            self.assertEqual(db.execute('SELECT * FROM duplicate_decisions ORDER BY group_number,member').fetchall(),
                             marks)
