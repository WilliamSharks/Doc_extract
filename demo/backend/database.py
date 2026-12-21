import atexit
import datetime
import errno
import json
import logging
import math
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import weakref

from sqlalchemy import (BigInteger, Column, DateTime, Index, Integer, LargeBinary, String, Text, create_engine, delete,
                        event, func, insert, inspect, select, update)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import QueuePool

from backend.storage_errors import console_message, storage_error

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_PATH = PROJECT_ROOT / "A23_data.db"
SQLALCHEMY_DATABASE_URL = os.getenv("A23_DATABASE_URL") or f"sqlite:///{DEFAULT_DATABASE_PATH.as_posix()}"

_engine_kwargs = {}
_database_url = make_url(SQLALCHEMY_DATABASE_URL)
if _database_url.get_backend_name() == "sqlite":
    timeout = float(os.getenv("A23_SQLITE_TIMEOUT") or "30")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("A23_SQLITE_TIMEOUT must be a finite positive number.")
    _engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": timeout}
    # SQLite data_version is connection-local. Reuse the most recent idle file
    # connection on sequential review pages even after a concurrent batch.
    if _database_url.database not in (None, "", ":memory:") and _database_url.query.get("mode") != "memory":
        _engine_kwargs["pool_use_lifo"] = True
engine = create_engine(SQLALCHEMY_DATABASE_URL, hide_parameters=True, **_engine_kwargs)
if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def _enable_wal(connection, _record):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL").fetchone()
        finally:
            cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def _naive_utc_now():
    """Keep the UTC convention of the existing timezone-naive DateTime column."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


class ParseTask(Base):
    __tablename__ = "parse_tasks"

    task_id = Column(String, primary_key=True, index=True)
    file_name = Column(String)
    file_path = Column(String)
    status = Column(String, default="processing")
    result_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_naive_utc_now)


class ResultRevision(Base):
    """Keep a single immutable baseline separate from the current exportable result."""
    __tablename__ = "result_revisions"

    task_id = Column(String, primary_key=True)
    version = Column(Integer, nullable=False)
    original_json = Column(Text, nullable=False)
    metadata_json = Column(Text, nullable=False)
    legacy_only = Column(Integer, nullable=False, default=0)


class ResultRevisionHistory(Base):
    """A recoverable intermediate version, independent of every other intermediate version."""
    __tablename__ = "result_revision_history"

    task_id = Column(String, primary_key=True)
    version = Column(Integer, primary_key=True)
    summary_json = Column(Text, nullable=False)
    snapshot = Column(LargeBinary, nullable=False)


class FinanceRuleSnapshot(Base):
    """Canonical rules_json includes engine_version for new snapshots, covered by sha256.

    Existing unversioned rows retain their original JSON and digest without a backfill.
    """
    __tablename__ = "revision_finance_rules"

    task_id = Column(String, primary_key=True)
    version = Column(Integer, primary_key=True)
    rules_json = Column(Text, nullable=False)
    sha256 = Column(String(64), nullable=False)


class DuplicateReview(Base):
    """One revision counter per ordered selection, saved document snapshot and match rule."""
    __tablename__ = "duplicate_reviews"

    snapshot = Column(String(64), primary_key=True)
    revision = Column(BigInteger, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=_naive_utc_now, onupdate=_naive_utc_now)
    # Version 19 kept just an irreversible snapshot digest. NULL means that the
    # association cannot yet be proved and automatic cleanup must skip it.
    selection_hash = Column(String(64))
    tasks_json = Column(Text)
    superseded_at = Column(DateTime)


class DuplicateDecision(Base):
    """Sparse decisions only. Never duplicate underlying document values or filenames."""
    __tablename__ = "duplicate_decisions"

    snapshot = Column(String(64), primary_key=True)
    group_number = Column(Integer, primary_key=True)
    member = Column(Integer, primary_key=True)
    status = Column(String(6), nullable=False)


class ParseTaskOwner(Base):
    """Only queued and running tasks need a worker claim."""
    __tablename__ = "parse_task_owners"

    task_id = Column(String, primary_key=True)
    worker_slot = Column(Integer, nullable=False)


class ParseTaskMetrics(Base):
    """Optional processing metadata kept separately so old task rows remain readable."""
    __tablename__ = "parse_task_metrics"

    task_id = Column(String, primary_key=True)
    batch_position = Column(Integer, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    error_category = Column(String(24), nullable=True)


class _ModelCounters:
    """Keep reported zeros distinct from missing usage. Never store request bodies."""
    requests = Column(BigInteger, nullable=False, default=0)
    retries = Column(BigInteger, nullable=False, default=0)
    reported_requests = Column(BigInteger, nullable=False, default=0)
    total_tokens = Column(BigInteger, nullable=False, default=0)
    input_tokens = Column(BigInteger)
    output_tokens = Column(BigInteger)


class TaskModelUsage(_ModelCounters, Base):
    __tablename__ = "task_model_usage"

    task_id = Column(String, primary_key=True)
    # Retry replaces the ID in the recovery index. Keep every attempt attached
    # to the original batch so its aggregate cannot shrink on a manual retry.
    batch_id = Column(String(64), index=True)
    retry_of = Column(String, nullable=True)


class DailyModelUsage(_ModelCounters, Base):
    __tablename__ = "daily_model_usage"

    day = Column(String(10), primary_key=True)


class DailyModelBreakdown(_ModelCounters, Base):
    """One row per dispatch day and safe model identifier. Empty means unattributed."""
    __tablename__ = "daily_model_breakdown"

    day = Column(String(10), primary_key=True)
    model = Column(String(96), primary_key=True)


class ParseBatch(Base):
    """The current ordered task IDs are independent of any user-edited export."""
    __tablename__ = "parse_batches"

    batch_id = Column(String(64), primary_key=True)
    jobs_json = Column(Text, nullable=False)
    mode = Column(String(16), nullable=False)
    template_name = Column(String, nullable=False)
    requirement = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_naive_utc_now, index=True)


class BatchResult(Base):
    __tablename__ = "batch_results"

    batch_id = Column(String(64), primary_key=True)
    task_ids_json = Column(Text, nullable=False, server_default="[]")
    result_json = Column(Text, nullable=False, server_default="{}")
    created_at = Column(DateTime, server_default=func.current_timestamp())
    updated_at = Column(DateTime, server_default=func.current_timestamp(), onupdate=func.current_timestamp())


class StorageCleanupAudit(Base):
    """Aggregates plus a transient, hashed manifest of the in-flight unlink segment."""

    __tablename__ = "storage_cleanup_audit"

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime, nullable=False, default=_naive_utc_now)
    action = Column(String(16), nullable=False)
    deleted = Column(Integer, nullable=False)
    skipped = Column(Integer, nullable=False)
    failed = Column(Integer, nullable=False)
    bytes = Column(BigInteger, nullable=False)
    status = Column(String(16))
    pending = Column(LargeBinary)


_REVIEW_INDEXES = (
    Index('ix_duplicate_selection', DuplicateReview.selection_hash, DuplicateReview.superseded_at),
    Index('ix_duplicate_expiry', DuplicateReview.superseded_at, DuplicateReview.snapshot),
)


_METRIC_INDEXES = (
    Index('ix_tasks_status_created', ParseTask.status, ParseTask.created_at, ParseTask.task_id),
    Index('ix_tasks_created', ParseTask.created_at, ParseTask.task_id),
    Index('ix_metrics_category', ParseTaskMetrics.error_category, ParseTaskMetrics.task_id),
    Index('ix_metrics_finished', ParseTaskMetrics.finished_at, ParseTaskMetrics.task_id),
    Index('ix_usage_retry_of', TaskModelUsage.retry_of, sqlite_where=TaskModelUsage.retry_of.is_not(None)),
)


def durable_journal(conn):
    """A file-backed upgrade or VACUUM must survive process termination."""
    return conn.exec_driver_sql('PRAGMA main.journal_mode').scalar_one() in ('wal', 'delete', 'truncate', 'persist')


def initialize_schema(bind):
    # create_all skips columns and indexes of existing tables. Serialize the
    # additive SQLite upgrade so two local processes can start together.
    with bind.begin() as conn:
        if conn.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            # An explicit transaction covers every CREATE, ALTER and index.
            # In-memory SQLite is deliberately ephemeral (e.g. isolated tests).
            if not durable_journal(conn) and any(row[2] for row in conn.exec_driver_sql('PRAGMA database_list')
                                                  if row[1] == 'main'):
                raise RuntimeError('Database upgrade requires a persistent SQLite journal. '
                                   '数据库升级需要启用持久化 SQLite 日志。')
        Base.metadata.create_all(conn)
        if 'retry_of' not in {c['name'] for c in inspect(conn).get_columns('task_model_usage')}:
            conn.exec_driver_sql('ALTER TABLE task_model_usage ADD COLUMN retry_of VARCHAR(64)')
        for table, additions in (
                (DuplicateReview, (DuplicateReview.selection_hash, DuplicateReview.tasks_json, DuplicateReview.superseded_at)),
                (StorageCleanupAudit, (StorageCleanupAudit.status, StorageCleanupAudit.pending))):
            columns = {col['name'] for col in inspect(conn).get_columns(table.__tablename__)}
            for col in additions:
                if col.name not in columns:
                    kind = col.type.compile(dialect=conn.dialect)
                    conn.exec_driver_sql(f'ALTER TABLE {table.__tablename__} ADD COLUMN {col.name} {kind}')
        for index in (*_METRIC_INDEXES, *_REVIEW_INDEXES):
            index.create(conn, checkfirst=True)


try:
    initialize_schema(engine)
except (SQLAlchemyError, OSError, sqlite3.Error) as exc:
    # The browser cannot translate a startup failure before the app exists.
    engine.dispose()
    if message := console_message(exc):
        raise RuntimeError(message) from None
    raise


# A single companion file carries nonblocking byte-range locks, not task data.
# The OS releases them even on a hard exit. Keep one descriptor per process:
# closing a second descriptor for the same file releases POSIX process locks.
_worker_mutex = threading.Lock()
_recovery_mutex = threading.Lock()
_worker_file = None
_worker_pid = None
_worker_slot = None
_service_users = 0


def _close_worker():
    global _worker_file, _worker_pid, _worker_slot
    if _worker_file is not None:
        _worker_file.close()
    _worker_file = _worker_pid = _worker_slot = None


atexit.register(_close_worker)


def service_started():
    """Multiple ASGI lifespans in one process share the same pool and worker slot."""
    global _service_users
    with _worker_mutex:
        _service_users += 1


def service_stopped():
    from backend.file_storage import _parse_queue

    global _service_users
    # Keep recover_interrupted's lock order. Do not release a live peer's
    # worker slot or destroy an in-memory database when a client disconnects.
    with _recovery_mutex, _worker_mutex:
        _service_users -= 1
        if _service_users or _parse_queue.busy():
            return
        if engine.dialect.name != 'sqlite' or not isinstance(engine.pool, QueuePool) or engine.pool.checkedout():
            return
        _close_worker()
        engine.dispose()


def _lock_slot(slot, *, unlock=False):
    try:
        if os.name == 'nt':
            import msvcrt
            _worker_file.seek(slot)
            msvcrt.locking(_worker_file.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            flag = fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.lockf(_worker_file, flag, 1, slot)
        return True
    except OSError as exc:
        if not unlock and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise


def _local_worker():
    global _worker_file, _worker_pid, _worker_slot
    path = engine.url.database
    if engine.dialect.name != 'sqlite' or not path or path == ':memory:' or path.startswith('file:'):
        return None
    with _worker_mutex:
        if _worker_pid == os.getpid():
            return _worker_slot
        _close_worker()
        lock = Path(str(Path(path).resolve()) + '-workers.lock')
        if lock.is_symlink():
            raise OSError('Invalid worker lock path.')
        _worker_file = lock.open('a+b', buffering=0)
        try:
            for _ in range(16):
                slot = secrets.randbelow(2**30) + 1
                if _lock_slot(slot):
                    _worker_pid, _worker_slot = os.getpid(), slot
                    return slot
            raise OSError('No worker lock available.')
        except BaseException:
            _close_worker()
            raise


def _owner_rows(ids):
    try:
        slot = _local_worker()
    except OSError:
        # An unknown owner is always protected from automatic recovery.
        logging.getLogger(__name__).warning('Worker lock unavailable. Interruption detection disabled.')
        slot = 0
    return [dict(task_id=task_id, worker_slot=slot) for task_id in ids] if slot is not None else []


def recover_interrupted(db):
    """Recover workers that exited, never active peers or recently started legacy jobs."""
    # Use a separate mutex from registration. A writer can already own the
    # SQLite write transaction when it asks for its local worker slot.
    with _recovery_mutex:
        inactive = []
        try:
            local = _local_worker()
            if local is None:
                return 0
            for slot in db.scalars(select(ParseTaskOwner.worker_slot).distinct()):
                if slot != local and 0 < slot <= 2**30 and _lock_slot(slot):
                    inactive.append(slot)
            # Hold claimed slots through commit so a new process cannot reuse
            # one in the interval between the probe and the database update.
            return _mark_interrupted(db, inactive)
        except OSError:
            logging.getLogger(__name__).warning('Cannot check worker locks. Leaving processing tasks unchanged.')
            return 0
        finally:
            for slot in inactive:
                _lock_slot(slot, unlock=True)


def _mark_interrupted(db, inactive):
    cutoff = _naive_utc_now() - datetime.timedelta(hours=24)
    # A pre-upgrade job has no claim. Give older service versions a grace period.
    legacy = (ParseTask.created_at < cutoff) & ~select(ParseTaskOwner.task_id).where(
        ParseTaskOwner.task_id == ParseTask.task_id).exists()
    orphan = ParseTask.task_id.in_(
        select(ParseTaskOwner.task_id).where(ParseTaskOwner.worker_slot.in_(inactive)))
    pending = ParseTask.status.in_(('queued', 'processing')) & (orphan | legacy)
    if not inactive and db.scalar(select(ParseTask.task_id).where(pending).limit(1)) is None:
        return 0
    message = json.dumps({'code': 'interrupted', 'error': 'The service stopped before processing finished. Retry extraction.'})

    def write():
        # Recheck state and ownership at write time, including after SQLite retries.
        changed = db.execute(update(ParseTask).where(pending).values(
            status='interrupted', result_json=message)).rowcount
        if inactive:
            db.execute(delete(ParseTaskOwner).where(ParseTaskOwner.worker_slot.in_(inactive)))
        return changed

    return write_with_retry(db, write)


def write_with_retry(db, write, *, registering=False):
    """Replay only the database mutation after a SQLite lock, including a failed flush/commit."""
    for attempt in range(3):
        try:
            if registering:
                # Batch registration and retry claim the batch row before
                # inserting tasks. Take the shared gate before that first write.
                from backend.database_maintenance import reserve_registration
                reserve_registration(db)
            result = write()
            db.commit()
            return result
        except BaseException as exc:
            # Release any registration gate even for a filesystem error or
            # interruption between two writes. Only SQLite locks are replayable.
            db.rollback()
            if not isinstance(exc, OperationalError) or not isinstance(exc.orig, sqlite3.OperationalError):
                raise
            code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xff
            locked = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or "database is locked" in str(exc.orig).lower()
            if not locked or attempt == 2:
                raise
            time.sleep(0.05 * (2 ** attempt))


def insert_parse_tasks(db, sources, status, result_json=None, *, batch_positions=None, batch_id=None, retry_of=None):
    """Insert within the caller's transaction so a batch and its jobs commit together."""
    from backend.database_maintenance import reserve_registration
    reserve_registration(db)
    rows = [dict(task_id=task_id, file_name=name, file_path=path, status=status, result_json=result_json)
            for task_id, name, path in sources]
    db.execute(insert(ParseTask), rows)
    db.execute(insert(TaskModelUsage), [
        dict(task_id=row['task_id'], batch_id=batch_id, retry_of=(retry_of or {}).get(row['task_id'])) for row in rows
    ])
    if status in ('queued', 'processing'):
        started = _naive_utc_now() if status == 'processing' else None
        if batch_positions is None:
            batch_positions = {row['task_id']: i for i, row in enumerate(rows, 1)} if len(rows) > 1 else {}
        db.execute(insert(ParseTaskMetrics), [
            dict(task_id=row['task_id'], batch_position=batch_positions.get(row['task_id']), started_at=started)
            for row in rows
        ])
        owners = _owner_rows([row['task_id'] for row in rows])
        if owners:
            db.execute(insert(ParseTaskOwner), owners)


