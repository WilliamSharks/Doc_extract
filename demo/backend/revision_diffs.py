"""Compare saved result cells without returning task records or revision metadata."""
from contextlib import contextmanager
import csv
from itertools import zip_longest
import json
import re
from tempfile import SpooledTemporaryFile

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from backend import result_exports, result_pages, revision_history, storage_cleanup
from backend.database import ResultRevision
from backend.llm_gateway import redact_model_text


_INVALID = "Invalid result comparison request."
_LAYOUT = "These result layouts cannot be compared."
_FAILED = "Could not compare result versions. Try again later."
_DAMAGED = "The saved version is damaged and cannot be used."
_EXPORT_COLUMNS = ("task", "row", "field", "before", "after")
_UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_INTERNAL = {
    "taskid", "batchid", "filepath", "sourcepath", "sourcefile", "sourcefilename",
    "trace", "traceitems", "sourcedocument", "sourceexcerpt", "sourcetrace",
    "authorization", "token", "secret", "来源文件", "源文件", "原文片段", "文件路径", "本地路径",
}
_CREDENTIAL_SUFFIXES = ("apikey", "apitoken", "accesstoken", "accesskey", "secretkey", "clientsecret",
                        "privatekey", "password", "密钥", "秘钥", "口令", "密码", "令牌")
_SECRET = re.compile(
    r"""(?<![A-Za-z0-9])(?:(?:api[ _-]?(?:key|token)|access[ _-]?(?:token|key)|secret[ _-]?key|"""
    r"""authorization|client[ _-]?secret|密钥)["']?\s*[:=：]\s*["']?[^\s"']+|bearer\s+[\w.+/=-]{8,})""",
    re.IGNORECASE,
)
_KEY_PREFIX = re.compile(r"(?<![A-Za-z0-9])(?:sk[-_][A-Za-z0-9_-]{6,}|AKIA[A-Z0-9]{16}|gh[pousr]_\w{20,})")
_WEB_URL = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_PATH = re.compile(
    r"(?<![A-Za-z0-9_])(?:[a-z]:[\\/]|file:/|\\\\[^\\/\s]+[\\/]|//[a-z0-9_-]+/|"
    r"%(?:userprofile|localappdata|appdata|temp|tmp)%[\\/]|~[\\/]|"
    r"/(?:users|home|root|tmp|private|etc|var|opt|usr|mnt|volumes|srv|run)/)",
    re.IGNORECASE,
)


@contextmanager
def _snapshot(db):
    # Python's SQLite legacy transaction mode does not start a transaction on
    # SELECT. Keep both reads (and all members of an export) on one snapshot.
    try:
        connection = db.connection()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
        yield
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(503, _FAILED) from exc


def _value(value):
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, (list, dict)):
        raise HTTPException(409, _LAYOUT)
    if result_exports.invalid_value(value):
        raise HTTPException(409, _DAMAGED)
    if isinstance(value, str) and _UNSAFE.search(value):
        raise HTTPException(409, _DAMAGED)
    return value


def _display(value):
    """Mask the whole cell to avoid leaking the remainder of a path with spaces."""
    if not isinstance(value, str):
        return value
    # Credential parameters inside a URL are private, but ordinary web paths
    # like https://example.org/home/about must not look like local directories.
    if _SECRET.search(value) or _KEY_PREFIX.search(value) or _PATH.search(_WEB_URL.sub(" ", value)):
        return "[Redacted]"
    return redact_model_text(value, {})


def _rows(data, columns):
    if data.get("mode") == "rows":
        columns.update(dict.fromkeys(data.get("columns") or data.get("template_headers") or ()))
        rows = data["rows"]
    else:
        rows = [data["fields"]]
    for row in rows:
        if row:
            for key in row:
                columns.setdefault(key)
    return rows


