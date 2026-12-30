"""Trusted keyboard input for the isolated Windows browser smoke, over anonymous pipes."""
import json
import os
import re
import subprocess
import time
from contextlib import ExitStack, suppress


_POLL = """(() => {
  const d = document.documentElement.dataset;
  const key = d.press, viewport = d.viewport, ime = d.ime, wheel = d.wheel;
  if (key) delete d.press;
  if (viewport) delete d.viewport;
  if (ime) delete d.ime;
  if (wheel) delete d.wheel;
  return {key, viewport, ime, wheel, step:d.step, status:d.smoke, reload:d.reload === "1"};
})()"""


def _reload_main_frame(call, read_message, loaded, frame, loader):
    """Pause DOM polling until a new document has loaded in the same main frame."""
    # call() consumes events while waiting for the command reply. The new load
    # can arrive on either side of that reply. Exclude prior loads and iframes.
    previous = loaded.copy()
    call('Page.reload', loaderId=loader)
    while True:
        for frame_id, loader_id in loaded - previous:
            if frame_id == frame and loader_id and loader_id != loader:
                return loader_id
        read_message()  # Same deadline, console and exception checks as the first load.


def _press(call, chord):
    shifted = chord in ('Shift+Tab', 'Shift+Enter')
    key = chord.removeprefix('Shift+') if shifted else chord
    code = {'Tab': 9, 'Enter': 13, 'Escape': 27, 'ArrowLeft': 37, 'ArrowRight': 39}[key]
    method = 'Input.dispatchKeyEvent'
    # CDP's Shift flag (8) must also be present on the main key's release.
    event = dict(key=key, code=key, windowsVirtualKeyCode=code, nativeVirtualKeyCode=code,
                 modifiers=8 if shifted else 0)
    if shifted:
        shift = dict(key='Shift', code='ShiftLeft', location=1, windowsVirtualKeyCode=16, nativeVirtualKeyCode=16)
        call(method, type='rawKeyDown', modifiers=8, **shift)
    try:
        if key == 'Enter':
            call(method, type='keyDown', text='\r', **event)
        else:
            call(method, type='rawKeyDown', **event)
        call(method, type='keyUp', **event)
    finally:
        if shifted:
            call(method, type='keyUp', modifiers=0, **shift)


