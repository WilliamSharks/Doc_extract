"""Durable, ordered parse batches. Only selected metadata is exposed to the UI."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import uuid

from fastapi import HTTPException, UploadFile
from sqlalchemy import case, delete, func, insert, literal, or_, select, update
from sqlalchemy.orm import aliased

from backend import model_usage
from backend.database import (
    BatchResult, ParseBatch, ParseTask, ParseTaskMetrics, SessionLocal, TaskModelUsage, insert_parse_tasks,
    recover_interrupted, write_with_retry,
)
from backend.file_storage import (
    _ERROR_CATEGORIES, PARSE_TEMPLATE_TYPES, classify_error, max_batch_files, max_upload_bytes, queue_positions,
    safe_filename, save_upload, stored_history_path, validate_upload,
)

_ID = re.compile(r'[a-zA-Z0-9_-]{1,64}')
_CHANGED = 'The batch has changed. Refresh the batch history.'
_UNAVAILABLE = 'The source file is unavailable. Select the failed file again.'
_FINISHED = ('parsed', 'completed')
_ACTIVE = ('queued', 'processing')
_RUNNING = (*_ACTIVE, 'uploaded')
_RETRYABLE = ('error', 'interrupted', 'timed_out', 'cancelled')
_SUBMITTED = (*_ACTIVE, *_FINISHED, *_RETRYABLE)
_REMOVED = 'removed'


def register(db, sources, mode, template_name, requirement, sheet_name='', source_sheets=None):
    batch_id = uuid.uuid4().hex[:12]
    jobs = [dict(task_id=task_id, source_id=task_id, filename=name) for task_id, name, _ in sources]
    for job in jobs:
        if source_sheets and job['task_id'] in source_sheets:
            job['source_sheet_name'] = source_sheets[job['task_id']]
    if sheet_name:
        jobs[0]['sheet_name'] = sheet_name
    stmt = insert(ParseBatch).values(batch_id=batch_id, jobs_json=json.dumps(jobs, ensure_ascii=False),
                                     mode=mode, template_name=template_name, requirement=requirement)

    def write():
        db.execute(stmt)
        insert_parse_tasks(db, sources, 'queued', result_json='', batch_id=batch_id)

    write_with_retry(db, write, registering=True)
    return batch_id


def sheet_name(jobs):
    """Only use the stored worksheet, including when retrying a subset of files."""
    name = jobs[0].get('sheet_name', '') if jobs else ''
    return name if isinstance(name, str) else ''


def release_requirement(batch_id, task_ids):
    """No retry needs the private prompt once every current task has succeeded."""
    with SessionLocal() as db:
        record = db.execute(select(ParseBatch.batch_id, ParseBatch.mode, ParseBatch.jobs_json)
                            .where(ParseBatch.batch_id == batch_id)).first()
        if not record or [job['task_id'] for job in _jobs(record)] != task_ids:
            return
        completed = select(func.count()).where(
            ParseTask.task_id.in_(task_ids), ParseTask.status.in_(_FINISHED))
        if db.scalar(completed) == len(task_ids):
            stmt = update(ParseBatch).where(
                ParseBatch.batch_id == batch_id, ParseBatch.jobs_json == record.jobs_json,
            ).values(requirement=None)
            write_with_retry(db, lambda: db.execute(stmt))
            prune_history(db)


def _records():
    # Old exported aggregates may supply an ordered set of IDs, but never a
    # trustworthy source reference or prompt. Do not read their result bodies.
    current = select(ParseBatch.batch_id, ParseBatch.created_at, ParseBatch.mode,
                     ParseBatch.template_name, ParseBatch.jobs_json,
                     ParseBatch.requirement.is_not(None).label('has_requirement')).where(ParseBatch.mode != _REMOVED)
    legacy = select(BatchResult.batch_id, BatchResult.created_at, literal(None).label('mode'),
                    literal('').label('template_name'), BatchResult.task_ids_json.label('jobs_json'),
                    literal(False).label('has_requirement')).where(
        ~select(ParseBatch.batch_id).where(ParseBatch.batch_id == BatchResult.batch_id).exists(),
        BatchResult.task_ids_json.contains(','), func.length(BatchResult.task_ids_json) <= 65536,
    )
    return current, legacy


def _jobs(record):
    if not _ID.fullmatch(record.batch_id or ''):
        return []
    try:
        jobs = json.loads(record.jobs_json)
        if not isinstance(jobs, list) or len(jobs) < 2:
            return []
        if record.mode is None:
            jobs = [{'task_id': task_id} for task_id in jobs]
        for job in jobs:
            if not isinstance(job, dict) or not _ID.fullmatch(job.get('task_id', '')):
                return []
            if record.mode is not None:
                choice = job.get('source_sheet_name', '')
                if not isinstance(choice, str) or len(choice) > 255:
                    return []
                if not _ID.fullmatch(job.get('source_id', '')) or safe_filename(job.get('filename')) != job['filename']:
                    return []
        if len({job['task_id'] for job in jobs}) == len(jobs):
            return jobs
    except (ValueError, TypeError, RecursionError, HTTPException):
        pass
    return []


def _task_query(*, observe=False):
    stmt = select(ParseTask.task_id, ParseTask.file_name, ParseTask.file_path, ParseTask.status, ParseTask.created_at)
    if not observe:
        return stmt
    # Only old failures need a bounded diagnostic for classification. Never
    # copy successful result bodies into a history or task-center response.
    legacy_error = case((
        (ParseTask.status == 'error') & ParseTaskMetrics.error_category.is_(None),
        func.substr(ParseTask.result_json, 1, 2048),
    )).label('legacy_error')
    return stmt.outerjoin(ParseTaskMetrics, ParseTaskMetrics.task_id == ParseTask.task_id).add_columns(
        ParseTaskMetrics.started_at, ParseTaskMetrics.finished_at, ParseTaskMetrics.batch_position,
        ParseTaskMetrics.error_category, legacy_error)


def _tasks(db, ids, *, observe=False):
    tasks = {}
    base = _task_query(observe=observe)
    for i in range(0, len(ids), 500):
        stmt = base.where(ParseTask.task_id.in_(ids[i:i + 500]))
        tasks.update((row.task_id, row) for row in db.execute(stmt))
    return tasks


def _category(task):
    error = {'error_category': task.error_category} if task.error_category else task.legacy_error
    return classify_error(error, task.status)


def _observations(task, positions, batch_position=None):
    result = {}
    if task.status == 'queued':
        # A later reader in the same request has a file number, but it has not
        # reached the process FIFO yet. Never turn its file number into a rank.
        position = task.batch_position or batch_position
        if position:
            result['batch_position'] = position
        if task.task_id in positions:
            result.update(queue_scope='process', queue_position=positions[task.task_id])
        else:
            result['queue_scope'] = 'batch' if position else 'unknown'
    if task.status in _RETRYABLE:
        result['error_category'] = _category(task)
    # No clock is inferred from the upload timestamp or time spent offline before recovery.
    if task.started_at and task.status not in ('queued', 'uploaded', 'interrupted'):
        end = datetime.now(timezone.utc).replace(tzinfo=None) if task.status == 'processing' else task.finished_at
        if end is not None:
            result['elapsed_seconds'] = max(0.0, round((end - task.started_at).total_seconds(), 3))
    return result


def add_task_observations(db, task_id, result):
    """Attach live metadata to the response, keeping extracted rows and saved JSON intact."""
    for key in ('batch_position', 'queue_scope', 'queue_position', 'elapsed_seconds', 'error_category',
                'usage', 'batch_usage'):
        result.pop(key, None)
    usage = model_usage.task_totals(db, [task_id]).get(task_id)
    if usage is not None:
        result['usage'] = usage
    task = _tasks(db, [task_id], observe=True).get(task_id)
    status = result.get('status')
    if task and status == task.status:
        result.update(_observations(task, queue_positions(db) if status == 'queued' else {}))
    elif status == 'queued':
        # A worker may have claimed this item between the result and metadata queries.
        result['queue_scope'] = 'unknown'
    elif status in _RETRYABLE:
        result['error_category'] = classify_error(result.get('details'), status)
    return result


def _source(job, task):
    """Require the original upload slot, even after its task ID was replaced."""
    if not task or task.file_name != job['filename']:
        return None
    try:
        path = stored_history_path(task.file_path)
        if (path.name == job['source_id'] + '_' + job['filename'] and path.is_file()
                and 0 < path.stat().st_size <= max_upload_bytes()):
            return path
    except (OSError, ValueError, HTTPException):
        pass
    return None


def _retryable(record, job, task):
    return bool(record.has_requirement and task and task.status in _RETRYABLE and _source(job, task))


def _search_candidates(stmt, keyword):
    # SQLite's lower() is ASCII-only. For other scripts rely on the full
    # Unicode casefold below. User-entered LIKE metacharacters are literal.
    if not keyword.isascii():
        return stmt
    matches = [ParseTask.task_id.icontains(keyword, autoescape=True),
               ParseTask.file_name.icontains(keyword, autoescape=True)]
    if _ID.fullmatch(keyword):
        stmt = stmt.outerjoin(TaskModelUsage, TaskModelUsage.task_id == ParseTask.task_id)
        # Do not walk all pre-ledger jobs for an ordinary filename search.
        # These uncorrelated probes only inspect IDs, never saved results.
        current = select(ParseBatch.batch_id).where(
            ParseBatch.mode != _REMOVED, ParseBatch.batch_id.icontains(keyword, autoescape=True))
        legacy = select(BatchResult.batch_id).where(BatchResult.batch_id.icontains(keyword, autoescape=True))
        matches.extend([TaskModelUsage.batch_id.icontains(keyword, autoescape=True),
                        TaskModelUsage.task_id.is_(None) & or_(current.exists(), legacy.exists())])
    return stmt.where(or_(*matches))


def _matching_rows(db, stmt, keyword, category):
    """Check visible metadata before pagination, including detached IDs and old batches."""
    for window in db.execute(stmt.execution_options(yield_per=256)).partitions(256):
        rows = [row for row in window if not category or _category(row) == category]
        if not keyword:
            yield from rows
            continue
        matches = {row.task_id for row in rows if keyword in row.task_id.casefold()
                   or keyword in _public_name(row.file_name, 'Document').casefold()}
        if _ID.fullmatch(keyword) and len(matches) < len(rows):
            # A ledger may retain a batch ID solely for accounting. Never let
            # a removed batch or a replaced slot match a batch ID search.
            links, _, _ = _memberships(db, [row.task_id for row in rows if row.task_id not in matches])
            matches.update(key for key, (record, *_) in links.items() if keyword in record.batch_id.casefold())
        yield from (row for row in rows if row.task_id in matches)


def _task_rows(db, limit, offset, status, category, q=''):
    """Paginate submitted tasks, including pre-metrics failures with recognizable errors."""
    if len(q) > 128:
        raise HTTPException(422, 'Search text must be at most 128 characters.')
    if status is not None and status not in (*_SUBMITTED, 'failed'):
        raise HTTPException(422, 'Invalid task status.')
    if category is not None and category not in _ERROR_CATEGORIES:
        raise HTTPException(422, 'Invalid error category.')
    statuses = _SUBMITTED if status is None else _RETRYABLE if status == 'failed' else (status,)
    if category:
        statuses = tuple(s for s in statuses if s == 'error' or (s in _RETRYABLE and classify_error(None, s) == category))
    if not statuses:
        return [], 0
    stmt = _task_query(observe=True).where(ParseTask.status.in_(statuses))
    order = (case((ParseTask.status.in_(_ACTIVE), 0), else_=1), ParseTask.created_at.desc(), ParseTask.task_id.desc())
    keyword = q.strip().casefold()
    if keyword:
        stmt = _search_candidates(stmt, keyword)
    classify_legacy = False
    if category and 'error' in statuses:
        code = ParseTaskMetrics.error_category
        match = code.not_in(_ERROR_CATEGORIES - {'unknown'}) if category == 'unknown' else code == category
        stmt = stmt.where(or_(ParseTask.status != 'error', match, code.is_(None)))
        if not keyword:
            legacy = stmt.with_only_columns(ParseTask.task_id).where(ParseTask.status == 'error', code.is_(None))
            classify_legacy = db.scalar(legacy.limit(1)) is not None
    if keyword or classify_legacy:
        rows, total = [], 0
        for task in _matching_rows(db, stmt.order_by(*order), keyword, category):
            if offset <= total < offset + limit:
                rows.append(task)
            total += 1
        return rows, total
    if not category:
        # Use the covering status/created_at/task_id index for both the
        # count and the page boundary. Only the selected IDs need the
        # metrics join, source metadata or a bounded legacy error. Keep
        # selection and hydration in one statement across status changes.
        keys = select(ParseTask.task_id).where(ParseTask.status.in_(statuses))
        total = db.scalar(keys.with_only_columns(func.count(ParseTask.task_id)))
        page = keys.order_by(*order).offset(offset).limit(limit).subquery()
        rows = stmt.join(page, page.c.task_id == ParseTask.task_id).order_by(*order)
        return db.execute(rows).all(), total
    total = db.scalar(stmt.with_only_columns(func.count(ParseTask.task_id)))
    return db.execute(stmt.order_by(*order).offset(offset).limit(limit)).all(), total


def _attempts(db, ids):
    """Fetch a page's batch links and its immediate neighbours, even across pages."""
    previous = aliased(ParseTask)
    ledger = aliased(TaskModelUsage)
    usage = TaskModelUsage
    stmt = (select(usage.task_id, usage.batch_id, previous.task_id.label('retry_of'))
            .select_from(usage)
            .join(ParseTask, ParseTask.task_id == usage.task_id)
            .outerjoin(ledger, ledger.task_id == usage.retry_of)
            .outerjoin(previous, (previous.task_id == usage.retry_of)
                       & (previous.task_id != usage.task_id) & previous.status.in_(_RETRYABLE)
                       & ParseTask.status.in_(_SUBMITTED) & (previous.file_path == ParseTask.file_path)
                       & (previous.file_name == ParseTask.file_name)
                       & or_(ledger.task_id.is_(None), ledger.batch_id == usage.batch_id))
            .where(or_(usage.task_id.in_(ids), usage.retry_of.in_(ids))))
    linked, edges = {}, {}
    for key, batch, parent in db.execute(stmt):
        if key in ids:
            linked[key] = batch
        if parent and batch:
            # An existing task may predate the ledger. Its replacement records
            # the explicit link, without inventing any historical usage.
            if parent in ids:
                linked[parent] = batch
            edges.setdefault(batch, []).append((parent, key))
    return linked, edges


