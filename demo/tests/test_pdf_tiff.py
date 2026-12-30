"""Offline frame selection and physical page sizes for scanned TIFF batches."""
from base64 import b64decode
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from PIL import Image, TiffImagePlugin
from pypdf import PdfReader

from backend import pdf_marks as marks
from tests.isolated_runtime import api_client, load_test_app, offline_network


def coloured():
    stream = BytesIO()
    with TiffImagePlugin.AppendingTiffWriter(stream) as writer:
        for color, dpi, angle in (("red", (144, 72), 1), ("blue", (72, 144), 6),
                                  ("lime", (144, 216), 8), ("white", None, 1)):
            with Image.new("RGB", (200, 90), color) as image:
                image.save(writer, "TIFF", tiffinfo={274: angle}, **({"dpi": dpi} if dpi else {}))
                writer.newFrame()
    return "扫描件.tiff", stream.getvalue()


def fax(n=15):
    buf = BytesIO()
    with Image.new("1", (65, 95), "white") as image:
        image.paste("black", (0, 0, 32, 95))
        image.save(buf, "TIFF", save_all=True, append_images=[image]*(n-1), compression="group4", dpi=(200, 200))
    return "回单.tif", buf.getvalue()


def pdf_sizes(raw):
    return [(float(p.mediabox.width), float(p.mediabox.height)) for p in PdfReader(BytesIO(raw)).pages]