def create_parse_tasks(db, sources, status, result_json=None):
    write_with_retry(db, lambda: insert_parse_tasks(db, sources, status, result_json))


def task_has_status(task_id, status):
    with SessionLocal() as db:
        return db.scalar(select(ParseTask.status).where(ParseTask.task_id == task_id)) == status


def task_processing(task_id):
    return task_has_status(task_id, 'processing')


def _record_transition(db, task_id, status, result_json=None):
    """Run only after the guarded status update wins, in its same transaction."""
    from backend.file_storage import classify_error

    stmt = update(ParseTaskMetrics).where(ParseTaskMetrics.task_id == task_id)
    if status in ('queued', 'processing'):
        values = dict(started_at=_naive_utc_now() if status == 'processing' else None,
                      finished_at=None, error_category=None)
        if not db.execute(stmt.values(**values)).rowcount:
            db.execute(insert(ParseTaskMetrics).values(task_id=task_id, **values))
            # A pre-upgrade standalone upload can be submitted after an upgrade.
            if db.get(TaskModelUsage, task_id) is None:
                db.execute(insert(TaskModelUsage).values(task_id=task_id))
        return
    if status in ('parsed', 'completed', 'error', 'cancelled', 'timed_out'):
        category = classify_error(result_json, status) if status not in ('parsed', 'completed') else None
        # Editing a previously parsed result must not extend its processing time.
        db.execute(stmt.where(ParseTaskMetrics.finished_at.is_(None)).values(
            finished_at=_naive_utc_now(), error_category=category))