def _business_field(name):
    # A credential value might be an opaque string with no recognizable prefix.
    label = re.sub(r"[\W_]", "", name.casefold())
    return label not in _INTERNAL and not label.endswith(_CREDENTIAL_SUFFIXES)


class _PagedRows:
    """Read a continuous slice for the full view, or stream rows for the change filter."""
    def __init__(self, db, task_id, page, original):
        self.db, self.task_id, self.original = db, task_id, original
        self.total = page["result_page"]["total"]

    def __len__(self):
        return self.total

    def __iter__(self):
        # Preserve the unmasked business values until _cell compares them.
        return result_pages.iter_rows(self.db, self.task_id, original=self.original, raw=True)

    def read(self, first, last):
        if first >= self.total:
            return []
        return list(result_pages.iter_rows(self.db, self.task_id, original=self.original, raw=True,
                                           offset=first, limit=last - first + 1))


def _paged_pair(db, task_id, start, end):
    """Only the baseline and current SQLite rows support direct projection."""
    # Decide from the version number alone. A historical comparison should
    # never require reading the current extraction or its source document.
    latest = db.scalar(select(ResultRevision.version).where(ResultRevision.task_id == task_id)) or 0
    end = latest if end is None else end
    if not {start, end} <= {0, latest}:
        return None
    pages = {}
    for version in dict.fromkeys((start, end)):
        # A zero-width internal read returns shape and columns only.
        page = result_pages.read_page(db, task_id, version=latest, original=version != latest, limit=0, raw=True)
        if page.get("mode") != "rows" or not page["result_page"]["total"]:
            return None
        pages[version] = page
    columns = dict.fromkeys(pages[start]["columns"])
    columns.update(dict.fromkeys(pages[end]["columns"]))
    left = _PagedRows(db, task_id, pages[start], start != latest)
    right = left if start == end else _PagedRows(db, task_id, pages[end], end != latest)
    return start, left, end, right, columns


class _Comparison:
    def __init__(self, db, task_id, start, end, *, window=False):
        pair = _paged_pair(db, task_id, start, end) if window and db.get_bind().dialect.name == "sqlite" else None
        if pair:
            self.start, self.old, self.end, self.new, columns = pair
            self.vertical = False
        else:
            self.end, new, _ = revision_history.read_snapshot(db, task_id, end)
            if start == self.end:
                self.start, old = start, new
            else:
                self.start, old, _ = revision_history.read_snapshot(db, task_id, start)
            self.vertical = old.get("mode", "fields") == "fields"
            if self.vertical != (new.get("mode", "fields") == "fields"):
                raise HTTPException(409, _LAYOUT)
            columns = {}
            self.old = _rows(old, columns)
            self.new = self.old if old is new else _rows(new, columns)
        self.names = [name for name in columns if _business_field(name)]
        if not self.names:
            raise HTTPException(409, _LAYOUT)
        self.order = {name: i for i, name in enumerate(self.names)}
        if self.vertical:
            # Filtering private fields must not shift the original row number.
            self.positions = {name: i for i, name in enumerate(self.old[0])}
            self.positions.update({name: i for i, name in enumerate(self.new[0])})
        self.size = max(len(self.old), len(self.new)) * len(self.names)

    def _cell(self, row, name, left, right):
        before, after = _value(left.get(name)), _value(right.get(name))
        # Compare original types and values before masking. Different secrets
        # still count as a change, and false, 0 and 0.0 are distinct.
        changed = type(before) is not type(after) or before != after
        return dict(row=self.positions[name] if self.vertical else row, field=_display(_value(name)),
                    before=_display(before), after=_display(after), changed=changed)

    def changed_cells(self):
        if self.start == self.end:
            return
        for row, (left, right) in enumerate(zip_longest(self.old, self.new)):
            left, right = left or {}, right or {}
            # Sparse input may have many disjoint columns. Only visit keys
            # present on at least one side, in the same order as the full view.
            if len(left) + len(right) < len(self.names):
                keys = (left.keys() | right.keys()) & self.order.keys()
                names = sorted(keys, key=self.order.get)
            else:
                names = self.names
            for name in names:
                before, after = left.get(name), right.get(name)
                if not isinstance(before, (dict, list)) and type(before) is type(after) and before == after:
                    continue
                cell = self._cell(row, name, left, right)
                if cell["changed"]:
                    yield cell

    def visible_cells(self, offset, limit):
        stop = min(offset + limit, self.size)
        if offset >= stop:
            return []
        width = len(self.names)
        first, last = offset // width, (stop - 1) // width
        if isinstance(self.old, _PagedRows):
            left = self.old.read(first, last)
            right = left if self.old is self.new else self.new.read(first, last)
        else:
            left, right = self.old[first:last + 1], self.new[first:last + 1]
        cells = []
        for i in range(offset, stop):
            row, column = divmod(i, width)
            pos = row - first
            before = left[pos] if pos < len(left) else None
            after = right[pos] if pos < len(right) else None
            cells.append(self._cell(row, self.names[column], before or {}, after or {}))
        return cells