def _memberships(db, ids):
    """Only a current, visible job can grant retry access or expose a batch ID."""
    found, parents, children = {}, {}, {}
    if not ids:
        return found, parents, children
    linked, edges = _attempts(db, set(ids))
    old = set(ids) - linked.keys()
    batches = {batch_id for batch_id in linked.values() if batch_id}
    if not old and not batches:
        return found, parents, children
    current, legacy = _records()
    if not old:
        current = current.where(ParseBatch.batch_id.in_(batches))
    current = current.order_by(ParseBatch.created_at.desc(), ParseBatch.batch_id.desc())
    for record in db.execute(current.execution_options(yield_per=64)):
        if not old and record.batch_id not in batches:
            continue
        jobs = _jobs(record)
        if jobs:
            for parent, child in edges.get(record.batch_id, ()):
                parents[child] = parent
                children[parent] = child
        for index, job in enumerate(jobs, 1):
            key = job['task_id']
            if key in old or linked.get(key) == record.batch_id:
                found[key] = record, job, index, sheet_name(jobs)
                old.discard(key)
        batches.discard(record.batch_id)
        if not old and not batches:
            return found, parents, children
    if old:
        # Older saved exports may list unrelated or missing IDs. Link only an
        # entry that history itself can display. Its order is not a queue rank.
        legacy = legacy.order_by(BatchResult.created_at.desc(), BatchResult.batch_id.desc())
        for record in db.execute(legacy.execution_options(yield_per=64)):
            matches = old.intersection(job['task_id'] for job in _jobs(record))
            if matches and next(_summaries(db, [record]), None):
                for key in matches:
                    found[key] = record, None, None, ''
                old.difference_update(matches)
                if not old:
                    break
    return found, parents, children


