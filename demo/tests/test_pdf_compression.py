"""Offline compression analysis uses source bytes and the compressor's image rules."""
from io import BytesIO
from random import Random
import unittest
from unittest.mock import patch

from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject,
                           EncodedStreamObject, NameObject)
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_compression as analysis
from backend.pdf_pages import process
from backend.pdf_tool_common import current_job
from backend.pdf_tools import _Job


def _picture(*, mask=False, nested=False, direct=True):
    buf = BytesIO()
    doc = Canvas(buf, pagesize=(400, 320), invariant=True)
    image = Image.frombytes("RGB", (300, 220), Random(7).randbytes(300 * 220 * 3))
    if mask:
        image.putalpha(128)
    src = ImageReader(image)
    if nested:
        doc.beginForm("Card")
        doc.drawImage(src, 0, 0, mask="auto")
        doc.endForm()
    for _ in range(2):
        if nested:
            doc.doForm("Card")
        if direct:
            doc.drawImage(src, 40, 20, mask="auto")
        doc.showPage()
    doc.save()
    return buf.getvalue()


def _font_and_text():
    writer = PdfWriter()

    def stream(data):
        obj = DecodedStreamObject()
        obj.set_data(data)
        return writer._add_object(obj.flate_encode())

    def mapping(**fields):
        return DictionaryObject({NameObject("/" + name): obj for name, obj in fields.items()})

    program = stream(Random(3).randbytes(5000))
    unicode_map = stream(b"begincmap\nendcmap")
    descendant = mapping(FontDescriptor=mapping(FontFile2=program))
    font = mapping(DescendantFonts=ArrayObject([descendant]), ToUnicode=unicode_map)
    text = stream(b"BT /F1 12 Tf (A) Tj ET\n" * 50)
    path = stream(b"0 0 m 10 10 l S\n" * 50)
    for _ in range(2):
        page = writer.add_blank_page(100, 120)
        page[NameObject("/Resources")] = mapping(Font=mapping(F1=font, F2=font))
        page[NameObject("/Contents")] = ArrayObject([text, path])
    buf = BytesIO()
    writer.write(buf)
    size = lambda refs: sum(len(ref.get_object()._data) for ref in refs)
    return buf.getvalue(), size([program, unicode_map]), size([text, path])


class CompressionAnalysisTests(unittest.TestCase):
    def inspect(self, data):
        stats = analysis.compression_analysis(data)
        self.assertEqual(stats["total"], len(data))
        self.assertEqual(stats["pages"], 2)
        groups = [stats[k] for k in ("images", "fonts", "content", "other")]
        self.assertGreaterEqual(min(groups), 0)
        self.assertEqual(sum(groups), len(data))
        self.assertLessEqual(stats["eligibleBytes"], stats["images"])
        return stats

    def test_image_shared_between_pages_and_form(self):
        data = _picture(nested=True)
        objects = PdfReader(BytesIO(data)).pages[0]["/Resources"]["/XObject"]
        photo = next(obj.get_object() for obj in objects.values()
                     if obj.get_object()["/Subtype"] == "/Image")
        stats = self.inspect(data)
        self.assertTrue(stats["complete"])
        self.assertEqual(stats["imageCount"], 1)
        self.assertEqual(stats["images"], len(photo._data))
        self.assertEqual(stats["eligibleCount"], 1)
        self.assertEqual(stats["eligibleBytes"], stats["images"])
        self.assertEqual(stats["recommended"], "balanced")

    def test_nested_only_and_transparent_images_are_kept(self):
        for data, count in ((_picture(nested=True, direct=False), 1), (_picture(mask=True), 2)):
            stats = self.inspect(data)
            self.assertTrue(stats["complete"])
            self.assertEqual(stats["imageCount"], count)
            self.assertGreater(stats["images"], 0)
            self.assertEqual(stats["eligibleCount"], 0)
            self.assertEqual(stats["eligibleBytes"], 0)
            self.assertEqual(stats["recommended"], "lossless")

    def test_annotation_forms_and_cyclic_resources_count_once(self):
        original = _picture(nested=True, direct=False)
        writer = PdfWriter(clone_from=PdfReader(BytesIO(original)))
        for page in writer.pages:
            objects = page["/Resources"]["/XObject"]
            form = next(iter(objects.values()))
            form.get_object()["/Resources"]["/XObject"][NameObject("/Cycle")] = form
            del page["/Resources"]["/XObject"]
            states = DictionaryObject({NameObject("/On"): form, NameObject("/Off"): form})
            ap = DictionaryObject({NameObject("/N"): states})
            annotation = DictionaryObject({NameObject("/AP"): ap})
            page[NameObject("/Annots")] = ArrayObject([annotation])
        buf = BytesIO()
        writer.write(buf)
        stats, baseline = self.inspect(buf.getvalue()), self.inspect(original)
        self.assertTrue(stats["complete"])
        self.assertEqual(stats["imageCount"], 1)
        self.assertEqual(stats["images"], baseline["images"])
        self.assertEqual(stats["content"], baseline["content"])
        self.assertEqual(stats["eligibleCount"], 0)

    def test_shared_font_and_page_streams_without_inflating_them(self):
        data, font_bytes, content_bytes = _font_and_text()
        with patch.object(EncodedStreamObject, "get_data", side_effect=AssertionError) as decoder:
            stats = self.inspect(data)
            decoder.assert_not_called()
        self.assertTrue(stats["complete"])
        self.assertEqual(stats["fontCount"], 1)
        self.assertEqual(stats["fonts"], font_bytes)
        self.assertEqual(stats["content"], content_bytes)
        self.assertEqual(stats["images"], 0)
        self.assertTrue(any("字体占比" in msg for msg in stats["notes"]))

    def test_partial_profile_and_photo_budget(self):
        data = _picture()
        with patch.object(analysis, "_MAX_VISITS", 2):
            stats = self.inspect(data)
            self.assertFalse(stats["complete"])
            self.assertEqual(stats["recommended"], "lossless")
            self.assertIn("部分", stats["notes"][0])
        with patch.object(analysis, "PHOTO_BUDGET", 60_000):
            stats = self.inspect(data)
            self.assertEqual(stats["imageCount"], 1)
            self.assertEqual(stats["eligibleCount"], 0)

    def test_compression_keeps_actual_savings_first_and_honors_cancellation(self):
        data = _picture()
        job = _Job()
        token = current_job.set(job)
        try:
            output = process("compress", [("input.pdf", data)], {"level": "balanced"})[0][1]
            self.assertLess(len(output), len(data))
            self.assertIn(f"体积减小 {1-len(output)/len(data):.1%}", job.notes[0])
            self.assertIn("已压缩 1 张", job.notes[0])
            self.assertIn("原件空间占比", job.notes[1])
            self.assertIn("图片及蒙版", job.notes[1])
            job.cancelled.set()
            with self.assertRaises(InterruptedError):
                self.inspect(data)
        finally:
            current_job.reset(token)
