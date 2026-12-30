"""Offline checks of request-local pypdf reader ownership and cleanup."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException, UploadFile
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject, RectangleObject
import pypdfium2 as pdfium

from tests.isolated_runtime import offline_network
from backend import pdf_tool_common as common, pdf_tools
from backend.pdf_tool_inspect import inspect_pdf


def document(*, protected=False):
    writer = PdfWriter()
    for index in range(4):
        page = writer.add_blank_page(152, 216)
        page.cropbox = RectangleObject([12, 15, 132, 200])
        page.rotate(index * 90)
        if index % 2:
            page[NameObject("/UserUnit")] = NumberObject(2)
    if protected:
        writer.encrypt("read-only", owner_password="owner", algorithm="AES-256")
    with BytesIO() as stream:
        writer.write(stream)
        return stream.getvalue()


@contextmanager
def opened_readers():
    """Observe real parser construction, including the identity of each input."""
    opened = []
    original = PdfReader.__init__

    def record(reader, stream, *args, **kwargs):
        original(reader, stream, *args, **kwargs)
        if isinstance(stream, BytesIO):
            opened.append((stream.getvalue(), reader))

    with patch.object(PdfReader, "__init__", record):
        yield opened


def run(action, raw, **options):
    with BytesIO(raw) as stream:
        upload = UploadFile(file=stream, filename="sample.pdf")
        return pdf_tools.run_tool(action, [upload], json.dumps(options), None)


class ReaderReuseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.raw = document()

    def test_original_parsed_once_per_request_in_read_and_edit_paths(self):
        for action, options in [
            ("preview", {"offset": 2}), ("inspect", {"estimateOCR": True}),
            ("impact", {"operation": "extract", "pages": "2,1"}),
            ("compress-analysis", {}), ("extract", {"pages": "3,1"}),
            ("rotate", {"angle": 90}), ("numbers", {"pages": "2"}),
            ("pdf-image", {"pages": "1", "dpi": 72}),
        ]:
            with self.subTest(action=action), opened_readers() as readers:
                run(action, self.raw, **options)
                source = [r for data, r in readers if data == self.raw]
                self.assertEqual(len(source), 1)
                self.assertTrue(source[0].stream.closed)
                self.assertIsNone(common._source_scope.get())

    def test_only_exact_input_identity_can_claim_reader_and_only_once(self):
        other = memoryview(self.raw).tobytes()
        self.assertIsNot(self.raw, other)
        with common.reader_scope():
            with common.validation_reader(self.raw, handoff=True) as validated:
                self.assertEqual(len(validated.pages), 4)
            first = common.source_reader(other)
            self.assertIsNot(first, validated)
            self.assertIs(common.source_reader(self.raw), validated)
            validated.pages[0].rotate(90)
            second = common.source_reader(self.raw)
            self.assertIsNot(second, validated)
            self.assertEqual(first.pages[0].rotation, 0)
            self.assertEqual(second.pages[0].rotation, 0)
        self.assertTrue(all(r.stream.closed for r in (validated, first, second)))

    def test_nested_requests_threads_and_expired_contexts_do_not_share(self):
        def read():
            with common.source_view(self.raw) as reader:
                return reader

        with common.reader_scope():
            with common.validation_reader(self.raw, handoff=True) as validated:
                pass
            context = copy_context()
            with common.reader_scope():
                self.assertIsNot(read(), validated)
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertIsNot(pool.submit(context.run, read).result(timeout=5), validated)
            self.assertIs(common.source_reader(self.raw), validated)
        self.assertTrue(validated.stream.closed)
        self.assertIsNot(context.run(read), validated)

    def test_duplicate_uploads_keep_separate_mutable_readers(self):
        with opened_readers() as readers, common.reader_scope():
            for _ in range(2):
                self.assertIs(pdf_tools._pdf(self.raw, "", "merge", "")[0], self.raw)
            first = common.source_reader(self.raw)
            second = common.source_reader(self.raw)
            self.assertIsNot(first, second)
            first.pages[0].rotate(90)
            self.assertEqual(second.pages[0].rotation, 0)
        self.assertEqual(len(readers), 2)
        self.assertTrue(all(r.stream.closed for _, r in readers))

    def test_failed_parser_construction_closes_input_streams(self):
        with patch.object(PdfReader, "__init__", side_effect=ValueError("parse failure")) as init:
            with self.assertRaises(ValueError):
                pdf_tools._pdf(self.raw, "", "inspect", "")
            with self.assertRaises(ValueError):
                common.source_reader(self.raw)
        self.assertEqual(init.call_count, 2)
        self.assertTrue(all(call.args[0].closed for call in init.call_args_list))

    def test_capacity_fallback_and_early_validation_cleanup(self):
        for files, size in [(1, 3 * len(self.raw)), (3, len(self.raw))]:
            with (self.subTest(files=files, size=size),
                  patch.object(common, "_MAX_HANDOFF_FILES", files),
                  patch.object(common, "_MAX_HANDOFF_BYTES", size), common.reader_scope()):
                other = memoryview(self.raw).tobytes()
                with common.validation_reader(self.raw, handoff=True) as kept:
                    pass
                with common.validation_reader(other, handoff=True) as extra:
                    pass
                self.assertFalse(kept.stream.closed)
                self.assertTrue(extra.stream.closed)
                self.assertIsNot(common.source_reader(other), extra)
            self.assertTrue(kept.stream.closed)
        with common.reader_scope():
            with self.assertRaises(ValueError), common.validation_reader(self.raw, handoff=True) as failed:
                raise ValueError("validation failed")
            self.assertTrue(failed.stream.closed)
            self.assertIsNot(common.source_reader(self.raw), failed)

    def test_rewritten_bytes_use_fresh_reader_and_password_checks_repeat(self):
        raw = document(protected=True)
        with opened_readers() as readers:
            self.assertEqual(run("inspect", raw, password="owner")["total"], 4)
        self.assertEqual(len(readers), 2)
        self.assertEqual(readers[0][0], raw)
        self.assertNotEqual(readers[1][0], raw)
        self.assertTrue(all(r.stream.closed for _, r in readers))
        for password in ["read-only", "incorrect", ""]:
            with self.subTest(password=password), opened_readers() as readers:
                with self.assertRaises(HTTPException) as rejected:
                    run("inspect", raw, password=password)
                self.assertEqual(rejected.exception.status_code, 422)
                self.assertEqual(len(readers), 1)
                self.assertTrue(readers[0][1].stream.closed)

    def test_cancellation_releases_unconsumed_reader(self):
        def cancel(*args):
            common.current_job.get().cancelled.set()
            common.checkpoint()

        with patch("backend.pdf_pages.process", cancel), opened_readers() as readers:
            with self.assertRaises(HTTPException) as cancelled:
                run("rotate", self.raw, angle=90)
        self.assertEqual(cancelled.exception.status_code, 409)
        self.assertTrue(readers[0][1].stream.closed)
        self.assertIsNone(common._source_scope.get())
        self.assertEqual(run("inspect", self.raw)["total"], 4)

    def test_size_only_inspection_matches_full_pages_without_opening_page_handles(self):
        original = pdfium.PdfDocument.get_page_size

        def dimensions(document, index):
            self.assertTrue(common._pdfium_lock.locked())
            return original(document, index)

        full = inspect_pdf(self.raw, estimate_ocr=True)
        with (patch.object(pdfium.PdfDocument, "get_page_size", dimensions),
              patch.object(pdfium.PdfDocument, "get_page", side_effect=AssertionError("loaded page"))):
            sizes = inspect_pdf(self.raw)["sizes"]
        self.assertEqual(sizes, full["sizes"])
        self.assertEqual(sizes, [[120, 185], [370, 240]] * 2)