def _public_name(value, fallback=''):
    try:
        return safe_filename(value) if value else fallback
    except HTTPException:
        return fallback


def task_page(db, limit, offset, status=None, error_category=None, q=''):
    """Public task metadata only. Source paths, prompts and result bodies stay on the server."""
    rows, total = _task_rows(db, limit, offset, status, error_category, q)
    ids = [row.task_id for row in rows]
    links, parents, children = _memberships(db, ids)
    usage = model_usage.task_totals(db, ids)
    batch_usage = model_usage.batch_totals(db, list({record.batch_id for record, *_ in links.values()}))
    positions = queue_positions(db) if any(row.status == 'queued' for row in rows) else {}
    tasks = []
    for task in rows:
        key = task.task_id
        record, job, index, sheet = links.get(key, (None, None, None, ''))
        batch_id = record.batch_id if record else None
        created = task.created_at.replace(tzinfo=timezone.utc) if task.created_at else None
        tasks.append(dict(
            task_id=key, filename=_public_name(task.file_name, 'Document'), status=task.status, created_at=created,
            batch_id=batch_id, template_name=_public_name(record.template_name) if record else '', sheet_name=sheet,
            retryable=_retryable(record, job, task) if record else False, usage=usage.get(key),
            retry_of=parents.get(key), retried_as=children.get(key),
            batch_usage=batch_usage.get(batch_id), **_observations(task, positions, index),
        ))
    active = select(ParseTask.task_id).where(ParseTask.status.in_(_ACTIVE)).exists()
    # A worker may finish while this page is being assembled. Keep polling
    # until the page itself reflects that transition.
    has_active = any(row.status in _ACTIVE for row in rows) or db.scalar(select(active))
    return dict(tasks=tasks, total=total, limit=limit, offset=offset, has_active=has_active,
                daily_usage=model_usage.today(db))


