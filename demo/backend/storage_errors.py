"""Classify local storage failures without exposing SQL, paths or exception text."""
import errno
import sqlite3


FULL = 'Not enough disk space. Free some space and try again.'
READ_ONLY = 'The file or database is read-only or access was denied. Check write permissions and try again.'
BUSY = 'The file or database is in use. Close other applications using it and try again.'
UNAVAILABLE = 'Could not access local storage. Check the data folder and try again.'

_MESSAGES = {
    FULL: (507, '磁盘空间不足，请释放空间后重试。'),
    READ_ONLY: (503, '文件或数据库为只读，或访问被拒绝。请检查写入权限后重试。'),
    BUSY: (423, '文件或数据库正在使用中。请关闭占用它的其他程序后重试。'),
    UNAVAILABLE: (503, '无法访问本地存储，请检查数据目录后重试。'),
}


def _reason(exc):
    if isinstance(exc, OSError):
        winerror = getattr(exc, 'winerror', None)
        if winerror in (32, 33, 1224) or exc.errno in (errno.EBUSY, errno.ETXTBSY):
            return BUSY
        if winerror in (39, 112, 1295) or exc.errno in (errno.ENOSPC, getattr(errno, 'EDQUOT', -1)):
            return FULL
        if isinstance(exc, PermissionError) or winerror in (5, 19) or exc.errno == errno.EROFS:
            return READ_ONLY
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, 'sqlite_errorcode', 0) & 0xff
        message = str(exc).lower()
        if code == sqlite3.SQLITE_FULL or 'database or disk is full' in message:
            return FULL
        if code in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM) or 'readonly database' in message:
            return READ_ONLY
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or 'database is locked' in message:
            return BUSY
        if code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR) or 'unable to open database file' in message:
            return UNAVAILABLE
    return None


def _message(exc):
    """Unwrap driver errors and sanitized application exceptions, including from None."""
    seen = set()
    while isinstance(exc, BaseException) and id(exc) not in seen:
        seen.add(id(exc))
        if message := _reason(exc):
            return message
        exc = getattr(exc, 'orig', None) or exc.__cause__ or exc.__context__
    return None


def storage_error(exc):
    """Return a public HTTP error, or None so the caller can keep its usual fallback."""
    from fastapi import HTTPException

    if message := _message(exc):
        return HTTPException(_MESSAGES[message][0], message)
    return None


def console_message(exc):
    """Startup and recovery can run before the web interface is available."""
    if message := _message(exc):
        return f'{message} {_MESSAGES[message][1]}'
    return None
