"""Optional Windows smoke: python -B -W default demo/tests/browser_smoke.py."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch

import uvicorn


DEMO = Path(__file__).resolve().parents[1]
# Watch before any product script runs. Only the temporary copy gets this probe.
WATCH = """
<script>
(() => {
  const root = document.documentElement;
  root.dataset.smoke = "loading";
  const fail = () => { root.dataset.smoke = "error"; };
  addEventListener("error", fail, true);
  addEventListener("unhandledrejection", fail);
  addEventListener("securitypolicyviolation", fail);
  const original = console.error;
  console.error = (...args) => { fail(); original.apply(console, args); };
  addEventListener("load", function check() {
    if (root.dataset.smoke === "error") return;
    if (document.title === "Smart Document Extraction" &&
        document.querySelector("#a23AccessToken:disabled") &&
        document.querySelector("#llmGatewayStatus.ok")?.offsetWidth > 0) {
      root.dataset.smoke = "ready";
    } else setTimeout(check, 100);
  });
})();
</script>
"""


def browser_path():
    for name in (r'Microsoft\Edge\Application\msedge.exe', r'Google\Chrome\Application\chrome.exe'):
        for key in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
            if key in os.environ and (path := Path(os.environ[key]) / name).is_file():
                return path
    raise SystemExit('No Windows Edge or Chrome found. This optional smoke requires an existing browser.')


def run_browser(binary, root, origin):
    env = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'PATH') if key in os.environ}
    env.update({key: str(root) for key in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA')})
    # Route requests outside this exact test origin into a non-listening socket.
    with socket.socket() as sink:
        sink.bind(('127.0.0.1', 0))
        command = [binary, '--headless=new', f'--user-data-dir={root / "profile"}', '--no-first-run',
                   '--no-default-browser-check', '--disable-background-networking', '--disable-extensions',
                   '--disable-sync', '--disable-component-update', '--disable-breakpad', '--disable-crash-reporter',
                   '--disable-crashpad-for-testing', '--timeout=5000',
                   '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                   f'--proxy-server=http://127.0.0.1:{sink.getsockname()[1]}', '--proxy-bypass-list=<-loopback>;' + origin,
                   '--dump-dom', '--virtual-time-budget=5000', origin + '/']
        result = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=25, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
    marker = re.search(rb'<html\b[^>]*\bdata-smoke="(\w+)"', result.stdout[:1024])
    if result.stdout.strip() == b'<html><head></head><body></body></html>':
        return False
    if not marker or marker[1] != b'ready':
        status = marker[1].decode() if marker else 'no instrumented DOM'
        raise RuntimeError(f'Browser smoke failed ({status})')
    return True


def main():
    binary = browser_path()
    temp = (DEMO.parent / 'qa-a23' / 'tmp').resolve()
    if not temp.is_relative_to(DEMO.parent):
        raise RuntimeError('The smoke test requires an in-workspace temporary directory')
    temp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(temp)
    sys.path.insert(0, str(DEMO))
    from tests.isolated_runtime import TEST_ROOT, load_test_app

    app = load_test_app().app
    from backend.unified import application

    responses = set()
    requested = False

    async def monitor(scope, receive, send):
        nonlocal requested
        if scope['type'] == 'http':
            requested = True

        async def record(message):
            if message['type'] == 'http.response.start':
                responses.add((scope['path'], message['status']))
            await send(message)

        await app(scope, receive, record)

    page = (DEMO / 'demo.html').read_bytes()
    (TEST_ROOT / 'demo.html').write_bytes(page.replace(b'<head>', b'<head>' + WATCH.encode(), 1))
    with patch.object(application, 'PROJECT_ROOT', TEST_ROOT), socket.socket() as listener, ThreadPoolExecutor() as worker:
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
                with tempfile.TemporaryDirectory(dir=TEST_ROOT) as folder:
                    if run_browser(binary, Path(folder), f'http://{host}:{port}'):
                        break
                if requested:
                    raise RuntimeError('Browser returned an empty DOM after reaching the app')
            else:
                raise RuntimeError('Browser failed to reach loopback in three isolated launches')
        finally:
            server.should_exit = True
            serving.result(timeout=12)
    required = {('/', 200), ('/auth/local-session', 200), ('/llm/config/status', 200)}
    if not required <= responses or any(status != 200 for _, status in responses):
        raise RuntimeError('Expected successful page load, local session and configuration responses')
    print(f'{binary.name} OK on attempt {attempt}, page, local session and model settings loaded without page errors.')


if __name__ == '__main__':
    main()
