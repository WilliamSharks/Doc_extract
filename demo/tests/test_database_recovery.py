"""Fault injection on isolated databases. Never fill the host volume or touch a user database."""
import asyncio
from contextlib import closing
import errno
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from tests.isolated_runtime import TEST_ROOT, offline_network
from tests.test_schema_upgrade import _ORIGINAL, _USAGE, _REVIEWS
from backend import database, database_maintenance, file_storage, sqlite_recovery, storage_errors


class DatabaseRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = self.root / '旧版 #9.db'
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript(_ORIGINAL + _USAGE + _REVIEWS)
        self.engine = create_engine('sqlite:///' + self.path.as_posix())
        self.addCleanup(self.engine.dispose)

    def run_child(self, *args, url='not-a-database-url'):
        # The recovery command must not need an initialized application database.
        return subprocess.run([sys.executable, '-B', '-W', 'default', *args],
                              cwd=Path(__file__).resolve().parents[1], capture_output=True,
                              env={**os.environ, 'A23_DATABASE_URL': url, 'PYTHONIOENCODING': 'utf-8'},
                              encoding='utf-8', timeout=30)

    def dump(self, path=None):
        with closing(sqlite3.connect((path or self.path).as_uri() + '?mode=ro', uri=True)) as conn:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            return list(conn.iterdump())

    def test_process_killed_after_alter_leaves_old_schema_recoverable(self):
        baseline = self.dump()
        # No Python cleanup or rollback handlers run after os._exit.
        script = """
import os
from sqlalchemy import event, Engine
@event.listens_for(Engine, "after_cursor_execute")
def interrupt(conn, cursor, statement, *args):
    if statement.startswith("ALTER TABLE duplicate_reviews ADD COLUMN tasks_json"):
        os._exit(82)
from backend import database
"""
        child = self.run_child('-c', script, url='sqlite:///' + self.path.as_posix())
        self.assertEqual(child.returncode, 82, child.stderr)
        self.assertEqual(self.dump(), baseline)
        database.initialize_schema(self.engine)
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql('SELECT revision,tasks_json FROM duplicate_reviews').one(),
                             (7, None))
            self.assertEqual(conn.exec_driver_sql('SELECT count(*) FROM duplicate_decisions').scalar_one(), 3)

    def cap_pages(self):
        # Force a genuine SQLITE_FULL on the next allocation in just this connection.
        with self.engine.connect() as conn:
            current = conn.exec_driver_sql('PRAGMA page_count').scalar_one()
            self.assertEqual(conn.exec_driver_sql(f'PRAGMA max_page_count={current}').scalar_one(), current)

    def test_sqlite_full_rolls_back_partial_upgrade_before_clean_retry(self):
        baseline = self.dump()
        self.cap_pages()
        with self.assertRaises(OperationalError) as raised:
            database.initialize_schema(self.engine)
        self.assertEqual(raised.exception.orig.sqlite_errorcode, sqlite3.SQLITE_FULL)
        self.assertEqual(storage_errors.storage_error(raised.exception).status_code, 507)
        self.assertEqual(self.dump(), baseline)
        self.engine.dispose()
        database.initialize_schema(self.engine)

    def test_no_upgrade_or_vacuum_without_a_durable_file_journal(self):
        baseline = self.dump()
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql('PRAGMA journal_mode=OFF').scalar(), 'off')
        with self.assertRaisesRegex(RuntimeError, 'persistent SQLite journal'):
            database.initialize_schema(self.engine)
        self.assertEqual(self.dump(), baseline)
        self.engine.dispose()
        database.initialize_schema(self.engine)
        with Session(self.engine) as db:
            self.assertEqual(db.connection().exec_driver_sql('PRAGMA journal_mode=OFF').scalar(), 'off')
            self.assertFalse(database_maintenance.health(db)['can_vacuum'])

    def test_sqlite_full_and_interrupted_writer_release_transaction_and_registration_gate(self):
        database.initialize_schema(self.engine)
        baseline = self.dump()
        self.cap_pages()
        with Session(self.engine) as db:
            for error in (None, OSError(errno.ENOSPC, 'private'), PermissionError('private'), KeyboardInterrupt()):
                def write():
                    db.execute(text("UPDATE parse_tasks SET status='bad'"))
                    if error is not None:
                        raise error
                    db.execute(text("UPDATE parse_tasks SET result_json=zeroblob(524288)"))

                with self.subTest(error=error), patch.object(database.time, 'sleep') as wait:
                    with self.assertRaises(type(error) if error else OperationalError) as failure:
                        database.write_with_retry(db, write, registering=True)
                    wait.assert_not_called()
                    if error is None:
                        self.assertEqual(failure.exception.orig.sqlite_errorcode, sqlite3.SQLITE_FULL)
                    self.assertFalse(db.in_transaction())
                    self.assertEqual(self.dump(), baseline)
                    with database_maintenance._gate(self.path, exclusive=True):
                        pass

    def test_read_only_startup_stops_with_a_bilingual_message_and_preserves_data(self):
        baseline = self.dump()
        result = self.run_child('-c', 'from backend import database',
                                url='sqlite:///' + self.path.as_uri() + '?mode=ro&uri=true')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(storage_errors.READ_ONLY, result.stderr)
        self.assertIn('只读', result.stderr)
        self.assertNotIn(self.path.name, result.stderr)
        self.assertEqual(self.dump(), baseline)

    def test_cannot_open_database_does_not_report_the_private_folder(self):
        with self.assertRaises(sqlite3.OperationalError) as raised:
            sqlite3.connect(self.root / 'private-folder' / 'missing.db')
        message = storage_errors.console_message(raised.exception)
        self.assertIn(storage_errors.UNAVAILABLE, message)
        self.assertNotIn('private-folder', message)
        self.assertIn('本地存储', message)

    def queue(self, *ids):
        database.initialize_schema(self.engine)
        factory = sessionmaker(bind=self.engine)
        self.enterContext(patch.object(database, 'SessionLocal', factory))
        self.enterContext(patch.object(database, '_local_worker', return_value=73))
        self.enterContext(patch.object(database, '_failed_workers', {}))
        self.enterContext(patch.object(database, '_retry_after', 0))
        self.enterContext(patch.object(file_storage, '_parse_queue', file_storage._ParseQueue()))
        with factory() as db:
            database.create_parse_tasks(db, [(key, key, key) for key in ids], 'queued')
        return factory

    def test_failed_start_does_not_skip_later_files_or_dispatch_failed_reader(self):
        factory = self.queue('first', 'second')
        original = database.start_queued_task
        called = []

        def start(key):
            if key == 'first':
                raise OSError(errno.ENOSPC, 'private')
            return original(key)

        def reader(key):
            called.append(key)
            with factory() as db:
                database.update_task(db, key, 'parsed', '{}', unless_cancelled=True)

        with patch.object(database, 'start_queued_task', side_effect=start):
            for key in ('first', 'second'):
                asyncio.run(file_storage._watch_parse(reader, (key,), {}, None))
        self.assertEqual(called, ['second'])
        self.assertFalse(file_storage._parse_queue.busy())
        with factory() as db:
            self.assertEqual(db.get(database.ParseTask, 'first').status, 'error')
            self.assertIn(storage_errors.FULL, db.get(database.ParseTask, 'first').result_json)
            self.assertEqual(db.get(database.ParseTask, 'second').status, 'parsed')
            self.assertEqual(db.query(database.ParseTaskOwner).count(), 0)

    def test_deferred_worker_errors_only_retry_status_and_recheck_ownership(self):
        factory = self.queue('failed', 'cancelled', 'foreign', 'completed')
        called = []

        def fail(key):
            called.append(key)
            raise PermissionError('private')

        # The same outage prevents saving the terminal state. Further calls
        # should neither hammer the writer nor dispatch another model request.
        with patch.object(database, '_save_worker_failures', side_effect=OSError(errno.ENOSPC, 'private')) as save, \
                patch.object(database, 'time') as clock:
            clock.monotonic.return_value = 100.0
            for key in ('failed', 'cancelled', 'foreign', 'completed'):
                asyncio.run(file_storage._watch_parse(fail, (key,), {}, None))
            with closing(database.get_db()) as generator:
                next(generator)
            self.assertEqual(save.call_count, 1)
        with factory() as db:
            database.cancel_parse_task(db, 'cancelled')
            database.update_task(db, 'completed', 'parsed', '{"valid":true}')
            db.get(database.ParseTaskOwner, 'foreign').worker_slot = 74
            db.commit()
        database._retry_after = 0
        with closing(database.get_db()) as generator:
            db = next(generator)
            self.assertEqual(db.get(database.ParseTask, 'failed').status, 'error')
            self.assertIn(storage_errors.READ_ONLY, db.get(database.ParseTask, 'failed').result_json)
            self.assertIsNone(db.get(database.ParseTaskOwner, 'failed'))
            self.assertEqual(db.get(database.ParseTask, 'cancelled').status, 'cancelled')
            self.assertEqual(db.get(database.ParseTask, 'completed').result_json, '{"valid":true}')
            self.assertEqual(db.get(database.ParseTask, 'foreign').status, 'processing')
            self.assertEqual(db.get(database.ParseTaskOwner, 'foreign').worker_slot, 74)
            self.assertEqual(db.connection().exec_driver_sql('PRAGMA busy_timeout').scalar_one(), 5000)
        self.assertFalse(file_storage._parse_queue.busy())
        self.assertFalse(database._failed_workers)
        self.assertEqual(called, ['failed', 'cancelled', 'foreign', 'completed'])

    def test_restore_includes_committed_wal_frames_and_excludes_uncommitted_writes(self):
        backup = self.root / '备份 100%.db'
        restored = self.root / '恢复 #1.db'
        with closing(sqlite3.connect(self.path)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ('wal',))
            writer.execute("UPDATE duplicate_reviews SET revision=11")
            writer.commit()
            self.assertGreater(Path(str(self.path) + '-wal').stat().st_size, 32)
            baseline = self.dump()
            writer.execute("DELETE FROM duplicate_decisions")
            child = self.run_child('-m', 'backend.sqlite_recovery', self.path, backup)
            self.assertEqual((child.returncode, child.stderr), (0, ''))
            self.assertEqual(self.dump(backup), baseline)
        child = self.run_child('-m', 'backend.sqlite_recovery', backup, restored)
        self.assertEqual((child.returncode, child.stderr), (0, ''))
        self.assertEqual(self.dump(restored), baseline)
        target = create_engine('sqlite:///' + restored.as_posix())
        self.addCleanup(target.dispose)
        database.initialize_schema(target)
        with target.connect() as conn:
            self.assertEqual(conn.exec_driver_sql('SELECT revision FROM duplicate_reviews').scalar_one(), 11)
        self.assertEqual(self.dump(backup), baseline)
        self.assertEqual(self.dump(), baseline)

    def test_recovery_rejects_collision_stale_sidecars_and_late_competing_copy(self):
        with self.assertRaises(FileExistsError):
            sqlite_recovery.copy_database(self.path, self.path)
        for suffix in ('-wal', '-SHM', '-journal'):
            with self.assertRaises(ValueError):
                sqlite_recovery.copy_database(self.path, str(self.path) + suffix)
        dest = self.root / 'new.db'
        for suffix in ('', '-wal', '-shm', '-journal'):
            conflict = Path(str(dest) + suffix)
            conflict.write_bytes(b'preserve')
            with self.assertRaises(FileExistsError):
                sqlite_recovery.copy_database(self.path, dest)
            self.assertEqual(conflict.read_bytes(), b'preserve')
            conflict.unlink()
        original = sqlite_recovery._copy

        def race(source, output):
            original(source, output)
            dest.write_bytes(b'preserve')

        with patch.object(sqlite_recovery, '_copy', side_effect=race), self.assertRaises(FileExistsError):
            sqlite_recovery.copy_database(self.path, dest)
        self.assertEqual(dest.read_bytes(), b'preserve')
        self.assertEqual(set(self.root.iterdir()), {self.path, dest})

    def test_failed_copy_never_publishes_a_partial_database(self):
        baseline = self.dump()
        dest = self.root / 'new.db'
        for error in (OSError(errno.ENOSPC, 'private'), PermissionError('private'), KeyboardInterrupt()):
            with patch.object(sqlite_recovery, '_progress', side_effect=error), self.assertRaises(type(error)):
                sqlite_recovery.copy_database(self.path, dest)
            self.assertEqual(set(self.root.iterdir()), {self.path})
            self.assertEqual(self.dump(), baseline)
        invalid = self.root / 'invalid.db'
        invalid.write_bytes(b'bad' * 100)
        with self.assertRaises(sqlite3.DatabaseError):
            sqlite_recovery.copy_database(invalid, dest)
        self.assertEqual(set(self.root.iterdir()), {self.path, invalid})
