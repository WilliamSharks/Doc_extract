"""Short-lived SQLite snapshot indexes shared by single-file and batch checks."""
from collections import OrderedDict
import json
import os
import re
import sqlite3
import struct
import sys
import threading

from sqlalchemy.exc import SQLAlchemyError


def read_snapshot(db, *, writing=False):
    """Return the connection and whether this check owns the snapshot.

    Session changes can still be pending when SQLite's in_transaction is false.
    Inspect the Session before the first lookup can autoflush them. Keep an
    existing caller's transaction open, and never publish its findings.
    """
    outer = db.in_transaction()
    connection = db.connection()
    if connection.dialect.name != 'sqlite' or connection.connection.driver_connection.in_transaction:
        return connection, False
    # A duplicate decision checks the snapshot and then commits against it.
    # Reserve the writer first so another WAL commit cannot invalidate the
    # snapshot between those steps (SQLITE_BUSY_SNAPSHOT). Reads stay deferred.
    connection.exec_driver_sql('BEGIN IMMEDIATE' if writing else 'BEGIN')
    return connection, not outer


def snapshot_stamp(connection):
    """Only for a caller-owned read transaction, never a transaction with pending writes.

    data_version is comparable only on the *same* physical SQLite connection.
    Connection.info is scoped to that DBAPI connection and reset on reconnect.
    A token retained by the key avoids object-id reuse without retaining the pool.
    """
    try:
        if connection.dialect.name != 'sqlite':
            return None
        raw = connection.connection.driver_connection
        if not raw.in_transaction:
            return None
        # BEGIN is deferred. Acquire a read snapshot before sampling foreign writes.
        connection.exec_driver_sql('SELECT 1 FROM sqlite_master LIMIT 1').first()
        version = connection.exec_driver_sql('PRAGMA main.data_version').scalar()
        if type(version) is not int:
            return None
        token = connection.info.get('a23_quality_connection')
        if token is None:
            token = connection.info['a23_quality_connection'] = _ConnectionKeys()
        return token.stamp(version, raw.total_changes)
    except (SQLAlchemyError, sqlite3.Error, AttributeError):
        return None


# One LRU across connections, tasks and batches. Keys contain a short fixed tag,
# a connection stamp and a binary digest. Charge conservatively for the key,
# OrderedDict slot, node, values tuple and Python bookkeeping on top of the buffer.
_OVERHEAD = 1024
_lock = threading.Lock()
_entries = OrderedDict()
_used = 0


class _ConnectionKeys:
    """Track only live keys, never the connection or a reference to the pool."""
    __slots__ = ('keys', 'generation')

    def __init__(self):
        self.keys = set()
        self.generation = None

    def stamp(self, version, changes):
        global _used
        generation = version, changes
        stamp = self, version, changes
        with _lock:
            if self.generation != generation:
                self.generation = generation
                # A marker-only commit may already have published a duplicate
                # index for this exact new stamp. Keep it and all peer caches.
                previous, self.keys = self.keys, set()
                for key in previous:
                    if key[1] == stamp:
                        self.keys.add(key)
                    elif entry := _entries.pop(key, None):
                        _used -= entry[1]
        return stamp


def _owner(key):
    if isinstance(key, tuple) and len(key) > 1 and isinstance(key[1], tuple) and len(key[1]) == 3:
        token = key[1][0]
        if isinstance(token, _ConnectionKeys):
            return token
    return None


def _trim(available):
    global _used
    while _used > available:
        key, (_, cost) = _entries.popitem(last=False)
        if owner := _owner(key):
            owner.keys.discard(key)
            if not owner.keys:
                owner.keys.clear()
        _used -= cost
    if not _entries:
        _entries.clear()  # also release the dictionary's backing table


def capacity_bytes():
    raw = os.getenv('A23_QUALITY_CACHE_MIB', '')
    mib = int(raw) if re.fullmatch('0|[1-9][0-9]{0,2}', raw) and int(raw) <= 128 else 16
    budget = mib * 1024 * 1024
    with _lock:
        if _used > budget:
            _trim(budget)
    return budget


def cache_get(key):
    if not capacity_bytes():
        return None
    with _lock:
        entry = _entries.get(key)
        if entry is not None:
            _entries.move_to_end(key)
            return entry[0]
    return None