def compare(db, task_id, start, end, changed_only, offset, limit, *, window=False):
    with _snapshot(db):
        view = _Comparison(db, task_id, start, end, window=window)
        page = dict(from_version=view.start, to_version=view.end)
        if window and not changed_only:
            return dict(page, total=view.size, changed=None, has_more=offset + limit < view.size,
                        cells=view.visible_cells(offset, limit))
        changed = 0
        cells = []
        for item in view.changed_cells():
            if window and changed == offset + limit:
                return dict(page, changed=None, total=None, has_more=True, cells=cells)
            if changed_only and offset <= changed < offset + limit:
                cells.append(item)
            changed += 1
        if not changed_only:
            cells = view.visible_cells(offset, limit)
        if window:
            page["has_more"] = False
        return dict(page, changed=changed, total=changed if changed_only else view.size, cells=cells)


class _Download(StreamingResponse):
    def __init__(self, stream, output):
        self.stream = stream
        super().__init__(iter(lambda: stream.read(65536), ""),
                         media_type="text/csv" if output == "csv" else "application/json",
                         headers={"Content-Disposition": f'attachment; filename="Result_Changes.{output}"',
                                  "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


def export(db, task_ids, output, start, end):
    if output not in ("csv", "json"):
        raise HTTPException(400, "Choose CSV or JSON for the comparison export.")
    ids = [task.strip() for task in task_ids.split(",")]
    if len(ids) > 100 or len(set(ids)) != len(ids) or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", t) for t in ids):
        raise HTTPException(400, _INVALID)
    if len(ids) > 1 and (start is not None or end is not None):
        raise HTTPException(400, "Choose one task to compare specific versions.")

    # Finish every task before sending the first byte. A stale or corrupt
    # version must never turn into a successful partial export.
    with _snapshot(db):
        stream = SpooledTemporaryFile(max_size=2**20, mode="w+", encoding="utf-8", newline="",
                                      dir=storage_cleanup.temp_dir())
        try:
            if output == "csv":
                stream.write("\ufeff")
                writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
                writer.writerow(_EXPORT_COLUMNS)
            else:
                stream.write('{"changes":[')
            count = 0
            for position, task_id in enumerate(ids, 1):
                for cell in _Comparison(db, task_id, start or 0, end).changed_cells():
                    cell.pop("changed")
                    record = {"task": position, **cell}
                    if output == "csv":
                        writer.writerow(result_exports._csv_cell(record[key]) for key in _EXPORT_COLUMNS)
                    else:
                        if count:
                            stream.write(",")
                        stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False))
                    count += 1
            if not count:
                raise HTTPException(404, "No changed cells to export.")
            if output == "json":
                stream.write("]}")
            stream.seek(0)
            return _Download(stream, output)
        except BaseException:
            stream.close()
            raise
