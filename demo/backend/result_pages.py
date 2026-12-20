"""Read-only windows onto the original or current extraction, independent of export."""
import json
import os
import re
import sqlite3

from fastapi import HTTPException
from sqlalchemy import bindparam, select, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from backend import batch_history, result_revisions, storage_cleanup
from backend.database import ParseTask, ResultRevision
from backend.file_storage import safe_filename
from backend.llm_gateway import public_task_result, redact_model_text, task_status_response


_STALE = 'This result has changed. Reload it before requesting another page.'
_INCOMPLETE = 'A complete extraction result is required to load this page.'
_UNAVAILABLE = 'Could not load the result page. Try again later.'
_LARGE_BYTES = 1024 * 1024


def page_size():
    raw = os.getenv('A23_RESULT_PAGE_SIZE', '')
    if re.fullmatch(r'[1-9][0-9]{1,2}', raw) and 10 <= int(raw) <= 200:
        return int(raw)
    return 100


# The SQLite driver only returns the selected metadata and cell values to Python.
# Do not select either JSON document from this CTE into the request session.
_DOC = """
    WITH doc AS (
        SELECT CASE WHEN :original THEN coalesce(r.original_json, t.result_json)
                    ELSE t.result_json END AS payload
        FROM parse_tasks t LEFT JOIN result_revisions r ON r.task_id=t.task_id
        WHERE t.task_id=:task_id
    )
"""
_SHAPE = _DOC + """
    SELECT length(CAST(payload AS BLOB)) AS bytes,
           json_extract(payload, '$.mode') AS mode,
           json_type(payload, '$.source_document.segmented')='true' AS segmented,
           json_type(payload, '$.rows') AS rows_kind,
           json_type(payload, '$.fields') AS fields_kind,
           json_array_length(payload, '$.rows') AS row_count,
           json_array_length(payload, '$.preview_rows') AS previews,
           CASE WHEN json_type(payload, '$.columns')='array'
                THEN json_extract(payload, '$.columns') END AS columns_json,
           CASE WHEN json_type(payload, '$.template_headers')='array'
                THEN json_extract(payload, '$.template_headers') END AS template_json,
           CASE WHEN json_type(payload, '$.reading_notices')='array'
                THEN json_extract(payload, '$.reading_notices') END AS notices_json
    FROM doc
"""
_ROWS = _DOC + """
    SELECT e.type, e.value FROM doc CROSS JOIN json_each(payload, '$.rows') e
"""
# json_each traverses arrays and object members in document order. Include keys
# found outside the requested window so that sparse tables keep stable columns.
_KEYS = _DOC + """
    SELECT DISTINCT e.type, cell.key
    FROM doc CROSS JOIN json_each(payload, '$.rows') e
    LEFT JOIN json_each(CASE WHEN e.type='object' THEN e.value ELSE '{}' END) cell
"""
# Read the original numeric token when SQLite would otherwise coerce a long
# integer into a double. The -> operator also keeps wrapped values as JSON.
_FIELDS = _DOC + """
    SELECT e.key, e.type, CASE
        WHEN e.type='object' THEN e.value -> '$.value'
        WHEN typeof(e.value)='real' THEN payload -> e.fullkey
        WHEN e.type IN ('true','false','null') THEN e.type
        ELSE json_quote(e.value) END
    FROM doc CROSS JOIN json_each(payload, '$.fields') e
    LIMIT :limit OFFSET :offset
"""
_REVIEW = """
    SELECT json_extract(metadata_json, '$.rules_key') AS rules_key,
           json_extract(metadata_json, '$.history') AS history,
           (SELECT json_group_array(value) FROM json_each(metadata_json, '$.confirmed')
            WHERE type='integer' AND value>=:offset AND value<:stop) AS confirmed,
           (SELECT json_group_array(value) FROM json_each(metadata_json, '$.pending')
            WHERE type='integer' AND value>=:offset AND value<:stop) AS pending
    FROM result_revisions WHERE task_id=:task_id
"""


def _loads(raw):
    return json.loads(public_task_result(raw))


def _cell(value):
    # Wrapped fields can contain verbatim quotes and provenance. Only return
    # their editable value, retaining the distinction between null, 0 and false.
    return {'value': value.get('value')} if isinstance(value, dict) else value


