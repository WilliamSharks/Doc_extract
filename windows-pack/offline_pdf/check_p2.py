"""Verify P2 outputs in the packaged application with local, synthetic inputs."""
from base64 import b64decode
from io import BytesIO
import json
from math import ceil
from urllib.parse import unquote
from zipfile import ZipFile

from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from regression_samples import REVIEW, local_toolbox


def sample(count, label, mixed=False):
    buf = BytesIO()
    c = Canvas(buf)
    for i in range(count):
        c.setPageSize((360, 270) if mixed and i == 1 else (260, 350))
        c.setFillColorRGB(.03, .28, .44)
        c.rect(20, 180, 200, 70, fill=1, stroke=0)
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica", 24)
        c.drawString(35, 208, f"{label} / {i + 1}")
        c.showPage()
    c.save()
    return label + ".pdf", buf.getvalue()


def raster(color):
    buf = BytesIO()
    with Image.new("RGB", (180, 90), color) as im:
        im.paste("white", (20, 20, 38, 70))
        im.save(buf, "PNG")
    return color + ".png", buf.getvalue()


def pages(raw):
    return PdfReader(BytesIO(raw)).pages


def main():
    dest = REVIEW / "after-p2" / "special"
    dest.mkdir(parents=True, exist_ok=True)
    report = {}
    a, b = sample(3, "A", True), sample(16, "B")
    assets = [raster("red"), raster("teal")]
    for name, data in (a, b, *assets):
        (dest / name).write_bytes(data)
    with local_toolbox(False) as client:
        def post(action, files, out="", **opts):
            parts = [("files", item) for item in files] + [("options", (None, json.dumps(opts)))]
            response = client.post("/pdf-tools/" + action, files=parts)
            assert response.status_code == 200, (action, response.status_code, response.content[:140])
            if not out:
                return response.json()
            (dest / out).write_bytes(response.content)
            if action == "compress":
                report["compress"] = json.loads(unquote(response.headers["X-PDF-Notes"]))
            return response.content

        result = post("compress", [a], "compressed.pdf", level="balanced")
        assert len(result) <= len(a[1]) and report["compress"]
        for file in (a, ("compressed.pdf", result)):
            zoom = post("preview", [file], detail=True, compare=True, zoom=4, focusX=.28, focusY=.39)
            with Image.open(BytesIO(b64decode(zoom["thumbnails"][0]))) as img:
                assert img.format == "PNG" and max(img.size) == 1350
        merged = pages(post("merge", [a,b], "merged.pdf"))
        assert len(merged) == 19 and "B / 1" in merged[3].extract_text()
        report["merge"] = [[1,3],[4,19]]
        for act, opts, expected in (("split", {"groups":"1-2,3"}, [2,1]),
                                    ("extract", {"pages":"3,1-2","separate":True}, [1,1,1])):
            zipped = post(act, [a], act+".zip", **opts)
            with ZipFile(BytesIO(zipped)) as z:
                names = z.namelist()
                assert [len(pages(z.read(n))) for n in names] == expected
                if act == "extract":
                    for n, num in zip(names, (3,1,2), strict=True):
                        assert f"第{num}页" in n and f"A / {num}" in pages(z.read(n))[0].extract_text()
                report[act] = names
        for mode, expected in (("previous", (260,350)),("next", (360,270)),("a4", (842,595))):
            page = pages(post("blank",[a],"blank-"+mode+".pdf",after=1,
                              blankPaper=mode,orientation="landscape"))[1]
            size = tuple(round(v) for v in (page.mediabox.width, page.mediabox.height))
            assert size == expected
            report["blank-"+mode] = size
        for image in assets:
            assert post("image-proof",[image])["width"] == 180
        bound = pages(post("image-pdf",assets,"photos.pdf",paper="a4",orientation="portrait",
                           rotations=[90,0],margin=12))
        assert len(bound) == 2 and all(p.mediabox.height > p.mediabox.width for p in bound)
        report["image-pdf"] = len(bound)
        for action, source, opts in (
                ("stamp",[a,*assets],dict(stamps=[dict(text="CHECK",position="mc"),dict(imageIndex=0,x=.25,y=.7),
                                                  dict(imageIndex=1,x=.75,y=.7)])),
                ("numbers",[a],dict(pages="2-3", numberLayout="duplex")),
                ("watermark",[a],dict(text="LOCAL",position="tl",evenPosition="br")),
                ("watermark",[a],dict(text="TILE",tile=True,tileGapX=18,tileGapY=20))):
            key = "tile-watermark" if opts.get("tile") else action
            data = post(action,source,key+".pdf",**opts)
            for index in (1,2):
                proof = post("preview",source,mark=action,offset=index,**opts)
                out = post("preview",[("out.pdf",data)],detail=True,offset=index)
                assert proof["thumbnails"] == out["thumbnails"], key
            report[key] = "PASS"
        print("Compression, merge, split, extract, blank sizes, image binding and marks passed", flush=True)
        for action, files, opts, label in [
            ("nup",[b],{"layout":"long-v"},"strip"),
            ("nup",[b],{"rows":3,"cols":2,"paper":"a4"},"grid"),
            *(("invoice",[a,b],dict(rows=r,cols=c,paper="a4",orientation=d,dashed=True),f"{d}-{r}x{c}")
              for d in ("portrait","landscape") for r,c in (
                  [(2,1),(2,2),(4,2),(3,3),(3,2),(4,3)] if d=="portrait" else
                  [(1,2),(2,2),(2,4),(3,3),(2,3),(3,4)]))
        ]:
            preview = post("layout-proof",files,proofTool=action,**opts)
            data = post(action,files,label+".pdf",**opts)
            count = len(pages(data))
            assert count == preview["total"]
            assert [entry["number"] for entry in preview["sheets"]] == sorted({1,count})
            if action == "invoice":
                slots = opts["rows"]*opts["cols"]
                assert count == ceil(19/slots) and preview["sheets"][-1]["empty"] == slots*count-19
                first = pages(data)[0].mediabox
                assert (first.width > first.height) == (opts["orientation"] == "landscape")
            for entry in preview["sheets"]:
                proof = post("preview",[("out.pdf",data)],detail=True,offset=entry["number"]-1)
                assert entry["image"] == proof["thumbnails"][0]
            report[label] = {"pages":count,"empty":preview["sheets"][-1]["empty"]}
        print("Both imposition modes and 12 A4 presets matched actual first and last outputs", flush=True)
    (dest / "summary.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),"utf8")


if __name__ == "__main__":
    main()
