"""Manual SQLite compaction. The OS releases the shared/exclusive gate even after a crash."""
from contextlib import ExitStack
import os
from pathlib import Path
import sqlite3
import stat

from fastapi import HTTPException
from sqlalchemy import event, insert, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.database import ParseTask, ParseTaskOwner, StorageCleanupAudit, durable_journal
from backend.storage_errors import BUSY, READ_ONLY, storage_error


_ACTIVE = 'Stop or finish all parsing tasks before compacting the database.'
_BUSY = 'Database maintenance is busy. Try again later.'
_UNSUPPORTED = 'Only a local SQLite database can be compacted.'
_FAILED = 'Could not compact the database. Try again later.'
_REGISTRATION = 'a23_registration_lock'


def _path(connection):
    """Use the connected main database, never a path supplied by the request."""
    if connection.dialect.name != 'sqlite':
        return None
    for _, name, value in connection.exec_driver_sql('PRAGMA database_list'):
        if name == 'main' and value and not value.startswith(('\\\\', '//')):
            return Path(value).resolve(strict=True)
    return None


def _regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _lock_windows(stream, exclusive, stack):
    # msvcrt.locking cannot distinguish readers from writers. LockFileEx does.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [('internal', ctypes.c_void_p), ('internal_high', ctypes.c_void_p),
                    ('offset', wintypes.DWORD), ('offset_high', wintypes.DWORD), ('event', wintypes.HANDLE)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
    offset = ctypes.byref(Overlapped())
    # LOCKFILE_FAIL_IMMEDIATELY plus LOCKFILE_EXCLUSIVE_LOCK for maintenance.
    if not kernel.LockFileEx(handle, 3 if exclusive else 1, 0, 1, 0, offset):
        code = ctypes.get_last_error()
        if code == 33:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError
        raise ctypes.WinError(code)
    stack.callback(kernel.UnlockFileEx, handle, 0, 1, 0, offset)


def _gate(path, *, exclusive):
    """One handle per holder, separate from SQLite's own locks and the worker slots."""
    return _file_gate(Path(str(path) + '-maintenance.lock'), exclusive)


def cleanup_gate(db):
    """A separate exclusive lease spans cleanup commits and is released by the OS on exit."""
    connection = db.connection()
    path = _path(connection)
    if path:
        if not durable_journal(connection):
            raise OSError
        return _file_gate(Path(str(path) + '-cleanup.lock'), True)
    # Never mistake an unsupported network file for an ephemeral database.
    if connection.dialect.name == 'sqlite' and any(
            name == 'main' and value for _, name, value in connection.exec_driver_sql('PRAGMA database_list')):
        raise OSError
    return ExitStack()


def _file_gate(lock, exclusive):
    try:
        if not _regular(lock.lstat()):
            raise OSError
    except FileNotFoundError:
        pass
    with ExitStack() as stack:
        stream = stack.enter_context(lock.open('a+b', buffering=0))
        info = os.fstat(stream.fileno())
        if not _regular(info) or not os.path.samestat(info, lock.lstat()):
            raise OSError
        if os.name == 'nt':
            _lock_windows(stream, exclusive, stack)
        else:
            import fcntl
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(stream.fileno(), mode | fcntl.LOCK_NB)
        return stack.pop_all()


def reserve_registration(db):
    """Acquire before any registration write. Keep the shared lock through commit/rollback."""
    if _REGISTRATION in db.info or db.get_bind().dialect.name != 'sqlite':
        return
    try:
        path = _path(db.connection())
        if path:
            db.info[_REGISTRATION] = _gate(path, exclusive=False)
    except BlockingIOError:
        raise HTTPException(409, _BUSY) from None
    except OSError as exc:
        raise (storage_error(exc) or HTTPException(503, _BUSY)) from None


@event.listens_for(Session, 'after_transaction_end')
def _release_registration(db, transaction):
    if transaction.parent is None:
        handle = db.info.pop(_REGISTRATION, None)
        if handle:
            handle.close()


def worker_guard():
    """Keep the shared gate, but no DB connection, until a reader actually returns."""
    from backend.database import SessionLocal

    with SessionLocal() as db:
        path = _path(db.connection())
    return _gate(path, exclusive=False) if path else ExitStack()


def _active(connection):
    from backend.file_storage import _parse_queue

    # Cancellation can remove the owner before an in-flight model call exits.
    if _parse_queue.has_running_tasks():
        return True
    tasks = select(ParseTask.task_id).where(ParseTask.status.in_(('queued', 'processing')))
    owners = select(ParseTaskOwner.task_id)
    return connection.scalar(select(or_(tasks.exists(), owners.exists())))


def _writable(connection, path):
    return (_regular(path.lstat()) and os.access(path, os.W_OK)
            and connection.engine.url.query.get('mode') != 'ro'
            and not connection.exec_driver_sql('PRAGMA query_only').scalar())


def _size(connection):
    size = connection.exec_driver_sql('PRAGMA main.page_size').scalar_one()
    pages = connection.exec_driver_sql('PRAGMA main.page_count').scalar_one()
    free = connection.exec_driver_sql('PRAGMA main.freelist_count').scalar_one()
    return dict(page_size=size, page_count=pages, freelist_count=free, reclaimable_bytes=free * size)