def _summaries(db, records):
    rows = [(row, _jobs(row)) for row in records]
    known = _tasks(db, [job['task_id'] for _, jobs in rows for job in jobs], observe=True)
    positions = queue_positions(db) if any(task.status == 'queued' for task in known.values()) else {}
    for row, jobs in rows:
        if not jobs or not row.created_at:
            continue
        tasks = []
        for index, job in enumerate(jobs, 1):
            task = known.get(job['task_id'])
            name = job.get('filename') or (task and task.file_name)
            try:
                name = safe_filename(name)
            except HTTPException:
                break  # Incomplete or malformed legacy aggregate.
            status = task.status if task else 'missing'
            retryable = _retryable(row, job, task)
            extra = _observations(task, positions, index if row.mode is not None else None) if task else {}
            if job.get('source_sheet_name'):
                extra['source_sheet_name'] = job['source_sheet_name']
            tasks.append(dict(task_id=job['task_id'], filename=name, status=status, retryable=retryable, **extra))
        else:
            yield dict(batch_id=row.batch_id, created_at=row.created_at.replace(tzinfo=timezone.utc),
                       mode=row.mode or 'pro', template_name=row.template_name, tasks=tasks,
                       sheet_name=sheet_name(jobs), recoverable=row.mode is not None,
                       can_remove=row.mode is not None and not any(task['status'] in _RUNNING for task in tasks))