def start_queued_task(task_id):
    """Claim a slot once, retaining the process owner registered at submission."""
    with SessionLocal() as db:
        stmt = update(ParseTask).where(
            ParseTask.task_id == task_id, ParseTask.status == 'queued',
        ).values(status='processing')

        def start():
            if not db.execute(stmt).rowcount:
                return False
            _record_transition(db, task_id, 'processing')
            return True

        return write_with_retry(db, start)


def update_task(db, task_id, status, result_json=None, *, unless_cancelled=False, only_uploaded=False):
    from backend.file_storage import current_parse
    run = current_parse.get()
    stmt = update(ParseTask).where(ParseTask.task_id == task_id).values(status=status)
    if result_json is not None:
        stmt = stmt.values(result_json=result_json)
    if only_uploaded:
        # A task ID is single-use. Retrying a batch assigns fresh IDs.
        stmt = stmt.where(ParseTask.status == 'uploaded')
    if status == 'completed' and not run:
        # Manual edits can replace a finished result or populate an upload.
        # Keep this in the UPDATE so a late save cannot undo cancellation.
        stmt = stmt.where(ParseTask.status.in_(('uploaded', 'parsed', 'completed')))
    if unless_cancelled or run:
        stmt = stmt.where(ParseTask.status == 'processing')

    def write():
        if run and run.stopped():
            return 0
        if status == 'completed' and not run and not unless_cancelled and not only_uploaded:
            from backend.result_revisions import protect_legacy_save
            protect_legacy_save(db, task_id)
        changed = db.execute(stmt).rowcount
        if run and run.stopped():
            # A SQLite writer may have blocked across the deadline.
            db.rollback()
            return 0
        if changed:
            _record_transition(db, task_id, status, result_json)
            db.execute(delete(ParseTaskOwner).where(ParseTaskOwner.task_id == task_id))
            if status in ('queued', 'processing'):
                owners = _owner_rows([task_id])
                if owners:
                    db.execute(insert(ParseTaskOwner), owners)
            if run and run.stopped():
                db.rollback()
                return 0
        return changed

    return write_with_retry(db, write, registering=status in ('queued', 'processing'))


