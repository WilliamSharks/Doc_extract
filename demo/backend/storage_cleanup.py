"""Conservative cleanup of files in the application history and its private temp directory."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import ntpath
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time
from urllib.parse import unquote

from fastapi import HTTPException
from sqlalchemy import select

from backend import file_storage as storage
from backend.database import BatchResult, ParseBatch, ParseTask, ParseTaskOwner, SessionLocal


_DAYS = 30
_HOURS = 24
_TTL = 300
_PREVIEW_LIMIT = 32
_BUSY = "This file is still in use or referenced by saved results."
_EXPIRED = "The cleanup preview expired or is invalid. Preview the files again."
_UNSAFE = "The storage directory cannot be checked safely."
_LOCK = threading.RLock()
_active = Counter()
_previews = {}

# Keep recognition narrow. An extension alone does not establish ownership.
_ID = r"(?:[0-9a-f]{8}|[0-9a-f]{12}|[0-9a-f]{32})"
_IDS = re.compile(rf"(?<![0-9a-f]){_ID}(?![0-9a-f])")
_UPLOAD = re.compile(rf"({_ID})_(.+)")
_TEMPLATE = re.compile(rf"(?:(?:batch_template|batch)_[0-9a-f]{{8}}|(?:template|temp)_{_ID}_[0-9a-f]{{8}})_.+")
_WORD_TEMP = re.compile(r"\.word-[a-z0-9_]{8}")
_LEARNING_TEMP = re.compile(r"a23_learning_[a-z0-9_]{8}\.[a-z]+")
_RESULT = re.compile(
    rf"(?:(?:smart_extraction_results|extraction_results|batch_export|批量导出汇总)_{_ID}"
    rf"|(?:combined_results|多源融合汇总)_{_ID}_.+|(?:batch_)?{_ID}_(?:(?:filled|已填充)_.+|台账)"
    rf"|(?:edited|编辑处理)_.+_[0-9a-f]{{8}})\.(?:xlsx|docx|doc)"
)


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _directory_ok(path):
    """Check each component before resolving a configured path or descending into it."""
    if ".." in path.parts:
        return False
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if _link(info) or not stat.S_ISDIR(info.st_mode) or part.is_symlink():
            return False
    return True


def _root():
    configured = storage.PROJECT_ROOT / (os.getenv("HISTORY_FILE_DIR") or "test_files")
    # A server setting must never turn a general temp directory into an app-owned directory.
    forbidden = {Path(configured.anchor), Path.home(), Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")}
    forbidden.update(Path(os.environ[key]) for key in ("TEMP", "TMP", "TMPDIR") if os.getenv(key))
    if os.name == "nt":
        forbidden.add(Path(os.getenv("SystemRoot", r"C:\Windows")) / "Temp")
        forbidden.add(Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Temp")
    try:
        if not _directory_ok(configured) or configured in forbidden:
            raise HTTPException(409, _UNSAFE)
        root = storage.history_dir()
        if root in forbidden or not _directory_ok(root):
            raise HTTPException(409, _UNSAFE)
        return root
    except (OSError, ValueError) as exc:
        raise HTTPException(409, _UNSAFE) from exc


def temp_dir():
    directory = _root() / ".a23-temp"
    try:
        if not _directory_ok(directory):
            raise HTTPException(409, _UNSAFE)
        directory.mkdir(mode=0o700, exist_ok=True)
        return directory
    except OSError as exc:
        raise HTTPException(409, _UNSAFE) from exc


@contextmanager
def active_temps(*paths):
    with _LOCK:
        _active.update(paths)
    try:
        yield
    finally:
        with _LOCK:
            for path in paths:
                _active[path] -= 1
                if not _active[path]:
                    del _active[path]


def _kind(path, private):
    name = path.name.casefold()
    ext = path.suffix.casefold()
    if private:
        return "temporary" if _LEARNING_TEMP.fullmatch(name) and ext in storage.SOURCE_TYPES else "other"
    if _RESULT.fullmatch(name):
        return "history"
    if _WORD_TEMP.fullmatch(name) or (_TEMPLATE.fullmatch(name) and ext in storage.PARSE_TEMPLATE_TYPES):
        return "temporary"
    if not storage.is_raw_debug_file(name) and _UPLOAD.fullmatch(name) and ext in storage.SOURCE_TYPES:
        return "uploads"
    return "other"


@dataclass(frozen=True)
class _File:
    path: Path
    kind: str
    size: int
    modified: int
    identity: tuple

    @property
    def name(self):
        return self.path.name

    def public(self):
        return {"name": self.name, "kind": self.kind, "bytes": self.size}


def _inspect(path, private=False):
    try:
        info = path.lstat()
        if (_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not info.st_ino or path.is_symlink()):
            return None
        parent = path.parent.lstat()
        if _link(parent) or not stat.S_ISDIR(parent.st_mode):
            return None
        if not _WORD_TEMP.fullmatch(path.name) and storage.safe_filename(path.name) != path.name:
            return None
        identity = (parent.st_dev, parent.st_ino, info.st_dev, info.st_ino, info.st_ctime_ns)
        return _File(path, _kind(path, private), info.st_size, info.st_mtime_ns, identity)
    except (OSError, ValueError, HTTPException):
        return None


def _files(root, *, include_private=True):
    """No recursion. The only second location is the app's own learning temp directory."""
    for path in root.iterdir():
        if item := _inspect(path):
            yield item
    private = root / ".a23-temp"
    if include_private and _directory_ok(private) and private.is_dir():
        for path in private.iterdir():
            if item := _inspect(path, private=True):
                yield item