def health(db):
    """Read inexpensive page counters. No integrity scan, checkpoint or compaction on preview."""
    result = dict(supported=False, can_vacuum=False, reason='unsupported', page_size=None, page_count=None,
                  freelist_count=None, reclaimable_bytes=None)
    try:
        connection = db.connection()
        path = _path(connection)
        if not path:
            return result
        result.update(supported=True, **_size(connection))
        if not _writable(connection, path) or not durable_journal(connection):
            result['reason'] = 'unavailable'
        elif _active(connection):
            result['reason'] = 'active'
        else:
            if Path(str(path) + '-maintenance.lock').exists():
                with _gate(path, exclusive=False):
                    pass
            result.update(can_vacuum=True, reason=None)
    except BlockingIOError:
        result['reason'] = 'busy'
    except (OSError, SQLAlchemyError):
        result['reason'] = 'unavailable'
    return result


def _audit(connection, audit_id=None, *, failed=0, skipped=0, reclaimed=0):
    from backend.storage_cleanup import trim_audit

    table = StorageCleanupAudit.__table__
    stats = dict(deleted=0, skipped=skipped, failed=failed, bytes=reclaimed)
    if audit_id is None:
        audit_id = connection.execute(insert(table).values(action='vacuum', **stats)).inserted_primary_key[0]
        trim_audit(connection)
    else:
        connection.execute(update(table).where(table.c.id == audit_id).values(**stats))
    connection.commit()
    return audit_id


def _logical_bytes(connection):
    size = _size(connection)
    return size['page_size'] * size['page_count']


def _compact(connection):
    connection.exec_driver_sql('VACUUM main')


def preview_after_vacuum(db):
    """A history scan can refill a connection after the VACUUM checkpoint."""
    from backend.storage_cleanup import preview

    result = preview(db)
    try:
        # The session may borrow a different physical connection. Release
        # only its unused pages, without changing cache_size or the pool.
        if db.get_bind().dialect.name == 'sqlite' and db.in_transaction():
            db.connection().exec_driver_sql('PRAGMA shrink_memory').close()
    except SQLAlchemyError:
        # A best-effort cache hint cannot undo the committed maintenance.
        pass
    return result


def _run(connection):
    audit_id = None
    audit_allowed = True
    try:
        path = _path(connection)
        if not path:
            raise HTTPException(409, _UNSUPPORTED)
        if not _writable(connection, path):
            audit_allowed = False
            raise HTTPException(503, READ_ONLY)
        if not durable_journal(connection):
            audit_allowed = False
            raise HTTPException(503, _FAILED)
        if _active(connection):
            raise HTTPException(409, _ACTIVE)
        with _gate(path, exclusive=True):
            # Drain any already-started writer before the final idle check.
            # SQLite forbids VACUUM in a transaction. The file lock spans the
            # required commit and VACUUM, so no worker can register in between.
            connection.exec_driver_sql('BEGIN IMMEDIATE')
            if _active(connection):
                raise HTTPException(409, _ACTIVE)
            before = _logical_bytes(connection)
            # Fail closed if an audit cannot be written. A hard exit during
            # compaction must never leave a false successful audit.
            audit_id = _audit(connection, failed=1)
            _compact(connection)
            after = _logical_bytes(connection)
            saved = max(0, before - after)
            _audit(connection, audit_id, reclaimed=saved)
            # In WAL mode the compacted pages may still live in the log.
            # Readers can defer this bounded checkpoint without undoing VACUUM.
            try:
                connection.exec_driver_sql('PRAGMA main.wal_checkpoint(TRUNCATE)').fetchone()
                # VACUUM just scanned the whole database. Release unused
                # pages on this connection before returning it to the pool.
                connection.exec_driver_sql('PRAGMA shrink_memory').close()
            except SQLAlchemyError:
                connection.rollback()
            return dict(before_bytes=before, after_bytes=after, reclaimed_bytes=saved)
    except (HTTPException, OSError, SQLAlchemyError, sqlite3.Error) as exc:
        connection.rollback()
        if isinstance(exc, HTTPException):
            error = exc
        else:
            error = storage_error(exc) or HTTPException(503, _FAILED)
            if isinstance(exc, BlockingIOError) or error.detail == BUSY:
                error = HTTPException(409, _BUSY)
        if audit_allowed and (audit_id is None or error.status_code == 409):
            try:
                blocked = int(error.status_code == 409)
                _audit(connection, audit_id, skipped=blocked, failed=1 - blocked)
            except (OSError, sqlite3.Error, SQLAlchemyError):
                # A locked or read-only database may not accept even an audit.
                connection.rollback()
        raise error from None


def vacuum(db):
    """Use a dedicated connection and bound lock waits without changing the pool's timeout."""
    try:
        with db.get_bind().connect() as connection:
            if connection.dialect.name != 'sqlite':
                return _run(connection)
            timeout = connection.exec_driver_sql('PRAGMA busy_timeout').scalar_one()
            try:
                connection.exec_driver_sql(f'PRAGMA busy_timeout={min(200, int(timeout))}')
                return _run(connection)
            finally:
                connection.exec_driver_sql(f'PRAGMA busy_timeout={int(timeout)}')
    except (OSError, sqlite3.Error, SQLAlchemyError) as exc:
        raise (storage_error(exc) or HTTPException(503, _FAILED)) from None
