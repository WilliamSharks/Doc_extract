"""Order, ownership and limits for full-page raster exports. All fixtures are local."""
from contextlib import closing
from io import BytesIO
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

from PIL import Image
from reportlab.lib.colors import blue, green
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_marks as marks


def report(count, size=A4):
    buf = BytesIO()
    canvas = Canvas(buf, pagesize=size, invariant=1)
    for i in range(count):
        canvas.setFillColorRGB(.2, .3, .8)
        canvas.rect(32, 775, 520, 34, fill=1, stroke=0)
        canvas.setFillColorRGB(1, 1, 1)
        canvas.setFont("Helvetica-Bold", 15)
        canvas.drawString(42, 786, f"Export review {i:03}")
        canvas.setFillColorRGB(0, 0, 0)
        canvas.setFont("Helvetica", 10)
        canvas.grid([32, 140, 340, 448, 552], [750 - j * 24 for j in range(29)])
        for j in range(28):
            row = [f"R-{count}-{j}", "Table example with fine lines", f"{i*j}.25", f"{1100+j}.50"]
            for x, value in zip([40, 146, 346, 456], row, strict=True):
                canvas.drawString(x, 735 - j * 24, value)
        canvas.setFillColorRGB(.9, .1, 0)
        canvas.setFillAlpha(.43)
        canvas.circle(464, 90, 45, fill=1)
        canvas.showPage()
    canvas.save()
    return "grid.pdf", buf.getvalue()


def mixed_pdf():
    buf = BytesIO()
    c = Canvas(buf, pagesize=(301, 353), invariant=1)
    for i in range(3):
        c.setFillColorRGB(.92, .23, .1)
        c.rect(30, 80, 180, 220, stroke=0, fill=1)
        with Image.new("RGBA", (100, 40), (20, 30, 200, 125)) as im:
            c.drawImage(ImageReader(im), 75, 100, 170, 116, mask="auto")
        c.acroForm.textfield(name=f"item{i}", x=32, y=32, width=160, height=28,
                             value=f"Entry {i}", fillColor=green, textColor=blue)
        c.textAnnotation("Check", (232, 275, 260, 300))
        c.showPage()
    c.save()
    return "proof.pdf", buf.getvalue()


class RenderScaleTests(unittest.TestCase):
    def test_bgr_reference_bytes_include_color_transparency_forms_annotations_and_dpi(self):
        source = mixed_pdf()
        for fmt in ("jpeg", "png"):
            with self.subTest(fmt=fmt):
                outputs = marks.process("pdf-image", [source], {"pages": "3,1,2", "format": fmt, "dpi": 300})
                with marks.pdfium_document(source[1], forms=True) as (doc, _):
                    for index, (name, data) in zip((2, 0, 1), outputs, strict=True):
                        self.assertIn(f"第{index+1}页", name)
                        with marks._pdfium_lock, closing(doc[index]) as page:
                            reference = marks.bitmap_image(page.render(scale=300/72, draw_annots=True))
                        expected = BytesIO()
                        opts = {"quality": 93, "subsampling": 0} if fmt == "jpeg" else {}
                        with closing(reference):
                            reference.save(expected, format=fmt, dpi=(300, 300), **opts)
                        self.assertTrue(data == expected.getvalue(), (fmt, name))

    def test_only_one_frame_ahead_and_pdfium_stays_on_the_caller(self):
        source = report(4, (300, 360))
        main = threading.current_thread()
        paired = [threading.Event(), threading.Event()]
        rendered, encoded, buffers = [], [], []
        render, encode = marks.pdfium.PdfPage.render, marks._encode_frame

        def tracked_render(page, **kwargs):
            self.assertIs(threading.current_thread(), main)
            self.assertTrue(marks._pdfium_lock.locked())
            i = len(rendered)
            if i == 2:
                self.assertEqual(len(encoded), 2)
            bitmap = render(page, **kwargs)
            rendered.append(i)
            buffers.append(weakref.ref(bitmap.buffer))
            if i % 2:
                paired[i // 2].set()
            return bitmap

        def tracked_encode(*args):
            i = len(encoded)
            if i % 2 == 0:
                self.assertIsNot(threading.current_thread(), main)
                self.assertTrue(paired[i // 2].wait(5))
            else:
                self.assertIs(threading.current_thread(), main)
            data = encode(*args)
            encoded.append(i)
            return data

        with patch.object(marks, "_MAX_TOTAL_PIXELS", 4_000_000), \
                patch.object(marks.pdfium.PdfPage, "render", tracked_render), \
                patch.object(marks, "_encode_frame", tracked_encode):
            results = marks.process("pdf-image", [source], {"dpi": 300})
        self.assertEqual(len(results), 4)
        self.assertEqual(rendered, encoded)
        self.assertTrue(all(ref() is None for ref in buffers))

    def test_cancellation_and_encoder_errors_join_worker_before_returning(self):
        source = report(5, (300, 360))
        for cancel in (True, False):
            workers = []
            job = SimpleNamespace(cancelled=threading.Event(), progress=0)

            def interrupt(*args):
                workers.append(threading.current_thread())
                if cancel:
                    job.cancelled.set()
                    return b"cancelled"
                raise marks._Invalid("encoder stopped")

            token = marks.current_job.set(job)
            try:
                with self.subTest(cancel=cancel), patch.object(marks, "_encode_frame", interrupt), \
                        patch.object(marks, "_render_frame", wraps=marks._render_frame) as render:
                    with self.assertRaises(InterruptedError if cancel else marks._Invalid):
                        marks.process("pdf-image", [source], {"format": "jpeg", "dpi": 300})
                    self.assertLessEqual(render.call_count, 2)
                    self.assertEqual(len(workers), 1)
                    self.assertFalse(workers[0].is_alive())
            finally:
                marks.current_job.reset(token)

    def test_inline_small_and_single_page_paths_keep_total_output_limit(self):
        small = report(2, (123, 98))
        with patch.object(marks.ThreadPoolExecutor, "submit", side_effect=AssertionError("extra worker")):
            two = marks.process("pdf-image", [small], {"dpi": 72})
            self.assertEqual(len(marks.process("pdf-image", [report(1)], {"dpi": 300})), 1)
            with patch.object(marks, "_MAX_BYTES", sum(len(data) for _, data in two)-1):
                with self.assertRaisesRegex(ValueError, "过大"):
                    marks.process("pdf-image", [small], {"dpi": 72})


def benchmark(fmt):
    """Set PYTHONPATH to the demo tree being measured. Run this file --benchmark png or jpeg."""
    from hashlib import sha256
    from time import perf_counter
    import psutil

    source = report(14)
    start = perf_counter()
    results = marks.process("pdf-image", [source], {"format": fmt, "dpi": 300})
    elapsed = perf_counter() - start
    peak = psutil.Process().memory_info().peak_wset
    digest = sha256()
    for _, data in results:
        digest.update(data)
    print(fmt, len(results), round(elapsed, 4), round(peak / 2**20, 1),
          sum(len(data) for _, data in results), digest.hexdigest())


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--benchmark":
        benchmark(sys.argv[2])
    else:
        unittest.main()
