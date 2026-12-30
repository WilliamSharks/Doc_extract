"""Offline regressions for composited extraction, QR protection and page marks."""
from io import BytesIO
import unittest
from unittest.mock import patch

from PIL import Image
from reportlab.lib.utils import ImageReader
from backend.pdf_marks import process, _AMOUNT
from backend.pdf_tool_inspect import pictures
from backend.pdf_compression import checked_photo
from tests.test_pdf_mark_risks import document, run_job


class FieldMediaTests(unittest.TestCase):
    def test_extract_only_the_composited_region_and_skip_the_other_copy(self):
        def draw(c, _):
            c.drawImage(ImageReader(Image.new("RGB", (200, 100), "red")), 100, 200, 200, 100)
            c.setFillColorRGB(1, 1, 1)
            c.rect(100, 200, 100, 100, fill=1, stroke=0)
        files = document(2, draw)
        opts = dict(visibleImages=True, skipImages="2.1")
        proof = pictures(files[0][1], opts)["items"]
        result = process("images", files, opts)
        self.assertEqual(len(proof), 2)
        self.assertEqual(len(result), 1)
        with Image.open(BytesIO(result[0][1])) as src:
            self.assertEqual(src.size, (proof[0]["width"], proof[0]["height"]))
            self.assertEqual(src.getpixel((40, 50))[:3], (255, 255, 255))
            self.assertEqual(src.getpixel((300, 50))[:3], (255, 0, 0))

    def test_scans_are_explicit_and_no_amount_is_returned_in_notes(self):
        from backend.pdf_office import _Text
        def draw(c, _):
            c.drawImage(ImageReader(Image.new("RGB", (320, 90), "white")), 40, 255, 320, 90)
        files = document(1, draw)
        self.assertTrue(_AMOUNT.fullmatch("壹拾贰万叁仟肆佰伍拾陆元捌角整"))
        for action in ("stamp", "watermark"):
            with patch("backend.pdf_office._ocr", return_value=[_Text("¥ 2345.67", (350, 690, 650, 810))]) as ocr:
                job, _ = run_job(action, files, dict(position="mc"))
                ocr.assert_not_called()
                self.assertIn("未检查", str(job.notes))
                job, _ = run_job(action, files, dict(position="mc", checkScans=True))
                self.assertEqual(job.mark_risk_pages, [1])
                self.assertEqual(job.mark_risks[0]["kind"], "amount")
                self.assertNotIn("2345", str(job.notes)+str(job.mark_risks))
                ocr.side_effect = RuntimeError()
                job, _ = run_job(action, files, dict(position="mc", checkScans=True))
                self.assertIn("未能完成", str(job.notes))

    def test_number_avoids_footer_in_preview_and_export(self):
        files = document(1, lambda c, i: c.drawRightString(382, 20, "APPROVED / 01"))
        moved, result = run_job("numbers", files, dict(position="br"))
        proof, _ = run_job("numbers", files, dict(position="br"), proof=0)
        manual, fixed = run_job("numbers", files, dict(position="br", avoidOverlap=False))
        self.assertIn("向内移动", str(moved.notes))
        self.assertEqual(moved.notes, proof.notes)
        self.assertIn("重叠", str(manual.notes))
        self.assertNotEqual(result.pages[0].get_contents().get_data(), fixed.pages[0].get_contents().get_data())

    def test_missing_qr_reader_preserves_photo_when_protection_is_requested(self):
        with Image.new("RGB", (512, 512), "white") as src, \
                patch("backend.pdf_compression.import_module", side_effect=ImportError):
            notes = set()
            self.assertIsNone(checked_photo(src, "strong", 999999, True, notes))
            self.assertIn("未完成", str(notes))
            image, _ = checked_photo(src, "strong", 999999, False, notes)
            image.close()

    def test_qr_recheck_falls_back_or_keeps_original_without_recording_payload(self):
        try:
            import cv2
        except ImportError:
            self.skipTest("Local QR reader not installed")
        with Image.new("L", (2300, 500), "white") as src, \
                patch("backend.pdf_compression._code_regions", return_value=[((0,0,1,1), "PRIVATE")]), \
                patch("backend.pdf_compression._read_code", side_effect=["", "PRIVATE", "", ""]):
            notes = set()
            image, quality = checked_photo(src, "strong", 999999, True, notes)
            self.assertEqual((image.width, quality), (2200, 82))
            image.close()
            self.assertIsNone(checked_photo(src, "strong", 999999, True, notes))
            self.assertIn("均衡", str(notes))
            self.assertIn("保留原图", str(notes))
            self.assertNotIn("PRIVATE", str(notes))

