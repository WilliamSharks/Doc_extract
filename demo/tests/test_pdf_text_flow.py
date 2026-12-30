"""Physical PDF fixtures for the model-only prose view. No inference or network."""

import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, offline_network
from tests.test_pdf_columns import columns
from tests.test_pdf_golden import FIRST, grid, pdf_bytes
from tests.test_pdf_margins import label
from backend import llm_controller
from backend.embedded import pdf_backend as pdf


def report(number, extra=""):
    return b"".join(
        label((extra if i == 4 else "") + f"Site {number}{i:02} received 1,200.00 units in sector  A today.",
              72 if i % 2 else 86, 280 - i * 16)
        for i in range(15)
    )


class PdfTextFlowTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.enterContext(patch.dict(os.environ, {"PDF_TRACE_ENABLED": "1"}))
        root = self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT))
        self.path = Path(root) / "report.pdf"

    def view(self, *pages):
        self.path.write_bytes(pdf_bytes(*pages))
        snapshot = pdf.PdfSnapshot()
        task = pdf.model_instruction("Extract sites", ["Site", "Quantity"])
        with patch.object(pdf, "analyze_text", return_value="[]") as call:
            pdf.pdf_analyze_document(self.path, "offline", task, snapshot=snapshot)
        call.assert_called_once()
        args, kwargs = call.call_args
        self.assertEqual(kwargs["user_requirement"].headers, ("Site", "Quantity"))
        original = "\n".join([f"【总页数：{len(pages)}】", *(p["text"] for p in snapshot.pages)])
        return original, args[0], kwargs.get("pack_prose", False), snapshot

    def test_compress_only_synthetic_margins_keep_physical_lines_and_trace(self):
        original, model, packed, snapshot = self.view(*(report(i) for i in range(5)))
        self.assertTrue(packed)
        self.assertLess(len(model), len(original))
        self.assertEqual(re.sub(r"^ +", "", original, flags=re.M),
                         re.sub(r"^ +", "", model, flags=re.M))
        self.assertEqual(model.count("1,200.00"), 75)
        self.assertEqual(model.count("【文本】"), 5)
        self.assertIn("\n Site", model)
        self.assertIn("\nSite", model)
        for (num, total, raw, _), item in zip(snapshot.grids, snapshot.pages, strict=True):
            self.assertEqual(num, item["page"])
            self.assertEqual(total, 5)
            self.assertIn(pdf._model_page_text(raw.strip()), item["text"])
            self.assertEqual(item["chars"], len(item["text"]))
        with patch.multiple(llm_controller, PARA_MAX_CHARS=4000, _PROSE_MAX_CHARS=1800, PARA_TARGET_CHARS=1400):
            chunks = llm_controller._prepare_chunks(model, pack_prose=True)
            self.assertLess(len(chunks), len(llm_controller._prepare_chunks(original)))
            self.assertEqual("".join(chunks), model)
            self.assertTrue(all(len(c) <= 1800 for c in chunks))

    def test_short_report_and_mixed_or_uncertain_layout_keep_original(self):
        for name, tail in (("short", None), ("table", grid(FIRST)), ("columns", columns()),
                           ("explicit indent", report(5, "  ")), ("key value", report(5, "Code=")),
                           ("sparse list", label("ID 123", 72, 225) + label("ID 875", 72, 205)),
                           ("unruled", label("Key", 70, 240) + label("Next", 195, 240))):
            with self.subTest(name=name):
                pages = [report(0)] if tail is None else [report(i) for i in range(3)] + [tail]
                original, model, packed, _ = self.view(*pages)
                self.assertFalse(packed)
                self.assertEqual(original, model)

    def test_coordinate_or_line_mismatch_falls_back_without_losing_text(self):
        with patch("backend.pdf_text_flow.lines_by_baseline", return_value=[]):
            original, model, packed, _ = self.view(*(report(i) for i in range(3)))
        self.assertFalse(packed)
        self.assertEqual(original, model)
