"""Optional Windows smoke: python -B -W default demo/tests/browser_smoke.py."""
import asyncio
from base64 import b64encode
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from threading import Event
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
    return True


SCRIPTS = {'export': '', 'draft': 'browser_revisions.js', 'conflict': 'browser_revisions.js',
           'batch': 'browser_batch.js'}


def batch_reader(cancelled, reads):
    """Hold the one reader slot for a real queued cancellation, then fail just the first retry."""
    from backend import file_storage
    from backend.embedded import excel_backend

    original = excel_backend.excel_extract_excel_rows

    def controlled(path):
        reads.append(file_storage.current_parse.get().task_id)
        if Path(path).name.endswith('_first.xlsx'):
            if not cancelled.wait(12):
                raise TimeoutError('Expected queued cancellation')
        elif len(reads) == 2:
            raise excel_backend.DocumentReadError('Could not read the Excel workbook. Check the file and upload it again.')
        return original(path)

    return patch.object(excel_backend, 'excel_extract_excel_rows', controlled)


def check_batch(reads):
    from backend.database import ParseTask, SessionLocal, TaskModelUsage

    with SessionLocal() as db:
        if len(reads) != 3:
            raise RuntimeError('Expected one successful read and two attempts at the second file')
        first, failed, retried = reads
        cancelled = db.get(TaskModelUsage, failed).retry_of
        if not cancelled or db.get(TaskModelUsage, retried).retry_of != failed:
            raise RuntimeError('The failed-file retry chain was not preserved')
        actual = [(task.file_name, task.status) for task in
                  (db.get(ParseTask, key) for key in (first, cancelled, failed, retried))]
        if actual != [('first.xlsx', 'parsed'), ('second.xlsx', 'cancelled'),
                      ('second.xlsx', 'error'), ('second.xlsx', 'parsed')]:
            raise RuntimeError('Unexpected batch states or a cancelled task reached the reader')


def check_requests(case, responses, tasks, reads, protected_export):
    # Permit the intentional stale revision once. Never ignore another HTTP error.
    failures = {key: n for key, n in responses.items() if key[1] != 200}
    if failures != ({('/results/revisions', 409): 1} if case == 'conflict' else {}):
        raise RuntimeError(f'{case}: unexpected HTTP errors {failures}')
    loads = {'export': 2, 'draft': 3, 'conflict': 1, 'batch': 1}[case]
    single = int(case != 'batch')
    exact = {'/': loads, '/auth/local-session': loads, '/llm/config/status': loads, '/source/sheets': single,
             '/upload': single, '/llm/parse': single, '/export/excel': int(case == 'export'),
             '/results/revisions': {'export': 1, 'conflict': 2}.get(case, 0),
             '/results/revisions/plan': int(case == 'conflict'), '/llm/parse/batch': 1 - single,
             '/task/*/cancel': 1 - single, '/batches/*/retry': 2 * (1 - single)}
    for path, expected in exact.items():
        if responses[path, 200] != expected:
            raise RuntimeError(f'{case}: expected {expected} successful requests for {path}, got {responses[path, 200]}')
    if case == 'batch':
        check_batch(reads)
        return
    pages = 2 if case == 'conflict' else 3
    if len(tasks) != 1 or responses['/task/*/result', 200] < loads or responses['/task/*/result/page', 200] < pages:
        raise RuntimeError(f'{case}: expected repeated reads of the same paged task')
    if case == 'export' and not protected_export:
        raise RuntimeError('Expected one protected attachment for the restored task')


def run_flow(binary, case, root, app):
    from backend.unified import application
    from tests.isolated_runtime import offline_network
    from tests.test_offline_acceptance import source_xlsx

    responses = Counter()
    tasks = set()
    requested = protected_export = False
    reads = []
    cancelled = Event()
    downloads = root / 'downloads'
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
        if re.fullmatch('/batches/[^/]+/retry', path):
            path = '/batches/*/retry'

        async def record(message):
            nonlocal protected_export
            if message['type'] == 'http.response.start':
                responses[path, message['status']] += 1
                if path == '/task/*/cancel' and message['status'] == 200 and scope['query_string'] == b'queued_only=true':
                    cancelled.set()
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
    extra = Path(__file__).with_name(SCRIPTS[case]).read_bytes() if SCRIPTS[case] else b''
    script = flow.replace(b'/*__SCENARIO__*/', extra).replace(b'__CASE__', case.encode())
    script = script.replace(b'__FIXTURE__', b64encode(source_xlsx(hide_details=True)))
    (root / 'demo.html').write_bytes(page.replace(b'<title>', b'<script>' + script + b'</script><title>', 1))
    with (offline_network(), patch.object(application, 'PROJECT_ROOT', root),
          batch_reader(cancelled, reads) if case == 'batch' else nullcontext(),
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
                with tempfile.TemporaryDirectory(dir=root) as folder:
                    if run_browser(binary, Path(folder), f'http://{host}:{port}', downloads):
                        break
                if requested:
                    raise RuntimeError('Browser returned an empty DOM after reaching the app')
            else:
                raise RuntimeError('Browser failed to reach loopback in three isolated launches')
        finally:
            cancelled.set()  # Unblock the worker even when a browser assertion fails.
            server.should_exit = True
            serving.result(timeout=12)
    check_requests(case, responses, tasks, reads, protected_export)
    if case == 'export':
        check_download(downloads)
    print(f'{binary.name} {case} OK on attempt {attempt}, 0 console messages, 0 page errors.', flush=True)


def main():
    binary = browser_path()
    temp = (DEMO.parent / 'qa-a23' / 'tmp').resolve()
    if not temp.is_relative_to(DEMO.parent):
        raise RuntimeError('The smoke test requires an in-workspace temporary directory')
    temp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(temp)
    sys.path.insert(0, str(DEMO))
    from tests.isolated_runtime import TEST_ROOT, load_test_app

    # Bound the source preview independently of the actual 305-row extraction.
    os.environ.update(A23_RESULT_PAGE_SIZE='10', A23_MAX_CONCURRENT_TASKS='1', TRACE_XLSX_MAX_ROWS='12', TRACE_ITEM_LIMIT='24')
    app = load_test_app().app
    from backend.unified import application

    local = {'provider': 'lmstudio', 'model': 'fixture', 'base_url': 'http://127.0.0.1:1234/v1'}
    asyncio.run(application.save_llm_config(local))
    for case in sys.argv[1:] or SCRIPTS:
        if case not in SCRIPTS:
            raise SystemExit('Expected one of: ' + ', '.join(SCRIPTS))
        with tempfile.TemporaryDirectory(dir=TEST_ROOT) as folder:
            run_flow(binary, case, Path(folder), app)


if __name__ == '__main__':
    main()