def _references(raw, known, protected, *, index=False):
    """Consider nested legacy payloads, download URLs and paths as data, never as disk locations."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        if index:
            # There is no safe way to prove a source orphaned without its index.
            protected.update(known)
        elif isinstance(raw, str):
            # A damaged result body can still carry a filename alongside its separate task index.
            body = raw.casefold()
            decoded = unquote(raw).casefold()
            protected.update(key for key in known if key in body or key in decoded)
        return
    if index:
        # Legacy summary objects wrap the index. Even syntactically valid JSON
        # may have lost a task ID, in which case no deletion is safe.
        ids = value
        if isinstance(value, dict):
            ids = next((value[key] for key in ("task_ids", "jobs", "tasks") if key in value), None)
        if not isinstance(ids, list) or any(
                not isinstance(entry.get("task_id") if isinstance(entry, dict) else entry, (str, int))
                for entry in ids):
            protected.update(known)
            return
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            stack.extend(current.values())
            stack.extend(current.keys())
        elif isinstance(current, list):
            stack.extend(current)
        elif isinstance(current, (str, int)):
            text = str(current).strip().casefold()
            if text in known:
                protected.add(text)
            # Both # and % are legitimate characters in a local filename. Also
            # handle escaped download URLs with a query string or fragment.
            if any(ch in text for ch in ("/", "\\", "%", "#", "?")):
                literal = ntpath.basename(text.partition("?")[0])
                for name in (literal, literal.partition("#")[0]):
                    decoded = unquote(name).casefold()
                    protected.update({name, decoded} & known)
                text = unquote(text).casefold()
            if index or "/" in text or "\\" in text or "." in text or "," in text:
                protected.update(id_ for id_ in _IDS.findall(text) if id_ in known)


def _legacy_summaries(known, protected):
    # DOCX exports predating BatchResult use one private JSON index per batch.
    from backend.embedded.docx_backend import docx_BATCH_SUMMARY_DIR

    directory = Path(docx_BATCH_SUMMARY_DIR)
    try:
        if not _directory_ok(directory):
            protected.update(known)
            return
        if not directory.exists():
            return
        for path in directory.iterdir():
            if path.suffix.casefold() != ".json":
                continue
            item = _inspect(path)
            if not item or item.size > 32 * 1024 * 1024:
                protected.update(known)
                return
            with path.open("rb") as stream:
                if not os.path.samestat(os.fstat(stream.fileno()), path.lstat()):
                    protected.update(known)
                    return
                _references(stream.read(), known, protected, index=True)
            if _inspect(path) != item:
                protected.update(known)
                return
    except OSError:
        protected.update(known)


def _protected(db, files, *, explicit=None, success_id=None, expiry=False):
    """Link retries back to original uploads before evaluating all saved references."""
    if not files:
        return set()
    keys = {item.path: {item.name.casefold(), *_IDS.findall(item.name.casefold())} for item in files}
    known = {key for group in keys.values() for key in group}
    owners = {task_id.casefold() for task_id in db.scalars(select(ParseTaskOwner.task_id))}
    running = bool(owners)
    marked = set(owners)
    links = defaultdict(set)
    registered = set()
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=_DAYS)
    tasks = select(ParseTask.task_id, ParseTask.file_path, ParseTask.file_name, ParseTask.status,
                   (ParseTask.created_at < cutoff).label("expired"))
    for task in db.execute(tasks):
        identity = task.task_id.casefold()
        source = ntpath.basename(task.file_path or "").casefold()
        expected = f"{identity}_{task.file_name or ''}".casefold()
        status = (task.status or "").casefold()
        running |= status == "processing"
        registered.add(source)
        # A retry has a fresh task ID but shares the source_id and the old file.
        related = {identity, source, expected}
        if parsed := _UPLOAD.fullmatch(source):
            related.add(parsed[1])
        related.discard("")
        known.update(related)
        for key in related:
            links[key].update(related)
        # The explicit discard of a single, never-submitted upload is supported.
        # Failed sources otherwise require both the task and file to be old,
        # and may only expire through the preview flow after all references are gone.
        discard = status == "uploaded" and explicit and source == explicit.casefold()
        stale = expiry and task.expired and status in {"uploaded", "error", "interrupted", "timed_out", "cancelled"}
        if status not in {"parsed", "completed"} and not discard and not stale:
            marked.add(identity)

    for batch_id, jobs, template in db.execute(select(ParseBatch.batch_id, ParseBatch.jobs_json, ParseBatch.template_name)):
        marked.add(batch_id.casefold())
        if template:
            marked.add(ntpath.basename(template).casefold())
        _references(jobs, known, marked, index=True)
    for batch_id, ids in db.execute(select(BatchResult.batch_id, BatchResult.task_ids_json)):
        marked.add(batch_id.casefold())
        _references(ids, known, marked, index=True)
    # Do not load all large result bodies on every successful result poll.
    bodies = select(BatchResult.result_json)
    if success_id and len(links[success_id]) <= 2:
        bodies = bodies.where(BatchResult.result_json.contains(success_id, autoescape=True))
    for body in db.scalars(bodies.execution_options(yield_per=1)):
        _references(body, known, marked)
    _legacy_summaries(known, marked)
    pending = list(marked)
    while pending:
        key = pending.pop()
        for related in links.get(key, ()):
            if related not in marked:
                marked.add(related)
                pending.append(related)
    blocked = set()
    now = time.time_ns()
    for item in files:
        name = item.name.casefold()
        # store_sources writes before its transaction is registered. A concurrent
        # clear must not unlink a just-written upload in that interval.
        new_upload = _UPLOAD.fullmatch(name) and name not in registered and not _old_enough(item, now)
        if (keys[item.path] & marked or item.path in _active or new_upload
                or (running and _TEMPLATE.fullmatch(name))):
            blocked.add(item.path)
    return blocked


def _old_enough(item, now):
    seconds = _HOURS * 3600 if item.kind == "temporary" else _DAYS * 86400
    return item.modified <= now - seconds * 1_000_000_000


def _remove(item, root):
    """Only remove the same regular, unlinked file in the original directory."""
    private = item.path.parent != root
    try:
        if (item.path in _active or item.path.parent not in (root, root / ".a23-temp")
                or not _directory_ok(item.path.parent) or _inspect(item.path, private) != item):
            return "skipped"
        item.path.unlink()
        return "deleted"
    except FileNotFoundError:
        return "skipped"
    except OSError:
        return "failed"


@contextmanager
def _deleting(db):
    """Serialize the final reference check and removal against task registration on SQLite."""
    with _LOCK:
        connection = db.connection()
        reserve = connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction
        if reserve:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            if reserve:
                db.rollback()


def preview(db):
    root = _root()
    files = list(_files(root))
    protected = _protected(db, files, expiry=True)
    usage = {kind: {"count": 0, "bytes": 0} for kind in ("uploads", "temporary", "history", "other")}
    now = time.time_ns()
    candidates = []
    for item in files:
        usage[item.kind]["count"] += 1
        usage[item.kind]["bytes"] += item.size
        if item.kind != "other" and item.path not in protected and _old_enough(item, now):
            candidates.append(item)
    candidates.sort(key=lambda item: (item.kind, item.name.casefold()))
    token = secrets.token_urlsafe(32)
    with _LOCK:
        clock = time.monotonic()
        while _previews:
            first = next(iter(_previews))
            if len(_previews) < _PREVIEW_LIMIT and _previews[first][0] > clock:
                break
            del _previews[first]
        _previews[token] = (clock + _TTL, root, candidates)
    return {"usage": usage, "candidates": [item.public() for item in candidates], "token": token,
            "count": len(candidates), "bytes": sum(item.size for item in candidates), "protected": len(protected),
            "retention_days": _DAYS, "temporary_hours": _HOURS}


def cleanup(db, token):
    with _LOCK:
        plan = _previews.pop(token, None) if isinstance(token, str) else None
    if not plan or plan[0] <= time.monotonic() or plan[1] != _root():
        raise HTTPException(409, _EXPIRED)
    _, root, candidates = plan
    result = {"deleted": 0, "bytes": 0, "skipped": 0, "failed": 0}
    with _deleting(db):
        protected = _protected(db, candidates, expiry=True)
        now = time.time_ns()
        for item in candidates:
            outcome = "skipped"
            if item.path not in protected and _old_enough(item, now):
                outcome = _remove(item, root)
            result[outcome] += 1
            if outcome == "deleted":
                result["bytes"] += item.size
    return result


def delete_history(db, filename=None):
    """Legacy explicit actions share protection rules. A single unused upload may be discarded."""
    root = _root()
    single = filename is not None
    if single:
        path = storage.history_path(filename, existing=True)
        item = _inspect(path)
        if item is None:
            raise HTTPException(400, "Invalid file path.")
        files = [item]
    else:
        files = list(_files(root, include_private=False))
    deleted = []
    failed = skipped = 0
    with _deleting(db):
        protected = _protected(db, files, explicit=filename)
        now = time.time_ns()
        for item in files:
            # Explicit history management also covers old, unprefixed documents.
            blocked = (item.path in protected or item.path.suffix.casefold() not in storage.SOURCE_TYPES | {".doc"}
                       or (item.kind == "temporary" and not _old_enough(item, now)))
            state = "skipped" if blocked else _remove(item, root)
            if state == "skipped":
                skipped += 1
            elif state == "failed":
                failed += 1
            elif not storage.is_raw_debug_file(item.name):
                deleted.append(item.name)
    if single:
        if skipped:
            raise HTTPException(409, _BUSY)
        if failed:
            raise HTTPException(500, "The history file could not be deleted.")
        return {"message": "File deleted from history.", "filename": filename, "deleted": 1}
    return {"message": "History cleanup completed.", "deleted": len(deleted), "files": deleted,
            "skipped": skipped, "failed": failed}


def _successful_source(root, task_id, name, path):
    if not path or not name:
        return None
    try:
        source = storage.stored_history_path(path)
    except (ValueError, OSError, HTTPException):
        return None
    if source.parent != root or source.name != f"{task_id}_{name}":
        return None
    item = _inspect(source)
    return item if item and item.kind == "uploads" else None


def retain_success(db):
    """Compatibility endpoint only removes successfully processed, unreferenced originals."""
    result = {"message": "Uploaded files removed. Generated results kept.", "deleted": [], "skipped": []}
    if db is None:
        return result
    root = _root()
    with _deleting(db):
        tasks = select(ParseTask.task_id, ParseTask.file_name, ParseTask.file_path).where(
            ParseTask.status.in_(("parsed", "completed")))
        files = [item for task in db.execute(tasks) if (item := _successful_source(root, *task))]
        protected = _protected(db, files)
        for item in files:
            removed = item.path not in protected and _remove(item, root) == "deleted"
            result["deleted" if removed else "skipped"].append(item.name)
    return result


def release_source(task_id, file_path):
    """Best effort after a successful parse. A cleanup failure must never fail the task."""
    result = {"deleted": [], "skipped": []}
    if not file_path or not re.fullmatch(_ID, task_id or "", re.I):
        return result
    try:
        root = _root()
        path = storage.stored_history_path(file_path)
        if not path.name.startswith(task_id + "_") or not (item := _inspect(path)):
            return result
        with SessionLocal() as db:
            # Current batches are common and can be ruled out without loading any result body.
            member = select(ParseBatch.batch_id).where(ParseBatch.jobs_json.contains(task_id, autoescape=True))
            if db.scalar(member.limit(1)) is not None:
                result["skipped"].append(path.name)
                return result
            with _deleting(db):
                task = db.execute(select(ParseTask.file_name, ParseTask.file_path, ParseTask.status)
                                  .where(ParseTask.task_id == task_id)).first()
                if not task or task.status not in ("parsed", "completed"):
                    return result
                if _successful_source(root, task_id, task.file_name, task.file_path) != item:
                    return result
                protected = _protected(db, [item], success_id=task_id)
                removed = path not in protected and _remove(item, root) == "deleted"
                result["deleted" if removed else "skipped"].append(path.name)
    except Exception:
        logging.getLogger(__name__).warning("Could not check the uploaded source for cleanup.")
    return result
