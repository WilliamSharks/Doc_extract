"""Run one warm-up and three measured rounds on the same loopback server.

Run 'python -B -W default -m tests.test_batch_soak -v' to see the samples.
Append '--long' for twelve measured rounds, or '--rounds N' for 3 to 100.
Use '--mixed --rounds 12' or '--mixed --minutes 60' for the mixed workload.
Add '--report-json trend.json' to save a mixed run's metrics to a new file.
Use matching --mixed-minutes or --mixed-rounds on the offline acceptance report.
Use '--mixed --profile' in a separate diagnostic run. Tracing affects throughput and RSS.
"""
import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, redirect_stderr
from functools import lru_cache
import gc
import importlib.util
from io import BytesIO, FileIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import stat
from statistics import linear_regression
import sys
import tempfile
import threading
import time
import tracemalloc
from typing import NamedTuple
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from sqlalchemy import event

from tests import test_offline_acceptance as acceptance
from backend import file_storage, quality_index, storage_cleanup


_MIB = 1024 * 1024
_BATCHES = 2
_HISTORY_LIMIT = 100
_RSS_BUDGET = 32 * _MIB
_RSS_STEP = 4 * _MIB
_HANDLE_BUDGET = 16
_RECLAIM_FIXTURE = 128 * 1024
# Each pair of uploaded workbooks keeps both source records, revisions and
# duplicate decisions. Normally this costs ~46 KiB per batch after compaction.
_DB_BYTES_PER_BATCH = 96 * 1024


class SoakPlan(NamedTuple):
    rounds: int = 3
    minutes: int = 0
    mixed: bool = False
    report_json: Path | None = None
    profile: bool = False

    def pending(self, measured, elapsed):
        # Always run three measured cycles, never interrupt a transaction for time.
        return measured < self.rounds or elapsed < self.minutes * 60


_PLAN = SoakPlan()


@lru_cache(maxsize=1)
def _source_verifier():
    """Load the repository verifier once without altering sys.path or starting a suite."""
    path = Path(__file__).resolve().parents[2] / "windows-pack" / "verify.py"
    if path.resolve(strict=True) != path:
        raise ValueError("Expected an unlinked source verifier")
    spec = importlib.util.spec_from_file_location("soak_verifier", path)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    return verifier


def _mixed_binding(plan):
    if not plan.mixed or plan.profile or tracemalloc.is_tracing():
        raise ValueError("Only uninstrumented mixed runs produce bound evidence")
    verifier = _source_verifier()
    settings = verifier.mixed_settings(minutes=plan.minutes, rounds=plan.rounds)
    return dict(baseline_sha256=verifier.mixed_baseline(), **settings)


def _bind_summary(summary, plan, initial):
    # Recheck after measurement. Publishing results under a changed source
    # fingerprint would make them indistinguishable from a clean run.
    if _mixed_binding(plan) != initial:
        raise ValueError("Mixed workload inputs changed during measurement. Repeat on unchanged sources.")
    return dict(summary, schema_version=3, **initial)


def trend_target(value):
    """Check before a long run and again when publishing. Never overwrite a report."""
    path = Path(value).absolute()
    if (str(path).startswith(("\\\\", "//")) or path.suffix.lower() != ".json"
            or path.name.lower().endswith(".local.json")
            or {part.lower() for part in path.parts} & {".git", ".codex", ".agents", ".aws", ".."}
            or file_storage.anchored_path(path.parent, path.name) != path
            or not path.parent.is_dir() or os.path.lexists(path)):
        raise ValueError("Expected a new local JSON file")
    return path


