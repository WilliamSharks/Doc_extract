"""Initialize an isolated runtime before any test imports a database-backed module."""
import atexit
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import importlib.util
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
from unittest.mock import patch

# Set the runtime paths before importing any backend, including the data writer.
_TEST_DIR = tempfile.TemporaryDirectory(prefix="a23-regression-")
atexit.register(_TEST_DIR.cleanup)
# Match the canonical path stored by the uploader. Windows may return a TEMP
# directory with different casing from the same directory on disk.
TEST_ROOT = Path(_TEST_DIR.name).resolve()


@atexit.register
def _release_test_pool():
    # Importing the database alone initializes the schema. A selected test
    # may never load the ASGI app, but Windows still needs the DB closed
    # before the earlier TemporaryDirectory cleanup runs.
    engine = getattr(sys.modules.get("backend.database"), "engine", None)
    if engine is not None and engine.url.database and Path(engine.url.database).parent == TEST_ROOT:
        engine.dispose()


os.environ.update({
    "A23_DATABASE_URL": f"sqlite:///{TEST_ROOT / 'empty.db'}",
    "A23_SQLITE_TIMEOUT": "30",
    "A23_REVISION_MAX_CHANGES": "10000",
    "A23_REVISION_HISTORY_LIMIT": "10",
    "A23_RESULT_PAGE_SIZE": "100",
    "A23_QUALITY_PAGE_SIZE": "10",
    "A23_QUALITY_CACHE_MIB": "16",
    "A23_DUPLICATE_EXPORT_MAX_ROWS": "1000000",
    "A23_DUPLICATE_RETENTION_DAYS": "90",
    "A23_MAX_JSON_BYTES": str(32 * 1024 * 1024),
    "A23_DRAFT_RETENTION_DAYS": "30",
    "A23_DRAFT_CAPACITY_KIB": "4096",
    "HISTORY_FILE_DIR": str(TEST_ROOT / "files"),
    "WRITE_DEBUG_RAW": "0",
    "LLM_REQUEST_TIMEOUT": "120",
    "LLM_TEST_TIMEOUT": "30",
    "A23_API_TOKEN": secrets.token_urlsafe(32),
    "A23_CORS_ORIGINS": "",
    "A23_MAX_BATCH_FILES": "20",
    "A23_MAX_CONCURRENT_TASKS": "4",
    "A23_MODEL_MAX_CONCURRENCY": "4",
    "A23_MODEL_MIN_INTERVAL_MS": "0",
    "A23_MODEL_MAX_RETRIES": "2",
    "A23_DAILY_REQUEST_BUDGET": "0",
    "A23_DAILY_TOKEN_BUDGET": "0",
    "A23_BUDGET_WARNING_PERCENT": "80",
    "A23_USAGE_RETENTION_DAYS": "90",
    "A23_STORAGE_RETENTION_DAYS": "30",
    "A23_TEMP_RETENTION_HOURS": "24",
    "A23_TASK_TIMEOUT_SECONDS": "1800",
    "A23_BATCH_HISTORY_LIMIT": "100",
    "A23_MAX_UPLOAD_BYTES": str(20 * 1024 * 1024),
    "PYTHON_DOTENV_DISABLED": "1",
})
# Ignore deployment credentials and provider selection in the test process.
for _var in tuple(os.environ):
    if _var.startswith(("DEEPSEEK_", "KIMI_", "LANGCHAIN_", "OPENAI_", "LOCAL_LLM_",
                        "A23_LLM_", "A23_DEEPSEEK_", "A23_OPENAI_", "A23_KIMI_", "A23_LOCAL_", "A23_ACTIVE_")):
        os.environ.pop(_var)

from backend import local_config
local_config.CONFIG_PATH = TEST_ROOT / "models.json"
local_config.TOKEN_PATH = TEST_ROOT / ".a23_token"


@contextmanager
def offline_network():
    """Block real connections, including requests to a local model service."""
    # Windows asyncio builds its wakeup pipe with socketpair(), implemented
    # using connect() on loopback. Only that synchronous call may connect.
    creating_pair = ContextVar("creating_pair", default=False)
    original_pair = socket.socketpair
    original_connect = socket.socket.connect

    def socketpair(*args, **kwargs):
        token = creating_pair.set(True)
        try:
            return original_pair(*args, **kwargs)
        finally:
            creating_pair.reset(token)

    def connect(sock, address):
        if os.name == "nt" and creating_pair.get():
            return original_connect(sock, address)
        raise AssertionError("Tests require a mock transport")

    with patch.object(socket, "socketpair", socketpair), patch.object(socket.socket, "connect", connect):
        yield


def api_client(app, *, authenticated=True, **client_options):
    from fastapi.testclient import TestClient
    options = {"use_uvloop": True} if importlib.util.find_spec("uvloop") else {}
    headers = {"Authorization": "Bearer " + os.environ["A23_API_TOKEN"]} if authenticated else {}
    return TestClient(app, headers=headers, backend_options=options, **client_options)


@lru_cache(maxsize=1)
def load_test_app():
    from backend.learning.service import LearningService
    with patch("backend.learning.service.LearningService", return_value=LearningService(TEST_ROOT)):
        import main
    from backend.embedded import docx_backend
    docx_backend.docx_BATCH_SUMMARY_DIR = TEST_ROOT / "batch_summaries"
    from backend.database import engine
    if Path(engine.url.database).parent != TEST_ROOT:
        raise RuntimeError("回归必须使用临时数据库")
    return main
