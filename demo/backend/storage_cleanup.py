"""Conservative cleanup of files in the application history and its private temp directory."""
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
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
from sqlalchemy import case, delete, func, insert, literal, select, update
from sqlalchemy.exc import SQLAlchemyError

from backend import database, file_storage as storage
from backend.file_storage import directory_ok as _directory_ok
from backend.database import BatchResult, ParseBatch, ParseTask, ParseTaskOwner, SessionLocal, StorageCleanupAudit
from backend.storage_errors import storage_error


_AUDIT_LIMIT = 50
_EXPIRABLE = ("uploaded", "error", "interrupted", "timed_out", "cancelled")
_AUDIT_ERROR = "Could not record the cleanup. Refresh storage usage before trying again."
_TTL = 300
_PREVIEW_LIMIT = 32
_CHECKPOINT_FILES = 512
_MAX_CHECKPOINTS = 8
_MAX_SEGMENT = 4096
_BUSY = "This file is still in use or referenced by saved results."
_EXPIRED = "The cleanup preview expired or is invalid. Preview the files again."
_UNSAFE = "The storage directory cannot be checked safely."
_LOCK = threading.RLock()
_active = Counter()
_previews = {}

# Keep recognition narrow. An extension alone does not establish ownership.
_ID = r"(?:[0-9a-f]{8}|[0-9a-f]{12}|[0-9a-f]{32})"
_IDS = re.compile(rf"(?<![0-9a-f]){_ID}(?![0-9a-f])")
_PATH_MARKERS = re.compile(r"[/\\%#?]")
_UPLOAD = re.compile(rf"({_ID})_(.+)")
_TEMPLATE = re.compile(rf"(?:(?:batch_template|batch)_[0-9a-f]{{8}}|(?:template|temp)_{_ID}_[0-9a-f]{{8}})_.+")
_WORD_TEMP = re.compile(r"\.(?:word|a23-write)-[a-z0-9_]{8}")
_LEARNING_TEMP = re.compile(r"a23_learning_[a-z0-9_]{8}\.[a-z]+")
_RESULT = re.compile(
    rf"(?:(?:smart_extraction_results|extraction_results|batch_export|批量导出汇总)_{_ID}"
    rf"|(?:combined_results|多源融合汇总)_{_ID}_.+|(?:batch_)?{_ID}_(?:(?:filled|已填充)_.+|台账)"
    rf"|(?:edited|编辑处理)_.+_[0-9a-f]{{8}})\.(?:xlsx|docx|doc)"
)


@dataclass(frozen=True)
class _Retention:
    days: int
    hours: int
    fallbacks: tuple[str, ...]


def _retention():
    fallbacks = []

    def read(key, field, default, maximum):
        raw = os.getenv(key)
        if raw is None:
            return default
        # Bound digit count before conversion and reject signs, whitespace and non-ASCII digits.
        if re.fullmatch(r"[1-9][0-9]{0,3}", raw) and int(raw) <= maximum:
            return int(raw)
        fallbacks.append(field)
        return default

    days = read("A23_STORAGE_RETENTION_DAYS", "retention_days", 30, 3650)
    hours = read("A23_TEMP_RETENTION_HOURS", "temporary_hours", 24, 8760)
    return _Retention(days, hours, tuple(fallbacks))


def database_files(db=None):
    """Reserve local SQLite files even when the history folder also contains the database."""
    bind = database.engine if db is None else db.get_bind()
    if bind.dialect.name != "sqlite":
        return set()
    if db is None:
        url = bind.url
        raw = url.database
        if not raw or raw == ":memory:" or raw.startswith("file::memory:") or url.query.get("mode") == "memory":
            return set()
        if raw.startswith("file:") and url.query.get("uri") == "true":
            raw = unquote(raw[5:])
        paths = [Path(raw)]
    else:
        # SQLite reports the actual absolute location, including for URI and relative connections.
        paths = [Path(path) for _, kind, path in db.connection().exec_driver_sql("PRAGMA database_list")
                 if kind != "temp" and path]
    return {Path(str(base) + suffix) for path in paths for base in (path.absolute(), path.resolve())
            for suffix in ("", "-wal", "-shm", "-journal", "-workers.lock", "-maintenance.lock", "-cleanup.lock")}


