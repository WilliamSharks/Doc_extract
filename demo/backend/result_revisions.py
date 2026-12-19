"""Versioned result edits. Never use a client-provided copy as the original extraction."""
from datetime import datetime, timezone
import json
import math
import os
import re

from fastapi import HTTPException
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from backend.database import ParseTask, ResultRevision, write_with_retry


_INVALID = 'Invalid result revision request.'
_COORDINATE = 'Select existing result cells or rows.'
_VALUE = 'Use plain cell values of at most 32,767 characters.'
_LARGE = 'Too many result changes. Save a smaller selection.'
_CONFLICT = 'This result has changed. Reload it before saving.'
_INCOMPLETE = 'Only complete extraction results can be revised.'
_MISSING = 'No original result is available to restore.'
_FAILED = 'Could not save result changes. Try again later.'
_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
_UNSAFE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')
_MAX_BYTES = 16 * 1024 * 1024
_HISTORY = 20


def max_changes():
    raw = os.getenv('A23_REVISION_MAX_CHANGES', '')
    if re.fullmatch('[1-9][0-9]{0,5}', raw) and int(raw) <= 100000:
        return int(raw)
    return 10000


async def read_request(request):
    """Enforce the limit for chunked requests too, before decoding a large JSON object."""
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _MAX_BYTES:
            raise HTTPException(413, _LARGE)
        raw.extend(chunk)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(400, _INVALID) from None


def _validate(payload, restore):
    if not isinstance(payload, dict) or set(payload) != {'items'}:
        raise HTTPException(400, _INVALID)
    items = payload['items']
    if not isinstance(items, list) or not items:
        raise HTTPException(400, _INVALID)
    if len(items) > 100:
        raise HTTPException(413, _LARGE)
    keys = {'task_id', 'version'}
    allowed = keys if restore else keys | {'changes', 'confirmed', 'pending', 'rules_key'}
    known, total, limit = set(), 0, max_changes()
    for item in items:
        if not isinstance(item, dict) or not keys <= item.keys() <= allowed:
            raise HTTPException(400, _INVALID)
        task_id, version = item['task_id'], item['version']
        if (not isinstance(task_id, str) or not _ID.fullmatch(task_id) or task_id in known
                or type(version) is not int or not 0 <= version < 2**63 - 1):
            raise HTTPException(400, _INVALID)
        known.add(task_id)
        if restore:
            continue
        rules_key = item.get('rules_key', '')
        if not isinstance(rules_key, str) or (rules_key and not _ID.fullmatch(rules_key)):
            raise HTTPException(400, _INVALID)
        changes = item.get('changes', [])
        if not isinstance(changes, list) or not (changes or 'confirmed' in item or 'pending' in item):
            raise HTTPException(400, _INVALID)
        total += len(changes)
        if len(changes) > limit or total > 100000:
            raise HTTPException(413, _LARGE)
        cells = set()
        for change in changes:
            if not isinstance(change, dict) or set(change) != {'row', 'field', 'value'}:
                raise HTTPException(400, _INVALID)
            row, field, value = change['row'], change['field'], change['value']
            if (type(row) is not int or row < 0 or not isinstance(field, str) or not field.strip()
                    or len(field) > 32767 or _UNSAFE.search(field) or (row, field) in cells):
                raise HTTPException(400, _COORDINATE)
            cells.add((row, field))
            if (isinstance(value, (dict, list)) or (isinstance(value, float) and not math.isfinite(value))
                    or (isinstance(value, str) and (len(value) > 32767 or _UNSAFE.search(value)))):
                raise HTTPException(400, _VALUE)
    return items


def _indices(values, count):
    if (not isinstance(values, list) or len(values) > count
            or any(type(i) is not int or not 0 <= i < count for i in values)
            or len(set(values)) != len(values)):
        raise HTTPException(400, _COORDINATE)
    return set(values)


def _decode(raw):
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise HTTPException(409, _INCOMPLETE)
    return data


