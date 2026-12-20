"""A versioned, uncompressed snapshot with a bounded member list and verified restore.

The caller selects business files and validates metadata. The archive layer never
extracts ZIP paths directly, preserves external attributes, or overwrites a target.
"""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import sys
import tempfile
import unicodedata
from zipfile import BadZipFile, LargeZipFile, ZipFile, ZIP_STORED


FORMAT = 'a23-snapshot'
VERSION = 1
MANIFEST = 'manifest.json'
MAX_FILES = 20_000
MAX_BYTES = (1 << 31) - 1
MAX_MANIFEST = 8 << 20
_CHUNK = 1 << 20
_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]')
_DEVICE = re.compile(r'con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9]', re.I)
_SECRET_NAMES = {'a23_llm_config.local.json', 'a23_token'}


class InvalidSnapshot(ValueError):
    """A rejected snapshot or path. Keep file names out of public diagnostics."""


class InsufficientSpace(OSError):
    """Only byte counts are safe to include in the CLI error."""
    def __init__(self, space):
        super().__init__(errno.ENOSPC, 'Not enough free space to restore.')
        self.required = space['required_bytes']
        self.free = space['free_bytes']


def _require(condition):
    if not condition:
        raise InvalidSnapshot('Invalid or unsafe snapshot.')


def _segment(name):
    normalized = unicodedata.normalize('NFKC', name)
    _require(normalized and not normalized.endswith((' ', '.')) and not _INVALID_NAME.search(normalized)
             and not _DEVICE.fullmatch(normalized.partition('.')[0].rstrip()))
    return normalized.casefold()


def _absolute(path):
    path = Path(path)
    _require('..' not in path.parts and not (path.drive and not path.root))
    path = path.absolute()
    _require(not str(path).startswith(('\\\\', '//')))
    for part in path.parts[1:]:
        _segment(part)
    return path


def _regular(info, directory=False):
    _require(not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    _require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)


def checked_path(path, *, directory=False):
    """Validate local inputs before following any links. Dotfiles may be read locally."""
    path = _absolute(path)
    for parent in reversed(path.parents):
        _regular(parent.lstat(), directory=True)
    _regular(path.lstat(), directory)
    return path


def _unused(path):
    checked_path(path.parent, directory=True)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError('Choose a new destination.')


def _publish(staged, target):
    """Atomically claim the destination, even if another process just created it."""
    _unused(target)
    if os.name == 'nt':
        staged.rename(target)  # On Windows rename refuses existing files and directories.
    elif staged.is_file():
        os.link(staged, target)
    else:
        # POSIX rename can silently replace an empty directory. Use the
        # no-replace variant where available and fail closed elsewhere.
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        old, new = os.fsencode(staged), os.fsencode(target)
        if sys.platform == 'linux' and hasattr(libc, 'renameat2'):
            result = libc.renameat2(-100, old, -100, new, 1)  # AT_FDCWD, RENAME_NOREPLACE
        elif sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
            result = libc.renamex_np(old, new, 4)  # RENAME_EXCL
        else:
            raise OSError(errno.ENOTSUP, 'Atomic restore is unavailable.')
        if result != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))


def _stamp(info):
    _regular(info)
    # Windows fstat returns a different ctime from lstat for the same handle.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@contextmanager
def _read_file(path, stamp):
    with checked_path(path).open('rb') as stream:
        _require(_stamp(os.fstat(stream.fileno())) == stamp)
        yield stream
        _require(_stamp(os.fstat(stream.fileno())) == stamp)
    _require(_stamp(checked_path(path).lstat()) == stamp)


def _register(name, seen):
    _require(isinstance(name, str) and len(name) <= 1024)
    parts = name.split('/')
    _require(len(parts) <= 12)
    key = ()
    for index, part in enumerate(parts):
        label = _segment(part)
        _require(len(part.encode()) <= 255 and not label.startswith('.') and label not in _SECRET_NAMES)
        key += (label,)
        # An implicit parent can recur only with exactly the same spelling.
        directory = index < len(parts) - 1
        if key in seen:
            _require(directory and seen[key] == part)
        seen[key] = part if directory else None
    _require(len(name.encode()) <= 1024)


def _transfer(source, output, size):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        data = source.read(min(remaining, _CHUNK))
        _require(data)
        if output is not None and output.write(data) != len(data):
            raise OSError(errno.EIO, 'Incomplete snapshot write.')
        digest.update(data)
        remaining -= len(data)
    _require(not source.read(1))
    return digest.hexdigest()


