"""In-process HTTP coverage of the PDF toolbox with disposable, offline fixtures."""

from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import unquote
from zipfile import ZipFile

from docx import Document
from PIL import Image
from pypdf import PasswordType, PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from tests.test_pdf_marks import document, picture
from backend import pdf_tools


class PdfToolsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.client = self.enterContext(api_client(self.app, base_url="http://127.0.0.1:8000",
                                                   client=("127.0.0.1", 12345)))
        self.source = document(2)

    def post(self, action, *files, expected=200, headers=None, **options):
        parts = [("files", file) for file in files]
        parts.append(("options", (None, json.dumps(options))))
        response = self.client.post(
            "/pdf-tools/" + action,
            files=parts, headers=headers,
        )
        self.assertEqual(response.status_code, expected, response.content[:180])
        self.assertIn("no-store", response.headers["cache-control"])
        if expected == 200 and action in {"preview", "blanks", "progress", "cancel", "inspect", "pictures",
                                          "capabilities", "image-proof", "layout-proof"}:
            self.assertIn("application/json", response.headers["content-type"])
            self.assertNotIn("content-disposition", response.headers)
        elif expected == 200:
            self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))
            self.assertIn("sandbox", response.headers["content-security-policy"])
        return response

    def test_authenticated_toolbox_serves_local_page(self):
        response = self.client.get("/pdf-tools")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual(response.content, (pdf_tools.PROJECT_ROOT / "pdf-tools.html").read_bytes())
        self.assertIn("PDF", response.text)

    def test_toolbox_and_upload_require_authentication(self):
        with api_client(self.app, authenticated=False) as anonymous:
            self.assertEqual(anonymous.get("/pdf-tools").status_code, 401)
            for action in ("rotate", "preview", "blanks", "unlock", "progress", "cancel", "inspect", "pictures",
                           "capabilities", "image-proof", "layout-proof"):
                res = anonymous.post("/pdf-tools/" + action, files=[("files", self.source)],
                                     headers={"X-PDF-Job": "a" * 32})
                self.assertEqual(res.status_code, 401)

    def test_inspection_preserves_scope_and_only_returns_local_information(self):
        components = self.post("capabilities").json()
        self.assertEqual(set(components), {"native", "ocr", "fonts", "upload", "batch"})
        self.assertNotIn(":/", json.dumps(components))
        summary = self.post("inspect", self.source, estimateOCR=True).json()
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["sizes"], [[400, 600], [400, 600]])
        pdf = self.post("image-pdf", picture(), picture()).content
        rows = self.post("pictures", ("picture.pdf", pdf), pages="2").json()
        [row] = rows["items"]
        self.assertEqual((row["page"], row["width"], row["height"]), (2, 80, 40))
        self.assertTrue(b64decode(row["thumb"]).startswith(b"\xff\xd8"))
        self.assertTrue(self.post("images", ("img.pdf", pdf), dedup=True).content.startswith(b"\x89PNG"))
        chosen = self.post("images", ("img.pdf", pdf), skipImages="1.1")
        self.assertIn("第2页", unquote(chosen.headers["content-disposition"]))
        self.post("images", ("img.pdf", pdf), skipImages="1.x", expected=400)
        self.post("pictures", self.source, offset=-1, expected=422)
        self.post("inspect", self.source, self.source, expected=400)

    def test_compression_notes_and_lossless_zoom(self):
        from tests.test_pdf_marks import blank_document
        from reportlab.pdfgen.canvas import Canvas
        raw = BytesIO()
        canvas = Canvas(raw, pagesize=(300, 500))
        canvas.setFillColorRGB(1,0,0)
        canvas.rect(0, 250, 300, 250, stroke=0, fill=1)
        canvas.showPage()
        canvas.save()
        for zoom in (1,2,4,8):
            for center, expected in ((0, (255,0,0)),(1, (255,255,255))):
                response = self.post("preview", ("color.pdf", raw.getvalue()), detail=True,
                                     compare=True, zoom=zoom, focusX=center, focusY=center).json()
                with Image.open(BytesIO(b64decode(response["thumbnails"][0]))) as img:
                    self.assertEqual(img.format, "PNG")
                    self.assertEqual(img.size, (810,1350))
                    self.assertEqual(img.getpixel((400, 200 if not center else 1100)), expected)
        for opts in ({"zoom":0},{"zoom":True},{"focusX":-1},{"focusY":1.01},{"zoom":64}):
            self.post("preview",self.source,detail=True,compare=True,expected=422,**opts)
        src = blank_document(1)
        for level in ("lossless","balanced","strong"):
            response = self.post("compress",src,level=level)
            self.assertEqual(response.content,src[1])
            notes = json.loads(unquote(response.headers["X-PDF-Notes"]))
            self.assertIn("未减小",notes[0])
            self.assertIn("无损模式" if level=="lossless" else "未找到",notes[0])

    def test_layout_proof_and_multiple_stamp_assets(self):
        result = self.post("layout-proof",self.source,self.source,proofTool="invoice",rows=2,cols=1).json()
        self.assertEqual([x["number"] for x in result["sheets"]],[1,2])
        self.post("layout-proof",self.source,proofTool="merge",expected=422)
        assets=[picture(),picture(color=(0,0,200,255))]
        layers=[{"imageIndex":0,"x":.15,"y":.4},{"text":"OK","position":"mc"},
                {"imageIndex":1,"x":.85,"y":.7,"markEdits":{"2":{"x":.6,"y":.65}}}]
        output=self.post("stamp",self.source,*assets,stamps=layers)
        preview=self.post("preview",self.source,*assets,stamps=layers,mark="stamp",offset=1).json()
        self.assertEqual(preview,self.post("preview",("result.pdf",output.content),detail=True,offset=1).json())
        for invalid in ([],[{}]*9,[{"imageIndex":True}],[{"stamps":[{}]}],[{"password":"x"}],
                        [{"markEdits":{"3":{"bad":2}}}]):
            self.post("stamp",self.source,stamps=invalid,expected=400)
        self.post("preview",self.source,self.source,*assets,mark="stamp",stamps=layers,expected=400)
        self.post("stamp",self.source,*assets,stamps=[{"imageIndex":0}],expected=422)

    def test_per_document_insertion_plan_and_limited_edits(self):
        data = self.post("insert", self.source, self.source, self.source,
                         insertPlan=[dict(after=2, pages="1"),dict(after=0,pages="2")]).content
        self.assertEqual([p.extract_text().strip() for p in PdfReader(BytesIO(data)).pages],
                         ["Source 2","Source 1","Source 2","Source 1"])
        self.post("insert", self.source, self.source, insertPlan=[dict(after=0,path="file")], expected=400)
        self.post("stamp", self.source, markEdits={"1":{"x":0,"width":-1}}, expected=400)
        edits={"2":{"x":.8,"y":.7,"size":35}}
        rendered = self.post("stamp", self.source, markEdits=edits).content
        proof = self.post("preview", self.source, mark="stamp", markEdits=edits, offset=1).json()
        self.assertEqual(proof,self.post("preview", ("proof.pdf", rendered),detail=True,offset=1).json())

    def test_conversion_reports_are_scoped_to_one_request(self):
        word = self.post("pdf-word", self.source).content
        reply = self.post("word-pdf", ("receipt.docx", word), officeEngine="simple", audit=True)
        notes = json.loads(unquote(reply.headers["X-PDF-Notes"]))
        self.assertIn("内置简化排版", notes[0])
        self.assertTrue(any("字体" in message for message in notes), notes)
        self.assertNotIn("X-PDF-Notes", self.post("rotate", self.source, angle=90).headers)
        xlsx = self.post("pdf-excel", self.source).content
        book = self.post("excel-pdf", ("book.xlsx", xlsx), officeEngine="simple", audit=True)
        notes = json.loads(unquote(book.headers["X-PDF-Notes"]))
        self.assertTrue(any("字号" in message for message in notes), notes)

    def test_remote_token_keeps_model_access_but_cannot_process_pdf_tools(self):
        with api_client(self.app, base_url="http://127.0.0.1:8000", client=("192.0.2.8", 3456)) as remote:
            self.assertEqual(remote.get("/llm/config/status").status_code, 200)
            self.assertEqual(remote.get("/pdf-tools").status_code, 403)
            self.assertEqual(remote.post("/pdf-tools/rotate", files={"files": self.source}).status_code, 403)
        for headers in ({"Host": "remote.invalid"}, {"Origin": "https://remote.invalid"},
                        {"X-Forwarded-For": "192.0.2.8"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.get("/pdf-tools", headers=headers).status_code, 403)

    def test_offline_tool_preserves_saved_cloud_provider_and_never_submits_extraction(self):
        from backend import local_config
        from backend.embedded import excel_backend
        from backend.llm_gateway import model_kwargs_from_engine

        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        settings = root / "model.json"
        self.enterContext(patch.object(local_config, "CONFIG_PATH", settings))
        self.enterContext(patch.dict(os.environ, HISTORY_FILE_DIR=str(root / "history")))
        local_config.save_provider(dict(provider="kimi", provider_type="cloud", model="fixture-model",
                                        base_url="https://api.moonshot.cn/v1", api_key="unused-fixture"))
        original = settings.read_bytes()
        calls = []

        def observe_submission(task_id, path, engine, requirement, template):
            config = model_kwargs_from_engine(engine)
            calls.append((config["provider"], config["model"]))

        with patch.object(excel_backend, "excel_background_parse_task", observe_submission):
            self.post("rotate", self.source, angle=90)
            self.assertEqual(calls, [])
            self.assertEqual(settings.read_bytes(), original)
            response = self.client.post("/llm/parse/batch", data={"provider": "kimi"},
                                        files={"files": ("source.txt", b"sample")})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [("kimi", "fixture-model")])
        self.assertEqual(settings.read_bytes(), original)

    def test_upload_count_format_size_and_options(self):
        for action, files, status in (
            ("unknown", [self.source], 404),
            ("organize", [self.source] * 2, 400),
            ("preview", [self.source] * 2, 400),
            ("blanks", [self.source] * 2, 400),
            ("merge", [self.source], 400),
            ("insert", [self.source], 400),
            ("numbers", [("空.pdf", b"")], 413),
            ("word-pdf", [("伪装.docx", self.source[1])], 415),
            ("word-pdf", [("伪装.doc", self.source[1])], 415),
            ("excel-pdf", [("伪装.xls", self.source[1])], 415),
            ("ppt-pdf", [("伪装.ppt", self.source[1])], 415),
            ("rotate", [("伪装.pdf", b"not a PDF")], 415),
            ("image-pdf", [self.source], 415),
            ("stamp", [picture(), self.source], 415),
        ):
            with self.subTest(action=action, status=status):
                self.post(action, *files, expected=status)
        with patch.dict(os.environ, A23_MAX_BATCH_FILES="2"):
            self.post("rotate", *([self.source] * 3), expected=400)
        with patch.dict(os.environ, A23_MAX_UPLOAD_BYTES="128"):
            self.post("rotate", self.source, expected=413)
        with patch.object(pdf_tools, "MAX_INPUT", len(self.source[1]) + 1):
            self.post("merge", self.source, self.source, expected=413)
        self.post("organize", self.source, order=[1, True], expected=400)
        self.post("numbers", self.source, pages="3", expected=422)
        self.post("encrypt", self.source, newPassword="", expected=400)
        self.post("encrypt", self.source, newPassword="甲" * 43, expected=400)

    def test_busy_worker_and_output_limit_do_not_leave_partial_results(self):
        slot = threading.BoundedSemaphore(1)
        with patch.object(pdf_tools, "_slots", slot):
            with slot:
                self.post("rotate", self.source, expected=429)
            with patch.object(pdf_tools, "MAX_OUTPUT", 1):
                rejected = self.post("rotate", self.source, expected=413)
                self.assertNotIn("content-disposition", rejected.headers)
            self.post("rotate", self.source)

    def test_streamed_archives_keep_sizes_offsets_and_local_headers_for_preview(self):
        data = b"%PDF-test" + bytes(pdf_tools._SEND_CHUNK + 21)
        names = ("合同.pdf", "合同 (2).pdf", "合同.PDF", "合同.pdf")
        outputs = [(name, data + bytes([i])) for i, name in enumerate(names)]
        with patch("backend.pdf_pages.process", return_value=outputs):
            response = self.post("split", self.source)
        self.assertEqual(int(response.headers["content-length"]), len(response.content))
        self.assertEqual(response.headers["x-pdf-output-count"], "4")
        with ZipFile(BytesIO(response.content)) as z:
            self.assertEqual(z.namelist(), ["合同.pdf", "合同 (2).pdf", "合同 (3).PDF", "合同 (4).pdf"])
            self.assertIsNone(z.testzip())
            for info, (_, original) in zip(z.infolist(), outputs):
                self.assertEqual(z.read(info), original)
                self.assertEqual(info.compress_type, 0)
                header = response.content[info.header_offset:info.header_offset+30]
                self.assertFalse(int.from_bytes(header[6:8], "little") & 8)
                self.assertEqual(int.from_bytes(header[18:22], "little"), len(original))
                self.assertEqual(int.from_bytes(header[14:18], "little"), info.CRC)

    def test_streamed_single_result_keeps_notes_and_review(self):
        payload = b"%PDF-" + bytes(2 * pdf_tools._SEND_CHUNK + 7)

        def render(*unused):
            from backend.pdf_tool_common import review, warn
            review("image", 1)
            warn("检查页面")
            return [("原件.pdf", payload)]

        with patch("backend.pdf_pages.process", side_effect=render):
            response = self.post("rotate", self.source)
        self.assertEqual(int(response.headers["content-length"]), len(payload))
        self.assertEqual(response.content, payload)
        self.assertEqual(json.loads(response.headers["x-pdf-review"]), {"image": [0, 1]})
        self.assertEqual(json.loads(unquote(response.headers["x-pdf-notes"])), ["检查页面"])

    def test_archive_overhead_or_cancellation_never_starts_partial_download(self):
        outputs = [("p.pdf", b"pdf")] * 4
        with patch("backend.pdf_pages.process", return_value=outputs), patch.object(pdf_tools, "MAX_OUTPUT", 12):
            rejected = self.post("split", self.source, expected=413)
            self.assertNotIn("content-disposition", rejected.headers)
        with patch.object(pdf_tools, "checkpoint", side_effect=[None, InterruptedError]):
            with self.assertRaises(InterruptedError):
                pdf_tools._download("split", outputs)
        self.post("split", self.source)

    def test_two_paused_conversions_leave_a_slot_for_preview_and_inspection(self):
        """Both conversion stages must still be paused when the preview returns."""
        docx = BytesIO()
        Document().save(docx)
        scan = self.post("image-pdf", picture()).content
        native, ocr, release = threading.Event(), threading.Event(), threading.Event()

        def convert(*args):
            native.set()
            if not release.wait(10):
                raise TimeoutError
            return self.source[1]

        def recognize(image):
            ocr.set()
            if not release.wait(10):
                raise TimeoutError
            return SimpleNamespace(txts=["Sample"], boxes=None)

        with (patch("backend.pdf_office_import._soffice", return_value="fixture"),
              patch("backend.pdf_office_import._convert", side_effect=convert),
              patch("backend.pdf_office._rapid_engine", return_value=recognize),
              ThreadPoolExecutor(max_workers=2) as pool):
            office = pool.submit(self.post, "word-pdf", ("a.docx", docx.getvalue()), officeEngine="native")
            text = pool.submit(self.post, "pdf-word", ("scan.pdf", scan), ocr=True)
            try:
                self.assertTrue(native.wait(5))
                self.assertTrue(ocr.wait(5))
                self.post("rotate", self.source, expected=429)
                self.assertEqual(len(self.post("preview", self.source).json()["thumbnails"]), 2)
                self.assertEqual(self.post("inspect", self.source).json()["total"], 2)
                self.assertFalse(office.done() or text.done())
            finally:
                release.set()
            office.result(timeout=10)
            text.result(timeout=10)
        self.post("rotate", self.source)

    def test_pdfium_handles_are_locked_but_image_encoding_and_mark_ocr_are_not(self):
        import pypdfium2 as pdfium
        scan = ("scan.pdf", self.post("image-pdf", picture()).content)
        lock = pdf_tools._pdfium_lock

        def require_lock(cls, method, owned=True):
            original = getattr(cls, method)

            def checked(*args, **kwargs):
                self.assertEqual(lock.locked(), owned, method)
                return original(*args, **kwargs)

            self.enterContext(patch.object(cls, method, checked))

        for cls, methods in (
            (pdfium.PdfDocument, ("__init__", "__len__", "init_forms", "get_page", "close")),
            (pdfium.PdfPage, ("get_size", "render", "get_textpage", "close")),
            (pdfium.PdfBitmap, ("to_pil", "close")),
            (pdfium.PdfImage, ("get_px_size", "get_bitmap")),
        ):
            for method in methods:
                require_lock(cls, method)
        require_lock(Image.Image, "save", owned=False)
        self.post("preview", self.source)
        self.post("inspect", scan, estimateOCR=True)
        self.post("pictures", scan)
        self.post("images", scan, visibleImages=True)
        self.post("pdf-image", self.source)
        self.post("blanks", self.source)
        self.post("pdf-ppt", self.source)
        during_ocr = []

        def recognize(image):
            during_ocr.append(lock.locked())
            return []

        with patch("backend.pdf_office._ocr", side_effect=recognize):
            self.post("watermark", scan, text="Test", checkScans=True)
            self.assertEqual(during_ocr, [False])

    def test_job_control_requires_local_origin_and_job_header(self):
        for invalid in ("a" * 31, "0" * 33, "A" * 32, "g" * 32):
            with self.subTest(invalid=invalid):
                headers = {"X-PDF-Job": invalid}
                self.post("rotate", self.source, headers=headers, expected=400)
                self.post("progress", headers=headers, expected=400)
                self.post("cancel", headers=headers, expected=400)
        for action in ("progress", "cancel"):
            with self.subTest(action=action):
                self.post(action, expected=422)
                self.post(action, headers={"X-PDF-Job": "a" * 32, "Origin": "https://remote.invalid"},
                          expected=403)

    def test_failed_worker_releases_job_and_slot_without_leaking_details(self):
        headers = {"X-PDF-Job": "1" * 32}
        with patch.object(pdf_tools, "_slots", threading.BoundedSemaphore(1)):
            for error, expected in ((RuntimeError, 422), (ImportError, 503)):
                with self.subTest(error=error), patch.object(pdf_tools, "_process",
                                                             side_effect=error("private-document-text")):
                    result = self.post("rotate", self.source, headers=headers, expected=expected)
                    self.assertNotIn("private-document-text", result.text)
                    self.assertNotIn("content-disposition", result.headers)
                    self.assertEqual(self.post("progress", headers=headers).json(),
                                     {"active": False, "percent": 0})
            self.post("rotate", self.source, headers=headers)

    def test_progress_duplicate_cancel_and_cleanup_for_running_job(self):
        headers = {"X-PDF-Job": "0123456789abcdef" * 2, "Origin": "http://127.0.0.1:8000",
                   "Sec-Fetch-Site": "same-origin"}
        started, release = threading.Event(), threading.Event()

        def paused_process(action, files, options):
            pdf_tools.checkpoint(1, 2)
            started.set()
            if not release.wait(10):
                raise TimeoutError
            pdf_tools.checkpoint()
            return files

        with patch("backend.pdf_pages.process", paused_process), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.post, "rotate", self.source, headers=headers, expected=409)
            try:
                self.assertTrue(started.wait(10))
                self.assertEqual(self.post("preview", self.source).json()["total"], 2)
                self.assertFalse(pending.done())
                duplicate = self.post("rotate", self.source, headers=headers, expected=409)
                self.assertNotIn("content-disposition", duplicate.headers)
                status = self.post("progress", headers=headers).json()
                self.assertTrue(status["active"])
                self.assertGreater(status["percent"], 0)
                self.assertLess(status["percent"], 100)
                self.assertEqual(self.post("cancel", headers={"X-PDF-Job": "b" * 32}).json(),
                                 {"cancelled": False})
                self.assertEqual(self.post("cancel", headers=headers).json(), {"cancelled": True})
            finally:
                release.set()
            cancelled = pending.result(timeout=10)
            self.assertIn("取消", cancelled.json()["detail"])
            self.assertNotIn("content-disposition", cancelled.headers)

        inactive = {"active": False, "percent": 0}
        self.assertEqual(self.post("progress", headers=headers).json(), inactive)
        self.assertEqual(self.post("cancel", headers=headers).json(), {"cancelled": False})
        self.post("rotate", self.source, headers=headers, pages="3", expected=422)
        self.assertEqual(self.post("progress", headers=headers).json(), inactive)
        self.post("rotate", self.source, headers=headers, angle=90)
        self.assertEqual(self.post("progress", headers=headers).json(), inactive)

    def test_mark_preview_uses_the_export_renderer_and_actual_page_index(self):
        for mark, extra, settings in (
            ("numbers", [], dict(numberLayout="spread", digits=3, marginLeft=4, marginRight=8)),
            ("stamp", [picture()], dict(x=.64, y=.72, angle=10)),
            ("watermark", [], dict(text="REVIEW", tile=True)),
            ("numbers", [], dict(pages="1")),
        ):
            with self.subTest(mark=mark, settings=settings):
                proof = self.post("preview", self.source, *extra, mark=mark, offset=1, **settings).json()
                data = self.post(mark, self.source, *extra, **settings).content
                final = self.post("preview", ("result.pdf", data), detail=True, offset=1).json()
                self.assertEqual(proof, final)
        self.post("preview", self.source, mark="rotate", expected=400)
        self.post("preview", self.source, mark="numbers", offset=5, expected=400)
        self.post("preview", self.source, self.source, mark="stamp", expected=400)

    def test_preview_windows_decode_as_bounded_jpegs(self):
        source = document(13)
        for offset, count in ((0, 12), (12, 1)):
            result = self.post("preview", source, offset=offset).json()
            self.assertEqual((result["total"], result["offset"]), (13, offset))
            self.assertEqual(len(result["thumbnails"]), count)
            self.assertEqual(result["sizes"], [[400, 600]] * count)
            for thumb in result["thumbnails"]:
                with Image.open(BytesIO(b64decode(thumb, validate=True))) as image:
                    self.assertEqual(image.format, "JPEG")
                    self.assertEqual(image.size, (160, 240))
                    image.verify()
        for offset in (-1, 13, False):
            self.post("preview", source, offset=offset, expected=422)

    def test_detail_preview_returns_one_rotated_page_with_physical_size(self):
        writer = PdfWriter(clone_from=PdfReader(BytesIO(document(3)[1])))
        writer.pages[1].rotate(90)
        writer.pages[1][NameObject("/UserUnit")] = NumberObject(2)
        data = BytesIO()
        writer.write(data)
        result = self.post("preview", ("旋转.pdf", data.getvalue()), offset=1, detail=True).json()
        self.assertEqual((result["total"], result["offset"]), (3, 1))
        self.assertEqual(result["sizes"], [[1200, 800]])
        self.assertEqual(len(result["thumbnails"]), 1)
        with Image.open(BytesIO(b64decode(result["thumbnails"][0], validate=True))) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (1350, 900)))
            image.verify()

    def test_blanks_returns_one_based_candidates_without_editing_pdf(self):
        writer = PdfWriter(clone_from=PdfReader(BytesIO(self.source[1])))
        writer.insert_blank_page(400, 600, index=1)
        writer.add_blank_page(400, 600)
        data = BytesIO()
        writer.write(data)
        self.assertEqual(self.post("blanks", ("混排.pdf", data.getvalue())).json(),
                         {"total": 4, "pages": [2, 4]})
        self.assertEqual(self.post("blanks", self.source).json(), {"total": 2, "pages": []})

    def test_page_edits_override_crop_and_cut_defaults(self):
        cropped = self.post("crop", self.source, cropBox=[0, 0, .5, 1],
                            pageEdits={"2": {"cropBox": [.25, .25, 1, .75]}})
        pages = PdfReader(BytesIO(cropped.content)).pages
        self.assertEqual([list(p.cropbox) for p in pages], [[0, 0, 200, 600], [100, 150, 400, 450]])
        tiled = self.post("tile", self.source, cutsX=[.25], cutsY=[.5],
                          pageEdits={"2": {"cutsX": [], "cutsY": [.25, .75]}})
        pages = PdfReader(BytesIO(tiled.content)).pages
        self.assertEqual([(p.cropbox.width, p.cropbox.height) for p in pages],
                         [(100, 300), (300, 300)] * 2 + [(400, 150), (400, 300), (400, 150)])

    def test_reject_invalid_global_and_per_page_geometry(self):
        for field, values in (
            ("cropBox", [0, 0, 1]), ("cropBox", [0, 0, 1, False]),
            ("cropBox", [.5, 0, .5, 1]), ("cropBox", [0, .7, 1, .2]),
            ("cropBox", [0, 0, 1, 1.01]), ("cutsX", [0]), ("cutsY", [1]),
            ("cutsY", [.5, .5]), ("cutsX", [.8, .2]), ("cutsX", "0.25"),
            ("cutsY", [i / 26 for i in range(1, 26)]),
        ):
            action = "crop" if field == "cropBox" else "tile"
            edit = {field: values}
            with self.subTest(edit=edit):
                self.post(action, self.source, **edit, expected=400)
                self.post(action, self.source, pageEdits={"1": edit}, expected=400)
        for edits in ([], {"1": []}, {"0": {}}, {"01": {}}, {"1001": {}}, {"1": {"angle": []}}):
            with self.subTest(pageEdits=edits):
                self.post("crop", self.source, pageEdits=edits, expected=400)
        self.post("crop", self.source, pageEdits={"3": {"cropBox": [0, 0, 1, 1]}}, expected=422)
        self.post("tile", self.source, pageEdits={"1": {"cropBox": [0, 0, 1, 1]}}, expected=422)

    def test_owner_password_round_trip_and_wrong_password_rejection(self):
        password = "测试所有者-24"
        protected = self.post("encrypt", self.source, newPassword=password)
        self.assertEqual(protected.headers["content-type"], "application/pdf")
        self.assertNotIn(password, unquote(protected.headers["content-disposition"]))
        reader = PdfReader(BytesIO(protected.content))
        self.assertTrue(reader.is_encrypted)
        self.assertEqual(reader.decrypt(password), PasswordType.OWNER_PASSWORD)
        self.assertEqual(reader.trailer["/Encrypt"]["/Length"], 256)
        source = ("受保护.pdf", protected.content)
        for action in ("preview", "blanks", "rotate", "unlock"):
            rejected = self.post(action, source, password="错误密码-24", expected=422)
            self.assertNotIn("错误密码-24", rejected.text)
        unlocked = self.post("unlock", source, password=password)
        reader = PdfReader(BytesIO(unlocked.content))
        self.assertFalse(reader.is_encrypted)
        self.assertEqual([p.extract_text().strip() for p in reader.pages], ["Source 1", "Source 2"])
        self.post("unlock", self.source, expected=422)

    def test_user_password_alone_does_not_authorize_unlock_or_conversion(self):
        writer = PdfWriter(clone_from=PdfReader(BytesIO(self.source[1])))
        writer.encrypt("read-only", owner_password="owner-fixture", algorithm="AES-256")
        data = BytesIO()
        writer.write(data)
        source = ("权限.pdf", data.getvalue())
        self.assertEqual(PdfReader(data).decrypt("read-only"), PasswordType.USER_PASSWORD)
        for action in ("unlock", "pdf-image", "rotate"):
            self.post(action, source, password="read-only", expected=422)
        unlocked = self.post("unlock", source, password="owner-fixture")
        self.assertFalse(PdfReader(BytesIO(unlocked.content)).is_encrypted)

    def test_archive_keeps_distinct_documents_with_colliding_names(self):
        second = ("合同.PDF", document(1)[1])
        response = self.post("rotate", self.source, second, angle=90)
        self.assertEqual(response.headers["content-type"], "application/zip")
        self.assertEqual(response.headers["x-pdf-output-count"], "2")
        archive_name = unquote(response.headers["content-disposition"].split("''", 1)[1])
        self.assertRegex(archive_name, r"^rotate-2-files-\d{8}-\d{4}\.zip$")
        with ZipFile(BytesIO(response.content)) as archive:
            names = archive.namelist()
            self.assertEqual(len({name.casefold() for name in names}), 2)
            self.assertTrue(all(Path(name).name == name and name.endswith(".pdf") for name in names))
            readers = [PdfReader(BytesIO(archive.read(name))) for name in names]
            self.assertEqual([len(reader.pages) for reader in readers], [2, 1])
            self.assertTrue(all(page.rotation == 90 for reader in readers for page in reader.pages))

    def test_long_chinese_filenames_leave_room_for_suffix_and_zip_duplicates(self):
        source = ("甲" * 83 + ".pdf", self.source[1])  # 253 UTF-8 bytes before adding an output label.
        single = self.post("encrypt", source, newPassword="fixture-owner")
        filename = unquote(single.headers["content-disposition"].split("''", 1)[1])
        multiple = self.post("encrypt", source, source, newPassword="fixture-owner")
        self.assertRegex(unquote(multiple.headers["content-disposition"].split("''", 1)[1]),
                         r"^encrypt-2-files-\d{8}-\d{4}\.zip$")
        with ZipFile(BytesIO(multiple.content)) as archive:
            names = archive.namelist()
            self.assertEqual(len(set(names)), 2)
            for name in [filename, *names]:
                self.assertLessEqual(len(name.encode("utf-8")), 255)
                self.assertIn("甲", name)
                self.assertNotIn("\ufffd", name)
                self.assertTrue(name.endswith(".pdf"))

    def test_split_archive_name_counts_outputs_without_using_the_source_name(self):
        source = ("PRIVATE\u202eabc.pdf", document(3)[1])
        result = self.post("split", source, every=1)
        name = unquote(result.headers["content-disposition"].split("''", 1)[1])
        self.assertRegex(name, r"^split-3-files-\d{8}-\d{4}\.zip$")
        self.assertEqual(result.headers["x-pdf-output-count"], "3")

    def test_dispatch_pages_marks_and_office_without_saving_uploads(self):
        from backend.database import ParseTask, SessionLocal

        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, HISTORY_FILE_DIR=str(root)))
        with SessionLocal() as db:
            before = db.query(ParseTask).count()
        merged = self.post("merge", self.source, document(1))
        self.assertEqual(len(PdfReader(BytesIO(merged.content)).pages), 3)
        numbered = self.post("numbers", self.source, pages="2", text="Page {page}", start=7)
        pages = PdfReader(BytesIO(numbered.content)).pages
        self.assertNotIn("Page", pages[0].extract_text())
        self.assertIn("Page 7", pages[1].extract_text())
        stamped = self.post("stamp", self.source, picture(), pages="1")
        embedded = self.post("images", ("已盖章.pdf", stamped.content))
        self.assertEqual(embedded.headers["content-type"], "image/png")
        with Image.open(BytesIO(embedded.content)) as stamp:
            self.assertEqual(stamp.size, (80, 40))
        editable = self.post("pdf-word", self.source, pages="2", ocr=False)
        self.assertIn("wordprocessingml.document", editable.headers["content-type"])
        doc = Document(BytesIO(editable.content))
        self.assertIn("Source 2", [p.text.strip() for p in doc.paragraphs])
        converted = self.post("word-pdf", ("文字.docx", editable.content))
        self.assertIn("Source 2", PdfReader(BytesIO(converted.content)).pages[0].extract_text())
        self.assertEqual(list(root.iterdir()), [])
        with SessionLocal() as db:
            self.assertEqual(db.query(ParseTask).count(), before)

