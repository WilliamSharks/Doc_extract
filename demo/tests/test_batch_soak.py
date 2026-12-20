"""Run one warm-up and three measured rounds on the same loopback server.

Run 'python -B -W default -m tests.test_batch_soak -v' to see the samples.
"""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import gc
from io import BytesIO, FileIO
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
import tracemalloc
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from sqlalchemy import event

from tests import test_offline_acceptance as acceptance
from backend import quality_index, storage_cleanup


_MIB = 1024 * 1024
_ROUNDS = 3
_BATCHES = 2


def workbook(rows):
    book = Workbook()
    book.active.append(["ID", "Amount"])
    for row in rows:
        book.active.append(row)
    return acceptance.office_bytes(book)


def open_files(root):
    """Inspect Python's raw file handles, including unnamed temporary files."""
    handles = set()
    for item in gc.get_objects():
        if type(item) is not FileIO or item.closed:
            continue
        if isinstance(item.name, int):
            info = os.fstat(item.fileno())
            if stat.S_ISREG(info.st_mode):
                handles.add((item.fileno(), info.st_dev, info.st_ino))
        elif isinstance(item.name, (str, os.PathLike)):
            path = Path(item.name)
            if path.is_relative_to(root):
                handles.add((item.fileno(), path.relative_to(root)))
    return handles


