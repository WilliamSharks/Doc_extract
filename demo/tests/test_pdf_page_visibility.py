"""Preserve the default rendering of layers and approval fields across page edits."""
from contextlib import closing
from io import BytesIO
import unittest

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject as N, TextStringObject
from reportlab.lib.colors import black, white
from reportlab.pdfgen.canvas import Canvas

from backend.pdf_pages import page_impact, process


def _layers(hidden, base="/ON", intent="/View", resource="/Pricing"):
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(240, 150), invariant=True)
    canvas.drawString(25, 115, "Public plan")
    canvas.addLiteral(f"/OC {resource} BDC")
    canvas.setFillColorRGB(1, 0, 1)
    canvas.rect(30, 25, 180, 60, stroke=0, fill=1)
    canvas.addLiteral("EMC")
    canvas.showPage()
    canvas.showPage()
    canvas.save()
    writer = PdfWriter(clone_from=PdfReader(stream))
    writer.pdf_header = "%PDF-1.5"
    layer = writer._add_object(DictionaryObject({
        N("/Type"): N("/OCG"), N("/Name"): TextStringObject("Price")}))
    writer.pages[0]["/Resources"][N("/Properties")] = DictionaryObject({N(resource): layer})
    view = DictionaryObject({N("/BaseState"): N(base), N("/Intent"): N(intent),
                             N("/Order"): ArrayObject([layer]), N("/Locked"): ArrayObject([layer])})
    if hidden != (base == "/OFF"):
        view[N("/OFF" if hidden else "/ON")] = ArrayObject([layer])
    writer.root_object[N("/OCProperties")] = DictionaryObject({
        N("/OCGs"): ArrayObject([layer]), N("/D"): view})
    out = BytesIO()
    writer.write(out)
    return "plan.pdf", out.getvalue()


def _bill():
    buf = BytesIO()
    canvas = Canvas(buf, pagesize=(720, 420), invariant=True)
    canvas.drawString(260, 135, "Approved total")
    canvas.acroForm.textfield(name="shared", value="3,566.00", x=260, y=92, width=220, height=28,
                              fontName="Helvetica", fontSize=14, textColor=black,
                              fillColor=white, borderWidth=0)
    canvas.showPage()
    canvas.save()
    return "bill.pdf", buf.getvalue()


def _measure(raw, measure):
    values = []
    with pdfium.PdfDocument(raw) as doc:
        doc.init_forms()
        for i in range(len(doc)):
            with closing(doc[i]) as page, closing(page.render(draw_annots=True)) as bm, bm.to_pil() as im:
                values.append(measure(im))
    return values


def _purple(im):
    return sum(n for n, color in im.getcolors(im.width * im.height) if color[:3] == (255, 0, 255))


def _ink(im):
    return sum(im.crop((0, 300, im.width, 328)).convert("L").histogram()[:150])


class PageVisibility(unittest.TestCase):
    def test_default_off_survives_every_import_path(self):
        doc = _layers(True)
        self.assertIn("图层", str(page_impact("extract", doc[1], {"pages": "1"})))
        for action, count, options in [
            ("merge", 2, {}), ("insert", 2, {"after": 1}), ("insert", 2, {"replacePages": "1"}),
            ("nup", 1, {}), ("nup", 1, {"layout": "long-v"}), ("invoice", 2, {}),
            ("tile", 1, {"pages": "1"}), ("organize", 1, {"order": [2, 1]}),
            ("split", 1, {}), ("delete", 1, {"pages": "2"}), ("extract", 1, {"pages": "1"}),
        ]:
            with self.subTest(action=action, opts=options):
                data = process(action, [doc] * count, options)[0][1]
                book = PdfReader(BytesIO(data), strict=True)
                groups = book.root_object["/OCProperties"]
                self.assertEqual(len(groups["/OCGs"]), count)
                self.assertEqual(set(groups["/D"]["/OFF"]), set(groups["/OCGs"]))
                self.assertEqual(sum(_measure(data, _purple)), 0)

    def test_same_named_layers_keep_independent_default_states(self):
        for off, on in [(_layers(True), _layers(False, "/OFF")),
                        (_layers(True, "/OFF"), _layers(False))]:
            with self.subTest():
                data = process("merge", [off, on], {})[0][1]
                config = PdfReader(BytesIO(data)).root_object["/OCProperties"]["/D"]
                self.assertEqual(len(config["/Locked"]), 2)
                self.assertNotEqual(config["/ON"][0], config["/OFF"][0])
                self.assertEqual(_measure(data, _purple), [0, 0, 10800, 0])
                settings = {"paper": "actual", "cols": 4, "rows": 1, "dashed": False}
                imposed = process("invoice", [off, on], settings)[0][1]
                self.assertEqual(_measure(imposed, _purple), [10800])

    def test_conflicting_view_intents_offer_visible_copy(self):
        with self.assertRaisesRegex(ValueError, "仅可见图像副本"):
            process("merge", [_layers(True), _layers(True, intent="/Design")], {})

    def test_layer_and_font_named_f1_do_not_interfere_in_the_second_cell(self):
        for hidden in (False, True):
            data = process("nup", [_layers(hidden, resource="/F1")],
                           {"pages": "2,1", "rows": 1, "cols": 2, "paper": "actual"})[0][1]
            self.assertEqual(_measure(data, _purple), [0 if hidden else 10800])
            self.assertIn("Public plan", PdfReader(BytesIO(data)).pages[0].extract_text())

    def test_crossing_amount_appears_once_and_field_is_not_duplicated(self):
        bill = _bill()
        source = _measure(bill[1], _ink)[0]
        self.assertGreater(source, 100)
        for position in (.5, .4):
            with self.subTest(position=position):
                options = {"cutsX": [position], "cutsY": []}
                result = page_impact("tile", bill[1], options)
                self.assertEqual(result["crossingCuts"], [
                    {"page": 1, "axis": "x", "position": position, "count": 1}])
                self.assertNotIn("3,566", str(result))
                data = process("tile", [bill], options)[0][1]
                reader = PdfReader(BytesIO(data), strict=True)
                self.assertEqual(reader.get_form_text_fields(), {"shared": "3,566.00"})
                self.assertEqual([len(p.annotations or []) for p in reader.pages], [1, 0])
                for page in reader.pages:
                    for args, command in page.get_contents().operations:
                        if command == b"Do":
                            self.assertIn(args[0], page["/Resources"]["/XObject"])
                ink = _measure(data, _ink)
                if position == .5:
                    self.assertEqual(ink, [source, 0])
                else:
                    self.assertGreater(min(ink), source * .35)
                    self.assertAlmostEqual(sum(ink), source, delta=source * .1)

    def test_cut_preflight_uses_rotation_and_page_edits(self):
        bill = _bill()
        self.assertFalse(page_impact("tile", bill[1], {"cutsX": [.32]})["crossingCuts"])
        rotated = process("rotate", [bill], {"angle": 90})[0][1]
        options = {"cutsY": [.32], "pageEdits": {"1": {"cutsY": [.5]}}}
        self.assertEqual(page_impact("tile", rotated, options)["crossingCuts"],
                         [{"page": 1, "axis": "y", "position": .5, "count": 1}])