def _layout(data):
    """Rows use the original task positions, fields use the ordered field names."""
    mode = data.get('mode', 'fields')
    if mode == 'rows':
        rows = data.get('rows')
        columns = data.get('columns') or data.get('template_headers') or []
        if (not isinstance(rows, list) or not rows or not isinstance(columns, list)
                or not all(isinstance(name, str) for name in columns)
                or not all(row is None or isinstance(row, dict) for row in rows)):
            raise HTTPException(409, _INCOMPLETE)
        names = set(columns)
        for row in rows:
            if row:
                names.update(row)
        if names and any(isinstance(row, dict) for row in rows):
            return rows, names, None
    elif mode == 'fields':
        fields = data.get('fields')
        if isinstance(fields, dict) and fields:
            return None, list(fields), fields
    raise HTTPException(409, _INCOMPLETE)


def _change(data, item, state):
    rows, names, fields = _layout(data)
    count = len(rows) if rows is not None else len(names)
    rules_key = item.get('rules_key', '')
    reset = rules_key != state.get('rules_key', '')
    confirmed = _indices(item.get('confirmed', [] if reset else state.get('confirmed', [])), count)
    pending = _indices(item.get('pending', [] if reset else state.get('pending', [])), count)
    if 'confirmed' in item and 'pending' in item and confirmed & pending:
        raise HTTPException(400, _COORDINATE)
    if 'confirmed' in item:
        pending -= confirmed
    if 'pending' in item:
        confirmed -= pending

    changed = {}
    for change in item.get('changes', []):
        index, name, value = change['row'], change['field'], change['value']
        if index >= count:
            raise HTTPException(400, _COORDINATE)
        if rows is not None:
            if name not in names:
                raise HTTPException(400, _COORDINATE)
            if rows[index] is None:
                rows[index] = {}
            target = rows[index]
        else:
            if names[index] != name:
                raise HTTPException(400, _COORDINATE)
            target = fields
        key = name
        if isinstance(target.get(key), dict):
            target, key = target[key], 'value'
        old = target.get(key)
        if isinstance(old, (list, dict)):
            raise HTTPException(400, _COORDINATE)
        if key in target and type(old) is type(value) and old == value:
            continue
        target[key] = value
        changed[(index if rows is not None else None, name)] = value
        if 'confirmed' not in item or index not in confirmed:
            confirmed.discard(index)
            pending.add(index)

    if changed and rows is not None and isinstance(data.get('preview_rows'), list):
        data['preview_rows'] = rows[:len(data['preview_rows'])]
    if changed and isinstance(data.get('trace_items'), list):
        for trace in data['trace_items']:
            if not isinstance(trace, dict) or not isinstance(trace.get('field'), str):
                continue
            index = trace.get('row_index') if rows is not None else None
            if rows is not None and type(index) is not int:
                continue
            coordinate = (index, trace['field'])
            if coordinate in changed:
                # Keep evidence, search text, source selectors and excerpts untouched.
                trace['value'] = changed[coordinate]
                if 'display_value' in trace:
                    trace['display_value'] = changed[coordinate]
    state.update(confirmed=sorted(confirmed), pending=sorted(pending), rules_key=rules_key)
    samples = []
    for index, name in changed:
        samples.append(dict(row=index if rows is not None else names.index(name), field=name[:128]))
        if len(samples) == 5:
            break
    return len(changed), samples


def _metadata(raw):
    if raw is None:
        return dict(confirmed=[], pending=[], rules_key='', history=[])
    state = _decode(raw)
    if (set(state) != {'confirmed', 'pending', 'history', 'rules_key'}
            or not isinstance(state['rules_key'], str)
            or not all(isinstance(state[key], list) for key in ('confirmed', 'pending', 'history'))):
        raise HTTPException(409, _INCOMPLETE)
    return state


def _begin(db):
    # A first edit has no revision row to lock. Serialize SQLite writers before
    # reading the current version, including on each retry after a busy commit.
    connection = db.connection()
    if connection.dialect.name == 'sqlite' and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN IMMEDIATE')


def _load(db, task_id, *, restore=False):
    task = db.execute(select(ParseTask.status, ParseTask.result_json).where(
        ParseTask.task_id == task_id).with_for_update()).first()
    if not task:
        raise HTTPException(404, 'Task not found.')
    stmt = select(ResultRevision.version, ResultRevision.metadata_json, ResultRevision.legacy_only)
    if restore:
        stmt = stmt.add_columns(ResultRevision.original_json)
    revision = db.execute(stmt.where(ResultRevision.task_id == task_id)).first()
    return task, revision