def _attach_usage(db, batches):
    """Aggregate once per visible page, counting replaced attempts only in the batch totals."""
    totals = model_usage.batch_totals(db, [batch['batch_id'] for batch in batches])
    tasks = model_usage.task_totals(db, [task['task_id'] for batch in batches for task in batch['tasks']])
    for batch in batches:
        batch['usage'] = totals.get(batch['batch_id'])
        for task in batch['tasks']:
            if task['task_id'] in tasks:
                task['usage'] = tasks[task['task_id']]
    return batches


def page(db, limit, offset):
    current, legacy = _records()
    # Legacy IDs came from /batch/save clients, sometimes with no underlying
    # tasks. Exclude them before counting and slicing so pages have no gaps.
    old = []
    total = db.scalar(select(func.count()).select_from(ParseBatch).where(ParseBatch.mode != _REMOVED))
    legacy = legacy.order_by(BatchResult.created_at.desc(), BatchResult.batch_id.desc())
    for rows in db.execute(legacy).partitions(64):
        for item in _summaries(db, rows):
            total += 1
            if len(old) < offset + limit:
                old.append(item)
    if offset >= total:
        return dict(total=total, batches=[])
    # Even if every legacy entry precedes the page, earlier modern rows can
    # be skipped. Normal installations without legacy entries fetch one page.
    start = max(0, offset - len(old))
    current = current.order_by(ParseBatch.created_at.desc(), ParseBatch.batch_id.desc())
    rows = db.execute(current.offset(start).limit(offset + limit - start))
    entries = old + list(_summaries(db, rows))
    entries.sort(key=lambda entry: (entry['created_at'], entry['batch_id']), reverse=True)
    return dict(total=total, batches=_attach_usage(db, entries[offset - start:offset - start + limit]))


