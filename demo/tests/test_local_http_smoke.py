"""Run the served page's API client against an ephemeral loopback Uvicorn server."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine
import uvicorn

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from backend import database, file_storage, local_config, model_endpoint
from backend.parser import DocumentReadError


class LocalHttpSmokeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "The page smoke test requires Node.js.")
    def test_page_session_upload_cancel_and_cleanup(self):
        # No Python client connections, including model transports. Only the
        # Node helper may send HTTP, and only to the socket bound below.
        self.enterContext(offline_network())
        app = load_test_app().app
        from backend.embedded import excel_backend
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        history = root / "history"
        self.enterContext(patch.dict(os.environ, {
            "HISTORY_FILE_DIR": str(history), "A23_MAX_CONCURRENT_TASKS": "1",
            "A23_STORAGE_RETENTION_DAYS": "40", "A23_TEMP_RETENTION_HOURS": "8",
            "A23_DRAFT_RETENTION_DAYS": "11", "A23_DRAFT_CAPACITY_KIB": "512",
            "A23_RESULT_PAGE_SIZE": "100",
            "A23_QUALITY_PAGE_SIZE": "5",
            "A23_DAILY_REQUEST_BUDGET": "5", "A23_DAILY_TOKEN_BUDGET": "0",
            "A23_BUDGET_WARNING_PERCENT": "60",
            "A23_MODEL_MAX_RETRIES": "0", "A23_MODEL_MIN_INTERVAL_MS": "0",
        }))
        self.enterContext(patch.object(local_config, "CONFIG_PATH", root / "models.json"))
        # All maintenance and usage requests must target this disposable database.
        engine = create_engine(f"sqlite:///{root / 'http.db'}", connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        with engine.begin() as db:
            db.exec_driver_sql("PRAGMA auto_vacuum=NONE")
            db.exec_driver_sql("PRAGMA journal_mode=WAL")
        database.initialize_schema(engine)
        # Leave enough free pages for real compaction even after the batch writes.
        with engine.begin() as db:
            db.exec_driver_sql("CREATE TABLE smoke_reclaim (payload BLOB)")
            db.exec_driver_sql("INSERT INTO smoke_reclaim VALUES (zeroblob(524288))")
            db.exec_driver_sql("DROP TABLE smoke_reclaim")
            self.assertGreater(db.exec_driver_sql("PRAGMA freelist_count").scalar_one(), 0)
        database.SessionLocal.configure(bind=engine)
        self.addCleanup(database.SessionLocal.configure, bind=database.engine)

        started, sent = [], []

        def model_response(transport, request):
            name = json.loads(request.content)["document"]
            sent.append(name)
            if name.startswith("network-") and sent.count(name) == 1:
                raise httpx.ConnectError("offline fixture", request=request)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": '[{"city":"North"},{"city":"South"}]'}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
            })

        def analyze(file_path, **kwargs):
            name = Path(file_path).read_text(encoding="utf-8")
            if name in ("first.txt", "second.txt"):
                started.append(name)
                file_storage.current_parse.get().stop.wait(6)
                return "[]"
            if name == "format.txt":
                raise DocumentReadError("Could not read the text file.")
            with model_endpoint.model_http_client() as client, model_endpoint.model_request_errors():
                reply = client.post("http://127.0.0.1/v1/chat/completions",
                                    json={"document": name, "model": "offline:smoke"})
                return reply.raise_for_status().json()["choices"][0]["message"]["content"]

        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", model_response))
        self.enterContext(patch.object(excel_backend, "excel_analyze_document", analyze))
        self.assertEqual(file_storage.history_dir(), history)
        expired = history / "Smart_Extraction_Results_4ab836ff.xlsx"
        expired.write_bytes(b"expired output")
        old = time.time() - 45 * 86400
        os.utime(expired, (old, old))
        kept = history / "keep.txt"
        kept.write_bytes(b"keep")
        os.utime(kept, (old, old))
        recent = history / "Batch_Export_ab793c20.docx"
        recent.write_bytes(b"recent")

        # Reserve the random port until shutdown. listen() allows the Node
        # request to queue during ASGI startup without a timing-dependent sleep.
        listener = self.enterContext(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        host, port = listener.getsockname()
        config = uvicorn.Config(app, host=host, port=port, ws="none", log_config=None,
                                access_log=False, proxy_headers=False, timeout_graceful_shutdown=5)
        server = uvicorn.Server(config)
        script = Path(__file__).with_name("local_http_smoke.cjs")
        # Pass neither model credentials, API tokens, proxy settings nor Node startup options.
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
        env.update({key: str(root) for key in ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE")})
        with ThreadPoolExecutor(max_workers=1) as worker:
            serving = worker.submit(asyncio.run, server.serve(sockets=[listener]))
            try:
                subprocess.run([shutil.which("node"), str(script), str(port), expired.name],
                               cwd=root, env=env, check=True, timeout=25)
            finally:
                server.should_exit = True
                serving.result(timeout=10)
        self.assertTrue(server.started)
        with engine.connect() as db:
            self.assertEqual(db.exec_driver_sql("PRAGMA quick_check").scalar_one(), "ok")
            self.assertEqual(db.exec_driver_sql("PRAGMA journal_mode").scalar_one(), "wal")
            self.assertEqual(db.exec_driver_sql("PRAGMA freelist_count").scalar_one(), 0)
        self.assertEqual(started, ["first.txt"])
        self.assertCountEqual(sent, ["network-a.txt", "network-b.txt"] * 2 + ["ok.txt"])
        self.assertFalse(expired.exists())
        self.assertEqual(kept.read_bytes(), b"keep")
        self.assertEqual(recent.read_bytes(), b"recent")
