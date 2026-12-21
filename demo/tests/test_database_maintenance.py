"""Only isolated databases under the test workspace are compacted."""
import asyncio
import errno
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import (batch_history, database, database_maintenance as maintenance, file_storage,
                     storage_cleanup, storage_errors)
from backend.database import ParseTask, ParseTaskOwner, StorageCleanupAudit


class DatabaseMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = self.root / 'private-test.db'
        self.history = self.root / 'files'
        self.history.mkdir()
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.history)}))
        self.engine = create_engine(f'sqlite:///{self.path}', connect_args={'check_same_thread': False, 'timeout': 5})
        self.addCleanup(self.engine.dispose)
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql('PRAGMA journal_mode=WAL').scalar(), 'wal')
        database.initialize_schema(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        self.enterContext(patch.object(database, '_local_worker', return_value=7))
        self.client = self.enterContext(api_client(self.app))

    def preview(self):
        response = self.client.get('/storage/preview').raise_for_status()
        self.assertNotIn('private-test', response.text)
        return response.json()

    def test_authenticated_compaction_reclaims_pages_and_preserves_results_and_files(self):
        with api_client(self.app, authenticated=False) as public:
            self.assertEqual(public.post('/storage/vacuum').status_code, 401)
        self.assertEqual(self.client.post('/storage/vacuum?path=unexpected').status_code, 400)
        self.assertEqual(self.client.post('/storage/vacuum', json={'file': 'private-test.db'}).status_code, 400)
        source = self.history / 'manual.txt'
        source.write_bytes(b'unchanged')
        with self.factory() as db:
            db.add(ParseTask(task_id='keep', file_name='file', status='parsed', result_json='{"private":true}'))
            db.commit()
        with self.engine.begin() as conn:
            conn.exec_driver_sql('CREATE TABLE scratch (payload BLOB)')
            conn.exec_driver_sql('INSERT INTO scratch VALUES (zeroblob(1048576))')
            conn.exec_driver_sql('DROP TABLE scratch')
        before = self.preview()
        health = before['database_health']
        self.assertTrue(health['supported'] and health['can_vacuum'])
        self.assertIsNone(health['reason'])
        self.assertGreater(health['freelist_count'], 0)
        self.assertEqual(health['reclaimable_bytes'], health['page_size'] * health['freelist_count'])
        operations = []

        def track(connection, cursor, statement, parameters, context, many):
            if statement in ('VACUUM main', 'PRAGMA main.wal_checkpoint(TRUNCATE)', 'PRAGMA shrink_memory'):
                operations.append(statement)

        event.listen(self.engine, 'after_cursor_execute', track)
        try:
            response = self.client.post('/storage/vacuum').raise_for_status()
        finally:
            event.remove(self.engine, 'after_cursor_execute', track)
        self.assertEqual(operations, ['VACUUM main', 'PRAGMA main.wal_checkpoint(TRUNCATE)',
                                      'PRAGMA shrink_memory', 'PRAGMA shrink_memory'])
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertNotIn('private', response.text)
        after = response.json()
        self.assertNotEqual(before['token'], after['token'])
        stats = after['vacuum']
        self.assertGreater(stats['reclaimed_bytes'], 0)
        self.assertEqual(stats['before_bytes'], health['page_size'] * health['page_count'])
        self.assertEqual(stats['reclaimed_bytes'], stats['before_bytes'] - stats['after_bytes'])
        self.assertEqual(after['database_health']['freelist_count'], 0)
        self.assertTrue(after['database_health']['can_vacuum'])
        audit = after['recent_cleanups'][0]
        self.assertEqual(audit['action'], 'vacuum')
        self.assertEqual(audit['bytes'], stats['reclaimed_bytes'])
        self.assertEqual(audit['failed'] + audit['skipped'] + audit['deleted'], 0)
        self.assertEqual(source.read_bytes(), b'unchanged')
        with self.factory() as db:
            self.assertIn(Path(str(self.path) + '-maintenance.lock'), storage_cleanup.database_files(db))
            self.assertEqual(db.get(ParseTask, 'keep').result_json, '{"private":true}')
            self.assertEqual(db.connection().exec_driver_sql('PRAGMA integrity_check').scalar(), 'ok')
            self.assertEqual(db.connection().exec_driver_sql('PRAGMA busy_timeout').scalar(), 5000)

    def test_preview_memory_hint_failure_preserves_committed_vacuum_and_audit(self):
        hints = []

        def fail_second_hint(connection, cursor, statement, parameters, context, many):
            if statement == 'PRAGMA shrink_memory':
                hints.append(statement)
                if len(hints) == 2:
                    raise SQLAlchemyError('hint unavailable')

        event.listen(self.engine, 'before_cursor_execute', fail_second_hint)
        try:
            result = self.client.post('/storage/vacuum').raise_for_status().json()
        finally:
            event.remove(self.engine, 'before_cursor_execute', fail_second_hint)
        self.assertEqual(len(hints), 2)
        self.assertTrue(result['token'])
        self.assertEqual(result['recent_cleanups'][0]['failed'], 0)
        self.assertEqual(self.preview()['recent_cleanups'], result['recent_cleanups'])

    def test_queued_processing_and_owner_only_each_block_maintenance(self):
        for blocker in ('queued', 'processing', 'owner'):
            with self.subTest(blocker=blocker), self.factory() as db:
                db.add(ParseTaskOwner(task_id='orphan', worker_slot=0) if blocker == 'owner'
                       else ParseTask(task_id=blocker, status=blocker))
                db.commit()
                health = self.preview()['database_health']
                self.assertFalse(health['can_vacuum'])
                self.assertEqual(health['reason'], 'active')
                with patch.object(maintenance, '_compact') as compact:
                    response = self.client.post('/storage/vacuum')
                    compact.assert_not_called()
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['detail'], maintenance._ACTIVE)
                self.assertEqual(self.preview()['recent_cleanups'][0]['skipped'], 1)
                db.execute(delete(ParseTask))
                db.execute(delete(ParseTaskOwner))
                db.commit()

    def test_cancelled_reader_blocks_vacuum_until_its_actual_exit(self):
        queue = file_storage._ParseQueue()
        self.enterContext(patch.object(file_storage, '_parse_queue', queue))
        started, release = threading.Event(), threading.Event()
        with self.factory() as db:
            database.create_parse_tasks(db, [('late', 'sample.txt', 'unused')], 'queued')

        def delayed_reader(task_id):
            started.set()
            release.wait(10)

        async def run():
            watch = asyncio.create_task(file_storage._watch_parse(delayed_reader, ('late',), {}, None))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                with self.factory() as db:
                    self.assertEqual(database.cancel_parse_task(db, 'late'), ('cancelled', True))
                    self.assertIsNone(db.get(ParseTaskOwner, 'late'))
                await asyncio.wait_for(watch, 3)
                self.assertEqual(self.preview()['database_health']['reason'], 'active')
                with self.assertRaises(BlockingIOError), maintenance._gate(self.path, exclusive=True):
                    self.fail('Reader released its shared maintenance lock too early')
                with patch.object(maintenance, '_compact') as compact:
                    self.assertEqual(self.client.post('/storage/vacuum').status_code, 409)
                    compact.assert_not_called()
            finally:
                release.set()
                await watch
                for _ in range(100):
                    if not queue.has_running_tasks():
                        break
                    await asyncio.sleep(0.01)

        asyncio.run(run())
        self.assertFalse(queue.has_running_tasks())
        self.client.post('/storage/vacuum').raise_for_status()

    def test_vacuum_blocks_new_upload_submission_batch_retry_and_other_process(self):
        sources = []
        for key in ('aabbcc01', 'aabbcc02', 'aabbcc03'):
            path = self.history / (key + '_sample.txt')
            path.write_bytes(b'source')
            sources.append((key, 'sample.txt', str(path)))
        with self.factory() as db:
            batch = batch_history.register(db, sources[:2], 'pro', '', 'private')
            for key, *_ in sources[:2]:
                database.update_task(db, key, 'error', '{"error":"example"}')
            database.create_parse_tasks(db, sources[2:], 'uploaded')
        original = maintenance._compact

        def while_exclusive(connection):
            # This is the gap after the final idle check and the mandatory
            # commit, when SQLite itself is not holding any write lock.
            self.assertEqual(self.preview()['database_health']['reason'], 'busy')
            self.assertEqual(self.client.post('/storage/vacuum').status_code, 409)
            single = self.client.post('/llm/parse', data={'task_id': 'aabbcc03', 'user_requirement': 'test'})
            self.assertEqual(single.status_code, 409, single.text)
            retry = self.client.post('/batches/' + batch + '/retry', data={'task_ids': 'aabbcc01'})
            self.assertEqual(retry.status_code, 409, retry.text)
            files = [('files', ('one.txt', b'first')), ('files', ('two.txt', b'second'))]
            response = self.client.post('/llm/parse/batch', files=files)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(len(list(self.history.iterdir())), 3)
            script = '''
                from backend import database
                from fastapi import HTTPException
                with database.SessionLocal() as db:
                    try:
                        database.create_parse_tasks(db, [('foreign', 'file.txt', 'unused')], 'queued')
                    except HTTPException as exc:
                        print(exc.status_code)
            '''
            child = subprocess.run([sys.executable, '-B', '-W', 'default', '-c', textwrap.dedent(script)],
                                   cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                                   env={**os.environ, 'A23_DATABASE_URL': f'sqlite:///{self.path}'},
                                   timeout=15, check=True)
            self.assertEqual(child.stdout.strip(), '409')
            original(connection)

        with self.factory() as db, patch.object(maintenance, '_compact', side_effect=while_exclusive):
            maintenance.vacuum(db)
            self.assertEqual(db.get(ParseTask, 'aabbcc03').status, 'uploaded')
            self.assertEqual(set(db.scalars(select(ParseTask.task_id))), {key for key, *_ in sources})
            self.assertEqual(json.loads(db.get(database.ParseBatch, batch).jobs_json)[0]['task_id'], 'aabbcc01')
            self.assertTrue(database.update_task(db, 'aabbcc03', 'queued', only_uploaded=True))

    def test_uncommitted_registration_holds_gate_until_root_commit_or_rollback(self):
        with self.factory() as first, self.factory() as second:
            maintenance.reserve_registration(first)
            with first.begin_nested():
                maintenance.reserve_registration(first)
            maintenance.reserve_registration(second)
            first.commit()
            with self.assertRaises(HTTPException) as blocked:
                maintenance.vacuum(first)
            self.assertEqual(blocked.exception.status_code, 409)
            self.assertEqual(self.preview()['recent_cleanups'][0]['skipped'], 1)
            second.rollback()
            self.client.post('/storage/vacuum', json={}).raise_for_status()

    def test_task_committed_between_idle_check_and_exclusive_lock_wins(self):
        active = maintenance._active
        first = True

        def register_after_check(connection):
            nonlocal first
            answer = active(connection)
            if first:
                first = False
                self.assertFalse(answer)
                with self.factory() as db:
                    database.create_parse_tasks(db, [('fresh', 'item.txt', 'unused')], 'queued')
            return answer

        with patch.object(maintenance, '_active', side_effect=register_after_check), \
                patch.object(maintenance, '_compact') as compact:
            response = self.client.post('/storage/vacuum')
            compact.assert_not_called()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['detail'], maintenance._ACTIVE)
        self.assertEqual(self.preview()['recent_cleanups'][0]['skipped'], 1)
        with self.factory() as db:
            self.assertEqual(db.get(ParseTask, 'fresh').status, 'queued')

    def test_unsafe_lock_location_disables_maintenance_without_touching_it(self):
        sidecar = Path(str(self.path) + '-maintenance.lock')
        sidecar.mkdir()
        sentinel = sidecar / 'do-not-touch'
        sentinel.write_bytes(b'unchanged')
        health = self.preview()['database_health']
        self.assertFalse(health['can_vacuum'])
        self.assertEqual(health['reason'], 'unavailable')
        with patch.object(maintenance, '_compact') as compact:
            response = self.client.post('/storage/vacuum')
            compact.assert_not_called()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private-test', response.text)
        self.assertEqual(self.preview()['recent_cleanups'][0]['failed'], 1)
        self.assertEqual(sentinel.read_bytes(), b'unchanged')

    def test_failure_is_audited_without_paths_and_an_unwritable_audit_prevents_vacuum(self):
        with patch.object(maintenance, '_compact', side_effect=sqlite3.OperationalError(str(self.path))):
            response = self.client.post('/storage/vacuum')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['detail'], maintenance._FAILED)
        self.assertNotIn('private-test', response.text)
        self.assertEqual(self.preview()['recent_cleanups'][0]['failed'], 1)
        with self.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER deny BEFORE INSERT ON storage_cleanup_audit "
                                 "BEGIN SELECT RAISE(FAIL, 'private-test'); END")
        with patch.object(maintenance, '_compact') as compact:
            response = self.client.post('/storage/vacuum')
            compact.assert_not_called()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private-test', response.text)

    def test_read_only_gate_and_failed_vacuum_preserve_rows_and_release_locks(self):
        with self.factory() as db:
            db.add(ParseTask(task_id='saved', file_name='item', status='parsed', result_json='{"saved":true}'))
            db.commit()
        with self.engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA query_only=ON')
        try:
            with patch.object(maintenance, '_compact') as compact:
                response = self.client.post('/storage/vacuum')
                self.assertEqual((response.status_code, response.json()['detail']), (503, storage_errors.READ_ONLY))
                compact.assert_not_called()
        finally:
            with self.engine.connect() as conn:
                conn.exec_driver_sql('PRAGMA query_only=OFF')
        for exc, status, detail in ((OSError(errno.ENOSPC, str(self.path)), 507, storage_errors.FULL),
                                    (PermissionError(str(self.path)), 503, storage_errors.READ_ONLY)):
            with self.subTest(exc=exc), patch.object(maintenance, '_compact', side_effect=exc):
                response = self.client.post('/storage/vacuum')
                self.assertEqual((response.status_code, response.json()['detail']), (status, detail))
                self.assertNotIn('private-test', response.text)
                self.assertEqual(self.preview()['recent_cleanups'][0]['failed'], 1)
            with self.factory() as db, maintenance._gate(self.path, exclusive=True):
                self.assertEqual(db.get(ParseTask, 'saved').result_json, '{"saved":true}')
                self.assertEqual(db.connection().exec_driver_sql('PRAGMA integrity_check').scalar_one(), 'ok')
                self.assertEqual(db.connection().exec_driver_sql('PRAGMA busy_timeout').scalar_one(), 5000)
        self.client.post('/storage/vacuum').raise_for_status()

    def test_audit_out_of_space_blocks_compaction_even_when_error_audit_also_fails(self):
        with patch.object(maintenance, '_audit', side_effect=OSError(errno.ENOSPC, str(self.path))), \
                patch.object(maintenance, '_compact') as compact:
            response = self.client.post('/storage/vacuum')
            self.assertEqual((response.status_code, response.json()['detail']), (507, storage_errors.FULL))
            compact.assert_not_called()
        self.client.post('/storage/vacuum').raise_for_status()

    def test_busy_writer_is_bounded_and_unsupported_database_skips_vacuum(self):
        with self.engine.connect() as writer:
            writer.exec_driver_sql('BEGIN IMMEDIATE')
            started = time.monotonic()
            response = self.client.post('/storage/vacuum')
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()['detail'], maintenance._BUSY)
        memory = create_engine('sqlite:///:memory:')
        self.addCleanup(memory.dispose)
        database.Base.metadata.create_all(memory)
        with sessionmaker(bind=memory)() as db, patch.object(maintenance, '_compact') as compact:
            health = maintenance.health(db)
            self.assertEqual(health['reason'], 'unsupported')
            self.assertFalse(health['supported'] or health['can_vacuum'])
            with self.assertRaises(HTTPException) as unsupported:
                maintenance.vacuum(db)
            self.assertEqual(unsupported.exception.status_code, 409)
            compact.assert_not_called()
            self.assertEqual(db.scalar(select(StorageCleanupAudit.skipped)), 1)