def is_database_file(path, reserved=None):
    """Block reserved names before creation, plus existing aliases of an SQLite file."""
    if reserved is None:
        reserved = database_files()
    if not reserved:
        return False
    try:
        if path in reserved or path.resolve() in reserved:
            return True
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if info.st_nlink > 1:
        for target in reserved:
            try:
                if os.path.samestat(info, target.stat()):
                    return True
            except FileNotFoundError:
                continue
            except OSError:
                return True
    return False


def _database_usage(paths):
    sizes = {}
    for path in paths:
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and not _link(info):
            identity = (info.st_dev, info.st_ino) if info.st_ino else path
            sizes[identity] = info.st_size
    return {"count": len(sizes), "bytes": sum(sizes.values())}


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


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
            if _PATH_MARKERS.search(text):
                literal = ntpath.basename(text.partition("?")[0])
                for name in (literal, literal.partition("#")[0]):
                    decoded = unquote(name).casefold()
                    protected.update({name, decoded} & known)
                text = unquote(text).casefold()
            elif len(text) <= 8:
                # A bare eight-character ID was already matched above.
                # Shorter strings cannot contain an embedded ID. Always
                # decode escaped references before scanning for their IDs.
                continue
            if index or "/" in text or "\\" in text or "." in text or "," in text:
                for id_ in _IDS.findall(text):
                    if id_ in known:
                        protected.add(id_)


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


def _protected(db, files, *, explicit=None, success_id=None, expiry=False, policy=None):
    """Link retries back to original uploads before evaluating all saved references."""
    if not files:
        return set()
    keys = {}
    for item in files:
        name = item.name.casefold()
        keys[item.path] = (name, *_IDS.findall(name))
    known = {key for group in keys.values() for key in group}
    owners = {task_id.casefold() for task_id in db.scalars(select(ParseTaskOwner.task_id))}
    running = bool(owners)
    marked = set(owners)
    links = {}
    registered = set()
    policy = policy or _retention()
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=policy.days)
    # created_at follows result_json in the SQLite record. Reading it for
    # every successful task can walk the overflow pages of every saved result.
    # SQLite evaluates only the selected CASE branch. Still visit all source
    # identities so references through a retry cannot be lost.
    expired = case((func.lower(ParseTask.status).in_(_EXPIRABLE), ParseTask.created_at < cutoff),
                   else_=False) if expiry else literal(False)
    tasks = select(ParseTask.task_id, ParseTask.file_path, ParseTask.file_name, ParseTask.status,
                   expired.label("expired"))
    for task_id, path, name, task_status, expired_task in db.execute(tasks.execution_options(yield_per=128)):
        identity = task_id.casefold()
        source = ntpath.basename(path or "").casefold()
        expected = f"{identity}_{name or ''}".casefold()
        status = (task_status or "").casefold()
        running |= status in {"queued", "processing"}
        registered.add(source)
        # A retry has a fresh task ID but shares the source_id and the old file.
        related = {identity, source, expected}
        if parsed := _UPLOAD.fullmatch(source):
            related.add(parsed[1])
        related.discard("")
        known.update(related)
        # Most uploads have no retries. Let their aliases share one compact
        # tuple. Only a key shared by multiple tasks needs a mutable adjacency
        # set. Keep every direct link for the retry and legacy summary checks.
        aliases = tuple(related)
        for key in aliases:
            previous = links.get(key)
            if previous is None:
                links[key] = aliases
            elif isinstance(previous, tuple):
                links[key] = related.union(previous)
            else:
                previous.update(aliases)
        # The explicit discard of a single, never-submitted upload is supported.
        # Failed sources otherwise require both the task and file to be old,
        # and may only expire through the preview flow after all references are gone.
        discard = status == "uploaded" and explicit and source == explicit.casefold()
        stale = expiry and expired_task and status in _EXPIRABLE
        if status not in {"parsed", "completed"} and not discard and not stale:
            marked.add(identity)

    batches = select(ParseBatch.batch_id, ParseBatch.jobs_json, ParseBatch.template_name)
    for batch_id, jobs, template in db.execute(batches.execution_options(yield_per=128)):
        marked.add(batch_id.casefold())
        if template:
            marked.add(ntpath.basename(template).casefold())
        _references(jobs, known, marked, index=True)
    saved = select(BatchResult.batch_id, BatchResult.task_ids_json)
    for batch_id, ids in db.execute(saved.execution_options(yield_per=128)):
        marked.add(batch_id.casefold())
        _references(ids, known, marked, index=True)
    # Do not load all large result bodies on every successful result poll.
    bodies = select(BatchResult.result_json)
    if success_id and len(links.get(success_id, ())) <= 2:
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
    blocked = database_files(db).intersection(keys)
    now = time.time_ns()
    for item in files:
        aliases = keys[item.path]
        name = aliases[0]
        # store_sources writes before its transaction is registered. A concurrent
        # clear must not unlink a just-written upload in that interval.
        new_upload = _UPLOAD.fullmatch(name) and name not in registered and not _old_enough(item, now, policy)
        if (not marked.isdisjoint(aliases) or item.path in _active or new_upload
                or (running and _TEMPLATE.fullmatch(name))):
            blocked.add(item.path)
    return blocked


