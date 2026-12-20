"""Local SQLite lifecycle tests. Synthetic IDs and timestamps, no document imports."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from backend import database, duplicate_retention as retention
from backend.database import (BatchResult, DuplicateDecision as Marker, DuplicateReview as Review,
                              ParseBatch, ParseTask, ParseTaskOwner, ResultRevision, TaskModelUsage)


class DuplicateRetentionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import docx_backend
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.summaries = self.root / '旧汇总'
        self.enterContext(patch.object(docx_backend, 'docx_BATCH_SUMMARY_DIR', self.summaries))
        self.now = datetime(2026, 6, 1, 12)
        self.enterContext(patch.object(database, '_naive_utc_now', return_value=self.now))
        self.engine = create_engine(f'sqlite:///{self.root / "review.db"}')
        self.addCleanup(self.engine.dispose)
        with self.engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        database.initialize_schema(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        self.enterContext(patch.object(database, 'SessionLocal', self.factory))
        with self.factory.begin() as db:
            db.add_all(ParseTask(task_id=key, status='parsed') for key in ('one', 'two'))
            db.add(ResultRevision(task_id='one', version=3, original_json='{}', metadata_json='{}'))
        self.entry('head', version=3, days=None)

    def entry(self, snapshot, *, days=91, version=1, fields=('business',), updated=None):
        meta = retention.metadata((('one', version), ('two', 0)), fields)
        if days is not None:
            meta['superseded_at'] = self.now - timedelta(days=days)
        with self.factory.begin() as db:
            db.add(Review(snapshot=snapshot, revision=7, **meta,
                          updated_at=updated or self.now - timedelta(days=180)))
            db.add(Marker(snapshot=snapshot, group_number=0, member=1, status='ignore'))

    def remaining(self, *keys):
        with self.factory() as db:
            for table in (Review, Marker):
                self.assertEqual(set(db.scalars(select(table.snapshot))), {'head', *keys})
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_setting_boundaries_and_age_measured_from_replacement_and_edit(self):
        for value, expected in [('30', 30), ('3650', 3650), ('0', 90), ('29', 90), ('3651', 90),
                                ('', 90), ('30.5', 90), ('-1', 90), ('1' * 5000, 90)]:
            with patch.dict(os.environ, A23_DUPLICATE_RETENTION_DAYS=value):
                self.assertEqual(retention.retention_days(), expected)
        self.entry('expired')
        self.entry('exact', days=90)
        self.entry('recent', days=29)
        self.entry('edited', updated=self.now)
        self.assertEqual(retention.maintain(), 1)
        self.remaining('exact', 'recent', 'edited')
        with patch.dict(os.environ, A23_DUPLICATE_RETENTION_DAYS='30'):
            self.assertEqual(retention.maintain(), 1)
        self.remaining('recent', 'edited')

    def test_protect_batch_jobs_retry_ancestors_and_legacy_summaries(self):
        self.entry('old')
        with self.factory.begin() as db:
            db.add(ParseBatch(batch_id='batch', jobs_json='[{"task_id":"new","source_id":"two"}]',
                              mode='pro', template_name=''))
        self.assertEqual(retention.maintain(), 0)
        with self.factory.begin() as db:
            db.get(ParseBatch, 'batch').jobs_json = '[{"task_id":"new"}]'
            db.add(TaskModelUsage(task_id='one', batch_id='batch'))
        self.assertEqual(retention.maintain(), 0)
        with self.factory.begin() as db:
            db.get(ParseBatch, 'batch').mode = 'removed'
            db.add(BatchResult(batch_id='batch', task_ids_json='["new"]'))
        self.assertEqual(retention.maintain(), 0)
        with self.factory.begin() as db:
            db.execute(delete(BatchResult))
            db.add(BatchResult(batch_id='legacy', task_ids_json='{"task_ids":["two"]}'))
        self.assertEqual(retention.maintain(), 0)
        with self.factory.begin() as db:
            db.get(BatchResult, 'legacy').task_ids_json = 'damaged'
        self.assertEqual(retention.maintain(), 0)
        self.summaries.mkdir()
        summary = self.summaries / '档案 #1.json'
        summary.write_text('{"jobs":[{"task_id":"one"}]}', encoding='utf-8')
        with self.factory.begin() as db:
            db.execute(delete(BatchResult))
        self.assertEqual(retention.maintain(), 0)
        self.remaining('old')
        summary.write_text('{"jobs":[{"task_id":"other"}]}', encoding='utf-8')
        self.assertEqual(retention.maintain(), 1)
        self.remaining()

    def test_unverifiable_versions_metadata_and_other_field_combinations_are_preserved(self):
        self.entry('old')
        self.entry('legacy')
        self.entry('broken')
        self.entry('same', version=3)
        self.entry('newer', version=4)
        self.entry('different', fields=('other',))
        self.entry('order')
        with self.factory.begin() as db:
            db.get(Review, 'legacy').selection_hash = None
            db.get(Review, 'broken').tasks_json = '{"broken":null}'
            db.get(Review, 'order').tasks_json = json.dumps([['two', 0], ['one', 1]])
            db.get(ResultRevision, 'one').version = 2
        self.assertEqual(retention.maintain(), 0)
        with self.factory.begin() as db:
            db.get(ResultRevision, 'one').version = 3
            db.add(ParseTaskOwner(task_id='one', worker_slot=17))
        self.assertEqual(retention.maintain(), 0)
        with self.factory.begin() as db:
            db.execute(delete(ParseTaskOwner))
            db.get(ParseTask, 'two').status = 'queued'
        self.assertEqual(retention.maintain(), 0)
        with self.factory.begin() as db:
            db.get(ParseTask, 'two').status = 'completed'
        self.assertEqual(retention.maintain(), 1)
        self.remaining('legacy', 'broken', 'same', 'newer', 'different', 'order')

    def test_batch_added_between_read_and_delete_is_rechecked_after_snapshot_retry(self):
        self.entry('old')
        check = retention._protected
        attempts = []

        def concurrent(db, keys):
            result = check(db, keys)
            if not attempts:
                with self.factory.begin() as writer:
                    writer.add(ParseBatch(batch_id='new', mode='pro', template_name='',
                                          jobs_json='[{"task_id":"two"}]'))
            attempts.append(result)
            return result
        with patch.object(retention, '_protected', concurrent):
            self.assertEqual(retention.maintain(), 0)
        self.assertEqual(attempts, [set(), {'two'}])
        self.remaining('old')

    def test_cursor_passes_ineligible_pages_and_respects_deletion_cap(self):
        self.entry('a', version=3)
        self.entry('b', version=3)
        for name in ('c', 'd', 'e', 'f'):
            self.entry(name)
        with patch.object(retention, '_PAGE', 2), patch.object(retention, '_DELETE_LIMIT', 3):
            self.assertEqual(retention.maintain(), 3)
            self.remaining('a', 'b', 'f')
            self.assertEqual(retention.maintain(), 1)
            self.assertEqual(retention.maintain(), 0)
        self.remaining('a', 'b')

    def test_failed_counter_delete_rolls_back_member_deletion_and_can_retry(self):
        self.entry('old')
        with self.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER block BEFORE DELETE ON duplicate_reviews "
                                 "BEGIN SELECT RAISE(ABORT, 'private details'); END")
        with self.factory() as db, self.assertRaises(IntegrityError):
            retention.prune(db)
        self.remaining('old')
        with self.assertLogs(retention.__name__, level='WARNING') as caught:
            self.assertIsNone(retention.maintain())
        self.assertNotIn('private details', str(caught.output))
        with self.engine.begin() as conn:
            conn.exec_driver_sql('DROP TRIGGER block')
        self.assertEqual(retention.maintain(), 1)
        self.remaining()
