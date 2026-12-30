"""Shared bounds and selection syntax for the local PDF tools."""
import re
import threading
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from io import BytesIO
from weakref import WeakSet


# PDFium is process-wide, including when the toolbox is embedded. Handles belong
# to one request, but *every* native access (also creation and teardown) is serial.
# Don't hold the lock across a document loop, a generator yield or external work.
_pdfium_lock = threading.Lock()


# Only a validated, unchanged upload can be handed to an editor. The same
# mutable pypdf document must never be returned to two different consumers.
_source_scope = ContextVar("pdf_source_scope", default=None)
_MAX_HANDOFF_FILES = 4
_MAX_HANDOFF_BYTES = 32 * 1024 * 1024


class _SourceReaders:
    def __init__(self):
        self.owner = threading.get_ident()
        self.pending = []
        self.size = 0
        # Track cleanup without pinning every parsed object in a large batch.
        self.live = WeakSet()


def _owned_scope():
    scope = _source_scope.get()
    if scope is not None and scope.owner == threading.get_ident():
        return scope


@contextmanager
def reader_scope():
    """A synchronous request owns its readers until consumption or teardown."""
    scope = _SourceReaders()
    token = _source_scope.set(scope)
    try:
        yield
    finally:
        _source_scope.reset(token)
        scope.owner = None  # Also invalidate any copied execution context.
        with ExitStack() as cleanup:
            for reader in list(scope.live):
                cleanup.callback(reader.stream.close)
                cleanup.callback(reader.close)
            scope.pending.clear()
            scope.live.clear()


@contextmanager
def validation_reader(data, *, handoff):
    """Offer only successfully validated, plain upload bytes for one later use."""
    from pypdf import PdfReader
    with ExitStack() as cleanup:
        stream = cleanup.enter_context(BytesIO(data))
        reader = cleanup.enter_context(closing(PdfReader(stream)))
        yield reader
        scope = _owned_scope()
        if (handoff and scope is not None and not reader.is_encrypted
                and len(scope.pending) < _MAX_HANDOFF_FILES
                and scope.size + len(data) <= _MAX_HANDOFF_BYTES):
            scope.pending.append((data, reader))
            scope.size += len(data)
            scope.live.add(reader)
            cleanup.pop_all()  # Ownership passes to the request.


def source_reader(data):
    """Consume a validated reader once, otherwise parse a fresh document."""
    scope = _owned_scope()
    if scope is not None:
        # The same bytes object can back two uploads. Each gets its own reader.
        for index, (raw, reader) in enumerate(scope.pending):
            if raw is data:
                scope.pending.pop(index)
                scope.size -= len(data)
                return reader
    from pypdf import PdfReader
    stream = BytesIO(data)
    try:
        reader = PdfReader(stream)
    except BaseException:
        stream.close()
        raise
    if scope is not None:
        scope.live.add(reader)
    return reader


@contextmanager
def source_view(data):
    """Close immediately after read-only work, even outside the HTTP router."""
    reader = source_reader(data)
    scope = _owned_scope()
    if scope is not None:
        scope.live.discard(reader)
    with reader.stream, closing(reader):
        yield reader


@contextmanager
def pdfium_document(data, *, forms=False):
    """Open and close under the shared lock. Callers lock each use of doc."""
    with _pdfium_lock:
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(data)
    try:
        with _pdfium_lock:
            if forms:
                doc.init_forms()
            count = len(doc)
        yield doc, count
    finally:
        with _pdfium_lock:
            doc.close()


@contextmanager
def pdfium_page(doc, index):
    """For page handles that must survive unlocked work between native calls."""
    with _pdfium_lock:
        page = doc[index]
    try:
        yield page
    finally:
        with _pdfium_lock:
            page.close()


def bitmap_image(bitmap, crop=None):
    """Called under _pdfium_lock. Detach PIL pixels before closing their owner."""
    with closing(bitmap), bitmap.to_pil() as image:
        return image.crop(crop) if crop is not None else image.copy()


# The PDF queue has its own lifetime and never uses extraction tasks or SQLite.
current_job = ContextVar("pdf_tool_job", default=None)

# These are the only values the review index may expose. Index 0 is a
# document-level issue; the remaining offsets are one-based page numbers.
REVIEW_TYPES = frozenset(("image", "amount", "footer", "layer", "shift", "mark", "ocr", "unread"))


def review(kind, page, count=1):
    summary = getattr(current_job.get(), "review", None)
    if summary is None or kind not in REVIEW_TYPES or type(page) is not int or not 0 <= page <= 1000:
        return
    if type(count) is not int or count <= 0:
        return
    counts = summary.setdefault(kind, [])
    if len(counts) <= page:
        counts.extend([0] * (page+1-len(counts)))
    counts[page] = min(1_000_000, counts[page] + count)


def warn(message):
    """Add bounded conversion notes, scoped to the active request."""
    job = current_job.get()
    notes = getattr(job, "notes", None)
    if notes is not None:
        note = str(message).strip()[:140]
        if note and note not in notes and len(notes) < 200:
            notes.append(note)


def checkpoint(done=None, total=None):
    job = current_job.get()
    if job is None:
        return
    if job.cancelled.is_set():
        raise InterruptedError("PDF job cancelled")
    if done is not None and total:
        step = job.base + job.span * min(max(done / total, 0), 1)
        job.progress = max(job.progress, min(99, int(step)))


def file_progress(index, count):
    job = current_job.get()
    if job is not None:
        job.base, job.span = 5 + 90 * index / count, 90 / count
        checkpoint(0, 1)


def page_numbers(spec: str, total: int) -> list[int]:
    """Read one-based inclusive ranges, preserving the user's order once per page."""
    if not 1 <= total <= 1000 or not isinstance(spec, str) or len(spec) > 8192:
        raise ValueError("请检查页码，文档须包含 1 至 1000 页。")
    if not spec.strip():
        return list(range(total))
    result = {}
    for part in re.split(r"[,，、]", spec):
        match = re.fullmatch(r"\s*([1-9][0-9]{0,3})(?:\s*[-–－]\s*([1-9][0-9]{0,3}))?\s*", part)
        if not match:
            raise ValueError("请按 1,3-5 的格式填写页码。")
        first = int(match[1])
        last = int(match[2] or first)
        if not first <= last <= total:
            raise ValueError(f"页码范围无效，文档共 {total} 页。")
        result.update(dict.fromkeys(range(first - 1, last)))
    return list(result)