def _row(item):
    if item is None:
        return {}
    if not isinstance(item, dict):
        raise HTTPException(409, _INCOMPLETE)
    return {key: _cell(value) for key, value in item.items()}


def _sqlite_rows(db, params, *, raw=False):
    sql = _ROWS + (' LIMIT :limit OFFSET :offset' if 'limit' in params else '')
    with db.execute(text(sql), params) as cursor:
        for kind, value in cursor:
            if kind not in ('object', 'null'):
                raise HTTPException(409, _INCOMPLETE)
            yield _row(json.loads(value or '{}') if raw else _loads(value))


def _without_json1(error):
    message = str(error.orig).lower()
    return 'no such function: json_' in message or 'no such table: json_each' in message


def _legacy(db, task_id, original, *, raw=False):
    """Compatibility path for a non-SQLite database or an old build without JSON1."""
    record = result_revisions.load_result(db, task_id, original=original)
    if not record:
        raise HTTPException(404, 'Task not found.')
    data = json.loads(record.result_json) if raw else _loads(record.result_json)
    if not isinstance(data, dict):
        raise HTTPException(409, _INCOMPLETE)
    return data, record


def iter_rows(db, task_id, original=False, *, offset=0, limit=None, raw=False):
    """Stream rows within the caller's read transaction, e.g. to compare two versions."""
    if db.get_bind().dialect.name == 'sqlite':
        try:
            params = dict(task_id=task_id, original=original)
            if offset or limit is not None:
                params.update(offset=offset, limit=-1 if limit is None else limit)
            yield from _sqlite_rows(db, params, raw=raw)
            return
        except OperationalError as error:
            if not _without_json1(error):
                raise
    data, _ = _legacy(db, task_id, original, raw=raw)
    for row in (data.get('rows') or [])[offset:None if limit is None else offset + limit]:
        yield _row(row)


def selected_rows(db, task_id, positions):
    """Project only the requested group members, including sparse, nonadjacent rows."""
    if not positions:
        return
    if db.get_bind().dialect.name == 'sqlite':
        # Cover the whole page for this file with one cursor. Never pass cell
        # keys or a JSON path supplied by the browser into the SQL expression.
        sql = _DOC + """
            SELECT e.key, e.type, e.value FROM doc CROSS JOIN json_each(payload, '$.rows') e
            WHERE e.key IN :positions
        """
        statement = text(sql).bindparams(bindparam('positions', expanding=True))
        try:
            with db.execute(statement, dict(task_id=task_id, original=False, positions=list(positions))) as cursor:
                for pos, kind, value in cursor:
                    if kind != 'object':
                        raise HTTPException(409, _INCOMPLETE)
                    yield pos, _row(_loads(value))
            return
        except OperationalError as exc:
            if not _without_json1(exc):
                raise
    data, _ = _legacy(db, task_id, False)
    rows = data.get('rows')
    if not isinstance(rows, list):
        raise HTTPException(409, _INCOMPLETE)
    for pos in positions:
        if pos >= len(rows):
            raise HTTPException(409, _INCOMPLETE)
        yield pos, _row(rows[pos])


def _field_values(db, params, raw):
    decode = json.loads if raw else _loads
    for key, shape, token in db.execute(text(_FIELDS), params):
        value = decode(token or 'null')
        yield key if raw else redact_model_text(key, {}), {'value': value} if shape == 'object' else value


def _row_result(names, declared_count, rows, total):
    result = dict(mode='rows', columns=list(names), rows=rows, row_count=total)
    # Export honors declared columns. Additional sparse keys are visible in the
    # preview, but must not silently expand the list of exported fields.
    if 0 < declared_count < len(names):
        result['declared_column_count'] = declared_count
    return result


