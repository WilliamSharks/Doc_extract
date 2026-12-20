"""Restorable intermediate versions, stored as independent deltas from the original."""
from datetime import datetime, timezone
from itertools import zip_longest
import json
import os
import re
import zlib

from fastapi import HTTPException
from sqlalchemy import case, delete, func, insert, select, text

from backend import finance, quality_rules, result_revisions as revisions
from backend.database import FinanceRuleSnapshot, ParseTask, ResultRevision, ResultRevisionHistory as History


_UNAVAILABLE = 'This result version is unavailable. Refresh the version list.'
_DAMAGED = 'The saved version is damaged and cannot be used.'
_MAX_DELTA = 128 * 1024 * 1024


def history_limit():
    raw = os.getenv('A23_REVISION_HISTORY_LIMIT', '')
    return int(raw) if re.fullmatch(r'[1-9][0-9]?', raw) and int(raw) <= 50 else 10


def _delta(before, after):
    """Omit unchanged branches, including source HTML, excerpts and trace selectors."""
    if before is after:
        return None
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
        order = None if len(before) == len(after) and all(a == b for a, b in zip(before, after)) else list(after)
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


def window_delta(db, task_id):
    """Build an ordinary independent history patch without decoding two documents.

    Immutable metadata and array placement must agree exactly. A full legacy
    replacement, changed array length or irregular shape needs the general diff.
    """
    from backend.revision_windows import Unsupported, baseline_crc
    from backend.result_pages import _DOC

    shape = db.execute(text("""
        SELECT json_replace(t.result_json, '$.rows',null,'$.preview_rows',null,'$.trace_items',null)
              =json_replace(r.original_json,'$.rows',null,'$.preview_rows',null,'$.trace_items',null) AS same,
               json_type(t.result_json,'$.rows'), json_type(r.original_json,'$.rows'),
               json_type(t.result_json,'$.preview_rows'), json_type(r.original_json,'$.preview_rows'),
               json_type(t.result_json,'$.trace_items'), json_type(r.original_json,'$.trace_items'),
               t.result_json=r.original_json AS unchanged
        FROM parse_tasks t JOIN result_revisions r ON t.task_id=r.task_id
        WHERE t.task_id=:task_id AND json_valid(r.original_json)
    """), dict(task_id=task_id)).first()
    if not shape or not shape.same:
        raise Unsupported
    if shape.unchanged:
        return baseline_crc(db, task_id), None
    changes = {}
    stream = text(_DOC + "SELECT e.type, e.value FROM doc CROSS JOIN json_each(payload, :path) e")
    for i, name in enumerate(('rows', 'preview_rows', 'trace_items')):
        current_kind, original_kind = shape[1 + 2 * i:3 + 2 * i]
        if current_kind != original_kind or current_kind not in ('array', None):
            raise Unsupported
        if current_kind is None:
            continue
        params = dict(task_id=task_id, path='$.' + name)
        edits = []
        # Two forward cursors avoid a quadratic per-row lookup into the JSON arrays.
        with db.execute(stream, dict(params, original=True)) as base, \
                db.execute(stream, dict(params, original=False)) as current:
            for index, (a, b) in enumerate(zip_longest(base, current)):
                if a is None or b is None:
                    raise Unsupported
                if a == b:
                    continue
                if a.type not in ('object', 'null') or b.type not in ('object', 'null'):
                    raise Unsupported
                patch = _delta(json.loads(a.value or 'null'), json.loads(b.value or 'null'))
                if patch is not None:
                    edits.append([index, patch])
        if edits:
            changes[name] = ['list', edits]
    return baseline_crc(db, task_id), (['map', None, changes] if changes else None)


def archive(db, task_id, current_json, revision, *, projected=None):
    """Archive the outgoing value inside the caller's version-checked write transaction."""
    try:
        if projected is None:
            original = revisions._decode(revision.original_json)
            current = revisions._decode(current_json)
            crc = zlib.crc32(revision.original_json.encode())
            patch = _delta(original, current)
        else:
            current, crc, patch = projected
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
    record = dict(task_id=task_id, version=version, baseline_crc=crc, review=review, patch=patch)
    encoded = json.dumps(record, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(encoded) > _MAX_DELTA:
        raise HTTPException(413, revisions._LARGE)
    db.execute(insert(History).values(task_id=task_id, version=version,
                                     summary_json=json.dumps(summary), snapshot=zlib.compress(encoded)))
    cutoff = select(History.version).where(History.task_id == task_id).order_by(
        History.version.desc()).offset(history_limit()).limit(1)
    # Both deletes share the same cutoff before the history rows disappear.
    db.execute(delete(FinanceRuleSnapshot).where(FinanceRuleSnapshot.task_id == task_id,
                                                FinanceRuleSnapshot.version <= cutoff.scalar_subquery())
               .execution_options(synchronize_session=False))
    db.execute(delete(History).where(History.task_id == task_id, History.version <= cutoff.scalar_subquery())
               .execution_options(synchronize_session=False))


def save_finance_snapshot(db, task_id, version, definitions):
    if definitions:
        raw = finance.rule_json(dict(task_id=task_id, version=version, **definitions))
        db.execute(insert(FinanceRuleSnapshot).values(task_id=task_id, version=version,
                                                     rules_json=raw, sha256=finance.rule_sha256(definitions)))


def finance_snapshot(db, task_id, version):
    model = FinanceRuleSnapshot
    row = db.execute(select(model.rules_json, model.sha256).where(
        model.task_id == task_id, model.version == version)).first()
    if row:
        return quality_rules.load_finance_snapshot(task_id, version, row.rules_json, row.sha256)
    return None


def _finance_summaries(db, task_id, entries):
    by_version = {entry['version']: entry for entry in entries}
    model = FinanceRuleSnapshot
    query = select(model.version, model.rules_json, model.sha256).where(
        model.task_id == task_id, model.version.in_(by_version))
    for version, raw, digest in db.execute(query):
        try:
            snapshot = quality_rules.load_finance_snapshot(task_id, version, raw, digest)
        except HTTPException:
            by_version[version]['finance'] = dict(damaged=True, rules=[])
            continue
        # Only the field labels required to select an installment audit leave storage.
        choices = [dict(rule=i, column=r['column'], contract=r['contract'], payment=r['payment'],
                        as_of=r['as_of'], sha256=finance.rule_sha256(r))
                   for i, r in enumerate(snapshot['rules']) if r['type'] == 'installments']
        by_version[version]['finance'] = dict(sha256=digest, rules=choices, review_date=snapshot['review_date'],
                                              engine_version=snapshot.get('engine_version'))


def retained_versions(task_id):
    return select(History.version).where(History.task_id == task_id).order_by(
        History.version.desc()).limit(history_limit())


def _record(db, task_id, version, crc):
    retained = retained_versions(task_id)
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
        if (record['task_id'] != task_id or record['version'] != version or record['baseline_crc'] != crc):
            raise ValueError
        return record
    except (zlib.error, KeyError, TypeError, ValueError, RecursionError):
        raise HTTPException(409, _DAMAGED) from None


def archived(db, task_id, version, original_json):
    record = _record(db, task_id, version, zlib.crc32(original_json.encode()))
    try:
        data = _expand(revisions._decode(original_json), record['patch'])
        return data, _review(data, record['review'])
    except (HTTPException, KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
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
        _finance_summaries(db, task_id, entries)
    at = task.created_at.replace(tzinfo=timezone.utc).isoformat() if task.created_at else None
    entries.append(dict(version=0, at=at, action='original', changed=0, confirmed=0))
    return dict(version=version, limit=limit, versions=entries)
