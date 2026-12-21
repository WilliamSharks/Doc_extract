"""Two synthetic settlement ledgers over a private loopback server.

Run python -B -W default -m tests.test_business_scale -v for measurements.
Append --large to raise the measured batch from 384 to 1,200 detail rows.
Use --trace-10k instead for the separate 10,000-row XLSX tracing benchmark.
Use --trace-50k to measure extraction, random jumps, all segments and concurrent readers.
Use --trace-lru to alternate among 40 worksheets of 50,000 rows across ten files.
Use --trace-complex for twelve rounds with formula caches, formats and merged cells.
Use --trace-history for 3,000 retained batches and 6,000 revised tasks in a private WAL database.
Use --trace-disk for 3,000 expired files, a locked file, an interruption and a fresh cleanup.
"""
import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import csv
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
import gc
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
import sys
import tempfile
from threading import Barrier, Event, Lock
import time
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from tests import test_offline_acceptance as acceptance
from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from tests.test_batch_soak import excessive_growth, open_files, process_probe
from tests.test_business_benchmark import LEDGER, PAYMENTS
from backend import quality_index


_ROWS = 384
_TRACE_10K = False
_TRACE_50K = False
_TRACE_LRU = False
_TRACE_COMPLEX = False
_TRACE_HISTORY = False
_TRACE_DISK = False
_MIB = 1024 * 1024
_MASK = "#,##0.00;(#,##0.00)"
_CURRENCIES = ("CNY", "USD", "EUR")
_DETAIL = "分期明细"
_GROUPED = (*PAYMENTS[:3], *(f"结算 / {name}" for name in PAYMENTS[3:]))


