"""Restorable intermediate versions, stored as independent deltas from the original."""
from datetime import datetime, timezone
import json
import os
import re
import zlib

from fastapi import HTTPException
from sqlalchemy import case, delete, func, insert, select

from backend import result_revisions as revisions
from backend.database import ParseTask, ResultRevision, ResultRevisionHistory as History


_UNAVAILABLE = 'This result version is unavailable. Refresh the version list.'
_DAMAGED = 'The saved version is damaged and cannot be used.'
_MAX_DELTA = 128 * 1024 * 1024


def history_limit():
    raw = os.getenv('A23_REVISION_HISTORY_LIMIT', '')
    return int(raw) if re.fullmatch(r'[1-9][0-9]?', raw) and int(raw) <= 50 else 10


def _delta(before, after):
    """Omit unchanged branches, including source HTML, excerpts and trace selectors."""
    if type(before) is not type(after):
        return ['set', after]
    if isinstance(after, dict):
        edits = {}
        for key, value in after.items():
            patch = _delta(before[key], value) if key in before else ['set', value]
            if patch is not None:
                edits[key] = patch
        # A legacy /save can replace the whole schema. Field order is also
        # meaningful: the review indices for a fields result follow this order.
        order = None if list(before) == list(after) else list(after)
        return ['map', order, edits] if edits or order is not None else None
    if isinstance(after, list) and len(before) == len(after):
        edits = []
        for index, value in enumerate(after):
            patch = _delta(before[index], value)
            if patch is not None:
                edits.append([index, patch])
        return ['list', edits] if edits else None
    return None if before == after else ['set', after]


def _expand(base, patch):
    """Apply to a freshly decoded baseline. No other historical row is needed."""
    if patch is None:
        return base
    if patch[0] == 'set':
        return patch[1]
    if patch[0] == 'map' and isinstance(base, dict):
        _, order, edits = patch
        for key, change in edits.items():
            base[key] = _expand(base.get(key), change)
        return {key: base[key] for key in order} if order is not None else base
    if patch[0] == 'list' and isinstance(base, list):
        for index, change in patch[1]:
            if type(index) is not int or index < 0:
                raise ValueError
            base[index] = _expand(base[index], change)
        return base
    raise ValueError


def _summary(version, entry):
    # Only public counters and action metadata belong in the picker, never
    # cell samples, file paths, rule sets or values from a result.
    try:
        action, at = entry['action'], entry['at']
        if action not in ('save', 'restore', 'rollback') or not isinstance(at, str):
            raise ValueError
        datetime.fromisoformat(at)
        result = dict(version=version, at=at, action=action)
        for key in ('changed', 'confirmed'):
            if type(entry[key]) is not int or entry[key] < 0:
                raise ValueError
            result[key] = entry[key]
        if action == 'rollback':
            target = entry['target_version']
            if type(target) is not int or not 0 <= target < version:
                raise ValueError
            result['target_version'] = target
        return result
    except (KeyError, TypeError, ValueError):
        raise HTTPException(409, _DAMAGED) from None


def _current_summary(version, state):
    if not state['history']:
        raise HTTPException(409, _DAMAGED)
    return _summary(version, state['history'][0])


def _review(data, state):
    rows, names, _ = revisions._layout(data)
    size = len(rows) if rows is not None else len(names)
    confirmed = revisions._indices(state['confirmed'], size)
    pending = revisions._indices(state['pending'], size)
    rules = state['rules_key']
    if confirmed & pending or not isinstance(rules, str) or (rules and not revisions._ID.fullmatch(rules)):
        raise HTTPException(409, _DAMAGED)
    return dict(confirmed=sorted(confirmed), pending=sorted(pending), rules_key=rules)


