"""Only confirmed, unchanged, unreferenced application artifacts may expire."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import DEFAULT, patch
from urllib.parse import quote

from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, file_storage as storage, storage_cleanup as cleanup, storage_errors
from backend.database import BatchResult, ParseBatch, ParseTask, ParseTaskOwner, StorageCleanupAudit


_CLEANUP_CHILD = """
from pathlib import Path
import os, sys, time
from fastapi import HTTPException
from backend import local_config
root = Path(os.environ["HISTORY_FILE_DIR"]).parent
local_config.CONFIG_PATH = root / "models.json"
local_config.TOKEN_PATH = root / ".a23_token"
from backend import database, storage_cleanup as cleanup
from backend.embedded import docx_backend
docx_backend.docx_BATCH_SUMMARY_DIR = root / "batch_summaries"
cleanup._CHECKPOINT_FILES = 2
target, mode, locked = sys.argv[1:]
if locked and os.name != "nt":
    # POSIX permits unlinking open files. Emulate a Windows sharing
    # violation only for the handle held by the parent.
    unlink = Path.unlink
    def deny_locked(path, *args, **kwargs):
        if path == Path(locked):
            raise PermissionError
        return unlink(path, *args, **kwargs)
    Path.unlink = deny_locked

def wait_for(signal):
    limit = time.monotonic() + 45
    while not (root / signal).exists():
        if time.monotonic() > limit:
            raise TimeoutError(signal)
        time.sleep(0.02)

remove = cleanup._remove
def pause(item, base):
    outcome = remove(item, base)
    if item.name == target:
        assert outcome == "deleted"
        # No counter update yet. Keep the OS gate until the parent either
        # kills this process or confirms that all contenders were blocked.
        (root / f"{os.getpid()}.owner").touch()
        wait_for("release")
    return outcome
cleanup._remove = pause
with database.SessionLocal() as db:
    plan = cleanup.preview(db)
    if mode == "race":
        (root / f"{os.getpid()}.ready").touch()
        wait_for("start")
    try:
        result = cleanup.cleanup(db, plan["token"])
    except HTTPException as exc:
        if mode != "race" or exc.status_code != 409:
            raise
        (root / f"{os.getpid()}.blocked").touch()
    else:
        assert mode == "race" and result["deleted"] == plan["count"]