def cancel_parse_task(db, task_id, *, queued_only=False) -> tuple[str | None, bool]:
    """Check the current status on every write attempt, including after a rollback."""
    status = func.lower(func.coalesce(ParseTask.status, ""))
    allowed = ("queued",) if queued_only else ("uploaded", "queued", "processing")
    result = json.dumps({"cancelled": True, "message": "Task stopped by the user."}, ensure_ascii=False)
    stmt = (
        update(ParseTask)
        .where(ParseTask.task_id == task_id, status.in_(allowed))
        .values(status="cancelled", result_json=result)
    )

    def cancel():
        if db.execute(stmt).rowcount:
            _record_transition(db, task_id, "cancelled")
            db.execute(delete(ParseTaskOwner).where(ParseTaskOwner.task_id == task_id))
            return "cancelled", True
        current = db.scalar(select(ParseTask.status).where(ParseTask.task_id == task_id))
        return current, False

    return write_with_retry(db, cancel)


def save_batch_result(db, batch_id, task_ids_json, result_json):
    values = {"task_ids_json": task_ids_json, "result_json": result_json}
    if db.get_bind().dialect.name == "sqlite":
        stmt = sqlite_insert(BatchResult).values(batch_id=batch_id, **values).on_conflict_do_update(
            index_elements=[BatchResult.batch_id], set_={**values, "updated_at": func.current_timestamp()}
        )
        write_with_retry(db, lambda: db.execute(stmt))
    else:
        write_with_retry(db, lambda: db.merge(BatchResult(batch_id=batch_id, **values)))


