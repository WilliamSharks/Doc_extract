"""Initialize an isolated runtime before any test imports a database-backed module."""
import atexit
from functools import lru_cache
import importlib.util
import os
from pathlib import Path
import secrets
import tempfile
from unittest.mock import patch

# Set the runtime paths before importing any backend, including the data writer.
_TEST_DIR = tempfile.TemporaryDirectory(prefix="a23-regression-")
atexit.register(_TEST_DIR.cleanup)
TEST_ROOT = Path(_TEST_DIR.name)
os.environ.update({
    "A23_DATABASE_URL": f"sqlite:///{TEST_ROOT / 'empty.db'}",
    "A23_SQLITE_TIMEOUT": "30",
    "HISTORY_FILE_DIR": str(TEST_ROOT / "files"),
    "WRITE_DEBUG_RAW": "0",
    "LLM_REQUEST_TIMEOUT": "120",
    "LLM_TEST_TIMEOUT": "30",
    "A23_API_TOKEN": secrets.token_urlsafe(32),
    "A23_CORS_ORIGINS": "",
    "A23_MAX_BATCH_FILES": "20",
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
    atexit.register(engine.dispose)
    return main
