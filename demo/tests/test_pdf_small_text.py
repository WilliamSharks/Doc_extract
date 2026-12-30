"""Local model comparison for tiny print, including the original 9 px receipt."""
from contextlib import closing
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from backend import pdf_office as office


class SmallTextTests(unittest.TestCase):
    def test_retry_uses_source_pixels_after_margin_crop_and_keeps_review(self):
        first = SimpleNamespace(txts=["支付全额 5608.02"], scores=[.93],
                                boxes=[[(32, 32), (108, 32), (108, 44), (32, 44)]])
        engine = Mock(return_value=first)
        engine.load_img.side_effect = lambda view: view.getextrema()[0]
        seen = []

        def recognize(crops):
            seen.append((office._ocr_lock.locked(), crops))
            return SimpleNamespace(txts=["支付全额 5608.02", "支付金额 5608.02"], scores=[.94, .98])

        engine.recognize_txt.side_effect = recognize
        with Image.new("RGB", (1200, 1000), "white") as image, \
                patch.object(office, "_rapid_engine", return_value=engine):
            ImageDraw.Draw(image).rectangle((120, 500, 310, 579), fill="black")
            source = image.tobytes()
            word, = office._scan(image, office._Budget(), 0, (0, 0, 600, 500))
            self.assertEqual(word.box, (60, 250, 98, 256))
            self.assertEqual(word.value, "支付金额 5608.02")
            self.assertEqual(word.confidence, .93)
            self.assertTrue(word.uncertain)
            self.assertEqual(image.tobytes(), source)
        self.assertEqual(seen, [(True, [(0, 255), (0, 255)])])
        engine.assert_called_once()

    def test_close_scores_need_independent_same_page_evidence(self):
        from backend.pdf_scan_quality import refine_small_text
        engine = Mock()
        engine.recognize_txt.return_value = SimpleNamespace(txts=["到贷签收", "到货签收"], scores=[.91, .905])
        with Image.new("L", (100, 100)) as image:
            for evidence, expected in [(["到货日期"], "到货签收"), ([], "到贷签收"),
                                       (["到货日期", "到贷日期"], "到贷签收"), (["货物"], "到贷签收")]:
                word = office._Text("到贷签收", (1, 1, 41, 14), confidence=.92)
                trusted = [office._Text(text, (1, 20, 40, 32), confidence=.99) for text in evidence]
                refine_small_text(engine, image, [word, *trusted])
                self.assertEqual(word.value, expected)
                self.assertLessEqual(word.confidence, .92)

    def test_no_numeric_punctuation_spacing_or_multichar_edits(self):
        from backend.pdf_scan_quality import refine_small_text
        engine = Mock()
        with Image.new("L", (150, 100)) as image:
            for alternate in ("合计三 A01.20", "合计二 A01.21", "合计二 B01.20", "合计二 A01,20",
                              "合计二A01.20", "总额二 A01.20"):
                word = office._Text("合计二 A01.20", (0, 0, 55, 14), confidence=.8)
                engine.recognize_txt.return_value = SimpleNamespace(txts=[alternate]*2, scores=[.99]*2)
                refine_small_text(engine, image, [word])
                self.assertEqual(word.value, "合计二 A01.20")

    def test_clear_large_non_chinese_and_invalid_boxes_skip_inference(self):
        from backend.pdf_scan_quality import refine_small_text
        engine = Mock()
        with Image.new("RGB", (200, 100)) as image:
            words = [office._Text(text, (0, 0, right, height), confidence=score)
                     for text, right, height, score in [("合计", 28, 16, .9), ("合计", 28, 15, .95),
                                                          ("金额", 28, 15, None), ("合计", 260, 12, .8),
                                                          ("002.1", 42, 12, .7), ("ID", 22, 12, .8)]]
            refine_small_text(engine, image, words)
            engine.recognize_txt.assert_not_called()

    def test_retry_is_bounded_and_optional_but_cancellation_propagates(self):
        from backend.pdf_scan_quality import refine_small_text
        engine = Mock()
        words = [office._Text("运器", (0, 0, 22, 12), confidence=.92) for _ in range(10)]
        with Image.new("RGB", (100, 100)) as image:
            engine.recognize_txt.side_effect = [SimpleNamespace(txts=["运费"], scores=[.99]),
                                                RuntimeError(), InterruptedError()]
            refine_small_text(engine, image, words)
            self.assertEqual(len(engine.recognize_txt.call_args.args[0]), 12)
            refine_small_text(engine, image, words)
            with self.assertRaises(InterruptedError):
                refine_small_text(engine, image, words)
            with patch("backend.pdf_scan_quality.checkpoint", side_effect=InterruptedError), \
                    self.assertRaises(InterruptedError):
                refine_small_text(engine, image, words)
            self.assertEqual(engine.recognize_txt.call_count, 3)
            self.assertTrue(all(w.value == "运器" for w in words))