def run_with_keys(command, root, env, origin, *, initial_viewport='desktop', english=False):
    """Launch the disposable browser with the smoke runner's existing isolation flags."""
    import _winapi
    import msvcrt

    if not re.fullmatch(r'http://127\.0\.0\.1:[0-9]+', origin):
        raise ValueError('Keyboard smoke requires a loopback HTTP origin')
    # Edge checks that --user-data-dir differs from the Windows default profile.
    # In an isolated home it needs real AppData folders to make that comparison.
    home = root / 'Home'
    local, roaming = home / 'AppData' / 'Local', home / 'AppData' / 'Roaming'
    local.mkdir(parents=True)
    roaming.mkdir(parents=True)
    env = dict(env, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(local), APPDATA=str(roaming),
               HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):])
    with ExitStack() as parent:
        with ExitStack() as child:
            reader, outgoing = os.pipe()
            parent.callback(os.close, reader)
            child.callback(os.close, outgoing)
            incoming, writer = os.pipe()
            child.callback(os.close, incoming)
            parent.callback(os.close, writer)
            handles = [msvcrt.get_osfhandle(fd) for fd in (incoming, outgoing)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            startup = subprocess.STARTUPINFO(lpAttributeList={'handle_list': handles})
            args = [*command, '--remote-debugging-pipe',
                    f'--remote-debugging-io-pipes={handles[0]},{handles[1]}', 'about:blank']
            process = subprocess.Popen(args, cwd=root, env=env, startupinfo=startup,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)

        step = 'launch'
        deadline = time.monotonic() + (30 if initial_viewport == 'desktop' else 65)
        channel = msvcrt.get_osfhandle(reader)
        buffer = bytearray()
        serial = 0
        session = None
        loaded = set()

        def read_message():
            # CDP pipe messages end with NUL. Poll before reading to bound hung browsers.
            start = 0
            while (end := buffer.find(b'\0', start)) < 0:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'Keyboard smoke timed out at {step}')
                available, _ = _winapi.PeekNamedPipe(channel, 0)
                if not available:
                    time.sleep(0.005)
                    continue
                start = len(buffer)
                buffer.extend(os.read(reader, available))
            message = json.loads(buffer[:end])
            del buffer[:end + 1]
            method = message.get('method')
            if method in ('Runtime.exceptionThrown', 'Runtime.consoleAPICalled'):
                raise RuntimeError(f'Keyboard smoke received {method} at {step}')
            if method == 'Page.lifecycleEvent' and message['params']['name'] == 'load':
                loaded.add((message['params']['frameId'], message['params']['loaderId']))
            return message

        def call(method, **params):
            nonlocal serial
            serial += 1
            request = dict(id=serial, method=method, params=params)
            if session:
                request['sessionId'] = session
            os.write(writer, json.dumps(request).encode() + b'\0')
            while (reply := read_message()).get('id') != serial:
                pass
            if 'error' in reply or 'exceptionDetails' in reply['result']:
                if 'error' in reply:
                    reason = f"CDP error {reply['error']['code']}"
                else:
                    details = reply['result']['exceptionDetails']
                    reason = details.get('exception', {}).get('className', 'JavaScript exception')
                raise RuntimeError(f'Keyboard smoke failed in {method} at {step} ({reason})')
            return reply['result']

        def evaluate(expression):
            return call('Runtime.evaluate', expression=expression, returnByValue=True)['result']['value']

        def resize(viewport):
            # Keep the same physical content area when scaling the laptop viewport.
            if isinstance(viewport, tuple):
                width, height = viewport
                scale = 1
            elif viewport in ('desktop', 'narrow'):
                call('Emulation.setEmulatedMedia', features=[])
                width, height = (1024, 768) if viewport == 'desktop' else (390, 844)
                scale = 1
            else:
                match = re.fullmatch(r'(dpi|forced)(125|150|175|200)', viewport)
                if not match:
                    raise ValueError('Unexpected browser viewport')
                scale = int(match[2]) / 100
                width, height = round(1366 / scale), round(768 / scale)
                contrast = 'active' if match[1] == 'forced' else 'none'
                call('Emulation.setEmulatedMedia', features=[
                    dict(name='forced-colors', value=contrast),
                    dict(name='prefers-color-scheme', value='dark' if scale == 1.75 else 'light')])
            call('Emulation.setDeviceMetricsOverride', width=width, height=height, deviceScaleFactor=scale, mobile=False)

        try:
            target = call('Target.createTarget', url='about:blank')['targetId']
            session = call('Target.attachToTarget', targetId=target, flatten=True)['sessionId']
            resize(initial_viewport)
            call('Page.bringToFront')
            call('Page.enable')
            call('Runtime.enable')
            call('Page.setLifecycleEventsEnabled', enabled=True)
            step = 'navigate'
            navigation = call('Page.navigate', url=origin + ('/#en' if english else '/'))
            if 'errorText' in navigation:
                raise RuntimeError('Keyboard smoke navigation failed')
            # The load notification can precede the navigation reply. Exclude
            # the initial about:blank page by matching the navigation's loader.
            frame, loader = navigation['frameId'], navigation['loaderId']
            while (frame, loader) not in loaded:
                read_message()
            while True:
                state = evaluate(_POLL)
                step = state.get('step', 'page')
                if state.get('status') in ('ready', 'failed'):
                    html = evaluate('document.documentElement.cloneNode(false).outerHTML')
                    break
                if state['reload']:
                    loader = _reload_main_frame(call, read_message, loaded, frame, loader)
                elif viewport := state.get('viewport'):
                    resize(viewport)
                elif wheel := state.get('wheel'):
                    call('Input.dispatchMouseEvent', type='mouseWheel', x=430, y=110, deltaX=0,
                         deltaY={'down': 2048, 'up': -2048}[wheel])
                elif state.get('ime') == 'begin':
                    call('Input.imeSetComposition', text='zhong', selectionStart=5, selectionEnd=5)
                elif state.get('ime') == 'commit':
                    call('Input.insertText', text='中文')
                elif key := state.get('key'):
                    _press(call, key)
                else:
                    time.sleep(0.025)
        finally:
            if process.poll() is None:
                with suppress(OSError):
                    os.write(writer, b'{"id":0,"method":"Browser.close"}\0')
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if process.returncode:
            raise RuntimeError(f'Keyboard smoke browser exited with code {process.returncode}')
        return html.encode('utf-8')