def _old_enough(item, now, policy):
    seconds = policy.hours * 3600 if item.kind == "temporary" else policy.days * 86400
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


def _count(stats, outcome, item):
    stats[outcome] += 1
    if outcome == "deleted":
        stats["bytes"] += item.size


def trim_audit(connection):
    table = StorageCleanupAudit.__table__
    expired = select(table.c.id).order_by(table.c.id.desc()).offset(_AUDIT_LIMIT).limit(1)
    connection.execute(delete(table).where(table.c.id <= expired.scalar_subquery(),
                                           table.c.status.is_distinct_from("running")))


def _write_audit(connection, statement):
    # A trigger can silently ignore an INSERT or UPDATE. In particular, a
    # lastrowid from an earlier operation is not proof of a durable intent.
    result = connection.execute(statement)
    if result.rowcount != 1:
        raise HTTPException(503, _AUDIT_ERROR)
    return result


@dataclass
class _CleanupProgress:
    """One cumulative row, including unvisited candidates as skipped until processed."""
    count: int
    audit_id: int | None = None
    deleted: int = 0
    failed: int = 0
    bytes: int = 0

    @property
    def counts(self):
        return dict(deleted=self.deleted, bytes=self.bytes, failed=self.failed,
                    skipped=self.count - self.deleted - self.failed)

    def save(self, connection, status, pending=None):
        table = StorageCleanupAudit.__table__
        values = dict(status=status, pending=pending, **self.counts)
        if self.audit_id is None:
            row = _write_audit(connection, insert(table).values(action="cleanup", **values))
            self.audit_id = row.inserted_primary_key[0]
        else:
            active = update(table).where(table.c.id == self.audit_id, table.c.action == "cleanup",
                                         table.c.status == "running")
            _write_audit(connection, active.values(**values))
        trim_audit(connection)


@contextmanager
def _reserved(db, *, audit=True):
    """Reserve the SQLite writer before rechecking references and preparing a manual audit."""
    outer = db.get_transaction()
    connection = db.connection()
    with _LOCK:
        sqlite = connection.dialect.name == "sqlite"
        reserved = sqlite and not connection.connection.driver_connection.in_transaction
        # Do not commit or roll back an explicit caller transaction or unrelated writes.
        own = ((reserved or not sqlite) and (not outer or outer.origin.name == "AUTOBEGIN")
               and not (db.new or db.dirty or db.deleted))
        try:
            if reserved:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            # Pending task references in an outer session must also protect their files.
            if not own:
                db.flush()
            yield connection, own
            if own:
                db.commit()
        except BaseException as exc:
            if own:
                db.rollback()
            if audit and isinstance(exc, (OSError, SQLAlchemyError)):
                raise (storage_error(exc) or HTTPException(503, _AUDIT_ERROR)) from exc
            raise


@contextmanager
def _deleting(db, action=None):
    with _reserved(db, audit=bool(action)) as (connection, _):
        stats = {"deleted": 0, "bytes": 0, "skipped": 0, "failed": 0}
        if action:
            table = StorageCleanupAudit.__table__
            row = _write_audit(connection, insert(table).values(action=action, **stats))
        yield stats
        if action:
            _write_audit(connection, update(table).where(table.c.id == row.inserted_primary_key[0]).values(**stats))
            trim_audit(connection)


