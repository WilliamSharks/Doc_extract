"""Expire only provably superseded duplicate reviews. Never touch extracted results."""
from datetime import timedelta
import hashlib
import json
import logging

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from backend import database, model_usage, result_revisions, storage_cleanup
from backend.database import (BatchResult, DuplicateDecision, DuplicateReview as Review,
                              ParseBatch, ParseTask, ParseTaskOwner, ResultRevision, TaskModelUsage)


_PAGE = 100
_DELETE_LIMIT = 500


def retention_days():
    return model_usage.setting('A23_DUPLICATE_RETENTION_DAYS', 90, 30, 3650)


def metadata(tasks, fields):
    """The rule and task order identify a series. Never store labels, values or filenames."""
    identity = json.dumps(([key for key, _ in tasks], fields), separators=(',', ':')).encode()
    return dict(selection_hash=hashlib.sha256(identity).hexdigest(),
                tasks_json=json.dumps(tasks, separators=(',', ':')), superseded_at=None)


def supersede(db, snapshot, selection_hash):
    """Run after claiming a decision revision, in the same transaction as its markers."""
    return db.execute(update(Review).where(
        Review.selection_hash == selection_hash, Review.snapshot != snapshot,
        Review.superseded_at.is_(None)
    ).values(superseded_at=database._naive_utc_now(), updated_at=Review.updated_at)).rowcount


def _versions(raw):
    if not isinstance(raw, str) or len(raw) > 16384:
        return None
    try:
        pairs = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(pairs, list) or not 2 <= len(pairs) <= 100:
        return None
    result = {}
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2:
            return None
        key, version = pair
        if (not isinstance(key, str) or not result_revisions._ID.fullmatch(key) or key in result
                or type(version) is not int or not 0 <= version < 2**63 - 1):
            return None
        result[key] = version
    return result


def _protected(db, keys):
    """Protect any overlap, including source IDs before retry and saved legacy summaries."""
    known = {key.casefold() for key in keys}
    protected = set()
    # Reuse file cleanup's defensive parser for legacy wrappers, damaged
    # indexes and the separate on-disk Word batch summaries.
    for query in (select(ParseBatch.jobs_json).where(ParseBatch.mode != 'removed'),
                  select(BatchResult.task_ids_json)):
        with db.scalars(query.execution_options(yield_per=32)) as indexes:
            for raw in indexes:
                storage_cleanup._references(raw, known, protected, index=True)
                if known <= protected:
                    return protected
    storage_cleanup._legacy_summaries(known, protected)
    return protected


def _expired(db, rows):
    candidates = {}
    keys = set()
    for snapshot, raw, current, _ in rows:
        old, latest = _versions(raw), _versions(current)
        # A clock or a changed digest alone cannot prove monotonic progress.
        # Retain ties (including same-version external replacements).
        if (not old or not latest or list(old) != list(latest) or old == latest
                or any(old[key] > latest[key] for key in old)):
            continue
        candidates[snapshot] = latest
        keys.update(latest)
    if not keys:
        return []
    protected = _protected(db, keys)
    live = {}
    task_ids = list(keys)
    for start in range(0, len(task_ids), 500):
        ids = task_ids[start:start + 500]
        # A replaced attempt may have left the batch index but still has a
        # durable usage link to that retained batch.
        active = select(ParseBatch.batch_id).where(
            ParseBatch.batch_id == TaskModelUsage.batch_id, ParseBatch.mode != 'removed').exists()
        saved = select(BatchResult.batch_id).where(BatchResult.batch_id == TaskModelUsage.batch_id).exists()
        linked = select(TaskModelUsage.task_id).where(TaskModelUsage.task_id.in_(ids), active | saved)
        protected.update(key.casefold() for key in db.scalars(linked))
        stmt = (select(ParseTask.task_id, ResultRevision.version)
                .outerjoin(ResultRevision, ResultRevision.task_id == ParseTask.task_id)
                .outerjoin(ParseTaskOwner, ParseTaskOwner.task_id == ParseTask.task_id)
                .where(ParseTask.task_id.in_(ids), ParseTask.status.in_(('parsed', 'completed')),
                       ParseTaskOwner.task_id.is_(None)))
        live.update((key, version or 0) for key, version in db.execute(stmt))
    return [snapshot for snapshot, latest in candidates.items()
            if all(key.casefold() not in protected and live.get(key, -1) >= version
                   for key, version in latest.items())]


def prune(db):
    """Use short SQLite transactions. Recheck all references on each busy-snapshot retry."""
    if db.get_bind().dialect.name != 'sqlite':
        return 0
    if db.in_transaction():
        raise ValueError('Duplicate review maintenance requires its own session.')
    cutoff = database._naive_utc_now() - timedelta(days=retention_days())
    head = aliased(Review)
    query = (select(Review.snapshot, Review.tasks_json, head.tasks_json, Review.superseded_at)
             .join(head, (head.selection_hash == Review.selection_hash) & head.superseded_at.is_(None))
             .where(Review.superseded_at < cutoff, Review.updated_at < cutoff)
             .order_by(Review.superseded_at, Review.snapshot).limit(_PAGE))

    def page():
        conn = db.connection()
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql('BEGIN')
        rows = db.execute(statement).all()
        if not rows:
            return 0, None
        expired = _expired(db, rows)[:_DELETE_LIMIT - removed]
        if expired:
            db.execute(delete(DuplicateDecision).where(DuplicateDecision.snapshot.in_(expired)))
            if db.execute(delete(Review).where(Review.snapshot.in_(expired))).rowcount != len(expired):
                raise SQLAlchemyError('Incomplete duplicate review cleanup.')
        return len(expired), (rows[-1][3], rows[-1][0]) if len(rows) == _PAGE else None

    removed = 0
    statement = query
    while removed < _DELETE_LIMIT:
        count, cursor = database.write_with_retry(db, page)
        removed += count
        if not cursor:
            break
        when, snapshot = cursor
        statement = query.where((Review.superseded_at > when) |
                                ((Review.superseded_at == when) & (Review.snapshot > snapshot)))
    return removed


def maintain():
    try:
        with database.SessionLocal() as db:
            return prune(db)
    except (SQLAlchemyError, ValueError, TypeError, OSError):
        logging.getLogger(__name__).warning('Duplicate review cleanup deferred. Existing results remain available.')
