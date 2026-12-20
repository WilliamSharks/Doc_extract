"""Read-only, three-way comparison for the existing optimistic revision writer."""
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from backend import result_revisions as revisions, revision_history, revision_windows as windows
from backend.llm_gateway import redact_model_text

_LAYOUT = "The result layout changed. Keep the local draft and check the latest result before merging."
_FAILED = "Could not compare pending revisions. Try again later."


def _scalar(row, name):
    value = (row or {}).get(name)
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, (dict, list)):
        raise HTTPException(409, _LAYOUT)
    return value


def _same(a, b):
    return type(a) is type(b) and a == b


def _states(review, relevant):
    return {i: state for state in ("confirmed", "pending") for i in review[state]
            if relevant is None or i in relevant}


def _project(db, item):
    """Load the full width of touched rows so confirmations see remote changes in any column."""
    head = windows.candidate(db, item)
    if not head or item['version'] > (head.version or 0):
        raise windows.Unsupported
    key, version = item['task_id'], head.version or 0
    positions = {c['row'] for c in item.get('changes', [])}
    for indices in item.get('review_delta', {}).values():
        if not isinstance(indices, list) or len(indices) > 128 or any(type(i) is not int for i in indices):
            raise windows.Unsupported
        positions.update(indices)
    # A full review reset may also clear rows omitted from both lists.
    if version != item['version'] and ('confirmed' in item or 'pending' in item):
        raise windows.Unsupported
    current = windows.project(db, key, positions)
    remote = revision_history._review(current, revisions._metadata(head.metadata_json))
    if version == item['version']:
        return version, current, remote, None, None
    if item['version']:
        base, initial = windows.historical_rows(db, key, item['version'], positions)
    else:
        base = windows.project(db, key, positions, original=True)
        initial = revisions._metadata(None)
    if 'review_delta' not in item and item.get('rules_key', '') != initial['rules_key']:
        raise windows.Unsupported
    return version, current, remote, base, initial


def _snapshots(db, item):
    try:
        return _project(db, item)
    except windows.Unsupported:
        pass
    key = item['task_id']
    version, current, remote = revision_history.read_snapshot(db, key)
    if version == item['version']:
        return version, current, remote, None, None
    _, base, initial = revision_history.read_snapshot(db, key, item['version'])
    return version, current, remote, base, initial


def _one(db, item):
    key = item["task_id"]
    version, current, remote, base, initial = _snapshots(db, item)
    if version == item["version"]:
        # Validate unchanged members of a multi-file save as strictly as the writer.
        revisions._change(current, item, remote)
        return dict(**item, conflicts=[], skipped_reviews=0)

    before, names, fields = revisions._layout(base)
    after, new_names, new_fields = revisions._layout(current)
    if names != new_names or (before is None) != (after is None) or len(before or ()) != len(after or ()):
        raise HTTPException(409, _LAYOUT)
    count = len(names) if before is None else len(before)
    rules, confirmed, pending, explicit = revisions._review(item, initial, count)
    relevant = None
    if 'review_delta' in item:
        # Indices outside an incremental review cannot produce a new decision.
        relevant = {i for indices in item['review_delta'].values() for i in indices}
    original_state, latest_state = _states(initial, relevant), _states(remote, relevant)
    local_state = _states(dict(confirmed=confirmed, pending=pending), relevant)

    def values(index, field):
        if before is None:
            return _scalar(fields, field), _scalar(new_fields, field)
        return _scalar(before[index], field), _scalar(after[index], field)

    def row_changed(index):
        # Confirmation must never extend to unseen changes in another column.
        columns = [names[index]] if before is None else (before[index] or {}).keys() | (after[index] or {}).keys()
        return any(not _same(*values(index, name)) for name in columns)

    changes, conflicts = [], []
    for change in item.get("changes", []):
        row, name, local = change["row"], change["field"], change["value"]
        if row >= count or (names[row] != name if before is None else name not in names):
            raise HTTPException(400, revisions._COORDINATE)
        old, latest = values(row, name)
        if _same(local, old) or _same(latest, local):
            continue
        if _same(old, latest):
            changes.append(change)
        else:
            # Compare the raw versions first. Only the public conflict label
            # needs the same configuration masking as the result endpoint.
            server = redact_model_text(latest, {}) if isinstance(latest, str) else latest
            conflicts.append(dict(row=row, field=name, local=local, server=server))

    delta = dict(confirmed=[], pending=[], cleared=[])
    skipped = 0
    # The writer normally reopens edited rows. Carry an explicit re-confirmation
    # across edits to other rows, even if the base was already confirmed.
    reconfirmed = {c["row"] for c in changes} & explicit & confirmed
    for index in sorted(original_state.keys() | local_state.keys()):
        prior = original_state.get(index, "cleared")
        local = local_state.get(index, "cleared")
        latest = latest_state.get(index, "cleared")
        if index not in reconfirmed and (prior == local or latest == local):
            continue
        if rules != remote["rules_key"] or prior != latest or row_changed(index):
            skipped += 1
        else:
            delta[local].append(index)
    # Any cell that ends up being written defaults to pending in _change,
    # including conflicts the user later resolves in favor of the local edit.
    return dict(task_id=key, version=version, rules_key=remote["rules_key"], changes=changes,
                conflicts=conflicts, review_delta=delta, skipped_reviews=skipped)


def plan(db, payload):
    items = revisions._validate(payload, False)
    try:
        connection = db.connection()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
        return {"items": [_one(db, item) for item in items]}
    except (SQLAlchemyError, ValueError, RecursionError):
        raise HTTPException(503, _FAILED) from None