def ledgers(count):
    """Only the first CNY debit per contract is repeated across both files."""
    files, expected = [], []
    for label, entries in (
        ("合同", [(1, "CNY", 1), (2, "CNY", 1), (1, "USD", -1), (2, "EUR", 1)]),
        ("结算", [(1, "CNY", 1), (2, "USD", 1), (1, "USD", 1), (2, "EUR", -1)]),
    ):
        book = Workbook()
        sheet = book.active
        sheet.append(LEDGER)
        for i in range(count // 8):
            key = f"CT-{i:05}"
            for index, (period, currency, sign) in enumerate(entries):
                net = sign * (1000 + i)
                amounts = [Decimal(net * rate) / 100 for rate in (100, 13, 113)]
                sheet.append([key, period, currency, *amounts])
                row = i * len(entries) + index + 2
                sheet.cell(row, 2).number_format = "00"
                for col in (4, 5, 6):
                    sheet.cell(row, col).number_format = _MASK
                text = [f"({-x:,.2f})" if x < 0 else f"{x:,.2f}" for x in amounts]
                expected.append((key, f"{period:02}", currency, *text))
        files.append(("files", (label + ".xlsx", acceptance.office_bytes(book))))
    return files, expected


def trace_workbook(count):
    """Same invoices on two sheets, with a date filter that removes the merge anchors."""
    book = Workbook()
    expected = []
    book.active.title = "东区"
    for sheet in (book.active, book.create_sheet("西区")):
        sheet.append(["批次", "日期", "单号", "结算", None, "零差额"])
        sheet.append([None, None, None, "实收", "应收"])
        for ref in ("A1:A2", "B1:B2", "C1:C2", "D1:E1", "F1:F2"):
            sheet.merge_cells(ref)
        for i in range(count // 8):
            first = 3 + 5 * i
            for j in range(4):
                row = first + j
                amount = i * 10 + j
                sheet.append([f"B-{i:03}" if not j else None, f"2026-01-0{j+1}",
                              f"INV-{amount:06}", amount, amount, 0])
                if j in (1, 2):
                    expected.append((sheet.title, row, first))
            sheet.row_dimensions[first + 1].hidden = True
            sheet.merge_cells(f"A{first}:A{first + 3}")
            sheet.append([])
        sheet.auto_filter.ref = f"A2:F{sheet.max_row}"
    return acceptance.office_bytes(book), expected


def complex_trace_books(paths, sheets, rows):
    """Reuse one XML fixture. openpyxl does not write calculated formula caches."""
    book = Workbook()
    book.active.title = "分期0"
    for tab in range(1, sheets):
        book.create_sheet(f"分期{tab}")
    sheet = book.active
    sheet.append(["批次", "单号", "退款", "税率", "差额", "日期", "原值", "序号"])
    styles = []
    for col, mask in enumerate(("00000000", '"¥"#,##0.00;("¥"#,##0.00)', "0.00%", _MASK, "yyyy-mm-dd"), 1):
        cell = sheet.cell(2, col)
        cell.number_format = mask
        styles.append(cell.style_id)
    batch, currency, percent, amount, date = styles
    # Every fourth A cell is a cached formula spanning four rows. An
    # indexed jump to e.g. row 129 lands inside A126:A129, not at its root.
    data, merges = [], []
    for n in range(2, rows + 1):
        key = f"BOOK{n:05}"
        anchor = ""
        if n % 4 == 2:
            anchor = f'<c r="A{n}" s="{batch}"><f>B{n}</f><v>{key}</v></c>'
            merges.append(f'<mergeCell ref="A{n}:A{min(n+3, rows)}"/>')
        data.append(f'<row r="{n}">{anchor}<c r="B{n}"><v>{key}</v></c>'
                    f'<c r="C{n}" s="{currency}"><f>-B{n}</f><v>-{key}</v></c>'
                    f'<c r="D{n}" s="{percent}"><v>0.125</v></c>'
                    f'<c r="E{n}" s="{amount}"><f>B{n}+C{n}</f><v>0</v></c>'
                    f'<c r="F{n}" s="{date}"><v>46023</v></c>'
                    f'<c r="G{n}" s="{amount}"><v>-1234.567</v></c><c r="H{n}"><v>{n}</v></c></row>')
    with ZipFile(BytesIO(acceptance.office_bytes(book))) as base:
        header = base.read("xl/worksheets/sheet1.xml").split(b'</row>', 1)[0] + b'</row>'
        header = header.replace(b'A1:H2"', f'A1:H{rows}"'.encode())
        xml = header + "".join(data).encode() + b'</sheetData>' + (
            f'<mergeCells count="{len(merges)}">{"".join(merges)}</mergeCells></worksheet>').encode()
        for i, path in enumerate(paths):
            with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
                for name in base.namelist():
                    match = re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", name)
                    if match:
                        slot = (int(match[1]) - 1) * len(paths) + i
                        archive.writestr(name, xml.replace(b"BOOK", str(slot + 1).encode()))
                    else:
                        archive.writestr(name, base.read(name))


def complex_values(slot, n, *, physical):
    base = (slot + 1) * 100_000
    anchor = n - (n - 2) % 4
    batch = "" if physical and n != anchor else f"{base + anchor:08}"
    return (batch, str(base + n), f"(¥{base+n:,.2f})", "12.50%", "0.00", "2026-01-01", "(1,234.567)", str(n))


_SEGMENT_CELLS = re.compile(r'data-source-cell="分期(\d+)!([A-H])(\d+)"[^>]*>([^<]*)</td>')


def checked_segment(case, excel, paths, rows, limit, slot, turn=0):
    """Share the same physical-cell oracle between the LRU and mixed workload tests."""
    tab, index = divmod(slot, len(paths))
    path = paths[index]
    low = max(128, rows // 2)
    offset = low + ((slot - 1) * 97 + turn * 7919) % (rows - limit - low + 1)
    page = excel.excel_source_segment(path, path.name, sheet=tab, offset=offset, limit=limit)
    case.assertFalse(page["truncated"])
    case.assertEqual(page["next_offset"], offset + limit if offset + limit < rows else None)
    expected = [(str(tab), col, str(n), value) for n in range(offset + 1, offset + limit + 1)
                for col, value in zip("ABCDEFGH", complex_values(slot, n, physical=True), strict=True)]
    case.assertEqual(_SEGMENT_CELLS.findall(page["html"]), expected)
    return page["html"]


def excel_template():
    book = Workbook()
    summary = book.active
    summary.title = "各币种汇总"
    sheet = book.create_sheet(_DETAIL)
    sheet.append([*PAYMENTS[:3], "结算", None, None, "差额"])
    sheet.append([None, None, None, *PAYMENTS[3:]])
    for ref in ("A1:A2", "B1:B2", "C1:C2", "D1:F1", "G1:G2", "A4:F4"):
        sheet.merge_cells(ref)
    for col in "DEF":
        sheet[col + "3"].number_format = _MASK
    sheet["G3"] = "=ROUND((F3-D3-E3)*'参数'!$A$1,2)"
    sheet["A4"], sheet["G4"] = "合计", "=COUNTA(A3:A3)"
    for currency in _CURRENCIES:
        summary.append([currency, f'=SUMIF(分期明细!C3:C3,"{currency}",分期明细!F3:F3)'])
    summary.append(["条数", "='分期明细'!$G$4"])
    rates = book.create_sheet("参数")
    rates["A1"], rates.sheet_state = 1, "hidden"
    return acceptance.office_bytes(book)


def word_template():
    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "离线分期对账"
    table = doc.add_table(4, len(LEDGER))
    table.style = "Table Grid"
    for col, name in enumerate(PAYMENTS[:3]):
        table.cell(0, col).merge(table.cell(1, col)).text = name
    table.cell(0, 3).merge(table.cell(0, 5)).text = "结算"
    for col, name in enumerate(PAYMENTS):
        if col >= 3:
            table.cell(1, col).text = name
        p = table.cell(2, col).paragraphs[0]
        p.add_run("{{" + name[:1]).bold = True
        p.add_run(name[1:] + "}}")
    table.cell(3, 0).merge(table.cell(3, 4)).text = "合计"
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "=COUNT(ABOVE)")
    table.cell(3, 5).paragraphs[0]._p.append(field)
    return acceptance.office_bytes(doc)


class ProcessWindow:
    """Sample current RSS and native handles, including short-lived HTTP work."""
    def __init__(self):
        self.probe = process_probe()
        self.baseline = self.probe()
        self.peak = list(self.baseline)
        self.samples = 0
        self.stop = Event()
        self.lock = Lock()

    def sample(self):
        with self.lock:
            for i, value in enumerate(self.probe()):
                if value is not None and self.peak[i] is not None:
                    self.peak[i] = max(self.peak[i], value)
            self.samples += 1

    def poll(self):
        while not self.stop.wait(0.01):
            self.sample()


class OffsetCacheProbe(OrderedDict):
    """Count insertions under the cache lock, including any transient overflow."""
    writes = peak = 0

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.writes += 1
        self.peak = max(self.peak, len(self))


class BusinessScaleUnitTests(unittest.TestCase):
    def test_token_reuse_is_local_to_the_ordered_schema(self):
        from backend import word_template as word

        token = "{{含税金额}}"
        doc = Document()
        stats = word.FillStats()
        records = [
            ({"ID": "A", "Gross Amount": "100"}, "100"),
            ({"ID": "B", "Gross Amount": "200"}, "200"),
            ({"Gross Amount": "300", "ID": "C"}, "300"),
            ({"ID": "D"}, token),
            ({"Gross Amount": "400", "价税合计": "500"}, token),
            ({"Gross Amount": "600", "含税金额": "700"}, "700"),
        ]
        with patch.object(word, "match_headers", wraps=word.match_headers) as matches:
            for record, expected in records:
                p = doc.add_paragraph(token)
                word.replace_text_in_paragraph(p, record, stats)
                self.assertEqual(p.text, expected)
            self.assertEqual(matches.call_count, 5)
            stats.overrides = {"含税金额": ""}
            p = doc.add_paragraph(token)
            word.replace_text_in_paragraph(p, records[-1][0], stats)
            self.assertEqual(p.text, token)
            self.assertEqual(matches.call_count, 5)

    def test_repeated_amounts_use_physical_rows_and_columns(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        book = Workbook()
        sheet = book.active
        sheet.title = "分期 #1"
        sheet.append(LEDGER)
        for i, (key, period, code, amount) in enumerate((
            ("CT-A", 1, "CNY", 100), ("CT-A", 1, "CNY", 100),
            ("CT-A", 2, "USD", -100), ("CT-B", 1, "EUR", 0),
        ), 2):
            sheet.append((key, period, code, amount, 0, amount))
            sheet.cell(i, 2).number_format = "00"
            for col in (4, 5, 6):
                sheet.cell(i, col).number_format = _MASK
        source = acceptance.office_bytes(book)
        filename = "分期.xlsx"
        result = excel.excel_extract_excel_rows(BytesIO(source))
        index = excel.excel__build_xlsx_trace_source(BytesIO(source), filename)["cell_index"]
        score = excel.excel__trace_score_source_row_for_result_row
        locate = excel.excel__trace_find_selector
        with patch.object(excel, score.__name__, wraps=score) as scores, \
                patch.object(excel, locate.__name__, wraps=locate) as searches:
            items = excel.excel_build_trace_items_for_result(result, filename, index)
            self.assertEqual(scores.call_count, 4)
            searches.assert_not_called()
        self.assertEqual([(i["field"], i["source_selector"], i["source_row_selector"]) for i in items],
                         [(field, f"分期 #1!{letter}{n}", f"分期 #1!{n}") for n in range(2, 6)
                          for field, letter in zip(LEDGER, "ABCDEF", strict=True)])
        self.assertEqual([i["value"] for i in items[3::6]], ["100.00", "100.00", "(100.00)", "0.00"])
        # A row offset must not be trusted after filtering, a blank row, or a change of schema.
        for reason, variant in (
            ("filtered", dict(result, date_filter={"applied": True})),
            ("skipped row", dict(result, sheets=[dict(result["sheets"][0], source_row_count=5)])),
            ("different headers", dict(result, columns=list(reversed(LEDGER)))),
        ):
            with self.subTest(reason=reason), patch.object(excel, locate.__name__, wraps=locate) as search:
                actual = excel.excel_build_trace_items_for_result(variant, filename, index)
                def coordinates(records):
                    return {(r["row_index"], r["field"]): r["source_selector"] for r in records}

                # The original records retain their exact addresses across a
                # filter or reordering. Plain JSON copies have no such evidence.
                self.assertEqual(coordinates(actual), coordinates(items))
                copied = json.loads(json.dumps(variant))
                legacy = excel.excel_build_trace_items_for_result(copied, filename, index)
                self.assertEqual([r["source_selector"] for r in legacy[:12]], [""] * 12)
                self.assertEqual(coordinates(legacy[12:]), coordinates(items[12:]))
                search.assert_not_called()

    def test_segmented_source_preview(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        count, limit = (50_000, 200) if _TRACE_50K else (320, 80)
        anchors = excel.excel_segments
        self.enterContext(patch.object(anchors, "_cache", OrderedDict()))
        if not _TRACE_50K:
            self.enterContext(patch.object(anchors, "_BUILD_FROM", 128))
        book = Workbook(write_only=True)
        sheet = book.create_sheet(_DETAIL)
        sheet.append(LEDGER)
        for i in range(count):
            sheet.append([f"TX-{i:06}", i + 1, _CURRENCIES[i % 3], 100, 13, 113])
        folder = self.enterContext(tempfile.TemporaryDirectory())
        name = "分段 & 合同.xlsx"
        path = os.path.join(folder, name)
        book.save(path)
        book.close()
        self.enterContext(patch.object(excel, "excel_TRACE_XLSX_MAX_ROWS", limit))
        gc.collect()
        opened = open_files(Path(folder))
        monitor = ProcessWindow()
        with ThreadPoolExecutor(max_workers=1) as pool:
            sampler = pool.submit(monitor.poll)
            try:
                started = time.perf_counter()
                result = excel.excel_extract_excel_rows(path)
                extracted = time.perf_counter()
                self.assertEqual(result["row_count"], count)
                self.assertEqual(result["rows"][-1].number, count + 1)
                with patch.object(excel.excel_layout, "inspect_sheet", side_effect=AssertionError("full sheet scan")):
                    excel.excel_attach_trace_bundle_to_result(result, path, name)
                    previewed = time.perf_counter()
                    self.assertTrue(result["source_document"]["segmented"])
                    self.assertNotIn(f"TX-{count-1:06}", result["source_document"]["html"])
                    self.assertEqual(result["trace_items"][0]["source_selector"], f"{_DETAIL}!A2")
                    self.assertTrue(all(not item["source_selector"] for item in
                                        result["trace_items"][(limit - 1) * len(LEDGER):]))
                    timings = []
                    for offset in (0, count // 2, count + 1 - limit, count // 2):
                        start = time.perf_counter()
                        page = excel.excel_source_segment(path, name, offset=offset, limit=limit)
                        timings.append(time.perf_counter() - start)
                        stop = offset + limit
                        self.assertEqual(page["next_offset"], stop if stop <= count else None)
                        self.assertFalse(page["truncated"])
                        self.assertEqual(page["html"].count("<tr "), limit)
                        self.assertIn("分段 &amp; 合同.xlsx", page["html"])
                        for num in range(max(offset + 1, 2), stop + 1):
                            self.assertIn(f'data-source-cell="{_DETAIL}!A{num}"', page["html"])
                            self.assertIn(f">TX-{num - 2:06}</td>", page["html"])
                        monitor.sample()
                    self.assertEqual(len(anchors._cache), 1)
                    offsets = next(iter(anchors._cache.values()))
                    self.assertLessEqual(len(offsets), count // anchors._STRIDE + 1)
                    self.assertEqual(offsets.itemsize, 8)
                    # Verify every address and ID in cursor order, including
                    # the one-row tail. Keep only a single rendered page.
                    ids = re.compile(r'data-source-cell="[^"]+!A(\d+)"[^>]*>TX-(\d+)</td>')

                    def verify(offset):
                        segment = excel.excel_source_segment(path, name, offset=offset, limit=limit)
                        stop = min(offset + limit, count + 1)
                        self.assertEqual(segment["offset"], offset)
                        self.assertEqual([(int(n), int(key)) for n, key in ids.findall(segment["html"])],
                                         [(n, n - 2) for n in range(max(2, offset + 1), stop + 1)])
                        self.assertEqual(segment["next_offset"], stop if stop <= count else None)
                        self.assertFalse(segment["truncated"])
                        return segment["next_offset"]

                    offset = windows = 0
                    begin = time.perf_counter()
                    while offset is not None:
                        offset = verify(offset)
                        windows += 1
                    sequential = time.perf_counter() - begin
                    self.assertEqual(windows, count // limit + 1)
                    # Four simultaneous cold jumps must share one scan, then
                    # independent ZIP streams can safely serve interleaved reads.
                    anchors._cache.clear()
                    workers, repeats = (4, 6) if _TRACE_50K else (4, 1)
                    ready = Barrier(workers)

                    def reader(index):
                        ready.wait(timeout=10)
                        for turn in range(repeats):
                            jump = index + workers * turn
                            verify(count + 1 - limit - jump * limit // 4)
                            monitor.sample()

                    begin = time.perf_counter()
                    with patch.object(anchors, "_build", wraps=anchors._build) as build, \
                            ThreadPoolExecutor(max_workers=workers) as readers:
                        list(readers.map(reader, range(workers)))
                    parallel = time.perf_counter() - begin
                    self.assertEqual(build.call_count, 1)
                    self.assertEqual(len(anchors._cache), 1)
                    self.assertEqual(next(iter(anchors._cache.values())), offsets)
            finally:
                monitor.stop.set()
                sampler.result(timeout=5)
        self.assertFalse(open_files(Path(folder)) - opened)
        self.assertEqual(os.listdir(folder), [name])
        if _TRACE_50K:
            del result, page
            gc.collect()
            rss, handles = zip(monitor.baseline, monitor.peak, monitor.probe())
            print("Rows / segment", count, limit, "samples", monitor.samples)
            print("Seconds (extract, initial trace, first/cold middle/warm last/warm middle)",
                  [round(t, 3) for t in (extracted - started, previewed - extracted, *timings)])
            print("Offset count / bytes", len(offsets), len(offsets) * offsets.itemsize)
            print("Sequential windows / seconds", windows, round(sequential, 3))
            print("Concurrent readers / windows / seconds", workers, workers * repeats, round(parallel, 3))
            print("RSS MiB (baseline, sampled peak, after GC)",
                  [round(x / _MIB, 2) for x in rss] if None not in rss else "unavailable")
            print("Windows handles (baseline, sampled peak, after GC)",
                  list(handles) if None not in handles else "unavailable")
            self.assertGreater(monitor.samples, 5)
            self.assertLess(time.perf_counter() - started, 90)
            if sys.platform == "win32":
                self.assertNotIn(None, rss)
                self.assertNotIn(None, handles)
            if None not in rss:
                self.assertLess(rss[1] - rss[0], 128 * _MIB, rss)
                self.assertLess(rss[2] - rss[0], 64 * _MIB, rss)
            if None not in handles:
                self.assertLessEqual(handles[1] - handles[0], 64, handles)
                self.assertLessEqual(handles[2] - handles[0], 16, handles)

    def _lru_workspace(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        anchors = excel.excel_segments
        self.assertEqual(anchors._MAX_SHEETS, 32)
        cache = OffsetCacheProbe()
        self.enterContext(patch.object(anchors, "_cache", cache))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = [folder / f"账本-{i}.xlsx" for i in range(10)]
        return excel, cache, paths

    def test_source_offsets_under_concurrent_lru_eviction(self):
        excel, cache, paths = self._lru_workspace()
        rows, limit = (50_000, 200) if _TRACE_LRU else (1280, 8)
        sheets = 4
        total = len(paths) * sheets
        # Alternate readers switching between files with a simultaneous
        # request for every sheet, exceeding the cache capacity in one wave.
        readers = (8, total, 8, total, 8) if _TRACE_LRU else (8,)
        # Reuse identical sheet names across files. Every value encodes the
        # workbook, sheet index and physical row, including after a rebuild.
        for i, path in enumerate(paths):
            book = Workbook(write_only=True)
            for tab in range(sheets):
                sheet = book.create_sheet(f"分期{tab}")
                base = (i + tab * len(paths) + 1) * 100_000
                for n in range(1, rows + 1):
                    sheet.append([base + n])
            book.save(path)
            book.close()

        ids = re.compile(r'data-source-cell="分期(\d+)!A(\d+)"[^>]*>(\d+)</td>')

        def read(slot, turn=0):
            tab, index = divmod(slot, len(paths))
            path = paths[index]
            offset = rows - limit - (slot * 97 + turn * 7919) % (rows - limit - max(1024, rows // 2))
            page = excel.excel_source_segment(path, path.name, sheet=tab, offset=offset, limit=limit)
            self.assertFalse(page["truncated"])
            self.assertEqual(page["next_offset"], offset + limit if offset + limit < rows else None)
            self.assertEqual([(int(t), int(n), int(k)) for t, n, k in ids.findall(page["html"])],
                             [(tab, n, (slot + 1) * 100_000 + n) for n in range(offset + 1, offset + limit + 1)])
            return page["html"]

        self._exercise_lru(cache, paths, rows, readers, total, read, measure=_TRACE_LRU)

    def test_complex_source_offsets_under_concurrent_lru_eviction(self):
        from backend import layout

        excel, cache, paths = self._lru_workspace()
        rows, limit = (4096, 96) if _TRACE_COMPLEX else (160, 8)
        sheets = 4
        total = len(paths) * sheets
        readers = (8, 16, total, 8) * 3 if _TRACE_COMPLEX else (8,)
        if not _TRACE_COMPLEX:
            self.enterContext(patch.object(excel.excel_segments, "_BUILD_FROM", 128))
        complex_trace_books(paths, sheets, rows)
        read = partial(checked_segment, self, excel, paths, rows, limit)

        def check_anchors():
            # The eviction victim. Native extraction inherits the merged
            # value and records its address, but physical HTML must not
            # invent a second copy in the covered cells of the next window.
            with layout.capture("分期0"):
                result = excel.excel_extract_excel_rows(paths[1], max_rows=rows)
            self.assertEqual(result["row_count"], rows - 1)
            for n, row in enumerate(result["rows"], 2):
                anchor = n - (n - 2) % 4
                self.assertEqual((row.number, (row.anchors or {}).get("批次", n)), (n, anchor))
                self.assertEqual(tuple(row[k] for k in result["columns"]), complex_values(1, n, physical=False))

        check_anchors()
        self._exercise_lru(cache, paths, rows, readers, total, read, measure=_TRACE_COMPLEX)
        check_anchors()

    def _exercise_lru(self, cache, paths, rows, readers, total, read, *, measure):
        folder = paths[0].parent

        def parallel(slots, turn, workers):
            ready = Barrier(workers)

            def worker(index):
                ready.wait(timeout=10)
                for slot in slots[index::workers]:
                    read(slot, turn)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(worker, range(workers)))

        # Exercise the real capacity. Touch the oldest, then open sheet 33:
        # the second-oldest should be the only victim, even during insertion.
        read(0)
        victim_html = read(1)
        for slot in range(2, 32):
            read(slot)
        self.assertEqual(len(cache), 32)
        first, victim = list(cache)[:2]
        original = cache[victim].tobytes()
        read(0, 1)
        read(32)
        self.assertEqual(cache.peak, 32)
        self.assertIn(first, cache)
        self.assertNotIn(victim, cache)
        parallel([1] * 8, 1, 8)
        self.assertEqual(read(1), victim_html)
        self.assertEqual(cache.writes, 34)
        self.assertEqual(cache[victim].tobytes(), original)

        gc.collect()
        self.assertFalse(open_files(folder))
        monitor = ProcessWindow()
        settled, seconds, builds = [], [], []
        with ThreadPoolExecutor(max_workers=1) as sampler:
            poll = sampler.submit(monitor.poll)
            try:
                for turn, workers in enumerate(readers):
                    before = cache.writes
                    start = time.perf_counter()
                    parallel(range(total), turn, workers)
                    seconds.append(time.perf_counter() - start)
                    builds.append(cache.writes - before)
                    self.assertGreaterEqual(builds[-1], total - 32)
                    self.assertLessEqual(builds[-1], total)
                    self.assertEqual((len(cache), cache.peak), (32, 32))
                    self.assertTrue(all(a and len(a) == (rows + 127) // 128 for a in cache.values()))
                    self.assertFalse(open_files(folder))
                    gc.collect()
                    with monitor.lock:
                        settled.append(monitor.probe())
            finally:
                monitor.stop.set()
                poll.result(timeout=5)
        self.assertEqual(set(folder.iterdir()), set(paths))
        rss, handles = zip(monitor.baseline, monitor.peak, *settled, monitor.probe())
        if measure:
            print("Books / sheets / rows per sheet / readers by round", len(paths), total, rows, readers)
            print("Seconds per round", [round(x, 3) for x in seconds], "builds", builds, "samples", monitor.samples)
            print("Peak sheets / retained offset bytes", cache.peak, sum(len(a) * a.itemsize for a in cache.values()))
            print("RSS MiB (warm, sampled peak, after each round, final)",
                  [round(x / _MIB, 2) for x in rss] if None not in rss else "unavailable")
            print("Windows handles (warm, sampled peak, after each round, final)",
                  list(handles) if None not in handles else "unavailable")
            self.assertGreater(monitor.samples, 5)
        if sys.platform == "win32":
            self.assertNotIn(None, rss)
            self.assertNotIn(None, handles)
        if None not in rss:
            self.assertLess(rss[1] - rss[0], 96 * _MIB, rss)
            self.assertFalse(excessive_growth([rss[0], *rss[2:]], 32 * _MIB, 4 * _MIB), rss)
        if None not in handles:
            # Thread handles, synchronization events and input streams exist
            # only during a burst. Keep the same post-join limit at both sizes.
            self.assertLessEqual(handles[1] - handles[0], 16 + 6 * max(readers), handles)
            self.assertFalse(excessive_growth([handles[0], *handles[2:]], 16, 2), handles)

    def test_source_offsets_isolate_sheets_files_and_borrowed_streams(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend import layout
        from backend.embedded import excel_backend as excel

        anchors = excel.excel_segments
        self.enterContext(patch.multiple(anchors, _cache=OrderedDict(), _MAX_SHEETS=2))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'offsets.xlsx'

        def write(value):
            book = Workbook()
            for ws in (book.active, book.create_sheet("Hidden")):
                if ws.title == "Hidden":
                    ws.sheet_state = "veryHidden"
                ws.append(["ID", "Amount"])
                ws["A1025"] = value + ws.title
                ws["B1025"] = 300
                ws["B1025"].number_format = "0.00"
                ws["A1320"] = value + "-tail"
            path.write_bytes(acceptance.office_bytes(book))

        def read(offset, target=path):
            return excel.excel_source_segment(target, path.name, offset=offset, limit=4)

        write("old")
        with patch.object(anchors, "_build", wraps=anchors._build) as build:
            self.assertNotIn("oldSheet", read(200)["html"])
            self.assertEqual(build.call_count, 0)
            self.assertIn("oldSheet", read(1024)["html"])
            self.assertIn("300.00", read(1024)["html"])
            self.assertEqual(read(1022), read(1022, BytesIO(path.read_bytes())))
            for offset in (1025, 1319):
                self.assertEqual(read(offset), read(offset, BytesIO(path.read_bytes())))
            with self.assertRaises(excel.excel_HTTPException) as error:
                read(1320)
            self.assertEqual(error.exception.status_code, 400)
            self.assertEqual(build.call_count, 1)
            old = next(iter(anchors._cache))
            with layout.capture("Hidden"):
                self.assertIn("oldHidden", read(1024)["html"])
                self.assertNotIn("oldSheet", read(1024)["html"])
            hidden = next(reversed(anchors._cache))
            self.assertEqual(read(1024)["sheets"], ["Sheet"])
            self.assertEqual(build.call_count, 2)
            self.assertEqual(list(anchors._cache), [hidden, old])
            # Replace a workbook at the same path and preserve its timestamp.
            stamp = path.stat()
            write("changed")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertIn("changedSheet", read(1024)["html"])
            self.assertEqual(build.call_count, 3)
            self.assertEqual(len(anchors._cache), 2)
            self.assertIn(old, anchors._cache)
            self.assertNotIn(hidden, anchors._cache)

    def test_source_offsets_follow_xml_events_and_decline_implicit_rows(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel
        from openpyxl.worksheet._reader import WorkSheetParser

        anchors = excel.excel_segments
        self.enterContext(patch.multiple(anchors, _cache=OrderedDict(), _BUILD_FROM=128))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'offsets.xlsx'
        book = Workbook()
        for i in range(1, 141):
            book.active.append([f"合同-{i}", i])
        raw = acceptance.office_bytes(book)
        marker = b'<row r="129">'
        for implicit in (False, True):
            with ZipFile(BytesIO(raw)) as source, ZipFile(path, "w") as output:
                for name in source.namelist():
                    value = source.read(name)
                    if name.endswith("sheet1.xml"):
                        self.assertIn(marker, value)
                        value = value.replace(marker, b'<!-- <row r="999"/> -->' +
                                              (b'<row>' if implicit else marker))
                    output.writestr(name, value)
            with patch.object(anchors, "_build", wraps=anchors._build) as build:
                for offset in (128, 130):
                    # A real jump must skip the prefix at the XML parser,
                    # independently of scheduler noise in the timing test.
                    with patch.object(WorkSheetParser, "parse_row", autospec=True,
                                      side_effect=WorkSheetParser.parse_row) as parse:
                        result = excel.excel_source_segment(path, path.name, offset=offset, limit=8)
                    expected = (offset if implicit else offset - 128) + 8 + 1  # One-row lookahead.
                    self.assertEqual(parse.call_count, expected)
                    self.assertEqual(result, excel.excel_source_segment(
                        BytesIO(path.read_bytes()), path.name, offset=offset, limit=8))
                    self.assertIn(f"合同-{offset + 1}", result["html"])
                self.assertEqual(build.call_count, 1)
                self.assertEqual(next(reversed(anchors._cache.values())) is None, implicit)

    def test_segment_read_ahead_is_bounded_without_splitting_cell_values(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        anchors = excel.excel_segments
        self.enterContext(patch.multiple(anchors, _cache=OrderedDict(), _BUILD_FROM=128))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / '跨块.xlsx'
        book = Workbook()
        text = '合同&' * 449
        for i in range(1, 132):
            book.active.append([text if i in (1, 129) else str(i), '=1+2'])
            book.active[f'B{i}'].number_format = '0.00'
        with ZipFile(BytesIO(acceptance.office_bytes(book))) as source, ZipFile(path, 'w') as output:
            for name in source.namelist():
                data = source.read(name)
                if name.endswith('sheet1.xml'):
                    data = data.replace(b'<v></v>', b'<v>3</v>')
                    data = data.replace(b'&#21512;&#21516;', '合同'.encode())
                output.writestr(name, data)

        sizes = []
        original = anchors._Window.read

        def capture(window, size=-1):
            chunk = original(window, size)
            sizes.append(len(chunk))
            return chunk

        for offset in (0, 128):
            sizes.clear()
            with patch.object(anchors._Window, 'read', capture):
                page = excel.excel_source_segment(path, path.name, offset=offset, limit=1)
            self.assertGreater(len(sizes), 1)
            self.assertLessEqual(max(sizes), 1024)
            self.assertIn('合同&amp;' * 449, page['html'])
            self.assertIn('>3.00</td>' if offset else '>3.00</th>', page['html'])
            self.assertEqual(page['next_offset'], offset + 1)
            with patch.object(anchors, '_PAGE_READ', 16384):
                self.assertEqual(page, excel.excel_source_segment(path, path.name, offset=offset, limit=1))

    def test_source_segment_boundaries_and_selection(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend import layout
        from backend.embedded import excel_backend as excel

        book = Workbook()
        public = book.active
        public.append(["Key", "Amount"])
        public.append(["ID-1", 7])
        public.append(["ID-1", 7])
        private = book.create_sheet("非公开")
        private.sheet_state = "hidden"
        private.append(["<script>", "1 & 2"])
        raw = acceptance.office_bytes(book)
        name = '来源".xlsx'

        def read(**params):
            return excel.excel_source_segment(BytesIO(raw), name, **params)

        self.assertEqual(read()["sheets"], ["Sheet"])
        for bad in ({"offset": -1}, {"offset": 3}, {"offset": 1_048_576}, {"limit": 0},
                    {"limit": 501}, {"sheet": 1}, {"sheet": -1}, {"sheet": False}, {"limit": "1"}):
            with self.subTest(bad=bad), self.assertRaises(excel.excel_HTTPException) as error:
                read(**bad)
            self.assertEqual(error.exception.status_code, 400)
        with layout.capture("非公开"):
            page = read(limit=500)
            self.assertEqual(page["sheets"], ["非公开"])
            self.assertIn("&lt;script&gt;", page["html"])
            self.assertIn("1 &amp; 2", page["html"])
            self.assertIn("来源&quot;.xlsx", page["html"])
            self.assertIsNone(page["next_offset"])
        with patch.multiple(excel, excel_TRACE_XLSX_MAX_ROWS=0, _XLSX_PREVIEW_ROWS=2,
                            excel_TRACE_ITEM_LIMIT=0, _XLSX_TRACE_ITEMS=3):
            result = excel.excel_extract_excel_rows(BytesIO(raw))
            for native in (False, True):
                preview = excel.excel__build_xlsx_trace_source(BytesIO(raw), name, native=native)
                self.assertTrue(preview["segmented"])
                self.assertNotIn("Sheet!A3", preview["html"])
                payload = result if native else json.loads(json.dumps(result))
                items = excel.excel_build_trace_items_for_result(payload, name, preview["cell_index"])
                self.assertEqual([i["source_selector"] for i in items], ["Sheet!A2", "Sheet!B2", ""])
                self.assertFalse(items[-1]["source_row_selector"])
        with patch.multiple(excel, excel_TRACE_DOCUMENT_HTML_LIMIT=0, _XLSX_PREVIEW_CHARS=800):
            page = read()
            self.assertTrue(page["truncated"])
            self.assertEqual(page["next_offset"], 1)
            self.assertIn("Sheet!A2", read(offset=1)["html"])
        with self.assertRaises(excel.excel_HTTPException) as error:
            excel.excel_source_segment(BytesIO(b"invalid"), name)
        self.assertEqual(error.exception.status_code, 422)
        inflated = BytesIO()
        with ZipFile(inflated, "w") as archive:
            archive.writestr("xl/styles.xml", b" " * (4 * _MIB + 1))
        with self.assertRaises(excel.excel_HTTPException) as error:
            excel.excel_source_segment(inflated, name)
        self.assertEqual(error.exception.status_code, 413)
        self.assertFalse(inflated.closed)

    def test_sparse_dimensions_and_result_budgets(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        book = Workbook()
        book.active.append(["Key", "Amount"])
        book.active.append(["ID-1", 7])
        book.active.append(["ID-2", 3])
        raw = acceptance.office_bytes(book)
        for bounds in (b"A1:XFD1048576", b"A1"):
            target = BytesIO()
            with ZipFile(BytesIO(raw)) as source, ZipFile(target, "w") as output:
                for name in source.namelist():
                    data = source.read(name)
                    if name.endswith("sheet1.xml"):
                        self.assertIn(b"A1:B3", data)
                        data = data.replace(b"A1:B3", bounds)
                    output.writestr(name, data)
            result = excel.excel_extract_excel_rows(target, max_rows=0)
            self.assertEqual(result["source_row_count"], 2)
            self.assertEqual(result["rows"][-1]["Key"], "ID-2")
            first = excel.excel_source_segment(target, "a.xlsx", limit=2)
            last = excel.excel_source_segment(target, "a.xlsx", offset=first["next_offset"])
            self.assertIsNone(last["next_offset"])
            self.assertIn("Sheet!B3", last["html"])
            self.assertNotIn("Sheet!C3", last["html"])
        for key, limit in (("_XLSX_RESULT_ROWS", 1), ("_XLSX_RESULT_CELLS", 3),
                           ("_XLSX_RESULT_CHARS", 20), ("_XLSX_ROW_CHARS", 4)):
            with self.subTest(key=key), patch.object(excel, key, limit), \
                    self.assertRaisesRegex(excel.DocumentReadError, "safe processing limit"):
                excel.excel_extract_excel_rows(BytesIO(raw), max_rows=0)

    def test_multisheet_source_index_after_filtering(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        # Raise the preview limits only inside this test, so every generated
        # row, including the very last one on the second sheet, is checked.
        count = 10_000 if _TRACE_10K else _ROWS
        self.enterContext(patch.multiple(excel, excel_TRACE_XLSX_MAX_ROWS=count, excel_TRACE_XLSX_MAX_SHEETS=2,
                                         excel_TRACE_ITEM_LIMIT=count * 4, excel_TRACE_DOCUMENT_HTML_LIMIT=count * 2000))
        raw, expected = trace_workbook(count)
        gc.collect()
        started = time.perf_counter()
        result = excel.excel_extract_excel_rows(BytesIO(raw))
        result["rows"], result["date_filter"] = excel.excel_filter_rows_by_requirement_date_range(
            result["rows"], result["columns"], "2026/1/2 至 2026/1/3")
        excel.excel__refresh_rows_metadata(result)
        self.assertTrue(result["date_filter"]["applied"])
        self.assertEqual((result["source_row_count"], result["row_count"]), (count + count // 4 - 2, count // 2))
        self.assertEqual(result["columns"], ["Source sheet", "批次", "日期", "单号", "结算 / 实收", "结算 / 应收", "零差额"])
        name = "分区合并.xlsx"
        if _TRACE_10K:
            print("XLSX source rows / selected / items", count, len(expected), len(expected) * 7,
                  "read+filter seconds", round(time.perf_counter() - started, 3))
            self.measure_trace(excel, raw, name, result, expected, native=True)
            self.measure_trace(excel, raw, name, json.loads(json.dumps(result)), expected, native=False)
            return
        preview = excel.excel__build_xlsx_trace_source(BytesIO(raw), name)
        index = preview["cell_index"]
        prepared = time.perf_counter()
        native = excel.excel_build_trace_items_for_result(result, name, index)
        located = time.perf_counter()
        serialized = json.loads(json.dumps(result))
        restored = time.perf_counter()
        copied = excel.excel_build_trace_items_for_result(serialized, name, index)
        elapsed = (prepared - started, located - prepared, time.perf_counter() - restored)
        self.assertNotIn("__cells__", index)
        if __name__ == "__main__":
            print("XLSX source rows / selected / items", _ROWS, len(expected), len(native),
                  "seconds (read+filter+preview, native, JSON fallback)", [round(t, 3) for t in elapsed])
        self.assertLess(sum(elapsed), 6 if _ROWS == 384 else 15)
        for items in (native, copied):
            self.check_trace(items, serialized, expected)

    def check_trace(self, items, result, expected):
        self.assertEqual(len(items), 7 * len(expected))
        for i, (title, number, anchor) in enumerate(expected):
            addresses = ["", f"{title}!A{anchor}", *(f"{title}!{col}{number}" for col in "BCDEF")]
            group = items[i * 7:i * 7 + 7]
            self.assertEqual([item["source_selector"] for item in group], addresses)
            self.assertEqual([item["source_row_selector"] for item in group], [f"{title}!{number}"] * 7)
            self.assertEqual([item["value"] for item in group],
                             [result["rows"][i][field] for field in result["columns"]])

    def measure_trace(self, excel, raw, name, result, expected, *, native):
        # Sample one path at a time. Neither the workbook generator nor JSON
        # serialization is part of the preview and coordinate lookup budget.
        gc.collect()
        monitor = ProcessWindow()
        with ThreadPoolExecutor(max_workers=1) as pool:
            sampler = pool.submit(monitor.poll)
            try:
                start = time.perf_counter()
                preview = excel.excel__build_xlsx_trace_source(BytesIO(raw), name, native=native)
                built = time.perf_counter()
                monitor.sample()
                items = excel.excel_build_trace_items_for_result(result, name, preview["cell_index"])
                end = time.perf_counter()
                monitor.sample()
            finally:
                monitor.stop.set()
                sampler.result(timeout=5)
        self.assertNotIn("trace-source-truncated", preview["html"])
        if not native:
            self.assertNotIn("__cells__", preview["cell_index"], "Unexpected eager materialization")
        self.check_trace(items, result, expected)
        del preview, items
        gc.collect()
        rss, handles = zip(monitor.baseline, monitor.peak, monitor.probe())
        print("Native" if native else "JSON fallback", "preview / lookup seconds",
              [round(t, 3) for t in (built - start, end - built)], "samples", monitor.samples)
        print("RSS MiB (baseline, sampled peak, after GC)",
              [round(x / _MIB, 2) for x in rss] if None not in rss else "unavailable")
        print("Windows handles (baseline, sampled peak, after GC)",
              list(handles) if None not in handles else "unavailable")
        self.assertGreater(monitor.samples, 5)
        self.assertLess(end - start, 30)
        if sys.platform == "win32":
            self.assertNotIn(None, rss)
            self.assertNotIn(None, handles)
        if None not in rss:
            # Both paths now use the same memory budget. The previous JSON
            # index could hold every rich cell and every grouped row at once.
            self.assertLess(rss[1] - rss[0], 60 * _MIB, rss)
            self.assertLess(rss[2] - rss[0], 48 * _MIB, rss)
        if None not in handles:
            self.assertLessEqual(handles[2] - handles[0], 16, handles)

    def test_json_index_scores_only_candidates_and_keeps_legacy_cell_view(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        raw, expected = trace_workbook(80)
        name = "跨表 & 隐藏行.xlsx"
        copied = json.loads(json.dumps(excel.excel_extract_excel_rows(BytesIO(raw))))
        copied["rows"], copied["date_filter"] = excel.excel_filter_rows_by_requirement_date_range(
            copied["rows"], copied["columns"], "2026/1/2 至 2026/1/3")
        index = excel.excel__build_xlsx_trace_source(BytesIO(raw), name)["cell_index"]
        expanded = []
        expand = excel._TraceRow.expand

        def recorded(row):
            expanded.append((row.title, row.number))
            return expand(row)

        with patch.object(excel._TraceRow, "expand", recorded), patch.object(
                excel, "excel__trace_source_rows_from_index", side_effect=AssertionError("flattened index")):
            actual = excel.excel_build_trace_items_for_result(copied, name, index)
        self.check_trace(actual, copied, expected)
        # One header per sheet, then just the selected records. Excluded
        # anchors must supply merged labels without expanding entire rows.
        self.assertEqual(expanded, [("东区", 2), ("西区", 2)] + [(s, r) for s, r, _ in expected])
        self.assertNotIn("__cells__", index)
        # An explicit request for the old list should still give physical
        # records, with no merged values added by the preceding lookup.
        records = index.get("__cells__")
        self.assertIs(index["__cells__"], records)
        self.assertIsInstance(records, list)
        self.assertNotIn("东区!A4", [cell["selector"] for cell in records])

        class CountedCells(list):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        records = index["__cells__"] = CountedCells(records)
        self.assertEqual(excel.excel_build_trace_items_for_result(copied, name, index), actual)
        self.assertEqual(records.scans, 1)
        self.assertEqual(excel.excel_build_trace_items_for_result(copied, name, index), actual)
        self.assertEqual(records.scans, 2)

    def test_aligned_json_limits_scoring_and_preserves_literal_index_keys(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        book = Workbook()
        book.active.append(["Invoice", "Amount"])
        for _ in range(80):
            book.active.append(["__cells__", 0])
        raw = acceptance.office_bytes(book)
        copied = json.loads(json.dumps(excel.excel_extract_excel_rows(BytesIO(raw))))
        name = "重复行.xlsx"
        index = excel.excel__build_xlsx_trace_source(BytesIO(raw), name)["cell_index"]
        with patch.object(excel, "excel_TRACE_ITEM_LIMIT", 3), patch.object(
                excel._ExcelTraceIndex, "_values", side_effect=AssertionError("unneeded value index")):
            items = excel.excel_build_trace_items_for_result(copied, name, index)
        self.assertEqual([item["source_selector"] for item in items], ["Sheet!A2", "Sheet!B2", "Sheet!A3"])
        self.assertNotIn("__cells__", index)
        self.assertEqual(index["__cells__"][2]["value"], "__cells__")

    def test_native_preview_defers_cell_scoring_and_preserves_coordinates(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        raw, _ = trace_workbook(40)
        name = "明细 & 宽度.xlsx"
        result = excel.excel_extract_excel_rows(BytesIO(raw))
        normalize = excel.excel_normalize_date_text
        with patch.object(excel, normalize.__name__, wraps=normalize) as dates:
            rows, _ = excel.excel_filter_rows_by_requirement_date_range(
                result["rows"], result["columns"], "2026/1/2 至 2026/1/3")
            self.assertEqual(dates.call_count, 4)
            self.assertEqual(len(rows), 20)
            others, _ = excel.excel_filter_rows_by_requirement_date_range(
                result["rows"], result["columns"], "2026/1/4 至 2026/1/4")
            self.assertEqual(len(others), 10)
            self.assertEqual(dates.call_count, 8)
        result["rows"] = rows
        legacy = excel.excel__build_xlsx_trace_source(BytesIO(raw), name)
        compact = excel.excel__build_xlsx_trace_source(BytesIO(raw), name, native=True)
        self.assertEqual(compact["html"], legacy["html"])
        self.assertNotIn("__native__", legacy["cell_index"])
        self.assertEqual(compact["cell_index"]["__cells__"], [])
        reference = excel.excel_build_trace_items_for_result(result, name, legacy["cell_index"])
        self.assertEqual(excel.excel_build_trace_items_for_result(result, name, compact["cell_index"]), reference)
        with patch.object(excel, "excel_TRACE_ITEM_LIMIT", 8), patch.object(
                excel, "excel__trace_score_source_row_for_result_row",
                wraps=excel.excel__trace_score_source_row_for_result_row) as score:
            self.assertEqual(excel.excel_build_trace_items_for_result(
                result, name, compact["cell_index"]), reference[:8])
            self.assertEqual(score.call_count, 2)

    def test_clipped_previews_and_ambiguous_legacy_rows_do_not_guess(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        raw, _ = trace_workbook(8)
        name = "分区合并.xlsx"
        result = excel.excel_extract_excel_rows(BytesIO(raw))
        index = excel.excel__build_xlsx_trace_source(BytesIO(raw), name)["cell_index"]
        ambiguous = dict(result["rows"][1])
        ambiguous.pop("Source sheet")
        partial = dict(rows=[ambiguous], fields={"单号": "INV-000001"})
        items = excel.excel_build_trace_items_for_result(partial, name, index)
        self.assertTrue(items)
        self.assertTrue(all(not r["source_selector"] and not r["source_row_selector"] for r in items))
        with patch.multiple(excel, excel_TRACE_XLSX_MAX_SHEETS=1, excel_TRACE_XLSX_MAX_ROWS=4):
            clipped = excel.excel__build_xlsx_trace_source(BytesIO(raw), name)["cell_index"]
            compact = excel.excel__build_xlsx_trace_source(BytesIO(raw), name, native=True)["cell_index"]
        for payload, cells in ((result, compact), (result, clipped), (json.loads(json.dumps(result)), clipped)):
            items = excel.excel_build_trace_items_for_result(payload, name, cells)
            self.assertEqual(items[8]["source_selector"], "东区!A3")
            self.assertTrue(all(not r["source_selector"] and not r["source_row_selector"] for r in items[14:]))
        with patch.object(excel, "excel_TRACE_DOCUMENT_HTML_LIMIT", 500):
            clipped = excel.excel__build_xlsx_trace_source(BytesIO(raw), name)
            self.assertIn("trace-source-truncated", clipped["html"])
            self.assertEqual(clipped["cell_index"]["__cells__"], [])
            compact = excel.excel__build_xlsx_trace_source(BytesIO(raw), name, native=True)
            self.assertEqual(clipped["html"], compact["html"])
            items = excel.excel_build_trace_items_for_result(result, name, compact["cell_index"])
            self.assertTrue(all(not r["source_selector"] and not r["source_row_selector"] for r in items))

    def test_sheet_field_collision_and_non_selective_fallback(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import excel_backend as excel

        book = Workbook()
        for sheet in (book.active, book.create_sheet("备用")):
            sheet.append(["Source sheet", "Qty"])
            sheet.append([1, 2])
            for _ in range(65):
                sheet.append([3, 4])
        data = acceptance.office_bytes(book)
        source = excel.excel_extract_excel_rows(BytesIO(data))
        copied = json.loads(json.dumps(source))
        self.assertEqual(copied["columns"], ["Source sheet (input)", "Source sheet", "Qty"])
        name = "两列.xlsx"
        index = excel.excel__build_xlsx_trace_source(BytesIO(data), name)["cell_index"]
        score = excel.excel__trace_score_source_row_for_result_row
        with patch.object(excel, score.__name__, wraps=score) as scores:
            items = excel.excel_build_trace_items_for_result(copied, name, index)
            self.assertEqual(scores.call_count, 2)
        for i, title in enumerate(("Sheet", "备用")):
            start = i * 66 * 3
            group = items[start:start + 66 * 3]
            self.assertEqual([r["source_selector"] for r in group[:3]], ["", f"{title}!A2", f"{title}!B2"])
            self.assertTrue(all(not r["source_selector"] and not r["source_row_selector"] for r in group[3:]))


@contextmanager
def _deny_delete(target):
    if os.name == "nt":
        # The CRT opens without FILE_SHARE_DELETE. Keep the real handle
        # until the interrupted pass has returned and check it still reads.
        with target.open("rb", buffering=0) as stream:
            yield
            if stream.read() != b"item":
                raise AssertionError("Locked file contents changed")
    else:
        # POSIX permits unlinking an open file. Only inject the sharing
        # failure for this single path. All other unlinks hit the disk.
        unlink = Path.unlink

        def deny(path, *args, **kwargs):
            if path == target:
                raise PermissionError
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", deny):
            yield


class DiskScaleTests(unittest.TestCase):
    def test_physical_files_lock_interruption_and_fresh_retry(self):
        from backend import database, storage_cleanup as cleanup
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import docx_backend
        probe = process_probe()
        gc.collect()
        baseline = probe()
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as folder:
            root = Path(folder)
            history = root / "history"
            history.mkdir()
            self.enterContext(patch.dict(os.environ, HISTORY_FILE_DIR=str(history)))
            self.enterContext(patch.object(docx_backend, "docx_BATCH_SUMMARY_DIR", root / "legacy"))
            self.enterContext(patch.object(cleanup, "_previews", {}))
            engine = create_engine(f"sqlite:///{root / 'disk.db'}")
            try:
                with engine.connect() as conn:
                    self.assertEqual(conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar(), "wal")
                database.Base.metadata.create_all(engine)
                self.run_cleanup(history, sessionmaker(bind=engine), probe)
                self.assertEqual(engine.pool.checkedout(), 0)
                with engine.connect() as conn:
                    self.assertEqual(conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").first(), (0, 0, 0))
                    self.assertEqual(conn.exec_driver_sql("PRAGMA quick_check").scalar(), "ok")
            finally:
                engine.dispose()
        self.assertFalse(root.exists())
        gc.collect()
        final = probe()
        if _TRACE_DISK:
            print("Win32 handles before/after", baseline[1], final[1], "residual directories", int(root.exists()))
            if sys.platform == "win32":
                self.assertIsNotNone(final[1])
                self.assertLessEqual(final[1], baseline[1])

    def run_cleanup(self, history, factory, probe):
        from backend import storage_cleanup as cleanup
        from backend.database import BatchResult, ParseBatch, ParseTask
        count = 3000 if _TRACE_DISK else 24
        private = cleanup.temp_dir()
        stamp = time.time() - 40 * 86400

        def make(path):
            path.write_bytes(b"item")
            os.utime(path, (stamp, stamp))
            return path

        start = time.perf_counter()
        paths = [make(history / f"Batch_Export_{n:08x}.xlsx") for n in range(count // 3)]
        paths.extend(make(private / f"a23_learning_{n:08x}.docx") for n in range(count // 3))
        paths.extend(make(history / f"f{n:07x}_过期.txt") for n in range(count // 3))
        held = make(private / "a23_learning_z0000000.csv")
        keep = {held, make(history / "batch_template_aaaaaaaa_模板.xlsx")}
        with factory.begin() as db:
            for n, status in enumerate(("processing", "queued", "parsed", "completed")):
                key = f"aa{n:06x}"
                source = make(history / f"{key}_保留.txt")
                keep.add(source)
                db.add(ParseTask(task_id=key, file_path=str(source), file_name="保留.txt", status=status))
            db.add(ParseBatch(batch_id="held", jobs_json='[{"task_id":"aa000002"}]', mode="pro", template_name=""))
            db.add(BatchResult(batch_id="saved", task_ids_json='["aa000003"]', result_json="{}"))
        timings = {"seed": time.perf_counter() - start}
        midpoint = count // 2
        locked = paths[count // 4]
        remove = cleanup._remove

        class Interrupted(BaseException):
            pass

        def stop(item, root):
            if item.path == paths[midpoint]:
                raise Interrupted
            return remove(item, root)

        with cleanup.active_temps(held), factory() as db:
            start = time.perf_counter()
            plan = cleanup.preview(db)
            timings["preview"] = time.perf_counter() - start
            self.assertEqual([c["name"] for c in plan["candidates"]], [p.name for p in paths])
            before = probe()[1]
            with _deny_delete(locked), patch.object(cleanup, "_remove", stop):
                during = probe()[1]
                start = time.perf_counter()
                with self.assertRaises(Interrupted):
                    cleanup.cleanup(db, plan["token"])
                timings["interrupted"] = time.perf_counter() - start
            self.assertFalse(db.in_transaction())
            after = probe()[1]
            # Only compare exact process-wide counts in the standalone run.
            # Discovery can retire unrelated HTTP worker threads mid-sample.
            if os.name == "nt" and _TRACE_DISK:
                self.assertEqual(after, before)
                self.assertEqual(during, before + 1)
            self.assertEqual({p for p in history.rglob("*") if p.is_file()},
                             keep | {locked} | set(paths[midpoint:]))
        with cleanup.active_temps(held), factory() as db:
            # Simulate losing every process-local token and acquiring a new
            # reference to an unvisited file. The disk and DB are authoritative.
            cleanup._previews.clear()
            keep.add(paths[-1])
            db.add(BatchResult(batch_id="late", task_ids_json=json.dumps([paths[-1].name[:8]]), result_json="{}"))
            db.commit()
            start = time.perf_counter()
            retry = cleanup.preview(db)
            timings["repreview"] = time.perf_counter() - start
            self.assertEqual([c["name"] for c in retry["candidates"]], [p.name for p in [locked, *paths[midpoint:-1]]])
            partial = retry["recent_cleanups"][0]
            self.assertEqual((partial["deleted"], partial["bytes"], partial["failed"], partial["skipped"]),
                             (midpoint - 1, (midpoint - 1) * 4, 1, midpoint))
            start = time.perf_counter()
            stats = cleanup.cleanup(db, retry["token"])
            timings["retry"] = time.perf_counter() - start
            self.assertEqual(stats, dict(deleted=midpoint, bytes=midpoint * 4, failed=0, skipped=0))
            done = cleanup.preview(db)
            self.assertEqual(done["count"], 0)
            self.assertEqual(len(done["recent_cleanups"]), 2)
            latest = done["recent_cleanups"][0]
            self.assertEqual({k: latest[k] for k in stats}, stats)
            self.assertEqual(done["recent_cleanups"][1], partial)
            self.assertEqual({p for p in history.rglob("*") if p.is_file()}, keep)
            for path in keep:
                self.assertEqual(path.read_bytes(), b"item")
            self.assertLess(sum(timings.values()), 120, timings)
        if _TRACE_DISK:
            print("Candidates", count, "ms", {k: round(t * 1000, 3) for k, t in timings.items()})
            print("First/second pass", {k: partial[k] for k in stats}, stats, "retained", len(keep),
                  "handles before/during/after lock", before, during, after)


class HistoryScaleTests(unittest.TestCase):
    """Only synthetic records and files in the isolated test runtime may be modified."""

    def setUp(self):
        from backend import batch_history, database, storage_cleanup
        self.enterContext(offline_network())
        app = load_test_app().app
        from backend.embedded import docx_backend
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.path = self.root / "history.db"
        self.files = self.root / "files"
        self.files.mkdir()
        self.batches = 3000 if _TRACE_HISTORY else 24
        self.enterContext(patch.dict(os.environ, HISTORY_FILE_DIR=str(self.files),
                                     A23_BATCH_HISTORY_LIMIT=str(self.batches)))
        self.enterContext(patch.object(docx_backend, "docx_BATCH_SUMMARY_DIR", self.root / "legacy"))
        self.engine = create_engine(f"sqlite:///{self.path}", connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar(), "wal")
        database.initialize_schema(self.engine)
        factory = sessionmaker(bind=self.engine)
        for module in (batch_history, database, storage_cleanup):
            self.enterContext(patch.object(module, "SessionLocal", factory))
        self.enterContext(patch.object(database, "_local_worker", return_value=7))
        self.enterContext(patch.object(storage_cleanup, "_previews", {}))
        self.client = self.enterContext(api_client(app))

    def seed(self):
        from backend.database import ParseBatch, ParseTask, ParseTaskMetrics, ResultRevision, TaskModelUsage
        start = datetime(2025, 1, 1)
        entry = dict(at="2025-03-01T00:00:00+00:00", action="save", changed=1, confirmed=1)
        metadata = json.dumps(dict(confirmed=[0], pending=[], rules_key="", history=[entry]))
        result = json.dumps(dict(mode="rows", rows=[{"Amount": 20}], note="x" * 4096))
        original = '{"mode":"rows","rows":[{"Amount":10}]}'
        with self.engine.begin() as conn:
            # Bounded input buffers keep the fixture out of measured RSS.
            for first in range(0, self.batches, 100):
                batches, tasks, usage = [], [], []
                for i in range(first, min(first + 100, self.batches)):
                    batch = f"{i:012x}"
                    stamp = start + timedelta(seconds=i // 2)  # ties across page boundaries
                    jobs = []
                    for n in (2 * i, 2 * i + 1):
                        key = f"{n:08x}"
                        name = "ledger.xlsx"
                        jobs.append(dict(task_id=key, source_id=key, filename=name))
                        path = self.files / f"{key}_{name}"
                        tasks.append(dict(task_id=key, file_name=name, file_path=str(path), created_at=stamp,
                                          status="parsed", result_json=result))
                        usage.append(dict(task_id=key, batch_id=batch))
                    batches.append(dict(batch_id=batch, jobs_json=json.dumps(jobs), mode="pro", template_name="",
                                        created_at=stamp))
                conn.execute(ParseBatch.__table__.insert(), batches)
                conn.execute(ParseTask.__table__.insert(), tasks)
                conn.execute(TaskModelUsage.__table__.insert(), usage)
                conn.execute(ParseTaskMetrics.__table__.insert(), [dict(task_id=t["task_id"]) for t in tasks])
                conn.execute(ResultRevision.__table__.insert(), [
                    dict(task_id=t["task_id"], version=1, original_json=original, metadata_json=metadata)
                    for t in tasks])
            conn.exec_driver_sql("CREATE TABLE reclaim (payload BLOB)")
            conn.exec_driver_sql("INSERT INTO reclaim VALUES (zeroblob(1048576))")
            conn.exec_driver_sql("DROP TABLE reclaim")
        self.retained = {f"{n:08x}_ledger.xlsx" for n in range(12)}
        self.stale = {f"f{n:07x}_expired.xlsx" for n in range(24)}
        stamp = time.time() - 40 * 86400
        for name in sorted(self.retained | self.stale):
            path = self.files / name
            path.write_bytes(b"item")
            os.utime(path, (stamp, stamp))
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").first(), (0, 0, 0))

    def test_retained_history_queries_cleanup_and_compaction(self):
        locks = []

        @event.listens_for(self.engine, "handle_error")
        def track(context):
            code = getattr(context.original_exception, "sqlite_errorcode", 0)
            if code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                locks.append(code)

        self.seed()
        get = self.client.get
        get("/tasks?limit=1").raise_for_status()
        get("/batches?limit=1").raise_for_status()
        gc.collect()
        monitor = ProcessWindow()
        timings = {}

        def measured(label, request, repeats=1):
            runs = []
            for _ in range(repeats):
                start = time.perf_counter()
                data = request().raise_for_status().json()
                runs.append(time.perf_counter() - start)
                monitor.sample()
            timings[label] = round(median(runs) * 1000, 3)
            return data

        with ThreadPoolExecutor(max_workers=1) as pool:
            sampler = pool.submit(monitor.poll)
            try:
                for endpoint, count in [("batches", self.batches), ("tasks", self.batches * 2)]:
                    size = 17
                    url = f"/{endpoint}?limit={size}&offset={count-size}"
                    page = measured(endpoint, lambda: get(url), 7 if _TRACE_HISTORY else 1)
                    self.assertEqual(page["total"], count)
                    keys = [r["batch_id" if endpoint == "batches" else "task_id"] for r in page[endpoint]]
                    self.assertEqual(keys, [f"{n:012x}" if endpoint == "batches" else f"{n:08x}"
                                            for n in reversed(range(size))])
                versions = measured("versions", lambda: get("/task/00000000/versions"), 7 if _TRACE_HISTORY else 1)
                self.assertEqual([v["version"] for v in versions["versions"]], [1, 0])
                preview = measured("preview", lambda: get("/storage/preview"), 3 if _TRACE_HISTORY else 1)
                self.assertEqual({c["name"] for c in preview["candidates"]}, self.stale)
                cleaned = measured("cleanup", lambda: self.client.post("/storage/cleanup", json={"token": preview["token"]}))
                self.assertEqual(cleaned, dict(deleted=24, bytes=96, skipped=0, failed=0))
                after = measured("vacuum", lambda: self.client.post("/storage/vacuum"))
            finally:
                monitor.stop.set()
                sampler.result(timeout=5)
        self.assertEqual(locks, [])
        self.assertEqual(self.engine.pool.checkedout(), 0)
        vacuum = after["vacuum"]
        self.assertGreater(vacuum["reclaimed_bytes"], 512 * 1024)
        self.assertEqual(vacuum["after_bytes"], self.path.stat().st_size)
        self.assertEqual(after["database_health"]["freelist_count"], 0)
        self.assertEqual(after["count"], 0)
        self.assertEqual({f.name for f in self.files.iterdir()}, self.retained)
        wal = Path(str(self.path) + "-wal")
        self.assertFalse(wal.exists() and wal.stat().st_size)
        with self.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("PRAGMA quick_check").scalar(), "ok")
            for table, n in (("parse_batches", 1), ("parse_tasks", 2), ("result_revisions", 2)):
                self.assertEqual(conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar(), self.batches * n)
        self.assertLess(sum(timings.values()), 15000, timings)
        rss, handles = zip(monitor.baseline, monitor.peak)
        if sys.platform == "win32":
            self.assertNotIn(None, rss)
            self.assertNotIn(None, handles)
        if None not in rss:
            self.assertLess(rss[1] - rss[0], 64 * _MIB)
        if _TRACE_HISTORY:
            print("Batches", self.batches, "Tasks and revisions each", self.batches * 2, "ms", timings)
            print("RSS MiB", [round(v/_MIB, 3) if v is not None else None for v in rss],
                  "Windows handles", handles, "lock conflicts", len(locks), "vacuum bytes", vacuum)


class BusinessScaleTests(unittest.TestCase):
    api = acceptance.OfflineAcceptanceTests.api
    settle = acceptance.OfflineAcceptanceTests.settle

    def setUp(self):
        self.enterContext(patch.object(quality_index, "_entries", OrderedDict()))
        self.enterContext(patch.object(quality_index, "_used", 0))
        acceptance.OfflineAcceptanceTests.setUp(self)
        self.scratch = self.history.parent / "scratch"
        self.scratch.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.scratch)))
        self.enterContext(patch.dict(os.environ, {key: str(self.scratch) for key in ("TEMP", "TMP", "TMPDIR")}))
        self.client.timeout = 45
        self.templates = [("合同.xlsx", excel_template()), ("对账.docx", word_template())]

    def model(self, request):
        self.calls.append("unexpected")
        self.fail("The two native XLSX inputs must not call a model")

    def check_groups(self, ids, count):
        prefix = "/results/duplicates/"
        # Deliberately omit Currency. Amount-based matching must still isolate it.
        query = dict(items=[dict(task_id=t, version=0) for t in ids], fields=[LEDGER[i] for i in (0, 1, 5)])
        groups = count // 8
        for offset in range(0, groups, 40):
            result = self.api(prefix + "groups", json=dict(query, offset=offset, limit=40))
            self.assertEqual((result["total"], result["rows"]), (groups, 2 * groups))
            self.assertEqual([(g["row"], g["size"]) for g in result["groups"]],
                             [(4 * i, 2) for i in range(offset, min(groups, offset + 40))])
        scope = dict(query, snapshot=result["snapshot"])
        last = dict(scope, group=groups - 1)
        detail = self.api(prefix + "detail", json=last)
        self.assertEqual([(row["task_id"], row["row"]) for row in detail["rows"]],
                         [(t, 4 * (groups - 1)) for t in ids])
        changes = [dict(index=0, status="keep"), dict(index=1, status="ignore")]
        decision = self.api(prefix + "decide", json=dict(last, revision=0, changes=changes))
        self.assertEqual((decision["kept"], decision["ignored"]), (1, 1))
        report = self.api(prefix + "export", json=dict(scope, revision=1, format="json"))
        self.assertEqual(len(report["records"]), 2 * groups)
        self.assertEqual([r["status"] for r in report["records"][-2:]], ["keep", "ignore"])

    def check_book(self, stream, expected):
        with closing(load_workbook(stream)) as book:
            last = 2 + len(expected)
            sheet = book[_DETAIL]
            self.assertEqual(sheet.max_row, last + 1)
            self.assertIn(f"A{last + 1}:F{last + 1}", sheet.merged_cells)
            self.assertEqual(sheet[f"G{last + 1}"].value, f"=COUNTA(A3:A{last})")
            self.assertEqual(book["参数"].sheet_state, "hidden")
            self.assertEqual(list(book["各币种汇总"].values), [
                *((code, f'=SUMIF(分期明细!C3:C{last},"{code}",分期明细!F3:F{last})') for code in _CURRENCIES),
                ("条数", "='分期明细'!$G$" + str(last + 1))])
            data = sheet.iter_rows(min_row=3, max_row=last)
            for i, (cells, values) in enumerate(zip(data, expected, strict=True), 3):
                self.assertEqual(tuple(c.value for c in cells[:3]), values[:3])
                self.assertEqual(cells[6].value, f"=ROUND((F{i}-D{i}-E{i})*'参数'!$A$1,2)")
                for cell, text in zip(cells[3:6], values[3:], strict=True):
                    self.assertEqual((cell.number_format, cell.data_type), (_MASK, "n"))
                    number = Decimal(text.replace(",", "").replace("(", "-").rstrip(")"))
                    self.assertEqual(Decimal(str(cell.value)), number)

    def check_doc(self, stream, expected):
        doc = Document(stream)
        self.assertEqual(doc.sections[0].header.paragraphs[0].text, "离线分期对账")
        table = doc.tables[0]
        self.assertEqual(table.style.name, "Table Grid")
        self.assertEqual(len(table.rows), len(expected) + 3)
        self.assertEqual(table.rows[-1]._tr.xpath(".//w:fldSimple/@w:instr"), ["=COUNT(ABOVE)"])
        for row, values in zip(table.rows[2:-1], expected, strict=True):
            cells = row.cells
            self.assertEqual(tuple(c.text for c in cells), values)
            self.assertTrue(cells[0].paragraphs[0].runs[0].bold)

    def check_template(self, params, pair, expected):
        name, template = pair
        excel = name.endswith(".xlsx")
        data = dict(params, sheet_name=_DETAIL) if excel else params
        files = {"template_file": (name, template)}
        preview = self.api("/autofill/preview", files=files, data=data)
        self.assertEqual([t["target"] for t in preview["targets"]], list(_GROUPED if excel else PAYMENTS))
        if excel:
            data["mapping"] = json.dumps(dict(zip(_GROUPED[3:], LEDGER[3:], strict=True)))
        output = self.api("/autofill/batch", files=files, data=data)
        self.assertEqual(output["fill_summary"]["written_rows"], len(expected))
        response = self.client.get(output["download_url"]).raise_for_status()
        self.assertIn("attachment", response.headers["content-disposition"])
        with BytesIO(response.content) as stream:
            (self.check_book if excel else self.check_doc)(stream, expected)

    def check_exports(self, params, batch, expected):
        # A review decision must never silently remove rows from other downloads.
        result = self.api("/export/json", params=params)
        self.assertEqual(result["columns"], list(LEDGER))
        self.assertEqual([tuple(r[k] for k in LEDGER) for r in result["rows"]], expected)
        text = self.client.get("/export/csv", params=params).raise_for_status().content.decode("utf-8-sig")
        self.assertEqual([tuple(row) for row in csv.reader(StringIO(text))], [LEDGER, *expected])
        params = dict(params, batch_id=batch)
        response = self.client.get("/export/excel/batch", params=params).raise_for_status()
        with BytesIO(response.content) as stream, closing(load_workbook(stream, read_only=True)) as book:
            self.assertEqual(list(book.active.values), [LEDGER, *expected])
        response = self.client.get("/export/docx/batch", params=params).raise_for_status()
        with BytesIO(response.content) as stream:
            tables = Document(stream).tables
            self.assertEqual(len(tables), 2)
            half = len(expected) // 2
            for table, source in zip(tables, (expected[:half], expected[half:]), strict=True):
                self.assertEqual([tuple(c.text for c in row.cells) for row in table.rows], [LEDGER, *source])

    def workflow(self, files, expected, monitor=None):
        started = step = time.perf_counter()
        elapsed = {}

        def mark(label):
            nonlocal step
            if monitor:
                monitor.sample()
            now = time.perf_counter()
            elapsed[label], step = now - step, now

        batch = self.api("/llm/parse/batch", files=files)["batch_id"]
        tasks = self.settle("/batches/" + batch)["tasks"]
        self.assertEqual([job["status"] for job in tasks], ["parsed", "parsed"], tasks)
        ids = [t["task_id"] for t in tasks]
        params = {"task_ids": ",".join(ids)}
        mark("parse")
        self.check_groups(ids, len(expected))
        mark("duplicates")
        for pair in self.templates:
            self.check_template(params, pair, expected)
            mark(pair[0][-4:])
        self.check_exports(params, batch, expected)
        mark("exports")
        elapsed["total"] = step - started
        return elapsed

    def check_idle(self):
        deadline = time.monotonic() + 3
        while self.engine.pool.checkedout() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(self.calls, [])
        for folder in (self.scratch, self.history / ".a23-temp"):
            if folder.exists():
                self.assertEqual(list(folder.iterdir()), [])
        gc.collect()

    def test_two_ledgers_through_real_http(self):
        self.workflow(*ledgers(8))  # warm readers, writers, SQLite and the connection pool
        files, expected = ledgers(_ROWS)
        self.assertEqual(len(expected), _ROWS)
        self.check_idle()
        initial = open_files(self.history.parent)
        monitor = ProcessWindow()
        with ThreadPoolExecutor(max_workers=1) as pool:
            sampler = pool.submit(monitor.poll)
            try:
                elapsed = self.workflow(files, expected, monitor)
            finally:
                monitor.stop.set()
                sampler.result(timeout=5)
        self.check_idle()
        final = monitor.probe()
        self.assertFalse(open_files(self.history.parent) - initial)
        rss, handles = zip(monitor.baseline, monitor.peak, final)
        if __name__ == "__main__":
            print("Rows", _ROWS, "samples", monitor.samples)
            print("Elapsed seconds", {k: round(v, 3) for k, v in elapsed.items()})
            print("RSS MiB (baseline, sampled peak, after GC)",
                  [round(x / _MIB, 2) for x in rss] if None not in rss else "unavailable")
            print("Windows handles (baseline, sampled peak, after GC)",
                  list(handles) if None not in handles else "unavailable")
        self.assertGreater(monitor.samples, 5)
        self.assertLess(elapsed["total"], 30 if _ROWS == 384 else 90, elapsed)
        if sys.platform == "win32":
            self.assertNotIn(None, rss)
            self.assertNotIn(None, handles)
        if None not in rss:
            self.assertLess(rss[1] - rss[0], (96 if _ROWS == 384 else 192) * _MIB, rss)
            self.assertLess(rss[2] - rss[0], (48 if _ROWS == 384 else 96) * _MIB, rss)
        if None not in handles:
            self.assertLessEqual(handles[1] - handles[0], 64, handles)
            self.assertLessEqual(handles[2] - handles[0], 16, handles)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--large", action="store_true")
    modes.add_argument("--trace-10k", action="store_true")
    modes.add_argument("--trace-50k", action="store_true")
    modes.add_argument("--trace-lru", action="store_true")
    modes.add_argument("--trace-complex", action="store_true")
    modes.add_argument("--trace-history", action="store_true")
    modes.add_argument("--trace-disk", action="store_true")
    options, rest = parser.parse_known_args(sys.argv[1:])
    if options.large:
        _ROWS = 1200
    _TRACE_10K = options.trace_10k
    _TRACE_50K = options.trace_50k
    _TRACE_LRU = options.trace_lru
    _TRACE_COMPLEX = options.trace_complex
    _TRACE_HISTORY = options.trace_history
    _TRACE_DISK = options.trace_disk
    target = "BusinessScaleUnitTests.test_multisheet_source_index_after_filtering" if _TRACE_10K else None
    if _TRACE_50K:
        target = "BusinessScaleUnitTests.test_segmented_source_preview"
    if _TRACE_LRU:
        target = "BusinessScaleUnitTests.test_source_offsets_under_concurrent_lru_eviction"
    if _TRACE_COMPLEX:
        target = "BusinessScaleUnitTests.test_complex_source_offsets_under_concurrent_lru_eviction"
    if _TRACE_HISTORY:
        target = "HistoryScaleTests.test_retained_history_queries_cleanup_and_compaction"
    if _TRACE_DISK:
        target = "DiskScaleTests.test_physical_files_lock_interruption_and_fresh_retry"
    unittest.main(argv=[sys.argv[0], *rest], defaultTest=target)