def _recent_cleanups(db):
    table = StorageCleanupAudit.__table__.c
    rows = db.execute(select(table.created_at, table.action, table.status, table.deleted,
                             table.bytes, table.skipped, table.failed).where(
        table.action.in_(("cleanup", "clear", "delete", "retain_success", "vacuum"))
    ).order_by(table.id.desc()).limit(5))
    recent = []
    for item in rows:
        counts = {"deleted": item.deleted, "bytes": item.bytes, "skipped": item.skipped, "failed": item.failed}
        if all(isinstance(value, int) and value >= 0 for value in counts.values()):
            if item.action == "cleanup" and item.status in {"running", "interrupted"}:
                counts["status"] = item.status
            recent.append({"created_at": item.created_at.replace(tzinfo=timezone.utc).isoformat(),
                           "action": item.action, **counts})
    return recent


@dataclass(frozen=True)
class _Preview:
    expires: float
    root: Path
    database: set[Path]
    policy: _Retention
    candidates: list[_File]
    audit_id: int | None


def _preview_epoch(connection):
    """A preview opened during cleanup never authorizes a later retry."""
    table = StorageCleanupAudit.__table__.c
    last, running = connection.execute(select(
        func.max(table.id), func.max(case((table.status == "running", 1), else_=0))
    )).one()
    return None if running else last or 0


def _mark(salt, path):
    return hashlib.sha256(salt + os.fsencode(os.path.normcase(path))).hexdigest()


def _directory_mark(salt, folder):
    # A different configuration or replaced directory is not evidence of deletion.
    if not _directory_ok(folder):
        raise OSError
    info = folder.lstat()
    return _mark(salt + f"{info.st_dev}:{info.st_ino}:".encode(), folder)


def _manifest(root, candidates):
    """Commit names as salted digests only. Recovery never takes a path from the DB."""
    salt = secrets.token_bytes(16)
    groups = {}
    for kind, folder in (("main", root), ("temp", root / ".a23-temp")):
        sizes = {_mark(salt, item.path): item.size for item in candidates if item.path.parent == folder}
        if sizes:
            groups[kind] = [_directory_mark(salt, folder), sizes]
    if not groups:
        return None
    body = json.dumps([salt.hex(), groups], separators=(",", ":")).encode()
    return hashlib.sha256(body).digest() + body


def _missing(pending, skipped):
    """Count missing segment members only if the original directory is still readable."""
    if (not isinstance(pending, bytes) or len(pending) > 512 * 1024
            or pending[:32] != hashlib.sha256(pending[32:]).digest()):
        return 0, 0
    try:
        nonce, groups = json.loads(pending[32:])
        salt = bytes.fromhex(nonce)
        root = _root()
        missing = []
        for kind, folder in (("main", root), ("temp", root / ".a23-temp")):
            if kind not in groups:
                continue
            identity, sizes = groups[kind]
            if _directory_mark(salt, folder) != identity:
                continue
            # Keep replaced names, linked files and newly protected files out
            # of the freed totals. Do not use the candidate or expiry filters.
            for path in folder.iterdir():
                sizes.pop(_mark(salt, path), None)
            if _directory_mark(salt, folder) == identity:
                missing.extend(sizes.values())
        if (len(missing) <= min(skipped, _MAX_SEGMENT)
                and all(type(size) is int and size >= 0 for size in missing) and sum(missing) < 2**63):
            return len(missing), sum(missing)
    except (OSError, HTTPException) as exc:
        # Disk pressure or a sharing violation can prevent a complete scan.
        # Defer reconciliation rather than discard the committed manifest.
        failure = storage_error(exc)
        if failure and failure.status_code in (423, 507):
            raise failure from None
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        pass  # An unsafe or unreadable inventory cannot justify additional deletion counts.
    return 0, 0