def detail(db, batch_id):
    current, legacy = _records()
    rows = current.where(ParseBatch.batch_id == batch_id).union_all(legacy.where(BatchResult.batch_id == batch_id))
    batch = next(_summaries(db, db.execute(rows)), None)
    if not batch:
        raise HTTPException(404, 'Batch not found.')
    return _attach_usage(db, [batch])[0]


def _drop_index(db, row, ids, *, completed_only):
    """Recheck slots and status in the write itself, including after lock retries."""
    tasks = select(ParseTask.task_id).where(ParseTask.task_id.in_(ids))
    if completed_only:
        allowed = tasks.where(ParseTask.status.in_(_FINISHED)).with_only_columns(func.count(ParseTask.task_id))
        guard = allowed.scalar_subquery() == len(ids)
    else:
        guard = ~tasks.where(ParseTask.status.in_(_RUNNING)).exists()
    conditions = [ParseBatch.batch_id == row.batch_id, ParseBatch.jobs_json == row.jobs_json, guard]
    saved = select(BatchResult.batch_id).where(BatchResult.batch_id == row.batch_id).exists()
    if db.execute(delete(ParseBatch).where(*conditions, ~saved)).rowcount:
        return True
    # A saved aggregate would otherwise reappear through the legacy fallback.
    # Keep only its exclusion marker, without names, prompts or task IDs.
    marker = update(ParseBatch).where(*conditions, saved).values(
        jobs_json='[]', mode=_REMOVED, template_name='', requirement=None)
    return bool(db.execute(marker).rowcount)


def remove(db, batch_id):
    row = db.execute(select(ParseBatch.batch_id, ParseBatch.jobs_json, ParseBatch.mode)
                     .where(ParseBatch.batch_id == batch_id)).first()
    jobs = _jobs(row) if row else []
    if not jobs:
        detail(db, batch_id)  # Missing, deleted or invalid records already return 404.
        raise HTTPException(409, 'This batch is read-only.')
    ids = [job['task_id'] for job in jobs]
    active = select(ParseTask.task_id).where(ParseTask.task_id.in_(ids), ParseTask.status.in_(_RUNNING))
    if db.scalar(active.limit(1)):
        raise HTTPException(409, 'A running batch cannot be removed.')
    if not write_with_retry(db, lambda: _drop_index(db, row, ids, completed_only=False)):
        raise HTTPException(409, _CHANGED)
    return {'batch_id': batch_id}


