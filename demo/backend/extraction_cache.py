"""Opt-in process-local cache for complete, verified extraction rows only."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import json
import os
import re
import secrets
from threading import Lock
from time import monotonic
from typing import NamedTuple

from backend import layout


class _Policy(NamedTuple):
    ttl: int
    entries: int
    capacity: int
    version: str


class _Key(NamedTuple):
    generation: int
    scope: bytes
    digest: bytes


_secret = secrets.token_bytes(32)
_scope = ContextVar("extraction_cache_scope", default=None)
_lock = Lock()
_entries = OrderedDict()
_size = _generation = 0
_policy = None


def _settings():
    if os.getenv("A23_EXTRACTION_CACHE") != "1":
        return None
    try:
        ttl = int(os.getenv("A23_EXTRACTION_CACHE_TTL_SECONDS") or "900")
        entries = int(os.getenv("A23_EXTRACTION_CACHE_MAX_ENTRIES") or "64")
        mib = int(os.getenv("A23_EXTRACTION_CACHE_MIB") or "32")
    except ValueError:
        return None
    if 0 < ttl <= 86400 and 0 < entries <= 4096 and 0 < mib <= 1024:
        return _Policy(ttl, entries, mib << 20, os.getenv("A23_EXTRACTION_CACHE_VERSION") or "1")
    return None


def _sync(*, reset=False):
    """Under the lock, invalidate in-flight writes as well as stored entries."""
    global _policy, _generation, _size
    current = _settings()
    if reset or _policy != current:
        _policy = current
        _generation += 1
        _entries.clear()
        _size = 0
    if _entries:
        now = monotonic()
        for key in [k for k, (expires, _) in _entries.items() if expires <= now]:
            _size -= len(_entries.pop(key)[1])
    return current


def clear():
    with _lock:
        _sync(reset=True)


@contextmanager
def request_scope(credential: bytes, client_scope: str = ""):
    """The service token and local session cookie can each be shared by many clients."""
    with _lock:
        policy = _sync()
    scope = None
    if credential and policy and client_scope != "off":
        # No client scope means isolated to this authenticated request (e.g. a batch).
        nonce = client_scope.encode() if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", client_scope) else secrets.token_bytes(32)
        scope = hmac.digest(_secret, credential + b"\0" + nonce, "sha256")
    token = _scope.set(scope)
    try:
        yield bool(policy)
    finally:
        _scope.reset(token)


def _fingerprint(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(256 * 1024), b""):
            digest.update(chunk)
    return os.path.splitext(path)[1].lower(), digest.hexdigest()


def make_key(path, filename, engine, instruction, template_path, sheet_name):
    scope = _scope.get()
    if not scope:
        return None
    with _lock:
        if not _sync():
            return None
        generation = _generation
    try:
        from backend.llm_gateway import model_kwargs_from_engine

        # Resolve opaque per-request handles. Never retain a handle, key, path or prompt.
        settings = {k: v for k, v in os.environ.items() if k.startswith(
            ("PDF_", "PARA_", "EXCEL_", "DOCX_", "TRACE_", "STRUCTURE_", "A23_COMPACT_ROWS", "LLM_MAX_"))}
        inputs = [filename, _fingerprint(path), _fingerprint(template_path) if template_path else None,
                  layout.source_sheet(), sheet_name, instruction, getattr(instruction, "original", instruction),
                  model_kwargs_from_engine(engine), settings]
        encoded = json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()
        return _Key(generation, scope, hmac.digest(_secret, encoded, "sha256"))
    except Exception:
        # A cache miss must not hide the normal reader's own diagnostics.
        return None


def _active(key):
    return _sync() and key.generation == _generation and key.scope == _scope.get()


def get(key):
    if key is None or layout.with_notices({}).get("reading_notices"):
        return None
    with _lock:
        if not _active(key) or key not in _entries:
            return None
        _entries.move_to_end(key)
        payload = _entries[key][1]
    # The task will mutate this copy with its own history, usage and review metadata.
    return dict(json.loads(payload), cache_hit=True)


def _cell_row(cell):
    """Recover the owning row of a Word, PDF or spreadsheet cell selector."""
    match = re.fullmatch(r"(t\d+-r\d+)-c\d+|(pdf:p\d+:t\d+:r\d+):c\d+", cell)
    if match:
        return match[1] or match[2]
    match = re.fullmatch(r"(.+!)[A-Z]+(\d+)", cell)
    return match[1] + match[2] if match else None


def _verified(result):
    from backend import quality_rules, result_quality
    from backend.embedded.excel_backend import excel__trace_text_contains_value

    if result.get("mode") != "rows" or any(result.get(k) for k in (
            "reading_notices", "truncated", "warnings", "error", "cache_hit", "task_id", "usage", "revision")):
        return False
    filters = result.get("requirement_filter", {})
    if layout.with_notices(result).get("reading_notices") or filters.get("warnings"):
        return False
    rows, columns, check = result["rows"], result["columns"], result["parse_validation"]
    if (not rows or not columns or check.get("ok") is not True or check.get("shape") != "rows"
            or check.get("count") != len(rows) or check.get("expected_rows", len(rows)) != len(rows)
            or result.get("row_count", len(rows)) != len(rows) or filters.get("after_count", len(rows)) != len(rows)
            or filters.get("output_row_count", len(rows)) != len(rows)
            or any(check.get(k) for k in ("unmapped_fields", "blank_cells", "blank_fields", "pending_fragments",
                                         "repeated_rows", "warnings", "errors"))):
        return False
    pdf = result.get("pdf_completeness_diagnostics", {})
    trace = result.get("pdf_trace_diagnostics", {})
    if (any(pdf.get(k) for k in ("chunk_errors", "skipped_chunks", "pending_fragments", "missing_grid_rows",
                                 "rejected_rows")) or pdf.get("aligned_table", {}).get("error")
            or trace.get("error") or trace.get("html_truncated")):
        return False
    if result.get("source_file_type") == "pdf" and not (
            trace.get("page_count") and (pdf.get("verified_pages") == trace["page_count"]
                                         or pdf.get("verified_prose_rows") == len(rows))):
        return False
    items = result["trace_items"]
    names = set(columns)
    native = result.get("extraction_method") in {"native_csv", "native_json"}
    document = result["source_document"]
    if (not document.get("html") or 'class="trace-source-truncated"' in document["html"]
            or len(names) != len(columns) or len(items) != len(rows) * len(columns)):
        return False
    schema, required = result_quality._schema(columns)
    rules = quality_rules.compile_rules([])
    signatures = {}
    # Readers emit evidence in row-major order. Reject clipped, ambiguous or missing cells.
    for index, row in enumerate(rows):
        if row.keys() != names or result_quality._inspect(row, schema, required, rules, signatures, index):
            return False
        anchors = set()
        for col, field in enumerate(columns):
            value = row[field]
            item = items[index * len(columns) + col]
            if (not isinstance(value, (str, int, float)) or not str(value).strip()
                    or item.get("row_index") != index or item.get("field") != field
                    or item.get("source_file") != result["source_file"] or item.get("ambiguous")
                    or item.get("value") != str(value).strip()):
                return False
            if item.get("source_selector") and item.get("source_row_selector"):
                if _cell_row(item["source_selector"]) != item["source_row_selector"]:
                    return False
                anchors.add(item["source_row_selector"])
                continue
            context = item.get("source_context") or item.get("quote", "")
            if (not item.get("source_block") or str(value).strip() not in context
                    or not native and not excel__trace_text_contains_value(context, value)):
                return False
            anchors.add(item["source_block"])
        if len(anchors) != 1:
            return False
    return True


def put(key, result):
    global _size
    if key is None:
        return False
    with _lock:
        if not _active(key):
            return False
        capacity = _policy.capacity
    try:
        # Each trace entry needs at least the field, value, file, row and locator keys.
        # Skip clearly oversized results before another full traversal or JSON encoding.
        if (len(result["source_document"]["html"]) + 64 * len(result["trace_items"]) > capacity
                or not _verified(result)):
            return False
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(payload) > capacity:
            return False
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError):
        return False
    with _lock:
        if not _active(key):
            return False
        if key in _entries:
            _size -= len(_entries.pop(key)[1])
        while len(_entries) >= _policy.entries or _size + len(payload) > capacity:
            _size -= len(_entries.popitem(last=False)[1][1])
        _entries[key] = (monotonic() + _policy.ttl, payload)
        _size += len(payload)
    return True
