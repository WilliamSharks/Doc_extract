"""Bounded projections for small edits to large SQLite row results.

All queries run on the caller's existing snapshot. Fall back before writing if
the document needs the generic full-schema writer or the driver lacks JSON1.
"""
import json
import sqlite3
import zlib

from fastapi import HTTPException
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError

from backend import result_pages
from backend.database import ParseTask


_MIN_BYTES = 256 * 1024
_MAX_ROWS = 128
_MAX_WRITES = 48  # json_set has a 127-argument limit in older SQLite builds.


class Unsupported(Exception):
    """The normal result reader must handle this document."""


def candidate(db, item):
    if (db.get_bind().dialect.name != 'sqlite' or sqlite3.sqlite_version_info < (3, 38)
            or len(item.get('changes', ())) > _MAX_WRITES):
        return None
    try:
        head = db.execute(text("""
            SELECT t.status, length(CAST(t.result_json AS BLOB)) AS bytes,
                   r.version, r.metadata_json, r.legacy_only
            FROM parse_tasks t LEFT JOIN result_revisions r ON r.task_id=t.task_id
            WHERE t.task_id=:task_id
        """), dict(task_id=item['task_id'])).first()
        if (not head or (head.bytes or 0) < _MIN_BYTES or head.status not in ('parsed', 'completed')
                or head.legacy_only or not hasattr(db.connection().connection.driver_connection, 'blobopen')):
            return None
        probe = text("""SELECT json_valid(json_set(json_replace('[0]', '$[0]', 1), '$[0]', json(value)))
                        FROM json_each('[1]')""")
        if db.scalar(probe) != 1 or db.scalar(text('PRAGMA encoding')) != 'UTF-8':
            return None
        return head
    except OperationalError as error:
        if result_pages._without_json1(error):
            return None
        raise


class Rows:
    """Only selected positions exist here. Never treat absent positions as empty rows."""

    def __init__(self, count, names, values):
        self.count, self.names, self.values = count, names, values

    def __len__(self):
        return self.count

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(self.count))]
        if index not in self.values:
            raise Unsupported
        return self.values[index]

    def __setitem__(self, index, row):
        self.values[index] = row


_INFO = result_pages._DOC + """
    SELECT json_extract(payload, '$.mode') AS mode,
           json_array_length(payload, '$.rows') AS total,
           json_array_length(payload, '$.preview_rows') AS previews,
           json_type(payload, '$.trace_items') AS traces,
           json_extract(payload, '$.columns', '$.template_headers') AS headers
    FROM doc WHERE json_valid(payload)
"""
_SELECTED = result_pages._DOC + """
    SELECT e.key, e.value FROM doc CROSS JOIN json_each(payload, '$.rows') e
    WHERE e.key IN (SELECT value FROM json_each(:positions))
"""
_TRACES = result_pages._DOC + """
    SELECT e.key, json_extract(e.value,'$.row_index'), json_extract(e.value,'$.field'),
           json_type(e.value,'$.display_value') IS NOT NULL
    FROM doc CROSS JOIN json_each(payload, '$.trace_items') e
    WHERE CASE WHEN e.type='object' THEN
          json_type(e.value,'$.row_index')='integer'
          AND json_type(e.value,'$.field')='text'
          AND (json_extract(e.value,'$.row_index'), json_extract(e.value,'$.field')) IN
              (SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]') FROM json_each(:coordinates))
          ELSE 0 END
    LIMIT :cap
"""


