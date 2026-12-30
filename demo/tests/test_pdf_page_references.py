"""Page object and disclosure checks with regenerated, local-only forms."""
from contextlib import closing
from io import BytesIO
import unittest

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Highlight, Link, Rectangle
from pypdf.generic import (
    ArrayObject, DictionaryObject, Fit, FloatObject, NameObject as N,
    RectangleObject, TextStringObject,
)
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas

from backend.pdf_pages import page_impact, process


def _source(letter):
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(400, 400), invariant=True)
    canvas.drawString(35, 90, "Open details")
    canvas.drawString(310, 90, "ONLY-OUTSIDE")
    canvas.showPage()
    canvas.drawString(30, 200, "Details")
    canvas.acroForm.textfield(name="amount", value=letter + "234", x=40, y=120, width=120, height=25)
    canvas.showPage()
    canvas.showPage()
    canvas.save()
    writer = PdfWriter(clone_from=PdfReader(stream))
    writer.pages[0].cropbox = RectangleObject((10, 10, 290, 390))
    for i in range(3):
        writer.add_outline_item(f"{letter}{i+1}", i)
    writer.set_page_label(0, 2, style="/D", prefix=letter + "-", start=3)
    writer.add_named_destination("detail", 1)
    writer.add_annotation(0, Link(rect=(35, 90, 115, 105), target_page_index=1))
    for j in range(2):
        link = DictionaryObject({N("/Type"): N("/Annot"), N("/Subtype"): N("/Link"),
                                 N("/Rect"): RectangleObject((35, 120+30*j, 110, 135+30*j))})
        if j:
            link[N("/A")] = DictionaryObject({N("/S"): N("/GoTo"), N("/D"): TextStringObject("detail")})
        else:
            link[N("/Dest")] = TextStringObject("detail")
        writer.add_annotation(0, link)
    writer.add_annotation(0, Link(rect=(40, 190, 100, 205), target_page_index=1,
                                  fit=Fit.xyz(345, 250, 1)))
    writer.add_annotation(0, Rectangle((300, 90, 360, 125), interior_color="ff0000"))
    writer.add_annotation(1, Highlight(
        rect=(30, 195, 100, 213),
        quad_points=ArrayObject(map(FloatObject, [30, 213, 100, 213, 30, 195, 100, 195])),
        highlight_color="ffff00"))
    writer.add_annotation(1, DictionaryObject({
        N("/Type"): N("/Annot"), N("/Subtype"): N("/Ink"), N("/Rect"): RectangleObject((30, 20, 90, 80)),
        N("/InkList"): ArrayObject([ArrayObject(map(FloatObject, [30, 20, 35, 42, 80, 75]))]),
    }))
    data = BytesIO()
    writer.write(data)
    return (letter+".pdf", data.getvalue())


def _read(tool, files, **settings):
    return [PdfReader(BytesIO(raw), strict=True) for _, raw in process(tool, files, settings)]


def _links(reader, page_index):
    dests = reader.named_destinations
    pages = {p.indirect_reference.idnum: i for i, p in enumerate(reader.pages)}
    result = []
    for ref in reader.pages[page_index].annotations or ():
        link = ref.get_object()
        if link["/Subtype"] == "/Link":
            raw = link["/Dest"] if "/Dest" in link else link["/A"]["/D"]
            if isinstance(raw, str):
                raw = dests[raw].dest_array
            result.append((pages[raw[0].idnum], raw[1:]))
    return result