# If the disk cannot even record a terminal error, remember only the safe
# message and ownership. Never retain input data, exceptions or parser calls.
_failed_workers = {}
_failed_lock = threading.Lock()
_flush_lock = threading.Lock()
_retry_after = 0.0


def worker_storage_failure(task_id, expected, exc):
    failure = storage_error(exc)
    if not failure:
        return False
    try:
        slot = _local_worker()
    except OSError:
        return True  # No reliable ownership evidence.
    with SessionLocal() as db:
        bind = db.get_bind()
    if not slot or bind.dialect.name != 'sqlite':
        return True
    key = (weakref.ref(bind), slot, task_id, expected)
    with _failed_lock:
        if key not in _failed_workers and len(_failed_workers) >= 512:
            # Older entries remain recoverable through normal crash detection.
            _failed_workers.pop(next(iter(_failed_workers)))
        _failed_workers[key] = json.dumps({'error': failure.detail})
    _flush_worker_failures(bind)
    return True


def _save_worker_failures(bind, pending):
    with bind.connect() as conn:
        timeout = conn.exec_driver_sql('PRAGMA busy_timeout').scalar_one()
        try:
            # Do not stall status polls behind a busy writer or replay model calls.
            conn.exec_driver_sql('PRAGMA busy_timeout=0')
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            for (_, slot, task_id, expected), payload in pending.items():
                owner = (ParseTaskOwner.task_id == task_id) & (ParseTaskOwner.worker_slot == slot)
                claim = update(ParseTask).where(ParseTask.task_id == task_id, ParseTask.status == expected,
                                                select(ParseTaskOwner.task_id).where(owner).exists())
                if conn.execute(claim.values(status='error', result_json=payload)).rowcount:
                    _record_transition(conn, task_id, 'error', payload)
                    conn.execute(delete(ParseTaskOwner).where(owner))
            conn.commit()
        finally:
            conn.rollback()
            conn.exec_driver_sql(f'PRAGMA busy_timeout={int(timeout)}')


def _flush_worker_failures(bind):
    global _retry_after
    if not _failed_workers or time.monotonic() < _retry_after or not _flush_lock.acquire(blocking=False):
        return
    try:
        with _failed_lock:
            pending = {key: msg for key, msg in _failed_workers.items() if key[0]() is bind}
        if pending:
            _save_worker_failures(bind, pending)
            with _failed_lock:
                for key in pending:
                    _failed_workers.pop(key, None)
    except (OSError, sqlite3.Error, SQLAlchemyError):
        _retry_after = time.monotonic() + 2
    finally:
        _flush_lock.release()


def get_db():
    db = SessionLocal()
    try:
        if _failed_workers:
            _flush_worker_failures(db.get_bind())
        yield db
    finally:
        db.close()
