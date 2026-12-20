"""Optional Windows smoke: python -B -W default demo/tests/browser_smoke.py."""
import asyncio
from base64 import b64encode
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs

import uvicorn


DEMO = Path(__file__).resolve().parents[1]


def browser_path():
    for name in (r'Microsoft\Edge\Application\msedge.exe', r'Google\Chrome\Application\chrome.exe'):
        for key in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
            if key in os.environ and (path := Path(os.environ[key]) / name).is_file():
                return path
    raise SystemExit('No Windows Edge or Chrome found. This optional smoke requires an existing browser.')


def check_download(downloads):
    # Use the application's spreadsheet reader with formulas enabled. Cached
    # values alone cannot distinguish safe text from an executable formula.
    from openpyxl import load_workbook

    files = list(downloads.iterdir())
    if len(files) != 1 or files[0].suffix.lower() != '.xlsx':
        raise RuntimeError('Expected one complete XLSX download')
    book = load_workbook(files[0], data_only=False)
    try:
        header, *rows = book.active.rows
        if [cell.value for cell in header] != ['ID', 'Amount', 'Checks / Units', 'Checks / Active']:
            raise RuntimeError('Unexpected export columns')
        if [row[0].value for row in rows] != [f'R{i:03}' for i in range(305)]:
            raise RuntimeError('The download must include the entire selected worksheet in order')
        if rows[10][1].value != '=1+2' or rows[10][1].data_type != 's':
            raise RuntimeError('The saved edit must be exported as literal text')
    finally:
        book.close()