class TestReferenceHandling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.left, cls.right = _source("A"), _source("B")

    def test_named_destination_collision_keeps_correct_source_for_both_link_forms(self):
        for tool, settings, origin, expected in [
            ("merge", {}, 3, 4), ("insert", {"after": 1, "insertPages": "1-2"}, 1, 2)
        ]:
            with self.subTest(tool=tool):
                book, = _read(tool, [self.left, self.right], **settings)
                self.assertEqual([i for i, _ in _links(book, origin)], [expected]*4)
                self.assertEqual([i for i, _ in _links(book, 0)], [1 if tool == "merge" else 3]*4)
                self.assertEqual(len(book.named_destinations), 2)
                self.assertEqual(book.page_labels[origin], "B-3")

    def test_mixed_sheets_limit_content_and_links_to_the_correct_cell(self):
        for tool, docs in (("invoice", [self.left, self.right]), ("nup", [self.left])):
            with self.subTest(tool=tool):
                _, data = process(tool, docs, {"rows": 1, "cols": 3})[0]
                reader = PdfReader(BytesIO(data))
                self.assertEqual(set(reader.get_form_text_fields().values()), {f[0][0]+"234" for f in docs})
                self.assertEqual(len(reader.outline), 3*len(docs))
                with pdfium.PdfDocument(data) as doc:
                    for i in range(len(docs)):
                        links = _links(reader, i)
                        self.assertEqual([j for j, _ in links], [i]*4)
                        self.assertEqual(links[0][1][0], "/FitR")
                        self.assertGreaterEqual(links[0][1][1], float(reader.pages[i].mediabox.width)/3)
                        with closing(doc[i]) as page, closing(page.render(draw_annots=True)) as bmp:
                            with bmp.to_pil().convert("RGB") as image:
                                self.assertNotIn((255, 0, 0), {c for _, c in image.getcolors(1000000)})

    def test_unresolved_names_do_not_bind_to_another_file(self):
        writer = PdfWriter(clone_from=PdfReader(BytesIO(self.right[1])))
        del writer.root_object["/Names"]
        output = BytesIO()
        writer.write(output)
        doc, = _read("merge", [self.left, ("B.pdf", output.getvalue())])
        self.assertEqual([i for i, _ in _links(doc, 3)], [4, 4])

    def test_tile_maps_destinations_by_coordinates_and_does_not_duplicate_fields(self):
        for policy, whole in (("first", 2), ("last", 3)):
            book, = _read("tile", [self.left], pages="1,2", keepOthers=True,
                          cutsX=[.5], cutsY=[], tileTarget=policy)
            self.assertEqual([i for i, _ in _links(book, 0)], [whole, whole, whole, 3])
            self.assertEqual([book.get_destination_page_number(d) for d in book.outline],
                             [whole-2, whole, 4])
            self.assertEqual([i for i, page in enumerate(book.pages)
                              for r in page.annotations or () if r.get_object()["/Subtype"] == "/Widget"], [2])
            self.assertEqual(book.page_labels, ["A-3-1", "A-3-2", "A-4-1", "A-4-2", "A-5"])

    def test_partial_annotation_is_clipped_at_the_edge_without_squeezing_it(self):
        writer = PdfWriter(clone_from=PdfReader(BytesIO(self.left[1])))
        writer.pages[0].cropbox = RectangleObject((10, 10, 330, 390))
        file = BytesIO()
        writer.write(file)
        settings = dict(pages="1,2", paper="actual", rows=1, cols=2)
        _, raw = process("nup", [("A.pdf", file.getvalue())], settings)[0]
        with pdfium.PdfDocument(raw) as doc, closing(doc[0]) as page:
            with closing(page.render(draw_annots=True)) as bitmap, bitmap.to_pil().convert("RGB") as image:
                self.assertEqual(image.getpixel((319, 292)), (255, 0, 0))
                self.assertEqual(image.getpixel((320, 292)), (255, 255, 255))
                self.assertEqual(image.getpixel((332, 292)), (255, 255, 255))

    def test_preserve_label_runs_and_optional_renumbering(self):
        for tool, settings, expected in [
            ("delete", {"pages": "2"}, ["A-3", "A-5"]),
            ("extract", {"pages": "3,1,2"}, ["A-5", "A-3", "A-4"]),
            ("organize", {"order": [3, 1]}, ["A-5", "A-3"]),
            ("blank", {"after": 1}, ["A-3", "空白-1", "A-4", "A-5"])
        ]:
            with self.subTest(tool=tool):
                doc, = _read(tool, [self.left], **settings)
                self.assertEqual(doc.page_labels, expected)
                doc, = _read(tool, [self.left], labelMode="renumber", **settings)
                self.assertEqual(doc.page_labels, [str(i+1) for i in range(len(expected))])
        split = _read("split", [self.left], groups="1-2,3")
        self.assertEqual([p.page_labels for p in split], [["A-3", "A-4"], ["A-5"]])

    def test_preflight_warns_about_removed_fields_links_and_labels_without_source_values(self):
        notes = " ".join(page_impact("delete", self.left[1], {"pages": "2"})["notes"])
        for term in ("第 1 页", "第 2 页", "表单", "书签", "标签"):
            self.assertIn(term, notes)
        self.assertNotIn("A234", notes)
        self.assertIn("内链", str(page_impact("split", self.left[1], {"groups": "1,2-3"})))
        self.assertIn("末片", str(page_impact("tile", self.left[1], {"tileTarget": "last"})))
        self.assertEqual(page_impact("organize", self.left[1], {"order": [3, 1, 2]})["notes"], [])
        for invalid in ({"labelMode": "unknown"}, {"tileTarget": True}):
            with self.assertRaises(ValueError):
                page_impact("tile", self.left[1], invalid)

    def test_highlights_ink_and_coordinates_are_scaled_once(self):
        book, = _read("width", [self.left], width=800/mm, pages="2")
        objects = {r.get_object()["/Subtype"]: r.get_object() for r in book.pages[1].annotations}
        self.assertEqual(objects["/Highlight"]["/Rect"], [60, 390, 200, 426])
        self.assertEqual(objects["/Highlight"]["/QuadPoints"], [60, 426, 200, 426, 60, 390, 200, 390])
        self.assertEqual(objects["/Ink"]["/InkList"][0], [60, 40, 70, 84, 160, 150])
        self.assertEqual(_links(book, 0)[-1], (1, ["/XYZ", 690, 500, 1]))
        self.assertEqual(book.named_destinations["detail"].top, 800)

    def test_visible_copy_retains_only_postcrop_images_and_page_sizes(self):
        _, data = process("crop", [self.left], {"pages": "1", "cropBox": [0, 0, .5, 1], "visibleOnly": True})[0]
        reader = PdfReader(BytesIO(data))
        self.assertEqual(len(reader.pages), 3)
        self.assertEqual(reader.pages[0].mediabox.width, 140)
        for page in reader.pages:
            self.assertFalse(page.extract_text().strip())
            self.assertFalse(page.annotations)
            self.assertEqual(len(page.images), 1)
        self.assertNotIn(b"ONLY-OUTSIDE", data)
        self.assertFalse(reader.get_fields())
        with self.assertRaises(ValueError):
            process("crop", [self.left], {"visibleOnly": "true"})

