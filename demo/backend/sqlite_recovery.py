"""Offline SQLite backup or restore to a NEW file. Never import the application here."""
import argparse
from contextlib import closing
import errno
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile

from backend.storage_errors import console_message


def _check_destination(path):
    # A leftover hot journal or WAL must never be applied to a different main file.
    for suffix in ('', '-wal', '-shm', '-journal'):
        try:
            Path(str(path) + suffix).lstat()
        except FileNotFoundError:
            continue
        raise FileExistsError


def _progress(status, remaining, total):
    # Connection.backup otherwise retries these conditions indefinitely.
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise BlockingIOError(errno.EBUSY, 'SQLite busy')


def _copy(source, output):
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original, \
            closing(sqlite3.connect(output)) as copy:
        # Pin one committed view, including frames not checkpointed from the WAL.
        original.execute('BEGIN')
        if not original.execute('PRAGMA page_count').fetchone()[0]:
            raise ValueError
        copy.execute('PRAGMA synchronous=FULL')
        original.backup(copy, pages=256, progress=_progress)
        if (copy.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',)
                or copy.execute('PRAGMA integrity_check').fetchone() != ('ok',)):
            raise ValueError


def copy_database(source, destination):
    """Validate the staged image before publishing it without clobbering another file."""
    source, destination = Path(source).absolute(), Path(destination).absolute()
    for path in (source, destination):
        # A nonexistent destination might itself be a live database's sidecar.
        if (str(path).startswith(('\\\\', '//')) or path.name.rstrip(' .').lower().endswith(('-wal', '-shm', '-journal'))
                or (os.name == 'nt' and ':' in path.name)):
            raise ValueError
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size < 100
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError
    _check_destination(destination)
    with tempfile.TemporaryDirectory(prefix='.a23-recovery-', dir=destination.parent) as temp:
        output = Path(temp) / 'copy.db'
        _copy(source, output)
        output.chmod(0o600)
        _check_destination(destination)
        # Windows rename fails on an existing target. POSIX rename would replace
        # it, so create a hard link on the same volume then drop the staging name.
        if os.name == 'nt':
            output.rename(destination)
        else:
            os.link(output, destination)


def main():
    parser = argparse.ArgumentParser(description='Copy a SQLite database to a new file. 备份或恢复到全新文件。')
    parser.add_argument('source')
    parser.add_argument('destination')
    args = parser.parse_args()
    try:
        copy_database(args.source, args.destination)
    except FileExistsError:
        message = ('Destination or SQLite companion file already exists. Choose a new name. '
                   '目标或 SQLite 伴随文件已存在，请使用新文件名。')
    except FileNotFoundError:
        message = 'Source file or destination folder missing. 源文件或目标目录不存在。'
    except (OSError, sqlite3.Error, ValueError) as exc:
        message = console_message(exc) or ('Copy failed. Check the source database and destination folder. '
                                           '复制失败，请检查源数据库和目标目录。')
    else:
        print('SQLite copy verified. SQLite 副本已通过完整性检查。')
        return 0
    print(message, file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
