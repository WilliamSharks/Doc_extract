"""Offline snapshot round trip through an isolated, newly started application."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from sqlalchemy import create_engine

from tests.isolated_runtime import TEST_ROOT, offline_network
from backend import data_snapshot as snapshots, database, snapshot_archive
from backend.learning.service import LearningService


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

    def cli(self, *args, cwd=None):
        env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE') if key in os.environ}
        env.update({k: str(self.base) for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE')})
        env.update(PYTHON_DOTENV_DISABLED='1', PYTHONUTF8='1')
        output = subprocess.run([sys.executable, '-B', '-W', 'default', *args], timeout=60,
                                capture_output=True, encoding='utf-8', env=env,
                                cwd=cwd or Path(__file__).resolve().parents[1])
        self.assertEqual((output.returncode, output.stderr), (0, ''), output.stderr)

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
        self.cli('-m', 'backend.data_snapshot', 'restore', self.archive, self.restored)
        with self.assertRaises(FileExistsError):
            snapshots.restore_snapshot(self.archive, self.restored)
        self.assertFalse((self.restored / '.env').exists())
        self.assertFalse((self.restored / '.a23_token').exists())
        self.assertEqual(self.original.read_bytes(), (self.restored / 'test_files' / self.original.name).read_bytes())
        for folder in ('samples', 'originals', 'targets'):
            original = next((library.root / folder).iterdir())
            self.assertEqual(original.read_bytes(), (self.restored / original.relative_to(self.root)).read_bytes())
        # Only application code is supplied by this checkout. No prior settings or live data.
        app = Path(__file__).resolve().parents[1]
        for item in (app / 'main.py', app / 'llm_gateway.py', app / 'demo.html', *(app / 'backend').rglob('*.py')):
            target = self.restored / item.relative_to(app)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, target)
        self.cli('-c', _PROBE, cwd=self.restored)
        self.assertEqual(self.writer.execute('SELECT file_path FROM parse_tasks').fetchone()[0], str(self.original))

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