def _store(db, task_id, task, revision, state, *, changed=0, samples=(), restore=False, legacy=False):
    entry = dict(at=datetime.now(timezone.utc).isoformat(), action='restore' if restore else 'save',
                 changed=changed, confirmed=len(state['confirmed']), samples=list(samples))
    state['history'] = [entry, *state['history'][:_HISTORY - 1]]
    version = revision.version + 1 if revision else 1
    values = dict(version=version, metadata_json=json.dumps(state, ensure_ascii=False), legacy_only=int(legacy))
    if revision:
        stmt = update(ResultRevision).where(ResultRevision.task_id == task_id,
                                            ResultRevision.version == revision.version).values(**values)
        if db.execute(stmt).rowcount != 1:
            raise HTTPException(409, _CONFLICT)
    else:
        db.execute(insert(ResultRevision).values(task_id=task_id, original_json=task.result_json, **values))
    return dict(version=version, has_original=True, **state)


def protect_legacy_save(db, task_id):
    """Run in the existing save transaction, including the embedded compatibility routes."""
    _begin(db)
    task, revision = _load(db, task_id)
    if revision and not revision.legacy_only:
        raise HTTPException(409, _CONFLICT)
    if task.status in ('parsed', 'completed') and task.result_json:
        state = _metadata(revision.metadata_json if revision else None)
        _store(db, task_id, task, revision, state, legacy=True)


def apply(db, payload, *, restore=False):
    items = _validate(payload, restore)

    def write():
        _begin(db)
        saved = {}
        # Lock in a deterministic order. Keep only one full result in memory
        # at a time. A later conflict rolls back the entire selection.
        for item in sorted(items, key=lambda entry: entry['task_id']):
            key = item['task_id']
            task, revision = _load(db, key, restore=restore)
            if task.status not in ('parsed', 'completed'):
                raise HTTPException(409, _INCOMPLETE)
            if item['version'] != (revision.version if revision else 0):
                raise HTTPException(409, _CONFLICT)
            state = _metadata(revision.metadata_json if revision else None)
            if restore:
                if not revision:
                    raise HTTPException(409, _MISSING)
                raw = revision.original_json
                _layout(_decode(raw))
                state.update(confirmed=[], pending=[], rules_key='')
                changed, samples = 0, []
            else:
                data = _decode(task.result_json)
                changed, samples = _change(data, item, state)
                raw = json.dumps(data, ensure_ascii=False, allow_nan=False) if changed else task.result_json
            saved[key] = _store(db, key, task, revision, state, changed=changed, samples=samples, restore=restore)
            if restore or changed:
                db.execute(update(ParseTask).where(ParseTask.task_id == key).values(status='completed', result_json=raw))
            elif task.status != 'completed':
                # Confirming rows alone must not rewrite a large result document.
                db.execute(update(ParseTask).where(ParseTask.task_id == key).values(status='completed'))
        return {'items': [dict(task_id=item['task_id'], revision=saved[item['task_id']]) for item in items]}

    try:
        return write_with_retry(db, write)
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, _CONFLICT) from None
    except (SQLAlchemyError, ValueError, RecursionError):
        db.rollback()
        raise HTTPException(503, _FAILED) from None


def load_result(db, task_id, *, original=False):
    """Return data and its version from one snapshot, with no second body for ordinary reads."""
    raw = ParseTask.result_json
    if original:
        raw = func.coalesce(ResultRevision.original_json, raw)
    return db.execute(select(ParseTask.status, raw.label('result_json'),
                             ResultRevision.version, ResultRevision.metadata_json)
                      .select_from(ParseTask).outerjoin(ResultRevision, ResultRevision.task_id == ParseTask.task_id)
                      .where(ParseTask.task_id == task_id)).first()


def attach(result, task):
    result.pop('revision', None)
    if task.version is not None:
        result['revision'] = dict(version=task.version, has_original=True, **_metadata(task.metadata_json))


def has_revisions(db, task_ids):
    for index in range(0, len(task_ids), 500):
        stmt = select(ResultRevision.task_id).where(ResultRevision.task_id.in_(task_ids[index:index + 500]))
        if db.scalar(stmt.limit(1)) is not None:
            return True
    return False
