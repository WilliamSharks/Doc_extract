"""Versioned row decisions and bounded, private reports for cross-file duplicate groups."""
from collections import defaultdict
from contextlib import closing
import csv
from itertools import islice
import json
import os
import re

from fastapi import HTTPException
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from backend import (batch_duplicates, duplicate_retention, finance, quality_index, quality_rules, result_exports,
                     result_pages, result_quality, revision_diffs)
from backend.database import DuplicateDecision as Decision, DuplicateReview as Review, write_with_retry


_INVALID = 'Invalid duplicate review request.'
_CONFLICT = 'The results or duplicate decisions have changed. Recheck the groups and try again.'
_FAILED = 'Could not load or save the duplicate review. Try again later.'
_TOO_LARGE = 'The duplicate report exceeds the export limit. Select fewer files.'
_ACTION_KEYS = {
    'groups': {'offset', 'limit'},
    'detail': {'snapshot', 'group', 'offset', 'limit'},
    'decide': {'snapshot', 'revision', 'group', 'changes'},
    'export': {'snapshot', 'revision', 'format'},
}
_STATUS = ('pending', 'keep', 'ignore')
_MAX_COLUMNS = 64
_MAX_TEXT = 512
_MASK = '[Redacted]'


def export_limit():
    raw = os.environ.get('A23_DUPLICATE_EXPORT_MAX_ROWS', '')
    return int(raw) if re.fullmatch('[1-9][0-9]{0,6}', raw) and int(raw) <= 1_000_000 else 1_000_000


def _invalid():
    raise HTTPException(400, _INVALID)


def _number(value, maximum=2**63 - 1):
    if type(value) is not int or not 0 <= value <= maximum:
        _invalid()
    return value


def _validate(action, payload):
    tasks, fields = batch_duplicates.selection(payload)
    if action not in _ACTION_KEYS or payload.keys() - {'items', 'fields'} - _ACTION_KEYS[action]:
        _invalid()
    if action != 'groups':
        snapshot = payload.get('snapshot')
        if not isinstance(snapshot, str) or not re.fullmatch('[a-f0-9]{64}', snapshot):
            _invalid()
    if action in ('groups', 'detail'):
        _number(payload.get('offset', 0))
        if not _number(payload.get('limit', 10), 100):
            _invalid()
    if action in ('detail', 'decide'):
        _number(payload.get('group'))
    if action in ('decide', 'export'):
        _number(payload.get('revision'), 2**63 - 2)
    if action == 'decide':
        changes = payload.get('changes')
        if not isinstance(changes, list) or not 1 <= len(changes) <= 100:
            _invalid()
        seen = set()
        for change in changes:
            if (not isinstance(change, dict) or set(change) != {'index', 'status'}
                    or _number(change['index']) in seen or change['status'] not in _STATUS):
                _invalid()
            seen.add(change['index'])
    if action == 'export' and payload.get('format') not in ('csv', 'json'):
        _invalid()
    return tasks, fields


def _counts(db, snapshot, group=None):
    query = select(Decision.status, func.count()).where(Decision.snapshot == snapshot)
    if group is not None:
        query = query.where(Decision.group_number == group)
    counts = dict(db.execute(query.group_by(Decision.status)).all())
    return dict(kept=counts.get('keep', 0), ignored=counts.get('ignore', 0))


def _source(db, index):
    """Prefer an existing review, even one with every decision explicitly reset."""
    scopes = (index.snapshot, *index.earlier)
    query = select(Review.snapshot, Review.revision, Review.superseded_at.is_(None).label('active'))
    rows = {r.snapshot: r for r in db.execute(query.where(Review.snapshot.in_(scopes)))}
    for scope in scopes:
        if scope in rows:
            if scope != index.snapshot and not rows[scope].active:
                break  # Never resurrect an even older, unlinked review.
            return scope, rows[scope].revision
    return index.snapshot, 0


