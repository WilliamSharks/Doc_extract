"""Offline HTTP regressions for the toolbox's marking and compression endpoints."""
from io import BytesIO
import json
from random import Random
import unittest
from urllib.parse import unquote

from PIL import Image
from pypdf import PdfReader
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from tests.isolated_runtime import api_client, load_test_app, offline_network
from tests.test_pdf_marks import blank_document, document, picture


def amounts(count):
    data = BytesIO()
    canvas = Canvas(data, pagesize=(400, 600))
    for _ in range(count):
        canvas.drawString(185, 300, "CNY 24680")
        canvas.showPage()
    canvas.save()
    return "金额.pdf", data.getvalue()


def shared_photo():
    data = BytesIO()
    canvas = Canvas(data, pagesize=(400, 600))
    pixels = Random(42).randbytes(320*240*3)
    with Image.frombytes("RGB", (320, 240), pixels) as image:
        photo = ImageReader(image)
        for _ in range(2):
            canvas.drawImage(photo, 40, 125)
            canvas.showPage()
        canvas.save()
    return "照片.pdf", data.getvalue()


class PdfP2Endpoints(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.client = self.enterContext(api_client(self.app, base_url="http://127.0.0.1:8000",
                                                   client=("127.0.0.1", 12345)))

    def post(self, action, *files, expected=200, **options):
        parts = [("files", f) for f in files]
        parts.append(("options", (None, json.dumps(options))))
        response = self.client.post("/pdf-tools/" + action, files=parts)
        self.assertEqual(response.status_code, expected, response.content[:180])
        self.assertIn("no-store", response.headers["cache-control"])
        if expected != 200:
            self.assertTrue(response.json()["detail"])
        elif action in ("mark-check", "preview", "compress-analysis"):
            self.assertIn("application/json", response.headers["content-type"])
            self.assertNotIn("content-disposition", response.headers)
        else:
            self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))
            self.assertTrue(response.content.startswith(b"%PDF-"))
        return response

    def test_check_and_analysis_require_authentication(self):
        with api_client(self.app, authenticated=False) as anonymous:
            for action in ("mark-check", "compress-analysis"):
                response = anonymous.post("/pdf-tools/" + action, files=[("files", document())])
                self.assertEqual(response.status_code, 401)

    def test_image_stamp_matches_original_page_in_preflight_preview_and_export(self):
        src, png = amounts(4), picture()
        stamps = [dict(text="KEEP", position="tl"),
                  dict(imageIndex=0, x=.5, y=.5, width=32, pages="4,2,3",
                       markEdits={"3": dict(x=.1, y=.1)})]
        check = self.post("mark-check", src, png, mark="stamp", stamps=stamps).json()
        self.assertEqual(check["riskPages"], [2, 4])
        self.assertEqual([(r["page"], r["kind"], r["mark"]) for r in check["markRisks"]],
                         [(2, "amount", 2), (4, "amount", 2)])
        self.assertNotIn("24680", str(check))
        preview = self.post("preview", src, png, mark="stamp", stamps=stamps, offset=3).json()
        self.assertEqual((preview["offset"], preview["total"]), (3, 4))
        self.assertEqual(preview["markRisks"], check["markRisks"][1:])
        x0, y0, x1, y1 = preview["markRisks"][0]["box"]
        self.assertTrue(0 <= x0 < .5 < x1 <= 1 and 0 <= y0 < y1 <= 1)
        self.assertIn("第 4 页", preview["notes"][0])
        exported = self.post("stamp", src, png, stamps=stamps)
        self.assertEqual(json.loads(unquote(exported.headers["X-PDF-Notes"])), check["notes"])
        rendered = self.post("preview", ("out.pdf", exported.content), offset=3, detail=True).json()
        self.assertEqual(preview["thumbnails"], rendered["thumbnails"])

    def test_all_pages_outlive_box_limit_and_next_job_has_no_stale_hits(self):
        src = amounts(51)
        result = self.post("mark-check", src, mark="watermark", text="COPY", angle=0).json()
        self.assertEqual(result["riskPages"], list(range(1, 52)))
        self.assertEqual(len(result["markRisks"]), 48)
        self.assertIn("第 51 页水印可能遮挡金额", result["notes"][-1])
        clear = self.post("mark-check", src, mark="watermark", text="COPY", position="tl").json()
        self.assertEqual(clear, {"markRisks": [], "riskPages": [], "notes": []})

    def test_preflight_rejects_unsupported_marks_ranges_and_excess_uploads(self):
        src, png = amounts(1), picture()
        self.post("mark-check", src, expected=400)
        self.post("mark-check", src, mark="numbers", expected=400)
        self.post("mark-check", src, src, mark="stamp", expected=400)
        self.post("mark-check", src, *([png]*9), mark="stamp", expected=400)
        self.post("mark-check", src, png, png, mark="watermark", expected=400)
        self.post("mark-check", png, mark="stamp", expected=415)
        self.post("mark-check", src, mark="stamp", stamps=[{}]*9, expected=400)
        self.post("mark-check", src, mark="stamp", stamps=[{"imageIndex": 0}], expected=422)
        self.post("mark-check", src, mark="watermark", pages="2", expected=422)

    def test_analysis_counts_shared_image_once_and_recommendation_can_be_applied(self):
        for src, count, recommendation in ((document(2), 0, "lossless"), (shared_photo(), 1, "balanced")):
            with self.subTest(recommendation=recommendation):
                report = self.post("compress-analysis", src).json()
                self.assertTrue(report["complete"])
                self.assertEqual(report["pages"], 2)
                self.assertEqual(report["total"], len(src[1]))
                self.assertEqual(sum(report[key] for key in ("images", "fonts", "content", "other")),
                                 report["total"])
                self.assertEqual(report["imageCount"], count)
                self.assertEqual(report["eligibleCount"], count)
                self.assertEqual(report["eligibleBytes"], report["images"])
                self.assertEqual(report["recommended"], recommendation)
                self.assertTrue(report["notes"])
                result = self.post("compress", src, level=report["recommended"])
                self.assertEqual(len(PdfReader(BytesIO(result.content)).pages), 2)
                self.assertLessEqual(len(result.content), len(src[1]))
        self.post("compress-analysis", document(), document(), expected=400)
        self.post("compress-analysis", picture(), expected=415)

    def test_three_denominators_in_export_and_full_resolution_proof(self):
        src = blank_document(7)
        options = dict(pages="5,1,3", numberLayout="spread", cover=True,
                       start=7, digits=2, text="{page}/{total}")
        for mode, total in (("document", 12), ("selected", 4), ("last", 10)):
            with self.subTest(mode=mode):
                exported = self.post("numbers", src, totalMode=mode, **options).content
                pages = PdfReader(BytesIO(exported)).pages
                self.assertEqual(len(pages), 7)
                self.assertEqual(pages[0].extract_text().strip(), "")
                self.assertEqual(pages[4].extract_text().split(), [f"07/{total}", f"08/{total}"])
                self.assertEqual(pages[2].extract_text().split(), [f"09/{total}", f"10/{total}"])
                preview = self.post("preview", src, mark="numbers", totalMode=mode, offset=2, **options).json()
                actual = self.post("preview", ("out.pdf", exported), detail=True, offset=2).json()
                self.assertEqual(preview["thumbnails"], actual["thumbnails"])
        self.post("numbers", src, totalMode="invalid", expected=422)
        self.post("preview", src, mark="numbers", totalMode=42, expected=422)


if __name__ == "__main__":
    unittest.main()
