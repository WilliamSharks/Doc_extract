"""Offline RapidOCR input checks and a reproducible optional model benchmark."""
from contextlib import closing
from hashlib import sha256
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from backend import pdf_office
from backend.pdf_tool_common import _pdfium_lock


def strokes(ink=193, paper=202):
    image = Image.new("RGB", (360, 168), (paper,) * 3)
    draw = ImageDraw.Draw(image)
    for y in (24, 68, 114):
        for x in range(31, 280, 16):
            draw.rectangle((x, y, x + 1, y + 19), (ink,) * 3)
    return image


class ScanQualityTests(unittest.TestCase):
    def test_passes_clear_pages_color_blank_gradients_and_out_of_budget_inputs_through(self):
        from random import Random
        from backend.pdf_scan_quality import recognize_scan
        color = strokes()
        ImageDraw.Draw(color).rectangle((30, 40, 50, 70), fill=(195, 200, 155))
        gradient = Image.linear_gradient("L").point(lambda i: 144 + i // 3)
        noise = Image.frombytes("L", (520, 320), Random(3456).randbytes(520*320)).point(lambda v: 190 + v//14)
        for image in (strokes(5, 248), strokes(188, 220), color, Image.new("L", (256, 200), 142), gradient, noise,
                      Image.new("RGB", (3001, 64)), Image.new("RGBA", (128, 128))):
            with self.subTest(mode=image.mode, size=image.size), closing(image):
                self.assertIs(recognize_scan(lambda x: x, image), image)

    def test_one_locked_inference_keeps_coordinates_text_and_original_pixels(self):
        with closing(strokes()) as source:
            pixels = source.tobytes()
            seen = []

            def engine(image):
                seen.append(image)
                self.assertTrue(pdf_office._ocr_lock.locked())
                self.assertFalse(_pdfium_lock.locked())
                self.assertEqual(source.size, image.size)
                self.assertLess(image.getpixel((31, 27)), image.getpixel((36, 27))-40)
                return SimpleNamespace(txts=["0028.40"], boxes=[[(31, 24), (101, 24), (101, 52), (31, 52)]])

            with patch.object(pdf_office, "_rapid_engine", return_value=engine):
                word, = pdf_office._ocr(source)
            self.assertEqual(word.value, "0028.40")
            self.assertEqual(word.box, (31, 24, 101, 52))
            self.assertEqual(source.tobytes(), pixels)
            self.assertEqual(len(seen), 1)
            with self.assertRaises(ValueError):
                seen[0].load()

    def test_failed_inference_does_not_retry_or_close_the_source(self):
        from backend.pdf_scan_quality import recognize_scan
        seen = []

        def fail(image):
            seen.append(image)
            raise RuntimeError("stop")

        with closing(strokes()) as source:
            with self.assertRaisesRegex(RuntimeError, "stop"):
                recognize_scan(fail, source)
            self.assertEqual(source.getpixel((31, 27)), (193,) * 3)
            self.assertEqual(len(seen), 1)
            with self.assertRaises(ValueError):
                seen[0].load()

    def test_cancel_after_correction_does_not_start_inference(self):
        from backend.pdf_scan_quality import recognize_scan
        with closing(strokes()) as source, \
                patch("backend.pdf_scan_quality.checkpoint", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                recognize_scan(lambda image: self.fail("unexpected inference"), source)
            self.assertEqual(source.getpixel((31, 27)), (193,) * 3)


# Each row represents one line of printing. Keep punctuation and leading zeros.
ANSWERS = (
    ("采购订单", "订单编号 A23071856", "合同金额 12345.67", "开票日期 2026-11-09", "商品数量 108"),
    ("费用报销", "报销单号 B00563871", "报销金额 690.25", "申请日期 2025-03-15", "附件数量 12"),
    ("到货签收", "物流单号 K98210654", "运费合计 8372.90", "到货日期 2026-08-21", "签收数量 406"),
    ("付款凭证", "凭证编号 P00921534", "支付金额 5608.02", "付款日期 2025-12-30", "单据数量 37"),
)

# kind, answer, paper, ink, font px, noise standard deviation, shadow range, blur, degrees
CASES = (
    ("clear", 0, 255, 20, 32, 0, 0, 0, 0),
    ("clear-gray", 1, 188, 34, 26, 1, 0, .5, 0),
    ("clear-small", 2, 244, 44, 15, 1, 0, .4, 0),
    ("clear-tilt", 3, 234, 34, 24, 1, 0, .55, -1.5),
    ("photocopy", 0, 240, 202, 26, 0, 0, .6, 0),
    ("gray", 1, 176, 150, 25, 1, 0, .7, 0),
    ("shaded", 2, 220, 188, 25, 1, 49, .45, 0),
    ("tilt", 3, 218, 188, 26, 0, 0, .6, 3),
    ("faint", 0, 246, 238, 24, 0, 0, .45, 0),
    ("faint-gray", 1, 186, 179, 19, 1, 36, .6, 0),
    ("faint-small", 2, 223, 208, 13, 1, 0, .45, .8),
    ("faint-tilt", 3, 188, 180, 21, 1, 42, .8, 3),
    ("small-tilt", 0, 175, 163, 14, 1, 28, .5, 2.4),
    ("small-noise", 1, 210, 197, 17, 2, 30, .65, 0),
    ("tiny", 2, 240, 202, 9, 1, 0, .3, 1),
    ("nearly-blank", 3, 242, 239, 28, 0, 0, .45, 0),
)


def fixture(case, font):
    import numpy as np
    from PIL import ImageFilter, ImageFont

    _, answer, paper, ink, size, noise, shade, blur, skew = case
    image = Image.new("L", (640, 340), paper)
    draw = ImageDraw.Draw(image)
    face = ImageFont.truetype(str(font), size)
    for i, line in enumerate(ANSWERS[answer]):
        draw.text((64, 23 + i*58), line, font=face, fill=ink)
    if blur:
        image = image.filter(ImageFilter.GaussianBlur(blur))
    if skew:
        image = image.rotate(skew, resample=Image.Resampling.BICUBIC, fillcolor=paper)
    if noise or shade:
        data = np.asarray(image, dtype=np.float32)
        data -= np.linspace(0, shade, image.width)
        data += np.random.default_rng(144).normal(0, noise, data.shape)
        image = Image.fromarray(np.clip(np.rint(data), 0, 255).astype(np.uint8))
    return image.convert("RGB")


def benchmark():
    """Point PYTHONPATH at either demo tree and run this file with --benchmark."""
    from collections import Counter
    from importlib.metadata import version
    import json
    import os
    from pathlib import Path
    import re
    import socket
    from time import perf_counter

    def tokens(lines):
        return Counter(word for line in lines for word in re.findall(r"[A-Z]?\d+(?:[.-]\d+)*", line))

    records = []
    font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
    with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")):
        engine = pdf_office._rapid_engine()
        if engine is None:
            raise RuntimeError("This benchmark requires the offline RapidOCR models.")
        for case in CASES:
            answers = ANSWERS[case[1]]
            seen = []
            with closing(fixture(case, font)) as source:
                def run(image):
                    seen.append(image is not source)
                    return engine(image)

                digest = sha256(source.tobytes()).hexdigest()
                with patch.object(pdf_office, "_rapid_engine", return_value=run):
                    start = perf_counter()
                    words = pdf_office._ocr(source)
                    elapsed = perf_counter() - start
                if len(seen) != 1 or sha256(source.tobytes()).hexdigest() != digest:
                    raise AssertionError("Unexpected inference count or source change")
            lines = [w if isinstance(w, str) else w.value for w in words]
            expected = ["".join(line.split()) for line in answers]
            actual = ["".join(line.split()) for line in lines]
            records.append(dict(case=case, expected=answers, actual=lines, source_sha256=digest,
                                changed=seen[0], seconds=round(elapsed, 4),
                                lines=(Counter(expected) & Counter(actual)).total(),
                                tokens=(tokens(expected) & tokens(actual)).total(),
                                extra_tokens=(tokens(actual) - tokens(expected)).total()))
    result = dict(versions={name: version(name) for name in ("Pillow", "numpy", "rapidocr", "onnxruntime")},
                  font_sha256=sha256(font.read_bytes()).hexdigest(), records=records)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    if sys.argv[1:] == ["--benchmark"]:
        benchmark()
    else:
        unittest.main()
