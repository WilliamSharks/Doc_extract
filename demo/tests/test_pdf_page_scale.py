"""Large split plans and navigable PDF parts, without external fixtures.

Time either version by setting PYTHONPATH to its demo directory, then run
python -B -X utf8 demo/tests/test_pdf_page_scale.py --benchmark
"""
from io import BytesIO
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.generic import NameObject, TextStringObject

from backend import pdf_pages as pages
from backend.pdf_tool_common import current_job


def _bytes(writer):
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


def _book(count):
    writer = PdfWriter()
    for i in range(count):
        writer.add_blank_page(width=320+i % 25, height=400)
    for i in range(count):
        writer.add_outline_item(f"b{i:04}", i)
    for i in range(count):
        writer.add_named_destination(f"n{i:04}", i)
    return _bytes(writer)


class TestPageScale(unittest.TestCase):
    def test_each_part_imports_just_its_navigation_and_batches_are_planned_once(self):
        data = _book(100)
        append = PdfWriter.append
        visits = []

        def capture(writer, reader, **kwargs):
            visits.append((len(reader.named_destinations), len(reader.outline)))
            return append(writer, reader, **kwargs)

        with patch.object(PdfWriter, "append", capture), patch.object(pages, "_batches", wraps=pages._batches) as plan:
            parts = pages.process("extract", [("sample.pdf", data)], {"pages": "71-100,1-70", "separate": True})
            self.assertEqual(plan.call_count, 1)
        self.assertEqual(visits, [(1, 1)] * 100)
        for i, (_, raw) in zip([*range(70, 100), *range(70)], parts, strict=True):
            book = PdfReader(BytesIO(raw), strict=True)
            self.assertEqual([x.title for x in book.outline], [f"b{i:04}"])
            self.assertEqual(list(book.named_destinations), [f"n{i:04}"])
            self.assertEqual(book.get_destination_page_number(book.outline[0]), 0)
            self.assertEqual(book.get_destination_page_number(book.named_destinations[f"n{i:04}"]), 0)

    def test_overlapping_parts_retain_relevant_ancestors_links_fields_and_labels(self):
        from tests.test_pdf_page_references import _links, _source

        writer = PdfWriter(clone_from=PdfReader(BytesIO(_source("A")[1])))
        parent = writer.add_outline_item("Root", 2)
        first = writer.add_outline_item("Section 1", 0, parent=parent)
        child = writer.add_outline_item("Detail", 1, parent=first, bold=True)
        child.get_object()["/A"][NameObject("/D")] = TextStringObject("detail")
        writer.add_outline_item("Section 3", 2, parent=parent)
        parts = pages.process("split", [("forms.pdf", _bytes(writer))], {"groups": "2、1,3,2"})
        first, middle, last = [PdfReader(BytesIO(raw), strict=True) for _, raw in parts]
        self.assertEqual(first.page_labels, ["A-4", "A-3"])
        self.assertEqual([i for i, _ in _links(first, 1)], [0] * 4)
        self.assertEqual([x.title for x in middle.outline if not isinstance(x, list)], ["A3", "Root"])
        self.assertEqual([x.title for x in middle.outline[-1]], ["Section 3"])
        self.assertEqual(middle.named_destinations, {})
        self.assertFalse(middle.get_form_text_fields())
        for book in (first, last):
            self.assertEqual(book.get_form_text_fields(), {"amount": "A234"})
            self.assertEqual(book.outline[-2].title, "Root")
            self.assertEqual(book.outline[-1][0].title, "Section 1")
            detail = book.outline[-1][-1][0]
            self.assertEqual(detail.title, "Detail")
            self.assertEqual(detail["/F"], 2)
            self.assertEqual(book.get_destination_page_number(detail), 0)

    def test_cancellation_restores_the_source_tree_and_name_cache(self):
        raw = _book(6)
        reader = PdfReader(BytesIO(raw))
        original = reader.root_object.raw_get("/Outlines")
        names = reader.named_destinations
        expected = dict(names)
        with patch.object(pages, "source_reader", return_value=reader), \
                patch.object(PdfWriter, "append", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            pages.process("split", [("book.pdf", raw)], {"every": 2})
        self.assertIs(reader.root_object.raw_get("/Outlines"), original)
        self.assertEqual(reader.named_destinations, expected)
        self.assertEqual(names, expected)
        self.assertEqual(len(reader.outline), 6)

    def test_cancellation_interrupts_a_single_large_append_before_the_next_page(self):
        raw = _book(80)
        job = SimpleNamespace(cancelled=Event())
        add = PdfWriter.add_page
        seen = []

        def cancel(writer, page, *args, **kwargs):
            result = add(writer, page, *args, **kwargs)
            seen.append(result)
            job.cancelled.set()
            return result

        token = current_job.set(job)
        try:
            with patch.object(PdfWriter, "add_page", cancel), self.assertRaises(InterruptedError):
                pages.process("extract", [("book.pdf", raw)], {})
        finally:
            current_job.reset(token)
        self.assertEqual(len(seen), 1)

    def test_duplicate_labels_remain_unique_and_renumber_skips_label_resolution(self):
        writer = PdfWriter()
        for _ in range(80):
            writer.add_blank_page(width=100, height=100)
        writer.set_page_label(0, 79, prefix="Repeated")
        data = [("repeated.pdf", _bytes(writer))]
        (name, raw), = pages.process("extract", data, {})
        labels = PdfReader(BytesIO(raw)).page_labels
        self.assertEqual(labels, ["Repeated", *(f"Repeated ({i})" for i in range(2, 81))])
        with patch.object(PdfReader, "page_labels", property(lambda _: self.fail("unused labels"))):
            parts = pages.process("split", data, {"every": 8, "labelMode": "renumber"})
        self.assertEqual(len(parts), 10)
        self.assertTrue(all("/PageLabels" not in PdfReader(BytesIO(raw)).root_object for _, raw in parts))

    def test_link_summary_keeps_total_and_only_the_first_eight_unique_pairs(self):
        writer = PdfWriter()
        for _ in range(15):
            writer.add_blank_page(width=100, height=100)
        for i in [1, 1, *range(2, 15)]:
            writer.add_annotation(0, Link(rect=(1, 1, 50, 50), target_page_index=i))
        notes = pages.page_impact("split", _bytes(writer), {"every": 1})["notes"]
        self.assertEqual(len(notes), 9)
        self.assertIn("第 9 页", notes[7])
        self.assertIn("15 条", notes[-1])


def benchmark():
    import gc
    from hashlib import sha256
    from statistics import median
    from time import perf_counter

    data = [("sample.pdf", _book(500))]
    for action, options in (("split", {"every": 1}), ("extract", {"pages": "381-480,1-30", "separate": True})):
        times = []
        for _ in range(3):
            gc.collect()
            start = perf_counter()
            results = pages.process(action, data, options)
            times.append(perf_counter()-start)
        digest = sha256(b"".join(raw for _, raw in results)).hexdigest()
        print(action, len(results), f"{median(times):.4f}s", digest)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--benchmark"]:
        benchmark()
    else:
        unittest.main()