def _project(db, tasks, fields, index, scope, cache):
    """Read-only recovery. Retain one status byte per member, never any document text."""
    stamp = quality_index.snapshot_stamp(db.connection()) if cache else None
    key = ('legacy-duplicates', stamp, index.snapshot, scope) if stamp else None
    existing = quality_index.cache_get(key) if key else None
    if existing is not None:
        return existing
    markers = bytearray(index.rows)
    query = (select(Decision.group_number, Decision.member, Decision.status)
             .where(Decision.snapshot == scope).order_by(Decision.group_number, Decision.member))
    with db.execute(query.execution_options(yield_per=256)) as cursor:
        valid = (r for r in cursor if type(r.group_number) is int and type(r.member) is int)
        row = next(valid, None)
        if row is not None:
            for source, start, size in index.compatible_groups(db, tasks, fields, scope):
                while row and row.group_number < source:
                    row = next(valid, None)
                while row and row.group_number == source:
                    if 0 <= row.member < size and row.status in ('keep', 'ignore'):
                        markers[start + row.member] = _STATUS.index(row.status)
                    row = next(valid, None)
                if not row:
                    break
    result = bytes(markers)
    if key:
        quality_index.cache_put(key, result)
    return result


def _prepare_upgrade(db, tasks, fields, payload):
    # Do the extra legacy scan before reserving a writer. The write path
    # rechecks the current snapshot, source digest and optimistic revision.
    if not payload['revision'] or not any(finance.AMOUNT.fullmatch(finance.field_key(f)) for f in fields):
        return None
    _, owned = quality_index.read_snapshot(db)
    try:
        if db.scalar(select(Review.revision).where(Review.snapshot == payload['snapshot'])) is not None:
            return None
        index = batch_duplicates.group_index(db, tasks, fields, use_cache=owned)
        scope, revision = _source(db, index)
        if index.snapshot != payload['snapshot'] or revision != payload['revision'] or scope == index.snapshot:
            raise HTTPException(409, _CONFLICT)
        return scope, _project(db, tasks, fields, index, scope, owned)
    finally:
        db.rollback()


def _inherited(index):
    for group in range(index.total):
        start = index.position(group)
        for member in range(index.size(group)):
            marker = index.recovered[start + member]
            if marker:
                yield dict(snapshot=index.snapshot, group_number=group, member=member, status=_STATUS[marker])


def _summary(db, tasks, index):
    markers = index.recovered
    counts = (_counts(db, index.snapshot) if markers is None
              else dict(kept=markers.count(1), ignored=markers.count(2)))
    return dict(files=index.files, skipped=len(tasks)-index.files, total=index.total, rows=index.rows,
                **counts)


def _groups(db, tasks, index, revision, offset, limit):
    stop = min(offset + limit, index.total)
    counts = defaultdict(dict)
    if index.recovered is not None:
        for number in range(offset, stop):
            start = index.position(number)
            marks = index.recovered[start:start + index.size(number)]
            counts[number] = {'keep': marks.count(1), 'ignore': marks.count(2)}
    elif offset < stop:
        query = (select(Decision.group_number, Decision.status, func.count())
                 .where(Decision.snapshot == index.snapshot, Decision.group_number.between(offset, stop-1))
                 .group_by(Decision.group_number, Decision.status))
        for number, status, count in db.execute(query):
            counts[number][status] = count
    groups = []
    for number in range(offset, stop):
        file, row = next(index.members(number, limit=1))
        groups.append(dict(group=number, size=index.size(number), task_id=tasks[file][0], row=row,
                           kept=counts[number].get('keep', 0), ignored=counts[number].get('ignore', 0)))
    return dict(snapshot=index.snapshot, revision=revision, offset=offset, limit=limit, groups=groups,
                **_summary(db, tasks, index))


# Also guard short tokens and path-like labels which are not standard provider key formats.
_PRIVATE = re.compile(
    r'(?i)(?:\b(?:bearer\s+|(?:password|token|secret|key|auth)\s*[:=]\s*)\S+'
    r'|(?:^|[\s"\'(])/(?:[^/\s]+/)+|(?:https?://)[^/\s]+@|__A23_LLM_)'
)


def _safe(value):
    return (not revision_diffs._UNSAFE.search(value) and not _PRIVATE.search(value)
            and revision_diffs._display(value) == value)


def _public_label(name):
    return (0 < len(name) <= _MAX_TEXT and batch_duplicates._key_allowed(name) and _safe(name))


