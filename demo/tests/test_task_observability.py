"""Queue ranks, processing times and public failure categories on the task and history APIs."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, delete
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, file_storage, storage_cleanup
from backend.database import ParseTask, ParseTaskMetrics
from backend.parser import DocumentReadError


class TaskObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.history = self.root / "history"
        self.history.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HISTORY_FILE_DIR": str(self.history), "A23_MAX_CONCURRENT_TASKS": "1",
        }))
        engine = create_engine(f"sqlite:///{self.root / 'tasks.db'}", connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        # A database initialized before the timing table was introduced must remain usable.
        ParseTask.__table__.create(engine)
        database.Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, "SessionLocal", self.session))
        self.queue = file_storage._ParseQueue()
        self.enterContext(patch.object(file_storage, "_parse_queue", self.queue))
        self.client = self.enterContext(api_client(self.app))

    def batch(self):
        sources = []
        for task_id in ("aabbcc01", "aabbcc02"):
            name = task_id + ".txt"
            path = self.history / (task_id + "_" + name)
            path.write_bytes(b"source")
            sources.append((task_id, name, str(path)))
        with self.session() as db:
            return batch_history.register(db, sources, "pro", "", "private instructions")

    def result(self, task_id):
        return self.client.get(f"/task/{task_id}/result").raise_for_status().json()

    def detail(self, batch_id):
        return self.client.get("/batches/" + batch_id).raise_for_status().json()["tasks"]

    def test_fifo_positions_are_local_and_pending_batch_readers_have_only_a_file_number(self):
        batch = self.batch()
        with self.session() as db:
            for key in ("solo", "peer"):
                database.create_parse_tasks(db, [(key, key + ".txt", "")], "queued")

        async def scenario():
            self.assertTrue(await self.queue.acquire("occupied"))
            readers = [asyncio.create_task(self.queue.acquire(key)) for key in ("aabbcc01", "solo")]
            try:
                await asyncio.sleep(0)
                self.assertEqual(self.queue.waiting_ids(), ("aabbcc01", "solo"))
                first, second = self.detail(batch)
                self.assertEqual((first["queue_scope"], first["queue_position"]), ("process", 1))
                self.assertEqual(self.result("aabbcc01")["queue_position"], 1)
                self.assertEqual(self.result("solo")["queue_position"], 2)
                for pending in (second, self.result("aabbcc02")):
                    self.assertEqual((pending["queue_scope"], pending["batch_position"]), ("batch", 2))
                    self.assertNotIn("queue_position", pending)
                    self.assertNotIn("elapsed_seconds", pending)
                peer = self.result("peer")
                self.assertEqual(peer["queue_scope"], "unknown")
                self.assertNotIn("queue_position", peer)
                page = self.client.get("/batches").json()["batches"]
                self.assertEqual(page[0]["tasks"], [first, second])

                # Cancellation is already committed, but the waiting loop has not yet woken.
                self.client.post("/task/aabbcc01/cancel?queued_only=true").raise_for_status()
                self.assertEqual(self.result("solo")["queue_position"], 1)
                stopped = self.result("aabbcc01")
                self.assertEqual(stopped["error_category"], "cancelled")
                self.assertNotIn("queue_position", stopped)
                self.assertNotIn("elapsed_seconds", stopped)
            finally:
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
                self.queue.release()

        asyncio.run(scenario())
        self.assertEqual(self.queue.waiting_ids(), ())

    def test_elapsed_time_excludes_waiting_survives_manual_edits_and_does_not_change_raw_rows(self):
        batch = self.batch()
        started = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=3)
        with self.session() as db:
            db.get(ParseTask, "aabbcc01").created_at = started - timedelta(days=2)
            db.commit()
        with patch.object(database, "_naive_utc_now", return_value=started):
            self.assertTrue(database.start_queued_task("aabbcc01"))
        running = self.result("aabbcc01")
        self.assertEqual(running["status"], "processing")
        self.assertGreaterEqual(running["elapsed_seconds"], 3)
        self.assertNotIn("queue_position", running)
        raw = json.dumps({"mode": "rows", "rows": [{"elapsed_seconds": "source label", "City": "North"}]})
        with self.session() as db:
            with patch.object(database, "_naive_utc_now", return_value=started + timedelta(seconds=4.125)):
                self.assertTrue(database.update_task(db, "aabbcc01", "parsed", raw, unless_cancelled=True))
            self.assertTrue(database.update_task(db, "aabbcc01", "completed", raw))
        finished = self.result("aabbcc01")
        self.assertEqual(finished["elapsed_seconds"], 4.125)
        self.assertEqual(finished["rows"], json.loads(raw)["rows"])
        self.assertEqual(self.detail(batch)[0]["elapsed_seconds"], 4.125)
        self.assertNotIn("error_category", finished)
        with self.session() as db:
            self.assertEqual(db.get(ParseTask, "aabbcc01").result_json, raw)

    def test_failure_and_retry_keep_the_original_batch_slot_and_distinct_clocks(self):
        batch = self.batch()
        self.assertTrue(database.start_queued_task("aabbcc02"))
        with self.session() as db:
            error = json.dumps({"error": "Model request failed", "error_category": "rate_limit"})
            database.update_task(db, "aabbcc02", "error", error, unless_cancelled=True)
        old = self.result("aabbcc02")
        self.assertEqual(old["error_category"], "rate_limit")
        self.assertGreaterEqual(old["elapsed_seconds"], 0)
        self.assertEqual(self.detail(batch)[1]["error_category"], "rate_limit")
        with self.session() as db:
            with batch_history.prepare_retry(db, batch, "aabbcc02", "", None) as retry:
                replacement = retry[0][0][0]
        self.assertNotEqual(replacement, "aabbcc02")
        for new in (self.result(replacement), self.detail(batch)[1]):
            self.assertEqual((new["batch_position"], new["queue_scope"]), (2, "batch"))
            self.assertNotIn("elapsed_seconds", new)
            self.assertNotIn("error_category", new)
        self.assertEqual(self.result("aabbcc02"), old)

    def test_late_worker_cannot_overwrite_stop_categories_or_finished_time(self):
        batch = self.batch()
        for key, status, category in (("aabbcc01", "timed_out", "timeout"), ("aabbcc02", "cancelled", "cancelled")):
            self.assertTrue(database.start_queued_task(key))
            with self.session() as db:
                if status == "cancelled":
                    self.assertEqual(database.cancel_parse_task(db, key), ("cancelled", True))
                else:
                    database.update_task(db, key, status, '{"error":"timeout"}', unless_cancelled=True)
                stopped = db.get(ParseTaskMetrics, key).finished_at
                self.assertIsNotNone(stopped)
                self.assertFalse(database.update_task(db, key, "parsed", '{"rows":[]}', unless_cancelled=True))
                self.assertEqual(db.get(ParseTaskMetrics, key).finished_at, stopped)
            result = self.result(key)
            self.assertEqual((result["status"], result["error_category"]), (status, category))
            self.assertGreaterEqual(result["elapsed_seconds"], 0)
        self.assertEqual([row["error_category"] for row in self.detail(batch)], ["timeout", "cancelled"])

    def test_legacy_history_does_not_transfer_result_bodies_or_estimate_unknown_timings(self):
        batch = self.batch()
        with self.session() as db:
            db.execute(delete(ParseTaskMetrics))
            good = db.get(ParseTask, "aabbcc01")
            good.status = "parsed"
            good.result_json = json.dumps({"rows": [{"private": "x" * 100000}]})
            failed = db.get(ParseTask, "aabbcc02")
            failed.status = "error"
            failed.result_json = json.dumps({"error": "Model service request failed (HTTP 429).",
                                             "raw_preview": "private preview"})
            db.commit()
            bounded = batch_history._tasks(db, ["aabbcc01", "aabbcc02"], observe=True)
            self.assertIsNone(bounded["aabbcc01"].legacy_error)
            self.assertNotIn("result_json", bounded["aabbcc01"]._mapping)
            self.assertLessEqual(len(bounded["aabbcc02"].legacy_error), 2048)
        detail = self.detail(batch)
        self.assertNotIn("private", str(detail))
        self.assertNotIn("elapsed_seconds", str(detail))
        self.assertEqual(detail[1]["error_category"], "rate_limit")
        result = self.result("aabbcc02")
        self.assertNotIn("private", str(result))
        self.assertEqual(result["error_category"], "rate_limit")

    def test_classifier_restricts_provider_and_legacy_categories(self):
        explicit = RuntimeError("private provider details")
        explicit.category = "network"
        cases = [
            (explicit, "network"), ("The model service request failed.", "network"),
            ("Model service request failed (HTTP 500).", "model"),
            ("Model service request failed (HTTP 429).", "rate_limit"),
            ("The model service request timed out.", "timeout"), ("Model request timed out for chunk 1.", "timeout"),
            (DocumentReadError("No readable source rows"), "file_format"),
            (DocumentReadError("The selected worksheet was not found in the Excel template."), "template_mismatch"),
            ({"error_category": ["private"]}, "unknown"), ("{damaged", "unknown"),
        ]
        for value, expected in cases:
            with self.subTest(category=expected):
                self.assertEqual(file_storage.classify_error(value), expected)
        self.assertEqual(file_storage.classify_error(explicit, "interrupted"), "interrupted")
