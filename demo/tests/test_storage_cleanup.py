"""Only confirmed, unchanged, unreferenced application artifacts may expire."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import quote

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, storage_cleanup as cleanup
from backend.database import BatchResult, ParseBatch, ParseTask, ParseTaskOwner


class StorageCleanupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        from backend.embedded import docx_backend

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.history = self.root / "history"
        self.history.mkdir()
        self.legacy = self.root / "batch_summaries"
        self.legacy.mkdir()
        self.enterContext(patch.object(docx_backend, "docx_BATCH_SUMMARY_DIR", self.legacy))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.history)}))
        engine = create_engine(f"sqlite:///{self.root / 'isolated.db'}", connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        database.Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine)
        self.db = self.enterContext(factory())
        self.enterContext(patch.object(cleanup, "SessionLocal", factory))
        self.enterContext(patch.object(cleanup, "_previews", {}))

    def file(self, name, days=32, directory=None):
        path = (directory or self.history) / name
        path.write_bytes(b"item")
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))
        return path

    def task(self, task_id, status, path=None):
        path = path or self.file(f"{task_id}_report.txt")
        self.db.add(ParseTask(task_id=task_id, file_path=str(path), file_name="report.txt", status=status))
        return path

    def test_usage_only_lists_expired_managed_files_in_the_two_controlled_locations(self):
        old = [
            self.file("12345678_old.txt"), self.file("Smart_Extraction_Results_deadbeef.xlsx"),
            self.file("batch_template_1234abcd_sample.xlsx", 2), self.file(".word-abcd0123", 2),
            self.file("a23_learning_az09cd_1.docx", 2, cleanup.temp_dir()),
        ]
        keep = [
            self.file("00112233_today.txt", 28), self.file("template_11111111_22222222_doc.docx", 0),
            self.file("Edited_报表_abcdabcd.docx", 2), self.file("private.xlsx"),
            self.file("batch_template_unknown.xlsx"), self.file("private_raw_llm.txt"),
            self.file("a23_learning_az09cd_1.docx", 2, self.root),
            self.file("manual.docx", 32, cleanup.temp_dir()),
        ]
        preview = cleanup.preview(self.db)
        self.assertEqual(preview["usage"], {
            "uploads": {"count": 2, "bytes": 8}, "history": {"count": 2, "bytes": 8},
            "temporary": {"count": 4, "bytes": 16}, "other": {"count": 4, "bytes": 16},
        })
        self.assertEqual({entry["name"] for entry in preview["candidates"]}, {path.name for path in old})
        self.assertNotIn("private", str(preview))
        self.assertNotIn(str(self.root), str(preview))
        self.assertEqual((preview["count"], preview["bytes"]), (5, 20))
        self.assertEqual(cleanup.cleanup(self.db, preview["token"]),
                         {"deleted": 5, "bytes": 20, "skipped": 0, "failed": 0})
        self.assertTrue(all(path.exists() for path in keep))
        self.assertFalse(any(path.exists() for path in old))

    def test_replacement_same_size_time_late_references_and_unpreviewed_files_are_kept(self):
        changed = self.file("12345678_old.txt")
        replaced = self.file("12345679_old.txt")
        linked = self.file("Batch_Export_1234abcd.docx")
        gone = self.file("Combined_Results_001122334455_sample.xlsx")
        allowed = self.file("Edited_Report_abcdef12.docx")
        preview = cleanup.preview(self.db)
        self.assertEqual(preview["count"], 5)
        changed.write_bytes(b"new version")
        swap = self.file("replacement.txt")
        os.utime(swap, ns=(replaced.stat().st_atime_ns, replaced.stat().st_mtime_ns))
        os.replace(swap, replaced)
        gone.unlink()
        latest = self.file("Batch_Export_01234567.xlsx")
        self.db.add(BatchResult(batch_id="new", task_ids_json="[]", result_json=json.dumps({
            "saved": [{"download_url": f"/download/{linked.name}?format=docx"}]})))
        self.db.commit()
        self.assertEqual(cleanup.cleanup(self.db, preview["token"]),
                         {"deleted": 1, "bytes": 4, "skipped": 4, "failed": 0})
        self.assertFalse(allowed.exists())
        self.assertTrue(all(path.exists() for path in (changed, replaced, linked, latest)))
        with self.assertRaises(HTTPException) as replay:
            cleanup.cleanup(self.db, preview["token"])
        self.assertEqual(replay.exception.status_code, 409)

    def test_active_tasks_templates_failed_retries_and_legacy_paths_survive_all_deletion_routes(self):
        original = self.task("aa223344", "parsed")
        self.task("bb223344", "completed", original)
        failed = self.task("cc223344", "interrupted")
        running = self.task("dd223344", "processing")
        waiting = self.task("ee223344", "uploaded")
        legacy = self.task("ff223344", "parsed")
        self.db.add(ParseBatch(batch_id="active", mode="pro", template_name="",
                               jobs_json='[{"task_id":"bb223344","source_id":"aa223344"}]'))
        self.db.add(BatchResult(batch_id="old", task_ids_json='["ff223344"]', result_json="damaged"))
        self.db.commit()
        output = self.file("Smart_Extraction_Results_aa223344.xlsx")
        template = self.file("batch_template_aabbccdd_template.pdf")
        for path in (original, failed, running, legacy, template, output):
            with self.assertRaises(HTTPException) as busy:
                cleanup.delete_history(self.db, path.name)
            self.assertEqual(busy.exception.status_code, 409)
        self.assertEqual(cleanup.preview(self.db)["count"], 0)
        self.assertEqual(cleanup.delete_history(self.db)["deleted"], 0)
        self.assertEqual(cleanup.retain_success(self.db)["deleted"], [])
        self.assertEqual(cleanup.release_source("aa223344", str(original))["deleted"], [])
        self.assertEqual(cleanup.release_source("ff223344", str(legacy))["deleted"], [])
        self.assertTrue(all(path.exists() for path in (original, failed, running, waiting, legacy, template, output)))
        self.assertEqual(cleanup.delete_history(self.db, waiting.name)["deleted"], 1)

    def test_legacy_json_summary_protects_indirect_retries_and_damaged_indexes_fail_closed(self):
        original = self.task("a1111111", "parsed")
        self.task("b1111111", "completed", original)
        self.db.commit()
        export = self.file("Edited_中文_22334455.docx")
        other = self.file("Batch_Export_22334456.docx")
        index = self.legacy / "legacy.json"
        index.write_text(json.dumps({"task_ids": ["b1111111"], "result": {"path": "test_files\\" + export.name}}))
        self.assertEqual(cleanup.release_source("a1111111", str(original))["deleted"], [])
        plan = cleanup.preview(self.db)
        self.assertEqual([item["name"] for item in plan["candidates"]], [other.name])
        index.write_text("{truncated", encoding="utf-8")
        self.assertEqual(cleanup.cleanup(self.db, plan["token"])["skipped"], 1)
        self.assertEqual(cleanup.preview(self.db)["count"], 0)
        index.write_text('{"task_ids":[null]}', encoding="utf-8")
        self.assertEqual(cleanup.preview(self.db)["count"], 0)
        index.unlink()
        self.db.add(ParseBatch(batch_id="broken", jobs_json='[{"task_id":', mode="pro", template_name=""))
        self.db.commit()
        self.assertEqual(cleanup.preview(self.db)["count"], 0)
        self.assertTrue(all(path.exists() for path in (original, export, other)))

    def test_template_selected_from_history_is_protected_even_after_preview(self):
        template = self.file("Edited_Detail_10203040.xlsx")
        plan = cleanup.preview(self.db)
        self.assertEqual(plan["count"], 1)
        self.db.add(ParseBatch(batch_id="guide", mode="pro", template_name=template.name,
                               jobs_json='[{"task_id":"11112222"},{"task_id":"33334444"}]'))
        self.db.commit()
        self.assertEqual(cleanup.cleanup(self.db, plan["token"])["skipped"], 1)
        with self.assertRaises(HTTPException) as conflict:
            cleanup.delete_history(self.db, template.name)
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertTrue(template.exists())

    def test_owner_claim_and_active_learning_file_are_rechecked_after_preview(self):
        template = self.file("template_abcd1234_1234abcd_sample.xlsx")
        learning = self.file("a23_learning_z1234567.csv", directory=cleanup.temp_dir())
        plan = cleanup.preview(self.db)
        self.assertEqual(plan["count"], 2)
        self.db.add(ParseTaskOwner(task_id="independent", worker_slot=1))
        self.db.commit()
        with cleanup.active_temps(learning):
            self.assertEqual(cleanup.preview(self.db)["count"], 0)
            self.assertEqual(cleanup.cleanup(self.db, plan["token"])["skipped"], 2)
        self.assertTrue(template.exists() and learning.exists())
        self.assertEqual(cleanup.preview(self.db)["count"], 1)

    def test_orphaned_failed_or_waiting_sources_only_expire_after_both_clocks_and_confirmation(self):
        expired = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=32)
        paths = []
        for index, status in enumerate(("uploaded", "error", "interrupted", "timed_out", "cancelled")):
            paths.append(self.task(f"abcde00{index}", status))
        referenced = self.task("11111111", "error")
        recent_file = self.task("22222222", "timed_out", self.file("22222222_report.txt", 5))
        self.db.flush()
        self.db.query(ParseTask).update({"created_at": expired})
        recent_task = self.task("33333333", "timed_out")
        self.db.add(BatchResult(batch_id="saved", task_ids_json='["11111111"]', result_json="{}"))
        self.db.commit()
        in_flight = self.file("44444444_inflight.txt", 0)
        self.assertEqual(cleanup.delete_history(self.db)["deleted"], 0)
        with self.assertRaises(HTTPException):
            cleanup.delete_history(self.db, in_flight.name)
        plan = cleanup.preview(self.db)
        self.assertEqual({entry["name"] for entry in plan["candidates"]}, {p.name for p in paths})
        self.assertEqual(cleanup.cleanup(self.db, plan["token"])["deleted"], 5)
        self.assertTrue(all(p.exists() for p in (recent_file, recent_task, referenced, in_flight)))

    def test_literal_percent_hash_and_url_encoded_legacy_names_survive_history_clear(self):
        literal = self.file("old_#notes%20test.txt")
        escaped = self.file("旧版 #100%.xlsx")
        self.db.add(BatchResult(batch_id="saved", task_ids_json="[]", result_json=json.dumps({
            "source_path": f"test_files/{literal.name}",
            "download_url": f"/download/{quote(escaped.name)}?download=1#fragment",
        })))
        self.db.commit()
        self.assertEqual(cleanup.delete_history(self.db)["deleted"], 0)
        self.assertTrue(literal.exists() and escaped.exists())

    def test_links_reparse_points_and_system_temp_are_excluded(self):
        outside = self.file("outside.txt", directory=self.root)
        hard = self.history / "1111aaaa_item.txt"
        try:
            hard.hardlink_to(outside)
        except OSError:
            # Windows workspaces may prohibit creating links. Exercise the same metadata guard.
            hard.touch()
        simulate_hardlink = hard.stat().st_nlink == 1
        reparse = self.file("2222aaaa_item.txt")
        original = Path.lstat

        def inspect(path):
            if path == hard and simulate_hardlink:
                return SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=2)
            if path == reparse:
                return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)

        with patch.object(Path, "lstat", inspect):
            self.assertEqual(cleanup.preview(self.db)["count"], 0)
            self.assertEqual(cleanup.delete_history(self.db)["deleted"], 0)
        with patch.dict(os.environ, {"HISTORY_FILE_DIR": tempfile.gettempdir()}), \
                patch.object(Path, "iterdir", side_effect=AssertionError("Never scan system temp")):
            with self.assertRaises(HTTPException):
                cleanup.preview(self.db)
        self.assertTrue(outside.exists() and hard.exists() and reparse.exists())

    def test_successful_unreferenced_upload_can_be_released_once(self):
        path = self.task("123abcde", "parsed")
        self.db.commit()
        result = cleanup.release_source("123abcde", str(path))
        self.assertEqual(result["deleted"], [path.name])
        with patch.object(cleanup, "SessionLocal", side_effect=AssertionError("Unexpected second DB scan")):
            self.assertEqual(cleanup.release_source("123abcde", str(path))["deleted"], [])

    def test_http_requires_preview_token_and_rejects_paths_or_expired_previews(self):
        def dependency():
            yield self.db

        self.enterContext(patch.dict(self.app.dependency_overrides, {database.get_db: dependency}))
        client = self.enterContext(api_client(self.app))
        path = self.file("12345678_expired.txt")
        with api_client(self.app, authenticated=False) as guest:
            self.assertEqual(guest.get("/storage/preview").status_code, 401)
        preview = client.get("/storage/preview")
        self.assertEqual(preview.headers["cache-control"], "private, no-store")
        token = preview.json()["token"]
        self.assertEqual(client.post("/storage/cleanup", json={"token": token, "path": str(path)}).status_code, 400)
        self.assertEqual(client.post("/storage/cleanup", json={"token": "../outside"}).status_code, 409)
        with patch.object(cleanup.time, "monotonic", return_value=time.monotonic() + 301):
            with self.assertRaises(HTTPException) as expired:
                cleanup.cleanup(self.db, token)
        self.assertEqual(expired.exception.status_code, 409)
        self.assertTrue(path.exists())
