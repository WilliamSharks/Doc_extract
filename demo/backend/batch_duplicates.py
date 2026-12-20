"""Compare saved rows across versioned tasks, returning only stable coordinates."""
from array import array
from contextlib import closing
import hashlib
import json
import sqlite3

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from backend import quality_index, result_pages, result_quality, result_revisions
from backend.database import ParseTask, ResultRevision


_INVALID = 'Invalid duplicate check request. Select 2 to 100 different results.'
_LARGE = 'The duplicate check is too large. Select fewer results.'
_FAILED = 'Could not check duplicate rows. Try again later.'
_MAX_BODY = 64 * 1024
_MAX_ROWS = 1_000_000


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


def _parameters(payload):
    if not isinstance(payload, dict) or payload.keys() - {'items', 'offset', 'limit'}:
        raise HTTPException(400, _INVALID)
    items = payload.get('items')
    offset, limit = payload.get('offset', 0), payload.get('limit', 10)
    if (not isinstance(items, list) or not 2 <= len(items) <= 100
            or type(offset) is not int or not 0 <= offset < 2**63
            or type(limit) is not int or not 1 <= limit <= 100):
        raise HTTPException(400, _INVALID)
    try:
        # Restore accepts exactly the same task/version pairs and rejects repeated IDs.
        result_revisions._validate({'items': items}, restore=True)
    except HTTPException:
        raise HTTPException(400, _INVALID) from None
    return tuple((item['task_id'], item['version']) for item in items), offset, limit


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


def _signatures(columns, rows):
    # Include empty columns in the layout, as resultQuality does in the browser.
    # Sort once and hash only the populated positions in each sparse row.
    schema, _ = result_quality._schema(columns)
    labels = [(result_quality._text(name).lower(), name) for name in schema]
    labels.sort(key=lambda item: item[0])
    positions = {name: i for i, (_, name) in enumerate(labels)}
    layout = hashlib.sha256(_encoded([label for label, _ in labels]))
    for row in rows:
        cells = []
        for name, raw in row.items():
            if name not in positions:
                continue
            value = raw.get('value') if isinstance(raw, dict) else raw
            if isinstance(value, (dict, list)):
                break
            value = result_quality._text(value)
            if value:
                cells.append((positions[name], value))
        else:
            if cells:
                digest = layout.copy()
                digest.update(_encoded(sorted(cells)))
                yield digest.digest()
                continue
        # Empty and non-scalar rows still occupy an absolute row position.
        yield None


def _scan(db, tasks):
    # An empty SQLite filename creates a private temporary database deleted on
    # close. Only fixed-size digests and coordinates can spill to its pages.
    files = count = 0
    matches = array('I')
    with closing(sqlite3.connect('')) as index:
        index.execute('PRAGMA cache_size=-1024')
        index.execute('CREATE TABLE seen (digest BLOB PRIMARY KEY, file INTEGER, pos INTEGER) WITHOUT ROWID')
        for file, (key, version) in enumerate(tasks):
            try:
                page = result_pages.read_page(db, key, version=version, limit=0)
            except HTTPException as exc:
                if exc.status_code == 409 and exc.detail == result_pages._STALE:
                    raise _stale(file) from None
                raise
            if page['mode'] == 'fields':
                continue
            files += 1
            expected = page['result_page']['total']
            count += expected
            if count > _MAX_ROWS:
                raise HTTPException(413, _LARGE)
            seen = 0
            with closing(result_pages.iter_rows(db, key)) as rows:
                for pos, digest in enumerate(_signatures(page['columns'], rows)):
                    seen += 1
                    if digest is None:
                        continue
                    inserted = index.execute('INSERT OR IGNORE INTO seen VALUES (?,?,?)', (digest, file, pos))
                    if not inserted.rowcount:
                        first, original = index.execute('SELECT file, pos FROM seen WHERE digest=?', (digest,)).fetchone()
                        if first != file:
                            matches.extend((file, pos, first, original))
            if seen != expected:
                raise HTTPException(409, result_pages._INCOMPLETE)
    return files, matches


def _page(tasks, files, matches, offset, limit):
    total = len(matches) // 4
    rows = []
    for i in range(offset, min(offset + limit, total)):
        file, row, first, original = matches[4 * i:4 * i + 4]
        rows.append(dict(task_id=tasks[file][0], row=row, match_task_id=tasks[first][0], match_row=original))
    return dict(total=total, offset=offset, limit=limit, files=files, skipped=len(tasks) - files, rows=rows)


def check(db, payload):
    tasks, offset, limit = _parameters(payload)
    owned = False
    try:
        connection, owned = quality_index.read_snapshot(db)
        _verify(db, tasks)
        stamp = quality_index.snapshot_stamp(connection) if owned else None
        key = ('duplicates', stamp, hashlib.sha256(_encoded(tasks)).digest()) if stamp else None
        summary = quality_index.cache_get(key) if key else None
        if summary is None:
            summary = _scan(db, tasks)
            if connection.dialect.name != 'sqlite':
                # A READ COMMITTED backend may see a newer task during the scan.
                _verify(db, tasks)
            if key:
                quality_index.cache_put(key, summary)
        return _page(tasks, *summary, offset, limit)
    except (SQLAlchemyError, sqlite3.Error, OSError) as exc:
        raise HTTPException(503, _FAILED) from exc
    except (ValueError, TypeError, RecursionError, ArithmeticError):
        raise HTTPException(409, result_pages._INCOMPLETE) from None
    finally:
        if owned:
            db.rollback()
