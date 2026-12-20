"""Compare saved rows across versioned tasks, returning only stable coordinates."""
from array import array
from contextlib import closing
import hashlib
from itertools import groupby
import json
from operator import itemgetter
import re
import sqlite3
import struct

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from backend import finance, quality_index, result_pages, result_quality, result_revisions, revision_diffs
from backend.database import ParseTask, ResultRevision


_INVALID = 'Invalid duplicate check request. Select 2 to 100 different results.'
_FIELDS = 'Choose up to 8 different fields, each with one matching column in every table.'
_LARGE = 'The duplicate check is too large. Select fewer results.'
_FAILED = 'Could not check duplicate rows. Try again later.'
_MAX_BODY = 64 * 1024
_MAX_ROWS = 1_000_000
# A file index (0..99) and an absolute row (0..999999) fit in one unsigned word.
_ROW_BITS = 20
_ROW_MASK = (1 << _ROW_BITS) - 1
_HEADER = struct.Struct('=III32s')
# New aliases, currency suffixes and the contextual yen sign can change group
# membership. Keep existing v1 decisions for ledgers using only the old units.
_EXTENDED_UNITS = frozenset(('JPY', 'KRW', 'KWD', 'BHD', 'GBP'))


async def read_request(request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise HTTPException(413, _LARGE)
        body.extend(chunk)
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(400, _INVALID) from None


def _key_allowed(name):
    # Check before lowercasing too: some credential prefixes are case-sensitive.
    normalized = result_quality._text(name)
    if re.sub(r'[\W_]', '', normalized.casefold()).endswith(('token', 'secret', 'authorization')):
        return False
    for label in (name, normalized, normalized.lower()):
        if not revision_diffs._business_field(label) or revision_diffs._display(label) != label:
            return False
    return True


def selection(payload):
    """Validate the common selection. Each endpoint checks its own other parameters."""
    if not isinstance(payload, dict):
        raise HTTPException(400, _INVALID)
    items = payload.get('items')
    if not isinstance(items, list) or not 2 <= len(items) <= 100:
        raise HTTPException(400, _INVALID)
    try:
        # Restore accepts exactly the same task/version pairs and rejects repeated IDs.
        result_revisions._validate({'items': items}, restore=True)
    except HTTPException:
        raise HTTPException(400, _INVALID) from None
    raw = payload.get('fields', [])
    if (not isinstance(raw, list) or len(raw) > 8
            or any(not isinstance(name, str) or len(name) > 32767 or result_revisions._UNSAFE.search(name)
                   or not _key_allowed(name)
                   for name in raw)):
        raise HTTPException(400, _FIELDS)
    fields = tuple(sorted(result_quality._text(name).lower() for name in raw))
    # _schema omits origin columns. Its mapping also collapses repeated names.
    if '' in fields or len(result_quality._schema(fields)[0]) != len(fields):
        raise HTTPException(400, _FIELDS)
    return tuple((item['task_id'], item['version']) for item in items), fields


def _stale(index):
    return HTTPException(409, result_pages._STALE, headers={'X-A23-Stale-Index': str(index)})


def _verify(db, tasks):
    """Validate the whole selection even for a cached page or a skipped fields task."""
    statement = (select(ParseTask.task_id, ParseTask.status, ResultRevision.version)
                 .outerjoin(ResultRevision, ResultRevision.task_id == ParseTask.task_id)
                 .where(ParseTask.task_id.in_([key for key, _ in tasks])))
    heads = {task.task_id: task for task in db.execute(statement)}
    for index, (key, version) in enumerate(tasks):
        head = heads.get(key)
        if not head:
            raise HTTPException(404, 'Task not found.')
        if version != (head.version or 0):
            raise _stale(index)
        if head.status not in ('parsed', 'completed'):
            raise HTTPException(409, result_pages._INCOMPLETE)


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def _signatures(columns, rows, fields, snapshot):
    # Include empty columns in the layout, as resultQuality does in the browser.
    # Sort once and hash only the populated positions in each sparse row.
    schema, _ = result_quality._schema(columns)
    labels = [(result_quality._text(name).lower(), name) for name in schema]
    if fields:
        labels = [(label, name) for label, name in labels if label in fields]
    labels.sort(key=lambda item: item[0])
    if fields and (tuple(label for label, _ in labels) != fields or any(not _key_allowed(name) for _, name in labels)):
        raise HTTPException(400, _FIELDS)
    positions = {name: i for i, (_, name) in enumerate(labels)}
    layout = hashlib.sha256(_encoded([label for label, _ in labels]))
    currency = ()
    extended = False
    amounts = {name for name in positions if schema[name][1] == 'amount'} if fields else set()
    if amounts:
        # A numeric key alone must not join, for example, USD 100 and EUR 100.
        # Keep explicit keys and whole-row comparisons literal. Mark the new
        # grouping so old decisions cannot move to a different group number.
        currency = finance.currency_columns(schema)
        if currency:
            snapshot.update(b'currency-key-v1')
            layout.update(b'currency-key-v1')
            extended = any(finance.amount_currency(finance.label(name)) in _EXTENDED_UNITS for name in amounts)
    for row in rows:
        # Bind decisions to all saved values, even the ones outside the key.
        snapshot.update(_encoded(row))
        cells = []
        code = finance.row_currency(row, currency) if currency else ''
        if currency and code in _EXTENDED_UNITS:
            extended = True
        if currency and (not code or code == finance.CONFLICT):
            yield None
            continue
        values = ((name, row.get(name)) for name in positions) if fields else row.items()
        for name, raw in values:
            if name not in positions:
                continue
            value = raw.get('value') if isinstance(raw, dict) else raw
            if isinstance(value, (dict, list)):
                break
            value = result_quality._text(value)
            if currency and name in amounts:
                unit = finance.amount_currency(value, row_unit=code)
                if unit in _EXTENDED_UNITS:
                    extended = True
                if finance.combine(code, unit) == finance.CONFLICT:
                    break
            if value:
                cells.append((positions[name], value))
        else:
            if cells and (not fields or len(cells) == len(fields)):
                digest = layout.copy()
                if currency:
                    digest.update(_encoded(code))
                digest.update(_encoded(sorted(cells)))
                yield digest.digest()
                continue
        # Empty and non-scalar rows still occupy an absolute row position.
        yield None
    if extended:
        # Only version the ordered decision snapshot. Adding this marker to
        # the matching key would separate otherwise equal rows across files.
        snapshot.update(b'currency-key-v2')


def _pack(index, files, matches, snapshot):
    # Another occurrence in the first file is a member only if the key also
    # appears in a later file. Group and member order follow request order.
    starts, members = array('I'), array('I')
    repeated = index.execute('SELECT anchor, point FROM repeated ORDER BY anchor, point')
    for anchor, occurrences in groupby(repeated, itemgetter(0)):
        start = len(members)
        members.append(anchor)
        members.extend(point for _, point in occurrences)
        if members[-1] >> _ROW_BITS == anchor >> _ROW_BITS:
            del members[start:]
        else:
            starts.append(start)
    header = _HEADER.pack(files, len(matches) // 2, len(starts), snapshot.digest())
    starts.append(len(members))
    return b''.join((header, matches, starts, members))


def _scan(db, tasks, fields):
    # An empty SQLite filename creates a private temporary database deleted on
    # close. Only fixed-size digests and coordinates can spill to its pages.
    files = count = 0
    matches = array('I')
    snapshot = hashlib.sha256(_encoded((tasks, fields)))
    with closing(sqlite3.connect('')) as index:
        index.execute('PRAGMA cache_size=-1024')
        index.execute('CREATE TABLE seen (digest BLOB PRIMARY KEY, anchor INTEGER) WITHOUT ROWID')
        index.execute('CREATE TABLE repeated (anchor INTEGER, point INTEGER, PRIMARY KEY(anchor,point)) WITHOUT ROWID')
        for file, (key, version) in enumerate(tasks):
            try:
                page = result_pages.read_page(db, key, version=version, limit=0, raw=True)
            except HTTPException as exc:
                if exc.status_code == 409 and exc.detail == result_pages._STALE:
                    raise _stale(file) from None
                raise
            expected = page['result_page']['total']
            snapshot.update(_encoded((page['mode'], page['columns'], expected)))
            if page['mode'] == 'fields':
                continue
            files += 1
            count += expected
            if count > _MAX_ROWS:
                raise HTTPException(413, _LARGE)
            seen = 0
            with closing(result_pages.iter_rows(db, key, raw=True)) as rows:
                for pos, digest in enumerate(_signatures(page['columns'], rows, fields, snapshot)):
                    if pos >= expected:
                        raise HTTPException(409, result_pages._INCOMPLETE)
                    seen += 1
                    if digest is None:
                        continue
                    point = (file << _ROW_BITS) | pos
                    inserted = index.execute('INSERT OR IGNORE INTO seen VALUES (?,?)', (digest, point))
                    if not inserted.rowcount:
                        anchor, = index.execute('SELECT anchor FROM seen WHERE digest=?', (digest,)).fetchone()
                        index.execute('INSERT INTO repeated VALUES (?,?)', (anchor, point))
                        if anchor >> _ROW_BITS != file:
                            matches.extend((point, anchor))
            if seen != expected:
                raise HTTPException(409, result_pages._INCOMPLETE)
        if fields and not files:
            raise HTTPException(400, _FIELDS)
        return _pack(index, files, matches, snapshot)


class GroupIndex:
    """Immutable packed coordinates. No column names, task IDs or cell text are cached."""

    def __init__(self, packed, cache_key=None):
        self._packed = packed
        self._cache_key = cache_key
        self.files, hits, self.total, digest = _HEADER.unpack_from(packed)
        self.snapshot = digest.hex()
        words = memoryview(packed)[_HEADER.size:].cast('I')
        end = hits * 2
        self._matches = words[:end]
        self._starts = words[end:end + self.total + 1]
        self._members = words[end + self.total + 1:]
        self.rows = len(self._members)

    def reuse_after_decision(self, writes):
        """Called only after commit. Carry this selection across a marker-only write.

        SQLite increments total_changes for every changed row. Only the same
        connection at the exact expected count and data_version can hit this key.
        Extra writes (including triggers) or another connection's commit miss.
        """
        if self._cache_key and writes > 0:
            tag, (token, version, count), digest = self._cache_key
            quality_index.cache_put((tag, (token, version, count + writes), digest), self._packed)

    def size(self, group: int) -> int:
        if not 0 <= group < self.total:
            raise IndexError(group)
        return self._starts[group + 1] - self._starts[group]

    def members(self, group: int, offset: int = 0, limit: int | None = None):
        size = self.size(group)
        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError
        start = self._starts[group]
        stop = size if limit is None else min(size, offset + limit)
        for i in range(start + offset, start + stop):
            point = self._members[i]
            yield point >> _ROW_BITS, point & _ROW_MASK

    def page(self, tasks, offset, limit):
        total = len(self._matches) // 2
        rows = []
        for i in range(offset, min(offset + limit, total)):
            point, anchor = self._matches[2 * i:2 * i + 2]
            rows.append(dict(task_id=tasks[point >> _ROW_BITS][0], row=point & _ROW_MASK,
                             match_task_id=tasks[anchor >> _ROW_BITS][0], match_row=anchor & _ROW_MASK))
        return dict(total=total, offset=offset, limit=limit, files=self.files, skipped=len(tasks) - self.files, rows=rows)


def group_index(db, tasks, fields, *, use_cache=True):
    """Caller owns the snapshot or write transaction. Disable caching inside a write."""
    try:
        connection = db.connection()
        _verify(db, tasks)
        stamp = quality_index.snapshot_stamp(connection) if use_cache else None
        key = ('duplicates', stamp, hashlib.sha256(_encoded((tasks, fields))).digest()) if stamp else None
        packed = quality_index.cache_get(key) if key else None
        if packed is None:
            packed = _scan(db, tasks, fields)
            if connection.dialect.name != 'sqlite':
                # A READ COMMITTED backend may see a newer task during the scan.
                _verify(db, tasks)
            if key:
                quality_index.cache_put(key, packed)
        return GroupIndex(packed, key)
    except (SQLAlchemyError, sqlite3.Error, OSError) as exc:
        raise HTTPException(503, _FAILED) from exc
    except (ValueError, TypeError, RecursionError, ArithmeticError):
        raise HTTPException(409, result_pages._INCOMPLETE) from None


def check(db, payload):
    tasks, fields = selection(payload)
    offset, limit = payload.get('offset', 0), payload.get('limit', 10)
    if (payload.keys() - {'items', 'fields', 'offset', 'limit'}
            or type(offset) is not int or not 0 <= offset < 2**63
            or type(limit) is not int or not 1 <= limit <= 100):
        raise HTTPException(400, _INVALID)
    owned = False
    try:
        _, owned = quality_index.read_snapshot(db)
        index = group_index(db, tasks, fields, use_cache=owned)
        return index.page(tasks, offset, limit)
    except SQLAlchemyError as exc:
        raise HTTPException(503, _FAILED) from exc
    finally:
        if owned:
            db.rollback()
