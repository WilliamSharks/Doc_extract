"""Offline application data snapshots. No application import or credential loading."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

from backend import snapshot_archive as archive
from backend.sqlite_recovery import copy_database
from backend.storage_errors import console_message


_DB = 'A23_data.db'
_CONFIG = 'configuration.json'
_LEARNING = 'learning_data/settings.json'
_EMPTY_DIRS = ('test_files', 'learning_data/originals', 'learning_data/targets', 'learning_data/samples')
_METADATA = {'application': 'Smart Document Extraction', 'layout': 1}
_HISTORY = {'.xlsx', '.docx', '.pdf', '.txt', '.md', '.csv', '.json', '.html', '.htm', '.doc'}
# Only numeric operational settings may be inventoried. Never copy .env, model
# configuration, URLs, paths, access tokens, provider names or browser state.
_NUMERIC = frozenset('''
A23_MAX_UPLOAD_BYTES A23_MAX_JSON_BYTES A23_MAX_BATCH_FILES A23_MAX_CONCURRENT_TASKS
A23_MODEL_MAX_CONCURRENCY A23_MODEL_MIN_INTERVAL_MS A23_MODEL_MAX_RETRIES
A23_DAILY_REQUEST_BUDGET A23_DAILY_TOKEN_BUDGET A23_BUDGET_WARNING_PERCENT
A23_USAGE_RETENTION_DAYS A23_TASK_TIMEOUT_SECONDS A23_BATCH_HISTORY_LIMIT
A23_STORAGE_RETENTION_DAYS A23_TEMP_RETENTION_HOURS A23_SQLITE_TIMEOUT
A23_REVISION_MAX_CHANGES A23_REVISION_HISTORY_LIMIT A23_RESULT_PAGE_SIZE
A23_QUALITY_PAGE_SIZE A23_QUALITY_CACHE_MIB A23_DUPLICATE_EXPORT_MAX_ROWS
A23_DUPLICATE_RETENTION_DAYS A23_DRAFT_RETENTION_DAYS A23_DRAFT_CAPACITY_KIB
'''.split())
_SETTING = re.compile(r'[0-9]{1,16}(?:\.[0-9]{1,9})?')
_FLAGS = {'enabled', 'verified_only', 'require_evidence_review'}
_LIMITS = {'top_k': (1, 5), 'max_prompt_chars': (3000, 30000), 'min_score': (0, 1)}
_TABLES = set('''parse_tasks result_revisions result_revision_history revision_finance_rules duplicate_reviews duplicate_decisions
parse_task_owners parse_task_metrics task_model_usage daily_model_usage daily_model_breakdown
parse_batches batch_results storage_cleanup_audit sqlite_sequence sqlite_stat1 sqlite_stat4'''.split())
# Fail closed on recognizable credentials accidentally pasted into text or
# persisted in a legacy database. Uploaded business documents remain private.
_SECRET = re.compile(
    rb'(?i)(?:\bsk-[a-z0-9_-]{12,}|\bbearer[ \t]{1,8}[a-z0-9._-]{8,}|'
    rb'(?:api[ _-]?(?:key|token)|(?:access|refresh)[ _-]?token|client[ _-]?secret|password)'
    rb"""[\\"']{0,2}\s{0,8}[:=]\s{0,8}[\\"']{0,2}[^\s,"'\\}]{4,})""")
_BUSY = 'Data changed or a task is active. Stop the service and retry. 数据有变动或任务尚未结束，请停服后重试。'
_UNSAFE = 'Snapshot contents are invalid or unsafe. 快照内容无效或不安全。'
_DAMAGED_DB = ('The SQLite database in the snapshot is invalid or damaged. Try another verified backup. '
               '快照中的 SQLite 数据库无效或已损坏，请改用其他已验证的备份。')
_SECRET_FOUND = 'Possible credential in stored data. Remove it before backup. 存储数据中疑似包含凭据，请移除后再备份。'


class SnapshotError(ValueError):
    pass


def _require(condition):
    if not condition:
        raise SnapshotError(_UNSAFE)


def _json(stream, maximum=1024 * 1024):
    raw = stream.read(maximum + 1)
    _require(len(raw) <= maximum)
    obj = json.loads(raw.decode('utf-8-sig'))
    _require(isinstance(obj, dict))
    return obj


def _scan_secrets(stream):
    tail = b''
    while chunk := stream.read(1024 * 1024):
        data = tail + chunk
        if _SECRET.search(data):
            raise SnapshotError(_SECRET_FOUND)
        tail = data[-128:]


def _settings(data):
    result = {}
    for key in _FLAGS & data.keys():
        _require(type(data[key]) is bool)
        result[key] = data[key]
    for key in _LIMITS.keys() & data.keys():
        value = data[key]
        low, high = _LIMITS[key]
        _require((type(value) is int or (key == 'min_score' and type(value) is float)) and low <= value <= high)
        result[key] = value
    return result


def _configuration(path):
    settings = {}
    if path:
        _require(path.stat().st_size <= 1024 * 1024)
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            name, _, raw = line.partition('=')
            value = raw.split('#', 1)[0].strip().strip('"\'')
            if name.strip() in _NUMERIC and _SETTING.fullmatch(value):
                settings[name.strip()] = value
    return settings


def _history_name(name):
    key = name.casefold()
    return (Path(name).suffix.casefold() in _HISTORY and not key.startswith(('.', 'batch_template_', 'template_', 'temp_'))
            and not key.endswith(('_raw_llm.txt', 'a23_llm_config.local.json', 'credentials.json', 'secrets.json'))
            and '/' not in name and '\\' not in name and ':' not in name and name.strip() == name)


def _member(name):
    parts = name.split('/')
    if name in (_DB, _CONFIG, _LEARNING):
        return True
    if len(parts) == 2:
        return ((parts[0] == 'test_files' and _history_name(parts[1])) or
                (parts[0] == 'batch_summaries' and re.fullmatch(r'[a-zA-Z0-9_-]{1,128}\.json', parts[1])))
    if len(parts) != 3 or parts[0] != 'learning_data':
        return False
    if parts[1] == 'samples':
        return re.fullmatch(r'[a-zA-Z0-9_-]{1,128}\.json', parts[2])
    return parts[1] in ('originals', 'targets') and _history_name(parts[2])


def _stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _inventory(root, history):
    """Use fixed directory depths. Do not follow links or collect debug/temp files."""
    found = {}
    for name in ('.env', _LEARNING):
        path = root / name
        if os.path.lexists(path):
            found[name] = archive.checked_path(path)
    for folder in ('test_files', 'batch_summaries', 'learning_data/samples',
                   'learning_data/originals', 'learning_data/targets'):
        directory = history if folder == 'test_files' else root / folder
        if not os.path.lexists(directory):
            continue
        for path in archive.checked_path(directory, directory=True).iterdir():
            key = folder + '/' + path.name
            if _member(key):
                found[key] = archive.checked_path(path)
                _require(len(found) <= 20_000)
    return found, {name: _stamp(path) for name, path in found.items()}


def _check_library(files, open_member):
    for name in files:
        if not name.startswith('learning_data/samples/'):
            continue
        with open_member(name) as stream:
            record = _json(stream, 64 * 1024 * 1024)
        sid = Path(name).stem
        _require(record.get('sample_id') == sid)
        for key, directory in (('source', 'originals'), ('target_file', 'targets')):
            item = record.get(key, {})
            _require(isinstance(item, dict))
            ref = item.get('stored_file')
            if not ref:  # Older text-only samples have no file reference.
                continue
            _require(isinstance(ref, str) and ref.startswith(f'learning_data/{directory}/{sid}_') and ref in files)
            if item.get('sha256'):
                with open_member(ref) as stream:
                    _require(hashlib.file_digest(stream, 'sha256').hexdigest() == item['sha256'])


def _check_finance(db):
    from fastapi import HTTPException
    from backend import quality_rules

    # A rule snapshot must belong to a task's head or one retained prior version.
    rows = db.execute("""
        SELECT f.task_id, f.version, f.rules_json, f.sha256, t.task_id, r.version, h.version
          FROM revision_finance_rules AS f
          LEFT JOIN parse_tasks AS t ON t.task_id=f.task_id
          LEFT JOIN result_revisions AS r ON r.task_id=f.task_id
          LEFT JOIN result_revision_history AS h ON h.task_id=f.task_id AND h.version=f.version
    """)
    # A traceback can retain an unfinished cursor and lock the staging DB on Windows.
    with closing(rows):
        for task_id, version, raw, digest, owner, head, retained in rows:
            if (not isinstance(task_id, str) or owner is None or type(head) is not int
                    or type(version) is not int or not 0 < version <= head or (version != head and retained is None)):
                raise SnapshotError(_DAMAGED_DB)
            try:
                quality_rules.load_finance_snapshot(task_id, version, raw, digest)
            except HTTPException:
                raise SnapshotError(_DAMAGED_DB) from None


def _check_database(path, *, history=None, root=None):
    """Validate on the private copy. Only the producer rewrites source paths."""
    uri = path.as_uri() + ('?mode=rw' if history else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute('PRAGMA trusted_schema=OFF')
        schema = db.execute("SELECT name, type, sql FROM sqlite_schema WHERE type != 'index'").fetchall()
        _require(all(kind == 'table' and name in _TABLES and isinstance(sql, str) and 'VIRTUAL TABLE' not in sql.upper()
                     for name, kind, sql in schema))
        tables = {row[0] for row in schema}
        _require('parse_tasks' in tables)
        if 'revision_finance_rules' in tables:
            _check_finance(db)
        if db.execute("SELECT 1 FROM parse_tasks WHERE status IN ('queued','processing') LIMIT 1").fetchone() or (
                'parse_task_owners' in tables and db.execute('SELECT 1 FROM parse_task_owners LIMIT 1').fetchone()):
            raise SnapshotError(_BUSY)
        for task, raw in db.execute("SELECT task_id, file_path FROM parse_tasks WHERE coalesce(file_path,'') != ''"):
            _require(isinstance(raw, str))
            stored = Path(raw)
            _require(_history_name(stored.name))
            if history:
                # Early stores also used project-relative paths such as
                # files/one.xlsx. Only accept that alias for the exact
                # configured directory. Never resolve a path from the DB.
                declared = not stored.anchor and root is not None and root / stored.parent == history
                _require(stored.parent in (Path('.'), Path('test_files'), history) or declared)
                db.execute('UPDATE parse_tasks SET file_path=? WHERE task_id=?', ('test_files/' + stored.name, task))
            else:
                _require(raw == 'test_files/' + stored.name)
        if history:
            db.commit()
            db.execute('VACUUM')  # Discard free pages, old absolute paths and deleted records.
        if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            raise SnapshotError(_DAMAGED_DB)


def create_snapshot(root, destination, *, database=None, history=None):
    root = archive.checked_path(root, directory=True)
    destination = Path(destination).absolute()
    parent = archive.checked_path(destination.parent, directory=True)
    db = archive.checked_path(database or root / _DB)
    history = archive.checked_path(history, directory=True) if history is not None else root / 'test_files'
    _require(not destination.name.casefold().endswith(('-wal', '-shm', '-journal')))
    _require(history != root and not root.is_relative_to(history))
    _require(not any(destination.is_relative_to(folder) for folder in
                     (history, root / 'learning_data', root / 'batch_summaries')))
    if os.path.lexists(root / 'learning_data'):
        archive.checked_path(root / 'learning_data', directory=True)
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = Path(str(db) + suffix)
        if os.path.lexists(sidecar):
            archive.checked_path(sidecar)
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as monitor, \
            tempfile.TemporaryDirectory(dir=parent, prefix='.a23-snapshot-') as scratch:
        stage = Path(scratch)
        def version():
            return monitor.execute('PRAGMA data_version').fetchone()[0], _stamp(db)
        original = version()
        files, stamps = _inventory(root, history)
        copy_database(db, stage / _DB)
        _check_database(stage / _DB, history=history, root=root)
        _check_library(files, lambda name: files[name].open('rb'))
        config = _configuration(files.pop('.env', None))
        (stage / _CONFIG).write_text(json.dumps(config, sort_keys=True), encoding='utf-8')
        if _LEARNING in files:
            with files[_LEARNING].open('rb') as stream:
                settings = _settings(_json(stream))
            files[_LEARNING] = stage / 'settings.json'
            files[_LEARNING].write_text(json.dumps(settings, sort_keys=True), encoding='utf-8')
        files.update({_DB: stage / _DB, _CONFIG: stage / _CONFIG})
        for name, path in files.items():
            if _SECRET.search(name.encode('utf-8')):
                raise SnapshotError(_SECRET_FOUND)
            with path.open('rb') as stream:
                _scan_secrets(stream)

        def stable():
            if stamps != _inventory(root, history)[1] or original != version():
                raise SnapshotError(_BUSY)

        return archive.create_archive(destination, files, _METADATA, before_publish=stable)


def _check_payload(metadata, files, open_member):
    """Validate application layout, settings and references from ZIP or staged files."""
    _require(metadata == _METADATA and type(metadata.get('layout')) is int)
    _require({_DB, _CONFIG}.issubset(files) and all(_member(name) for name in files))
    with open_member(_DB) as stream:
        header = stream.read(100)
        if len(header) != 100 or not header.startswith(b'SQLite format 3\x00'):
            raise SnapshotError(_DAMAGED_DB)
    with open_member(_CONFIG) as stream:
        config = _json(stream)
    _require(all(k in _NUMERIC and isinstance(v, str) and _SETTING.fullmatch(v) for k, v in config.items()))
    if _LEARNING in files:
        with open_member(_LEARNING) as stream:
            settings = _json(stream)
        _require(settings == _settings(settings))
    for name in files:
        _require(not _SECRET.search(name.encode('utf-8')))
        with open_member(name) as stream:
            _scan_secrets(stream)
    _check_library(files, open_member)


def _prepare(stage, metadata):
    files = {p.relative_to(stage).as_posix(): p for p in stage.rglob('*') if p.is_file()}
    _check_payload(metadata, files, lambda name: files[name].open('rb'))
    try:
        _check_database(files[_DB])
    except sqlite3.DatabaseError as exc:
        if console_message(exc):
            raise  # Preserve actionable disk, permissions and lock diagnostics.
        raise SnapshotError(_DAMAGED_DB) from None
    for folder in _EMPTY_DIRS:
        (stage / folder).mkdir(parents=True, exist_ok=True)


def restore_snapshot(source, destination, *, dry_run=False, on_reclaimed=None):
    """Preview never creates a directory or deserializes a whole database into RAM."""
    if not dry_run:
        return archive.restore_archive(source, destination, _prepare, empty_dirs=_EMPTY_DIRS, on_reclaimed=on_reclaimed)
    with archive.verified_restore(source, destination) as (bundle, manifest, space):
        files = {row['path']: row['size'] for row in manifest['files']}
        _check_payload(manifest['metadata'], files, bundle.open)
        # Paths and business file names may themselves contain private data.
        categories = {_DB: 'database', _CONFIG: 'configuration', 'test_files': 'history',
                      'learning_data': 'learning', 'batch_summaries': 'batch_summaries'}
        groups = {key: dict(count=0, bytes=0) for key in categories.values()}
        for name, size in files.items():
            group = groups[categories[name.partition('/')[0]]]
            group['count'] += 1
            group['bytes'] += size
        return dict(dry_run=True, format=manifest['format'], version=manifest['version'],
                    layout=manifest['metadata']['layout'], created_at=manifest['created_at'],
                    manifest_sha256=manifest['manifest_sha256'], file_count=len(files), groups=groups,
                    sqlite_integrity_check='deferred', **space)


def main():
    parser = argparse.ArgumentParser(description='Create or restore an offline data snapshot. 本地数据快照备份与恢复。')
    commands = parser.add_subparsers(required=True, dest='action')
    create = commands.add_parser('create')
    create.add_argument('root')
    create.add_argument('archive')
    create.add_argument('--database')
    create.add_argument('--history')
    restore = commands.add_parser('restore')
    restore.add_argument('archive')
    restore.add_argument('destination')
    restore.add_argument('--dry-run', action='store_true',
                         help='Verify the archive and estimate disk space without writing. 只读校验快照并估算磁盘空间。')
    args = parser.parse_args()
    try:
        if args.action == 'create':
            manifest = create_snapshot(args.root, args.archive, database=args.database, history=args.history)
        else:
            def report_recovery(count):
                print(f'Cleaned {count} interrupted restore stage(s). 已清理 {count} 个中断恢复的暂存目录。')

            manifest = restore_snapshot(args.archive, args.destination, dry_run=args.dry_run,
                                        on_reclaimed=report_recovery)
            if args.dry_run:
                manifest['note'] = ('No files written. SQLite integrity is checked during restore. '
                                    '未写入文件。正式恢复时检查 SQLite 完整性。')
                print(json.dumps(manifest, ensure_ascii=False, indent=2))
                if not manifest['enough_space']:
                    raise archive.InsufficientSpace(manifest)
                return 0
    except FileExistsError:
        message = 'Destination exists. Choose a new name. 目标已存在，请使用新名称。'
    except archive.InsufficientSpace as exc:
        message = (f'Not enough disk space. Need {exc.required} bytes, available {exc.free} bytes. '
                   f'目标磁盘空间不足，需要 {exc.required} 字节，可用 {exc.free} 字节。')
    except archive.InvalidSnapshot:
        message = ('Unsafe path or invalid snapshot. Verify the archive and destination. '
                   '路径不安全或快照校验失败，请检查归档和目标位置。')
    except SnapshotError as exc:
        message = str(exc)
    except (OSError, sqlite3.Error, ValueError, RecursionError, OverflowError) as exc:
        message = console_message(exc) or 'Snapshot failed. Check integrity, paths and permissions. 快照失败，请检查完整性、路径及权限。'
    else:
        print(f"Snapshot verified. 快照校验通过。 {len(manifest['files'])} files")
        return 0
    print(message, file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