def _encode(data):
    try:
        return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                          separators=(',', ':')).encode()
    except (TypeError, ValueError, RecursionError):
        raise InvalidSnapshot('Invalid snapshot metadata.') from None


def _pairs(items):
    obj = dict(items)
    _require(len(obj) == len(items))
    return obj


def _metadata(value, depth=0):
    _require(depth <= 16)
    if isinstance(value, dict):
        for key, child in value.items():
            _require(isinstance(key, str))
            _metadata(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _metadata(child, depth + 1)
    else:
        _require(value is None or type(value) in (str, bool, int) or
                 type(value) is float and math.isfinite(value))


def _manifest(records, metadata):
    _require(isinstance(metadata, dict))
    _metadata(metadata)
    result = dict(format=FORMAT, version=VERSION, created_at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                  files=records, metadata=metadata)
    result['manifest_sha256'] = hashlib.sha256(_encode(result)).hexdigest()
    return result


def _parse_manifest(data, members):
    manifest = json.loads(data.decode('utf-8'), object_pairs_hook=_pairs)
    _require(isinstance(manifest, dict) and set(manifest) == {
        'format', 'version', 'created_at', 'metadata', 'files', 'manifest_sha256'})
    fingerprint = manifest.pop('manifest_sha256')
    _require(fingerprint == hashlib.sha256(_encode(manifest)).hexdigest())
    manifest['manifest_sha256'] = fingerprint
    _require(manifest['format'] == FORMAT and type(manifest['version']) is int and manifest['version'] == VERSION)
    timestamp = manifest['created_at']
    _require(isinstance(timestamp, str) and re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', timestamp))
    datetime.fromisoformat(timestamp[:-1])
    _require(isinstance(manifest['metadata'], dict))
    _metadata(manifest['metadata'])
    records = manifest['files']
    _require(isinstance(records, list) and len(records) == len(members))
    missing = set(members)
    for row in records:
        _require(isinstance(row, dict) and set(row) == {'path', 'size', 'sha256'})
        name = row['path']
        _require(isinstance(name, str) and name in missing and type(row['size']) is int
                 and row['size'] == members[name].file_size and isinstance(row['sha256'], str)
                 and re.fullmatch('[0-9a-f]{64}', row['sha256']))
        missing.remove(name)
    return manifest


def create_archive(destination, files, metadata, *, before_publish=None):
    """Copy the selected regular files to a new private snapshot, or publish nothing."""
    target = _absolute(destination)
    _unused(target)
    _require(0 < len(files) <= MAX_FILES)
    seen, sources, total = {}, {}, 0
    _register(MANIFEST, seen)
    for name, path in files.items():
        _register(name, seen)
        path = checked_path(path)
        stamp = _stamp(path.lstat())
        sources[name] = path, stamp
        total += stamp[2]
        _require(total <= MAX_BYTES)
    records = []
    with tempfile.TemporaryDirectory(dir=target.parent, prefix='.a23-snapshot-') as folder:
        staged = Path(folder) / 'snapshot.zip'
        with staged.open('xb') as stream:
            staged.chmod(0o600)
            try:
                with ZipFile(stream, 'w', compression=ZIP_STORED, allowZip64=False) as archive:
                    for name in sorted(sources):
                        path, stamp = sources[name]
                        with _read_file(path, stamp) as src, archive.open(name, 'w') as out:
                            digest = _transfer(src, out, stamp[2])
                        records.append(dict(path=name, size=stamp[2], sha256=digest))
                    manifest = _manifest(records, metadata)
                    encoded = _encode(manifest)
                    _require(len(encoded) <= MAX_MANIFEST)
                    archive.writestr(MANIFEST, encoded)
            except (LargeZipFile, RuntimeError):
                raise InvalidSnapshot('Snapshot exceeds the supported size.') from None
            _require(stream.tell() <= MAX_BYTES)
            stream.flush()
            os.fsync(stream.fileno())
        staged_id = _stamp(staged.lstat())
        if before_publish is not None:
            before_publish()
        for path, stamp in sources.values():
            _require(_stamp(checked_path(path).lstat()) == stamp)
        _require(_stamp(checked_path(staged).lstat()) == staged_id)
        _publish(staged, target)
    return manifest


# A23 v1 writes one ordinary ZIP with no comments, ZIP64, extra records or
# decompression. Bound the directory before ZipFile allocates its member objects.
_END = struct.Struct('<4s4H2IH')
_LOCAL = struct.Struct('<4s5H3I2H')


def _directory(stream, size):
    _require(_END.size + 20 <= size <= MAX_BYTES)
    stream.seek(size - _END.size - 20)
    _require(stream.read(20)[:4] != b'PK\x06\x07')  # ZIP64 locator
    signature, disk, first, count, entries, length, offset, comment = _END.unpack(stream.read(_END.size))
    _require(signature == b'PK\x05\x06' and disk == first == comment == 0 and 1 < count == entries <= MAX_FILES + 1
             and offset + length + _END.size == size and length <= MAX_MANIFEST + 46 * count)
    # Count variable-length records rather than trusting an understated count.
    stream.seek(offset)
    for _ in range(count):
        header = stream.read(46)
        _require(header[:4] == b'PK\x01\x02')
        name_size, extra, note = struct.unpack_from('<HHH', header, 28)
        _require(0 < name_size <= 1024 and extra == note == 0)
        stream.seek(name_size, os.SEEK_CUR)
    _require(stream.tell() == offset + length)
    return offset


def _members(archive, stream, offset):
    seen, members, position = {}, {}, 0
    for entry in archive.infolist():
        name = entry.filename
        _register(name, seen)
        _require(entry.orig_filename == name and entry.volume == 0 and not (entry.flag_bits & ~0x800)
                 and entry.compress_type == ZIP_STORED and entry.file_size == entry.compress_size
                 and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG)
                 and not entry.external_attr & (stat.FILE_ATTRIBUTE_REPARSE_POINT | 0x10 | 0x40))
        _require(entry.header_offset == position)
        stream.seek(position)
        signature, _, flags, method, _, _, crc, compressed, size, n, extra = _LOCAL.unpack(stream.read(_LOCAL.size))
        _require(signature == b'PK\x03\x04' and flags == entry.flag_bits and method == ZIP_STORED
                 and crc == entry.CRC and compressed == size == entry.file_size and extra == 0
                 and n <= 1024 and stream.read(n) == name.encode())
        position += _LOCAL.size + n + size
        _require(position <= offset)
        members[name] = entry
    _require(position == offset and MANIFEST in members and members[MANIFEST].file_size <= MAX_MANIFEST)
    return members


def _verify(archive, manifest, stage=None):
    for row in manifest['files']:
        with archive.open(row['path']) as src:
            if stage is None:
                digest = _transfer(src, None, row['size'])
            else:
                path = stage / row['path']
                path.parent.mkdir(parents=True, exist_ok=True)
                checked_path(path.parent, directory=True)
                with path.open('x+b') as out:
                    shutil.copyfileobj(src, out, _CHUNK)
                    out.flush()
                    os.fsync(out.fileno())
                    # Verify what reached the staged file, even after a short
                    # write or a damaged copy that happened to retain its size.
                    out.seek(0)
                    digest = _transfer(out, None, row['size'])
        _require(digest == row['sha256'])


def _space(parent, records):
    # The stage is renamed on this volume. No second copy of the payload is
    # needed. Allow for common allocation units and directory metadata. This
    # is an estimate, not a reservation against concurrent writes or quotas.
    block = 4096
    payload = sum(row['size'] for row in records)
    required = sum(max(1, (row['size'] + block - 1) // block) * block for row in records) + (1 << 20)
    free = shutil.disk_usage(parent).free
    return dict(payload_bytes=payload, required_bytes=required, free_bytes=free, enough_space=free >= required)


@contextmanager
def verified_restore(source, destination):
    """Share all archive checks between the read-only preview and actual restore."""
    target = _absolute(destination)
    _unused(target)
    path = checked_path(source)
    stamp = _stamp(path.lstat())
    with _read_file(path, stamp) as stream, ExitStack() as readers:
        try:
            offset = _directory(stream, stamp[2])
            archive = readers.enter_context(ZipFile(stream))
            members = _members(archive, stream, offset)
            manifest = _parse_manifest(archive.read(members.pop(MANIFEST)), members)
            _verify(archive, manifest)
        except InvalidSnapshot:
            raise
        except (BadZipFile, LargeZipFile, struct.error, ValueError, RecursionError, NotImplementedError):
            raise InvalidSnapshot('Invalid or damaged snapshot.') from None
        _unused(target)
        try:
            yield archive, manifest, _space(target.parent, manifest['files'])
        except (BadZipFile, LargeZipFile):
            raise InvalidSnapshot('Invalid or damaged snapshot.') from None


_STAGE_PREFIX = '.a23-restore-'
_LEASE = '.a23-restore.lock'


def _stage_marker(folder, target, manifest):
    """Bind the private directory to one destination and verified snapshot, without recording paths."""
    info = checked_path(folder, directory=True).lstat()
    record = [folder.name, info.st_dev, info.st_ino, target.as_posix(), manifest['manifest_sha256']]
    return b'A23 restore v1\n' + hashlib.sha256(_encode(record)).hexdigest().encode('ascii')


def _lock(stream):
    """Hold an exclusive, non-blocking OS lock until the handle closes, including a process crash."""
    if os.name == 'nt':
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def _restore_stage(target, manifest):
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=_STAGE_PREFIX) as name:
        folder = Path(name)
        token = _stage_marker(folder, target, manifest)
        with (folder / _LEASE).open('xb') as stream:
            _lock(stream)
            # No payload is written until the marker is on disk. A normal
            # exception rolls back through TemporaryDirectory immediately.
            stream.write(token)
            stream.flush()
            os.fsync(stream.fileno())
            stage = folder / 'data'
            stage.mkdir(mode=0o700)
            yield stage


def _staged_paths(folder, archive, manifest, empty_dirs):
    """Accept only a subset of known paths, including an interrupted last write."""
    stage = folder / 'data'
    records = {stage / entry['path']: entry for entry in manifest['files']}
    directories = {stage, *(stage / name for name in empty_dirs)}
    for path in (*records, *directories):
        _require(path.is_relative_to(stage) and '..' not in path.parts)
        while path.parent != folder:
            path = path.parent
            directories.add(path)
    files, folders = [], []

    def visit(directory):
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if path == folder / _LEASE:
                    continue
                info = path.lstat()
                if path in directories:
                    _regular(info, directory=True)
                    visit(path)
                    folders.append((path, info))
                else:
                    _require(path in records and info.st_size <= records[path]['size'])
                    # A user may have replaced a partially written file. Only
                    # remove an exact prefix of the verified original bytes.
                    stamp = _stamp(info)
                    with _read_file(path, stamp) as actual, archive.open(records[path]['path']) as expected:
                        while chunk := actual.read(_CHUNK):
                            _require(chunk == expected.read(len(chunk)))
                    files.append((path, stamp))

    visit(folder)
    return files, folders


def _discard_interrupted(folder, target, archive, manifest, empty_dirs):
    """Never use the directory prefix alone as authority to remove a tree."""
    token = _stage_marker(folder, target, manifest)
    marker = checked_path(folder / _LEASE)
    stamp = _stamp(marker.lstat())
    _require(folder.lstat().st_ino and stamp[1] and stamp[2] == len(token))
    with marker.open('r+b') as stream:
        _lock(stream)
        _require(_stamp(os.fstat(stream.fileno())) == stamp and stream.read(len(token) + 1) == token)
        files, dirs = _staged_paths(folder, archive, manifest, empty_dirs)
        _require(_stage_marker(folder, target, manifest) == token and _stamp(marker.lstat()) == stamp)
        for path, original in files:
            _require(_stamp(checked_path(path).lstat()) == original)
            path.unlink()
        for path, original in dirs:
            _require(os.path.samestat(checked_path(path, directory=True).lstat(), original))
            path.rmdir()
    _require(_stamp(checked_path(marker).lstat()) == stamp)
    marker.unlink()
    folder.rmdir()


def _reclaim(target, archive, manifest, empty_dirs):
    count = 0
    with os.scandir(target.parent) as entries:
        for entry in entries:
            if not entry.name.startswith(_STAGE_PREFIX):
                continue
            try:
                _discard_interrupted(Path(entry.path), target, archive, manifest, empty_dirs)
            except (InvalidSnapshot, OSError):
                # Foreign, changed, inaccessible or still locked by a live
                # restore. Never force deletion or change file permissions.
                continue
            count += 1
    return count


def restore_archive(source, destination, prepare, *, empty_dirs=(), on_reclaimed=None):
    """Verify, measure and only then allocate a private stage on the destination disk."""
    target = _absolute(destination)
    with ExitStack() as cleanup:
        with verified_restore(source, target) as (archive, manifest, space):
            reclaimed = _reclaim(target, archive, manifest, empty_dirs)
            if reclaimed:
                if on_reclaimed:
                    on_reclaimed(reclaimed)
                space = _space(target.parent, manifest['files'])
            if not space['enough_space']:
                raise InsufficientSpace(space)
            stage = cleanup.enter_context(_restore_stage(target, manifest))
            _verify(archive, manifest, stage)
        # The reader has rechecked the source file identity and closed the ZIP.
        prepare(stage, manifest['metadata'])
        checked_path(stage, directory=True)
        _publish(stage, target)
    return manifest
