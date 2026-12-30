"""Exercise the standalone executable with generated documents and no external service."""
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import unquote
from zipfile import ZipFile

from docx import Document
import httpx
from openpyxl import load_workbook
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas


ROOT = Path(__file__).resolve().parent
PROGRAM = ROOT.parent / "dist" / "offline_pdf" / "本地PDF工具箱.exe"
SAMPLES = ROOT.parent / "build" / "offline-samples"


def sample():
    stream = BytesIO()
    pdf = Canvas(stream, pagesize=(400, 600))
    for page in range(1, 4):
        pdf.drawString(60, 495, f"Source {page}")
        pdf.showPage()
    pdf.save()
    return "合同.pdf", stream.getvalue()


def scan():
    stream = BytesIO()
    font = ImageFont.truetype(str(Path(os.environ["WINDIR"]) / "Fonts" / "msyh.ttc"), 46)
    with Image.new("RGB", (620, 150), "white") as page:
        ImageDraw.Draw(page).text((35, 36), "发票收款 123.45", fill="black", font=font)
        page.save(stream, "PNG")
    return "发票.png", stream.getvalue()


def slide_text(slide):
    # Look at real text frames. A screenshot of the page must fail this check.
    return "".join(shape.text for shape in slide.shapes if shape.has_text_frame)


def check_native_office(post, xlsx):
    def native(action, file, **options):
        pdf = PdfReader(BytesIO(post(action, file, officeEngine="native", audit=True, **options)))
        assert len(pdf.pages) > 0, file[0]
        assert "LibreOffice" in (pdf.metadata.producer or ""), file[0]
        return pdf.pages

    sheet = native("excel-pdf", ("数据.xlsx", xlsx), orientation="landscape", sheetMode="single")
    assert len(sheet) == 1 and sheet[0].mediabox.width > sheet[0].mediabox.height
    assert "Source2" in "".join(sheet[0].extract_text().split())
    print("Native XLSX to single landscape PDF OK", flush=True)
    for suffix, action in ((".doc", "word-pdf"), (".xls", "excel-pdf"), (".ppt", "ppt-pdf")):
        sample = next((p for p in sorted(SAMPLES.glob("*" + suffix))
                       if p.is_file() and not p.name.startswith("~$")), None)
        if sample is None:
            print(f"Optional {suffix} test skipped (no fixture)", flush=True)
            continue
        converted = native(action, (sample.name, sample.read_bytes()))
        assert any(p.get_contents() is not None for p in converted), sample.name
        print(f"Native {suffix} to PDF OK ({len(converted)} pages)", flush=True)