def prune_history(db):
    """Limit finished indexes only. Running, interrupted and failed batches remain available."""
    try:
        limit = int(os.getenv('A23_BATCH_HISTORY_LIMIT', '100'))
    except ValueError:
        limit = 100
    if limit < 1:
        limit = 100
    visible = ParseBatch.mode != _REMOVED
    if db.scalar(select(func.count()).select_from(ParseBatch).where(visible)) <= limit:
        return 0
    records = select(ParseBatch.batch_id, ParseBatch.mode, ParseBatch.jobs_json).where(visible).order_by(
        ParseBatch.created_at.desc(), ParseBatch.batch_id.desc())
    expired = []
    for rows in db.execute(records).partitions(64):
        groups = [(row, [job['task_id'] for job in _jobs(row)]) for row in rows]
        known = _tasks(db, [task_id for _, ids in groups for task_id in ids])
        for row, ids in groups:
            if ids and all(task_id in known and known[task_id].status in _FINISHED for task_id in ids):
                if limit:
                    limit -= 1
                else:
                    expired.append((row, ids))
    if not expired:
        return 0
    return write_with_retry(db, lambda: sum(
        _drop_index(db, row, ids, completed_only=True) for row, ids in expired))


def maintain_history():
    with SessionLocal() as db:
        recover_interrupted(db)
        prune_history(db)


@contextmanager
def prepare_retry(db, batch_id, task_ids, mode, template_file):
    """Prepare readers first, then atomically claim the selected failed slots."""
    ids = [value.strip() for value in task_ids.split(',')]
    if (not 1 <= len(ids) <= max_batch_files() or len(set(ids)) != len(ids)
            or not all(_ID.fullmatch(value) for value in ids)):
        raise HTTPException(400, 'Select failed tasks to retry.')
    record = db.execute(select(ParseBatch.batch_id, ParseBatch.jobs_json, ParseBatch.mode, ParseBatch.template_name,
                               ParseBatch.requirement).where(ParseBatch.batch_id == batch_id)).first()
    if not record or record.mode == _REMOVED:
        detail(db, batch_id)  # Unknown ID returns 404, known legacy batches are read-only.
        raise HTTPException(409, 'This batch is read-only.')
    jobs = _jobs(record)
    selected = [job for job in jobs if job['task_id'] in ids]
    if len(selected) != len(ids):
        raise HTTPException(409, _CHANGED)
    tasks = _tasks(db, ids)
    sources = []
    retry_of = {}
    for job in selected:
        task = tasks.get(job['task_id'])
        if not task:
            raise HTTPException(409, _UNAVAILABLE)
        if task.status not in _RETRYABLE or record.requirement is None:
            raise HTTPException(409, 'Only failed tasks can be retried.')
        path = _source(job, task)
        if not path:
            raise HTTPException(409, _UNAVAILABLE)
        try:
            with path.open('rb') as stream:
                validate_upload(UploadFile(stream, filename=job['filename']))
        except (OSError, HTTPException):
            raise HTTPException(409, _UNAVAILABLE) from None
        job['task_id'] = uuid.uuid4().hex[:8]
        retry_of[job['task_id']] = task.task_id
        sources.append((job['task_id'], job['filename'], str(path)))

    if (safe_filename(template_file.filename) if template_file else '') != record.template_name:
        raise HTTPException(400, 'Reselect the original template before retrying.')
    template_path = ''
    if template_file:
        template_path = save_upload(template_file, 'batch_template_' + uuid.uuid4().hex[:8], PARSE_TEMPLATE_TYPES)
    try:
        yield sources, template_path, record.requirement, jobs
        failed = select(func.count()).where(ParseTask.task_id.in_(ids), ParseTask.status.in_(_RETRYABLE))
        claim = update(ParseBatch).where(
            ParseBatch.batch_id == batch_id, ParseBatch.jobs_json == record.jobs_json,
            failed.scalar_subquery() == len(ids),
        ).values(jobs_json=json.dumps(jobs, ensure_ascii=False), mode=mode or record.mode)

        def write():
            if db.execute(claim).rowcount != 1:
                raise HTTPException(409, _CHANGED)
            positions = {job['task_id']: i for i, job in enumerate(jobs, 1)}
            insert_parse_tasks(db, sources, 'queued', result_json='', batch_positions=positions,
                               batch_id=batch_id, retry_of=retry_of)

        write_with_retry(db, write, registering=True)
    except BaseException:
        if template_path:
            Path(template_path).unlink(missing_ok=True)
        raise
