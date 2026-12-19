"""Run the served page's API client against an ephemeral loopback Uvicorn server."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import uvicorn

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from backend import file_storage, local_config


class LocalHttpSmokeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "The page smoke test requires Node.js.")
    def test_page_session_upload_cancel_and_cleanup(self):
        # No Python client connections, including model transports. Only the
        # Node helper may send HTTP, and only to the socket bound below.
        self.enterContext(offline_network())
        app = load_test_app().app
        from backend.embedded import excel_backend
        started = []

        def hold_first(task_id, path, *_):
            started.append(Path(path).name)
            file_storage.current_parse.get().stop.wait(6)

        self.enterContext(patch.object(excel_backend, "excel_background_parse_task", hold_first))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        history = root / "history"
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(history), "A23_MAX_CONCURRENT_TASKS": "1",
                                                "A23_STORAGE_RETENTION_DAYS": "40", "A23_TEMP_RETENTION_HOURS": "8"}))
        self.enterContext(patch.object(local_config, "CONFIG_PATH", root / "models.json"))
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
        self.assertEqual(len(started), 1)
        self.assertTrue(started[0].endswith("_first.txt"))
        self.assertFalse(expired.exists())
        self.assertEqual(kept.read_bytes(), b"keep")
        self.assertEqual(recent.read_bytes(), b"recent")