def _recover(db, *, gate_held=False):
    from backend.database_maintenance import cleanup_gate

    table = StorageCleanupAudit.__table__
    query = select(table).where(table.c.action == "cleanup", table.c.status == "running")
    if db.connection().scalar(query.with_only_columns(table.c.id).limit(1)) is None:
        return
    try:
        gate = nullcontext() if gate_held else cleanup_gate(db)
    except BlockingIOError:
        return  # A live owner can be between checkpoints. Never infer a crash from age.
    with gate, _reserved(db) as (connection, own):
        if not own:
            return
        rows = connection.execute(query).all()
        for row in rows:
            deleted, freed = _missing(row.pending, row.skipped)
            if row.bytes + freed >= 2**63:
                deleted = freed = 0
            active = update(table).where(table.c.id == row.id, table.c.status == "running")
            _write_audit(connection, active.values(
                status="interrupted", pending=None, deleted=row.deleted + deleted,
                bytes=row.bytes + freed, skipped=row.skipped - deleted))
        trim_audit(connection)
        return bool(rows)


def recover_interrupted():
    """Startup and daily maintenance. Only the audit may change, never the files."""
    try:
        with SessionLocal() as db:
            _recover(db)
    except (HTTPException, OSError, SQLAlchemyError):
        logging.getLogger(__name__).warning("Cleanup audit recovery deferred until the next preview.")


def preview(db):
    from backend.database_maintenance import health
    try:
        _recover(db)
        audit_id = _preview_epoch(db.connection())
    except (OSError, SQLAlchemyError) as exc:
        raise (storage_error(exc) or HTTPException(503, _AUDIT_ERROR)) from None
    root = _root()
    policy = _retention()
    reserved = database_files(db)
    files = [item for item in _files(root) if item.path not in reserved]
    protected = _protected(db, files, expiry=True, policy=policy)
    usage = {kind: {"count": 0, "bytes": 0} for kind in ("uploads", "temporary", "history", "other")}
    usage["database"] = _database_usage(reserved)
    recent = _recent_cleanups(db)
    now = time.time_ns()
    candidates = []
    for item in files:
        usage[item.kind]["count"] += 1
        usage[item.kind]["bytes"] += item.size
        if item.kind != "other" and item.path not in protected and _old_enough(item, now, policy):
            candidates.append(item)
    candidates.sort(key=lambda item: (item.kind, item.name.casefold()))
    token = secrets.token_urlsafe(32)
    with _LOCK:
        clock = time.monotonic()
        while _previews:
            first = next(iter(_previews))
            if len(_previews) < _PREVIEW_LIMIT and _previews[first].expires > clock:
                break
            del _previews[first]
        _previews[token] = _Preview(clock + _TTL, root, reserved, policy, candidates, audit_id)
    return {"usage": usage, "candidates": [item.public() for item in candidates], "token": token,
            "count": len(candidates), "bytes": sum(item.size for item in candidates), "protected": len(protected),
            "retention_days": policy.days, "temporary_hours": policy.hours,
            "retention_fallbacks": list(policy.fallbacks), "recent_cleanups": recent,
            "database_health": health(db)}


def cleanup(db, token):
    from backend.database_maintenance import cleanup_gate

    with _LOCK:
        plan = _previews.pop(token, None) if isinstance(token, str) else None
    if (not plan or plan.expires <= time.monotonic() or plan.root != _root()
            or plan.policy != _retention() or plan.database != database_files(db)):
        raise HTTPException(409, _EXPIRED)
    try:
        gate = cleanup_gate(db)
    except BlockingIOError:
        raise HTTPException(409, _EXPIRED) from None
    except (OSError, SQLAlchemyError) as exc:
        raise (storage_error(exc) or HTTPException(503, _AUDIT_ERROR)) from None
    with gate:
        # A peer may still have an unused token from before another process
        # died. Reconcile before a second pass can change the evidence.
        if _recover(db, gate_held=True):
            raise HTTPException(409, _EXPIRED)
        return _confirmed_cleanup(db, plan)


