import base64
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import local_config


class SecurityRegressionTests(unittest.TestCase):
    def setUp(self):
        self.main = load_test_app()
        self.temp = self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT))
        self.files = Path(self.temp) / "history"
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.files)}))
        self.enterContext(patch.object(local_config, "CONFIG_PATH", Path(self.temp) / "config.json"))
        self.client = self.enterContext(api_client(self.main.app))
        # A missing mock must fail the test before a network connection can be made.
        self.enterContext(offline_network())

    def test_offline_guard_allows_event_loop_but_blocks_model_connections(self):
        with api_client(self.main.app) as client:
            self.assertEqual(client.get("/health").status_code, 200)
        with socket.socket() as sock, self.assertRaisesRegex(AssertionError, "mock transport"):
            sock.connect(("127.0.0.1", 11434))

    def test_every_registered_api_requires_authentication_before_body_parsing(self):
        public = {"/", "/index.html", "/favicon.ico", "/health"}
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with api_client(app, authenticated=False) as client:
                for route in app.routes:
                    for method in route.methods:
                        if route.path in public and method in {"GET", "HEAD"}:
                            continue
                        path = route.path.replace("{filename}", "missing.txt").replace("{sample_id}", "x").replace("{task_id}", "x")
                        with self.subTest(path=path, app=app.title, method=method):
                            self.assertEqual(client.request(method, path).status_code, 401)
                for path in ("/docs", "/redoc", "/openapi.json"):
                    self.assertEqual(client.get(path).status_code, 401)
                    self.assertEqual(client.get(path, headers={"X-A23-Token": os.environ["A23_API_TOKEN"]}).status_code, 404)
                self.assertEqual(client.post("/upload", headers={"Authorization": "Bearer invalid"}).status_code, 401)
                self.assertEqual(client.get("/").status_code, 200 if app is self.main.app else 404)
        self.assertEqual(self.client.get("/learning/settings").status_code, 200)
        self.assertFalse(local_config.CONFIG_PATH.exists())

    def test_cors_preflight_and_authenticated_requests_on_four_apps(self):
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with api_client(app, authenticated=False) as client:
                for origin in ("http://localhost:8000", "http://127.0.0.1:8000", "https://example.invalid"):
                    headers = {"Origin": origin, "Access-Control-Request-Method": "POST",
                               "Access-Control-Request-Headers": "Authorization"}
                    result = client.options("/upload", headers=headers)
                    expected = None if origin.endswith(".invalid") else origin
                    self.assertEqual(result.headers.get("access-control-allow-origin"), expected)
                    self.assertEqual(result.status_code, 400 if expected is None else 200)
                    self.assertEqual(client.post("/upload", headers={"Origin": origin}).status_code, 401)

    def test_unconfigured_server_generates_and_reuses_private_token(self):
        from concurrent.futures import ThreadPoolExecutor
        from backend.api_security import create_app
        token_path = Path(self.temp) / "access"
        with patch.dict(os.environ, {"A23_API_TOKEN": ""}), patch.object(local_config, "TOKEN_PATH", token_path):
            with ThreadPoolExecutor(4) as pool:
                tokens = list(pool.map(lambda _: local_config.access_token(), range(8)))
            self.assertEqual(len(set(tokens)), 1)
            self.assertTrue(bool(tokens[0]))
            if os.name != "nt":
                self.assertEqual(token_path.stat().st_mode & 0o777, 0o600)
            app = create_app(title="test")
            @app.get("/private")
            def private():
                return {"ok": True}
            with api_client(app, authenticated=False) as client:
                self.assertEqual(client.get("/private").status_code, 401)
                self.assertEqual(client.get("/private", headers={"X-A23-Token": tokens[0]}).json(), {"ok": True})

    def test_local_config_round_trip_preserves_providers_and_dotenv(self):
        from backend.llm_gateway import model_kwargs_from_engine
        dotenv = local_config.PROJECT_ROOT / ".env"
        def stamp():
            st = dotenv.stat() if dotenv.exists() else None
            return (st.st_size, st.st_mtime_ns) if st else None
        before = stamp()
        def public(response):
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("env_path", response.text)
            self.assertNotIn(str(local_config.PROJECT_ROOT), response.text)
            self.assertNotIn(self.temp, response.text)
            self.assertNotIn('"api_key"', response.text)
            return response.json()
        self.assertFalse(public(self.client.get("/llm/config/status"))["exists"])
        for provider, base in [("deepseek", "https://api.deepseek.com"), ("kimi", "https://api.moonshot.cn/v1")]:
            public(self.client.post("/llm/config/save", json={"provider": provider, "base_url": base,
                        "model": "offline", "api_key": secrets.token_urlsafe()}))
        status = public(self.client.get("/llm/config/status"))["config"]
        self.assertEqual(set(status["available_providers"]), {"deepseek", "kimi"})
        self.assertEqual(status["provider"], "kimi")
        self.assertEqual(model_kwargs_from_engine("")["model"], "offline")
        self.assertTrue(local_config.CONFIG_PATH.is_file())
        if os.name != "nt":
            self.assertEqual(local_config.CONFIG_PATH.stat().st_mode & 0o777, 0o600)
        self.assertTrue(public(self.client.delete("/llm/config"))["deleted"])
        self.assertFalse(local_config.CONFIG_PATH.exists())
        self.assertFalse(public(self.client.get("/llm/config/status"))["exists"])
        self.assertEqual(before, stamp())

    def test_environment_initializes_configuration_without_local_files(self):
        with patch.dict(os.environ, {"KIMI_API_KEY": secrets.token_urlsafe()}):
            status = self.client.get("/llm/config/status").json()
            self.assertTrue(status["config"]["has_api_key"])
            self.assertEqual(status["config"]["provider"], "kimi")
            self.assertFalse(local_config.CONFIG_PATH.exists())

    def test_blocked_model_destinations_never_reach_transport(self):
        from backend.llm_gateway import build_openai_client, LLM_CONFIG_PREFIX
        from backend.model_endpoint import InvalidModelURL
        import httpx
        with patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("unexpected transport")) as send:
            for kind, url in [("cloud", "https://example.invalid"), ("local", "http://192.168.1.50"),
                              ("local", "file:///unavailable"), ("cloud", "http://127.0.0.1:8000"),
                              ("cloud", "https://api.deepseek.com@example.invalid"),
                              ("cloud", "https://api.openai.com:invalid")]:
                config = {"provider_type": kind, "base_url": url, "model": "offline"}
                with self.subTest(kind=kind, url=url):
                    self.assertEqual(self.client.post("/llm/test", json=config).status_code, 400)
                    self.assertEqual(self.client.post("/llm/config/save", json=config).status_code, 400)
                    payload = {"command": "调整表格", "html": "<table><tr><td>A</td></tr></table>", "llm_config": config}
                    self.assertEqual(self.client.post("/table/edit/ai-adjust", json=payload).status_code, 400)
                    form = {**config, "task_id": "unused", "user_requirement": "offline"}
                    self.assertEqual(self.client.post("/llm/parse", data=form).status_code, 400)
                    engine = LLM_CONFIG_PREFIX + base64.urlsafe_b64encode(json.dumps(config).encode()).decode()
                    with self.assertRaises(InvalidModelURL):
                        build_openai_client(engine)
                    for app in (self.main.excel_app, self.main.docx_app, self.main.pdf_app):
                        with api_client(app) as client:
                            result = client.post("/llm/parse/batch", data={"model": engine},
                                                 files={"files": ("sample.txt", b"sample")})
                            self.assertEqual(result.status_code, 400)
            send.assert_not_called()

    def test_model_origin_rules_and_allowlist_extension(self):
        from backend.llm_gateway import llm_config_to_kwargs
        from backend.model_endpoint import InvalidModelURL, validate_base_url
        for host in ("localhost", "127.0.0.1", "[::1]"):
            self.assertTrue(validate_base_url(f"http://{host}:11434/v1", "local"))
        for host in ("api.deepseek.com", "api.moonshot.cn", "api.moonshot.ai", "api.openai.com"):
            self.assertTrue(validate_base_url(f"https://{host}/v1", "cloud"))
        with patch.dict(os.environ, {"A23_LLM_ALLOWED_HOSTS": "models.example.org,10.0.0.1"}):
            self.assertTrue(validate_base_url("https://models.example.org/v1", "cloud"))
            with self.assertRaises(InvalidModelURL):
                validate_base_url("http://10.0.0.1", "cloud")
            self.client.post("/llm/config/save", json={"provider": "deepseek", "model": "offline",
                             "api_key": secrets.token_urlsafe()}).raise_for_status()
            for url in ("https://models.example.org", "http://api.deepseek.com", "https://api.deepseek.com:8000"):
                config = llm_config_to_kwargs({"provider": "deepseek", "base_url": url})
                self.assertFalse(bool(config["api_key"]))

    def test_redirects_and_remote_error_bodies_stay_at_transport_boundary(self):
        import httpx
        from openai import APIStatusError
        from backend.llm_gateway import build_openai_client
        cfg = {"provider_type": "local", "provider": "ollama", "model": "offline"}
        self.client.post("/llm/config/save", json=cfg).raise_for_status()
        target = "https://example.invalid/redirected"
        for status in (307, 401, 500, 200):
            seen = []
            def respond(transport, request):
                seen.append(request.url.host)
                return httpx.Response(status, headers={"Location": target}, text="remote-private-diagnostic")
            with patch.object(httpx.HTTPTransport, "handle_request", respond):
                response = self.client.post("/llm/test", json={})
                self.assertFalse(response.json()["ok"])
                self.assertNotIn("remote-private-diagnostic", response.text)
                if status == 307:
                    sdk, _ = build_openai_client("ollama")
                    with sdk, self.assertRaises(APIStatusError):
                        sdk.chat.completions.create(model="offline", messages=[])
                    from backend.unified import application
                    with self.assertRaises(RuntimeError):
                        application._call_openai_compatible_chat("offline", "test", application._route_effective_model())
                self.assertEqual(seen, ["127.0.0.1"] * (3 if status == 307 else 1))

    def test_upload_files_downloads_and_deletes_in_one_directory(self):
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with api_client(app) as client:
                result = client.post("/upload", files={"file": ("本月 报表.csv", b"a,b", "text/csv")})
                self.assertEqual(result.status_code, 200)
                name = result.json()["task_id"] + "_本月 报表.csv"
                self.assertEqual(client.get("/download/" + name).content, b"a,b")
                self.assertEqual(self.client.delete("/test_file/" + name).status_code, 200)
                self.assertEqual(client.get("/download/" + name).status_code, 404)

    def test_bad_uploads_are_rejected_without_leftovers(self):
        from backend.database import SessionLocal, ParseTask
        from backend.file_storage import history_dir
        base = history_dir()
        with SessionLocal() as db:
            count = db.query(ParseTask).count()
        with patch.dict(os.environ, {"A23_MAX_UPLOAD_BYTES": "12", "A23_MAX_BATCH_FILES": "2"}):
            inputs = [("../escape.txt", b"abc"), (r"folder\escape.txt", b"abc"), ("", b"abc"),
                      ("empty.txt", b""), ("oversize.txt", b"x" * 13), ("report.exe", b"sample"),
                      ("wrong.pdf", b"text"), ("wrong.xlsx", b"text")]
            for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
                with api_client(app) as client:
                    for filename, content in inputs:
                        with self.subTest(filename=filename, app=app.title):
                            code = client.post("/upload", files={"file": (filename, content)}).status_code
                            self.assertIn(code, (400, 413, 415, 422))
                    case = [("files", ("first.txt", b"first")), ("files", ("../escape.txt", b"second"))]
                    self.assertEqual(client.post("/llm/parse/batch", files=case).status_code, 400)
                    many = [("files", ("sample.txt", b"s"))] * 3
                    self.assertEqual(client.post("/llm/parse/batch", files=many).status_code, 400)
                    bad_template = [("files", ("first.txt", b"s")), ("template_file", ("../style.xlsx", b"s"))]
                    self.assertEqual(client.post("/llm/parse/batch", files=bad_template).status_code, 400)
            self.assertEqual(list(base.iterdir()), [])
            self.assertFalse((base.parent / "escape.txt").exists())
            with SessionLocal() as db:
                self.assertEqual(db.query(ParseTask).count(), count)

    def test_templates_and_learning_use_upload_checks(self):
        from backend.database import SessionLocal, ParseTask
        task_id = self.client.post("/upload", files={"file": ("rows.csv", b"a,b")}).json()["task_id"]
        with SessionLocal() as db:
            row = db.get(ParseTask, task_id)
            row.result_json = json.dumps({"mode": "rows", "rows": [{"a": "b"}]})
            db.commit()
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with api_client(app) as client:
                for endpoint, form in [("/llm/parse", {"task_id": task_id, "user_requirement": "offline"}),
                                       ("/autofill", {"task_id": task_id}), ("/autofill/batch", {"task_ids": task_id})]:
                    response = client.post(endpoint, data=form, files={"template_file": ("../style.xlsx", b"test")})
                    self.assertEqual(response.status_code, 400)
        with SessionLocal() as db:
            self.assertEqual(db.get(ParseTask, task_id).status, "uploaded")
        files = {"source_file": ("doc.txt", b"abc"), "target_file": ("invalid.exe", b"abc")}
        self.assertEqual(self.client.post("/learning/samples", files=files).status_code, 415)

    def test_symlinks_and_legacy_paths_stay_inside_history(self):
        from backend.file_storage import history_dir, stored_history_path
        outside = Path(self.temp) / "outside.txt"
        outside.write_text("outside")
        base = history_dir()
        link = base / "link.txt"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            # Without Windows symlink privileges, simulate only the filesystem
            # flag. Keep all download, listing, deletion and legacy path checks.
            link.touch()
            is_symlink = Path.is_symlink
            self.enterContext(patch.object(Path, "is_symlink", lambda path: path == link or is_symlink(path)))
        (base / "old.txt").write_text("old")
        self.assertEqual(stored_history_path("test_files/old.txt"), base / "old.txt")
        self.assertEqual(self.client.get("/download/link.txt").status_code, 400)
        self.assertEqual(self.client.post("/test_file/delete", json={"filename": "../outside.txt"}).status_code, 400)
        self.assertEqual(self.client.get("/table/edit/source", params={"filename": "../outside.txt"}).status_code, 400)
        self.assertEqual(self.client.get("/test_file").json()["count"], 1)
        self.assertEqual(self.client.delete("/test_file").json()["deleted"], 1)
        self.assertEqual(outside.read_text(), "outside")

    def test_relative_history_is_resolved_from_project_when_cwd_changes(self):
        from backend.file_storage import history_dir
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.temp)
        with tempfile.TemporaryDirectory(dir=local_config.PROJECT_ROOT) as target:
            with patch.dict(os.environ, {"HISTORY_FILE_DIR": Path(target).name}):
                result = self.client.post("/upload", files={"file": ("example.txt", b"data")})
                name = result.json()["task_id"] + "_example.txt"
                self.assertEqual((Path(target) / name).read_bytes(), b"data")
                self.assertFalse((Path.cwd() / Path(target).name).exists())
        with patch.dict(os.environ):
            os.environ.pop("HISTORY_FILE_DIR")
            with patch("backend.file_storage.PROJECT_ROOT", Path(self.temp) / "project"):
                self.assertEqual(history_dir(), Path(self.temp) / "project" / "test_files")
        self.assertFalse((Path.cwd() / "test_files").exists())

    def test_missing_database_is_created_with_empty_task_table(self):
        db_path = Path(self.temp) / "new.db"
        env = {**os.environ, "A23_DATABASE_URL": f"sqlite:///{db_path}", "HISTORY_FILE_DIR": str(self.files)}
        code = "from backend.database import SessionLocal, ParseTask; db=SessionLocal(); assert db.query(ParseTask).count()==0; db.close()"
        subprocess.run([sys.executable, "-c", code], cwd=local_config.PROJECT_ROOT, env=env, check=True)
        self.assertTrue(db_path.is_file())

    def test_model_probe_uses_saved_credentials_only_at_the_saved_origin(self):
        import httpx
        cfg = {"provider": "deepseek", "model": "offline", "api_key": secrets.token_urlsafe()}
        self.client.post("/llm/config/save", json=cfg).raise_for_status()
        seen = []

        def respond(transport, request):
            seen.append(request.url.host)
            self.assertTrue(secrets.compare_digest(request.headers["Authorization"], "Bearer " + cfg["api_key"]))
            return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

        with patch.object(httpx.HTTPTransport, "handle_request", respond):
            self.assertTrue(self.client.post("/llm/test", json={}).json()["ok"])
            self.assertFalse(self.client.post("/llm/test", json={"base_url": "https://api.openai.com"}).json()["ok"])
        self.assertEqual(seen, ["api.deepseek.com"])

    def test_local_model_filesystem_name_is_private(self):
        from backend.llm_gateway import model_kwargs_from_engine
        model = str(Path(self.temp) / "local-model")
        response = self.client.post("/llm/config/save", json={"provider_type": "local", "provider": "ollama", "model": model})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.temp, response.text)
        self.assertNotIn(self.temp, self.client.get("/llm/config/status").text)
        self.assertEqual(model_kwargs_from_engine("ollama")["model"], model)

    def test_multipart_body_limit_applies_before_file_storage(self):
        body = b'--a23\r\nContent-Disposition: form-data; name="file"; filename="doc.txt"\r\n\r\n'
        chunks = [body, b'x' * (1024 * 1024), b'\r\n--a23--\r\n']
        headers = {"Content-Type": "multipart/form-data; boundary=a23"}
        with patch.dict(os.environ, {"A23_MAX_UPLOAD_BYTES": "12"}):
            for content in (b''.join(chunks), iter(chunks)):
                result = self.client.post("/upload", content=content, headers=headers)
                self.assertEqual(result.status_code, 413)
            wrong_mime = {"file": ("notes.txt", b"text", "application/x-executable")}
            self.assertEqual(self.client.post("/upload", files=wrong_mime).status_code, 415)
        self.assertFalse(self.files.exists() and list(self.files.iterdir()))

    def test_batch_export_preserves_user_source_file_column(self):
        from openpyxl import load_workbook
        with api_client(self.main.docx_app) as client:
            task_id = client.post('/upload', files={'file': ('one.txt', b'abc')}).json()['task_id']
            row = {'Source file': '原文列', '城市': '北京'}
            saved = client.post('/save', json={'task_id': task_id, 'mode': 'rows', 'columns': list(row), 'rows': [row]})
            self.assertEqual(saved.status_code, 200)
            response = client.get('/export/excel/batch', params={'task_ids': task_id})
            self.assertEqual(response.status_code, 200)
            self.assertIn('Batch_Export_', response.headers['content-disposition'])
            workbook = load_workbook(io.BytesIO(response.content), read_only=True)
            self.addCleanup(workbook.close)
            self.assertEqual(list(workbook.active.values), [('Source file (input)', 'Source file', '城市'),
                                                            ('one.txt', '原文列', '北京')])

    def test_batch_pdf_template_then_save_and_export(self):
        from backend import database
        from openpyxl import load_workbook
        from docx import Document
        from backend.embedded import pdf_backend
        data = [("files", ("one.csv", b"a,b")), ("files", ("two.txt", b"two")),
                ("template_file", ("guide.pdf", b"%PDF-1.4\n%%EOF", "application/pdf"))]
        templates = []

        def read_template(task_id, path, engine, requirement, template_path):
            template = Path(template_path)
            self.assertEqual(template.read_bytes(), b"%PDF-1.4\n%%EOF")
            templates.append(template)
            # A user edit follows the parser's terminal write, never an in-flight job.
            with database.SessionLocal() as db:
                database.update_task(db, task_id, "parsed", '{"mode":"rows","rows":[{"项目":"初稿"}]}')

        with patch.object(pdf_backend, "pdf_background_parse_task", side_effect=read_template) as background:
            result = self.client.post("/llm/parse/batch", files=data)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(background.call_count, 2)
        self.assertEqual(templates[0], templates[1])
        self.assertFalse(templates[0].exists())
        self.assertEqual(list(self.files.glob("batch_template_*_guide.pdf")), [])
        task_id = result.json()["tasks"][0]["task_id"]
        saved = self.client.post("/save", json={"task_id": task_id, "mode": "rows", "columns": ["项目"], "rows": [{"项目": "样本"}]})
        self.assertEqual(saved.status_code, 200)
        xlsx = self.client.get("/export/excel", params={"task_id": task_id})
        self.assertEqual(xlsx.status_code, 200)
        self.assertIn(f'Smart_Extraction_Results_{task_id}.xlsx', xlsx.headers['content-disposition'])
        wb = load_workbook(io.BytesIO(xlsx.content), read_only=True)
        try:
            self.assertIn(("样本",), list(wb.active.values))
        finally:
            wb.close()
        word = self.client.get("/export/word", params={"task_id": task_id})
        self.assertEqual(word.status_code, 200)
        self.assertIn(f'Extraction_Results_{task_id}.docx', word.headers['content-disposition'])
        self.assertEqual(Document(io.BytesIO(word.content)).tables[0].rows[1].cells[0].text, "样本")