def _visible_values(row, names):
    """Only retain displayable columns from this page. Do not flatten source evidence."""
    cells = {}
    limited = False
    for name, raw in row.items():
        key = result_quality._text(name).lower()
        if not _public_label(name) or not _public_label(key):
            limited = True
            continue
        if key not in names:
            if len(names) == _MAX_COLUMNS:
                limited = True
                continue
            names[key] = name
        value = raw.get('value') if isinstance(raw, dict) else raw
        text = '' if isinstance(value, (dict, list)) else quality_rules._text(value)
        if (key in cells or isinstance(value, (dict, list)) or result_exports.invalid_value(value)
                or not _safe(text) or not _safe(result_quality._text(text))):
            cells[key] = _MASK
            limited = True
        else:
            cells[key] = text[:_MAX_TEXT]
            limited |= len(text) > _MAX_TEXT
    return cells, limited


def _detail(db, tasks, fields, index, revision, group, offset, limit):
    # Keep the first member on every page as a stable comparison baseline.
    coordinates = {0: next(index.members(group, limit=1))}
    coordinates.update(enumerate(index.members(group, offset, limit), offset))
    selected = defaultdict(dict)
    for member, (file, row) in coordinates.items():
        selected[file][row] = member
    names = {key: key for key in fields if _public_label(key)}
    limited = len(names) != len(fields)
    values = {}
    for file, positions in selected.items():
        with closing(result_pages.selected_rows(db, tasks[file][0], positions)) as rows:
            for row, record in rows:
                cells, omitted = _visible_values(record, names)
                values[positions[row]] = cells
                limited |= omitted
    if len(values) != len(coordinates):
        raise HTTPException(409, _CONFLICT)
    if index.recovered is not None:
        states = {i: _STATUS[index.recovered[index.position(group) + i]] for i in coordinates}
    else:
        states = dict(db.execute(select(Decision.member, Decision.status).where(
            Decision.snapshot == index.snapshot, Decision.group_number == group,
            Decision.member.in_(list(coordinates)))).all())

    def member(i):
        file, row = coordinates[i]
        status = states.get(i, 'pending')
        if status not in _STATUS:
            raise HTTPException(409, _CONFLICT)
        return dict(index=i, task_id=tasks[file][0], row=row, status=status,
                    values=[values[i].get(name, '') for name in names])

    size = index.size(group)
    return dict(snapshot=index.snapshot, revision=revision, group=group, total=size, offset=offset, limit=limit,
                columns=list(names.values()), truncated=limited, first=member(0),
                rows=[member(i) for i in range(offset, min(offset + limit, size))])


def _decide(db, index, revision, group, changes, tasks, fields):
    """Compare and advance once per submission. Reset removes only the affected sparse rows."""
    if any(change['index'] >= index.size(group) for change in changes):
        _invalid()
    scope = index.snapshot
    context = duplicate_retention.metadata(tasks, fields)
    copied = 0
    if revision == 0 or index.recovered is not None:
        db.execute(insert(Review).values(snapshot=scope, revision=revision+1, **context))
        if index.recovered is not None:
            inherited = _inherited(index)
            while chunk := list(islice(inherited, 256)):
                db.execute(insert(Decision), chunk)
                copied += len(chunk)
    else:
        claim = db.execute(update(Review).where(Review.snapshot == scope, Review.revision == revision)
                           .values(revision=revision+1, **context))
        if not claim.rowcount:
            raise HTTPException(409, _CONFLICT)
    retired = duplicate_retention.supersede(db, scope, context['selection_hash'])
    removed = db.execute(delete(Decision).where(
        Decision.snapshot == scope, Decision.group_number == group,
        Decision.member.in_([change['index'] for change in changes]))).rowcount
    marked = [dict(snapshot=scope, group_number=group, member=c['index'], status=c['status'])
              for c in changes if c['status'] != 'pending']
    if marked:
        db.execute(insert(Decision), marked)
    result = dict(snapshot=scope, revision=revision+1, group=group, **_counts(db, scope, group))
    writes = 1 + retired + copied + removed + len(marked) if min(retired, removed) >= 0 else 0
    return result, index, writes