def benchmark():
    """Run this file with --benchmark and set PYTHONPATH to the desired demo tree."""
    from collections import Counter
    from hashlib import sha256
    from importlib.metadata import version
    import json
    import os
    from pathlib import Path
    import re
    import socket
    from time import perf_counter
    from test_pdf_scan_quality import ANSWERS, CASES, fixture

    samples = [
        CASES[-2],
        ("purchase-9", 0, 245, 61, 9, 1, 0, .3, .8),
        ("expense-9", 1, 233, 174, 9, 0, 0, .3, -.9),
        ("payment-9", 3, 244, 135, 9, 1, 15, .3, 0),
        ("purchase-10", 0, 237, 135, 10, 1, 20, .4, -.6),
        ("expense-10", 1, 218, 145, 10, 1, 0, .3, 1.2),
        ("receipt-10", 2, 240, 202, 10, 1, 0, .3, 1),
        ("payment-10", 3, 251, 35, 10, 1, 0, .3, -1.2),
        ("receipt-11", 2, 232, 150, 11, 1, 18, .4, .6),
        ("expense-8", 1, 239, 27, 8, 0, 0, .2, 0),
        *CASES[:4], CASES[8], CASES[10],
    ]
    font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
    records = []

    def tokens(lines):
        return Counter(word for line in lines for word in re.findall(r"[A-Z]?\d+(?:[.-]\d+)*", line))

    with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")):
        engine = office._rapid_engine()
        if engine is None:
            raise RuntimeError("Install the three local RapidOCR models to run this benchmark.")
        recognize = engine.recognize_txt
        for sample in samples:
            batches = []

            def observe(crops):
                batches.append(len(crops))
                return recognize(crops)

            with closing(fixture(sample, font)) as image, patch.object(engine, "recognize_txt", observe):
                digest = sha256(image.tobytes()).hexdigest()
                start = perf_counter()
                words = office._ocr(image)
                elapsed = perf_counter() - start
                if sha256(image.tobytes()).hexdigest() != digest:
                    raise AssertionError("Source pixels changed")
            raw = [w if isinstance(w, str) else w.value for w in words]
            answers = ANSWERS[sample[1]]
            expected = ["".join(line.split()) for line in answers]
            actual = ["".join(line.split()) for line in raw]
            records.append(dict(case=sample, expected=answers, actual=raw, source_sha256=digest,
                                scores=[getattr(w, "confidence", None) for w in words],
                                boxes=[getattr(w, "box", None) for w in words],
                                recognition_batches=batches, seconds=round(elapsed, 4),
                                lines=(Counter(expected) & Counter(actual)).total(),
                                tokens=(tokens(expected) & tokens(actual)).total(),
                                extra_tokens=(tokens(actual) - tokens(expected)).total()))
    print(json.dumps(dict(versions={k: version(k) for k in ("Pillow", "numpy", "rapidocr", "onnxruntime")},
                          font_sha256=sha256(font.read_bytes()).hexdigest(), records=records), ensure_ascii=False))


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--benchmark"]:
        benchmark()
    else:
        unittest.main()