class BatchSoakTests(unittest.TestCase):
    # Reuse the real listener, guarded sockets and isolated SQLite fixture without
    # inheriting its other tests or starting a server for every iteration.
    api = acceptance.OfflineAcceptanceTests.api
    settle = acceptance.OfflineAcceptanceTests.settle

    def setUp(self):
        self.enterContext(patch.object(quality_index, "_entries", OrderedDict()))
        self.enterContext(patch.object(quality_index, "_used", 0))
        self.enterContext(patch.object(storage_cleanup, "_previews", {}))
        acceptance.OfflineAcceptanceTests.setUp(self)
        self.root = self.history.parent
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.scratch)))
        self.enterContext(patch.dict(os.environ, {
            "A23_MAX_CONCURRENT_TASKS": "2", "A23_DAILY_REQUEST_BUDGET": "0",
            "A23_QUALITY_CACHE_MIB": "1", "TEMP": str(self.scratch),
            "TMP": str(self.scratch), "TMPDIR": str(self.scratch),
        }))
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=_BATCHES))
        self.files = [
            ("files", ("主表.xlsx", workbook((f"K{i:02}", "invalid" if i in (2, 12) else i)
                                           for i in range(14)))),
            ("files", ("比对表.xlsx", workbook([("K12", 7)]))),
            ("template_file", ("字段.xlsx", acceptance.excel_form())),
        ]
        self.lock_errors = []
        self.initial_handles = open_files(self.root)

        def record_error(context):
            code = getattr(context.original_exception, "sqlite_errorcode", 0) & 0xff
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self.lock_errors.append(code)

        event.listen(self.engine, "handle_error", record_error)
        self.addCleanup(event.remove, self.engine, "handle_error", record_error)

    def model(self, request):
        self.calls.append("unexpected")
        self.fail("Native Excel parsing should not request a model")

    def review(self, task, value):
        result = f"/task/{task}/result"
        query = dict(version=0, code="amount", offset=1, limit=1)
        issues = self.api(result + "/quality", json=query)
        self.assertEqual((issues["total"], issues["rows"][0]["row"]), (2, 12))
        for version in (0, 1):
            item = dict(task_id=task, version=version, review_delta={"confirmed": [12]},
                        changes=[dict(row=12, field="Amount", value=value + version)])
            saved, = self.api("/results/revisions", json={"items": [item]})["items"]
            self.assertEqual(saved["revision"]["version"], version + 1)
        rollback = dict(task_id=task, version=2, target_version=1)
        restored, = self.api("/results/rollback", json={"items": [rollback]})["items"]
        self.assertEqual(restored["revision"]["version"], 3)
        page = self.api(result + "/page?offset=12&limit=1&version=3")
        self.assertEqual(page["rows"][0]["Amount"], value)
        pending = self.api(result + "/quality", json=dict(query, version=3, offset=0))
        self.assertEqual((pending["total"], pending["rows"][0]["row"]), (1, 2))

    def duplicates(self, task, peer):
        prefix = "/results/duplicates/"
        criteria = dict(fields=["ID"], items=[dict(task_id=task, version=3), dict(task_id=peer, version=0)])
        groups = self.api(prefix + "groups", json=criteria)
        self.assertEqual((groups["total"], groups["rows"], groups["revision"]), (1, 2, 0))
        scope = dict(criteria, snapshot=groups["snapshot"])
        decisions = [dict(index=0, status="keep"), dict(index=1, status="ignore")]
        saved = self.api(prefix + "decide", json=dict(scope, revision=0, group=0, changes=decisions))
        self.assertEqual((saved["kept"], saved["ignored"]), (1, 1))
        with self.client.stream("POST", prefix + "export", json=dict(scope, revision=1, format="json")) as reply:
            reply.raise_for_status()
            self.assertIn("attachment", reply.headers["content-disposition"])
            reply.read()
            self.assertEqual([r["status"] for r in reply.json()["records"]], ["keep", "ignore"])

    def consume(self, batch_id, value):
        batch = self.settle("/batches/" + batch_id)
        self.assertEqual([t["status"] for t in batch["tasks"]], ["parsed", "parsed"], batch)
        task, peer = [t["task_id"] for t in batch["tasks"]]
        self.review(task, value)
        self.duplicates(task, peer)
        with self.client.stream("GET", "/export/excel/batch", params={"batch_id": batch_id}) as reply:
            reply.raise_for_status()
            self.assertIn("attachment", reply.headers["content-disposition"])
            with BytesIO(reply.read()) as stream, closing(load_workbook(stream, read_only=True)) as book:
                rows = list(book.active.values)
        self.assertEqual(len(rows), 16)
        self.assertEqual(rows[13][:2], ("K12", value))
        self.assertEqual(rows[-1][:2], ("K12", "7"))

    def maintain(self):
        outputs = list(self.history.glob("Batch_Export_*.xlsx"))
        self.assertEqual(len(outputs), _BATCHES)
        old = time.time() - 45 * 86400
        for path in outputs:
            os.utime(path, (old, old))
        preview = self.api("/storage/preview")
        self.assertCountEqual([f["name"] for f in preview["candidates"]], [p.name for p in outputs])
        result = self.api("/storage/cleanup", json={"token": preview["token"]})
        self.assertEqual((result["deleted"], result["failed"]), (_BATCHES, 0))
        compacted = self.api("/storage/vacuum", method="POST")
        self.assertEqual(compacted["database_health"]["freelist_count"], 0)

    def verify_idle(self, count):
        # Do not dispose the pool, clear caches, or restart the service between rounds.
        # Request-scoped dependency cleanup can follow the last response byte.
        deadline = time.monotonic() + 3
        while self.engine.pool.checkedout() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(self.lock_errors, [])
        self.assertEqual(self.calls, [])
        with closing(sqlite3.connect(self.engine.url.database, timeout=0)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT count(*) FROM parse_task_owners").fetchone(), (0,))
            sources = {Path(p) for p, in db.execute("SELECT file_path FROM parse_tasks")}
        self.assertEqual(len(sources), count * 2)
        # Referenced uploads, the SQLite files and the reusable empty spool
        # directory are persistent state. No output or working file may remain.
        self.assertEqual(set(self.history.rglob("*")), sources | {self.history / ".a23-temp"})
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(open_files(self.root) - self.initial_handles, set())

    def test_repeated_batches_in_one_server(self):
        own_trace = not tracemalloc.is_tracing()
        if own_trace:
            tracemalloc.start()
            self.addCleanup(tracemalloc.stop)
        samples, peaks = [], []
        for index in range(_ROUNDS + 1):
            if own_trace:
                tracemalloc.reset_peak()
                start = tracemalloc.get_traced_memory()[0]
            jobs = [self.pool.submit(self.api, "/llm/parse/batch", files=self.files, data={"sheet_name": "Data"})
                    for _ in range(_BATCHES)]
            for offset, job in enumerate(jobs):
                self.consume(job.result(timeout=30)["batch_id"], 100 + index * _BATCHES + offset)
            self.maintain()
            # Exclude the test's enumeration of all open streams from peak use.
            if own_trace:
                peaks.append(tracemalloc.get_traced_memory()[1] - start)
            self.verify_idle((index + 1) * _BATCHES)
            gc.collect()
            samples.append(tracemalloc.get_traced_memory()[0])
        if __name__ == "__main__":
            print("Python live KiB (warm-up, then measured rounds)", [s // 1024 for s in samples])
            if peaks:
                print("Python peak above round start KiB", [p // 1024 for p in peaks])
        self.assertLess(max(samples[1:]) - samples[0], 3 * _MIB, samples)
        if own_trace:
            self.assertLess(max(peaks[1:]), 16 * _MIB, peaks)


if __name__ == "__main__":
    unittest.main()
