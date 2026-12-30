"""Validate uploaded documents and confine history operations to one directory."""
import asyncio
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar, copy_context
import json
import logging
import math
import os
import ntpath
from pathlib import Path, PureWindowsPath
import re
import stat
import uuid
from tempfile import mkstemp
import threading
import time
from zipfile import BadZipFile, ZipFile

from fastapi import BackgroundTasks, HTTPException
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from backend import layout
from backend.local_config import PROJECT_ROOT

SOURCE_TYPES = {'.xlsx', '.docx', '.pdf', '.txt', '.md', '.csv', '.json', '.html', '.htm'}
TEMPLATE_TYPES = {'.xlsx', '.docx'}
PARSE_TEMPLATE_TYPES = TEMPLATE_TYPES | {'.pdf'}

_UPLOAD_MIME_TYPES = {
    '.xlsx': {'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'application/vnd.ms-excel', 'application/zip'},
    '.docx': {'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'application/msword', 'application/zip'},
    '.pdf': {'application/pdf', 'application/x-pdf'},
    '.csv': {'text/csv', 'text/plain', 'application/csv', 'application/vnd.ms-excel'},
    '.md': {'text/markdown', 'text/x-markdown', 'text/plain'},
    '.txt': {'text/plain'}, '.json': {'application/json', 'text/json', 'text/plain'},
    '.html': {'text/html', 'text/plain'}, '.htm': {'text/html', 'text/plain'},
}


def _positive_limit(key, default, maximum):
    value = os.getenv(key, '')
    if re.fullmatch(r'[1-9][0-9]{0,9}', value) and int(value) <= maximum:
        return int(value)
    return default


def max_upload_bytes():
    return _positive_limit('A23_MAX_UPLOAD_BYTES', 20 * 1024 * 1024, 512 * 1024 * 1024)


def max_batch_files():
    return _positive_limit('A23_MAX_BATCH_FILES', 20, 1000)


def directory_ok(path):
    """Check all components before resolving a configured path or descending into it."""
    if '..' in path.parts:
        return False
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISDIR(info.st_mode) or part.is_symlink()
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
    return True


def history_dir():
    configured = Path(os.getenv('HISTORY_FILE_DIR') or 'test_files')
    if not directory_ok(PROJECT_ROOT / configured):
        raise HTTPException(409, 'Invalid history file path.')
    base = (PROJECT_ROOT / configured).resolve()
    if PROJECT_ROOT.is_relative_to(base):
        raise ValueError('The history directory cannot contain the project root.')
    if not configured.is_absolute() and not base.is_relative_to(PROJECT_ROOT):
        raise ValueError('Relative history paths must be inside the project directory.')
    base.mkdir(parents=True, exist_ok=True)
    return base


def safe_filename(value):
    name = str(value or '').strip()
    reserved = ntpath.isreserved(name) if hasattr(ntpath, 'isreserved') else PureWindowsPath(name).is_reserved()
    if (not name or name.startswith('.') or name.endswith('.') or re.search(r'[\ud800-\udfff]', name)
            or len(name.encode()) > 255
            or re.search(r'[/\\<>:"|?*\x00-\x1f\x7f]', name) or reserved):
        raise HTTPException(400, 'Invalid file name.')
    return name


def anchored_path(directory, filename):
    base = Path(directory)
    if not directory_ok(base):
        raise HTTPException(400, 'Invalid file path.')
    return _child_path(base.resolve(), filename)


def _child_path(base, filename):
    """Accept one ordinary, singly linked child in an already checked directory."""
    candidate = base / safe_filename(filename)
    if candidate.name != filename:
        raise HTTPException(400, 'Invalid file name.')
    try:
        info = candidate.lstat()
    except FileNotFoundError:
        return candidate
    except OSError:
        raise HTTPException(400, 'Invalid file path.') from None
    if (candidate.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise HTTPException(400, 'Invalid file path.')
    return candidate


def history_path(filename, *, existing=False):
    from backend.storage_cleanup import is_database_file

    path = _child_path(history_dir(), filename)
    if is_raw_debug_file(path.name) or is_database_file(path):
        raise HTTPException(404, 'File not found.')
    if existing and not path.is_file():
        raise HTTPException(404, 'File not found.')
    return path


def download_history_file(filename):
    path = history_path(filename, existing=True)
    return FileResponse(path, filename=path.name)


def history_files(*, include_raw=False):
    from backend.storage_cleanup import database_files, is_database_file

    base = history_dir()
    reserved = database_files()
    for item in base.iterdir():
        if not include_raw and is_raw_debug_file(item.name):
            continue
        try:
            path = _child_path(base, item.name)
        except HTTPException:
            continue
        if path.is_file() and not is_database_file(path, reserved):
            yield path


def is_raw_debug_file(name):
    return name.casefold().endswith('_raw_llm.txt')


def write_debug_raw(task_id, data, engine_name):
    if os.getenv('WRITE_DEBUG_RAW') != '1':
        return
    from backend.llm_gateway import task_result_json
    try:
        directory = PROJECT_ROOT / 'debug_logs'
        if directory.is_symlink() or directory.resolve().is_relative_to(history_dir()):
            raise ValueError('The debug directory must be outside the history directory.')
        directory.mkdir(mode=0o700, exist_ok=True)
        path = anchored_path(directory, f'{task_id}_raw_llm.txt')
        content = task_result_json(data, engine_name)
        # Avoid persisting credential fields from a document or an echoed header, even
        # when the value differs from the credential used for this request.
        if re.search(r'\b(?:api[_-]?key|authorization|bearer)\b', content, re.I):
            content = '[Debug content containing credentials redacted]'
        fd, temp = mkstemp(dir=directory, prefix='.raw-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(content)
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)
    except (OSError, ValueError, HTTPException):
        logging.getLogger(__name__).warning('Could not write the private model debug file.')


def stored_history_path(value):
    """Accept current absolute paths and legacy project-relative task records."""
    from backend.storage_cleanup import is_database_file

    path = Path(value or '')
    base = history_dir()
    if path.is_absolute():
        valid_parent = path.parent == base
    else:
        valid_parent = (path.parent in {Path('.'), Path('test_files')}
                        or (PROJECT_ROOT / path.parent).resolve() == base)
    if not valid_parent or '..' in path.parts:
        raise HTTPException(400, 'Invalid history file path.')
    candidate = _child_path(base, path.name)
    if is_raw_debug_file(candidate.name) or is_database_file(candidate):
        raise HTTPException(400, 'Invalid history file path.')
    return candidate


_OFFICE_BYTES = 256 * 1024 * 1024
_OFFICE_PARTS = 4096


def validate_office_archive(source, extension):
    """Bound the package before the Office libraries materialize XML or shared strings."""
    member = {'.docx': 'word/document.xml', '.pptx': 'ppt/presentation.xml'}.get(extension, 'xl/workbook.xml')
    try:
        with ZipFile(source) as archive:
            archive.getinfo('[Content_Types].xml')
            archive.getinfo(member)
            parts = archive.infolist()
            if (len(parts) > _OFFICE_PARTS or sum(item.file_size for item in parts) > _OFFICE_BYTES
                    or any(item.file_size > _OFFICE_BYTES // 2 for item in parts)):
                raise HTTPException(413, 'The expanded Office document exceeds the safety limit.')
            names = set()
            for item in parts:
                name = item.orig_filename
                if (item.flag_bits & 1 or not name or name.startswith('/') or '\\' in name
                        or ':' in name or '\x00' in name or '..' in name.split('/') or name in names):
                    raise ValueError
                names.add(name)
    except (BadZipFile, KeyError, UnicodeError, ValueError, NotImplementedError):
        raise HTTPException(415, 'The file contents do not match the Office document type.') from None


def validate_upload(upload, allowed=SOURCE_TYPES):
    name = safe_filename(upload.filename)
    if is_raw_debug_file('_' + name):
        raise HTTPException(400, 'This file name is reserved for internal use.')
    ext = Path(name).suffix.lower()
    mime = (upload.content_type or '').partition(';')[0].strip().lower()
    if ext not in allowed or (mime not in {'', 'application/octet-stream'} and mime not in _UPLOAD_MIME_TYPES[ext]):
        raise HTTPException(415, 'Unsupported file type.')
    stream = upload.file
    size = stream.seek(0, os.SEEK_END)
    stream.seek(0)
    if size == 0:
        raise HTTPException(400, 'The uploaded file is empty.')
    if size > max_upload_bytes():
        raise HTTPException(413, 'The file exceeds the upload size limit.')
    try:
        header = stream.read(1024)
        if ext in TEMPLATE_TYPES:
            validate_office_archive(stream, ext)
        elif ext == '.pdf':
            if not header.startswith(b'%PDF-'):
                raise HTTPException(415, 'The file contents do not match the PDF format.')
        elif not header.startswith((b'\xff\xfe', b'\xfe\xff')) and re.search(rb'[\x00-\x08\x0e-\x1f]', header):
            raise HTTPException(415, 'The file contents do not match the text format.')
    finally:
        stream.seek(0)
    return name


def copy_upload(upload, output):
    total = 0
    limit = max_upload_bytes()
    while chunk := upload.file.read(64 * 1024):
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, 'The file exceeds the upload size limit.')
        output.write(chunk)


def save_upload_at(upload_file, destination, allowed=SOURCE_TYPES):
    validate_upload(upload_file, allowed)
    path = stored_history_path(destination)
    created = None
    try:
        with path.open('xb') as output:
            created = os.fstat(output.fileno())
            copy_upload(upload_file, output)
    except BaseException:
        # Buffered writes can fail on close. Only discard our own partial file,
        # never an existing destination or a replacement at the same path.
        if created is not None and created.st_ino:
            try:
                if os.path.samestat(created, path.lstat()):
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logging.getLogger(__name__).warning('Could not remove an incomplete upload.')
        raise
    return str(path)


def save_upload(upload, prefix, allowed=SOURCE_TYPES):
    filename = f'{safe_filename(prefix)}_{safe_filename(upload.filename)}'
    return save_upload_at(upload, filename, allowed)


TASK_TIMEOUT_MESSAGE = 'Task timed out. Retry extraction.'
current_parse = ContextVar('current_parse', default=None)
_STATUS_CATEGORIES = {'cancelled': 'cancelled', 'timed_out': 'timeout', 'interrupted': 'interrupted'}
_ERROR_CATEGORIES = frozenset({
    'budget_exceeded',
    'rate_limit', 'network', 'file_format', 'template_mismatch', 'cancelled', 'timeout', 'interrupted', 'model', 'unknown',
})


def classify_error(error, status='error'):
    """Return a safe category for current failures and recognizable legacy diagnostics."""
    from backend.model_endpoint import InvalidModelConfig
    from backend.parser import DocumentReadError

    if status in _STATUS_CATEGORIES:
        return _STATUS_CATEGORIES[status]
    if isinstance(error, str) and error.lstrip().startswith('{'):
        try:
            error = json.loads(error)
        except (ValueError, RecursionError):
            return 'unknown'
    if isinstance(error, dict):
        category = error.get('error_category')
        message = error.get('error') or error.get('message')
    else:
        category = getattr(error, 'category', None)
        message = str(error) if isinstance(error, BaseException) else error
    if isinstance(category, str) and category in _ERROR_CATEGORIES:
        return category
    text = message.strip().casefold() if isinstance(message, str) else ''
    if text in ('daily model request budget reached.', 'daily model token budget reached.',
                'invalid daily model budget configuration.'):
        return 'budget_exceeded'
    if getattr(error, 'status_code', None) == 429 or 'http 429' in text or 'rate limit' in text:
        return 'rate_limit'
    if isinstance(error, TimeoutError) or 'timed out' in text or 'request timeout' in text:
        return 'timeout'
    if isinstance(error, ConnectionError) or text in {
        'the model service request failed.', 'could not connect to the model service.', 'connection error.',
    }:
        return 'network'
    if 'template' in text or 'no matching column headers' in text:
        return 'template_mismatch'
    if isinstance(error, (DocumentReadError, BadZipFile, UnicodeError)) or text.startswith((
            'could not read the ', 'could not decode the text file', 'no readable ', 'unsupported file ',
            'the word document has no readable', 'the excel workbook ', 'the pdf file ')):
        return 'file_format'
    if isinstance(error, InvalidModelConfig) or text.startswith((
                        'the cloud api key is missing', 'the model name is missing',
                        'model service request failed', 'the model returned ', 'the model service ',
                        'could not parse json from the model response', 'parsing failed. model settings')):
        return 'model'
    return 'unknown'


def max_concurrent_tasks():
    value = os.getenv('A23_MAX_CONCURRENT_TASKS', '4')
    return int(value) if re.fullmatch(r'[1-9]|1[0-6]', value) else 4


class _ParseQueue:
    """FIFO for ready readers across requests, including different ASGI loops."""
    def __init__(self):
        self._lock = threading.Lock()
        self._waiting = {}
        self._running = 0

    def _wake_next(self):
        while self._waiting and self._running < max_concurrent_tasks():
            event, (loop, _) = next(iter(self._waiting.items()))
            try:
                loop.call_soon_threadsafe(event.set)
                break
            except RuntimeError:  # A request's loop closed during shutdown.
                self._waiting.pop(event)

    def waiting_ids(self):
        """Only readers that reached acquire() have a place in this process's FIFO."""
        with self._lock:
            return tuple(task_id for _, task_id in self._waiting.values())

    def has_running_tasks(self):
        with self._lock:
            return self._running > 0

    def busy(self):
        """Check both states atomically during shutdown."""
        with self._lock:
            return self._running > 0 or bool(self._waiting)

    async def acquire(self, task_id):
        from backend.database import task_has_status
        event = asyncio.Event()
        with self._lock:
            self._waiting[event] = (asyncio.get_running_loop(), task_id)
        try:
            while True:
                with self._lock:
                    if next(iter(self._waiting)) is event and self._running < max_concurrent_tasks():
                        self._running += 1
                        return True
                # Cancellation may come from another process. Don't hold a
                # worker thread or database connection while waiting.
                if not await run_in_threadpool(task_has_status, task_id, 'queued'):
                    return False
                try:
                    await asyncio.wait_for(event.wait(), timeout=0.75)
                except asyncio.TimeoutError:
                    pass
                event.clear()
        finally:
            with self._lock:
                self._waiting.pop(event, None)
                self._wake_next()

    def release(self):
        with self._lock:
            self._running -= 1
            self._wake_next()


_parse_queue = _ParseQueue()


def queue_positions(db):
    """Exclude cancellations that have not yet woken their waiting coroutine."""
    from sqlalchemy import select
    from backend.database import ParseTask

    waiting = _parse_queue.waiting_ids()
    live = set()
    for i in range(0, len(waiting), 500):
        live.update(db.scalars(select(ParseTask.task_id).where(
            ParseTask.task_id.in_(waiting[i:i + 500]), ParseTask.status == 'queued')))
    return {task_id: i for i, task_id in enumerate((key for key in waiting if key in live), 1)}


def task_timeout_seconds():
    try:
        seconds = float(os.getenv('A23_TASK_TIMEOUT_SECONDS', '1800'))
    except ValueError:
        return 1800.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 1800.0


class _ParseRun:
    def __init__(self, task_id):
        self.task_id = task_id
        self.stop = threading.Event()
        self.deadline = time.monotonic() + task_timeout_seconds()

    def stopped(self):
        return self.stop.is_set() or time.monotonic() >= self.deadline


def ensure_parse_active():
    """Chunk workers inherit this context, including the shared stop event."""
    run = current_parse.get()
    if run:
        from backend.database import task_processing
        if run.stopped() or not task_processing(run.task_id):
            raise TimeoutError('Parsing has stopped.')


async def _watch_parse(worker, args, options, late_cleanup, source_sheet=''):
    from backend.database import (SessionLocal, start_queued_task, task_processing, update_task,
                                  worker_storage_failure)
    from backend.database_maintenance import worker_guard
    from backend.storage_errors import storage_error
    task_id = args[0]

    def fail(status, message):
        try:
            with SessionLocal() as db:
                payload = json.dumps({'code': status, 'error': message})
                update_task(db, task_id, status, payload, unless_cancelled=True)
        except Exception as exc:
            if not worker_storage_failure(task_id, 'processing', exc):
                raise

    acquired = launched = False
    try:
        # Claim atomically against cancellation. Start the deadline only now.
        acquired = await _parse_queue.acquire(task_id)
        if not acquired:
            return
        if not await run_in_threadpool(start_queued_task, task_id):
            return
        run = _ParseRun(task_id)
        loop = asyncio.get_running_loop()
        done = asyncio.Event()

        def execute():
            current_parse.set(run)
            try:
                with worker_guard(), layout.capture(source_sheet):
                    if not run.stopped() and task_processing(task_id):
                        worker(*args, **options)
            except Exception as exc:
                if not worker_storage_failure(task_id, 'processing', exc):
                    fail('error', 'The parser stopped unexpectedly. Retry extraction.')
            finally:
                try:
                    if run.stopped() and late_cleanup:
                        late_cleanup()
                finally:
                    # A blocked SDK call still occupies capacity after timeout.
                    _parse_queue.release()
                    try:
                        loop.call_soon_threadsafe(done.set)
                    except RuntimeError:
                        pass  # The request loop may already have closed.

        try:
            threading.Thread(target=copy_context().run, args=(execute,), daemon=True, name='a23-parse').start()
            launched = True
        except RuntimeError:
            await run_in_threadpool(fail, 'error', 'Could not start the parser. Retry later.')
            return
    except Exception as exc:
        # An exception escaping BackgroundTasks would strand all subsequent
        # files in this batch. Only absorb classified local storage failures.
        if not await run_in_threadpool(worker_storage_failure, task_id, 'queued', exc):
            raise
        return
    finally:
        if acquired and not launched:
            _parse_queue.release()

    while not run.stopped():
        try:
            await asyncio.wait_for(done.wait(), min(0.2, max(0, run.deadline - time.monotonic())))
            if not run.stopped():
                return
            break
        except asyncio.TimeoutError:
            try:
                active = await run_in_threadpool(task_processing, task_id)
            except Exception as exc:
                if storage_error(exc):
                    continue  # The worker may still finish before its deadline.
                raise
            if not active:
                run.stop.set()
                return
    run.stop.set()
    await run_in_threadpool(fail, 'timed_out', TASK_TIMEOUT_MESSAGE)


def queue_parse(readers, worker, task_id, source, engine, requirement, template_path, sheet_name=""):
    """Bind the sheet to this request, retaining the original worker call for other inputs."""
    options = {"sheet_name": sheet_name} if sheet_name else {}
    args = (task_id, source, engine, requirement, template_path)
    readers.add_task(_watch_parse, worker, args, options, getattr(readers, 'late_cleanup', None),
                     layout.source_sheet())


def parse_background_tasks(background_tasks, template_path, release_template):
    """Keep one request's template until all of its background readers finish."""
    if not template_path:
        return background_tasks
    readers = BackgroundTasks()
    released = threading.Event()

    # A Windows reader may have held the template open at the deadline.
    # Retry only after the entire request has released its shared template.
    def late_cleanup():
        if released.is_set():
            release_template(template_path)

    readers.late_cleanup = late_cleanup

    async def run_readers():
        try:
            await readers()
        finally:
            released.set()
            # A separate trailing background task would be skipped on an exception.
            # On Windows the remover may need to wait for a file lock to clear.
            if not await run_in_threadpool(release_template, template_path):
                logging.getLogger(__name__).warning('Could not remove a temporary parsing template.')

    background_tasks.add_task(run_readers)
    return readers


@contextmanager
def store_sources(files, template=None):
    """Remove files from a rejected batch or an unsuccessful database transaction."""
    if not files or len(files) > max_batch_files():
        raise HTTPException(400, 'The number of uploaded files is outside the allowed range.')
    with ExitStack() as rollback:
        template_path = ''
        if template is not None:
            template_path = save_upload(template, 'batch_template_' + uuid.uuid4().hex[:8], PARSE_TEMPLATE_TYPES)
            rollback.callback(Path(template_path).unlink, missing_ok=True)
        sources = []
        for index, upload in enumerate(files, 1):
            task_id = uuid.uuid4().hex[:8]
            try:
                path = save_upload(upload, task_id)
            except HTTPException as exc:
                if len(files) == 1:
                    raise
                # The ExitStack rolls back the whole submission. Identify the
                # source by position even when its name failed validation.
                raise HTTPException(exc.status_code, detail={
                    'message': exc.detail, 'file_index': index, 'submitted': 0,
                }) from exc
            rollback.callback(Path(path).unlink, missing_ok=True)
            sources.append((task_id, safe_filename(upload.filename), path))
        yield sources, template_path
        rollback.pop_all()
