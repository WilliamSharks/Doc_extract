"""Cross-tool checks for the pixels that may legitimately leave a cropped page."""
from base64 import b64decode
from io import BytesIO
import json
import unittest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.utils import ImageReader
from reportlab.lib.colors import black, white
from fastapi import HTTPException
from backend.pdf_marks import process, image_proof
from backend.pdf_tool_inspect import pictures
from backend.pdf_tools import _Job, _options, _preview
from backend.pdf_tool_common import current_job
from tests.test_pdf_marks import document


class VisibleOutputTests(unittest.TestCase):
    def test_partial_and_complete_crop(self):
        buf = BytesIO()
        canvas = Canvas(buf, pagesize=(400, 200))
        with Image.new("RGB", (200, 100), "red") as image:
            image.paste("blue", (100, 0, 200, 100))
            canvas.drawImage(ImageReader(image), 0, 0, 200, 100)
            canvas.drawImage(ImageReader(image), 200, 100, 200, 100)
        canvas.showPage()
        canvas.save()
        writer = PdfWriter(clone_from=PdfReader(buf))
        writer.pages[0].cropbox = RectangleObject((0, 0, 100, 200))
        writer.pages[0].rotate(90)
        cropped = BytesIO()
        writer.write(cropped)
        data = cropped.getvalue()
        self.assertEqual([i["width"] for i in pictures(data, {})["items"]], [100])
        files = [("test.pdf", data)]
        [(_, png)] = process("images", files, {})
        with Image.open(BytesIO(png)) as img:
            self.assertEqual(img.size, (100, 100))
            self.assertEqual(img.getpixel((99, 20))[:3], (255, 0, 0))
        self.assertEqual(len(process("images", files, {"allImages":True})), 2)
        self.assertEqual(len(pictures(data, {"allImages":True})["items"]), 2)

    def test_different_resolution_axes_and_rotation(self):
        buf = BytesIO()
        with Image.new("RGB", (900, 600), "blue") as img:
            img.save(buf, "TIFF", dpi=(300,150))
        file = ("scan.tif", buf.getvalue())
        self.assertEqual(image_proof(file[1])["dpiY"], 150)
        for angle, expected in [(0,(216,288)),(90,(288,216))]:
            [(_, data)] = process("image-pdf", [file], {"paper":"original","rotations":[angle]})
            page = PdfReader(BytesIO(data)).pages[0]
            self.assertEqual((page.mediabox.width, page.mediabox.height), expected)

    def test_preview_and_jpeg_draw_form_and_warn_overlapping_stamp(self):
        buf = BytesIO()
        c = Canvas(buf, pagesize=(300,200))
        c.acroForm.textfield(name="amount", x=75, y=75, width=150, height=50, value="18642.70",
                             fontName="Helvetica", fontSize=25, fillColor=white, textColor=black, borderWidth=0)
        c.showPage()
        c.save()
        data = buf.getvalue()
        src = [("form.pdf",data)]
        for content in [b64decode(_preview(data, {"detail":True})["thumbnails"][0]),
                        process("pdf-image",src,{"format":"jpeg"})[0][1]]:
            with Image.open(BytesIO(content)) as img:
                self.assertGreater(sum(img.convert("L").histogram()[:130]), 500)
        job = _Job()
        token = current_job.set(job)
        try:
            process("stamp",src,{"position":"mc","text":"X"})
            self.assertTrue(any("遮挡表单" in s for s in job.notes))
        finally:
            current_job.reset(token)

    def test_stamp_ranges_override_and_inherit(self):
        opts={"pages":"2","stamps":[{"text":"EARLY","pages":"1"},{"text":"LATE","pages":"3"},{"text":"OTHER"}]}
        [(_,data)] = process("stamp",[document(3)],_options(json.dumps(opts)))
        for i, page in enumerate(PdfReader(BytesIO(data)).pages):
            self.assertEqual([label in page.extract_text() for label in ("EARLY","OTHER","LATE")],
                             [j==i for j in range(3)])

    def test_region_bounds(self):
        for region in ({"1":[0,1,1,0]},{"1":[0,0,1,2]},{"0":[0,0,1,1]},{"2":True}):
            with self.assertRaises(HTTPException):
                _options(json.dumps({"ocrRegions":region}))
        opts={"ocrRegions":{"2":[0,.25,1,.75]}}
        self.assertEqual(_options(json.dumps(opts)),opts)