def run_browser(binary, root, origin, downloads):
    prefs = root / 'profile' / 'Default' / 'Preferences'
    prefs.parent.mkdir(parents=True)
    settings = {'default_directory': str(downloads), 'prompt_for_download': False, 'directory_upgrade': True}
    prefs.write_text(json.dumps({'download': settings}), encoding='utf-8')
    env = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'PATH') if key in os.environ}
    env.update({key: str(root) for key in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA')})
    # Route requests outside this exact test origin into a non-listening socket.
    with socket.socket() as sink:
        sink.bind(('127.0.0.1', 0))
        command = [binary, '--headless=new', f'--user-data-dir={root / "profile"}', '--no-first-run',
                   '--no-default-browser-check', '--disable-background-networking', '--disable-extensions',
                   '--disable-sync', '--disable-component-update', '--disable-breakpad', '--disable-crash-reporter',
                   '--window-size=1600,1100', '--disable-crashpad-for-testing',
                   '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                   f'--proxy-server=http://127.0.0.1:{sink.getsockname()[1]}', '--proxy-bypass-list=<-loopback>;' + origin,
                   '--dump-dom', '--timeout=8000', '--virtual-time-budget=36000', origin + '/']
        result = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=22, creationflags=subprocess.CREATE_NO_WINDOW)
    marker = re.search(rb'<html\b[^>]*\bdata-smoke="(\w+)"', result.stdout[:1024])
    if result.stdout.strip() == b'<html><head></head><body></body></html>':
        return False
    if not marker or marker[1] != b'ready':
        status = marker[1].decode() if marker else 'no instrumented DOM'
        detail = re.findall(rb'data-(?:step|failure)="[a-zA-Z0-9-]+"', result.stdout[:1024])
        raise RuntimeError(f'Browser smoke failed ({status}, {detail})')
    result.check_returncode()
    check_download(downloads)
    return True


def main():
    binary = browser_path()
    temp = (DEMO.parent / 'qa-a23' / 'tmp').resolve()
    if not temp.is_relative_to(DEMO.parent):
        raise RuntimeError('The smoke test requires an in-workspace temporary directory')
    temp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(temp)
    sys.path.insert(0, str(DEMO))
    from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
    from tests.test_offline_acceptance import source_xlsx

    # Bound the source preview independently of the actual 305-row extraction.
    os.environ.update(A23_RESULT_PAGE_SIZE='10', TRACE_XLSX_MAX_ROWS='12', TRACE_ITEM_LIMIT='24')
    app = load_test_app().app
    from backend.unified import application

    local = {'provider': 'lmstudio', 'model': 'fixture', 'base_url': 'http://127.0.0.1:1234/v1'}
    asyncio.run(application.save_llm_config(local))
    responses = Counter()
    tasks = set()
    requested = protected_export = False
    downloads = TEST_ROOT / 'downloads'
    downloads.mkdir()

    async def monitor(scope, receive, send):
        nonlocal requested
        if scope['type'] != 'http':
            return await app(scope, receive, send)
        requested = True
        path = scope['path']
        if path == '/_smoke/download':
            # Virtual timers may elapse before the Windows download manager
            # renames its partial file. Only the test server has this route.
            for _ in range(100):
                if any(downloads.glob('*.xlsx')):
                    await asyncio.sleep(0.2)  # Let Chromium finish updating its download history.
                    status = 200
                    break
                await asyncio.sleep(0.05)
            else:
                status = 408
            await send({'type': 'http.response.start', 'status': status, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})
            return
        if match := re.match(r'/task/([^/]+)/', path):
            tasks.add(match[1])
            path = '/task/*/' + path[match.end():]

        async def record(message):
            nonlocal protected_export
            if message['type'] == 'http.response.start':
                responses[path, message['status']] += 1
                if path == '/export/excel':
                    headers = dict(message['headers'])
                    query = parse_qs(scope['query_string'].decode('ascii'), keep_blank_values=True)
                    protected_export = (
                        len(tasks) == 1 and query == {'task_id': list(tasks)}
                        and b'no-store' in headers.get(b'cache-control', b'')
                        and headers.get(b'x-content-type-options') == b'nosniff'
                        and headers.get(b'content-disposition', b'').startswith(b'attachment;'))
            await send(message)

        await app(scope, receive, record)

    page = (DEMO / 'demo.html').read_bytes()
    flow = Path(__file__).with_name('browser_flow.js').read_bytes()
    script = flow.replace(b'__FIXTURE__', b64encode(source_xlsx(hide_details=True)))
    (TEST_ROOT / 'demo.html').write_bytes(page.replace(b'<title>', b'<script>' + script + b'</script><title>', 1))
    with (offline_network(), patch.object(application, 'PROJECT_ROOT', TEST_ROOT),
          socket.socket() as listener, ThreadPoolExecutor() as worker):
        listener.bind(('127.0.0.1', 0))
        listener.listen(8)
        host, port = listener.getsockname()
        config = uvicorn.Config(monitor, host=host, port=port, ws='none', proxy_headers=False,
                                log_config=None, access_log=False, timeout_graceful_shutdown=5)
        server = uvicorn.Server(config)
        serving = worker.submit(asyncio.run, server.serve(sockets=[listener]))
        try:
            # Some locked-down Windows hosts return an empty DOM before the
            # first HTTP request. Never retry a page that reached the app.
            for attempt in range(1, 4):
                if serving.done():
                    serving.result()
                    raise RuntimeError('Server exited before browser launch')
                with tempfile.TemporaryDirectory(dir=TEST_ROOT) as folder:
                    if run_browser(binary, Path(folder), f'http://{host}:{port}', downloads):
                        break
                if requested:
                    raise RuntimeError('Browser returned an empty DOM after reaching the app')
            else:
                raise RuntimeError('Browser failed to reach loopback in three isolated launches')
        finally:
            server.should_exit = True
            serving.result(timeout=12)
    # Reload must read the saved task without starting a second extraction.
    if not protected_export:
        raise RuntimeError('Expected one protected attachment for the restored task')
    exact = {'/': 2, '/auth/local-session': 2, '/llm/config/status': 2, '/source/sheets': 1,
             '/upload': 1, '/llm/parse': 1, '/results/revisions': 1, '/export/excel': 1}
    if (any(status != 200 for _, status in responses)
            or any(responses[path, 200] != n for path, n in exact.items())
            or responses['/task/*/result', 200] < 2 or responses['/task/*/result/page', 200] < 3):
        raise RuntimeError('Unexpected browser HTTP responses or repeated submission')
    print(f'{binary.name} OK on attempt {attempt}, EN/ZH, upload, very hidden worksheet, 305 rows, '
          'paging, edit, save, reload and safe XLSX download. 0 console messages, 0 page errors.')


if __name__ == '__main__':
    main()
