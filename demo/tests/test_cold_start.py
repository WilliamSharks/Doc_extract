"""Boot a clean copy of the application without inherited data, models or credentials."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class ColdStartTests(unittest.TestCase):
    def test_schema_only_import_releases_database_before_temp_cleanup(self):
        from tests.isolated_runtime import TEST_ROOT

        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as folder:
            env = dict(os.environ, TMP=folder, TEMP=folder, TMPDIR=folder, PYTHONUTF8="1")
            probe = subprocess.run(
                [sys.executable, '-B', '-W', 'default', '-c',
                 'from tests.isolated_runtime import TEST_ROOT\n'
                 'from backend.database import engine\n'
                 'assert (TEST_ROOT / "empty.db").is_file()\n'
                 'print(TEST_ROOT)'],
                cwd=Path(__file__).resolve().parents[1], env=env, timeout=30,
                capture_output=True, encoding='utf-8')
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertEqual(probe.stderr, '')
            root = Path(probe.stdout.strip())
            self.assertEqual(root.resolve().parent, Path(folder).resolve())
            self.assertFalse(root.exists())

    def test_clean_install_over_loopback_and_graceful_shutdown(self):
        # Import here only. The probe must never initialize the suite's shared
        # environment, preconfigure a token or substitute its learning service.
        from tests.isolated_runtime import TEST_ROOT

        with tempfile.TemporaryDirectory(dir=TEST_ROOT, prefix='首次启动 # ') as folder:
            root = Path(folder)
            source = Path(__file__).resolve().parents[1]
            # Explicitly copy code and the page only. No settings, DB or samples.
            for item in [source / 'main.py', source / 'demo.html', source / 'llm_gateway.py',
                         *(source / 'backend').rglob('*.py')]:
                target = root / item.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item, target)
            env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE') if k in os.environ}
            env.update({k: folder for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE')})
            env.update(PYTHON_DOTENV_DISABLED='1', PYTHONUTF8='1')
            probe = subprocess.run([sys.executable, '-B', '-W', 'default', str(Path(__file__).resolve()), '--probe'],
                                   cwd=root, env=env, timeout=60, capture_output=True, encoding='utf-8')
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertEqual(probe.stderr, '')
            self.assertEqual(probe.stdout.strip(), 'cold start ok')
            with closing(sqlite3.connect(root / 'A23_data.db', timeout=0)) as db:
                db.execute('BEGIN EXCLUSIVE')
                self.assertEqual(db.execute('PRAGMA quick_check').fetchone(), ('ok',))
                self.assertEqual(db.execute('SELECT count(*) FROM parse_task_owners').fetchone(), (0,))
                db.rollback()


def _exercise(client, root):
    def request(path, status=200, method='GET', **kwargs):
        response = client.request(method, path, **kwargs)
        assert response.status_code == status, (path, response.status_code)
        assert token not in response.content
        # Check JSON-escaped Windows paths as well as raw paths.
        assert root.name not in response.text
        if status >= 400:
            assert set(response.json()) == {'detail'}
            assert b'Traceback' not in response.content and b'private-input' not in response.content
        return response

    token = (root / '.a23_token').read_bytes().strip()
    assert len(token) >= 32
    page = (root / 'demo.html').read_bytes()
    for path in ('/', '/index.html'):
        response = request(path)
        assert response.headers['content-type'].startswith('text/html')
        assert response.content == page and b'data-days="30" data-kib="4096"' in page
    assert request('/favicon.ico', 404).json()['detail'] == 'favicon not configured'
    assert request('/health').json() == dict(status='healthy', module='unified', learning_center_loaded=True)

    request('/tasks', 401)
    request('/upload', 401, 'POST', content=b'private-input')
    request('/auth/local-session', 401, headers={'Origin': 'https://invalid.example'})
    session = request('/auth/local-session')
    assert session.json() == dict(session_established=True, model_ready=False)
    assert 'httponly' in session.headers['set-cookie'].lower()
    assert 'samesite=strict' in session.headers['set-cookie'].lower()
    assert 'no-store' in session.headers['cache-control']
    assert request('/llm/config/status').json() == dict(exists=False, model_ready=False, config={})
    assert request('/learning/settings').json()['enabled'] is False
    assert request('/test_file').json()['files'] == []
    assert request('/batches').json() == dict(total=0, batches=[])
    usage = request('/usage/today').json()
    assert usage['requests'] == 0 and usage['total_tokens'] is None
    assert usage['request_limit'] is usage['token_limit'] is None and not usage['blocked']
    storage = request('/storage/preview').json()
    assert (storage['retention_days'], storage['temporary_hours'], storage['count']) == (30, 24, 0)
    assert storage['database_health']['can_vacuum']

    request('/openapi.json', 404)
    request('/tasks?limit=private-input', 422)
    request('/results/revisions', 400, 'POST', content=b'{"private-input":')
    request('/results/duplicates', 400, 'POST', content=b'[' * 65 + b']' * 65)
    request('/storage/cleanup', 409, 'POST', json={'token': 'private-input'})
    for name, data, status in [('empty.txt', b'', 400), ('private-input.pdf', b'bad', 415),
                               ('../private-input.txt', b'text', 400)]:
        request('/upload', status, 'POST', files={'file': (name, data)})
    assert request('/tasks').json()['total'] == 0
    assert request('/test_file').json()['files'] == []
    assert request('/health').json()['status'] == 'healthy'
    assert not (root / 'A23_llm_config.local.json').exists()


def _probe():
    root = Path.cwd()
    sys.path.insert(0, str(root))
    assert not any((root / name).exists() for name in (
        '.a23_token', 'A23_data.db', 'A23_llm_config.local.json', 'test_files', 'learning_data'))

    def loopback_only(event, args):
        # asyncio may also create a local wake-up socket pair on Windows.
        if event in ('socket.getaddrinfo', 'socket.connect'):
            host = args[0] if event == 'socket.getaddrinfo' else args[1][0]
            if host not in ('127.0.0.1', '::1'):
                raise AssertionError('Unexpected external connection')

    sys.addaudithook(loopback_only)
    import httpx
    import uvicorn
    import main
    from backend import database, file_storage, model_limits

    assert Path(main.__file__).resolve() == root / 'main.py'
    assert Path(database.engine.url.database).resolve() == root / 'A23_data.db'
    assert file_storage.history_dir() == root / 'test_files'
    assert file_storage.max_concurrent_tasks() == 4
    assert model_limits.ModelLimits.configured() == model_limits.ModelLimits(4, 0.2, 2)

    async def another_lifespan():
        async with main.app.router.lifespan_context(main.app):
            handle = database._worker_file
            assert handle is not None and not handle.closed
            return handle

    pool = database.engine.pool
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as worker:
        listener.bind(('127.0.0.1', 0))
        listener.listen(8)
        host, port = listener.getsockname()
        config = uvicorn.Config(main.app, host=host, port=port, ws='none', proxy_headers=False,
                                log_config=None, access_log=False, lifespan='on', timeout_graceful_shutdown=5)
        server = uvicorn.Server(config)
        serving = worker.submit(asyncio.run, server.serve(sockets=[listener]))
        try:
            with httpx.Client(base_url=f'http://{host}:{port}', trust_env=False, timeout=10) as client:
                _exercise(client, root)
            claim = database._worker_file
            assert claim is not None and not claim.closed
            assert asyncio.run(another_lifespan()) is claim
            assert not claim.closed and database.engine.pool is pool
        finally:
            server.should_exit = True
            serving.result(timeout=12)
        assert server.started and listener.fileno() == -1

    # Detect real ownership leaks before process exit can mask them. Shared
    # empty lock files are stable coordination paths and must not be unlinked.
    assert pool.checkedout() == pool.checkedin() == 0, 'Database connections still open'
    assert claim.closed and database._worker_slot is None, 'Worker slot still held'
    # A warm restart in the same interpreter must reacquire and release the slot.
    next_pool = database.engine.pool
    next_claim = asyncio.run(another_lifespan())
    assert next_claim is not claim and next_claim.closed and database._worker_file is None
    assert next_pool.checkedout() == next_pool.checkedin() == 0
    assert not any(p.is_file() for p in (root / 'test_files').rglob('*'))
    print('cold start ok')


if __name__ == '__main__' and sys.argv[1:] == ['--probe']:
    _probe()