def write_trend(path, summary):
    path = trend_target(path)
    if summary.get("schema_version") != 3:
        raise ValueError("Expected mixed measurements with source and workload bindings")
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".a23-trend-") as staging:
        staged = Path(staging) / "trend.json"
        with staged.open("x", encoding="utf-8", newline="\n") as output:
            json.dump(summary, output, allow_nan=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if os.name == "nt":
            staged.rename(path)
        else:
            os.link(staged, path)


def soak_options(argv):
    """Consume only the soak switches. Preserve unittest selectors and flags."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--mixed", action="store_true")
    parser.add_argument("--report-json", action="append", metavar="PATH")
    parser.add_argument("--profile", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--long", action="store_true")
    group.add_argument("--rounds", action="append", metavar="N")
    group.add_argument("--minutes", action="append", metavar="N")
    options, rest = parser.parse_known_args(argv)

    def count(values, flag, low, high):
        raw = values[0]
        if (len(values) != 1 or len(raw) > 3 or not raw.isascii()
                or not raw.isdecimal() or raw.startswith("0") or not low <= int(raw) <= high):
            parser.error(f"supply {flag} once with an integer from {low} to {high}")
        return int(raw)

    if options.profile and (not options.mixed or options.report_json):
        parser.error("--profile requires --mixed and a separate run from --report-json")
    report = None
    if options.report_json:
        if not options.mixed or len(options.report_json) != 1:
            parser.error("--report-json requires --mixed and a single filename")
        try:
            report = trend_target(options.report_json[0])
        except (ValueError, OSError, file_storage.HTTPException):
            parser.error("use a new local .json file in an existing directory without links")
    if options.minutes:
        if not options.mixed:
            parser.error("--minutes requires --mixed")
        return SoakPlan(minutes=count(options.minutes, "--minutes", 1, 60), mixed=True, report_json=report, profile=options.profile), rest
    rounds = 12 if options.long or options.mixed else 3
    if options.rounds:
        rounds = count(options.rounds, "--rounds", 3, 100)
    return SoakPlan(rounds=rounds, mixed=options.mixed, report_json=report, profile=options.profile), rest


def _rss_slope(points):
    if len(points) < 2 or points[0][0] == points[-1][0]:
        return None
    return round(linear_regression(*zip(*points)).slope * 60 / _MIB, 6)


def _rss_segments(points, duration):
    """Split post-GC samples by time, not throughput. Include each boundary in the earlier third."""
    segments = {}
    low = 0
    for name, high in (("early", duration / 3), ("middle", 2 * duration / 3), ("late", duration)):
        samples = [(t, b) for t, b in points if low < t <= high]
        low = high
        values = [b for _, b in samples]
        segments[name] = dict(samples=len(samples),
                              span_seconds=round(samples[-1][0] - samples[0][0], 3) if samples else 0,
                              slope_mib_per_min=_rss_slope(samples),
                              range_bytes=max(values) - min(values) if values else None)
    # An observation, not a pass/fail gate. Evaluate the reported precision
    # so the standalone offline reader can reproduce it without the raw log.
    last = segments["late"]
    plateau = None
    if (last["samples"] >= 12 and last["span_seconds"] >= 180
            and last["span_seconds"] >= 0.8 * round(duration, 3) / 3):
        plateau = abs(last["slope_mib_per_min"]) <= 0.25 and last["range_bytes"] <= 4 * _MIB
    return segments, plateau


def mixed_summary(elapsed, rss, handles, disks, temporary, samples, peak, cached):
    """Only counters and timings. Index zero is the post-warm-up baseline."""
    def resource(values, polled_peak):
        if None in values or polled_peak is None:
            return None
        # A short peak between polls may be visible only to the round-end probe.
        highest = max(polled_peak, max(values))
        return dict(baseline=values[0], peak=highest, final=values[-1],
                    drop_from_peak=highest - values[-1], change_from_baseline=values[-1] - values[0])

    # Fit comparable post-GC samples, excluding transient worker peaks. Use
    # elapsed seconds, not round numbers, because maintenance cost can vary.
    points = [(t, b) for t, b in zip(elapsed[1:], rss[1:], strict=True) if b is not None]
    tail = [(t, b) for t, b in points if t >= elapsed[-1] / 2]
    segments, plateau = _rss_segments(points, elapsed[-1])
    before, after, wal, shm = disks[-1]
    return dict(
        schema_version=2, measured_rounds=len(elapsed) - 1, elapsed_seconds=round(elapsed[-1], 3),
        poll_samples=samples, peak_cached_sheets=cached, rss_bytes=resource(rss, peak[0]),
        win32_handles=resource(handles, peak[1]), tail_rss_samples=len(tail),
        tail_rss_slope_mib_per_min=_rss_slope(tail), rss_segments=segments, rss_plateau=plateau,
        max_temporary_entries=max(temporary),
        sqlite_bytes=dict(baseline_after=disks[0][1], final_before=before, final_after=after,
                          final_reclaimed=before - after, final_wal=wal, final_shm=shm,
                          max_wal_after=max(d[2] for d in disks)),
    )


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


def sqlite_probe():
    """Process-wide SQLite allocator, including caches. Only inspect a loaded Windows runtime."""
    if sys.platform == "win32":
        import ctypes
        from ctypes.wintypes import HMODULE, LPCWSTR
        try:
            module = ctypes.WinDLL("kernel32").GetModuleHandleW
            module.argtypes, module.restype = [LPCWSTR], HMODULE
            handle = module("sqlite3.dll")
            if handle:
                used = ctypes.CDLL(None, handle=handle).sqlite3_memory_used
                used.argtypes, used.restype = [], ctypes.c_int64
                if used() > 0:
                    return used
        except (OSError, AttributeError):
            pass
    return lambda: None


def profile_sample(index, sqlite_bytes, cache):
    """Sample after collection. Keep no snapshots, test documents, paths or model inputs."""
    live, peak = tracemalloc.get_traced_memory()
    print("Mixed diagnostic", json.dumps(dict(
        round=index, python_live=live, python_peak=peak, tracer_bytes=tracemalloc.get_tracemalloc_memory(),
        gc_objects=len(gc.get_objects()), sqlite_allocated=sqlite_bytes(), quality_entries=len(quality_index._entries),
        quality_budget_used=quality_index._used, preview_tokens=len(storage_cleanup._previews),
        offset_indexes=len(cache))), flush=True)


class ProcessProbeTests(unittest.TestCase):
    def test_mixed_profile_is_separate_from_uninstrumented_trend_reports(self):
        plan, rest = soak_options(["--mixed", "--profile", "--minutes", "5", "-v"])
        self.assertTrue(plan.profile)
        self.assertEqual((plan.minutes, rest), (5, ["-v"]))
        for args in (["--profile"], ["--mixed", "--profile", "--report-json", "profile.json"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                soak_options(args)
        with patch.object(sys, "platform", "other"):
            self.assertIsNone(sqlite_probe()())
        with patch("sys.stdout", new_callable=StringIO) as out:
            profile_sample(1, lambda: 712, [None, None])
        item = json.loads(out.getvalue().removeprefix("Mixed diagnostic "))
        self.assertEqual((item["round"], item["offset_indexes"], item["sqlite_allocated"]), (1, 2, 712))
        self.assertTrue(all(type(v) is int for v in item.values()))

    def test_handle_probe_can_inspect_a_file_before_its_name_is_set(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with FileIO(root / "probe", "wb") as stream, patch.object(gc, "get_objects", return_value=[stream]):
                fd = stream.fileno()
                self.assertEqual(open_files(root), {(fd, Path("probe"))})
                del stream.name
                info = os.fstat(fd)
                self.assertEqual(open_files(root), {(fd, info.st_dev, info.st_ino)})

    def test_file_probe_matches_full_gc_inventory_including_live_and_closed_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with FileIO(root / "open", "wb") as raw, (root / "second").open("wb") as buffered:
                with FileIO(root / "closed", "wb"):
                    pass
                expected = {(raw.fileno(), Path("open")), (buffered.fileno(), Path("second"))}
                current = open_files(root)
                self.assertEqual({entry for entry in current if len(entry) == 2}, expected)
                with patch.object(gc, "get_referrers", return_value=[]):
                    self.assertEqual(current, open_files(root))
                if FileIO in gc.get_referents(raw):
                    with patch.object(gc, "get_objects", side_effect=AssertionError("full heap list")):
                        self.assertEqual(current, open_files(root))

    def test_soak_rounds_are_explicit_bounded_and_do_not_consume_unittest_flags(self):
        self.assertEqual(soak_options(["-v"]), (SoakPlan(3), ["-v"]))
        self.assertEqual(soak_options(["--long", "-q"]), (SoakPlan(12), ["-q"]))
        self.assertEqual(soak_options(["--rounds=3"]), (SoakPlan(3), []))
        self.assertEqual(soak_options(["--rounds", "100"]), (SoakPlan(100), []))
        args = ["-v", "--rounds", "50", "BatchSoakTests"]
        self.assertEqual(soak_options(args), (SoakPlan(50), ["-v", "BatchSoakTests"]))
        for args in ("--rounds", "--rounds 2", "--rounds=-1", "--rounds 101", "--rounds 3.5",
                     "--rounds 50 --long", "--rounds 10 --rounds 20", "--rounds 0", "--rounds no"):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as err:
                soak_options(args.split())
            self.assertEqual(err.exception.code, 2)

    def test_mixed_duration_is_opt_in_and_checked_after_completed_rounds(self):
        self.assertEqual(soak_options(["--mixed"]), (SoakPlan(12, mixed=True), []))
        plan, flags = soak_options(["--mixed", "--rounds", "8", "-v"])
        self.assertEqual((plan, flags), (SoakPlan(8, mixed=True), ["-v"]))
        self.assertFalse(plan.pending(8, 0))
        plan, _ = soak_options(["--mixed", "--minutes=60"])
        self.assertTrue(plan.pending(2, 3601))
        self.assertTrue(plan.pending(101, 3599))
        self.assertFalse(plan.pending(101, 3600))
        for args in ("--minutes 1", "--mixed --minutes 0", "--mixed --minutes 61", "--mixed --minutes 1 --long",
                     "--mixed --minutes 2 --rounds 5", "--mixed --minutes 1 --minutes 2"):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as err:
                soak_options(args.split())
            self.assertEqual(err.exception.code, 2)

    def test_mixed_trend_uses_the_second_half_of_elapsed_time_and_includes_idle_peaks(self):
        summary = mixed_summary(
            [0, 24, 36, 50, 90, 120], [x * _MIB for x in (110, 181, 160, 155, 100, 97)],
            [301, 303, 311, 304, 302, 298], [(550, 440, 0, 32)] * 5 + [(700, 500, 0, 32)],
            [0] * 6, 950, (189 * _MIB, 310), 32)
        self.assertEqual((summary["measured_rounds"], summary["tail_rss_samples"]), (5, 2))
        self.assertEqual(summary["tail_rss_slope_mib_per_min"], -6)
        self.assertEqual(summary["rss_bytes"]["drop_from_peak"], 92 * _MIB)
        self.assertEqual(summary["win32_handles"], dict(baseline=301, peak=311, final=298,
                                                      drop_from_peak=13, change_from_baseline=-3))
        self.assertEqual(summary["sqlite_bytes"]["final_reclaimed"], 200)

    def test_time_thirds_count_boundaries_once_without_warmup_or_missing_samples(self):
        elapsed = [0, 30, 60, 300, 320, 330, 600, 660, 900]
        rss = [999*_MIB, 2*_MIB, None, 11*_MIB, None, None, 9*_MIB, 6*_MIB, 2*_MIB]
        result = mixed_summary(elapsed, rss, [None]*9, [(1, 1, 0, 0)]*9, [0]*9, 70, (None, None), 4)
        self.assertEqual(result["schema_version"], 2)
        self.assertEqual(result["rss_segments"], {
            "early": dict(samples=2, span_seconds=270, slope_mib_per_min=2, range_bytes=9*_MIB),
            "middle": dict(samples=1, span_seconds=0, slope_mib_per_min=None, range_bytes=0),
            "late": dict(samples=2, span_seconds=240, slope_mib_per_min=-1, range_bytes=4*_MIB),
        })
        self.assertIsNone(result["rss_plateau"])
        self.assertEqual(result["tail_rss_samples"], 3)
        fractional, _ = _rss_segments([(0.7, _MIB)], 0.7)
        self.assertEqual(fractional["late"]["samples"], 1)
        empty, plateau = _rss_segments([], 900)
        self.assertIsNone(plateau)
        for window in empty.values():
            self.assertEqual(window, dict(samples=0, span_seconds=0, slope_mib_per_min=None, range_bytes=None))

    def test_plateau_requires_late_coverage_and_bounds_both_trend_and_spikes(self):
        def observe(*, rate=0, duration=900, span=240, count=13, spike=0):
            points = []
            for i in range(count):
                dt = span * i / (count - 1)
                bump = spike if i == count // 2 else 0
                points.append((duration - span + dt, round((100 + rate * dt / 60 + bump) * _MIB)))
            return _rss_segments(points, duration)[1]

        self.assertIsNone(observe(count=11))
        self.assertIsNone(observe(span=239))
        self.assertIsNone(observe(duration=600, span=179))
        self.assertIs(observe(duration=600, span=180, count=12), True)
        self.assertIs(observe(rate=.25), True)
        self.assertIs(observe(rate=-.25), True)
        self.assertIs(observe(rate=.26), False)
        self.assertIs(observe(rate=-.26), False)
        self.assertIs(observe(spike=4), True)
        self.assertIs(observe(spike=4.01), False)

    def test_mixed_binding_uses_the_effective_plan_and_rechecks_source_after_measurement(self):
        fixed = SoakPlan(mixed=True)
        with patch.object(tracemalloc, "is_tracing", return_value=False):
            initial = _mixed_binding(fixed)
            again = _mixed_binding(fixed._replace(report_json=Path("private-test.json")))
            timed = _mixed_binding(fixed._replace(minutes=3))
            bound = _bind_summary({"schema_version": 2}, fixed, initial)
            self.assertEqual(bound, dict(initial, schema_version=3))
            self.assertEqual(initial, again)
            self.assertNotIn("private-test", json.dumps(again))
            self.assertEqual(timed["baseline_sha256"], initial["baseline_sha256"])
            self.assertNotEqual(timed["workload_sha256"], initial["workload_sha256"])
            with self.assertRaisesRegex(ValueError, "changed"):
                _bind_summary({}, fixed, dict(initial, baseline_sha256="0" * 64))
            with self.assertRaisesRegex(ValueError, "changed"):
                _bind_summary({}, fixed, timed)
        with patch.object(tracemalloc, "is_tracing", return_value=True), self.assertRaises(ValueError):
            _mixed_binding(fixed)

    def test_mixed_report_is_optional_anonymous_and_refuses_to_replace_data(self):
        summary = mixed_summary([0, 1, 2, 3], [None] * 4, [None] * 4, [(550, 440, 0, 0)] * 4,
                                [0] * 4, 30, (None, None), 32)
        for key in ("rss_bytes", "win32_handles", "tail_rss_slope_mib_per_min"):
            self.assertIsNone(summary[key])
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "趋势-private.json"
            args = ["--mixed", "--minutes", "5", "--report-json", str(target)]
            plan, flags = soak_options([*args, "-v"])
            self.assertEqual((plan.report_json, plan.minutes, flags), (target, 5, ["-v"]))
            self.assertFalse(target.exists())
            with self.assertRaisesRegex(ValueError, "bindings"):
                write_trend(target, summary)
            with patch.object(tracemalloc, "is_tracing", return_value=False):
                summary.update(_mixed_binding(SoakPlan(mixed=True)), schema_version=3)
            with patch("os.fsync", side_effect=OSError), self.assertRaises(OSError):
                write_trend(target, summary)
            self.assertEqual(list(target.parent.iterdir()), [])
            write_trend(target, summary)
            with self.assertRaises(ValueError):
                write_trend(target, {})
            raw = target.read_text(encoding="utf-8")
            self.assertEqual(json.loads(raw), summary)
            self.assertNotIn("private", raw)
            self.assertNotIn(folder, raw)
            self.assertNotIn(os.environ["A23_API_TOKEN"], raw)
            for invalid in (args, args[-2:], args + args[-2:], args[:-1] + ["invalid.txt"],
                            args[:-1] + [str(target.parent / "missing" / "save.json")]):
                with self.subTest(invalid=invalid), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as err:
                    soak_options(invalid)
                self.assertEqual(err.exception.code, 2)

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
    # Building a list of the whole application heap (~450k objects) once
    # per sample can itself grow the working set. Ask GC for direct FileIO
    # referrers. Verify traversal with a closed sentinel on this interpreter
    # and fall back to the original inventory if type links are unavailable.
    sentinel = FileIO.__new__(FileIO)
    candidates = gc.get_referrers(FileIO)
    if not any(item is sentinel for item in candidates):
        candidates = gc.get_objects()
    handles = set()
    for item in candidates:
        if type(item) is not FileIO or item.closed:
            continue
        # The server thread can be opening a file (fd set before name) or
        # closing it while we scan. Count unnamed regular files by identity.
        name = getattr(item, "name", None)
        try:
            fd = item.fileno()
            if name is None or isinstance(name, int):
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode):
                    handles.add((fd, info.st_dev, info.st_ino))
            elif isinstance(name, (str, os.PathLike)):
                path = Path(name)
                if path.is_relative_to(root):
                    handles.add((fd, path.relative_to(root)))
        except (ValueError, OSError):
            if not item.closed:
                raise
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
        self.db_path = Path(self.engine.url.database)
        self.assertEqual(self.db_path.parent, self.root)
        with self.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE soak_space (payload BLOB)")
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.scratch)))
        self.enterContext(patch.dict(os.environ, {
            "A23_MAX_CONCURRENT_TASKS": "2", "A23_DAILY_REQUEST_BUDGET": "0",
            "A23_BATCH_HISTORY_LIMIT": str(_HISTORY_LIMIT),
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
            code = getattr(context.original_exception, "sqlite_errorcode", 0)
            if (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self.lock_errors.append((code, (context.statement or "").split()[:3]))

        event.listen(self.engine, "handle_error", record_error)
        self.addCleanup(event.remove, self.engine, "handle_error", record_error)

    def model(self, request):
        self.calls.append("unexpected")
        self.fail("Native Excel parsing should not request a model")

    def mixed_model(self, request):
        self.assertEqual((request.url.host, request.url.path), ("127.0.0.1", "/v1/chat/completions"))
        prompt = json.loads(request.content)["messages"][-1]["content"]
        if "Paper: A001 12 and P002 0" in prompt:
            self.calls.append("pdf")
            rows = [{"ID": "A001", "Amount": 12}, {"ID": "P002", "Amount": 0}]
        else:
            self.assertIn("A001 | 10", prompt)
            self.assertIn("W002 | 8", prompt)
            self.calls.append("docx")
            rows = [{"ID": "A001", "Amount": 10}, {"ID": "W002", "Amount": 8}]
        return acceptance.OfflineAcceptanceTests.model_response(rows)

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

    def duplicates(self, task, peer, version=3):
        prefix = "/results/duplicates/"
        criteria = dict(fields=["ID"], items=[dict(task_id=task, version=version), dict(task_id=peer, version=0)])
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

    def maintain(self, expected=_BATCHES):
        outputs = list(self.history.glob("Batch_Export_*.xlsx"))
        self.assertEqual(len(outputs), expected)
        old = time.time() - 45 * 86400
        for path in outputs:
            os.utime(path, (old, old))
        preview = self.api("/storage/preview")
        self.assertCountEqual([f["name"] for f in preview["candidates"]], [p.name for p in outputs])
        result = self.api("/storage/cleanup", json={"token": preview["token"]})
        self.assertEqual((result["deleted"], result["failed"]), (expected, 0))
        # Exercise real reclamation every round without deleting retained
        # business records. Only the isolated test DB contains this table.
        with closing(sqlite3.connect(self.db_path, timeout=0)) as db:
            with db:
                db.execute("INSERT INTO soak_space VALUES (zeroblob(?))", (_RECLAIM_FIXTURE,))
                db.execute("DELETE FROM soak_space")
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))
            page_size, = db.execute("PRAGMA page_size").fetchone()
            free, = db.execute("PRAGMA freelist_count").fetchone()
            self.assertGreaterEqual(free * page_size, _RECLAIM_FIXTURE)
        before = self.db_path.stat().st_size
        compacted = self.api("/storage/vacuum", method="POST")
        # Inspect the files before the independent checkpoint in verify_idle:
        # it must not hide a VACUUM that left its compacted pages in the log.
        after = self.db_path.stat().st_size
        wal, shm = (Path(str(self.db_path) + suffix) for suffix in ("-wal", "-shm"))
        wal_bytes = wal.stat().st_size if wal.exists() else 0
        shm_bytes = shm.stat().st_size if shm.exists() else 0
        self.assertEqual(wal_bytes, 0)
        self.assertFalse(Path(str(self.db_path) + "-journal").exists())
        health = compacted["database_health"]
        self.assertEqual(health["freelist_count"], 0)
        self.assertEqual(health["page_count"] * health["page_size"], after)
        self.assertEqual(compacted["vacuum"], dict(before_bytes=before, after_bytes=after,
                                                  reclaimed_bytes=before - after))
        self.assertGreaterEqual(before - after, _RECLAIM_FIXTURE // 2)
        audit = compacted["recent_cleanups"][0]
        self.assertEqual((audit["action"], audit["bytes"], audit["failed"]), ("vacuum", before - after, 0))
        return before, after, wal_bytes, shm_bytes

    def verify_idle(self, count, files_per_batch=2):
        # Do not dispose the pool, clear caches, or restart the service between rounds.
        # Request-scoped dependency cleanup can follow the last response byte.
        deadline = time.monotonic() + 3
        while self.engine.pool.checkedout() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(self.lock_errors, [], f"SQLite lock by batch {count}: {self.lock_errors}")
        self.assertEqual(self.calls, [])
        with closing(sqlite3.connect(self.engine.url.database, timeout=0)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT count(*) FROM parse_task_owners").fetchone(), (0,))
            # The post-parse hook prunes only finished history indexes. Check
            # after both batches and maintenance, not during the parallel jobs.
            visible, = db.execute("SELECT count(*) FROM parse_batches WHERE mode != 'removed'").fetchone()
            self.assertEqual(visible, min(count, _HISTORY_LIMIT))
            self.assertEqual(db.execute("SELECT count(*) FROM result_revisions").fetchone(), (count,))
            self.assertEqual(db.execute("SELECT count(*) FROM duplicate_reviews").fetchone(), (count,))
            if files_per_batch == 3:
                self.assertEqual(db.execute("SELECT count(*) FROM revision_finance_rules").fetchone(), (3 * count,))
            # Do not intern every filename again via pathlib on every sample.
            # The probe itself would grow CPython's global string table.
            sources = {p for p, in db.execute("SELECT file_path FROM parse_tasks")}
        self.assertEqual(len(sources), count * files_per_batch)
        # Referenced uploads, the SQLite files and the reusable empty spool
        # directory are persistent state. No output or working file may remain.
        spool = self.history / ".a23-temp"
        leftovers = list(self.scratch.iterdir())
        if spool.exists():
            leftovers.extend(spool.iterdir())
        self.assertEqual(leftovers, [])
        entries = {os.path.join(self.history, name) for name in os.listdir(self.history)}
        self.assertEqual(entries, sources | ({str(spool)} if spool.exists() else set()))
        self.assertEqual(open_files(self.root) - self.initial_handles, set())
        return len(leftovers)

    def mixed_batch(self, files, rule):
        batch = self.api("/llm/parse/batch", files=files)["batch_id"]
        jobs = self.settle("/batches/" + batch)["tasks"]
        self.assertEqual([job["status"] for job in jobs], ["parsed"] * 3, jobs)
        self.assertCountEqual(self.calls, ["pdf", "docx"])
        self.calls.clear()
        ledger, word, pdf = (job["task_id"] for job in jobs)
        path = f"/task/{ledger}/result/quality"
        issues = self.api(path, json=dict(version=0, code="business", rules=[rule]))
        self.assertEqual([r["row"] for r in issues["rows"]], [0])
        for version, amount in enumerate((80, 90)):
            item = dict(task_id=ledger, version=version, changes=[dict(row=3, field="Paid", value=amount)],
                        confirmed=[0], finance_rules=[rule], finance_review_date=rule["as_of"])
            self.api("/results/revisions", json={"items": [item]})
        self.api("/results/rollback", json={"items": [dict(task_id=ledger, version=2, target_version=1)]})
        audit = dict(row=0, rule=0, version=3, source="snapshot", format="json")
        report = self.api(path, json=dict(version=3, audit=audit))["audit"]
        self.assertEqual((report["currency"], report["paid"], report["refund"], report["overdue"]),
                         ("CNY", "90", "20", "10"))
        self.duplicates(word, pdf, version=0)
        response = self.client.get("/export/excel/batch", params={"task_ids": ",".join([ledger, word, pdf])})
        response.raise_for_status()
        with BytesIO(response.content) as stream, closing(load_workbook(stream, read_only=True)) as book:
            rows = list(book.active.values)
        self.assertEqual(len(rows), 13)
        self.assertEqual(rows[4][rows[0].index("Paid")], 80)
        self.assertEqual([r[rows[0].index("ID")] for r in rows[-4:]], ["A001", "W002", "A001", "P002"])

    def test_mixed_batch_and_concurrent_segments(self):
        from backend.embedded import excel_backend as excel
        from tests.test_business_benchmark import word_table
        from tests.test_business_scale import OffsetCacheProbe, ProcessWindow, checked_segment, complex_trace_books

        binding = _mixed_binding(_PLAN) if _PLAN.mixed and not _PLAN.profile else None
        self.model = self.mixed_model
        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        case = json.loads(Path(__file__).with_name("finance_cases.json").read_text(encoding="utf-8"))["audit"]
        book = Workbook()
        for row in [case["columns"], *case["rows"]]:
            book.active.append(row)
        contract = word_table([("ID", "Amount"), ("A001", "10"), ("W002", "8")])
        files = [("files", ("分期.xlsx", acceptance.office_bytes(book))), ("files", ("合同.docx", contract)),
                 ("files", ("发票.pdf", acceptance.source_pdf()))]
        cache = OffsetCacheProbe()
        self.enterContext(patch.object(excel.excel_segments, "_cache", cache))
        folder = self.root / "trace"
        folder.mkdir()
        if _PLAN.mixed:
            workload = _source_verifier().mixed_settings(minutes=_PLAN.minutes, rounds=_PLAN.rounds)["workload"]
            books, sheets = workload["books"], workload["sheets_per_book"]
            rows, workers = workload["rows_per_sheet"], workload["workers"]
            window = workload["window_rows"]
            # The remaining protocol settings are also used by the quick
            # and diagnostic variants. Guard against diverging declarations.
            self.assertEqual(workload["history_limit"], _HISTORY_LIMIT)
            self.assertEqual(workload["reclaim_bytes"], _RECLAIM_FIXTURE)
            self.assertEqual(workload["parse_slots"], int(os.environ["A23_MAX_CONCURRENT_TASKS"]))
            self.assertEqual(workload["quality_cache_mib"], int(os.environ["A23_QUALITY_CACHE_MIB"]))
            self.assertEqual((workload["cache_sheets"], workload["warmup"]), (32, 1))
        else:
            books, sheets, rows, workers, window = 2, 2, 160, 2, 16
            self.enterContext(patch.object(excel.excel_segments, "_BUILD_FROM", 128))
        paths = [folder / f"账本-{i}.xlsx" for i in range(books)]
        complex_trace_books(paths, sheets, rows)
        readers = self.enterContext(ThreadPoolExecutor(max_workers=workers))

        def read_window(slot, index):
            # checked_segment also returns the HTML for the separate LRU
            # rebuild test. Avoid retaining 40 verified pages in Futures
            # throughout the rest of the batch and database maintenance.
            checked_segment(self, excel, paths, rows, window, slot, index)

        def cycle(index):
            before = cache.writes
            # Run real segmented reads during HTTP processing, then join
            # them before testing exclusive maintenance and idle resources.
            windows = [readers.submit(read_window, slot, index)
                       for slot in range(books * sheets)]
            self.mixed_batch(files, case["rule"])
            for window in windows:
                window.result(timeout=30)
            self.assertEqual(len(cache), min(books * sheets, 32))
            self.assertEqual(cache.peak, len(cache))
            self.assertGreaterEqual(cache.writes - before, books * sheets - (32 if index else 0))
            self.assertEqual(set(folder.iterdir()), set(paths))
            disk = self.maintain(expected=1)
            return disk, self.verify_idle(index + 1, files_per_batch=3)

        if _PLAN.profile:
            # The tracer's own arenas must be present at warm-up. Starting
            # halfway would count the act of enabling it as product growth.
            sqlite_bytes = sqlite_probe()
            if not tracemalloc.is_tracing():
                tracemalloc.start(1)
                self.addCleanup(tracemalloc.stop)
        warm, warm_leftovers = cycle(0)
        if not _PLAN.mixed:
            return
        gc.collect()
        if _PLAN.profile:
            profile_sample(0, sqlite_bytes, cache)
        monitor = ProcessWindow()
        rss, handles = ([value] for value in monitor.baseline)
        elapsed, disks, temporary = [0.0], [warm], [warm_leftovers]
        threads = [threading.active_count()]
        print("Mixed warm-up RSS/handles", monitor.baseline, "SQLite bytes before/after/WAL/SHM", warm, flush=True)
        start = time.monotonic()
        measured = 0
        sampler = self.pool.submit(monitor.poll)
        try:
            while _PLAN.pending(measured, time.monotonic() - start):
                measured += 1
                disk, leftovers = cycle(measured)
                gc.collect()
                if _PLAN.profile:
                    profile_sample(measured, sqlite_bytes, cache)
                with monitor.lock:
                    current = monitor.probe()
                elapsed.append(time.monotonic() - start)
                disks.append(disk)
                temporary.append(leftovers)
                rss.append(current[0])
                handles.append(current[1])
                threads.append(threading.active_count())
                print("Mixed", measured, "elapsed s", round(elapsed[-1], 3),
                      "RSS/handles", current, "threads", threads[-1], "SQLite bytes before/after/WAL/SHM", disk,
                      "temporary entries", leftovers, flush=True)
                # Count retained source and revision growth separately from the 128 KiB churn fixture.
                self.assertLessEqual(disk[1] + disk[3] - warm[1] - warm[3], measured * 2 * _DB_BYTES_PER_BATCH)
                if None not in rss:
                    self.assertFalse(excessive_growth(rss, _RSS_BUDGET, _RSS_STEP), rss)
                if None not in handles:
                    self.assertFalse(excessive_growth(handles, _HANDLE_BUDGET, 1, threads), handles)
        finally:
            monitor.stop.set()
            sampler.result(timeout=5)
        print("Mixed measured rounds", measured, "samples", monitor.samples, "peak RSS/handles", monitor.peak,
              "peak cached sheets", cache.peak)
        self.assertGreater(monitor.samples, measured)
        if sys.platform == "win32":
            self.assertNotIn(None, rss)
            self.assertNotIn(None, handles)
        if None not in rss:
            self.assertLess(monitor.peak[0] - rss[0], 96 * _MIB)
        if None not in handles:
            self.assertLessEqual(monitor.peak[1] - handles[0], 80)
        summary = mixed_summary(elapsed, rss, handles, disks, temporary, monitor.samples, monitor.peak, cache.peak)
        if binding:
            summary = _bind_summary(summary, _PLAN, binding)
        print("Mixed trend" if binding else "Mixed diagnostic summary", json.dumps(summary, allow_nan=False), flush=True)
        if _PLAN.report_json:
            write_trend(_PLAN.report_json, summary)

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
        disk, temporary = [], []
        for index in range(_PLAN.rounds + 1):
            if own_trace:
                tracemalloc.reset_peak()
                start = tracemalloc.get_traced_memory()[0]
            jobs = [self.pool.submit(self.api, "/llm/parse/batch", files=self.files, data={"sheet_name": "Data"})
                    for _ in range(_BATCHES)]
            for offset, job in enumerate(jobs):
                self.consume(job.result(timeout=30)["batch_id"], 100 + index * _BATCHES + offset)
            disk.append(self.maintain())
            # Exclude the test's enumeration of all open streams from peak use.
            if own_trace:
                peaks.append(tracemalloc.get_traced_memory()[1] - start)
            temporary.append(self.verify_idle((index + 1) * _BATCHES))
            gc.collect()
            samples.append(tracemalloc.get_traced_memory()[0])
            native.append(probe())
            threads.append(threading.active_count())
        rss, handles = zip(*native)
        before, after, wal, shm = zip(*disk)
        if __name__ == "__main__":
            print("Python live KiB (warm-up, then measured rounds)", [s // 1024 for s in samples])
            if peaks:
                print("Python peak above round start KiB", [p // 1024 for p in peaks])
            print("Process RSS KiB", [s // 1024 for s in rss] if None not in rss else "unavailable")
            print("Windows process handles", list(handles) if None not in handles else "unavailable")
            print("Python threads", threads)
            print("SQLite main KiB before VACUUM (includes freed test pages)", [b // 1024 for b in before])
            print("SQLite main KiB after VACUUM", [a // 1024 for a in after])
            print("SQLite reclaimed KiB", [(b - a) // 1024 for b, a in zip(before, after)])
            print("SQLite WAL bytes after VACUUM", list(wal))
            print("SQLite SHM KiB after VACUUM", [s // 1024 for s in shm])
            print("Temporary entries after cleanup", temporary)
        for index in range(1, len(disk)):
            self.assertLessEqual(after[index] + shm[index] - after[0] - shm[0],
                                 index * _BATCHES * _DB_BYTES_PER_BATCH, ("SQLite bytes", index, disk[index]))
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
    _PLAN, remaining = soak_options(sys.argv[1:])
    target = "BatchSoakTests.test_mixed_batch_and_concurrent_segments" if _PLAN.mixed else None
    unittest.main(argv=[sys.argv[0], *remaining], defaultTest=target)
