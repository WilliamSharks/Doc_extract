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
# Edge enforces a minimum outer window width. Use the isolated keyboard
# runner's emulated content area to exercise the exact CSS breakpoints.
PDF_VIEWPORTS = {'pdf-layout-wide': (1280, 900), 'pdf-layout-narrow': (840, 950),
                 'pdf-layout-phone': (390, 844), 'pdf-layout-contrast': 'forced175'}
# Expected invalid drafts in addition to the two ledger views and two downloads.
REFUND_DRAFTS = {'finance-targeted': 1, 'finance-split': 4, 'finance-exact': 14}


def browser_path():
    for name in (r'Microsoft\Edge\Application\msedge.exe', r'Google\Chrome\Application\chrome.exe'):
        for key in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
            if key in os.environ and (path := Path(os.environ[key]) / name).is_file():
                return path
    raise SystemExit('No Windows Edge or Chrome found. This optional smoke requires an existing browser.')


def run_browser(binary, root, origin, downloads, case):
    prefs = root / 'profile' / 'Default' / 'Preferences'
    prefs.parent.mkdir(parents=True)
    settings = {'default_directory': str(downloads), 'prompt_for_download': False, 'directory_upgrade': True}
    # Headless has no permission prompt for the second report. Allow the
    # CSV/JSON pair only on this ephemeral origin in the disposable profile.
    rules = {'automatic_downloads': {f'{origin},*': {'setting': 1}}}
    prefs.write_text(json.dumps({'download': settings, 'profile': {'content_settings': {'exceptions': rules}}}),
                     encoding='utf-8')
    env = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'PATH') if key in os.environ}
    env.update({key: str(root) for key in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA')})
    # Route requests outside this exact test origin into a non-listening socket.
    with socket.socket() as sink:
        sink.bind(('127.0.0.1', 0))
        command = [binary, '--headless=new', f'--user-data-dir={root / "profile"}', '--no-first-run',
                   '--no-default-browser-check', '--disable-background-networking', '--disable-extensions',
                   '--disable-sync', '--disable-component-update', '--disable-breakpad', '--disable-crash-reporter',
                   '--disable-crashpad-for-testing',
                   '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                   f'--proxy-server=http://127.0.0.1:{sink.getsockname()[1]}', '--proxy-bypass-list=<-loopback>;' + origin]
        if case in ('usability', 'keyboard', 'ime', 'dpi', 'finance', 'finance-pages', 'finance-audit',
                    'finance-reversal', 'finance-editor', 'finance-conflict', *REFUND_DRAFTS,
                    'pdf-offline', *PDF_VIEWPORTS):
            from tests.browser_keys import run_with_keys
            # The standalone flow opens dozens of previews. Use real timers
            # and read just the status marker over the isolated browser pipe.
            initial = (1600, 1100) if case == 'pdf-offline' else PDF_VIEWPORTS.get(case, 'desktop')
            html = run_with_keys(command + ['--window-size=1024,768'], root, env, origin,
                                 initial_viewport=initial, english=case == 'pdf-layout-narrow')
        else:
            command.extend(['--window-size=1600,1100', '--dump-dom', '--timeout=10000',
                            '--virtual-time-budget=60000', origin + '/'])
            result = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=22,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            html = result.stdout
            if html.strip() == b'<html><head></head><body></body></html>':
                return False
            if result.returncode:
                raise RuntimeError(f'Browser smoke exited with code {result.returncode}')
    marker = re.search(rb'<html\b[^>]*\bdata-smoke="(\w+)"', html[:1024])
    if not marker or marker[1] != b'ready':
        status = marker[1].decode() if marker else 'no instrumented DOM'
        detail = re.findall(rb'data-(?:step|failure)="[a-zA-Z0-9-]+"', html[:1024])
        raise RuntimeError(f'Browser smoke failed ({status}, {detail})')
    if case in PDF_VIEWPORTS:
        width = re.search(rb'\bdata-rendered-width="(\d+)"', html[:1024])
        viewport = PDF_VIEWPORTS[case]
        if not width or isinstance(viewport, tuple) and int(width[1]) != viewport[0]:
            raise RuntimeError('Unexpected PDF viewport width')
        print(f'{case} checked 28 tools at {int(width[1])} CSS pixels.', flush=True)
    return True


SCRIPTS = {'export': '', 'draft': 'browser_revisions.js', 'conflict': 'browser_revisions.js',
           'batch': 'browser_batch.js', 'quality': 'browser_quality.js',
           'duplicates': 'browser_duplicates.js', 'finance': 'browser_finance.js',
           'finance-pages': 'browser_finance_pages.js', 'template': 'browser_template.js',
           'finance-audit': 'browser_finance_audit.js', 'finance-reversal': 'browser_finance_reversal.js',
           **dict.fromkeys(REFUND_DRAFTS, 'browser_finance_targeted.js'),
           **dict.fromkeys(('finance-editor', 'finance-conflict'), 'browser_finance_editor.js'),
           'usability': 'browser_usability.js', 'keyboard': 'browser_keyboard.js', 'ime': 'browser_ime.js',
           'dpi': 'browser_dpi.js', **dict.fromkeys(('pdf-tools', 'pdf-offline', 'pdf-setup'), 'browser_pdf_tools.js'),
           **dict.fromkeys(PDF_VIEWPORTS, 'browser_pdf_layout.js')}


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


def check_requests(case, responses, tasks, reads, protected):
    if case in PDF_VIEWPORTS:
        allowed = {('/', 200), ('/favicon.ico', 204), ('/pdf-tools/capabilities', 200),
                   ('/pdf-tools/preview', 200), ('/pdf-tools/inspect', 200), ('/pdf-tools/image-proof', 200)}
        # 24 other PDF inputs across the catalog, three OCR estimates and
        # three more originals in the switch/reuse flows. Short first files
        # get their dimensions directly from preview.
        if (tasks or protected or set(responses) - allowed or responses['/', 200] != 1
                or responses['/pdf-tools/preview', 200] < 24 or responses['/pdf-tools/inspect', 200] != 30):
            raise RuntimeError(f'Unexpected PDF layout test requests: {responses}')
        return
    if case == 'pdf-offline':
        expected = Counter({('/', 200): 1, ('/pdf-tools/preview', 200): 43,
                            ('/pdf-tools/delete', 200): 4, ('/pdf-tools/inspect', 200): 4,
                            ('/pdf-tools/compress', 200): 1, ('/pdf-tools/image-proof', 200): 2,
                            ('/pdf-tools/image-pdf', 200): 1, ('/pdf-tools/layout-proof', 200): 2,
                            ('/pdf-tools/capabilities', 200): 1,
                            ('/pdf-tools/organize', 200): 1, ('/pdf-tools/crop', 200): 2,
                            ('/pdf-tools/tile', 200): 1, ('/pdf-tools/stamp', 200): 2, ('/quit', 204): 1})
        responses.pop(('/favicon.ico', 204), None)
        responses.pop(('/pdf-tools/progress', 200), None)
        if responses != expected or protected != [True] or tasks:
            raise RuntimeError(f'Unexpected standalone PDF requests or download headers: {responses}')
        return
    # Allow only the expected stale revision and the rejected over-refund after rebase.
    failures = {key: n for key, n in responses.items() if key[1] != 200}
    conflict = case in ('conflict', 'finance-pages', 'finance-conflict')
    expected_errors = {('/results/revisions', 409): 1} if conflict else {}
    if case == 'finance-conflict':
        expected_errors['/results/revisions', 422] = 1
    if failures != expected_errors:
        raise RuntimeError(f'{case}: unexpected HTTP errors {failures}')
    loads = {'export': 2, 'draft': 3, 'quality': 2, 'duplicates': 2, 'finance-pages': 3}.get(case, 1)
    batch = case in ('batch', 'duplicates', 'finance')
    single = not batch and case not in ('dpi', 'pdf-tools', 'pdf-setup')
    exact = {'/': loads, '/auth/local-session': loads, '/llm/config/status': loads,
             '/source/sheets': int(single), '/upload': int(single), '/llm/parse': int(single),
             '/llm/parse/batch': int(batch), '/export/excel': int(case == 'export'),
             '/results/revisions': {'export': 1, 'conflict': 2, 'quality': 1, 'usability': 1,
                                    'keyboard': 2, 'ime': 2, 'finance-pages': 3, 'finance-audit': 2,
                                    'finance-reversal': 3, 'finance-editor': 1, 'finance-conflict': 2}.get(case, 0),
             '/results/revisions/plan': int(conflict), '/task/*/cancel': int(case == 'batch'),
             '/batches/*/retry': 2 if case == 'batch' else 0}
    if case == 'duplicates':
        exact.update({'/results/duplicates/groups': 3, '/results/duplicates/detail': 2,
                      '/results/duplicates/decide': 2, '/results/duplicates/export': 2})
    if case == 'finance':
        exact.update({'/results/duplicates/groups': 2, '/results/duplicates/detail': 1,
                      '/results/duplicates/decide': 0, '/results/duplicates/export': 0})
    if case == 'finance-audit':
        exact.update({'/task/*/result/quality': 10, '/task/*/versions': 1})
    if case in REFUND_DRAFTS:
        exact.update({'/task/*/result/quality': 4 + REFUND_DRAFTS[case], '/task/*/versions': 0})
    if case == 'finance-editor':
        # Two editor opens, three searches, three suggestions, one checked write and four ledger reads.
        exact.update({'/task/*/result/quality': 13, '/task/*/versions': 1})
    if case == 'finance-conflict':
        # Four ledger views (including v1 history), two opens, two suggestions, two filters and two checked writes.
        exact.update({'/task/*/result/quality': 12, '/task/*/versions': 2})
    if case == 'finance-reversal':
        # Two views per ledger, v0–v4 plus the restored snapshot and its predecessor.
        exact.update({'/task/*/result/quality': 14, '/task/*/versions': 5, '/task/*/diff': 1,
                      '/results/rollback': 1})
    if case == 'template':
        exact.update({'/autofill/sheets': 1, '/autofill/preview': 3, '/autofill': 1, '/download/*': 1})
    if case in ('ime', 'dpi'):
        exact.update({'/tasks': 2 if case == 'ime' else 0, '/llm/test': 0, '/llm/config/save': 0, '/llm/config': 0})
    if case in ('pdf-tools', 'pdf-setup'):
        exact.update({'/pdf-tools': 1, '/pdf-tools/preview': 2,
                      '/pdf-tools/organize': 1, '/llm/test': 0, '/llm/config/save': 0, '/llm/config': 0})
    else:
        exact['/pdf-tools'] = 0
    for path, expected in exact.items():
        if responses[path, 200] != expected:
            raise RuntimeError(f'{case}: expected {expected} successful requests for {path}, got {responses[path, 200]}')
    files = {'export': 1, 'template': 1, 'pdf-tools': 1, 'pdf-setup': 1, 'duplicates': 2, 'finance-audit': 2,
             **dict.fromkeys(REFUND_DRAFTS, 2)}.get(case, 0)
    if len(protected) != files or not all(protected):
        raise RuntimeError(f'{case}: expected {files} protected attachments without private URL parameters')
    if case in ('dpi', 'pdf-tools', 'pdf-setup'):
        if tasks:
            raise RuntimeError(f'The {case} scenario must not open tasks')
        return
    if case == 'batch':
        check_batch(reads)
        return
    pages = {'conflict': 2, 'quality': 2, 'template': 0, 'duplicates': 0, 'finance': 0,
             'usability': 1, 'keyboard': 0, 'ime': 0, 'finance-audit': 0, 'finance-reversal': 0,
             'finance-editor': 0, 'finance-conflict': 0, **dict.fromkeys(REFUND_DRAFTS, 0)}.get(case, 3)
    count = 1 if single else 2
    if (len(tasks) != count or responses['/task/*/result', 200] < loads * count
            or responses['/task/*/result/page', 200] < pages):
        raise RuntimeError(f'{case}: expected repeated reads of the same tasks')
    if case == 'finance-pages':
        from backend.database import ParseTask, ResultRevision, SessionLocal
        with SessionLocal() as db:
            task = next(iter(tasks))
            revision = db.get(ResultRevision, task)
            rows = json.loads(db.get(ParseTask, task).result_json)['rows']
            payments = {0: '110', 10: '85', 20: '105'}
            if (responses['/task/*/result/quality', 200] < 11 or not revision or revision.version != 3
                    or [str(row['Payment']) for row in rows] != [payments.get(i, '100') for i in range(305)]
                    or json.loads(revision.metadata_json)['pending'] != [0, 10, 20]):
                raise RuntimeError('Incorrect installment reviews, saved amounts or version after merge')
    if case in ('finance-editor', 'finance-conflict'):
        from backend.database import ParseTask, ResultRevision, SessionLocal
        with SessionLocal() as db:
            task = next(iter(tasks))
            revision = db.get(ResultRevision, task)
            rows = json.loads(db.get(ParseTask, task).result_json)['rows']
            expected = 'B-02:40, C-03:0.25' if conflict else '=A-01:15.25, B-02:25'
            if (not revision or revision.version != (2 if conflict else 1) or
                    [(i, row['Original']) for i, row in enumerate(rows) if row.get('Original')] !=
                    [(5, 'B-02:20.50, =A-01:50.25'), (6, expected)]):
                raise RuntimeError('Expected one saved refund split and an unchanged earlier refund')
            if conflict and [rows[i]['Paid'] for i in (2, 4)] != ['50.25', '60.25']:
                raise RuntimeError('A refund edit overwrote the concurrent payment changes')
    if case in ('usability', 'keyboard', 'ime'):
        from backend.database import ParseTask, ResultRevision, SessionLocal
        with SessionLocal() as db:
            task = next(iter(tasks))
            rows = json.loads(db.get(ParseTask, task).result_json)['rows']
            if case in ('keyboard', 'ime'):
                revision = db.get(ResultRevision, task)
                ids = ({9: 'segment\nentry', 239: 'expanded\nentry'} if case == 'keyboard'
                       else dict.fromkeys((0, 2, 4), '中文'))
                expected = [(ids.get(i, f'R{i:03}'), 'invalid' if i in (9, 239, 304) else str(i)) for i in range(305)]
                if (responses['/task/*/result', 200] < 2 or not revision or revision.version != 2 or
                        [(row['ID'], str(row['Amount'])) for row in rows] != expected):
                    raise RuntimeError(f'{case}: unexpected revision, edited value or neighbouring record')
            elif len(rows) != 305 or [str(row['Amount']) for row in rows[:2]] != ['128.75', '1']:
                raise RuntimeError('Keyboard edit or cancellation was not preserved in the saved result')
    if case == 'quality':
        from backend.database import ResultRevision, SessionLocal
        with SessionLocal() as db:
            revision = db.get(ResultRevision, next(iter(tasks)))
            if (responses['/task/*/result/quality', 200] < 8 or not revision or revision.version != 1
                    or json.loads(revision.metadata_json)['confirmed'] != [239]):
                raise RuntimeError('Missing review, unexpected version or incorrect global row')


def run_flow(binary, case, root, app):
    from backend import local_config
    from backend.unified import application
    from tests.isolated_runtime import offline_network
    from tests.browser_fixtures import check_downloads, inputs

    responses = Counter()
    tasks = set()
    requested = False
    parsed = asyncio.Queue()
    protected = []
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
        if path == '/_smoke/parsed':
            # Edge accelerates JS timers while the real worker runs on wall
            # time. Synchronize the driver without changing any app response.
            try:
                await asyncio.wait_for(parsed.get(), timeout=5)
                status = 204
            except asyncio.TimeoutError:
                status = 408
            await send({'type': 'http.response.start', 'status': status, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})
            return
        if download := re.fullmatch(r'/_smoke/download/(xlsx|csv|json|pdf)', path):
            # Virtual timers may elapse before the Windows download manager
            # renames its partial file. Only the test server has this route.
            for _ in range(100):
                if any(downloads.glob('*.' + download[1])):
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

        if path.startswith('/download/'):
            path = '/download/*'
        if case == 'finance-pages' and path == '/task/*/result':
            if dict(scope['headers']).get(b'x-a23-preview') != b'1':
                raise RuntimeError('Unexpected full result read during paged installment review')

        async def record(message):
            if message['type'] == 'http.response.start':
                responses[path, message['status']] += 1
                if path == '/task/*/cancel' and message['status'] == 200 and scope['query_string'] == b'queued_only=true':
                    cancelled.set()
                if (path in ('/export/excel', '/results/duplicates/export', '/download/*', '/pdf-tools/organize') or
                        (path == '/task/*/result/quality' and b'content-disposition' in dict(message['headers']))):
                    headers = dict(message['headers'])
                    query = parse_qs(scope['query_string'].decode('ascii'), keep_blank_values=True)
                    expected = {'task_id': list(tasks)} if path == '/export/excel' else {}
                    protected.append(
                        query == expected and b'sandbox' in headers.get(b'content-security-policy', b'')
                        and b'no-store' in headers.get(b'cache-control', b'')
                        and headers.get(b'x-content-type-options') == b'nosniff'
                        and headers.get(b'content-disposition', b'').startswith(b'attachment;'))
            # Regression for the final reload after saving version 3. Split a real
            # HTTP response before <html> so documentElement stays null for several
            # poll intervals. Only the browser load event may release the driver.
            if (case == 'finance-pages' and path == '/' and responses['/', 200] == 3
                    and message['type'] == 'http.response.body' and message['body'].startswith(b'<!DOCTYPE html>')):
                cut = message['body'].index(b'<html')
                await send(dict(message, body=message['body'][:cut], more_body=True))
                await asyncio.sleep(0.2)
                message = dict(message, body=message['body'][cut:])
            await send(message)

        if case == 'finance-audit' and path == '/results/revisions' and not responses[path, 200]:
            # Simulate a previous engine on the first write only. All reads,
            # comparisons and exports use the installed engine and real DB.
            from backend import finance
            with patch.object(finance, 'ENGINE_VERSION', '0.9.0'):
                await app(scope, receive, record)
        else:
            await app(scope, receive, record)
        if path in ('/llm/parse', '/llm/parse/batch', '/batches/*/retry'):
            # FastAPI has sent the submission response and awaited all its
            # BackgroundTasks. Each sequential retry gets its own signal.
            parsed.put_nowait(None)

    flow = Path(__file__).with_name('browser_flow.js').read_bytes()
    extra = Path(__file__).with_name(SCRIPTS[case]).read_bytes() if SCRIPTS[case] else b''
    if case == 'pdf-offline':
        from zipfile import ZipFile
        for group in ('batch', 'session', 'images', 'marks', 'pages'):
            extra += b'\n' + Path(__file__).with_name(f'browser_pdf_{group}.js').read_bytes()
        samples = DEMO.parent / 'qa-a23' / 'ppddff-review' / '离线复测样本.zip'
        if samples.is_file():
            with ZipFile(samples) as z:
                for key, name in (('A', 'three-pages'), ('B', 'another-three')):
                    extra = extra.replace(f'__BATCH_{key}__'.encode(), b64encode(z.read(f'06/{name}.pdf')))
        else:
            extra = extra.replace(b'__BATCH_A__', b'__FIXTURE__').replace(b'__BATCH_B__', b'__FIXTURE__')
    script = flow.replace(b'/*__SCENARIO__*/', extra).replace(b'__CASE__', case.encode())
    standalone = case == 'pdf-offline' or case in PDF_VIEWPORTS
    fixture = 'pdf-tools' if standalone or case == 'pdf-setup' else case
    for name, content in inputs(fixture).items():
        script = script.replace(f'__{name}__'.encode(), b64encode(content))
    if not standalone:
        page = (DEMO / 'demo.html').read_bytes()
        (root / 'demo.html').write_bytes(page.replace(b'<title>', b'<script>' + script + b'</script><title>', 1))
    with (offline_network(), patch.object(application, 'PROJECT_ROOT', root),
          patch.object(local_config, 'CONFIG_PATH', root / 'no-model.json') if case == 'pdf-setup' else nullcontext(),
          batch_reader(cancelled, reads) if case == 'batch' else nullcontext(),
          socket.socket() as listener, ThreadPoolExecutor() as worker):
        listener.bind(('127.0.0.1', 0))
        listener.listen(8)
        host, port = listener.getsockname()
        if standalone:
            sys.path.insert(0, str(DEMO.parent / 'windows-pack' / 'offline_pdf'))
            try:
                from launcher import OfflinePDF
            finally:
                sys.path.pop(0)
            app = OfflinePDF(port, cancelled.set)
            app.html = app.html.replace('<title>', '<script>' + script.decode() + '</script><title>', 1)
        config = uvicorn.Config(monitor, host=host, port=port, ws='none', proxy_headers=False,
                                lifespan='off' if standalone else 'auto',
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
                    if run_browser(binary, Path(folder), f'http://{host}:{port}', downloads, case):
                        break
                if requested:
                    raise RuntimeError('Browser returned an empty DOM after reaching the app')
            else:
                raise RuntimeError('Browser failed to reach loopback in three isolated launches')
        finally:
            cancelled.set()  # Unblock the worker even when a browser assertion fails.
            server.should_exit = True
            serving.result(timeout=12)
    check_requests(case, responses, tasks, reads, protected)
    if case in PDF_VIEWPORTS:
        if list(downloads.iterdir()):
            raise RuntimeError('The layout check should not download any files')
    else:
        check_downloads(fixture, downloads)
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
