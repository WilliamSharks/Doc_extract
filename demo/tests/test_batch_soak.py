"""Run one warm-up and three measured rounds on the same loopback server.

Run 'python -B -W default -m tests.test_batch_soak -v' to see the samples.
Append '--long' for twelve measured rounds in the same process.
"""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import gc
from io import BytesIO, FileIO
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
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
_RSS_BUDGET = 32 * _MIB
_RSS_STEP = 4 * _MIB
_HANDLE_BUDGET = 16


def process_probe(platform=sys.platform):
    """Read current RSS and process handle count, never the lifetime peak."""
    if platform == "linux":
        def linux_sample():
            try:
                resident = Path("/proc/self/statm").read_text(encoding="ascii").split()[1]
                return int(resident) * os.sysconf("SC_PAGE_SIZE"), None
            except (OSError, ValueError, IndexError, AttributeError):
                return None, None
        return linux_sample
    if platform != "win32":
        return lambda: (None, None)

    import ctypes
    from ctypes.wintypes import BOOL, DWORD, HANDLE

    class MemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", DWORD), ("PageFaultCount", DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    current = kernel.GetCurrentProcess
    current.argtypes, current.restype = [], HANDLE
    memory, handles = kernel.K32GetProcessMemoryInfo, kernel.GetProcessHandleCount
    memory.argtypes, memory.restype = [HANDLE, ctypes.POINTER(MemoryCounters), DWORD], BOOL
    handles.argtypes, handles.restype = [HANDLE, ctypes.POINTER(DWORD)], BOOL
    # This pseudo-handle has no CloseHandle obligation. Reuse both native buffers.
    process = current()
    counters, count = MemoryCounters(cb=ctypes.sizeof(MemoryCounters)), DWORD()
    counters_ptr, count_ptr = ctypes.byref(counters), ctypes.byref(count)

    def windows_sample():
        if not memory(process, counters_ptr, counters.cb) or not handles(process, count_ptr):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.WorkingSetSize, count.value

    return windows_sample


def excessive_growth(values, budget, step, threads=None):
    """Catch a jump above the warm baseline or three successive growing rounds."""
    if max(values) - values[0] > budget:
        return True
    streak = 0
    for i in range(1, len(values)):
        # AnyIO starts and retires workers lazily. Only compare adjacent handle
        # counts with the same thread count; the absolute bound always applies.
        comparable = threads is None or threads[i] == threads[i - 1]
        streak = streak + 1 if comparable and values[i] - values[i - 1] >= step else 0
        if streak >= 3:
            return True
    return False


class ProcessProbeTests(unittest.TestCase):
    def test_non_windows_uses_current_residency_or_reports_unavailable(self):
        self.assertEqual(process_probe("darwin")(), (None, None))
        linux = process_probe("linux")
        with patch.object(os, "sysconf", return_value=4096, create=True), \
             patch.object(Path, "read_text", return_value="500 31 12 0 0 0 0"):
            self.assertEqual(linux(), (31 * 4096, None))
        for raw in ("", "123 bad"):
            with patch.object(Path, "read_text", return_value=raw):
                self.assertEqual(linux(), (None, None))
        with patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertEqual(linux(), (None, None))

    def test_rss_tracks_growth_not_absolute_size_or_single_arena_expansion(self):
        def grows(*mib):
            return excessive_growth([n * _MIB for n in mib], _RSS_BUDGET, _RSS_STEP)

        self.assertFalse(grows(500, 532, 532, 531))
        self.assertFalse(grows(500, 504, 508, 503, 507))
        self.assertTrue(grows(500, 533, 530, 530))
        self.assertTrue(grows(500, 500, 504, 508, 512))

    def test_handle_trend_restarts_at_thread_changes_but_keeps_the_budget(self):
        def grows(handles, threads):
            return excessive_growth(handles, _HANDLE_BUDGET, 1, threads)

        self.assertFalse(grows([250, 252, 252, 252], [7] * 4))
        self.assertFalse(grows([250, 252, 256, 258], [7, 7, 8, 8]))
        self.assertFalse(grows([250, 266, 254, 250], [7, 9, 8, 7]))
        self.assertTrue(grows([250, 267, 267, 267], [7, 9, 9, 9]))
        self.assertTrue(grows([250, 251, 252, 253], [7] * 4))
        self.assertTrue(grows([250, 256, 257, 258, 259], [7, 8, 8, 8, 8]))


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
        probe = process_probe()
        probe()
        # Hold simultaneous checkouts once. Otherwise the pool can lazily open
        # more SQLite files on a later round with different worker scheduling.
        with ExitStack() as pool:
            for _ in range(self.engine.pool.size()):
                pool.enter_context(self.engine.connect()).exec_driver_sql("SELECT 1").scalar_one()
        own_trace = not tracemalloc.is_tracing()
        if own_trace:
            tracemalloc.start()
            self.addCleanup(tracemalloc.stop)
        samples, peaks, native, threads = [], [], [], []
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
            native.append(probe())
            threads.append(threading.active_count())
        rss, handles = zip(*native)
        if __name__ == "__main__":
            print("Python live KiB (warm-up, then measured rounds)", [s // 1024 for s in samples])
            if peaks:
                print("Python peak above round start KiB", [p // 1024 for p in peaks])
            print("Process RSS KiB", [s // 1024 for s in rss] if None not in rss else "unavailable")
            print("Windows process handles", list(handles) if None not in handles else "unavailable")
            print("Python threads", threads)
        self.assertLess(max(samples[1:]) - samples[0], 3 * _MIB, samples)
        if own_trace:
            self.assertLess(max(peaks[1:]), 16 * _MIB, peaks)
        if sys.platform == "win32":
            self.assertNotIn(None, rss)
            self.assertNotIn(None, handles)
        if None not in rss:
            self.assertGreater(min(rss), 0)
            self.assertFalse(excessive_growth(rss, _RSS_BUDGET, _RSS_STEP), ("RSS bytes", rss))
        if None not in handles:
            self.assertGreater(min(handles), 0)
            self.assertFalse(excessive_growth(handles, _HANDLE_BUDGET, 1, threads),
                             ("process handles", handles, "Python threads", threads))


if __name__ == "__main__":
    if "--long" in sys.argv:
        sys.argv.remove("--long")
        _ROUNDS = 12
    unittest.main()
