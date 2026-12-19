"""Durable, ordered parse batches. Only selected metadata is exposed to the UI."""
from contextlib import contextmanager
from datetime import timezone
import json
from pathlib import Path
import re
import uuid

from fastapi import HTTPException, UploadFile
from sqlalchemy import func, insert, literal, select, update

from backend.database import (
    BatchResult, ParseBatch, ParseTask, SessionLocal, insert_parse_tasks, write_with_retry,
)
from backend.file_storage import (
    PARSE_TEMPLATE_TYPES, max_batch_files, max_upload_bytes, safe_filename, save_upload,
    stored_history_path, validate_upload,
)

_ID = re.compile(r'[a-zA-Z0-9_-]{1,64}')
_CHANGED = 'The batch has changed. Refresh the batch history.'
_UNAVAILABLE = 'The source file is unavailable. Select the failed file again.'


def register(db, sources, mode, template_name, requirement):
    batch_id = uuid.uuid4().hex[:12]
    jobs = [dict(task_id=task_id, source_id=task_id, filename=name) for task_id, name, _ in sources]
    stmt = insert(ParseBatch).values(batch_id=batch_id, jobs_json=json.dumps(jobs, ensure_ascii=False),
                                     mode=mode, template_name=template_name, requirement=requirement)

    def write():
        db.execute(stmt)
        insert_parse_tasks(db, sources, 'processing', result_json='')

    write_with_retry(db, write)
    return batch_id


def release_requirement(batch_id, task_ids):
    """No retry needs the private prompt once every current task has succeeded."""
    with SessionLocal() as db:
        record = db.execute(select(ParseBatch.batch_id, ParseBatch.mode, ParseBatch.jobs_json)
                            .where(ParseBatch.batch_id == batch_id)).first()
        if not record or [job['task_id'] for job in _jobs(record)] != task_ids:
            return
        completed = select(func.count()).where(
            ParseTask.task_id.in_(task_ids), ParseTask.status.in_(('parsed', 'completed', 'cancelled')))
        if db.scalar(completed) == len(task_ids):
            stmt = update(ParseBatch).where(
                ParseBatch.batch_id == batch_id, ParseBatch.jobs_json == record.jobs_json,
            ).values(requirement=None)
            write_with_retry(db, lambda: db.execute(stmt))


def _records():
    # Old exported aggregates may supply an ordered set of IDs, but never a
    # trustworthy source reference or prompt. Do not read their result bodies.
    current = select(ParseBatch.batch_id, ParseBatch.created_at, ParseBatch.mode,
                     ParseBatch.template_name, ParseBatch.jobs_json,
                     ParseBatch.requirement.is_not(None).label('has_requirement'))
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
                if not _ID.fullmatch(job.get('source_id', '')) or safe_filename(job.get('filename')) != job['filename']:
                    return []
        if len({job['task_id'] for job in jobs}) == len(jobs):
            return jobs
    except (ValueError, TypeError, RecursionError, HTTPException):
        pass
    return []


def _tasks(db, ids):
    tasks = {}
    for i in range(0, len(ids), 500):
        stmt = select(ParseTask.task_id, ParseTask.file_name, ParseTask.file_path, ParseTask.status).where(
            ParseTask.task_id.in_(ids[i:i + 500]))
        tasks.update((row.task_id, row) for row in db.execute(stmt))
    return tasks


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


def _summaries(db, records):
    rows = [(row, _jobs(row)) for row in records]
    known = _tasks(db, [job['task_id'] for _, jobs in rows for job in jobs])
    for row, jobs in rows:
        if not jobs or not row.created_at:
            continue
        tasks = []
        for job in jobs:
            task = known.get(job['task_id'])
            name = job.get('filename') or (task and task.file_name)
            try:
                name = safe_filename(name)
            except HTTPException:
                break  # Incomplete or malformed legacy aggregate.
            status = task.status if task else 'missing'
            retryable = bool(row.has_requirement and status == 'error' and _source(job, task))
            tasks.append(dict(task_id=job['task_id'], filename=name, status=status, retryable=retryable))
        else:
            yield dict(batch_id=row.batch_id, created_at=row.created_at.replace(tzinfo=timezone.utc),
                       mode=row.mode or 'pro', template_name=row.template_name, tasks=tasks,
                       recoverable=row.mode is not None)


def page(db, limit, offset):
    current, legacy = _records()
    # Legacy IDs came from /batch/save clients, sometimes with no underlying
    # tasks. Exclude them before counting and slicing so pages have no gaps.
    old = []
    total = db.scalar(select(func.count()).select_from(ParseBatch))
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
    return dict(total=total, batches=entries[offset - start:offset - start + limit])


def detail(db, batch_id):
    current, legacy = _records()
    rows = current.where(ParseBatch.batch_id == batch_id).union_all(legacy.where(BatchResult.batch_id == batch_id))
    batch = next(_summaries(db, db.execute(rows)), None)
    if not batch:
        raise HTTPException(404, 'Batch not found.')
    return batch


@contextmanager
def prepare_retry(db, batch_id, task_ids, mode, template_file):
    """Prepare readers first, then atomically claim the selected failed slots."""
    ids = [value.strip() for value in task_ids.split(',')]
    if (not 1 <= len(ids) <= max_batch_files() or len(set(ids)) != len(ids)
            or not all(_ID.fullmatch(value) for value in ids)):
        raise HTTPException(400, 'Select failed tasks to retry.')
    record = db.execute(select(ParseBatch.batch_id, ParseBatch.jobs_json, ParseBatch.mode, ParseBatch.template_name,
                               ParseBatch.requirement).where(ParseBatch.batch_id == batch_id)).first()
    if not record:
        detail(db, batch_id)  # Unknown ID returns 404, known legacy batches are read-only.
        raise HTTPException(409, 'This batch is read-only.')
    jobs = _jobs(record)
    selected = [job for job in jobs if job['task_id'] in ids]
    if len(selected) != len(ids):
        raise HTTPException(409, _CHANGED)
    tasks = _tasks(db, ids)
    sources = []
    for job in selected:
        task = tasks.get(job['task_id'])
        if not task:
            raise HTTPException(409, _UNAVAILABLE)
        if task.status != 'error' or record.requirement is None:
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
        sources.append((job['task_id'], job['filename'], str(path)))

    if (safe_filename(template_file.filename) if template_file else '') != record.template_name:
        raise HTTPException(400, 'Reselect the original template before retrying.')
    template_path = ''
    if template_file:
        template_path = save_upload(template_file, 'batch_template_' + uuid.uuid4().hex[:8], PARSE_TEMPLATE_TYPES)
    try:
        yield sources, template_path, record.requirement, jobs
        failed = select(func.count()).where(ParseTask.task_id.in_(ids), ParseTask.status == 'error')
        claim = update(ParseBatch).where(
            ParseBatch.batch_id == batch_id, ParseBatch.jobs_json == record.jobs_json,
            failed.scalar_subquery() == len(ids),
        ).values(jobs_json=json.dumps(jobs, ensure_ascii=False), mode=mode or record.mode)

        def write():
            if db.execute(claim).rowcount != 1:
                raise HTTPException(409, _CHANGED)
            insert_parse_tasks(db, sources, 'processing', result_json='')

        write_with_retry(db, write)
    except BaseException:
        if template_path:
            Path(template_path).unlink(missing_ok=True)
        raise
