"""Check offline mark proofs and final output against the same source coordinates."""

from io import BytesIO
import unittest
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject, RectangleObject
from reportlab.pdfgen.canvas import Canvas

from backend.pdf_marks import _font, process
from backend.pdf_tool_common import current_job
from backend.pdf_tools import _Job


def document(count, draw=None, edit=None):
    buf = BytesIO()
    canvas = Canvas(buf, pagesize=(400, 600))
    for index in range(count):
        if draw:
            draw(canvas, index)
        canvas.showPage()
    canvas.save()
    if edit:
        writer = PdfWriter(clone_from=PdfReader(buf))
        for page in writer.pages:
            edit(page)
        buf = BytesIO()
        writer.write(buf)
    return [("input.pdf", buf.getvalue())]


def run_job(action, source, options, proof=None):
    job = _Job()
    token = current_job.set(job)
    try:
        result = process(action, source, options, proof_page=proof)
        return job, PdfReader(BytesIO(result[0][1]))
    finally:
        current_job.reset(token)


class MarkRiskTests(unittest.TestCase):
    def test_preflight_matches_export_without_rendering_or_rewriting_pdf(self):
        src = document(3, lambda canvas, _: canvas.drawString(190, 300, "$440"))
        options = dict(pages="2,3", text="TEST", angle=0)
        exported, _ = run_job("watermark", src, options)
        job = _Job()
        token = current_job.set(job)
        try:
            with patch("backend.pdf_marks.Canvas", side_effect=AssertionError), \
                    patch("backend.pdf_marks.PdfWriter", side_effect=AssertionError):
                self.assertEqual(process("watermark", src, options, check_only=True), [])
        finally:
            current_job.reset(token)
        self.assertEqual(job.mark_risk_pages, [2, 3])
        self.assertEqual(job.mark_risks, exported.mark_risks)
        self.assertEqual(job.notes, exported.notes)

    def test_denominators_after_skip_and_selection_are_stable_in_proofs(self):
        src = document(6)
        for layout, slots in (("single", 1), ("duplex", 1), ("spread", 2)):
            for mode, total in (("document", 5*slots), ("selected", 2*slots), ("last", 8+2*slots)):
                with self.subTest(layout=layout, mode=mode):
                    options = dict(text="{page}/{total}", cover=True, pages="5,1,3,5",
                                   start=9, digits=3, numberLayout=layout, totalMode=mode)
                    _, exported = run_job("numbers", src, options)
                    _, proof = run_job("numbers", src, options, 2)
                    for index in (0, 1, 3, 5):
                        self.assertEqual(exported.pages[index].extract_text().strip(), "")
                    expected = [f"{9+slots+k:03d}/{total}" for k in range(slots)]
                    self.assertEqual(exported.pages[2].extract_text().split(), expected)
                    self.assertEqual(proof.pages[0].extract_text().split(), expected)
        with self.assertRaisesRegex(ValueError, "总数"):
            process("numbers", src, dict(totalMode="other"))
        _, out = run_job("numbers", src, dict(text="{page}/{total}", start=0, pages="2", totalMode="last"))
        self.assertEqual(out.pages[1].extract_text().strip(), "0/0")

    def test_stacked_stamps_detect_signing_space_and_amount_on_original_page(self):
        def draw(c, i):
            c.drawString(180, 300, "$149,244.00")
            c.drawString(120, 180, "Signature:")
        src = document(3, draw)
        options = dict(stamps=[dict(pages="2", text="OK", x=.5, y=.5),
                               dict(pages="2,3", text="X", x=.6, y=.3,
                                    markEdits={"2": dict(x=.6, y=.7)})])
        exported, _ = run_job("stamp", src, options)
        preview, _ = run_job("stamp", src, options, 1)
        self.assertEqual(exported.mark_risks, preview.mark_risks)
        self.assertEqual(exported.mark_risk_pages, [2])
        self.assertEqual({(item["page"], item["mark"], item["kind"]) for item in preview.mark_risks},
                         {(2, 1, "amount"), (2, 2, "signature")})
        self.assertIn("第 2 页图章可能遮挡", exported.notes[0])
        self.assertNotIn("149", str(exported.notes))
        self.assertEqual(run_job("stamp", src, options, 0)[0].mark_risks, [])

    def test_body_text_is_opt_in_and_hidden_text_stays_excluded(self):
        def draw(c, i):
            text = c.beginText(160, 300)
            text.setTextRenderMode(3 if i else 0)
            text.textLine("Sample body")
            c.drawText(text)
        src = document(2, draw)
        opts = dict(text="TEST", angle=0, position="mc")
        for action in ("watermark", "stamp"):
            job, _ = run_job(action, src, opts)
            self.assertFalse(job.mark_risks)
            job, _ = run_job(action, src, dict(opts, checkText=True))
            self.assertEqual(job.mark_risk_pages, [1])
            self.assertEqual([r["kind"] for r in job.mark_risks], ["text"])
            self.assertNotIn("Sample body", str(job.notes))
            with self.assertRaisesRegex(ValueError, "正文"):
                run_job(action, src, dict(opts, checkText="yes"))

    def test_even_anchor_and_explicit_override(self):
        def draw(c, i):
            c.drawString(180, 300, "123.45")
        job, _ = run_job("watermark", document(4, draw),
                         dict(text="TEST", angle=0, evenPosition="br", markEdits={"4": dict(x=.5, y=.5)}))
        self.assertEqual(job.mark_risk_pages, [1, 3, 4])
        self.assertEqual([item["page"] for item in job.mark_risks], [1, 3, 4])
        self.assertTrue(all("水印可能遮挡金额" in note for note in job.notes))

    def test_cropped_rotated_non_unit_page_locates_form_and_text(self):
        def draw(c, i):
            c.drawString(120, 200, "CNY 3500")
            c.acroForm.textfield(name="price", x=120, y=200, width=60, height=25)
        def edit(page):
            page.cropbox = RectangleObject((50, 100, 350, 500))
            page.rotate(90)
            page[NameObject("/UserUnit")] = NumberObject(2)
        src = document(1, draw, edit)
        job, _ = run_job("watermark", src, dict(text="DRAFT", x=.28, y=.33, angle=0, size=32))
        hits = {item["kind"]: item["box"] for item in job.mark_risks}
        self.assertEqual(set(hits), {"amount", "form"})
        for value, expected in zip(hits["form"], (.25, 70/300, .3125, 130/300)):
            self.assertAlmostEqual(value, expected, places=4)
        self.assertAlmostEqual(hits["amount"][0], .25, delta=.02)
        self.assertAlmostEqual(hits["amount"][1], 70/300, delta=.02)
        clear, _ = run_job("watermark", src, dict(text="DRAFT", x=.75, y=.8))
        self.assertEqual(clear.mark_risks, [])

    def test_hidden_widget_and_inherited_signature_type(self):
        def draw(c, i):
            c.acroForm.textfield(name="hidden", x=180, y=285, width=40, height=30)
            c.acroForm.textfield(name="field", x=180, y=285, width=40, height=30)
        def edit(page):
            hidden, sig = (ref.get_object() for ref in page["/Annots"])
            hidden[NameObject("/F")] = NumberObject(2)
            sig.pop("/FT")
            sig[NameObject("/Parent")] = DictionaryObject({NameObject("/FT"): NameObject("/Sig")})
        job, _ = run_job("stamp", document(1, draw, edit), dict(text="OK", position="mc"))
        self.assertEqual([item["kind"] for item in job.mark_risks], ["signature"])

    def test_tiled_warning_and_rotation_gap(self):
        def draw(c, i):
            c.setFont("Helvetica", 8)
            c.drawString(240, 250, "$53")
        src = document(1, draw)
        clear, _ = run_job("watermark", src, dict(text="XXXXXXXXXX", angle=45, size=24))
        self.assertEqual(clear.mark_risks, [])
        tiled, _ = run_job("watermark", src, dict(text="W", tile=True, angle=0, size=28, tileGapX=0, tileGapY=0))
        self.assertEqual(tiled.mark_risk_pages, [1])
        self.assertEqual(len(tiled.mark_risks), 1)

    def test_chinese_labels_and_limited_details_across_pages(self):
        def draw(c, i):
            c.setFont(_font("金额签字"), 10)
            for y in range(20, 590, 10):
                c.drawString(170, y, "签字" if y == 30 else "金额 3280")
        job, _ = run_job("watermark", document(2, draw),
                         dict(text="W", tile=True, angle=0, size=28, tileGapX=0, tileGapY=0))
        self.assertEqual(job.mark_risk_pages, [1, 2])
        self.assertEqual(len(job.mark_risks), 48)
        self.assertEqual({x["kind"] for x in job.mark_risks}, {"amount", "signature"})

    def test_invisible_text_and_unrelated_dates_percentages(self):
        def draw(c, i):
            item = c.beginText(180, 300)
            item.setTextRenderMode(3)
            item.textLine("$990.50")
            c.drawText(item)
            c.drawString(135, 310, "2024.12.02  10.20%")
        job, _ = run_job("watermark", document(1, draw), dict(text="DRAFT", angle=0, size=42))
        self.assertEqual(job.mark_risks, [])


if __name__ == "__main__":
    unittest.main()