def _sqlite_window(db, params, automatic, raw):
    info = db.execute(text(_SHAPE), params).one()
    def projected(result, total):
        if info.segmented and not raw:
            result['source_segmented'] = True
        if info.notices_json and not raw:
            result['reading_notices'] = _loads(info.notices_json)
        return result, total

    mode = info.mode or ('fields' if info.fields_kind == 'object' else 'rows')
    if mode == 'fields' and info.fields_kind == 'object':
        total = db.scalar(text(_DOC + "SELECT count(*) FROM doc, json_each(payload, '$.fields')"), params)
        if automatic and total <= 300 and info.bytes <= _LARGE_BYTES:
            return None
        fields = dict(_field_values(db, params, raw))
        return projected(dict(mode=mode, fields=fields, columns=list(fields)), total)
    if mode != 'rows' or info.rows_kind != 'array' or (not info.row_count and info.previews):
        raise HTTPException(409, _INCOMPLETE)
    decode = json.loads if raw else _loads
    columns = decode(info.columns_json or '[]') or decode(info.template_json or '[]')
    names = dict.fromkeys(key for key in columns if isinstance(key, str))
    declared_count = len(names)
    for kind, name in db.execute(text(_KEYS), params):
        if kind not in ('object', 'null'):
            raise HTTPException(409, _INCOMPLETE)
        if name is not None:
            names[name if raw else redact_model_text(name, {})] = None
    total = info.row_count
    if automatic and total <= 300 and total * len(names) <= 6000 and info.bytes <= _LARGE_BYTES:
        return None
    rows = list(_sqlite_rows(db, params, raw=raw))
    return projected(_row_result(names, declared_count, rows, total), total)


def _legacy_window(data, record, params, automatic):
    rows, fields = data.get('rows'), data.get('fields')
    mode = data.get('mode') or ('fields' if isinstance(fields, dict) else 'rows')
    start = params['offset']
    stop = start + params['limit']
    if mode == 'fields' and isinstance(fields, dict):
        names = list(fields)[start:stop]
        result = dict(mode=mode, fields={key: _cell(fields[key]) for key in names}, columns=names)
        total, width = len(fields), 1
    elif mode == 'rows' and isinstance(rows, list) and (rows or not data.get('preview_rows')):
        columns = data.get('columns') or data.get('template_headers') or []
        names = dict.fromkeys(key for key in columns if isinstance(key, str))
        declared_count = len(names)
        for row in rows:
            if row is not None and not isinstance(row, dict):
                raise HTTPException(409, _INCOMPLETE)
            names.update(dict.fromkeys(row or {}))
        total, width = len(rows), len(names)
        result = _row_result(names, declared_count, [_row(row) for row in rows[start:stop]], total)
    else:
        raise HTTPException(409, _INCOMPLETE)
    if automatic and total <= 300 and total * width <= 6000 and len(record.result_json.encode()) <= _LARGE_BYTES:
        return None
    return result, total


def _review(db, params, legacy):
    if legacy is not None:
        state = _loads(legacy.metadata_json)
        for name in ('confirmed', 'pending'):
            state[name] = [i for i in state.get(name, []) if params['offset'] <= i < params['stop']]
        return state
    state = db.execute(text(_REVIEW), params).one()
    return dict(rules_key=state.rules_key or '', history=_loads(state.history or '[]'),
                confirmed=_loads(state.confirmed), pending=_loads(state.pending))


