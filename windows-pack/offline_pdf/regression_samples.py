"""Replay the seven local PDF comparison cases without contacting an external service.

Run python -B -X utf8 windows-pack/offline_pdf/regression_samples.py [--source] [--p2].
The fixture archive is read-only. Results and summaries go to after/{source,exe}/.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
import httpx
from openpyxl import load_workbook
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pypdf import PdfReader


HERE = Path(__file__).resolve().parent
REVIEW = HERE.parents[1] / "qa-a23" / "ppddff-review"
SAMPLES = REVIEW / "离线复测样本.zip"
PROGRAM = HERE.parent / "dist" / "offline_pdf" / "本地PDF工具箱.exe"
OFFICE = {"docx": "pdf-word", "xlsx": "pdf-excel", "pptx": "pdf-ppt"}
OPTIONS = dict(conversionMode="auto", ocr=True, inferTypes=True, mergeTables=False)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


@contextmanager
def local_toolbox(source):
    # The launcher binds its own ephemeral loopback port with a per-launch
    # session. No extraction profile, database, user uploads or model required.
    command = ([sys.executable, "-B", "-X", "utf8", str(HERE / "launcher.py")]
               if source else [str(PROGRAM)])
    with tempfile.TemporaryDirectory(prefix="pdf-regression-") as tmp:
        env = dict(os.environ, TEMP=tmp, TMP=tmp)
        if not source:
            env.update(PATH=os.environ["SYSTEMROOT"] + r"\System32", PYTHONPATH="", PYTHONNOUSERSITE="1")
        with subprocess.Popen(command + ["--no-browser"], env=env, cwd=tmp, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    try:
                        line = pool.submit(proc.stdout.readline).result(timeout=60)
                    except BaseException:
                        proc.terminate()
                        raise
                address = re.search(rb"http://127\.0\.0\.1:\d+", line)
                require(address, "Toolbox failed to announce a local address")
                origin = address[0].decode("ascii")
                with httpx.Client(base_url=origin, trust_env=False, follow_redirects=False, timeout=150) as client:
                    page = client.get("/")
                    page.raise_for_status()
                    token = re.search(r'<meta name="pdf-session" content="([\w-]+)">', page.text)
                    require(token, "Missing local session")
                    client.headers.update({"Origin": origin, "X-PDF-Session": token[1]})
                    try:
                        yield client
                    finally:
                        require(client.post("/quit").status_code == 204, "Local shutdown failed")
                        require(proc.wait(timeout=15) == 0, "Abnormal application exit")
                require(not any(p.is_file() for p in Path(tmp).rglob("*")), "Temporary files remained")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)


def document_info(ext, blob):
    """Read editable page content separately from graphics and presenter notes."""
    stream = BytesIO(blob)
    result = {"pages": [], "pictures": 0}
    if ext == "docx":
        doc = Document(stream)
        pages = [[]]
        for node in doc.element.body:
            if node.tag not in (qn("w:p"), qn("w:tbl")):
                continue
            pages[-1].append("".join(t.text or "" for t in node.iter(qn("w:t"))))
            if node.find(".//" + qn("w:sectPr")) is not None:
                pages.append([])
        result.update(pages=["\n".join(page).strip() for page in pages],
                      pictures=len(doc.inline_shapes), tables=len(doc.tables))
    elif ext == "xlsx":
        book = load_workbook(stream)
        try:
            for sheet in book.worksheets:
                values = [" ".join(str(c) for c in row if c is not None) for row in sheet.values]
                result["pages"].append("\n".join(values).strip())
                result["pictures"] += len(sheet._images)
        finally:
            book.close()
    else:
        result["shapes"] = 0
        for slide in Presentation(stream).slides:
            parts = []
            for shape in slide.shapes:
                if shape.has_table:
                    parts.extend(c.text for row in shape.table.rows for c in row.cells)
                elif shape.has_text_frame and shape.text:
                    parts.append(shape.text)
                result["pictures"] += int(shape.shape_type == MSO_SHAPE_TYPE.PICTURE)
                result["shapes"] += int(shape.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE)
            result["pages"].append("\n".join(parts).strip())
    return result


def pdf_text(blob):
    return [p.extract_text().strip() for p in PdfReader(BytesIO(blob)).pages]


def numbers(blob):
    book = load_workbook(BytesIO(blob))
    try:
        sheet = book.active
        codes = [sheet[f"A{i}"].value for i in (2, 3)]
        amounts = [sheet[f"B{i}"].value for i in (2, 3)]
        percents = [sheet[f"C{i}"].value for i in (2, 3)]
        total = (str(sum(Decimal(str(n)) for n in amounts))
                 if all(type(n) in (int, float) for n in amounts) else None)
        return dict(codes=codes, amounts=amounts, total=total, percents=percents,
                    formats=[sheet[f"C{i}"].number_format for i in (2, 3)])
    finally:
        book.close()


class Suite:
    def __init__(self, archive, client, folder):
        self.archive = archive
        self.client = client
        self.folder = folder
        self.results = {}

    def post(self, action, *files, expect=200, **options):
        response = self.client.post("/pdf-tools/" + action, files=[("files", item) for item in files],
                                    data={"options": json.dumps(options)})
        require(response.status_code == expect, f"{action} HTTP {response.status_code}, expected {expect}")
        if expect == 200:
            require(response.headers.get("content-disposition", "").startswith("attachment"),
                    f"{action} response lacks attachment header")
        return response.content

    def write(self, relative, blob):
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob)

    def convert(self, stem, ext, data=None):
        name = stem + ".pdf"
        if data is None:
            data = self.archive.read(name)
        blob = self.post(OFFICE[ext], (Path(name).name, data), **OPTIONS)
        target = stem + "." + ext
        self.write(target, blob)
        info = document_info(ext, blob)
        before = (document_info(ext, self.archive.read(target)) if target in self.archive.namelist() else None)
        self.results[target] = {"before": before, "after": info}
        return info, blob

    def visible(self):
        source = ("source.pdf", self.archive.read("01/source.pdf"))
        for name, action, options, labels in (
            ("left", "crop", dict(cropBox=[0, 0, .5, 1]), ["LEFT_123"]),
            ("split", "tile", dict(cutsX=[.5], cutsY=[]), ["LEFT_123", "RIGHT_789"]),
        ):
            stem = "01/" + name
            pdf = self.post(action, source, **options)
            self.write(stem + ".pdf", pdf)
            require(len(pdf_text(pdf)) == len(labels), stem + " wrong PDF page count")
            for ext in OFFICE:
                result, _ = self.convert(stem, ext, pdf)
                require([s.strip() for s in result["pages"]] == labels, f"{stem}.{ext} hidden or missing text")

    def mixed_scan(self):
        for stem in ("02/scan", "02/numbered"):
            for ext in OFFICE:
                result, _ = self.convert(stem, ext)
                require(len(result["pages"]) == 1, stem + " wrong page count")
                text = "".join(result["pages"][0].split())
                for label in ("1234.50", "202612"):
                    require(text.count(label) == 1, f"{stem}.{ext} missing or repeated {label}")
                if stem.endswith("numbered"):
                    require(text.replace("1234.50", "").replace("202612", "").count("1") == 1,
                            f"{stem}.{ext} wrong page number count")

    def blank(self):
        for ext in OFFICE:
            result, _ = self.convert("03/blank-middle", ext)
            require(result["pages"] == ["Section 1", "", "Section 3"], f"{ext} lost blank or body text")

    def layout(self):
        columns, _ = self.convert("04/columns", "docx")
        lines = [f"Example text in the {side} column, line {n}" for side in ("left", "right") for n in (1, 2, 3)]
        require(not columns["tables"] and " ".join(" ".join(columns["pages"]).split()) == " ".join(lines),
                "Incorrect reading order or spurious table")
        for ext in OFFICE:
            result, blob = self.convert("04/chart", ext)
            require("Quarterly totals" in result["pages"][0], f"{ext} missing editable chart title")
            require(result["pictures"] or result.get("shapes", 0) >= 3, f"{ext} missing chart")
            if result["pictures"]:
                with ZipFile(BytesIO(blob)) as package:
                    media = [n for n in package.namelist() if "/media/" in n and not n.endswith("/")]
                    ink = False
                    for path in media:
                        with Image.open(BytesIO(package.read(path))) as image:
                            if min(image.size) > 10 and image.convert("L").getextrema()[0] < 225:
                                ink = True
                    require(ink, f"{ext} blank chart placeholder")

    def types(self):
        stem = "05/numbers"
        _, blob = self.convert(stem, "xlsx")
        values = numbers(blob)
        self.results["05/values"] = {"before": numbers(self.archive.read(stem + ".xlsx")), "after": values}
        require(values["codes"] == ["00123", "00124"], "Leading zero lost")
        require(values["amounts"] == [1234.50, 89.42] and values["total"] == "1323.92", "Amounts incorrect")
        require(values["percents"] == [.23, .18] and all("%" in f for f in values["formats"]),
                "Percent values or formatting incorrect")

    def batch(self):
        files = [(name, self.archive.read("06/" + name))
                 for name in ("three-pages.pdf", "another-three.pdf", "one-page.pdf")]
        expected = [[f"File {letter} / Page {n}" for n in (1, 3)] for letter in ("A", "B")]
        grouped = self.post("delete", *files[:2], pages="2")
        self.write("06/selected-both.zip", grouped)
        with ZipFile(BytesIO(grouped)) as bundle:
            output = [pdf_text(bundle.read(n)) for n in bundle.namelist()]
        require(output == expected, "Explicit batch selection removed the wrong pages")
        # Independently submitted tasks must still yield both valid documents
        # even if an intermediate request has an invalid range.
        individual = []
        for i in (0, 2, 1):
            name, data = files[i]
            response = self.post("delete", (name, data), pages="2", expect=422 if i == 2 else 200)
            if i == 2:
                require("页码" in json.loads(response)["detail"], "Expected a page range error")
            else:
                self.write("06/" + name, response)
                individual.append(pdf_text(response))
        require(individual == expected, "One invalid request blocked a valid independent job")
        self.results["06/selection"] = dict(batch=output, independent=individual, invalid=422)

    def raster(self):
        source = ("small-14.pdf", self.archive.read("07/small-14.pdf"))
        for count, selected in ((13, "1-13"), (14, "")):
            blob = self.post("pdf-image", source, pages=selected, dpi=300, format="jpeg")
            name = f"07/{count}-pages.zip"
            self.write(name, blob)
            with ZipFile(BytesIO(blob)) as bundle:
                require(len(bundle.namelist()) == count, f"Expected {count} JPEGs")
                for index, member in enumerate(bundle.namelist(), 1):
                    require(f"第{index}页" in member, "Missing or reordered page")
                    with Image.open(BytesIO(bundle.read(member))) as image:
                        require(image.format == "JPEG" and image.size == (2481, 3508)
                                and image.info.get("dpi") == (300, 300), "Wrong bitmap size or resolution")
                        image.verify()
            self.results[name] = dict(pages=count, dpi=300, dimensions=[2481, 3508])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="store_true", help="use the Python launcher instead of the built EXE")
    parser.add_argument("--p2", action="store_true", help="save under after-p2 to preserve the earlier run")
    args = parser.parse_args()
    source = args.source
    mode = "source" if source else "exe"
    folder = REVIEW / ("after-p2" if args.p2 else "after") / mode
    folder.mkdir(parents=True, exist_ok=True)
    cases = {}
    with ZipFile(SAMPLES) as archive, local_toolbox(source) as client:
        suite = Suite(archive, client, folder)
        for i, case in enumerate((suite.visible, suite.mixed_scan, suite.blank, suite.layout,
                                  suite.types, suite.batch, suite.raster), 1):
            try:
                case()
                cases[f"{i:02}"] = "PASS"
            except Exception as exc:
                cases[f"{i:02}"] = f"FAIL {type(exc).__name__} {str(exc)[:180]}"
            print(f"{i:02} {case.__name__} {cases[f'{i:02}']}", flush=True)
    report = dict(mode=mode, fixtures_sha256=sha256(SAMPLES.read_bytes()).hexdigest(), options=OPTIONS,
                  cases=cases, results=suite.results)
    summary = folder / "summary.json"
    summary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(summary, flush=True)
    require(all(value == "PASS" for value in cases.values()), "Regression failures, see summary.json")


if __name__ == "__main__":
    main()
