"""Real in-memory PDFs and images, including raster checks of the visible result."""

from io import BytesIO
import unittest
from unittest.mock import patch

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

from backend import pdf_marks
from backend.pdf_marks import process


def document(count=1, size=(400, 600)):
    data = BytesIO()
    canvas = Canvas(data, pagesize=size)
    for i in range(count):
        canvas.drawString(30, 40, f"Source {i + 1}")
        canvas.showPage()
    canvas.save()
    return "合同.pdf", data.getvalue()


def picture(size=(80, 40), color=(220, 60, 0, 128)):
    data = BytesIO()
    with Image.new("RGBA", size, color) as image:
        image.save(data, "PNG")
    return "图层.png", data.getvalue()


def read(files):
    return PdfReader(BytesIO(files[0][1]))


def blank_document(count):
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(400, 600)
    data = BytesIO()
    writer.write(data)
    return "空白页.pdf", data.getvalue()


def ink_boxes(files):
    boxes = []
    for _, data in process("pdf-image", files, {"dpi": 72}):
        with Image.open(BytesIO(data)) as image:
            boxes.append(ImageOps.invert(image).getbbox())
    return boxes


class PdfMarksTests(unittest.TestCase):
    def test_multi_stamp_independent_files_and_page_overrides(self):
        sources = [blank_document(3), picture(color=(255, 0, 0, 255)), picture(color=(0, 0, 255, 255))]
        params = {"pages": "1,3", "stamps": [
            {"text": "CHECK", "shape": "rect", "position": "tc"},
            {"imageIndex": 0, "width": 12.7, "opacity": 1, "x": .2, "y": .25,
             "markEdits": {"3": {"width": 25.4, "x": .4, "y": .75}}},
            {"imageIndex": 1, "width": 12.7, "opacity": 1, "x": .8, "y": .25},
        ]}
        output = process("stamp", sources, params)
        self.assertEqual([p.extract_text().strip() for p in read(output).pages], ["CHECK", "", "CHECK"])
        pages = process("pdf-image", output, {"dpi": 72})
        with Image.open(BytesIO(pages[0][1])) as first, Image.open(BytesIO(pages[2][1])) as last:
            self.assertEqual(first.getpixel((80, 150)), (255, 0, 0))
            self.assertEqual(last.getpixel((80, 150)), (255, 255, 255))
            self.assertEqual(last.getpixel((190, 450)), (255, 0, 0))
            for image in (first, last):
                self.assertEqual(image.getpixel((320, 150)), (0, 0, 255))
        proof = process("stamp", sources, params, proof_page=2)
        self.assertEqual(process("pdf-image", proof, {"dpi": 72})[0][1], pages[-1][1])

    def test_multi_stamp_requires_consistent_image_list(self):
        for stamps in (None, [], [{}] * 9, ["a"], [{"imageIndex": 1}], [{"imageIndex": False}],
                       [{"imageIndex": 0}, {"imageIndex": 0}], [{"text": "missing image mapping"}]):
            with self.subTest(stamps=stamps), self.assertRaises(ValueError):
                process("stamp", [document(), picture()], {"stamps": stamps})
        with self.assertRaises(ValueError):
            process("stamp", [document()], {"stamps": [{"imageIndex": 0}]})
        with self.assertRaises(ValueError):
            process("stamp", [document(), picture(), document()], {"stamps": [{"imageIndex": 0}]})
        result = process("stamp", [document()], {"stamps": [{"text": str(i)} for i in range(8)]})
        self.assertEqual(read(result).pages[0].extract_text().split()[-8:], list("01234567"))

    def test_watermark_even_anchors_use_source_page_and_keep_explicit_moves(self):
        opts = dict(text="Test", size=12, angle=0, pages="2,3,4", x=.25, y=.2, evenPosition="br",
                    markEdits={"2":{"size":18}, "4":{"x":.4, "y":.5}})
        skipped, even, odd, custom = ink_boxes(process("watermark", [blank_document(4)], opts))
        self.assertIsNone(skipped)
        self.assertGreater(even[0], 300)
        self.assertGreater(even[1], 500)
        self.assertAlmostEqual((odd[0] + odd[2]) / 2, 100, delta=2)
        self.assertAlmostEqual((custom[0] + custom[2]) / 2, 160, delta=2)
        self.assertAlmostEqual((custom[1] + custom[3]) / 2, 300, delta=3)

    def test_watermark_spacing_is_measured_between_tiles(self):
        def count(gx, gy):
            opts = {"tile": True, "angle": 0, "width": 25.4, "tileGapX": gx, "tileGapY": gy}
            result = process("watermark", [blank_document(1), picture()], opts)
            return len(process("images", result, {}))
        # 72 x 36 pt marks, plus 72 pt horizontal and/or vertical gaps.
        self.assertEqual(count(25.4, 25.4), 3 * 6)
        self.assertEqual(count(0, 25.4), 5 * 6)
        self.assertEqual(count(25.4, 0), 3 * 16)
        for params in (dict(tileGapX=-1),dict(tileGapY=501),dict(evenPosition="left")):
            with self.subTest(params=params), self.assertRaises(ValueError):
                process("watermark", [document()], params)

    def test_number_contact_sheet_proof_is_identical_for_custom_selection(self):
        source = [blank_document(5)]
        for layout in ("duplex", "spread"):
            opts = {"numberLayout": layout, "cover": True, "pages": "4,2,5", "position": "br", "start": 12}
            pages = process("pdf-image", process("numbers", source, opts), {"dpi": 72})
            for i in (3, 1, 4, 0):
                proof = process("numbers", source, opts, proof_page=i)
                self.assertEqual(process("pdf-image", proof, {"dpi": 72})[0][1], pages[i][1])

    def test_numbers_select_pages_and_keep_original_text(self):
        result = process("numbers", [document(4)], {
            "pages": "2,4", "start": 8, "text": "第{page}页 / 共{total}页", "color": "#444444"})
        text = [" ".join(page.extract_text().split()) for page in read(result).pages]
        self.assertEqual(text, ["Source 1", "Source 2 第8页 / 共4页", "Source 3", "Source 4 第9页 / 共4页"])

    def test_spread_numbers_both_halves_in_order_with_padded_start_and_cover(self):
        result = process("numbers", [blank_document(3)], {
            "numberLayout": "spread", "cover": True, "start": 7, "digits": 3, "text": "{page}/{total}",
            "position": "tr", "margin": 12.7, "size": 20})
        self.assertEqual([page.extract_text().split() for page in read(result).pages],
                         [[], ["007/4", "008/4"], ["009/4", "010/4"]])
        cover, *spreads = ink_boxes(result)
        self.assertIsNone(cover)
        for left, top, right, bottom in spreads:
            # At 72 dpi the 12.7 mm outer margin spans 36 pixels on each side.
            self.assertAlmostEqual(left, 36, delta=3)
            self.assertAlmostEqual(400 - right, 36, delta=3)
            self.assertTrue(36 <= top < bottom <= 60)

    def test_duplex_position_follows_physical_page_after_cover_even_with_skips(self):
        result = process("numbers", [blank_document(5)], {
            "numberLayout": "duplex", "cover": True, "pages": "2,3,5",
            "text": "{page}/{total}", "position": "br", "size": 20})
        self.assertEqual([page.extract_text().strip() for page in read(result).pages],
                         ["", "1/4", "2/4", "", "3/4"])
        cover, first, second, skipped, fourth = ink_boxes(result)
        self.assertIsNone(cover)
        self.assertIsNone(skipped)
        self.assertGreater(first[0], 300)
        for verso in (second, fourth):
            self.assertLess(verso[2], 100)
            self.assertAlmostEqual(400 - first[2], verso[0], delta=3)
        self.assertTrue(all(box[1] > 540 for box in (first, second, fourth)))

    def test_custom_number_position_and_size_in_display_coordinates(self):
        source = blank_document(1)
        heights = []
        for size in (12, 36):
            result = process("numbers", [source], {
                "text": "{page}", "start": 8, "position": "tr", "x": .25, "y": .75, "size": size})
            left, top, right, bottom = ink_boxes(result)[0]
            self.assertAlmostEqual((left + right) / 2, 100, delta=2)
            self.assertAlmostEqual((top + bottom) / 2, 450, delta=2)
            heights.append(bottom - top)
        self.assertGreater(heights[1], 2 * heights[0])

    def test_selectable_fonts_keep_searchable_page_numbers(self):
        for font in ("sans", "serif", "kai"):
            with self.subTest(font=font):
                output = process("numbers", [blank_document(1)], {"text": "{page}", "digits": 2, "font": font})
                self.assertEqual(read(output).pages[0].extract_text().strip(), "01")
                self.assertIsNotNone(ink_boxes(output)[0])

    def test_chinese_mark_defaults_and_repeated_watermark(self):
        for action, options, word in (
            ("stamp", {}, "已审核"),
            ("stamp", {"shape": "rect", "text": "内部审批"}, "内部审批"),
            ("watermark", {"tile": True, "size": 18}, "内部资料"),
        ):
            with self.subTest(action=action, options=options):
                output = process(action, [document(2)], dict(options, pages="1"))
                pages = read(output).pages
                hits = pages[0].extract_text().count(word)
                self.assertGreaterEqual(hits, 2 if options.get("tile") else 1)
                self.assertEqual(pages[1].extract_text().strip(), "Source 2")

    def test_cropped_rotated_pages_preserve_geometry_and_visual_position(self):
        writer = PdfWriter()
        for rotation in (0, 90, 180, 270):
            page = writer.add_blank_page(500, 700)
            page.cropbox.lower_left = (55, 55)
            page.cropbox.upper_right = (455, 655)
            page.rotate(rotation)
        source = BytesIO()
        writer.write(source)
        output = process("stamp", [("页面.pdf", source.getvalue())], {
            "text": "OK", "shape": "rect", "position": "tl", "angle": 20,
            "color": "#cc0000", "opacity": 0.5})
        pages = read(output).pages
        self.assertEqual([p.rotation for p in pages], [0, 90, 180, 270])
        self.assertTrue(all(tuple(p.cropbox) == (55, 55, 455, 655) for p in pages))
        for _, data in process("pdf-image", output, {"dpi": 72}):
            with Image.open(BytesIO(data)) as image:
                x, y, right, bottom = ImageOps.invert(image).getbbox()
                self.assertTrue(0 < x < right < 150 and 0 < y < bottom < 150)
                self.assertAlmostEqual(image.getextrema()[1][0], 128, delta=3)

    def test_image_stamp_and_watermark_respect_width_and_alpha(self):
        for action in ("stamp", "watermark"):
            result = process(action, [document(), picture()], {
                "angle": 0, "position": "mc", "width": 25.4, "opacity": 0.5})
            rendered = process("pdf-image", result, {"dpi": 72})
            with Image.open(BytesIO(rendered[0][1])) as image:
                self.assertAlmostEqual(image.getpixel((200, 300))[2], 191, delta=3)
                self.assertEqual(image.getpixel((160, 300)), (255, 255, 255))
                self.assertLess(image.getpixel((166, 300))[2], 200)
        tiled = process("watermark", [document(), picture()], {"tile": True, "angle": 0})
        self.assertGreater(len(process("images", tiled, {})), 1)

    def test_custom_stamp_and_watermark_sizes_positions_match_proof(self):
        for action in ("stamp", "watermark"):
            for image in (False, True):
                with self.subTest(action=action, image=image):
                    files = [blank_document(3)]
                    if image:
                        files.append(picture())
                    opts = dict(pages="1,3", x=.25, y=.25, size=14, text="IN", width=12.7, angle=0,
                                opacity=1, markEdits={"3": {"x": .75, "y": .75, "size": 28, "width": 25.4}})
                    result = process(action, files, opts)
                    base, skipped, custom = ink_boxes(result)
                    self.assertIsNone(skipped)
                    self.assertAlmostEqual((base[0] + base[2]) / 2, 100, delta=2)
                    self.assertAlmostEqual((base[1] + base[3]) / 2, 150, delta=3)
                    self.assertAlmostEqual((custom[0] + custom[2]) / 2, 300, delta=2)
                    self.assertAlmostEqual((custom[1] + custom[3]) / 2, 450, delta=3)
                    self.assertAlmostEqual(custom[2] - custom[0], 2 * (base[2] - base[0]), delta=3)
                    proof = process(action, files, opts, proof_page=2)
                    self.assertEqual(ink_boxes(proof), [custom])
                    self.assertEqual(ink_boxes(process(action, files, opts, proof_page=1)), [None])

    def test_mark_edits_validate_keys_and_bounds(self):
        for edits in (None, [], {"2": {}}, {"0": {}}, {"1": []}, {"1": {"text": "other"}},
                      {"1": {"x": .2}}, {"1": {"size": 301}}, {"1": {"width": 0}},
                      {"1": {"x": True, "y": .5}}, {"1": {"x": .5, "y": -1}}):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                process("stamp", [document()], {"markEdits": edits})

    def test_page_raster_formats_and_order(self):
        for fmt, expected in [("png", "PNG"), ("jpeg", "JPEG")]:
            images = process("pdf-image", [document(3, (120, 80))], {"pages": "3,1", "format": fmt, "dpi": 144})
            self.assertEqual(len(images), 2)
            self.assertIn("第3页", images[0][0])
            self.assertIn("第1页", images[1][0])
            with Image.open(BytesIO(images[0][1])) as image:
                self.assertEqual(image.size, (240, 160))
                self.assertEqual(image.format, expected)
                self.assertAlmostEqual(image.info["dpi"][0], 144, delta=1)

    def test_high_resolution_exports_chunk_14_a4_pages_with_bounded_job(self):
        outputs = process("pdf-image", [document(14, A4)], {"format": "jpeg", "dpi": 300})
        self.assertEqual(len(outputs), 14)
        for i in (0, 12, 13):
            name, data = outputs[i]
            self.assertIn(f"第{i + 1}页", name)
            with Image.open(BytesIO(data)) as image:
                self.assertEqual(image.size, (2481, 3508))
                self.assertEqual(image.info["dpi"], (300, 300))
        with patch.object(pdf_marks, "_MAX_RENDER_PIXELS", 2 * 400 * 600):
            with self.assertRaisesRegex(ValueError, "总像素"):
                process("pdf-image", [document(2), document()], {"dpi": 72})
            with patch.object(pdf_marks.pdfium.PdfPage, "render") as render:
                with self.assertRaisesRegex(ValueError, "总像素"):
                    process("pdf-image", [document(3)], {"dpi": 72})
                render.assert_not_called()

    def test_respects_nonstandard_page_units(self):
        writer = PdfWriter()
        writer.pdf_header = "%PDF-1.6"
        page = writer.add_blank_page(120, 80)
        page[NameObject("/UserUnit")] = NumberObject(2)
        source = BytesIO()
        writer.write(source)
        marked = process("watermark", [("放大.pdf", source.getvalue())], {"text": "DRAFT"})
        self.assertEqual(read(marked).pdf_header, "%PDF-1.6")
        rendered = process("pdf-image", marked, {"dpi": 72})
        with Image.open(BytesIO(rendered[0][1])) as image:
            self.assertEqual(image.size, (240, 160))

    def test_image_pdf_orientation_and_embedded_image_with_mask(self):
        files = [picture(), picture((20, 60), (0, 170, 0, 255))]
        original = process("image-pdf", files, {"paper": "original"})
        sizes = [(p.mediabox.width, p.mediabox.height) for p in read(original).pages]
        self.assertEqual(sizes, [(80, 40), (20, 60)])
        a4 = process("image-pdf", files, {"paper": "a4"})
        self.assertEqual(len(a4), 1)
        for page, size in zip(read(a4).pages, [A4[::-1], A4], strict=True):
            self.assertAlmostEqual(page.mediabox.width, size[0], places=3)
            self.assertAlmostEqual(page.mediabox.height, size[1], places=3)
        extracted = process("images", a4, {"pages": "1"})
        self.assertEqual(len(extracted), 1)
        with Image.open(BytesIO(extracted[0][1])) as image:
            self.assertEqual(image.size, (80, 40))
            self.assertEqual(image.getpixel((20, 20))[3], 128)

    def test_mixed_batch_without_images_in_first_document(self):
        embedded = process("image-pdf", [picture()], {})[0][1]
        files = [document(), ("合同.pdf", embedded)]
        images = process("images", files, {})
        self.assertEqual(len(images), 1)
        marked = process("stamp", [*files, picture()], {"width": 32})
        self.assertEqual(len(marked), 2)
        self.assertNotEqual(marked[0][0], marked[1][0])

    def test_errors_are_actionable(self):
        for action, options, message in [
            ("stamp", {"text": ""}, "字符"), ("watermark", {"opacity": 0}, "不透明度"),
            ("numbers", {"start": 0.5}, "整数"), ("stamp", {"position": "middle"}, "位置"),
            ("numbers", {"numberLayout": "book"}, "版式"), ("numbers", {"cover": "true"}, "版式"),
            ("numbers", {"cover": True}, "封面"), ("numbers", {"font": "missing"}, "字体"),
            ("numbers", {"digits": 0}, "位数"), ("numbers", {"digits": 9}, "位数"),
            ("numbers", {"digits": True}, "位数"), ("numbers", {"size": 301}, "字号"),
            ("numbers", {"x": .5}, "纵向位置"), ("numbers", {"x": -.1, "y": .5}, "横向位置"),
            ("numbers", {"margin": -1}, "边距"),
            ("stamp", {"color": "red"}, "颜色"), ("stamp", {"size": float("nan")}, "字号"),
            ("pdf-image", {"dpi": 301}, "DPI"), ("pdf-image", {"format": "bmp"}, "格式"),
            ("images", {}, "没有可提取"), ("watermark", {"pages": "2"}, "页码范围"),
        ]:
            with self.subTest(action=action, options=options), self.assertRaisesRegex(ValueError, message):
                process(action, [document()], options)
        with self.assertRaisesRegex(ValueError, "检查 PDF 或图片"):
            process("image-pdf", [("错误.png", b"not an image")], {})

    def test_limit_pixels_before_decoding_rendering_or_extracting(self):
        output = process("image-pdf", [picture()], {})
        with patch.object(pdf_marks, "_MAX_PIXELS", 100):
            for action, files in (("pdf-image", [document()]), ("images", output),
                                  ("image-pdf", [picture()]), ("stamp", [document(), picture()])):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "像素"):
                    process(action, files, {})
        with patch.object(pdf_marks, "_MAX_TOTAL_PIXELS", 3200), self.assertRaisesRegex(ValueError, "像素"):
            process("image-pdf", [picture(), picture()], {})
        with patch.object(pdf_marks, "_MAX_BYTES", 64), self.assertRaisesRegex(ValueError, "过大"):
            process("numbers", [document()], {})

