"""Bounded XLSX row offsets. Each read owns its workbook and ZIP member stream."""
from array import array
from bisect import bisect_right
from collections import OrderedDict
from contextlib import contextmanager
import os
import stat
import threading
from xml.parsers import expat

from openpyxl.xml.constants import SHEET_MAIN_NS


_STRIDE = 128
_BUILD_FROM = 1024
_MAX_SHEETS = 32
_MAX_XML = 256 * 1024 * 1024
_CHUNK = 64 * 1024
# A segment stops after one lookahead row. ElementTree can retain the rest
# of its last event queue until cyclic collection. Limit read-ahead for this
# consumer only. Offset construction and ZIP prefix skipping stay at 64 KiB.
_PAGE_READ = 1024
_SHEET, _DATA, _ROW = (SHEET_MAIN_NS + '}' + tag for tag in ('worksheet', 'sheetData', 'row'))
_cache = OrderedDict()
_lock = threading.Lock()
_builders = tuple(threading.Lock() for _ in range(8))


def _identity(archive, member):
    """Use the actual open file. A name alone can be replaced during a read."""
    try:
        info = os.fstat(archive.fp.fileno())
    except (AttributeError, OSError, ValueError):
        return None  # Borrowed in-memory streams have no durable identity.
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            member.header_offset, member.file_size, member.compress_size, member.CRC)


class _Unsupported(Exception):
    """Preserve the ordinary worksheet parser for unusual layouts."""


def _build(stream):
    # Index XML events rather than searching bytes. A comment or inline string
    # can look exactly like a row tag. The original preamble carries namespaces.
    parser = expat.ParserCreate(namespace_separator='}')
    anchors = array('Q')
    depth = last = 0
    block = -1
    inside = seen = False

    def unsupported(*_):
        raise _Unsupported

    def start(name, attrs):
        nonlocal depth, last, block, inside, seen
        depth += 1
        if depth == 1 and name != _SHEET:
            raise _Unsupported
        if name == _DATA:
            if seen or depth != 2:
                raise _Unsupported
            inside = seen = True
        if name == _ROW:
            value = attrs.get('r', '')
            if not inside or depth != 3 or not 0 < len(value) <= 7 or not value.isdecimal():
                raise _Unsupported
            number = int(value)
            if not last < number <= 1_048_576:
                raise _Unsupported
            last = number
            bucket = (number - 1) // _STRIDE
            if bucket != block:
                block = bucket
                # High word: zero-based row. Low word: uncompressed XML byte position.
                anchors.append(((number - 1) << 32) | parser.CurrentByteIndex)

    def end(name):
        nonlocal depth, inside
        if name == _DATA:
            inside = False
        depth -= 1

    parser.StartDoctypeDeclHandler = unsupported
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        while data := stream.read(_CHUNK):
            parser.Parse(data, False)
        parser.Parse(b'', True)
    except _Unsupported:
        return None
    finally:
        parser.StartElementHandler = parser.EndElementHandler = parser.StartDoctypeDeclHandler = None
    return anchors if len(anchors) > 1 else None


def _index(archive, member, offset):
    key = _identity(archive, member)
    if key is None or member.file_size > _MAX_XML:
        return None
    # Cold requests for one sheet share a single scan. No archive, XML bytes,
    # user data or request-scoped objects are retained by the process cache.
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    if offset < _BUILD_FROM:
        return None  # Avoid an up-front scan for a few early pages.
    with _builders[hash(key) % len(_builders)]:
        with _lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        with archive.open(member) as stream:
            anchors = _build(stream)
        if _identity(archive, member) != key:
            raise ValueError('Worksheet changed during preview.')
        with _lock:
            # The builder stripe excludes another insertion for this key.
            # Make room before publication so even a transient 33rd entry
            # is impossible. Active readers retain their own array reference.
            if len(_cache) >= _MAX_SHEETS:
                _cache.popitem(last=False)
            _cache[key] = anchors
        return anchors


class _Window:
    """Present a complete worksheet to openpyxl, eliding rows before the anchor."""

    def __init__(self, stream, prefix, start):
        self.stream = stream
        self.prefix = prefix
        self.skip = start - prefix

    def read(self, size=-1):
        if size > _PAGE_READ:
            size = _PAGE_READ
        if self.prefix:
            chunk = self.stream.read(min(_CHUNK if size < 0 else size, self.prefix))
            self.prefix -= len(chunk)
            return chunk
        # ZipExtFile.seek can allocate the entire decompressed prefix at once.
        # Discard in fixed-size chunks without building any Python cells.
        while self.skip:
            data = self.stream.read(min(self.skip, _CHUNK))
            if not data:
                raise ValueError('Truncated worksheet.')
            self.skip -= len(data)
        return self.stream.read(size)


@contextmanager
def source(archive, worksheet, offset):
    member = archive.getinfo(worksheet)
    anchors = _index(archive, member, offset) if offset >= _STRIDE else None
    with archive.open(member) as stream:
        if anchors:
            index = bisect_right(anchors, ((offset + 1) << 32) - 1) - 1
            if index > 0:
                yield _Window(stream, anchors[0] & 0xffffffff, anchors[index] & 0xffffffff)
                return
        yield _Window(stream, 0, 0)