"""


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
        os.environ.pop("A23_STORAGE_RETENTION_DAYS", None)
        os.environ.pop("A23_TEMP_RETENTION_HOURS", None)
        self.database_path = self.root / "isolated.db"
        engine = create_engine(f"sqlite:///{self.database_path}", connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        database.Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine)
        self.factory = factory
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
            "database": {"count": 1, "bytes": self.database_path.stat().st_size},
        })
        self.assertEqual({entry["name"] for entry in preview["candidates"]}, {path.name for path in old})
        self.assertNotIn("private", str(preview))
        self.assertNotIn(str(self.root), str(preview))
        self.assertEqual((preview["count"], preview["bytes"]), (5, 20))
        self.assertEqual(cleanup.cleanup(self.db, preview["token"]),
                         {"deleted": 5, "bytes": 20, "skipped": 0, "failed": 0})
        self.assertTrue(all(path.exists() for path in keep))
        self.assertFalse(any(path.exists() for path in old))

    def test_only_expirable_tasks_read_the_timestamp_beyond_the_result_body(self):
        # SQLite evaluates the view expression only if the query reads that
        # column. Keep large successful result payloads off the cleanup path.
        for i, state in enumerate(('parsed', 'completed', 'queued', 'processing', 'UPLOADED', 'error')):
            self.task(f'{i:08x}', state)
        self.db.commit()
        connection = self.db.connection()
        seen = []

        def probe(task):
            seen.append(task)
            return '2001-01-01'

        raw = connection.connection.driver_connection
        raw.create_function('read_stamp', 1, probe)
        connection.exec_driver_sql('CREATE TEMP VIEW parse_tasks AS SELECT task_id, file_path, file_name, '
                                   'status, read_stamp(task_id) AS created_at FROM main.parse_tasks')
        try:
            files = list(cleanup._files(self.history))
            cleanup._protected(self.db, files)
            self.assertEqual(seen, [])
            blocked = cleanup._protected(self.db, files, expiry=True)
            self.assertCountEqual(seen, ['00000004', '00000005'])
            self.assertEqual({path.name[:8] for path in blocked}, {'00000002', '00000003'})
        finally:
            connection.exec_driver_sql('DROP VIEW temp.parse_tasks')
            raw.create_function('read_stamp', 1, None)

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

    def test_shared_source_retries_link_across_scan_chunks_without_marking_other_uploads(self):
        source = self.task('a1111111', 'parsed')
        separate = self.task('c1111111', 'parsed')
        for i in range(140):
            self.task(f'{i:08x}', 'completed', source)
        self.db.commit()
        index = self.legacy / 'retained.json'
        for retry in ('00000000', '0000008b'):
            index.write_text(json.dumps({'task_ids': [retry]}), encoding='utf8')
            plan = cleanup.preview(self.db)
            self.assertEqual([item['name'] for item in plan['candidates']], [separate.name])
            self.assertFalse(cleanup.release_source('a1111111', str(source))['deleted'])
        self.assertTrue(source.exists())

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
        self.assertEqual(cleanup.preview(self.db)["recent_cleanups"], [])

    def test_retention_is_bounded_and_invalid_values_are_reported_without_echoing_input(self):
        defaults = cleanup.preview(self.db)
        self.assertEqual((defaults["retention_days"], defaults["temporary_hours"], defaults["retention_fallbacks"]),
                         (30, 24, []))
        for value in ("", "0", "-1", "+1", " 4", "4 ", "01", "1e3", "1.5", "１", "1_0", "9" * 5000):
            with self.subTest(value=value[:12]), patch.dict(os.environ, {
                    "A23_STORAGE_RETENTION_DAYS": value, "A23_TEMP_RETENTION_HOURS": value}):
                plan = cleanup.preview(self.db)
                self.assertEqual((plan["retention_days"], plan["temporary_hours"]), (30, 24))
                self.assertEqual(plan["retention_fallbacks"], ["retention_days", "temporary_hours"])
        for days, hours, expected in ((3650, 8760, (3650, 8760, [])), (3651, 1, (30, 1, ["retention_days"])),
                                      (1, 8761, (1, 24, ["temporary_hours"]))):
            with patch.dict(os.environ, {"A23_STORAGE_RETENTION_DAYS": str(days), "A23_TEMP_RETENTION_HOURS": str(hours)}):
                plan = cleanup.preview(self.db)
                self.assertEqual((plan["retention_days"], plan["temporary_hours"], plan["retention_fallbacks"]), expected)

    def test_policy_changes_invalidate_the_token_and_both_expiry_clocks_follow_the_new_policy(self):
        source = self.task("aa112233", "error", self.file("aa112233_report.txt", 4))
        self.db.flush()
        self.db.get(ParseTask, "aa112233").created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2)
        self.db.commit()
        temporary = self.file("batch_template_1234abcd_sample.xlsx", 0.25)
        self.assertEqual(cleanup.preview(self.db)["count"], 0)
        with patch.dict(os.environ, {"A23_STORAGE_RETENTION_DAYS": "1", "A23_TEMP_RETENTION_HOURS": "3"}):
            first = cleanup.preview(self.db)
            self.assertEqual(first["count"], 2)
            os.environ["A23_STORAGE_RETENTION_DAYS"] = "3"
            with self.assertRaises(HTTPException) as changed:
                cleanup.cleanup(self.db, first["token"])
            self.assertEqual(changed.exception.status_code, 409)
            second = cleanup.preview(self.db)
            self.assertEqual([item["name"] for item in second["candidates"]], [temporary.name])
            os.environ["A23_TEMP_RETENTION_HOURS"] = "1"
            with self.assertRaises(HTTPException):
                cleanup.cleanup(self.db, second["token"])
        self.assertTrue(source.exists() and temporary.exists())
        self.assertEqual(cleanup.preview(self.db)["recent_cleanups"], [])

    def test_queued_job_without_a_worker_protects_shared_templates_after_preview(self):
        source = self.file("a123abcd_report.txt")
        template = self.file("batch_template_abcdef00_guidance.docx")
        plan = cleanup.preview(self.db)
        self.assertEqual(plan["count"], 2)
        self.task("a123abcd", "queued", source)
        self.db.commit()
        self.assertEqual(cleanup.cleanup(self.db, plan["token"])["skipped"], 2)
        self.assertEqual(cleanup.preview(self.db)["protected"], 2)
        self.assertEqual(cleanup.delete_history(self.db)["deleted"], 0)
        self.assertTrue(source.exists() and template.exists())

    def test_sqlite_and_wal_files_inside_history_are_counted_once_and_never_removed(self):
        client = self.enterContext(api_client(self.app))
        path = self.history / "abcdabcd_report.txt"
        engine = create_engine(f"sqlite:///{path}")
        self.addCleanup(engine.dispose)
        with engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar(), "wal")
        database.Base.metadata.create_all(engine)
        with sessionmaker(bind=engine)() as db, patch.object(database, "engine", engine):
            stamp = time.time() - 45 * 86400
            os.utime(path, (stamp, stamp))
            files = [path, Path(str(path) + "-wal"), Path(str(path) + "-shm")]
            self.assertEqual(cleanup.database_files(), cleanup.database_files(db))
            self.assertTrue(all(item in cleanup.database_files(db) for item in files))
            self.assertEqual(list(storage.history_files(include_raw=True)), [])
            self.assertEqual(client.get("/test_file").json()["count"], 0)
            for reserved in cleanup.database_files():
                with self.subTest(suffix=reserved.suffix):
                    self.assertEqual(client.get("/download/" + reserved.name).status_code, 404)
                    with self.assertRaises(HTTPException):
                        storage.history_path(reserved.name)
                    with self.assertRaises(HTTPException):
                        storage.stored_history_path("test_files/" + reserved.name)
            plan = cleanup.preview(db)
            self.assertEqual(plan["usage"]["database"], {"count": 3, "bytes": sum(p.stat().st_size for p in files)})
            self.assertEqual(sum(v["count"] for v in plan["usage"].values()), 3)
            self.assertNotIn(path.name, str(plan))
            self.assertEqual(plan["candidates"], [])
            self.assertEqual(cleanup.cleanup(db, plan["token"])["deleted"], 0)
            with self.assertRaises(HTTPException):
                cleanup.delete_history(db, path.name)
            self.assertEqual(cleanup.delete_history(db)["deleted"], 0)
            self.assertTrue(all(item.exists() for item in files))
            self.assertEqual(db.connection().exec_driver_sql("PRAGMA integrity_check").scalar(), "ok")

    def test_memory_database_has_no_storage_paths_or_file_usage(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        database.Base.metadata.create_all(engine)
        with sessionmaker(bind=engine)() as db, patch.object(database, "engine", engine):
            self.assertFalse(cleanup.database_files())
            self.assertFalse(cleanup.database_files(db))
            self.assertEqual(cleanup.preview(db)["usage"]["database"], {"count": 0, "bytes": 0})

    def test_audit_is_persistent_bounded_and_contains_only_public_summary_fields(self):
        source = self.task("abcde123", "completed")
        self.db.commit()
        single = self.file("private report.txt", 1)
        cleanup.delete_history(self.db, single.name)
        cleanup.retain_success(self.db)
        self.assertFalse(source.exists())
        failure = self.file("private.xlsx", 1)
        with patch.object(Path, "unlink", side_effect=PermissionError("private path")):
            with self.assertRaises(HTTPException):
                cleanup.delete_history(self.db, failure.name)
        cleanup.delete_history(self.db)
        candidate = self.file("Batch_Export_12345678.docx")
        plan = cleanup.preview(self.db)
        cleanup.cleanup(self.db, plan["token"])
        with self.factory() as check:
            recent = cleanup.preview(check)["recent_cleanups"]
            self.assertEqual([item["action"] for item in recent], ["cleanup", "clear", "delete", "retain_success", "delete"])
            self.assertEqual([item["bytes"] for item in recent], [4, 4, 0, 4, 4])
            self.assertEqual(recent[2]["failed"], 1)
            for item in recent:
                self.assertEqual(set(item), {"created_at", "action", "deleted", "bytes", "skipped", "failed"})
                self.assertEqual(datetime.fromisoformat(item["created_at"]).tzinfo, timezone.utc)
            for private in ("private", str(self.root), candidate.name, plan["token"]):
                self.assertNotIn(private, str(recent))
        self.db.add_all(StorageCleanupAudit(action="clear", deleted=0, failed=0, skipped=0, bytes=0)
                        for _ in range(50))
        self.db.commit()
        cleanup.delete_history(self.db)
        with self.factory() as check:
            self.assertEqual(len(check.scalars(select(StorageCleanupAudit.id)).all()), 50)

    def test_concurrent_confirmations_only_consume_a_preview_once_and_audit_one_cleanup(self):
        self.file("Batch_Export_12345678.docx")
        token = cleanup.preview(self.db)["token"]

        def confirm(_):
            with self.factory() as db:
                try:
                    return cleanup.cleanup(db, token)["deleted"]
                except HTTPException as exc:
                    return exc.status_code

        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(sorted(pool.map(confirm, range(3))), [1, 409, 409])
        self.assertEqual(len(cleanup.preview(self.db)["recent_cleanups"]), 1)

    def test_interrupt_preserves_partial_audit_and_retry_requires_fresh_references(self):
        files = [self.file(f"{i:08x}_doc.txt") for i in range(8)]
        token = cleanup.preview(self.db)["token"]
        remove = cleanup._remove

        def interrupted(item, root):
            if item.path == files[2]:
                # A separate connection can see completed slices, never
                # pending file operations or a second row for the same run.
                with self.factory() as observer:
                    check = observer.scalars(select(StorageCleanupAudit)).one()
                    self.assertEqual((check.deleted, check.skipped, check.failed, check.bytes), (2, 6, 0, 8))
            if item.path == files[3]:
                raise KeyboardInterrupt
            return remove(item, root)

        with patch.object(cleanup, "_CHECKPOINT_FILES", 2), patch.object(cleanup, "_remove", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                cleanup.cleanup(self.db, token)
        self.assertFalse(self.db.in_transaction())
        self.assertEqual([f for f in files if f.exists()], files[3:])
        with self.factory() as fresh:
            with self.assertRaises(HTTPException) as replay:
                cleanup.cleanup(fresh, token)
            self.assertEqual(replay.exception.status_code, 409)
            fresh.add(BatchResult(batch_id="held", task_ids_json='["00000003"]', result_json="{}"))
            fresh.commit()
            retry = cleanup.preview(fresh)
            self.assertEqual([item["name"] for item in retry["candidates"]], [p.name for p in files[4:]])
            self.assertEqual(len(retry["recent_cleanups"]), 1)
            partial = retry["recent_cleanups"][0]
            self.assertEqual(partial["status"], "interrupted")
            self.assertEqual((partial["deleted"], partial["skipped"], partial["failed"], partial["bytes"]),
                             (3, 5, 0, 12))
            fresh.add(BatchResult(batch_id="also-held", task_ids_json='["00000004"]', result_json="{}"))
            fresh.commit()
            with patch.object(cleanup, "_CHECKPOINT_FILES", 2):
                self.assertEqual(cleanup.cleanup(fresh, retry["token"]),
                                 {"deleted": 3, "skipped": 1, "failed": 0, "bytes": 12})
            self.assertEqual([f for f in files if f.exists()], files[3:5])
            recent = cleanup.preview(fresh)["recent_cleanups"]
            self.assertEqual([entry["deleted"] for entry in recent], [3, 3])
            self.assertEqual(recent[1], partial)

    def _cleanup_child(self, target, mode, locked=None):
        env = {**os.environ, "A23_DATABASE_URL": "sqlite:///" + self.database_path.as_posix(),
               "PYTHONIOENCODING": "utf-8"}
        return subprocess.Popen([sys.executable, "-B", "-W", "default", "-c", _CLEANUP_CHILD,
                                 target.name, mode, str(locked or "")],
                                cwd=Path(__file__).resolve().parents[1], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, encoding="utf-8")

    def _await_children(self, children, *states):
        limit = time.monotonic() + 30
        for child in children:
            markers = [self.root / f"{child.pid}.{state}" for state in states]
            while True:
                # Poll before reading markers so a child exiting between the
                # two checks cannot look like an early exit without a marker.
                code = child.poll()
                if any(path.exists() for path in markers):
                    break
                if code is not None:
                    self.fail(child.communicate()[1] or "No expected marker before child exit")
                self.assertLess(time.monotonic(), limit, f"Timed out waiting for {states}")
                time.sleep(0.02)

    def test_concurrent_child_cleanups_have_one_owner(self):
        protected = self.task("abcd1111", "processing")
        self.db.commit()
        files = [self.file(f"{i:08x}_race.txt") for i in range(4)]
        # Avoid racing three unrelated first-time journal mode transitions.
        self.assertEqual(self.db.connection().exec_driver_sql("PRAGMA journal_mode=WAL").scalar(), "wal")
        self.db.close()
        with ExitStack() as stack:
            children = []
            try:
                for _ in range(3):
                    children.append(stack.enter_context(self._cleanup_child(files[0], "race")))
                self._await_children(children, "ready")
                (self.root / "start").touch()
                self._await_children(children, "owner", "blocked")
                self.assertEqual(len(list(self.root.glob("*.owner"))), 1)
                self.assertEqual(len(list(self.root.glob("*.blocked"))), 2)
                self.assertEqual([p for p in files if p.exists()], files[1:])
                concurrent = cleanup.preview(self.db)
                active, = concurrent["recent_cleanups"]
                self.assertEqual((active["status"], active["deleted"]), ("running", 0))
                (self.root / "release").touch()
                for child in children:
                    _, error = child.communicate(timeout=30)
                    self.assertEqual((child.returncode, error), (0, ""))
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
        with self.assertRaises(HTTPException) as stale:
            cleanup.cleanup(self.db, concurrent["token"])
        self.assertEqual(stale.exception.status_code, 409)
        finished, = cleanup.preview(self.db)["recent_cleanups"]
        self.assertNotIn("status", finished)
        self.assertEqual((finished["deleted"], finished["bytes"], finished["failed"]), (4, 16, 0))
        self.assertEqual(list(self.history.iterdir()), [protected])

    def _kill_cleanup(self, target, completed, *, locked=None):
        with self._cleanup_child(target, "kill", locked) as child:
            try:
                self._await_children([child], "owner")
                self.assertFalse(target.exists())
                # Peers see only committed counts. Their recovery probes cannot
                # mistake an active OS lease for a crash, even between commits.
                with self.factory() as peer:
                    snapshot = cleanup.preview(peer)
                    audit = snapshot["recent_cleanups"][0]
                    self.assertEqual((audit["status"], audit["deleted"]), ("running", completed))
                    self.assertEqual(audit["failed"], int(locked is not None))
                    row = peer.scalars(select(StorageCleanupAudit).filter_by(status="running")).one()
                    self.assertTrue(row.pending)
                    for private in (str(self.history), target.name, snapshot["token"]):
                        self.assertNotIn(private.encode(), row.pending)
                    with self.assertRaises(HTTPException) as busy:
                        cleanup.cleanup(peer, snapshot["token"])
                    self.assertEqual(busy.exception.status_code, 409)
            finally:
                if child.poll() is None:
                    child.kill()  # TerminateProcess on Windows, SIGKILL on POSIX
                _, error = child.communicate(timeout=15)
            self.assertNotEqual(child.returncode, 0)
            self.assertEqual(error, "")
            (self.root / f"{child.pid}.owner").unlink()

    def test_kill_before_first_checkpoint_is_reconciled_once_at_startup(self):
        first = self.file("a23_learning_abcdefgh.csv", directory=cleanup.temp_dir())
        rest = self.file("01234567_keep.txt")
        self._kill_cleanup(first, completed=0)
        # Exercise the real service lifespan before any storage endpoint is read.
        with api_client(self.app), self.factory() as check:
            audit, = check.scalars(select(StorageCleanupAudit))
            self.assertEqual((audit.status, audit.pending, audit.deleted, audit.bytes, audit.skipped),
                             ("interrupted", None, 1, 4, 1))
        cleanup.recover_interrupted()
        plan = cleanup.preview(self.db)
        self.assertEqual(plan["recent_cleanups"][0]["deleted"], 1)
        self.assertEqual([item["name"] for item in plan["candidates"]], [rest.name])
        self.assertTrue(rest.exists())

    def test_kill_mid_segment_reconciles_disk_then_retry_protects_new_references(self):
        held = self.task("abcdef01", "processing")
        self.db.commit()
        files = [self.file(f"{i:08x}_报告.txt") for i in range(6)]
        files[2].write_bytes(b"third file")
        stamp = time.time() - 40 * 86400
        os.utime(files[2], (stamp, stamp))
        self._kill_cleanup(files[2], completed=2)
        self.assertEqual([f for f in files if f.exists()], files[3:])
        self.db.add(BatchResult(batch_id="saved", task_ids_json='["00000003"]', result_json="{}"))
        self.db.commit()
        retry = cleanup.preview(self.db)
        interrupted, = retry["recent_cleanups"]
        self.assertEqual((interrupted["status"], interrupted["deleted"], interrupted["bytes"],
                          interrupted["failed"], interrupted["skipped"]), ("interrupted", 3, 18, 0, 3))
        self.assertEqual([item["name"] for item in retry["candidates"]], [f.name for f in files[4:]])
        self.task("00000004", "queued", files[4])
        self.db.commit()
        self.assertEqual(cleanup.cleanup(self.db, retry["token"]),
                         dict(deleted=1, skipped=1, failed=0, bytes=4))
        final = cleanup.preview(self.db)
        self.assertEqual(final["count"], 0)
        self.assertEqual(final["recent_cleanups"][1], interrupted)
        self.assertEqual({p for p in self.history.iterdir()}, {held, files[3], files[4]})
        self.assertEqual(self.db.connection().exec_driver_sql("PRAGMA quick_check").scalar_one(), "ok")

    def test_two_kills_reconcile_cumulative_deletions_once(self):
        held = self.task("abcd1234", "processing")
        self.db.commit()
        files = [self.file(f"{i:08x}_item.txt") for i in range(8)]
        self._kill_cleanup(files[2], completed=2)
        first_retry = cleanup.preview(self.db)
        first, = first_retry["recent_cleanups"]
        self.assertEqual((first["status"], first["deleted"], first["skipped"], first["bytes"]),
                         ("interrupted", 3, 5, 12))
        self._kill_cleanup(files[4], completed=0)
        # Another process could already have recovered the second crash.
        # The first retry's token should not silently authorize a third pass.
        cleanup.recover_interrupted()
        cleanup.recover_interrupted()
        with self.assertRaises(HTTPException) as expired:
            cleanup.cleanup(self.db, first_retry["token"])
        self.assertEqual(expired.exception.status_code, 409)
        self.assertEqual([p for p in files if p.exists()], files[5:])
        latest = cleanup.preview(self.db)
        second, previous = latest["recent_cleanups"]
        self.assertEqual(previous, first)
        self.assertEqual((second["status"], second["deleted"], second["skipped"], second["bytes"]),
                         ("interrupted", 2, 3, 8))
        self.task("00000005", "queued", files[5])
        self.db.commit()
        self.assertEqual(cleanup.cleanup(self.db, latest["token"]),
                         dict(deleted=2, skipped=1, failed=0, bytes=8))
        audits = cleanup.preview(self.db)["recent_cleanups"]
        self.assertEqual(audits[1:], [second, first])
        self.assertEqual(sum(row["deleted"] for row in audits), 7)
        self.assertEqual(sum(row["bytes"] for row in audits), 28)
        self.assertEqual(set(self.history.iterdir()), {held, files[5]})
        self.assertEqual(self.db.connection().exec_driver_sql("PRAGMA quick_check").scalar_one(), "ok")

    def test_compound_crashes_locked_file_and_disk_full_retry(self):
        from backend.database_maintenance import cleanup_gate

        active = self.task("abcd1111", "processing")
        retained = self.file("abcd2222_archive.txt")
        self.db.add(BatchResult(batch_id="kept", task_ids_json='["abcd2222"]', result_json="{}"))
        self.db.commit()
        files = [self.file(f"{i:08x}_item.txt") for i in range(9)]
        locked = files[0]
        columns = StorageCleanupAudit.__table__.c
        audits = select(columns.status, columns.deleted, columns.bytes, columns.failed, columns.skipped,
                        columns.pending).order_by(columns.id)

        def inspect_after_failure():
            self.assertFalse(self.db.in_transaction())
            # A peer must be able to reserve both the OS lease and the DB writer.
            with self.factory() as peer, cleanup_gate(peer):
                peer.connection().exec_driver_sql("BEGIN IMMEDIATE")
                return peer.execute(audits).all()

        # On Windows this real CRT handle denies FILE_SHARE_DELETE across both exits.
        with locked.open("rb", buffering=0) as handle:
            self._kill_cleanup(files[2], completed=1, locked=locked)
            before = inspect_after_failure()
            self.assertEqual(before[0][:5], ("running", 1, 4, 1, 7))
            self.assertTrue(before[0].pending)
            # Force genuine SQLITE_FULL only on the recovery update. The
            # connection-local trigger and page cap die with this connection.
            conn = self.db.connection()
            pages = conn.exec_driver_sql("PRAGMA page_count").scalar_one()
            self.assertEqual(conn.exec_driver_sql(f"PRAGMA max_page_count={pages}").scalar_one(), pages)
            conn.exec_driver_sql(
                "CREATE TEMP TRIGGER fill_disk AFTER UPDATE OF status ON storage_cleanup_audit "
                "WHEN NEW.status='interrupted' BEGIN "
                "UPDATE storage_cleanup_audit SET pending=zeroblob(1048576) WHERE id=NEW.id; END")
            with self.assertRaises(HTTPException) as full:
                cleanup.preview(self.db)
            self.assertEqual(full.exception.__cause__.orig.sqlite_errorcode, sqlite3.SQLITE_FULL)
            self.assertEqual((full.exception.status_code, full.exception.detail), (507, storage_errors.FULL))
            self.assertEqual(inspect_after_failure(), before)
            self.db.get_bind().dispose()
            retry = cleanup.preview(self.db)
            first = ("interrupted", 2, 8, 1, 6, None)
            self.assertEqual(self.db.execute(audits).all(), [first])
            self.db.close()

            self._kill_cleanup(files[4], completed=1, locked=locked)
            second = ("interrupted", 2, 8, 1, 4, None)
            cleanup.recover_interrupted()
            self.assertEqual(inspect_after_failure(), [first, second])
            with self.assertRaises(HTTPException) as stale:
                cleanup.cleanup(self.db, retry["token"])
            self.assertEqual(stale.exception.status_code, 409)
            self.assertEqual(handle.read(), b"item")

        # ENOSPC after two successful unlinks must leave the pre-committed
        # manifest intact. Never replay it over a newly registered reference.
        self.task("00000005", "queued", files[5])
        self.db.commit()
        token = cleanup.preview(self.db)["token"]
        with patch.object(cleanup, "_CHECKPOINT_FILES", 2), patch.object(
                self.db, "commit", wraps=self.db.commit, side_effect=[DEFAULT, OSError(errno.ENOSPC, str(self.root))]):
            with self.assertRaises(HTTPException) as error:
                cleanup.cleanup(self.db, token)
        self.assertEqual((error.exception.status_code, error.exception.detail), (507, storage_errors.FULL))
        failed = inspect_after_failure()
        self.assertEqual(failed[:2], [first, second])
        self.assertEqual(failed[2][:5], ("running", 0, 0, 0, 4))
        self.assertTrue(failed[2].pending)
        self.assertEqual(set(self.history.iterdir()), {active, retained, files[5], files[7], files[8]})
        final = cleanup.preview(self.db)
        self.task("00000007", "processing", files[7])
        self.db.commit()
        self.assertEqual(cleanup.cleanup(self.db, final["token"]), dict(deleted=1, skipped=1, bytes=4, failed=0))
        cleanup.recover_interrupted()
        self.assertEqual(inspect_after_failure(), [first, second, ("interrupted", 2, 8, 0, 2, None),
                                                   ("completed", 1, 4, 0, 1, None)])
        self.assertEqual(set(self.history.iterdir()), {active, retained, files[5], files[7]})
        self.assertEqual(self.db.connection().exec_driver_sql("PRAGMA integrity_check").scalar_one(), "ok")

    def test_transient_inventory_failures_preserve_pending_proof(self):
        path = self.file("10000000_item.txt")
        pending = cleanup._manifest(self.history, [cleanup._inspect(path)])
        self.db.add(StorageCleanupAudit(action="cleanup", status="running", pending=pending,
                                        deleted=0, bytes=0, skipped=1, failed=0))
        self.db.commit()
        path.unlink()
        for code, status in ((errno.ENOSPC, 507), (errno.EBUSY, 423)):
            with patch.object(Path, "iterdir", side_effect=OSError(code, str(self.root))):
                with self.assertLogs(cleanup.__name__, "WARNING") as log:
                    cleanup.recover_interrupted()
                self.assertNotIn(str(self.root), str(log.output))
                with self.assertRaises(HTTPException) as unavailable:
                    cleanup.preview(self.db)
                self.assertEqual(unavailable.exception.status_code, status)
                self.assertNotIn(str(self.root), unavailable.exception.detail)
                self.assertFalse(self.db.in_transaction())
        row = self.db.scalars(select(StorageCleanupAudit)).one()
        self.assertEqual((row.status, row.pending, row.deleted), ("running", pending, 0))
        audit, = cleanup.preview(self.db)["recent_cleanups"]
        self.assertEqual((audit["status"], audit["deleted"], audit["bytes"]), ("interrupted", 1, 4))

    def test_recovery_write_failure_rolls_back_and_releases_gate(self):
        keep = self.file("1234abcd_keep.txt")
        manifests = []
        for i in range(2):
            path = self.file(f"{i:08x}_gone.txt")
            pending = cleanup._manifest(self.history, [cleanup._inspect(path)])
            manifests.append(pending)
            self.db.add(StorageCleanupAudit(action="cleanup", status="running", pending=pending,
                                            deleted=0, bytes=0, skipped=1, failed=0))
            path.unlink()
        self.db.commit()
        table = StorageCleanupAudit.__table__.c
        query = select(table.status, table.pending, table.deleted, table.skipped, table.bytes).order_by(table.id)
        # Force the *second* recovery write to fail. Neither transition may
        # commit, including when SQLite reports a successful zero-row update.
        for failure in ("ABORT, 'private diagnostic'", "IGNORE"):
            self.db.connection().exec_driver_sql(
                "CREATE TRIGGER deny_recovery BEFORE UPDATE ON storage_cleanup_audit "
                "WHEN NEW.status='interrupted' AND EXISTS "
                "(SELECT 1 FROM storage_cleanup_audit WHERE status='interrupted') "
                f"BEGIN SELECT RAISE({failure}); END")
            self.db.commit()
            with self.assertLogs(cleanup.__name__, "WARNING") as log:
                cleanup.recover_interrupted()
            self.assertNotIn("private diagnostic", str(log.output))
            with self.assertRaises(HTTPException) as failed:
                cleanup.preview(self.db)
            self.assertEqual(failed.exception.status_code, 503)
            self.assertNotIn("private diagnostic", failed.exception.detail)
            self.assertFalse(self.db.in_transaction())
            self.assertEqual(self.db.execute(query).all(), [("running", m, 0, 1, 0) for m in manifests])
            self.assertTrue(keep.exists())
            self.db.connection().exec_driver_sql("DROP TRIGGER deny_recovery")
            self.db.commit()
        confirmed = cleanup.preview(self.db)
        self.assertEqual(self.db.execute(query).all(), [("interrupted", None, 1, 0, 4)] * 2)
        self.assertEqual(cleanup.cleanup(self.db, confirmed["token"])["deleted"], 1)
        self.assertFalse(keep.exists())

    def test_ignored_audit_insert_cannot_authorize_unlink(self):
        path = self.file("abcde012_keep.txt")
        token = cleanup.preview(self.db)["token"]
        self.db.connection().exec_driver_sql(
            "CREATE TRIGGER ignore_audit BEFORE INSERT ON storage_cleanup_audit "
            "BEGIN SELECT RAISE(IGNORE); END")
        self.db.commit()
        with self.assertRaises(HTTPException) as denied:
            cleanup.cleanup(self.db, token)
        self.assertEqual(denied.exception.status_code, 503)
        self.assertTrue(path.exists())
        self.assertEqual(cleanup.preview(self.db)["recent_cleanups"], [])

    def test_recovery_cannot_infer_deletions_from_a_changed_root_or_damaged_manifest(self):
        item = self.file("11112222_held.txt")
        journal = cleanup._manifest(self.history, [cleanup._inspect(item)])
        for raw in (journal, b"broken"):
            self.db.add(StorageCleanupAudit(action="cleanup", status="running", pending=raw,
                                            deleted=2, skipped=1, failed=0, bytes=8))
        self.db.commit()
        with patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root / "other")}):
            cleanup.recover_interrupted()
        records = self.db.scalars(select(StorageCleanupAudit)).all()
        self.assertEqual([(r.status, r.pending, r.deleted, r.skipped, r.bytes) for r in records],
                         [("interrupted", None, 2, 1, 8)] * 2)
        self.assertTrue(item.exists())

    def test_pre_crash_peer_preview_cannot_delete_files_before_reconciliation(self):
        a, b = (self.file(f"{n:08x}_file.txt") for n in (1, 2))
        old = cleanup.preview(self.db)
        pending = cleanup._manifest(self.history, [cleanup._inspect(a), cleanup._inspect(b)])
        self.db.add(StorageCleanupAudit(action="cleanup", status="running", pending=pending,
                                        deleted=0, skipped=2, failed=0, bytes=0))
        self.db.commit()
        a.unlink()
        with self.assertRaises(HTTPException) as expired:
            cleanup.cleanup(self.db, old["token"])
        self.assertEqual(expired.exception.status_code, 409)
        self.assertTrue(b.exists())
        fresh = cleanup.preview(self.db)
        audit, = fresh["recent_cleanups"]
        self.assertEqual((audit["status"], audit["deleted"], audit["skipped"]), ("interrupted", 1, 1))
        self.assertEqual(cleanup.cleanup(self.db, fresh["token"])["deleted"], 1)

    def test_old_cleanup_audit_upgrades_without_replaying_completed_deletions(self):
        engine = create_engine(f"sqlite:///{self.root / 'legacy.db'}")
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE storage_cleanup_audit (id INTEGER PRIMARY KEY, created_at DATETIME, "
                                 "action TEXT, deleted INTEGER, skipped INTEGER, failed INTEGER, bytes BIGINT)")
            conn.exec_driver_sql("INSERT INTO storage_cleanup_audit VALUES "
                                 "(1,'2026-01-01 00:00:00','cleanup',3,2,1,24)")
        for _ in range(2):
            database.initialize_schema(engine)
            with sessionmaker(bind=engine)() as db:
                audit, = cleanup.preview(db)["recent_cleanups"]
                self.assertEqual(audit, dict(action="cleanup", created_at="2026-01-01T00:00:00+00:00",
                                             deleted=3, skipped=2, failed=1, bytes=24))

    def test_new_batch_between_checkpoints_protects_remaining_file(self):
        files = [self.file(f"{i:08x}_doc.txt") for i in range(4)]
        token = cleanup.preview(self.db)["token"]

        def after_commit(_db):
            with self.factory.begin() as writer:
                writer.add(BatchResult(batch_id="held", task_ids_json='["00000003"]', result_json="{}"))

        event.listen(self.db, "after_commit", after_commit, once=True)
        with patch.object(cleanup, "_CHECKPOINT_FILES", 2):
            self.assertEqual(cleanup.cleanup(self.db, token),
                             {"deleted": 3, "skipped": 1, "failed": 0, "bytes": 12})
        self.assertTrue(files[3].exists())
        self.assertEqual(len(cleanup.preview(self.db)["recent_cleanups"]), 1)

    def test_unwritable_audit_blocks_deletion_before_the_first_file_is_touched(self):
        path = self.file("Batch_Export_12345678.docx")
        token = cleanup.preview(self.db)["token"]
        self.db.connection().exec_driver_sql(
            "CREATE TRIGGER deny_audit BEFORE INSERT ON storage_cleanup_audit "
            "BEGIN SELECT RAISE(ABORT, 'private diagnostic'); END"
        )
        self.db.commit()
        with self.assertRaises(HTTPException) as failed:
            cleanup.cleanup(self.db, token)
        self.assertEqual(failed.exception.status_code, 503)
        self.assertNotIn("private diagnostic", failed.exception.detail)
        self.assertTrue(path.exists())
        self.assertEqual(cleanup.preview(self.db)["recent_cleanups"], [])

    def test_pending_batch_in_an_outer_transaction_is_respected_without_committing_it(self):
        path = self.file("Batch_Export_12345678.docx")
        plan = cleanup.preview(self.db)
        self.db.rollback()
        with self.db.begin():
            self.db.add(BatchResult(batch_id="12345678", task_ids_json="[]", result_json="{}"))
            result = cleanup.cleanup(self.db, plan["token"])
            self.assertEqual(result["skipped"], 1)
            self.assertTrue(self.db.in_transaction())
            self.assertTrue(path.exists())
        with self.factory() as check:
            recent = cleanup.preview(check)["recent_cleanups"]
            self.assertEqual(recent[0]["skipped"], 1)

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