def check(client, origin):
    page = client.get("/")
    page.raise_for_status()
    assert "connect-src 'self'" in page.text
    assert "no-store" in page.headers["cache-control"]
    assert 'src="http' not in page.text and 'href="http' not in page.text
    assert client.get("/", headers={"Host": "other.invalid"}).status_code == 403
    assert client.get("/llm/config/status").status_code == 404
    assert client.post("/quit", headers={"Origin": origin}).status_code == 403
    session = re.search(r'<meta name="pdf-session" content="([\w-]+)">', page.text)[1]
    client.headers.update({"Origin": origin, "X-PDF-Session": session})
    assert client.post("/quit", headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.post("/pdf-tools/rotate", headers={"X-PDF-Session": "wrong"}).status_code == 403
    assert client.post("/pdf-tools/rotate", content=b"invalid").status_code == 415
    for invalid in ({"Origin": "https://other.invalid"}, {"X-PDF-Session": "wrong"}):
        assert client.post("/pdf-tools/capabilities", files={"options": (None, "{}")},
                           headers=invalid).status_code == 403
    assert client.post("/pdf-tools/capabilities", json={}).status_code == 415
    done = set()

    def post(action, *files, **opts):
        parts = [("files", f) for f in files]
        parts.append(("options", (None, json.dumps(opts))))
        response = client.post("/pdf-tools/" + action, files=parts)
        if response.status_code != 200:
            raise AssertionError(f"{action} HTTP {response.status_code} {response.text[:160]}")
        assert "no-store" in response.headers["cache-control"]
        if action in {"preview", "blanks", "capabilities", "inspect", "pictures", "slide"}:
            assert "application/json" in response.headers["content-type"]
            assert "content-disposition" not in response.headers
        else:
            assert response.headers["content-disposition"].startswith("attachment")
            assert "sandbox" in response.headers["content-security-policy"]
            if opts.get("audit"):
                notes = json.loads(unquote(response.headers["X-PDF-Notes"]))
                assert isinstance(notes, list) and any("LibreOffice" in note for note in notes), notes
            done.add(action)
        return response.content

    def pages(raw):
        return PdfReader(BytesIO(raw)).pages

    capabilities = json.loads(post("capabilities"))
    assert capabilities["native"] is True and capabilities["ocr"] == "RapidOCR", capabilities
    print("Local LibreOffice and RapidOCR capabilities and session checks OK", flush=True)
    src = sample()
    assert len(json.loads(post("preview", src))["thumbnails"]) == 3
    detail = json.loads(post("preview", src, offset=1, detail=True))
    assert (detail["offset"], detail["total"], detail["sizes"]) == (1, 3, [[400, 600]])
    assert len(detail["thumbnails"]) == 1
    with Image.open(BytesIO(b64decode(detail["thumbnails"][0], validate=True))) as preview:
        assert preview.format == "JPEG" and preview.size == (900, 1350)
        preview.verify()
    assert len(post("compress", src)) <= len(src[1])
    assert len(pages(post("merge", src, src))) == 6
    assert len(pages(post("nup", src))) == 1
    with ZipFile(BytesIO(post("split", src, every=2))) as split:
        assert [len(pages(split.read(file))) for file in split.namelist()] == [2, 1]
    assert len(pages(post("tile", src, rows=2, cols=1))) == 6
    tiled = pages(post("tile", src, pages="1-2", cutsX=[.25],
                       pageEdits={"2": {"cutsX": [], "cutsY": [.5]}}))
    assert [(p.cropbox.width, p.cropbox.height) for p in tiled] == [
        (100, 600), (300, 600), (400, 300), (400, 300)]
    edited = pages(post("organize", src, order=[3, 1], rotations=[0, 90]))
    assert [p.extract_text().strip() for p in edited] == ["Source 3", "Source 1"]
    assert [p.rotation for p in edited] == [0, 90]
    assert pages(post("insert", src, src, after=1))[1].extract_text().strip() == "Source 1"
    inserted = pages(post("insert", src, src, after=1, insertPages="3"))
    assert len(inserted) == 4 and inserted[1].extract_text().strip() == "Source 3"
    blank = post("blank", src, after=1)
    assert not pages(blank)[1].extract_text()
    assert json.loads(post("blanks", ("含空白页.pdf", blank))) == {"total": 4, "pages": [2]}
    assert pages(post("rotate", src, angle=180))[0].rotation == 180
    assert len(pages(post("delete", src, pages="1"))) == 2
    assert len(pages(post("extract", src, pages="2"))) == 1
    with ZipFile(BytesIO(post("extract", src, pages="3,1", separate=True))) as extracted:
        assert [pages(extracted.read(f))[0].extract_text().strip() for f in extracted.namelist()] == [
            "Source 3", "Source 1"]
    assert pages(post("crop", src, left=3))[0].cropbox.width < 400
    cropped = pages(post("crop", src, pages="1-2", cropBox=[0, 0, .75, 1],
                         pageEdits={"2": {"cropBox": [.25, .25, 1, .75]}}))
    assert [tuple(p.cropbox) for p in cropped] == [
        (0, 0, 300, 600), (100, 150, 400, 450), (0, 0, 400, 600)]
    assert round(pages(post("width", src, width=210))[0].mediabox.width) == 595
    assert len(pages(post("invoice", src))) == 2
    print("14 page tools, detailed preview, per-page edits and blank detection OK", flush=True)
    for action, mark in (("stamp", "已审核"), ("watermark", "内部资料"), ("numbers", "第1页")):
        marked = post(action, src, text="第{page}页" if action == "numbers" else mark)
        assert mark in pages(marked)[0].extract_text()
    numbered = pages(post("numbers", src, text="N{page}/{total}", numberLayout="spread",
                          digits=3, cover=True, position="br"))
    assert numbered[0].extract_text().strip() == "Source 1"
    for i in range(1, 5):
        assert f"N{i:03}/4" in numbered[(i + 1) // 2].extract_text()
    with Image.open(BytesIO(post("pdf-image", src, pages="1", dpi=72))) as png:
        assert png.size == (400, 600)
    scanned = ("扫描页.pdf", post("image-pdf", scan()))
    info = json.loads(post("inspect", scanned, estimateOCR=True))
    assert info["total"] == 1 and info["possibleScans"] == [1]
    assert [round(v) for v in info["sizes"][0]] == [842, 595]
    pictures = json.loads(post("pictures", scanned))
    [item] = pictures["items"]
    assert not pictures["more"] and (item["page"], item["number"]) == (1, 1)
    assert (item["width"], item["height"]) == (620, 150)
    with Image.open(BytesIO(b64decode(item["thumb"], validate=True))) as thumb:
        assert thumb.format == "JPEG" and 225 <= thumb.width <= 230 and 54 <= thumb.height <= 57
        thumb.verify()
    print("Scan dimensions, OCR estimate and embedded picture thumbnail OK", flush=True)
    with Image.open(BytesIO(post("images", scanned))) as png:
        assert png.size == (620, 150)
    password = "离线测试-123"
    enc = ("加密.pdf", post("encrypt", src, newPassword=password))
    assert PdfReader(BytesIO(enc[1])).is_encrypted
    assert len(pages(post("unlock", enc, password=password))) == 3
    print("6 marks and image tools, 2 password tools OK", flush=True)
    docx = post("pdf-word", src, pages="3")
    assert any("Source 3" in p.text for p in Document(BytesIO(docx)).paragraphs)
    assert "Source 3" in pages(post("word-pdf", ("文字.docx", docx)))[0].extract_text()
    xlsx = post("pdf-excel", src, pages="2")
    assert "Source 2" in load_workbook(BytesIO(xlsx)).active["A1"].value
    assert "Source 2" in pages(post("excel-pdf", ("数据.xlsx", xlsx)))[0].extract_text()
    pptx = post("pdf-ppt", src, pages="1-2")
    assert len(Presentation(BytesIO(pptx)).slides) == 2
    second = json.loads(post("slide", ("slides.pptx", pptx), offset=1))
    assert second["total"] == 2 and second["offset"] == 1 and b64decode(second["image"]).startswith(b"\x89PNG")
    assert len(pages(post("ppt-pdf", ("简报.pptx", pptx)))) == 2
    editable = Presentation(BytesIO(post("pdf-ppt", src, pages="3,1", editable=True)))
    assert [slide_text(slide) for slide in editable.slides] == ["Source 3", "Source 1"]
    check_native_office(post, xlsx)
    assert len(done) == 28
    print("6 Office conversions OK, 28/28 tools passed", flush=True)
    word = Document(BytesIO(post("pdf-word", scanned, ocr=True)))
    book = load_workbook(BytesIO(post("pdf-excel", scanned, ocr=True)))
    slides = Presentation(BytesIO(post("pdf-ppt", scanned, editable=True, ocr=True))).slides
    assert len(slides) == 1
    for text in ("".join(p.text for p in word.paragraphs), str(book.active["A1"].value), slide_text(slides[0])):
        assert "发票收款123.45" in text.replace(" ", ""), text
    print("Chinese scan to editable DOCX, XLSX and PPTX OK", flush=True)


def main():
    source = "--source" in sys.argv
    command = [sys.executable, "-B", "-X", "utf8", str(ROOT / "launcher.py")] if source else [str(PROGRAM)]
    with tempfile.TemporaryDirectory(prefix="pdf-offline-") as work:
        env = {**os.environ, "TMP": work, "TEMP": work}
        if not source:
            # Exclude the development Python, OCR executables and user-installed modules.
            env.update(PATH=os.environ["SYSTEMROOT"] + r"\System32", PYTHONPATH="", PYTHONNOUSERSITE="1")
        proc = subprocess.Popen(command + ["--no-browser"], cwd=work, env=env, stdout=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                line = pool.submit(proc.stdout.readline)
                try:
                    address = re.search(rb"http://127\.0\.0\.1:\d+", line.result(timeout=60))
                    if not address:
                        raise RuntimeError("Standalone PDF service did not start")
                except BaseException:
                    proc.terminate()
                    raise
            origin = address[0].decode()
            with httpx.Client(base_url=origin, trust_env=False, timeout=90) as client:
                try:
                    check(client, origin)
                finally:
                    if "X-PDF-Session" in client.headers:
                        assert client.post("/quit").status_code == 204
            assert proc.wait(timeout=12) == 0
            assert not [p for p in Path(work).rglob("*") if p.is_file()]
            print("Shutdown and temporary file cleanup OK")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            proc.stdout.close()


if __name__ == "__main__":
    main()
