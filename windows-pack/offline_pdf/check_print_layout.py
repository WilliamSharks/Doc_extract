"""Check native print output using synthetic documents and the packaged local server."""
from base64 import b64decode
from io import BytesIO
import json
import sys
from urllib.parse import unquote
from zipfile import ZipFile

from docx import Document
from lxml import etree
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches
from pypdf import PdfReader
import pypdfium2 as pdfium

from regression_samples import REVIEW, local_toolbox


def saved(obj):
    stream = BytesIO()
    obj.save(stream)
    return stream.getvalue()


def document():
    doc = Document()
    section = doc.sections[0]
    section.header.paragraphs[0].text = "REPORT HEADER"
    section.footer.paragraphs[0].text = "REPORT FOOTER"
    doc.add_paragraph().add_run("FIRST PAGE").font.name = "MissingTestTypeface"
    doc.add_page_break()
    doc.add_paragraph("SECOND PAGE")
    return saved(doc)


def slides():
    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(10), Inches(7.5)
    blank = deck.slide_layouts[6]
    a, b = [deck.slides.add_slide(blank) for _ in range(2)]
    def box(page, x, y, width, height, color):
        shape = page.shapes.add_shape(MSO_SHAPE.RECTANGLE, *map(Inches, (x, y, width, height)))
        # Exclude the theme's default shadow from the alpha-compositing check.
        shape._element.remove(shape._element.find("{*}style"))
        shape.line.fill.background()
        shape.fill.solid()
        shape.fill.fore_color.rgb = RGBColor(*color)
        return shape

    master = box(a, 1, 1, 5, 4, (0, 0, 255))._element
    master.getparent().remove(master)
    master.find(".//{*}cNvPr").set("id", "801")
    overlay = box(b, 3, 2, 5, 2, (255, 0, 0))
    alpha = OxmlElement("a:alpha")
    alpha.set("val", "50000")
    overlay._element.find(".//{*}solidFill/{*}srgbClr").append(alpha)
    box(b, 9, 6, 2, 1, (0, 255, 0))
    buf = BytesIO()
    with ZipFile(BytesIO(saved(deck))) as src, ZipFile(buf, "w") as dest:
        for name in src.namelist():
            data = src.read(name)
            if name == "ppt/slideMasters/slideMaster1.xml":
                root = etree.fromstring(data)
                root.find(".//{*}spTree").append(master)
                data = etree.tostring(root, encoding="UTF-8")
            dest.writestr(name, data)
    return buf.getvalue()


def workbook():
    book = Workbook()
    for row in range(1, 96):
        book.active.append([str(row) + " data" for _ in range(24)])
    return saved(book)


def check_color(image, x, y, expected):
    pixel = image.convert("RGB").getpixel((int(x * image.width / 10), int(y * image.height / 7.5)))
    assert max(abs(a-b) for a,b in zip(pixel, expected)) <= 8, (pixel, expected)
    return pixel


def main():
    source = "--source" in sys.argv
    out = REVIEW / ("after-p2" if "--p2" in sys.argv else "after") / ("print-source" if source else "print")
    out.mkdir(parents=True, exist_ok=True)
    report = {}
    with local_toolbox(source) as client:
        def render(tool, name, data, target, **kwargs):
            (out / name).write_bytes(data)
            opts = dict(officeEngine="native", audit=True, **kwargs)
            response = client.post("/pdf-tools/" + tool, files=[
                ("files", (name, data)), ("options", (None, json.dumps(opts)))])
            response.raise_for_status()
            if tool == "slide":
                data = b64decode(response.json()["image"])
            else:
                data = response.content
                notes = json.loads(unquote(response.headers["X-PDF-Notes"]))
                assert any("LibreOffice" in note for note in notes)
                report[target] = notes
            (out / target).write_bytes(data)
            return data

        pdf = render("word-pdf", "two-pages.docx", document(), "word.pdf")
        first, second = PdfReader(BytesIO(pdf)).pages
        for page, body in ((first, "FIRST PAGE"), (second, "SECOND PAGE")):
            text = page.extract_text()
            assert all(mark in text for mark in ("REPORT HEADER", body, "REPORT FOOTER")), text
        assert any("MissingTestTypeface" in note for note in report["word.pdf"]), report
        print("Word header, footer, pagination and font warning passed", flush=True)
        deck = slides()
        pdf = render("ppt-pdf", "master.pptx", deck, "slides.pdf")
        proof = render("slide", "master.pptx", deck, "second.png", offset=1)
        with pdfium.PdfDocument(pdf) as doc, Image.open(BytesIO(proof)) as ref:
            assert len(doc) == 2
            for i in range(2):
                page = doc[i]
                bitmap = page.render()
                image = bitmap.to_pil()
                check_color(image, 2, 3, (0, 0, 255))
                if i:
                    for raster, key in ((image, "pdf"), (ref, "proof")):
                        report[key] = [check_color(raster, 4, 3, (128, 0, 127)),
                                       check_color(raster, 7, 3, (255, 127, 127)),
                                       check_color(raster, 9.8, 6.5, (0, 255, 0))]
                image.close()
                bitmap.close()
                page.close()
        print("PPT master, transparency, edge clipping and proof passed", flush=True)
        book = workbook()
        counts = {}
        for mode in ("auto", "width", "single"):
            pdf = render("excel-pdf", "wide.xlsx", book, mode + ".pdf", sheetMode=mode)
            counts[mode] = len(PdfReader(BytesIO(pdf)).pages)
        report["sheet_pages"] = counts
        (out / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")
        assert counts["auto"] > counts["width"] >= counts["single"] == 1, report
        assert any("较小" in note for note in report["single.pdf"]), report
        print("Excel scaling and small print warning passed", counts, flush=True)


if __name__ == "__main__":
    main()