def archive(db, task_id, current_json, revision):
    """Archive the outgoing value inside the caller's version-checked write transaction."""
    try:
        original = revisions._decode(revision.original_json)
        current = revisions._decode(current_json)
        state = revisions._metadata(revision.metadata_json)
        review = _review(current, state)
    except HTTPException:
        # Older full-replacement saves accepted empty or incomplete payloads.
        # Do not fabricate a selectable version or prevent their replacement.
        if revision.legacy_only:
            return
        raise HTTPException(409, _DAMAGED) from None
    version = revision.version
    summary = _current_summary(version, state)
    # Bind the patch to the exact immutable baseline. A valid but accidentally
    # replaced original must not silently supply different evidence on rollback.
    record = dict(task_id=task_id, version=version, baseline_crc=zlib.crc32(revision.original_json.encode()),
                  review=review, patch=_delta(original, current))
    encoded = json.dumps(record, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(encoded) > _MAX_DELTA:
        raise HTTPException(413, revisions._LARGE)
    db.execute(insert(History).values(task_id=task_id, version=version,
                                     summary_json=json.dumps(summary), snapshot=zlib.compress(encoded)))
    cutoff = select(History.version).where(History.task_id == task_id).order_by(
        History.version.desc()).offset(history_limit()).limit(1)
    db.execute(delete(History).where(History.task_id == task_id, History.version <= cutoff.scalar_subquery())
               .execution_options(synchronize_session=False))


def archived(db, task_id, version, original_json):
    retained = select(History.version).where(History.task_id == task_id).order_by(
        History.version.desc()).limit(history_limit())
    blob = db.scalar(select(History.snapshot).where(History.task_id == task_id,
                                                   History.version == version, History.version.in_(retained)))
    if blob is None:
        raise HTTPException(409, _UNAVAILABLE)
    try:
        decoder = zlib.decompressobj()
        decoded = decoder.decompress(blob, _MAX_DELTA + 1)
        if not decoder.eof or decoder.unused_data or len(decoded) > _MAX_DELTA:
            raise ValueError
        record = json.loads(decoded)
        if (record['task_id'] != task_id or record['version'] != version
                or record['baseline_crc'] != zlib.crc32(original_json.encode())):
            raise ValueError
        data = _expand(revisions._decode(original_json), record['patch'])
        return data, _review(data, record['review'])
    except (HTTPException, zlib.error, KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
        raise HTTPException(409, _DAMAGED) from None


def _task(db, task_id, *columns):
    row = db.execute(select(ParseTask.status, ResultRevision.version, ResultRevision.metadata_json, *columns)
                     .select_from(ParseTask).outerjoin(ResultRevision, ResultRevision.task_id == ParseTask.task_id)
                     .where(ParseTask.task_id == task_id)).first()
    if not row:
        raise HTTPException(404, 'Task not found.')
    if row.status not in ('parsed', 'completed'):
        raise HTTPException(409, revisions._INCOMPLETE)
    return row


def read_snapshot(db, task_id, version=None):
    """Return (version, result data, review state) without ending the caller's read transaction."""
    if version is not None and (type(version) is not int or not 0 <= version < 2**63):
        raise HTTPException(400, revisions._INVALID)
    raw = ParseTask.result_json
    if version is not None:
        raw = case((func.coalesce(ResultRevision.version, 0) == version, raw),
                   else_=ResultRevision.original_json)
    row = _task(db, task_id, raw.label('raw'))
    latest = row.version or 0
    if version is None:
        version = latest
    if version > latest:
        raise HTTPException(409, _UNAVAILABLE)
    if 0 < version < latest:
        return version, *archived(db, task_id, version, row.raw)
    data = revisions._decode(row.raw)
    state = revisions._metadata(row.metadata_json if version else None)
    return version, data, _review(data, state)


def versions(db, task_id):
    """R13 summaries are not snapshots. List only recoverable versions plus the two endpoints."""
    task = _task(db, task_id, ParseTask.created_at)
    version, limit = task.version or 0, history_limit()
    entries = []
    if version:
        entries.append(_current_summary(version, revisions._metadata(task.metadata_json)))
        stmt = select(History.version, History.summary_json).where(
            History.task_id == task_id, History.version < version).order_by(History.version.desc()).limit(limit)
        for key, raw in db.execute(stmt):
            entries.append(_summary(key, revisions._decode(raw)))
    at = task.created_at.replace(tzinfo=timezone.utc).isoformat() if task.created_at else None
    entries.append(dict(version=0, at=at, action='original', changed=0, confirmed=0))
    return dict(version=version, limit=limit, versions=entries)
