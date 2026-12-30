"""In-memory PDF page operations, including rendered orientation and clipping."""
from io import BytesIO
from random import Random
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image
import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject, RectangleObject
from reportlab.lib.pagesizes import A2, A3, A4, A5
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend.pdf_pages import blank_pages, layout_proof, process
from backend.pdf_tool_common import current_job


def _document(prefix="P", count=5):
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(240, 210), invariant=True)
    for i in range(count):
        canvas.drawString(20, 180, f"{prefix}{i + 1}")
        canvas.showPage()
    canvas.save()
    return stream.getvalue()


RED, GREEN, BLUE, YELLOW = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)
_EXPECTED = {
    0: (RED, GREEN, BLUE, YELLOW),
    90: (BLUE, RED, YELLOW, GREEN),
    180: (YELLOW, BLUE, GREEN, RED),
    270: (GREEN, YELLOW, RED, BLUE),
}


def _color_page(rotation):
    # The visible page starts at (10, 15), spans 200 x 160 and has unequal
    # margins. A transform anchored to the media box produces the wrong output.
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(240, 210), invariant=True)
    for index, color in enumerate(_EXPECTED[0]):
        canvas.setFillColorRGB(*(v / 255 for v in color))
        canvas.rect(10 + index % 2 * 100, 95 - index // 2 * 80, 100, 80, stroke=0, fill=1)
    canvas.showPage()
    canvas.save()
    writer = PdfWriter(clone_from=PdfReader(stream))
    page = writer.pages[0]
    page.cropbox = RectangleObject((10, 15, 210, 175))
    page.rotation = rotation
    result = BytesIO()
    writer.write(result)
    return result.getvalue()


def _render(data, index=0):
    doc = pdfium.PdfDocument(data)
    try:
        bitmap = doc[index].render()
        try:
            return bitmap.to_pil().convert("RGB")
        finally:
            bitmap.close()
    finally:
        doc.close()


def _apply(action, *documents, **options):
    files = [(f"源文档{i}.pdf", data) for i, data in enumerate(documents)]
    return process(action, files, options)


def _single(action, *documents, **options):
    [(name, data)] = _apply(action, *documents, **options)
    assert name.endswith(".pdf") and data.startswith(b"%PDF")
    return data


def _pages(data):
    return PdfReader(BytesIO(data), strict=True).pages


def _labels(data):
    return [page.extract_text().strip() for page in _pages(data)]


class PdfPageTests(unittest.TestCase):
    def setUp(self):
        self.base = _document()

    def test_merge_and_insert_three_files_in_input_order(self):
        docs = (_document(count=2), _document("A", 2), _document("B", 1))
        self.assertEqual(_labels(_single("merge", *docs)), ["P1", "P2", "A1", "A2", "B1"])
        for position in (0, 1, 2):
            with self.subTest(position=position):
                expected = ["P1", "P2"]
                expected[position:position] = ["A1", "A2", "B1"]
                self.assertEqual(_labels(_single("insert", *docs, after=position)), expected)

    def test_insert_plan_uses_original_positions_and_stable_ties(self):
        docs = (self.base, _document("A", 3), _document("B", 2), _document("C", 1), _document("D", 1))
        plan = [{"after": 4, "pages": "3,1"}, {"after": 0, "pages": "2"},
                {"after": 4}, {"after": 2, "pages": ""}]
        data = _single("insert", *docs, insertPlan=plan)
        self.assertEqual(_labels(data), ["B2", "P1", "P2", "D1", "P3", "P4", "A3", "A1", "C1", "P5"])
        for entries in (None, [], [None], [{}], [{"after": True}], [{"after": 6}], [{"after": 4, "pages": "4"}],
                        [{"after": 1, "unknown": 0}]):
            with self.subTest(plan=entries), self.assertRaises(ValueError):
                _single("insert", *docs[:2], insertPlan=entries)

    def test_insert_selected_ranges_in_each_source_and_extract_separately(self):
        data = _single("insert", _document("P", 2), _document("A", 4), _document("B", 3),
                       after=1, insertPages="3,1")
        self.assertEqual(_labels(data), ["P1", "A3", "A1", "B3", "B1", "P2"])
        selected = _apply("extract", data, pages="4,2,5", separate=True)
        self.assertEqual([_labels(raw) for _, raw in selected], [["B3"], ["A3"], ["B1"]])
        self.assertEqual(len(set(name for name, _ in selected)), 3)
        with self.assertRaisesRegex(ValueError, "页码"):
            _single("insert", self.base, _document("A", 3), _document("B", 2), insertPages="3")

    def test_same_named_forms_survive_merge_and_single_page_edits(self):
        def form(value):
            stream = BytesIO()
            canvas = Canvas(stream, pagesize=(240, 200), invariant=True)
            canvas.acroForm.textfield(name="customer", value=value, x=15, y=50, width=100, height=20)
            canvas.showPage()
            canvas.save()
            return stream.getvalue()

        left, right = form("Alice"), form("Brian")
        result = PdfReader(BytesIO(_single("merge", left, right)))
        self.assertEqual(set(result.get_form_text_fields().values()), {"Alice", "Brian"})
        for action in ("rotate", "width", "tile", "nup"):
            with self.subTest(action=action):
                result = PdfReader(BytesIO(_single(action, left)))
                self.assertEqual(result.get_form_text_fields(), {"customer": "Alice"})
                # The form is entirely in the bottom-left tile. Keeping its
                # widget in the other tiles exposes an off-page field.
                widget_pages = [i for i, p in enumerate(result.pages) if p.annotations]
                self.assertEqual(widget_pages, [2] if action == "tile" else [0])
                widget = result.pages[widget_pages[0]]["/Annots"][0].get_object()
                self.assertEqual(widget["/V"], "Alice")
                self.assertTrue(widget["/AP"]["/N"].get_data())

    def test_extract_delete_and_ordered_rotation(self):
        self.assertEqual(_labels(_single("extract", self.base, pages="5,1-2,2")), ["P5", "P1", "P2"])
        self.assertEqual(_labels(_single("delete", self.base, pages="3,1,5")), ["P2", "P4"])
        original = _single("rotate", self.base, pages="2,4-5", angle=270)
        self.assertEqual([p.rotation for p in _pages(original)], [0, 270, 0, 270, 270])
        result = _single("organize", original, order=[4, 3, 2], rotations=[90, 180, 0])
        self.assertEqual(_labels(result), ["P4", "P3", "P2"])
        self.assertEqual([p.rotation for p in _pages(result)], [0, 180, 270])

    def test_split_every_and_explicit_groups_names_are_unique(self):
        for options, expected in (
            ({"every": 2}, [["P1", "P2"], ["P3", "P4"], ["P5"]]),
            ({"groups": "4-5，1-2, 3"}, [["P4", "P5"], ["P1", "P2"], ["P3"]]),
            ({"pages": "5,3,2", "every": 2}, [["P5", "P3"], ["P2"]]),
        ):
            with self.subTest(options=options):
                result = _apply("split", self.base, **options)
                self.assertEqual(len({name for name, _ in result}), len(expected))
                self.assertTrue(all(name.startswith("源文档0-") for name, _ in result))
                self.assertEqual([_labels(data) for _, data in result], expected)

    def test_blank_pages_follow_visible_size_and_neighbour(self):
        source = _color_page(90)
        data = _single("blank", source, count=2, after=0)
        self.assertEqual(len(_pages(data)), 3)
        for page in _pages(data)[:2]:
            self.assertEqual((page.mediabox.width, page.mediabox.height), (160, 200))
        self.assertEqual(_render(data, 2).getpixel((40, 50)), BLUE)
        self.assertEqual(_labels(_single("blank", self.base, count=1, after=5))[-2:], ["P5", ""])

    def test_blank_pages_use_rotated_neighbours_or_explicit_paper(self):
        source = _single("merge", _color_page(0), _color_page(90))
        for after, paper, expected in ((1, "previous", (200, 160)), (1, "next", (160, 200)),
                                       (0, "previous", (200, 160)), (2, "next", (160, 200)),
                                       (1, "a4", A4[::-1]), (1, "a5", A5[::-1])):
            with self.subTest(after=after, blankPaper=paper):
                data = _single("blank", source, count=2, after=after, blankPaper=paper, orientation="landscape")
                self.assertEqual(len(_pages(data)), 4)
                for page in _pages(data)[after:after + 2]:
                    self.assertAlmostEqual(float(page.mediabox.width), expected[0], places=3)
                    self.assertAlmostEqual(float(page.mediabox.height), expected[1], places=3)
        for options in ({"blankPaper": "a0"}, {"blankPaper": "a4", "orientation": "auto"}):
            with self.assertRaises(ValueError):
                _single("blank", source, **options)

    def test_blank_scan_is_advisory_and_preserves_faint_ink_hidden_text_and_links(self):
        stream = BytesIO()
        canvas = Canvas(stream, pagesize=(200, 100), invariant=True)
        canvas.showPage()
        canvas.setFillGray(.99)
        canvas.rect(2, 2, 1, 1, stroke=0, fill=1)
        canvas.showPage()
        text = canvas.beginText(30, 30)
        text.setTextRenderMode(3)
        text.textLine("OCR")
        canvas.drawText(text)
        canvas.showPage()
        canvas.linkURL("about:blank", (30, 30, 100, 80))
        canvas.showPage()
        canvas.drawImage(ImageReader(Image.new("RGB", (200, 100), "white")), 0, 0)
        canvas.showPage()
        canvas.save()
        raw = stream.getvalue()
        self.assertEqual(blank_pages(raw), [1, 5])
        self.assertEqual(len(_pages(raw)), 5)
        self.assertEqual(blank_pages(_single("delete", raw, pages="1,5")), [])
        with self.assertRaisesRegex(ValueError, "至少"):
            _single("delete", raw, pages="1-5")

    def test_tolerant_blank_candidates_include_scan_tint_but_not_stamps_text_or_links(self):
        stream = BytesIO()
        canvas = Canvas(stream, pagesize=(400, 600), invariant=True)
        for i, colour in enumerate([(255, 255, 255), (254, 254, 254), (248, 248, 246),
                                    (255, 255, 255), (234, 244, 245), (255, 255, 255)]):
            with Image.new("RGB", (400, 600), colour) as image:
                if i == 3:
                    image.putpixel((8, 8), (128, 127, 123))
                if i == 5:
                    image.paste((255, 200, 200), (75, 75, 95, 85))
                canvas.drawImage(ImageReader(image), 0, 0, 400, 600)
            canvas.showPage()
        text = canvas.beginText(50, 80)
        text.setTextRenderMode(3)
        text.textLine("OCR")
        canvas.drawText(text)
        canvas.showPage()
        canvas.linkURL("about:blank", (10, 10, 120, 80))
        canvas.showPage()
        canvas.save()
        raw = stream.getvalue()
        self.assertEqual(blank_pages(raw), [1])
        self.assertEqual(blank_pages(raw, tolerant=True), [1, 2, 3, 4])
        with self.assertRaises(ValueError):
            blank_pages(raw, tolerant="true")

    def test_tile_row_major_visual_order_on_rotated_offset_pages(self):
        for angle, colors in _EXPECTED.items():
            with self.subTest(angle=angle):
                result = _single("tile", _color_page(angle), rows=2, cols=2)
                self.assertEqual(len(_pages(result)), 4)
                for index, expected in enumerate(colors):
                    image = _render(result, index)
                    self.assertEqual(image.size, (80, 100) if angle % 180 else (100, 80))
                    self.assertEqual(image.getpixel((15, 15)), expected)
                    self.assertEqual(image.getpixel((70, 70)), expected)

    def test_custom_cuts_respect_displayed_top_left_and_page_overrides(self):
        for angle, colors in _EXPECTED.items():
            with self.subTest(angle=angle):
                w, h = (160, 200) if angle % 180 else (200, 160)
                data = _single("tile", _color_page(angle), cutsX=[.25, .5], cutsY=[.5, .75])
                self.assertEqual(len(_pages(data)), 9)
                self.assertEqual(_render(data).size, (w // 4, h // 2))
                for i, expected in zip([0, 2, 6, 8], colors, strict=True):
                    self.assertEqual(_render(data, i).getpixel((5, 5)), expected)
        mixed = _single("merge", _color_page(0), _color_page(90), _color_page(180))
        data = _single("tile", mixed, pages="2,1", cutsX=[.2],
                       pageEdits={"2": {"cutsX": [], "cutsY": [.25]}})
        self.assertEqual([_render(data, i).size for i in range(4)], [(160, 50), (160, 150), (40, 160), (160, 160)])
        self.assertEqual(_render(data, 0).getpixel((5, 5)), BLUE)
        self.assertEqual(_render(data, 2).getpixel((5, 5)), RED)

    def test_tile_can_leave_other_pages_in_their_original_slots(self):
        mixed = _single("merge", _color_page(90), _color_page(0), _color_page(270), _color_page(180))
        opts = dict(pages="4,2", cutsX=[.25], cutsY=[], pageEdits={"4": {"cutsX": [], "cutsY": [.5]}})
        result = _single("tile", mixed, keepOthers=True, **opts)
        self.assertEqual([_render(result, i).size for i in range(6)],
                         [(160, 200), (50, 160), (150, 160), (160, 200), (200, 80), (200, 80)])
        for output, source in [(0, 0), (3, 2)]:
            self.assertEqual(_render(result, output).tobytes(), _render(mixed, source).tobytes())
            self.assertEqual(tuple(_pages(result)[output].mediabox), tuple(_pages(mixed)[source].mediabox))
        default = _single("tile", mixed, **opts)
        self.assertEqual([_render(default, i).size for i in range(4)],
                         [(200, 80), (200, 80), (50, 160), (150, 160)])
        with self.assertRaises(ValueError):
            _single("tile", mixed, keepOthers="false", **opts)
        with patch("backend.pdf_pages._MAX_PAGES", 5), self.assertRaisesRegex(ValueError, "1000"):
            _single("tile", mixed, keepOthers=True, **opts)

    def test_relative_crop_scales_per_page_while_honoring_individual_boxes(self):
        mixed = _single("merge", *[_color_page(angle) for angle in _EXPECTED])
        data = _single("crop", mixed, cropBox=[0, 0, .5, .5], pages="1,2,4",
                       pageEdits={"2": {"cropBox": [.5, .5, 1, 1]}})
        sizes = [(100, 80), (80, 100), (200, 160), (80, 100)]
        for index, (size, color) in enumerate(zip(sizes, (RED, GREEN, YELLOW, GREEN), strict=True)):
            image = _render(data, index)
            self.assertEqual(image.size, size)
            self.assertEqual(image.getpixel((5, 5)), color)

    def test_width_matches_rotated_reference_and_physical_units(self):
        writer = PdfWriter(clone_from=PdfReader(BytesIO(_single("merge", _color_page(0), _color_page(90),
                                                                _color_page(180)))))
        writer.pages[1][NameObject("/UserUnit")] = NumberObject(2)
        stream = BytesIO()
        writer.write(stream)
        result = _single("width", stream.getvalue(), basePage=2, pages="1-2")
        pages = _pages(result)
        self.assertAlmostEqual(pages[0].cropbox.width, 320)
        self.assertAlmostEqual(pages[0].cropbox.height, 256)
        self.assertAlmostEqual(pages[1].cropbox.height * pages[1].user_unit, 320)
        self.assertEqual(pages[2].cropbox.width, 200)

    def test_crop_and_width_use_displayed_edges_and_mm(self):
        for angle, colors in _EXPECTED.items():
            with self.subTest(angle=angle):
                w, h = (160, 200) if angle % 180 else (200, 160)
                source = _color_page(angle)
                cropped = _single("crop", source, top=h / (2 * mm), left=w / (2 * mm))
                image = _render(cropped)
                self.assertEqual(image.size, (w // 2, h // 2))
                self.assertEqual(image.getpixel((12, 12)), colors[3])
                scaled = _single("width", source, width=100)
                image = _render(scaled)
                self.assertAlmostEqual(image.width, 100 * mm, delta=1)
                self.assertAlmostEqual(image.height, 100 * mm * h / w, delta=1)
                self.assertEqual(image.getpixel((20, 20)), colors[0])
        only_second = _single("crop", self.base, pages="2", right=15, bottom=5)
        self.assertEqual(_pages(only_second)[0].mediabox.width, 240)
        self.assertAlmostEqual(_pages(only_second)[1].mediabox.width, 240 - 15 * mm, places=4)

    def test_nup_preserves_text_and_rotation_in_a4_cells(self):
        result = _single("nup", self.base, rows=2, cols=2, orientation="landscape")
        self.assertEqual(_labels(result), ["P1\nP2\nP3\nP4", "P5"])
        self.assertAlmostEqual(_pages(result)[0].mediabox.width, A4[1], places=4)
        for angle, colors in _EXPECTED.items():
            with self.subTest(angle=angle):
                image = _render(_single("nup", _color_page(angle), rows=1, cols=1))
                samples = [(image.width // 2 + dx, image.height // 2 + dy)
                           for dy in (-100, 100) for dx in (-100, 100)]
                self.assertEqual(tuple(map(image.getpixel, samples)), colors)

    def test_grid_supports_standard_paper_and_mixed_physical_sizes(self):
        for size, dimensions in (("a2", A2), ("a3", A3), ("a4", A4), ("a5", A5)):
            with self.subTest(size=size):
                data = _single("nup", self.base, rows=2, cols=2, orientation="landscape", paper=size)
                self.assertEqual(_labels(data), ["P1\nP2\nP3\nP4", "P5"])
                for page in _pages(data):
                    self.assertAlmostEqual(page.mediabox.width, dimensions[1], places=4)
                    self.assertAlmostEqual(page.mediabox.height, dimensions[0], places=4)
        mixed = _single("merge", _color_page(0), _color_page(90), _color_page(270))
        result = _single("nup", mixed, paper="actual", rows=1, cols=2)
        left = _render(result)
        self.assertEqual(left.size, (360, 200))
        self.assertEqual(left.getpixel((50, 10)), (255, 255, 255))
        self.assertEqual(left.getpixel((50, 22)), RED)
        self.assertEqual(left.getpixel((201, 10)), BLUE)
        self.assertEqual(_render(result, 1).size, (160, 200))

    def test_continuous_strips_are_seamless_and_fit_the_reader_dimension_limit(self):
        mixed = _single("merge", _color_page(0), _color_page(90))
        vertical = _render(_single("nup", mixed, layout="long-v"))
        self.assertEqual(vertical.size, (200, 410))
        self.assertEqual(vertical.getpixel((1, 159)), BLUE)
        self.assertEqual(vertical.getpixel((1, 160)), BLUE)
        self.assertEqual(vertical.getpixel((198, 161)), RED)
        horizontal = _render(_single("nup", mixed, layout="long-h"))
        self.assertEqual(horizontal.size, (410, 200))
        self.assertEqual(horizontal.getpixel((249, 2)), GREEN)
        self.assertEqual(horizontal.getpixel((250, 2)), BLUE)
        data = _single("nup", _document(count=100), layout="long-v")
        self.assertEqual(len(_pages(data)), 1)
        self.assertAlmostEqual(_pages(data)[0].mediabox.height, 14400)
        self.assertEqual(_labels(data)[0].split(), [f"P{n}" for n in range(1, 101)])

    def test_cancellation_interrupts_long_operations_before_final_output(self):
        for action, options in (("tile", {}), ("nup", {"layout": "long-h"}), ("split", {}),
                                ("compress", {}), ("crop", {}), ("width", {}), ("blanks", {})):
            with self.subTest(action=action):
                job = SimpleNamespace(base=5, span=90, progress=0)
                job.cancelled = SimpleNamespace(is_set=lambda: job.progress >= 35)
                token = current_job.set(job)
                try:
                    with self.assertRaises(InterruptedError):
                        if action == "blanks":
                            blank_pages(self.base)
                        else:
                            _apply(action, self.base, **options)
                    self.assertLess(job.progress, 95)
                finally:
                    current_job.reset(token)

    def test_invoice_dashes_and_file_order(self):
        for dashed in (True, False):
            with self.subTest(dashed=dashed):
                data = _single("invoice", _document("A", 1), _document("B", 2), dashed=dashed)
                self.assertEqual(_labels(data), ["A1\nB1", "B2"])
                for page in _pages(data):
                    self.assertAlmostEqual(page.mediabox.width, A4[0], places=4)
                    self.assertEqual(any(op == b"d" for _, op in page.get_contents().operations), dashed)

    def test_layout_proof_uses_export_sheets_and_real_scale(self):
        from backend.pdf_tools import _preview

        source = _document(count=11)
        for tool, documents, settings, empty in (
                ("invoice", [self.base, _document("B", 6)], {"orientation": "landscape"}, 1),
                ("nup", [source], {"paper": "actual"}, 1),
                ("nup", [source], {"pages": "11,2,1-4", "rows": 1, "cols": 3}, 1),
                ("nup", [_document(count=100)], {"layout": "long-h"}, 0)):
            with self.subTest(tool=tool, settings=settings):
                proof = layout_proof([("in.pdf", doc) for doc in documents],
                                     dict(settings, proofTool=tool), _preview)
                actual = _single(tool, *documents, **settings)
                count = len(_pages(actual))
                self.assertEqual(proof["total"], count)
                self.assertEqual([s["number"] for s in proof["sheets"]], sorted({1, count}))
                self.assertEqual(proof["sheets"][-1]["empty"], empty)
                for sheet in proof["sheets"]:
                    rendered = _preview(actual, {"detail": True, "offset": sheet["number"] - 1})
                    self.assertEqual(sheet["image"], rendered["thumbnails"][0])
                    self.assertEqual(sheet["size"], rendered["sizes"][0])
                    if settings.get("layout") == "long-h":
                        self.assertAlmostEqual(sheet["shrink"], 14400 / (240 * 100))
                        self.assertEqual(sheet["scales"], [sheet["shrink"]] * 100)
        for settings in ({"proofTool": "nup"}, {"proofTool": "delete"}, {"proofTool": "invoice", "rows": 0}):
            with self.assertRaises(ValueError):
                layout_proof([("a.pdf", source), ("b.pdf", source)], settings, _preview)

    def test_compression_bounds_preserves_text_and_reduces_large_photos(self):
        stream = BytesIO()
        canvas = Canvas(stream, invariant=True)
        pixels = Random(42).randbytes(1500 * 120 * 3)
        image = Image.frombytes("RGB", (1500, 120), pixels)
        canvas.drawImage(ImageReader(image), 0, 40, 500, 40)
        canvas.drawString(20, 130, "searchable")
        canvas.showPage()
        canvas.save()
        original = stream.getvalue()
        for level in ("lossless", "balanced", "strong"):
            with self.subTest(level=level):
                result = _single("compress", original, level=level)
                self.assertLessEqual(len(result), len(original))
                self.assertEqual(_labels(result), ["searchable"])
                photo = _pages(result)[0].images[0].image
                if level == "lossless":
                    self.assertEqual(photo.tobytes(), pixels)
                else:
                    self.assertLess(len(result), len(original) * 0.75)
                    self.assertEqual(photo.width, 1400 if level == "strong" else 1500)
                _render(result)
        small = _single("extract", self.base, pages="1")
        self.assertLessEqual(len(_single("compress", small)), len(small))

    def test_bounds_and_bad_options_fail_without_partial_results(self):
        for action, options in (
            ("delete", {}), ("merge", {}), ("insert", {}), ("tile", {"cols": 7}),
            ("split", {"every": 0}), ("split", {"groups": "1-2,3-"}), ("split", {"groups": "1,,3"}),
            ("split", {"groups": ",".join(["1-5"] * 201)}), ("split", {"groups": "1-2", "pages": "2"}),
            ("nup", {"rows": True}), ("invoice", {"dashed": "false"}), ("invoice", {"orientation": "auto"}),
            ("blank", {"after": 6}), ("blank", {"count": 996}), ("rotate", {"angle": 45}),
            ("organize", {"order": []}), ("organize", {"order": [1, 1]}),
            ("organize", {"order": [2, 1], "rotations": [90]}), ("organize", {"order": [0]}),
            ("extract", {"pages": "7"}), ("crop", {"left": -1}), ("crop", {"top": 500}),
            ("width", {"width": "NaN"}), ("width", {"width": 0}), ("compress", {"level": "bad"}),
            ("width", {"basePage": 0}), ("width", {"basePage": 6}),
            ("nup", {"paper": "a9"}), ("nup", {"layout": "infinite"}),
            ("crop", {"cropBox": [0, 0, .5, 0]}), ("crop", {"cropBox": [True, 0, .5, 1]}),
            ("crop", {"cropBox": [0, 0, float("nan"), .5]}),
            ("crop", {"pageEdits": {"6": {"cropBox": [0, 0, 1, 1]}}}),
            ("tile", {"cutsX": [.2, .2]}), ("tile", {"cutsY": [.3, .1]}),
            ("tile", {"pageEdits": {"2": {"cutsX": [1]}}}),
            ("tile", {"cutsX": [i / 300 for i in range(1, 300)]}), ("extract", {"separate": "true"}),
            ("unknown", {}),
        ):
            with self.subTest(action=action, options=options), self.assertRaisesRegex(ValueError, "[一-龥]"):
                _apply(action, self.base, **options)
        with self.assertRaisesRegex(ValueError, "1000"):
            _apply("tile", _document(count=28), rows=6, cols=6)
        with patch("backend.pdf_pages._MAX_BYTES", 1500), self.assertRaisesRegex(ValueError, "过大"):
            _apply("split", self.base)


if __name__ == "__main__":
    unittest.main()