def _records(db, index):
    """Merge the ordered sparse decisions with packed coordinates in one pass."""
    if index.recovered is not None:
        for group in range(index.total):
            for member, (file, row) in enumerate(index.members(group)):
                yield dict(group=group+1, task=file+1, row=row+1,
                           status=_STATUS[index.recovered[index.position(group) + member]])
        return
    query = (select(Decision.group_number, Decision.member, Decision.status)
             .where(Decision.snapshot == index.snapshot)
             .order_by(Decision.group_number, Decision.member).execution_options(yield_per=256))
    with db.execute(query) as cursor:
        state = next(cursor, None)
        for group in range(index.total):
            for member, (file, row) in enumerate(index.members(group)):
                status = 'pending'
                if state is not None and (state.group_number, state.member) == (group, member):
                    status = state.status
                    if status not in ('keep', 'ignore'):
                        raise HTTPException(409, _CONFLICT)
                    state = next(cursor, None)
                yield dict(group=group+1, task=file+1, row=row+1, status=status)
        if state is not None:
            raise HTTPException(409, _CONFLICT)


def _export(db, tasks, fields, index, output):
    if index.rows > export_limit():
        raise HTTPException(413, _TOO_LARGE)
    summary = _summary(db, tasks, index)
    summary['pending'] = index.rows - summary['kept'] - summary['ignored']
    summary['fields'] = [name if _public_label(name) else _MASK for name in fields]
    with result_exports.build_report(output, 'Duplicate_Review') as response:
        stream = response.stream
        with closing(_records(db, index)) as records:
            if output == 'csv':
                stream.write('\ufeff')
                writer = csv.DictWriter(stream, fieldnames=['kind', *summary, 'group', 'task', 'row', 'status'],
                                        quoting=csv.QUOTE_ALL)
                writer.writeheader()
                writer.writerow(dict(summary, kind='summary',
                                     fields=result_exports._csv_cell(' | '.join(summary['fields']))))
                for record in records:
                    writer.writerow(dict(record, kind='member'))
            else:
                stream.write('{"summary":' + json.dumps(summary, ensure_ascii=False) + ',"records":[')
                for i, record in enumerate(records):
                    if i:
                        stream.write(',')
                    stream.write(json.dumps(record, separators=(',', ':')))
                stream.write(']}')
        return response


def handle(db, action, payload):
    tasks, fields = _validate(action, payload)
    writing = action == 'decide'
    if writing and db.in_transaction():
        # This HTTP write owns its commit and must never commit a caller's pending mutations.
        raise HTTPException(409, _CONFLICT)

    def run():
        connection, owned = quality_index.read_snapshot(db, writing=writing)
        try:
            index = batch_duplicates.group_index(db, tasks, fields, use_cache=owned)
            scope = index.snapshot
            if action != 'groups' and payload['snapshot'] != scope:
                raise HTTPException(409, _CONFLICT)
            source, revision = _source(db, index)
            if action in ('export', 'decide') and revision != payload['revision']:
                raise HTTPException(409, _CONFLICT)
            if source != scope:
                if writing:
                    if not prepared or prepared[0] != source:
                        raise HTTPException(409, _CONFLICT)
                    index.recovered = prepared[1]
                else:
                    index.recovered = _project(db, tasks, fields, index, source, owned)
            group = payload.get('group')
            if group is not None and group >= index.total:
                _invalid()
            offset, limit = payload.get('offset', 0), payload.get('limit', 10)
            if action == 'groups':
                return _groups(db, tasks, index, revision, offset, limit)
            if action == 'detail':
                return _detail(db, tasks, fields, index, revision, group, offset, limit)
            if writing:
                return _decide(db, index, revision, group, payload['changes'], tasks, fields)
            return _export(db, tasks, fields, index, payload['format'])
        finally:
            if owned and not writing:
                db.rollback()

    try:
        if not writing:
            return run()
        prepared = _prepare_upgrade(db, tasks, fields, payload)
        result, index, writes = write_with_retry(db, run)
        index.reuse_after_decision(writes)
        return result
    except HTTPException:
        if writing:
            db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, _CONFLICT) from None
    except (SQLAlchemyError, OSError, ValueError, RecursionError, ArithmeticError) as exc:
        if writing:
            db.rollback()
        raise HTTPException(503, _FAILED) from exc