def read_page(db, task_id, *, offset=0, limit=100, version=None, original=False, automatic=False, raw=False):
    """Read within the caller's snapshot. Only an internal diff may request unredacted values."""
    head = db.execute(select(ParseTask.status, ParseTask.file_name, ResultRevision.version)
                      .outerjoin(ResultRevision, ResultRevision.task_id == ParseTask.task_id)
                      .where(ParseTask.task_id == task_id)).first()
    if not head:
        raise HTTPException(404, 'Task not found.')
    current = head.version or 0
    if version is not None and version != current:
        raise HTTPException(409, _STALE)
    if head.status not in ('parsed', 'completed'):
        if automatic:
            # Finish this poll on the same snapshot. A second read after
            # worker completion could bypass paging and send the entire file.
            if head.status in ('queued', 'uploaded', 'processing'):
                return task_status_response(head.status, None)
            return None
        raise HTTPException(409, _INCOMPLETE)
    params = dict(task_id=task_id, original=original, offset=offset, limit=limit)
    legacy = None
    use_sqlite = db.get_bind().dialect.name == 'sqlite' and sqlite3.sqlite_version_info >= (3, 38)
    try:
        if use_sqlite:
            try:
                page = _sqlite_window(db, params, automatic, raw)
            except OperationalError as error:
                if not _without_json1(error):
                    raise
                use_sqlite = False
        if not use_sqlite:
            data, legacy = _legacy(db, task_id, original, raw=raw)
            page = _legacy_window(data, legacy, params, automatic)
            if page is not None and not raw and data.get('reading_notices'):
                page[0]['reading_notices'] = data['reading_notices']
            source = data.get('source_document')
            if page is not None and not raw and isinstance(source, dict) and source.get('segmented') is True:
                page[0]['source_segmented'] = True
        if page is None:
            return None
        result, total = page
        if current:
            params['stop'] = min(offset + limit, total)
            result['revision'] = dict(version=current, has_original=True, **_review(db, params, legacy))
    except HTTPException as error:
        if automatic and error.detail == _INCOMPLETE:
            return None
        raise
    except (ValueError, TypeError, RecursionError, OperationalError) as error:
        if isinstance(error, OperationalError) and 'malformed json' not in str(error.orig).lower():
            raise
        if automatic:
            return None
        raise HTTPException(409, _INCOMPLETE) from None
    try:
        result['source_file'] = safe_filename(head.file_name)
    except HTTPException:
        result['source_file'] = 'Document'
    result['status'] = head.status
    result['result_page'] = dict(offset=offset, limit=limit, total=total, version=current)
    return result


def response_page(db, task_id, *, offset=0, limit=None, version=None, original=False, automatic=False):
    """Pin version, metadata and rows to one snapshot even in sqlite3 legacy transaction mode."""
    begin = False
    try:
        connection = db.connection()
        begin = connection.dialect.name == 'sqlite' and not connection.connection.driver_connection.in_transaction
        if begin:
            connection.exec_driver_sql('BEGIN')
        result = read_page(db, task_id, offset=offset, limit=limit or page_size(), version=version,
                           original=original, automatic=automatic)
        if result is None:
            return None
        batch_history.add_task_observations(db, task_id, result)
        if 'result_page' not in result:
            return result
        if automatic:
            path = db.scalar(select(ParseTask.file_path).where(ParseTask.task_id == task_id))
    except SQLAlchemyError:
        raise HTTPException(503, _UNAVAILABLE) from None
    finally:
        if begin:
            db.rollback()
    if automatic and not result.get('source_segmented'):
        storage_cleanup.release_source(task_id, path)
    return result


def source_selection(db, task_id):
    """Read only the immutable extraction's worksheet selection, never a client path."""
    head = db.execute(select(ParseTask.file_path, ParseTask.file_name, ParseTask.status)
                      .where(ParseTask.task_id == task_id)).first()
    if not head:
        raise HTTPException(404, 'Task not found.')
    if head.status not in ('parsed', 'completed'):
        raise HTTPException(409, _INCOMPLETE)
    params = dict(task_id=task_id, original=True)
    selection = None
    if db.get_bind().dialect.name == 'sqlite' and sqlite3.sqlite_version_info >= (3, 38):
        try:
            selection = db.execute(text(_DOC + """
                SELECT json_type(payload, '$.source_document.segmented')='true',
                       json_extract(payload, '$.source_document.source_sheet_name')
                FROM doc
            """), params).one()
        except OperationalError as error:
            if 'malformed json' in str(error.orig).lower():
                raise HTTPException(409, _INCOMPLETE) from None
            if not _without_json1(error):
                raise
    if selection is None:
        try:
            data, _ = _legacy(db, task_id, True, raw=True)
        except (ValueError, TypeError, RecursionError):
            raise HTTPException(409, _INCOMPLETE) from None
        source = data.get('source_document')
        source = source if isinstance(source, dict) else {}
        selection = source.get('segmented') is True, source.get('source_sheet_name')
    segmented, sheet = selection
    if (not segmented or not isinstance(head.file_name, str) or not head.file_name.lower().endswith('.xlsx')
            or (sheet is not None and not isinstance(sheet, str))):
        raise HTTPException(400, 'Invalid worksheet or source preview range.')
    return head.file_path, safe_filename(head.file_name), sheet or ''
