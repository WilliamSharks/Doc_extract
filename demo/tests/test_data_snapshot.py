"""Offline snapshot round trip through an isolated, newly started application."""
from contextlib import closing, redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests.isolated_runtime import TEST_ROOT, offline_network
from backend import data_snapshot as snapshots, database, finance, result_quality, result_revisions, snapshot_archive
from backend.learning.service import LearningService


_CRASH = """
import os
import sys
from backend import data_snapshot, snapshot_archive

copy = snapshot_archive.shutil.copyfileobj
def interrupted(src, out, size):
    if out.name.endswith('.txt'):
        out.write(src.read(2))
        out.flush()
        os.fsync(out.fileno())
        os._exit(71)  # No Python cleanup, lease must be released by the OS.
    copy(src, out, size)

snapshot_archive.shutil.copyfileobj = interrupted
data_snapshot.restore_snapshot(*sys.argv[1:])
"""


_PROBE = """
from pathlib import Path
import main
from backend.database import engine
from backend.file_storage import stored_history_path
from fastapi.testclient import TestClient

with TestClient(main.app) as client:
    assert client.get('/health').json()['status'] == 'healthy'
    token = Path('.a23_token').read_text().strip()
    assert len(token) >= 32
    client.headers['Authorization'] = 'Bearer ' + token
    assert client.get('/llm/config/status').json()['exists'] is False
    assert client.get('/learning/settings').json()['enabled'] is True
    samples = client.get('/learning/samples').json()['items']
    assert len(samples) == 1 and samples[0]['name'] == 'Training'
    response = client.get('/export/json', params={'task_id':'1234abcd'})
    assert response.json()['rows'] == [{'Amount': 20}], response.status_code
    with engine.connect() as conn:
        source = conn.exec_driver_sql('SELECT file_path FROM parse_tasks').scalar_one()
        assert stored_history_path(source).read_bytes() == b'Amount: 20'
        assert conn.exec_driver_sql('PRAGMA integrity_check').scalar_one() == 'ok'
engine.dispose()
"""


_UPGRADE_PROBE = """
from pathlib import Path
import main
from backend.database import engine
from fastapi.testclient import TestClient

with TestClient(main.app) as client:
    assert client.get('/health').json()['status'] == 'healthy'
    client.headers['Authorization'] = 'Bearer ' + Path('.a23_token').read_text().strip()
    result = client.get('/export/json', params={'task_id':'one'}).raise_for_status().json()
    assert result['rows'] == [{'收入':0, 'flag':False}], result
engine.dispose()
"""


class DataSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='快照 # ', dir=TEST_ROOT)))
        self.root = self.base / 'source'
        self.history = self.root / 'test_files'
        self.history.mkdir(parents=True)
        self.original = self.history / '1234abcd_付款记录 #1.txt'
        self.original.write_bytes(b'Amount: 20')
        self.archive = self.base / 'snapshot.zip'
        self.restored = self.base / 'new'
        self.db = self.root / 'A23_data.db'
        engine = create_engine('sqlite:///' + self.db.as_posix())
        try:
            database.initialize_schema(engine)
        finally:
            engine.dispose()
        self.writer = self.enterContext(closing(sqlite3.connect(self.db)))
        self.writer.execute('PRAGMA journal_mode=WAL')
        self.writer.execute('PRAGMA wal_autocheckpoint=0')
        result = dict(mode='rows', columns=['Amount'], rows=[{'Amount': 20}])
        self.writer.execute('INSERT INTO parse_tasks (task_id,file_name,file_path,status,result_json) VALUES (?,?,?,?,?)',
                            ('1234abcd', '付款记录 #1.txt', str(self.original), 'parsed', json.dumps(result)))
        self.writer.commit()

    def create(self):
        return snapshots.create_snapshot(self.root, self.archive)

    def cli(self, *args, cwd=None, returncode=0):
        env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE') if key in os.environ}
        env.update({k: str(self.base) for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE')})
        env.update(PYTHON_DOTENV_DISABLED='1', PYTHONUTF8='1')
        output = subprocess.run([sys.executable, '-B', '-W', 'default', *args], timeout=60,
                                capture_output=True, encoding='utf-8', env=env,
                                cwd=cwd or Path(__file__).resolve().parents[1])
        self.assertEqual((output.returncode, output.stderr), (returncode, ''), output.stderr)
        return output.stdout

    def start_restored(self, directory, probe):
        # Copy only today's application sources into the restored data root.
        app = Path(__file__).resolve().parents[1]
        for item in (app / 'main.py', app / 'llm_gateway.py', app / 'demo.html', *(app / 'backend').rglob('*.py')):
            target = directory / item.relative_to(app)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, target)
        self.cli('-c', probe, cwd=directory)

    def test_committed_wal_learning_and_allowlisted_settings_restore_into_a_cold_app(self):
        ref = self.base / 'reference.csv'
        ref.write_bytes(b'Amount\n20\n')
        library = LearningService(self.root)
        library.create_sample_from_paths(self.original, ref, sample_name='Training')
        library.settings_path.write_text('{"enabled":true,"api_key":"private-sentinel"}')
        (self.root / '.env').write_text('A23_MAX_BATCH_FILES=10\nOPENAI_API_KEY=private-sentinel\n'
                                        'A23_DATABASE_URL=private-sentinel\nA23_MODEL_MAX_RETRIES=private-sentinel')
        for prefix in (self.root, self.history):
            for name in ('.a23_token', 'A23_llm_config.local.json', 'credentials.json', 'sample_raw_llm.txt'):
                (prefix / name).write_text('private-sentinel')
        self.writer.execute("INSERT INTO parse_tasks(task_id,status) VALUES ('draft','processing')")
        self.cli('-m', 'backend.data_snapshot', 'create', self.root, self.archive)
        self.writer.rollback()
        with ZipFile(self.archive) as archive:
            inventory = json.loads(archive.read('manifest.json'))
            self.assertEqual(inventory['version'], 1)
            self.assertEqual(json.loads(archive.read('configuration.json')), {'A23_MAX_BATCH_FILES': '10'})
            for member in archive.namelist():
                self.assertNotIn(b'private-sentinel', archive.read(member))
        preview = json.loads(self.cli('-m', 'backend.data_snapshot', 'restore', self.archive, self.restored, '--dry-run'))
        self.assertTrue(preview['dry_run'])
        self.assertTrue(preview['enough_space'])
        for field in ('format', 'version', 'created_at', 'manifest_sha256'):
            self.assertEqual(preview[field], inventory[field])
        self.assertEqual(preview['layout'], 1)
        self.assertEqual(preview['sqlite_integrity_check'], 'deferred')
        self.assertEqual(preview['file_count'], len(inventory['files']))
        self.assertEqual(preview['groups']['learning']['count'], 4)
        self.assertEqual(preview['groups']['history'], {'count': 1, 'bytes': len(b'Amount: 20')})
        self.assertEqual(preview['groups']['database']['count'], 1)
        self.assertEqual(preview['payload_bytes'], sum(row['size'] for row in inventory['files']))
        self.assertGreater(preview['required_bytes'], preview['payload_bytes'])
        self.assertGreaterEqual(preview['free_bytes'], preview['required_bytes'])
        for private in ('private-sentinel', self.original.name, str(self.base), 'Training', 'A23_MAX_BATCH_FILES'):
            self.assertNotIn(private, str(preview))
        self.assertFalse(self.restored.exists())
        self.cli('-m', 'backend.data_snapshot', 'restore', self.archive, self.restored)
        with self.assertRaises(FileExistsError):
            snapshots.restore_snapshot(self.archive, self.restored)
        with self.assertRaises(FileExistsError):
            snapshots.restore_snapshot(self.archive, self.restored, dry_run=True)
        self.assertFalse((self.restored / '.env').exists())
        self.assertFalse((self.restored / '.a23_token').exists())
        self.assertEqual(self.original.read_bytes(), (self.restored / 'test_files' / self.original.name).read_bytes())
        for folder in ('samples', 'originals', 'targets'):
            original = next((library.root / folder).iterdir())
            self.assertEqual(original.read_bytes(), (self.restored / original.relative_to(self.root)).read_bytes())
        self.start_restored(self.restored, _PROBE)
        self.assertEqual(self.writer.execute('SELECT file_path FROM parse_tasks').fetchone()[0], str(self.original))

    def test_low_disk_cli_prints_a_safe_report_then_refuses_preview_and_restore(self):
        self.create()
        before = set(self.base.iterdir())
        args = ['data_snapshot', 'restore', str(self.archive), str(self.restored)]
        with patch.object(shutil, 'disk_usage', return_value=Mock(free=3)), \
                patch.object(tempfile, 'TemporaryDirectory', side_effect=AssertionError('stage created')), \
                patch.object(sqlite3, 'connect', side_effect=AssertionError('database opened')):
            for options in (['--dry-run'], []):
                with patch.object(sys, 'argv', args + options), redirect_stderr(StringIO()) as err, \
                        redirect_stdout(StringIO()) as out:
                    self.assertEqual(snapshots.main(), 1)
                if options:
                    report = json.loads(out.getvalue())
                    self.assertIs(report['enough_space'], False)
                    self.assertEqual(report['free_bytes'], 3)
                else:
                    self.assertEqual(out.getvalue(), '')
                self.assertIn('Not enough disk space', err.getvalue())
                self.assertIn('目标磁盘空间不足', err.getvalue())
                self.assertIn(str(report['required_bytes']), err.getvalue())
                self.assertNotIn(str(self.base), err.getvalue())
                self.assertEqual(set(self.base.iterdir()), before)

    def failed_restore(self, source, *options):
        args = ['data_snapshot', 'restore', str(source), str(self.restored), *options]
        before = set(self.base.iterdir())
        with patch.object(sys, 'argv', args), redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            self.assertEqual(snapshots.main(), 1)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(set(self.base.iterdir()), before)
        self.assertFalse(self.restored.exists())
        self.assertNotIn(str(self.base), err.getvalue())
        self.assertNotIn(self.original.name, err.getvalue())
        self.assertNotIn('Traceback', err.getvalue())
        self.assertEqual(self.original.read_bytes(), b'Amount: 20')
        self.assertEqual(self.writer.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        return err.getvalue()

    def test_disk_full_mid_copy_discards_prior_files_and_reports_safe_error(self):
        self.create()
        copy = shutil.copyfileobj
        original = self.archive.read_bytes()

        def partial(src, out, size):
            path = Path(out.name)
            if path.name == self.original.name:
                self.assertTrue((path.parents[1] / self.db.name).is_file())
                out.write(src.read(3))
                out.flush()
                raise OSError(errno.ENOSPC, 'injected full disk', str(path))
            copy(src, out, size)

        with patch.object(shutil, 'copyfileobj', partial):
            error = self.failed_restore(self.archive)
        self.assertIn('Not enough disk space', error)
        self.assertIn('磁盘空间不足', error)
        self.assertEqual(self.archive.read_bytes(), original)
        snapshots.restore_snapshot(self.archive, self.restored)
        self.assertEqual((self.restored / 'test_files' / self.original.name).read_bytes(), b'Amount: 20')

    def test_process_crash_only_real_retry_of_verified_restore_reclaims_partial_stage(self):
        self.create()
        self.cli('-c', _CRASH, self.archive, self.restored, returncode=71)
        stage, = self.base.glob('.a23-restore-*')
        partial = stage / 'data' / 'test_files' / self.original.name
        self.assertEqual(partial.read_bytes(), b'Am')
        self.assertFalse(self.restored.exists())
        # Neither preview, an invalid archive nor a different destination owns the old stage.
        snapshots.restore_snapshot(self.archive, self.restored, dry_run=True)
        damaged = self.base / 'bad.zip'
        damaged.write_bytes(self.archive.read_bytes().replace(b'Amount: 20', b'Amount: 99'))
        self.assertIn('快照校验失败', self.failed_restore(damaged))
        other = self.base / 'other'
        snapshots.restore_snapshot(self.archive, other)
        self.assertEqual(partial.read_bytes(), b'Am')
        # Simulate a disk that only has room after stale data is removed.
        before = set(self.base.iterdir())
        with patch.object(shutil, 'disk_usage', side_effect=[Mock(free=1), Mock(free=2**32)]) as disk, \
                patch.object(sys, 'argv', ['data_snapshot', 'restore', str(self.archive), str(self.restored)]), \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(snapshots.main(), 0)
        self.assertEqual(disk.call_count, 2)
        self.assertIn('Cleaned 1 interrupted restore', out.getvalue())
        self.assertIn('已清理 1 个', out.getvalue())
        self.assertNotIn(str(self.base), out.getvalue())
        self.assertEqual(set(self.base.iterdir()), before - {stage} | {self.restored})
        for directory in (self.restored, other):
            self.assertEqual((directory / 'test_files' / self.original.name).read_bytes(), b'Amount: 20')
            with closing(sqlite3.connect(directory / self.db.name)) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])

    def test_corrupt_sqlite_with_rebuilt_crc_and_sha256_never_reaches_destination(self):
        manifest = self.create()
        known = self.base / 'good'
        snapshots.restore_snapshot(self.archive, known)
        files = {item['path']: known / item['path'] for item in manifest['files']}
        damaged = self.base / 'corrupt.db'
        original = files[self.db.name].read_bytes()
        for byte in (0, 100):  # Signature, then the first B-tree page beyond the header.
            with self.subTest(byte=byte):
                altered = bytearray(original)
                altered[byte] = 0xff
                damaged.write_bytes(altered)
                bad = self.base / f'corrupt-{byte}.zip'
                snapshot_archive.create_archive(bad, {**files, self.db.name: damaged}, manifest['metadata'])
                if byte == 0:
                    self.assertIn('SQLite', self.failed_restore(bad, '--dry-run'))
                else:
                    preview = snapshots.restore_snapshot(bad, self.restored, dry_run=True)
                    self.assertEqual(preview['sqlite_integrity_check'], 'deferred')
                error = self.failed_restore(bad)
                self.assertIn('SQLite database', error)
                self.assertIn('已损坏', error)
                self.assertEqual(files[self.db.name].read_bytes(), original)

    def test_historical_snapshots_migrate_only_on_fresh_app_startup(self):
        from tests.test_schema_upgrade import _ORIGINAL, _USAGE, _REVIEWS

        # Use frozen SQL, independent of today's metadata. Each old installation
        # has a project-relative "files/" history and an uncheckpointed commit.
        for version, sql in ((1, _ORIGINAL), (10, _ORIGINAL + _USAGE), (19, _ORIGINAL + _USAGE + _REVIEWS)):
            with self.subTest(version=version):
                source = self.base / f'old {version}'
                archive = self.base / f'old {version}.zip'
                restored = self.base / f'restored {version}'
                history = source / 'files'
                history.mkdir(parents=True)
                (history / 'one.xlsx').write_bytes(b'retained upload')
                with closing(sqlite3.connect(source / self.db.name)) as original:
                    original.execute('PRAGMA journal_mode=WAL')
                    original.execute('PRAGMA wal_autocheckpoint=0')
                    original.executescript(sql)
                    # Keep metrics eligible for normal retention on every test date.
                    original.execute('UPDATE parse_tasks SET created_at=CURRENT_TIMESTAMP')
                    original.commit()
                    with self.assertRaises(snapshots.SnapshotError):
                        snapshots.create_snapshot(source, archive)  # Must declare custom history.
                    expected = snapshots.create_snapshot(source, archive, history=history)
                    report = snapshots.restore_snapshot(archive, restored, dry_run=True)
                    self.assertEqual(report['manifest_sha256'], expected['manifest_sha256'])
                    self.assertEqual(snapshots.restore_snapshot(archive, restored), expected)
                    self.assertEqual(original.execute("SELECT file_path FROM parse_tasks WHERE task_id='one'").fetchone(),
                                     ('files/one.xlsx',))
                self.assertEqual((restored / 'test_files' / 'one.xlsx').read_bytes(), b'retained upload')
                with closing(sqlite3.connect(restored / self.db.name)) as db:
                    self.assertEqual(db.execute("SELECT file_path FROM parse_tasks WHERE task_id='one'").fetchone(),
                                     ('test_files/one.xlsx',))
                    self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='result_revisions'").fetchone())
                    if version == 10:
                        self.assertNotIn('retry_of', {x[1] for x in db.execute('PRAGMA table_info(task_model_usage)')})
                    if version == 19:
                        self.assertEqual(len(db.execute('PRAGMA table_info(duplicate_reviews)').fetchall()), 3)
                self.start_restored(restored, _UPGRADE_PROBE)
                with closing(sqlite3.connect(restored / self.db.name)) as db:
                    self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
                    self.assertEqual(db.execute("SELECT count(*) FROM result_revisions").fetchone(), (0,))
                    batch = db.execute('SELECT task_ids_json,result_json FROM batch_results').fetchone()
                    self.assertEqual(list(map(json.loads, batch)), [['two', 'one'], {'fields': {'备注': '保留'}}])
                    indexes = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
                    self.assertTrue({'ix_usage_retry_of', 'ix_duplicate_selection', 'ix_duplicate_expiry'} <= indexes)
                    usage = db.execute('SELECT requests,total_tokens,input_tokens,retry_of FROM task_model_usage').fetchall()
                    self.assertEqual(usage, [] if version == 1 else [
                        (4, 4294967297, None, 'earlier' if version == 19 else None)])
                    if version == 19:
                        review = db.execute('SELECT revision,selection_hash,tasks_json,superseded_at FROM duplicate_reviews')
                        self.assertEqual(review.fetchall(), [(7, None, None, None)])
                        decisions = db.execute('SELECT group_number,member,status FROM duplicate_decisions ORDER BY 1,2')
                        self.assertEqual(decisions.fetchall(), [(0, 0, 'keep'), (0, 2, 'ignore'), (8, 0, 'ignore')])

    def test_database_commit_or_upload_change_during_copy_aborts_publication(self):
        real = snapshot_archive.create_archive
        for change in ('file', 'db'):
            def race(*args, **kwargs):
                if change == 'file':
                    self.original.write_bytes(b'modified while reading')
                else:
                    self.writer.execute("UPDATE parse_tasks SET file_name='changed'")
                    self.writer.commit()
                return real(*args, **kwargs)

            with self.subTest(change=change), patch.object(snapshot_archive, 'create_archive', race), \
                    self.assertRaises(snapshots.SnapshotError):
                self.create()
            self.assertEqual(list(self.base.iterdir()), [self.root])

    def test_custom_paths_migrate_to_default_layout_and_missing_folders_fail_closed(self):
        name = self.original.name
        custom = self.base / 'custom uploads'
        self.history.rename(custom)
        self.writer.execute("UPDATE parse_tasks SET file_path=?", (str(custom / name),))
        self.writer.commit()
        with self.assertRaises(OSError):
            snapshots.create_snapshot(self.root, self.archive, history=self.history)
        with self.assertRaises(snapshots.SnapshotError):
            snapshots.create_snapshot(self.root, self.base / 'copy.db-wal', history=custom)
        snapshots.create_snapshot(self.root, self.archive, database=self.db, history=custom)
        snapshots.restore_snapshot(self.archive, self.restored)
        with closing(sqlite3.connect(self.restored / self.db.name)) as restored:
            stored = restored.execute('SELECT file_path FROM parse_tasks').fetchone()[0]
        self.assertEqual(stored, 'test_files/' + name)
        self.assertEqual((self.restored / stored).read_bytes(), (custom / name).read_bytes())

    def test_credentials_in_names_or_spanning_stream_blocks_never_reach_the_manifest(self):
        named = self.history / '1234abcd_api-key=private-sentinel.txt'
        named.write_bytes(b'notes')
        with self.assertRaises(snapshots.SnapshotError):
            self.create()
        named.unlink()
        self.original.write_bytes(b' ' * (1024 * 1024 - 4) + b'API Key = "private-sentinel"')
        with self.assertRaises(snapshots.SnapshotError):
            self.create()
        self.assertFalse(self.archive.exists())

    def test_financial_snapshot_restore_replays_history_and_rejects_damaged_or_unbound_rules(self):
        task = '1234abcd'
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid')
        ledger = dict(mode='rows', rows=[dict(ID='A', CCY='CNY', Total=80, Paid=50)])
        self.writer.execute('UPDATE parse_tasks SET result_json=?', (json.dumps(ledger),))
        self.writer.commit()
        source = create_engine('sqlite:///' + self.db.as_posix())
        self.addCleanup(source.dispose)
        with Session(source) as db, patch.object(finance, 'ENGINE_VERSION', '0.9.0'):
            for version in (0, 1):
                item = dict(task_id=task, version=version, confirmed=[0], finance_rules=[rule],
                            finance_review_date=f'2026-07-0{version + 1}')
                result_revisions.apply(db, {'items': [item]})
        self.create()
        manifest = snapshots.restore_snapshot(self.archive, self.restored)
        restored_db = self.restored / self.db.name
        target = create_engine('sqlite:///' + restored_db.as_posix())
        try:
            with Session(target) as db:
                for version in (1, 2):
                    audit = dict(row=0, rule=0, version=version, source='snapshot')
                    details = result_quality.check(db, task, dict(version=2, audit=audit))['audit']
                    self.assertEqual((details['as_of'], details['paid']), (f'2026-07-0{version}', '50'))
                    self.assertEqual((details['engine_version'], details['snapshot_engine_version']),
                                     (finance.ENGINE_VERSION, '0.9.0'))
        finally:
            target.dispose()
        files = {entry['path']: self.restored / entry['path'] for entry in manifest['files']}
        # Even with a rebuilt archive digest, an unbound version or invalid internal hash is unsafe.
        for i, statement in enumerate(("UPDATE revision_finance_rules SET sha256='bad'",
                                       'DELETE FROM result_revision_history')):
            altered = self.base / f'altered-{i}.db'
            shutil.copyfile(restored_db, altered)
            with closing(sqlite3.connect(altered)) as db, db:
                db.execute(statement)
            archive = self.base / f'bad-{i}.zip'
            snapshot_archive.create_archive(archive, {**files, self.db.name: altered}, manifest['metadata'])
            with self.assertRaises(snapshots.SnapshotError):
                snapshots.restore_snapshot(archive, self.base / 'unsafe')
            self.assertFalse((self.base / 'unsafe').exists())

    def test_active_jobs_and_legacy_credentials_fail_closed(self):
        self.writer.execute("UPDATE parse_tasks SET status='processing'")
        self.writer.commit()
        with self.assertRaises(snapshots.SnapshotError):
            self.create()
        self.writer.execute("UPDATE parse_tasks SET status='parsed'")
        self.writer.commit()
        self.original.write_bytes(b'{"api_key":"sensitive-value"}')
        with self.assertRaises(snapshots.SnapshotError) as error:
            self.create()
        self.assertNotIn('sensitive-value', str(error.exception))
        self.assertFalse(self.archive.exists())

    def test_valid_archive_with_forbidden_members_or_untrusted_references_cannot_be_installed(self):
        self.create()
        first = snapshots.restore_snapshot(self.archive, self.restored)
        files = {info['path']: self.restored / info['path'] for info in first['files']}
        rogue = self.base / 'source.json'
        for key, value in (('main.py', '{}'), ('configuration.json', '{"OPENAI_API_KEY":"sensitive-value"}'),
                           ('learning_data/samples/demo.json',
                            '{"sample_id":"demo","source":{"stored_file":"../outside"}}')):
            with self.subTest(key=key):
                rogue.write_text(value)
                bad = self.base / 'bad.zip'
                snapshot_archive.create_archive(bad, {**files, key: rogue}, first['metadata'])
                with self.assertRaises(snapshots.SnapshotError):
                    snapshots.restore_snapshot(bad, self.base / 'unsafe', dry_run=True)
                with self.assertRaises(snapshots.SnapshotError):
                    snapshots.restore_snapshot(bad, self.base / 'unsafe')
                bad.unlink()
                self.assertFalse((self.base / 'unsafe').exists())
        prior = self.original.read_bytes()
        raw = self.archive.read_bytes().replace(prior, b'Amount: 99')
        self.assertNotEqual(raw, self.archive.read_bytes())
        self.archive.write_bytes(raw)
        with self.assertRaises(ValueError):
            snapshots.restore_snapshot(self.archive, self.base / 'unsafe')
        self.assertFalse((self.base / 'unsafe').exists())
        self.assertEqual(self.original.read_bytes(), prior)