def _confirmed_cleanup(db, plan):
    count = len(plan.candidates)
    progress = _CleanupProgress(count)
    # Prefer at most eight reference scans, but bound every recovery manifest.
    size = min(_MAX_SEGMENT, max(_CHECKPOINT_FILES, (count + _MAX_CHECKPOINTS - 1) // _MAX_CHECKPOINTS))
    for start in range(0, max(count, 1), size):
        with _reserved(db) as (connection, own):
            # Another process may have finished recovery already, leaving
            # no running row for _recover() to detect. Check under the writer
            # reservation before the first intent, never after our own writes.
            if start == 0 and (plan.audit_id is None or _preview_epoch(connection) != plan.audit_id):
                raise HTTPException(409, _EXPIRED)
            # Exclude files already missing or replaced before this segment.
            candidates = [item for item in plan.candidates[start:start + size]
                          if _inspect(item.path, item.path.parent != plan.root) == item]
            if not own:
                # Never unlink when a caller transaction prevents the journal
                # from being committed. Respect any uncommitted references.
                protected = _protected(db, candidates, expiry=True, policy=plan.policy)
                if any(item.path not in protected for item in candidates):
                    raise HTTPException(503, _AUDIT_ERROR)
                candidates = []
            try:
                pending = _manifest(plan.root, candidates)
            except OSError as exc:
                raise (storage_error(exc) or HTTPException(409, _UNSAFE)) from None
            progress.save(connection, "running", pending)
        interrupted = None
        with _reserved(db) as (connection, _):
            # A task may have registered after the durable intent was written.
            protected = _protected(db, candidates, expiry=True, policy=plan.policy)
            if (plan.expires <= time.monotonic() or plan.policy != _retention()
                    or plan.root != _root() or plan.database != database_files(db)):
                raise HTTPException(409, _EXPIRED)
            now = time.time_ns()
            try:
                for item in candidates:
                    outcome = "skipped"
                    if item.path not in protected and _old_enough(item, now, plan.policy):
                        outcome = _remove(item, plan.root)
                    if outcome == "deleted":
                        progress.deleted += 1
                        progress.bytes += item.size
                    elif outcome == "failed":
                        progress.failed += 1
            except BaseException as exc:
                # Unlinks cannot be rolled back. Save the completed counts
                # before propagating an interruption from the file loop.
                interrupted = exc
            status = "completed" if start + size >= count else "running"
            progress.save(connection, "interrupted" if interrupted is not None else status)
        if interrupted is not None:
            raise interrupted
    return progress.counts


def delete_history(db, filename=None):
    """Legacy explicit actions share protection rules. A single unused upload may be discarded."""
    root = _root()
    reserved = database_files(db)
    single = filename is not None
    if single:
        path = storage.history_path(filename, existing=True)
        if path in reserved:
            raise HTTPException(404, "File not found.")
        item = _inspect(path)
        if item is None:
            raise HTTPException(400, "Invalid file path.")
        files = [item]
    else:
        files = [item for item in _files(root, include_private=False) if item.path not in reserved]
    deleted = []
    with _deleting(db, "delete" if single else "clear") as stats:
        policy = _retention()
        protected = _protected(db, files, explicit=filename, policy=policy)
        now = time.time_ns()
        for item in files:
            # Explicit history management also covers old, unprefixed documents.
            blocked = (item.path in protected or item.path.suffix.casefold() not in storage.SOURCE_TYPES | {".doc"}
                       or (item.kind == "temporary" and not _old_enough(item, now, policy)))
            state = "skipped" if blocked else _remove(item, root)
            _count(stats, state, item)
            if state == "deleted" and not storage.is_raw_debug_file(item.name):
                deleted.append(item.name)
    if single:
        if stats["skipped"]:
            raise HTTPException(409, _BUSY)
        if stats["failed"]:
            raise HTTPException(500, "The history file could not be deleted.")
        return {"message": "File deleted from history.", "filename": filename, "deleted": 1}
    return {"message": "History cleanup completed.", "deleted": len(deleted), "files": deleted,
            "skipped": stats["skipped"], "failed": stats["failed"]}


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
    with _deleting(db, "retain_success") as stats:
        tasks = select(ParseTask.task_id, ParseTask.file_name, ParseTask.file_path).where(
            ParseTask.status.in_(("parsed", "completed")))
        files = [item for task in db.execute(tasks) if (item := _successful_source(root, *task))]
        protected = _protected(db, files)
        for item in files:
            outcome = "skipped" if item.path in protected else _remove(item, root)
            _count(stats, outcome, item)
            result["deleted" if outcome == "deleted" else "skipped"].append(item.name)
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