def cache_put(key, value):
    """Store immutable bytes or (file count, packed array) owned by the cache."""
    global _used
    budget = capacity_bytes()
    cost = _OVERHEAD + sys.getsizeof(value[-1] if isinstance(value, tuple) else value)
    if cost > budget:
        return False
    with _lock:
        previous = _entries.pop(key, None)
        if previous is not None:
            _used -= previous[1]
        _trim(budget - cost)
        _entries[key] = (value, cost)
        if owner := _owner(key):
            owner.keys.add(key)
        _used += cost
    return True


def clear():
    with _lock:
        _trim(0)


# Every filter has an ordered list of 32-bit offsets into one shared byte buffer.
# Only the requested records are decoded, even for late pages or rare categories.
CODES = ('', 'missing', 'empty', 'amount', 'number', 'date', 'duplicate', 'business', 'manual')
MAX_ISSUES = 20
_WORD = struct.Struct('<I')
_HEADER = struct.Struct('<?' + 'I' * (2 * len(CODES) + 1))


def record(row, done, issues, code):
    result = dict(row=row, confirmed=done, issues=issues[:MAX_ISSUES])
    if len(issues) > MAX_ISSUES:
        result['truncated'] = True
        if code and all(issue['code'] != code for issue in result['issues']):
            result['issues'][-1] = next(issue for issue in issues if issue['code'] == code)
    return result


def _catalog_key(issue):
    return issue['column'], issue['zh'], issue['en']


class Builder:
    """Build alongside a normal scan. Abandon the index, never the response, if too large."""

    def __init__(self, rules, budget):
        self.budget = budget
        self.body = bytearray(_HEADER.size)
        self.lists = [bytearray() for _ in range(2 * len(CODES))]
        self.size = _HEADER.size + _OVERHEAD + sys.getsizeof(b'')
        self.labels = set()
        self.catalog = {_catalog_key(issue): (i, j) for i, entries in enumerate(rules.catalog)
                        for j, issue in enumerate(entries)}

    def _safe_label(self, name):
        if name in self.labels:
            return True
        from backend import revision_diffs
        if (len(name) > 128 or not revision_diffs._business_field(name)
                or revision_diffs._display(name) != name):
            return False
        if len(self.labels) < 512:
            self.labels.add(name)
        return True

    def add(self, row, done, issues):
        if self.body is None:
            return
        packed, filters = [], {0}
        for issue in issues:
            code = issue['code']
            index = CODES.index(code)
            # Keep one extra entry for the truncation flag, plus the first match
            # of any remaining category, just as the streaming path would show it.
            if len(packed) > MAX_ISSUES and index in filters:
                continue
            filters.add(index)
            if code == 'business':
                packed.append((index, *self.catalog[_catalog_key(issue)]))
            elif code == 'duplicate':
                packed.append((index, issue['matchRow']))
            elif self._safe_label(issue['column']):
                packed.append((index, issue['column']))
            else:
                self.body = self.lists = None
                return
        line = json.dumps((row, done, packed), separators=(',', ':')).encode() + b'\n'
        self.size += len(line) + _WORD.size * len(filters) * (1 if done else 2)
        if self.size > self.budget:
            self.body = self.lists = None
            return
        pointer = _WORD.pack(len(self.body))
        self.body.extend(line)
        for index in filters:
            self.lists[index].extend(pointer)
            if not done:
                self.lists[index + len(CODES)].extend(pointer)

    def store(self, key, rules_changed):
        if self.body is None:
            return
        starts = [len(self.body)]
        for offsets in self.lists:
            starts.append(starts[-1] + len(offsets))
        _HEADER.pack_into(self.body, 0, rules_changed, *starts)
        cache_put(key, b''.join([self.body, *self.lists]))


def _issue(token, rules):
    code, arg = CODES[token[0]], token[1]
    if code == 'business':
        return rules.catalog[arg][token[2]].copy()
    if code == 'duplicate':
        return dict(code=code, column='', matchRow=arg)
    return dict(code=code, column=arg)


def page(body, version, offset, limit, rules, code, pending_only):
    changed, *starts = _HEADER.unpack_from(body)

    def count(index):
        return (starts[index + 1] - starts[index]) // _WORD.size

    pending = count(len(CODES))
    index = CODES.index(code) + (len(CODES) if pending_only else 0)
    total = count(index)
    rows = []
    for i in range(offset, min(offset + limit, total)):
        start, = _WORD.unpack_from(body, starts[index] + i * _WORD.size)
        row, done, packed = json.loads(body[start:body.index(b'\n', start)])
        rows.append(record(row, done, [_issue(token, rules) for token in packed], code))
    return dict(version=version, offset=offset, limit=limit, total=total, pending=pending,
                confirmed=count(0) - pending, rules_changed=changed, rows=rows)
