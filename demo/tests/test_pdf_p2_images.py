"""Offline image binding checks with synthetic, asymmetrical raster fixtures."""
from base64 import b64decode
from io import BytesIO
import json
import unittest

from PIL import Image
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4, A5

from backend.pdf_marks import image_proof, process
from tests.isolated_runtime import api_client, load_test_app, offline_network


def sample(fmt="PNG", **opts):
    stream = BytesIO()
    with Image.new("RGB", (160, 80), "red") as pic:
        pic.paste("blue", (80, 0, 160, 80))
        pic.save(stream, format=fmt, **opts)
    return "双色." + fmt.lower(), stream.getvalue()


def pages(files):
    return PdfReader(BytesIO(files[0][1])).pages


class ImageBindingTests(unittest.TestCase):
    def test_orientation_and_per_page_rotations(self):
        for mode, sizes in (("auto", [A4, A4[::-1]]), ("portrait", [A4, A4]),
                            ("landscape", [A4[::-1], A4[::-1]])):
            with self.subTest(mode=mode):
                result = process("image-pdf", [sample(), sample()], {
                    "paper": "a4", "orientation": mode, "rotations": [90, 180],
                })
                for page, size in zip(pages(result), sizes, strict=True):
                    self.assertAlmostEqual(page.mediabox.width, size[0], places=3)
                    self.assertAlmostEqual(page.mediabox.height, size[1], places=3)

    def test_physical_margin_and_clockwise_content(self):
        result = process("image-pdf", [sample(), sample()], {
            "paper": "a5", "orientation": "portrait", "margin": 12.7, "rotations": [90, 270],
        })
        # 12.7 mm is 36 points. The rotated 1:2 image is limited by available height.
        rendered = process("pdf-image", result, {"format": "png", "dpi": 72})
        self.assertEqual(len(rendered), 2)
        for i, (_, blob) in enumerate(rendered):
            with Image.open(BytesIO(blob)) as img:
                self.assertAlmostEqual(img.width, A5[0], delta=1)
                self.assertAlmostEqual(img.height, A5[1], delta=1)
                white = (255, 255, 255)
                red, blue = (255, 0, 0), (0, 0, 255)
                cx = img.width // 2
                self.assertEqual(img.getpixel((cx, 32))[:3], white)
                self.assertEqual(img.getpixel((cx, 40))[:3], blue if i else red)
                self.assertEqual(img.getpixel((cx, img.height - 40))[:3], red if i else blue)
                self.assertEqual(img.getpixel((cx, img.height - 32))[:3], white)
                self.assertEqual(img.getpixel((65, img.height // 2))[:3], white)

    def test_exif_dpi_tiff_and_transparency_preview(self):
        exif = Image.Exif()
        exif[274] = 6
        file = sample("JPEG", exif=exif, dpi=(144, 144))
        proof = image_proof(file[1])
        self.assertEqual((proof["width"], proof["height"], proof["dpi"]), (80, 160, 144))
        with Image.open(BytesIO(b64decode(proof["thumb"]))) as thumb:
            self.assertEqual(thumb.size, (80, 160))
            self.assertGreater(thumb.getpixel((40, 16))[0], 245)
        [page] = pages(process("image-pdf", [file], {"paper": "original", "rotations": [90]}))
        self.assertEqual((page.mediabox.width, page.mediabox.height), (80, 40))
        [forced] = pages(process("image-pdf", [file], {"paper": "original", "orientation": "landscape"}))
        self.assertEqual((forced.mediabox.width, forced.mediabox.height), (80, 40))
        file = sample("TIFF")
        self.assertEqual(image_proof(file[1])["width"], 160)
        stream = BytesIO()
        with Image.new("RGBA", (1200, 600), (0, 0, 0, 0)) as alpha:
            alpha.save(stream, format="PNG")
        with Image.open(BytesIO(b64decode(image_proof(stream.getvalue())["thumb"]))) as thumb:
            self.assertEqual(thumb.size, (640, 320))
            self.assertEqual(thumb.getpixel((12, 12)), (255, 255, 255))

    def test_original_size_margin_and_parameter_validation(self):
        for opts in ({"rotations": []}, {"rotations": [True]}, {"rotations": [89]},
                     {"rotations": [0, 90]}, {"orientation": "invalid"}, {"margin": -1},
                     {"margin": 101}, {"paper": "original", "margin": 15}):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                process("image-pdf", [sample()], opts)
        with self.assertRaisesRegex(ValueError, "图片"):
            image_proof(b"not an image")

    def test_non_tiff_animations_rejected_in_preview_and_export(self):
        with Image.new("RGB", (160, 80), "white") as other:
            for fmt in ["GIF", "PNG"]:
                file = sample(fmt, save_all=True, append_images=[other])
                with self.subTest(fmt=fmt):
                    with self.assertRaisesRegex(ValueError, "多帧"):
                        image_proof(file[1])
                    with self.assertRaisesRegex(ValueError, "多帧"):
                        process("image-pdf", [file], {})

    def test_offline_preview_and_submission_use_same_source(self):
        self.enterContext(offline_network())
        client = self.enterContext(api_client(load_test_app().app, base_url="http://127.0.0.1:8000",
                                             client=("127.0.0.1", 12345)))
        src = sample("TIFF")
        response = client.post("/pdf-tools/image-proof", files={"files": src})
        self.assertEqual(response.status_code, 200, response.content[:100])
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual(response.json(), image_proof(src[1]))
        params = {"paper": "a4", "orientation": "portrait", "margin": 12.7, "rotations": [90]}
        response = client.post("/pdf-tools/image-pdf", files={"files": src}, data={"options": json.dumps(params)})
        self.assertEqual(response.status_code, 200, response.content[:100])
        [page] = PdfReader(BytesIO(response.content)).pages
        self.assertAlmostEqual(page.mediabox.width, A4[0], places=3)
        self.assertEqual(client.post("/pdf-tools/image-proof", files={"files": ("wrong.png", b"x")}).status_code, 422)
        self.assertEqual(client.post("/pdf-tools/image-proof", files=[("files", src), ("files", src)]).status_code, 400)
