import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import time

from sqlalchemy import Column, DateTime, String, Text, create_engine, event, func, insert, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import declarative_base, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_PATH = PROJECT_ROOT / "A23_data.db"
SQLALCHEMY_DATABASE_URL = os.getenv("A23_DATABASE_URL", f"sqlite:///{DEFAULT_DATABASE_PATH.as_posix()}")

_engine_kwargs = {}
if make_url(SQLALCHEMY_DATABASE_URL).get_backend_name() == "sqlite":
    timeout = float(os.getenv("A23_SQLITE_TIMEOUT", "30"))
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("A23_SQLITE_TIMEOUT must be a finite positive number.")
    _engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": timeout}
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


Base.metadata.create_all(bind=engine)


def write_with_retry(db, write):
    """Replay only the database mutation after a SQLite lock, including a failed flush/commit."""
    for attempt in range(3):
        try:
            result = write()
            db.commit()
            return result
        except OperationalError as exc:
            db.rollback()
            if not isinstance(exc.orig, sqlite3.OperationalError):
                raise
            code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xff
            locked = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or "database is locked" in str(exc.orig).lower()
            if not locked or attempt == 2:
                raise
            time.sleep(0.05 * (2 ** attempt))


def insert_parse_tasks(db, sources, status, result_json=None):
    """Insert within the caller's transaction so a batch and its jobs commit together."""
    rows = [dict(task_id=task_id, file_name=name, file_path=path, status=status, result_json=result_json)
            for task_id, name, path in sources]
    db.execute(insert(ParseTask), rows)


def create_parse_tasks(db, sources, status, result_json=None):
    write_with_retry(db, lambda: insert_parse_tasks(db, sources, status, result_json))


def update_task(db, task_id, status, result_json=None, *, unless_cancelled=False):
    stmt = update(ParseTask).where(ParseTask.task_id == task_id).values(status=status)
    if result_json is not None:
        stmt = stmt.values(result_json=result_json)
    if unless_cancelled:
        stmt = stmt.where(ParseTask.status.is_distinct_from("cancelled"))
    return write_with_retry(db, lambda: db.execute(stmt).rowcount)


def cancel_parse_task(db, task_id) -> tuple[str | None, bool]:
    """Check the current status on every write attempt, including after a rollback."""
    status = func.lower(func.coalesce(ParseTask.status, ""))
    result = json.dumps({"cancelled": True, "message": "Task stopped by the user."}, ensure_ascii=False)
    stmt = (
        update(ParseTask)
        .where(ParseTask.task_id == task_id, status.not_in(("parsed", "completed", "cancelled")))
        .values(status="cancelled", result_json=result)
    )

    def cancel():
        if db.execute(stmt).rowcount:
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


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