def project(db, task_id, indices, *, original=False, changes=()):
    """Discover the entire schema, fetching cell values only for requested positions."""
    params = dict(task_id=task_id, original=original)
    info = db.execute(text(_INFO), params).first()
    if not info or info.mode != 'rows' or not info.total:
        raise Unsupported
    columns, template = json.loads(info.headers)
    columns = columns or template or []
    if not isinstance(columns, list) or not all(isinstance(name, str) for name in columns):
        raise Unsupported
    positions = set(indices)
    previews = (info.previews or 0) if changes else 0
    if previews > _MAX_ROWS or len(positions) > _MAX_ROWS:
        raise Unsupported
    positions.update(range(min(previews, info.total)))
    names, found = set(columns), False
    for kind, key in db.execute(text(result_pages._KEYS), params):
        if kind not in ('object', 'null'):
            raise Unsupported
        if kind == 'object':
            found = True
        if key is not None:
            names.add(key)
    if not names or not found:
        raise Unsupported
    params['positions'] = json.dumps(list(positions))
    values = {i: json.loads(row) if row else None for i, row in db.execute(text(_SELECTED), params)} if positions else {}
    data = dict(mode='rows', rows=Rows(info.total, names, values))
    if previews:
        data['preview_rows'] = [None] * previews
    if changes:
        coordinates = {(c['row'], c['field']) for c in changes}
        params.update(coordinates=json.dumps(list(coordinates)), cap=_MAX_WRITES + 1)
        trace = {}
        if info.traces == 'array':
            for index, row, field, display in db.execute(text(_TRACES), params):
                if (row, field) not in coordinates:
                    raise Unsupported
                entry = dict(row_index=row, field=field)
                if display:
                    entry['display_value'] = None
                trace[index] = entry
        if 2 * len(trace) + len(indices) + bool(previews) > _MAX_WRITES:
            raise Unsupported
        data['trace_items'] = list(trace.values())
        data['trace_indices'] = list(trace)
    return data


def update_rows(db, task_id, data, changes):
    """Bind whole changed rows. No user-provided field name is ever a SQL/JSON path."""
    paths = {f"$.rows[{c['row']}]": data['rows'][c['row']] for c in changes}
    if 'preview_rows' in data:
        paths['$.preview_rows'] = data['preview_rows']
    for index, entry in zip(data['trace_indices'], data['trace_items']):
        if 'value' in entry:
            paths[f'$.trace_items[{index}].value'] = entry['value']
            if 'display_value' in entry:
                paths[f'$.trace_items[{index}].display_value'] = entry['display_value']
    args = []
    for path, value in paths.items():
        args.extend([path, func.json(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')))])
    db.execute(update(ParseTask).where(ParseTask.task_id == task_id).values(
        status='completed', result_json=func.json_set(ParseTask.result_json, *args)))


def reserve_metadata(raw, version):
    """Keep a stable SQLite record size next to the large immutable original.

    JSON allows trailing whitespace. Growing the review history by a few bytes
    would otherwise relocate the entire overflow chain on every update. SQLite
    stores 1 in the record header and needs one more byte for versions 2..127.
    """
    return raw + ' ' * ((-len(raw.encode())) % 4096 + int(version == 1))


def baseline_crc(db, task_id):
    """Checksum the exact UTF-8 baseline without bringing the large text into Python."""
    rowid = db.scalar(text("SELECT rowid FROM result_revisions WHERE task_id=:id"), {'id': task_id})
    conn = db.connection().connection.driver_connection
    crc = 0
    with conn.blobopen('result_revisions', 'original_json', rowid, readonly=True) as stream:
        while block := stream.read(65536):
            crc = zlib.crc32(block, crc)
    return crc


def historical_rows(db, task_id, version, positions):
    """Rebuild only relevant rows of a retained independent delta.

    Include every patched row when checking the schema. Replacements that
    removed keys or changed the top-level layout need the generic reader.
    """
    from backend import revision_history as history

    record = history._record(db, task_id, version, baseline_crc(db, task_id))
    try:
        patch = record['patch'] if record['patch'] is not None else ['map', None, {}]
        if (patch[:2] != ['map', None] or not isinstance(patch[2], dict)
                or not patch[2].keys() <= {'rows', 'preview_rows', 'trace_items'}):
            raise Unsupported
        rows = patch[2].get('rows', ['list', []])
        if rows[0] != 'list' or len(rows[1]) > _MAX_ROWS:
            raise Unsupported
        indices = {i for i, change in rows[1]}
        if any(type(i) is not int or i < 0 for i in indices):
            raise Unsupported
        data = project(db, task_id, positions | indices, original=True)
        values = data['rows']
        for index, edit in rows[1]:
            original_keys = set(values[index] or {})
            value = history._expand(values[index], edit)
            if not isinstance(value, dict) or not original_keys <= value.keys():
                raise Unsupported
            values[index] = value
            values.names.update(value)
        return data, history._review(data, record['review'])
    except (HTTPException, IndexError, KeyError, TypeError, ValueError, AttributeError):
        raise Unsupported from None
