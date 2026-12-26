"""Versioned result edits. Never use a client-provided copy as the original extraction."""
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
import re

from fastapi import HTTPException
from sqlalchemy import func, insert, literal, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from backend import finance, quality_rules
from backend.database import ParseTask, ResultRevision, write_with_retry


_INVALID = 'Invalid result revision request.'
_COORDINATE = 'Select existing result cells or rows.'
_VALUE = 'Use plain cell values of at most 32,767 characters.'
_LARGE = 'Too many result changes. Save a smaller selection.'
_CONFLICT = 'This result has changed. Reload it before saving.'
_INCOMPLETE = 'Only complete extraction results can be revised.'
_MISSING = 'No original result is available to restore.'
_FAILED = 'Could not save result changes. Try again later.'
_RULES = 'The review rules have changed. Save the full review state.'
_REFUND = 'Refund exceeds the available payment balance. Reallocate the refund before saving.'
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


def _validate(payload, restore, rollback=False, *, snapshots=None):
    if not isinstance(payload, dict) or set(payload) != {'items'}:
        raise HTTPException(400, _INVALID)
    items = payload['items']
    if not isinstance(items, list) or not items:
        raise HTTPException(400, _INVALID)
    if len(items) > 100:
        raise HTTPException(413, _LARGE)
    keys = {'task_id', 'version'}
    if rollback:
        keys.add('target_version')
    allowed = keys if restore or rollback else keys | {
        'changes', 'confirmed', 'pending', 'rules_key', 'review_delta', 'finance_rules', 'finance_review_date'}
    today = None
    known, total, limit = set(), 0, max_changes()
    for item in items:
        if not isinstance(item, dict) or not keys <= item.keys() <= allowed:
            raise HTTPException(400, _INVALID)
        task_id, version = item['task_id'], item['version']
        if (not isinstance(task_id, str) or not _ID.fullmatch(task_id) or task_id in known
                or type(version) is not int or not 0 <= version < 2**63 - 1):
            raise HTTPException(400, _INVALID)
        known.add(task_id)
        if rollback:
            target = item['target_version']
            if type(target) is not int or not 0 <= target < version:
                raise HTTPException(400, _INVALID)
            continue
        if restore:
            continue
        if 'finance_rules' in item or 'finance_review_date' in item:
            today = today or quality_rules.date.today().isoformat()
            frozen = quality_rules.freeze_finance(item.get('finance_rules'), item.get('finance_review_date', today))
            if snapshots is not None:
                snapshots[task_id] = frozen
        rules_key = item.get('rules_key', '')
        if not isinstance(rules_key, str) or (rules_key and not _ID.fullmatch(rules_key)):
            raise HTTPException(400, _INVALID)
        changes = item.get('changes', [])
        if 'review_delta' in item:
            delta = item['review_delta']
            if (not isinstance(delta, dict) or not delta.keys() <= {'confirmed', 'pending', 'cleared'}
                    or 'confirmed' in item or 'pending' in item):
                raise HTTPException(400, _INVALID)
        if not isinstance(changes, list) or not (changes or item.get('review_delta') or 'confirmed' in item or 'pending' in item):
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
            or any(type(i) is not int or not 0 <= i < count for i in values)):
        raise HTTPException(400, _COORDINATE)
    indices = set(values)
    if len(indices) != len(values):
        raise HTTPException(400, _COORDINATE)
    return indices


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
        if not isinstance(rows, list):
            from backend.revision_windows import Rows
            if isinstance(rows, Rows):
                return rows, rows.names, None
            raise HTTPException(409, _INCOMPLETE)
        columns = data.get('columns') or data.get('template_headers') or []
        if (not rows or not isinstance(columns, list)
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


def _review(item, state, count):
    delta = item.get('review_delta')
    rules_key = item.get('rules_key', state['rules_key'] if delta is not None else '')
    reset = rules_key != state.get('rules_key', '')
    if delta is not None and reset and (state['rules_key'] or state['confirmed'] or state['pending']):
        raise HTTPException(409, _RULES)
    confirmed = _indices(item.get('confirmed', [] if reset else state.get('confirmed', [])), count)
    pending = _indices(item.get('pending', [] if reset else state.get('pending', [])), count)
    if delta is not None:
        approve, reopen, clear = (_indices(delta.get(key, []), count) for key in ('confirmed', 'pending', 'cleared'))
        if approve & reopen or approve & clear or reopen & clear:
            raise HTTPException(400, _COORDINATE)
        confirmed.difference_update(reopen, clear)
        pending.difference_update(approve, clear)
        confirmed.update(approve)
        pending.update(reopen)
        return rules_key, confirmed, pending, approve | clear
    if 'confirmed' in item and 'pending' in item and confirmed & pending:
        raise HTTPException(400, _COORDINATE)
    if 'confirmed' in item:
        pending -= confirmed
    if 'pending' in item:
        confirmed -= pending
    return rules_key, confirmed, pending, confirmed.copy() if 'confirmed' in item else set()


def _applied_finance(db, item, state, snapshot):
    # A paged client can keep the same applied rules without resending them.
    # Carry those bindings through a review-only save too. An unbound legacy
    # edit or a new rule key cannot imply a binding.
    key = item.get('rules_key', state['rules_key'] if 'review_delta' in item else '')
    if not snapshot and item['version'] and key and key == state['rules_key']:
        from backend import revision_history
        prior = revision_history.finance_snapshot(db, item['task_id'], item['version'])
        if prior and any('refund_ref' in rule for rule in prior['rules']):
            return dict(prior, engine_version=finance.ENGINE_VERSION)
    return snapshot


def _check_refunds(db, item, snapshot, rows, names, changed):
    """Reconcile related cells under the same writer lock as the version check."""
    from backend import result_pages

    if not snapshot:
        return
    columns = {name for _, name in changed}
    bindings = []
    for rule in snapshot['rules']:
        if 'refund_ref' not in rule:
            continue
        fields = finance.schedule_fields(rule, names)
        if fields and columns & {rule['contract'], rule['column'], rule['payment'], *fields.values(),
                                 *finance.currency_columns(names)}:
            bindings.append(rule)
    if not bindings:
        return

    touched = {index for index, _ in changed}

    def records(original):
        if not original and isinstance(rows, list):
            for row in rows:
                yield row or {}
            return
        # A SQLite window contains only the changed rows. Stream the other
        # payments and refunds without loading source documents or evidence.
        with closing(result_pages.iter_rows(db, item['task_id'], raw=True)) as stream:
            for index, prior in enumerate(stream):
                yield rows[index] if not original and index in touched else prior

    def issues(original):
        review = quality_rules.replay_finance(dict(rules=bindings))
        with closing(records(original)) as source:
            review.prepare_installments(source, names)
        reasons = finance.REASONS['installments']
        return {key: reasons[code] for key, code in review._installment_issues.items()
                if reasons[code] in ('refund_excess', 'refund_total', 'refund_scope')}

    # A different ledger may already contain a finding. Compare against the
    # locked head only if necessary. Zeroing a receipt can also strand an
    # unchanged reference, which the ledger reports as an unavailable ID.
    prior = None
    for (row, index), reason in issues(False).items():
        rule = bindings[index]
        reference = rule['refund_ref']
        if reason == 'refund_scope' and not item['version'] and columns == {reference}:
            # At first review an unresolved standalone legacy ID can still
            # be flagged for manual review. Never extend this to a split or
            # a rebased edit whose receipt could have disappeared.
            value = changed.get((row, reference))
            if isinstance(value, str) and len(finance.reference_parts(value)) == 1 and (
                    finance.reference_assignment(value)[1] is None):
                continue
        if any((row, rule[k]) in changed for k in ('refund_ref', 'payment', 'refund') if k in rule):
            raise HTTPException(422, _REFUND)
        if prior is None:
            prior = issues(True)
        if prior.get((row, index)) != reason:
            raise HTTPException(422, _REFUND)


def _change(data, item, state, *, db=None, snapshot=None):
    rows, names, fields = _layout(data)
    count = len(rows) if rows is not None else len(names)
    rules_key, confirmed, pending, explicit = _review(item, state, count)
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
        if index not in explicit:
            confirmed.discard(index)
            pending.add(index)

    if changed and rows is not None and db is not None:
        _check_refunds(db, item, snapshot, rows, names, changed)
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


def _load(db, task_id):
    task = db.execute(select(ParseTask.status, ParseTask.result_json).where(
        ParseTask.task_id == task_id).with_for_update()).first()
    if not task:
        raise HTTPException(404, 'Task not found.')
    stmt = select(ResultRevision.version, ResultRevision.metadata_json, ResultRevision.legacy_only,
                  ResultRevision.original_json)
    revision = db.execute(stmt.where(ResultRevision.task_id == task_id)).first()
    return task, revision


def _store(db, task_id, task, revision, state, *, changed=0, samples=(), restore=False, legacy=False, target=None,
           projected=None, finance_rules=None):
    from backend import revision_history
    action = 'rollback' if target is not None else 'restore' if restore else 'save'
    entry = dict(at=datetime.now(timezone.utc).isoformat(), action=action,
                 changed=changed, confirmed=len(state['confirmed']), samples=list(samples))
    if target is not None:
        entry['target_version'] = target
    state['history'] = [entry, *state['history'][:_HISTORY - 1]]
    version = revision.version + 1 if revision else 1
    values = dict(version=version, metadata_json=json.dumps(state, ensure_ascii=False), legacy_only=int(legacy))
    if projected is not None:
        from backend.revision_windows import reserve_metadata
        values['metadata_json'] = reserve_metadata(values['metadata_json'], version)
    if revision:
        revision_history.archive(db, task_id, None if projected else task.result_json, revision, projected=projected)
        stmt = update(ResultRevision).where(ResultRevision.task_id == task_id,
                                            ResultRevision.version == revision.version).values(**values)
        if db.execute(stmt).rowcount != 1:
            raise HTTPException(409, _CONFLICT)
    elif projected is not None:
        # Copy v0 inside SQLite before updating the live task. No source HTML
        # or complete result document travels through a Python bind parameter.
        source = select(ParseTask.task_id, ParseTask.result_json, *(literal(v) for v in values.values()))
        db.execute(insert(ResultRevision).from_select(
            ['task_id', 'original_json', *values], source.where(ParseTask.task_id == task_id)))
    else:
        db.execute(insert(ResultRevision).values(task_id=task_id, original_json=task.result_json, **values))
    revision_history.save_finance_snapshot(db, task_id, version, finance_rules)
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


def _save_window(db, item, finance_rules):
    from backend import revision_history, revision_windows as windows

    head = windows.candidate(db, item)
    if head is None:
        return None
    if item['version'] != (head.version or 0):
        raise HTTPException(409, _CONFLICT)
    key = item['task_id']
    changes = item.get('changes', [])
    try:
        data = windows.project(db, key, {c['row'] for c in changes}, changes=changes)
        state = _metadata(head.metadata_json)
        finance_rules = _applied_finance(db, item, state, finance_rules)
        changed, samples = _change(data, item, state, db=db, snapshot=finance_rules)
        delta = revision_history.window_delta(db, key) if head.version else ()
    except windows.Unsupported:
        # No mutation has taken place, including when a legacy snapshot needs
        # the complete dictionary comparison to preserve schema changes.
        return None
    saved = _store(db, key, head, head if head.version else None, state, changed=changed, samples=samples,
                   projected=(data, *delta), finance_rules=finance_rules)
    if changed:
        windows.update_rows(db, key, data, changes)
    elif head.status != 'completed':
        db.execute(update(ParseTask).where(ParseTask.task_id == key).values(status='completed'))
    return saved


def apply(db, payload, *, restore=False, rollback=False):
    from backend import revision_history
    snapshots = {}
    items = _validate(payload, restore, rollback, snapshots=snapshots)

    def write():
        _begin(db)
        saved = {}
        # Lock in a deterministic order. Keep only one full result in memory
        # at a time. A later conflict rolls back the entire selection.
        for item in sorted(items, key=lambda entry: entry['task_id']):
            key = item['task_id']
            finance_rules = snapshots.get(key)
            if not restore and not rollback:
                result = _save_window(db, item, finance_rules)
                if result is not None:
                    saved[key] = result
                    continue
            task, revision = _load(db, key)
            if task.status not in ('parsed', 'completed'):
                raise HTTPException(409, _INCOMPLETE)
            if item['version'] != (revision.version if revision else 0):
                raise HTTPException(409, _CONFLICT)
            state = _metadata(revision.metadata_json if revision else None)
            target = item.get('target_version')
            if rollback and target != 0:
                data, review = revision_history.archived(db, key, target, revision.original_json)
                # Read before archiving the current head can evict the rollback target.
                finance_rules = revision_history.finance_snapshot(db, key, target)
                raw = json.dumps(data, ensure_ascii=False, allow_nan=False)
                del data
                state.update(review)
                changed, samples = 0, []
            elif restore or rollback:
                if not revision:
                    raise HTTPException(409, _MISSING)
                raw = revision.original_json
                _layout(_decode(raw))
                state.update(confirmed=[], pending=[], rules_key='')
                changed, samples = 0, []
            else:
                data = _decode(task.result_json)
                finance_rules = _applied_finance(db, item, state, finance_rules)
                changed, samples = _change(data, item, state, db=db, snapshot=finance_rules)
                raw = json.dumps(data, ensure_ascii=False, allow_nan=False) if changed else task.result_json
                del data
            saved[key] = _store(db, key, task, revision, state, changed=changed, samples=samples, restore=restore,
                                target=target, finance_rules=finance_rules)
            if restore or rollback or changed:
                db.execute(update(ParseTask).where(ParseTask.task_id == key).values(status='completed', result_json=raw))
            elif task.status != 'completed':
                # Confirming rows alone must not rewrite a large result document.
                db.execute(update(ParseTask).where(ParseTask.task_id == key).values(status='completed'))
            del task, revision, raw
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