class TiffBindingTests(unittest.TestCase):
    def test_dpi_orientation_and_colours_match_preview_and_pdf(self):
        file = coloured()
        proof = marks.image_proof(file[1])
        self.assertEqual(proof["frameCount"], 4)
        self.assertEqual(proof["frameSizes"], [(200, 90), (90, 200), (90, 200), (200, 90)])
        self.assertEqual(proof["frameDpi"], [(144, 72), (144, 72), (216, 144), (72, 72)])
        result = marks.process("image-pdf", [file], {"paper": "original"})
        self.assertEqual(pdf_sizes(result[0][1]), [(100, 90), (45, 200), (30, 100), (200, 90)])
        pages = marks.process("pdf-image", result, {"dpi": 72})
        for i, colour in enumerate([(255, 0, 0), (0, 0, 255), (0, 255, 0), (255, 255, 255)]):
            row = proof["frames"][i]
            self.assertEqual(row["frame"], i+1)
            with Image.open(BytesIO(b64decode(row["thumb"]))) as thumb, Image.open(BytesIO(pages[i][1])) as page:
                self.assertEqual(thumb.size, proof["frameSizes"][i])
                self.assertEqual(page.getpixel((2, 2))[:3], colour)
                self.assertLess(max(abs(a-b) for a,b in zip(thumb.getpixel((2,2)), colour)), 4)

    def test_mixed_files_keep_order_and_apply_rotation_to_each_selected_frame(self):
        stream = BytesIO()
        with Image.new("RGB", (100, 25), "black") as image:
            image.save(stream, "PNG")
        source = [("首页.png", stream.getvalue()), coloured(), fax(3)]
        opts = dict(paper="original", frameRanges=["", "3,1、3", "2-3"], rotations=[0, 90, 270])
        result = marks.process("image-pdf", source, opts)
        self.assertEqual(pdf_sizes(result[0][1]), [(100,25), (90,100), (100,30), (34.2,23.4), (34.2,23.4)])
        pages = marks.process("pdf-image", result, {"dpi": 72})
        for i,color in enumerate([(0,0,0), (255,0,0), (0,255,0)]):
            with Image.open(BytesIO(pages[i][1])) as page:
                self.assertEqual(page.getpixel((10,10))[:3], color)
        with Image.open(BytesIO(pages[-1][1])) as scan:
            self.assertGreater(scan.getpixel((10,5))[0], 220)
            self.assertLess(scan.getpixel((10,19))[0], 25)

    def test_preview_window_never_decodes_unrequested_frames(self):
        file = fax()
        with patch.object(marks, "_read_frame", wraps=marks._read_frame) as decoder:
            proof = marks.image_proof(file[1])
            self.assertEqual(proof["frameCount"], 15)
            self.assertEqual([v["frame"] for v in proof["frames"]], list(range(1,13)))
            self.assertEqual(decoder.call_count, 12)
            decoder.reset_mock()
            tail = marks.image_proof(file[1], offset=12)
            self.assertEqual([v["frame"] for v in tail["frames"]], [13,14,15])
            self.assertEqual(decoder.call_count, 3)
            decoder.reset_mock()
            result = marks.process("image-pdf", [file], {"frameRanges":["13,15"]})
            self.assertEqual(len(pdf_sizes(result[0][1])), 2)
            self.assertEqual([call.args[1] for call in decoder.call_args_list],[12,14])

    def test_pixel_budget_allows_selection_and_stops_before_partial_output(self):
        file = fax(3)
        with patch.object(marks, "_MAX_TOTAL_PIXELS", 65*95*2):
            self.assertEqual(len(marks.image_proof(file[1])["frames"]), 2)
            with patch.object(marks, "_read_frame") as decoder, self.assertRaisesRegex(ValueError, "分批"):
                marks.process("image-pdf", [file], {})
            decoder.assert_not_called()
            result = marks.process("image-pdf", [file], {"frameRanges":["1,3"]})
            self.assertEqual(len(pdf_sizes(result[0][1])), 2)
        stream = BytesIO()
        with Image.new("RGB", (20001, 1)) as too_wide, Image.new("RGB", (80, 50)) as valid:
            too_wide.save(stream, "TIFF", save_all=True, append_images=[valid])
        mixed = ("宽.tif", stream.getvalue())
        proof = marks.image_proof(mixed[1])
        self.assertIn("error", proof["frames"][0])
        self.assertTrue(proof["frames"][1]["thumb"])
        with self.assertRaisesRegex(ValueError, "第 1 帧"):
            marks.process("image-pdf", [mixed], {})
        result = marks.process("image-pdf", [mixed], {"frameRanges":["2"]})
        self.assertEqual(len(pdf_sizes(result[0][1])), 1)

    def test_page_and_frame_count_limits_do_not_depend_on_compressed_bytes(self):
        file = fax(501)
        with patch.object(marks, "_read_frame") as decoder, self.assertRaisesRegex(ValueError, "1000 页"):
            marks.process("image-pdf", [file, file], {})
        decoder.assert_not_called()
        large = fax(1001)
        with self.assertRaisesRegex(ValueError, "1000 帧"):
            marks.image_proof(large[1])

    def test_bad_selection_cancellation_and_overlay_rejection(self):
        file = fax(3)
        for bad in ([], [True], ["1","2"], ["-1"], ["0"], ["1,4"], ["3-2"], ["1,"]):
            with self.subTest(range=bad), self.assertRaisesRegex(ValueError, "帧"):
                marks.process("image-pdf", [file], {"frameRanges":bad})
        for offset in (True, -1, 3):
            with self.assertRaisesRegex(ValueError, "帧"):
                marks.image_proof(file[1], offset=offset)
        with patch.object(marks, "checkpoint", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            marks.image_proof(file[1])
        with patch.object(marks, "_read_frame", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            marks.process("image-pdf", [file], {})
        single = marks.process("image-pdf", [file], {"frameRanges":["1"]})
        with self.assertRaisesRegex(ValueError, "多帧"):
            marks.process("stamp", [*single, file], {"kind":"image"})

    def test_real_offline_routes_and_validation(self):
        self.enterContext(offline_network())
        client = self.enterContext(api_client(load_test_app().app, base_url="http://127.0.0.1:8000",
                                             client=("127.0.0.1", 12345)))
        src = coloured()
        def call(key, **opts):
            return client.post("/pdf-tools/"+key, files={"files":src}, data={"options":json.dumps(opts)})
        proof = call("image-proof", offset=2)
        self.assertEqual(proof.status_code, 200)
        self.assertEqual([p["frame"] for p in proof.json()["frames"]],[3,4])
        doc = call("image-pdf", frameRanges=["4,2"], paper="original")
        self.assertEqual(doc.status_code, 200)
        self.assertEqual(pdf_sizes(doc.content),[(45,200),(200,90)])
        self.assertEqual(call("image-pdf", frameRanges=["5"]).status_code, 422)
        for malformed in (True, ["\x00"], [[1]], ["1"*8193], ["1"]*101):
            self.assertEqual(call("image-pdf", frameRanges=malformed).status_code, 400)

