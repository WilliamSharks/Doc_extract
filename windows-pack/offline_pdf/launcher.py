"""Run just the PDF workspace on a private loopback port, without the extraction app."""
import errno
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import secrets
import socket
import sys


def offline_only(event, args):
    """Reject outbound Python socket calls, including DNS lookups for model downloads."""
    if not event.startswith("socket."):
        return
    if event in {"socket.connect", "socket.sendto", "socket.bind"}:
        target = args[1]
        name = target[0] if isinstance(target, tuple) else target
    elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        name = args[0]
    else:
        return
    # Windows implements asyncio socket pairs with loopback TCP connections.
    if name not in ("127.0.0.1", "::1", b"127.0.0.1", b"::1"):
        raise PermissionError("This PDF app works offline only.")


def _prepare_streams():
    """A windowed EXE may have inherited pipes, a parent console or no standard handles."""
    if sys.platform == "win32" and sys.stdout is None:
        import ctypes
        import msvcrt

        kernel = ctypes.windll.kernel32
        kernel.GetStdHandle.restype = ctypes.c_void_p
        handle = kernel.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if handle and kernel.GetFileType(ctypes.c_void_p(handle)) in (1, 3):  # disk or pipe
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            sys.stdout = open(fd, "w", encoding="utf-8", closefd=False)
        elif "--no-browser" in sys.argv or "--console" in sys.argv:
            # Only an explicit interactive debug launch can create a console.
            if (kernel.AttachConsole(-1) or kernel.GetConsoleWindow()
                    or ("--no-browser" not in sys.argv and kernel.AllocConsole())):
                sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
                sys.stderr = sys.stdout
    # Uvicorn and third-party modules can call isatty() even without logging.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    if sys.stdin is None:
        sys.stdin = open(os.devnull, "r")


if __name__ == "__main__":
    sys.addaudithook(offline_only)
    _prepare_streams()

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "demo"))

import uvicorn
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.datastructures import Headers

from backend.pdf_tools import MAX_INPUT, PROJECT_ROOT, router


HOST = "127.0.0.1"
DEFAULT_PORT = 18423
INSTANCE_HEADER = "X-Offline-PDF-Toolbox"
INSTANCE_VERSION = "standalone-v1"
SESSION_META = '<meta name="pdf-session" content="">'


class OfflinePDF:
    """Use an in-memory session per launch. Do not share cookies with the main app."""
    def __init__(self, port, stop):
        self.host = f"{HOST}:{port}"
        self.origin = f"http://{self.host}"
        self.session = secrets.token_urlsafe(32)
        source = (PROJECT_ROOT / "pdf-tools.html").read_text(encoding="utf-8")
        if source.count(SESSION_META) != 1:
            raise RuntimeError("Missing offline session marker")
        self.html = source.replace(SESSION_META, f'<meta name="pdf-session" content="{self.session}">')
        self.stop = stop
        self.tools = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        self.tools.include_router(router)

        @self.tools.exception_handler(RequestValidationError)
        async def invalid(_request, _error):
            return JSONResponse({"detail": "请检查文件和参数。"}, 422)

    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        method, path = scope["method"], scope["path"]
        peer = scope.get("client")

        async def reply(message):
            if message["type"] == "http.response.start":
                headers = message["headers"]
                headers.extend([(b"cache-control", b"private, no-store"),
                                (b"x-content-type-options", b"nosniff"),
                                (b"cross-origin-resource-policy", b"same-origin"),
                                (b"referrer-policy", b"no-referrer")])
                if any(key == b"content-disposition" for key, _ in headers):
                    headers.append((b"content-security-policy", b"default-src 'none'; sandbox"))
            await send(message)

        # Validate the peer, Host, origin, session and body length before parsing uploads.
        if not peer or peer[0] != HOST or headers.getlist("host") != [self.host]:
            response = Response(status_code=403)
        elif method == "GET" and path == "/":
            response = HTMLResponse(self.html, headers={"Content-Security-Policy": "frame-ancestors 'none'"})
        elif method == "GET" and path == "/favicon.ico":
            response = Response(status_code=204, headers={INSTANCE_HEADER: INSTANCE_VERSION})
        elif method != "POST" or not (path.startswith("/pdf-tools/") or path == "/quit"):
            response = Response(status_code=404)
        elif (headers.getlist("origin") != [self.origin]
              or len(headers.getlist("x-pdf-session")) != 1
              or not secrets.compare_digest(headers["x-pdf-session"].encode(), self.session.encode())):
            response = Response(status_code=403)
        elif path == "/quit":
            self.stop()
            response = Response(status_code=204)
        elif ("transfer-encoding" in headers or len(headers.getlist("content-length")) != 1
              or not headers["content-length"].isascii() or not headers["content-length"].isdigit()
              or len(headers["content-length"]) > 10 or int(headers["content-length"]) > MAX_INPUT + 1024**2):
            response = JSONResponse({"detail": "文件合计不得超过 64 MiB。"}, 413)
        elif headers.get("content-type", "").split(";")[0].strip().lower() != "multipart/form-data":
            response = Response(status_code=415)
        else:
            return await self.tools(scope, receive, reply)
        await response(scope, receive, reply)


def _already_running():
    # Probe only the fixed loopback origin. Do not fetch the page with its
    # session token, consult proxy settings, or follow a redirect.
    connection = HTTPConnection(HOST, DEFAULT_PORT, timeout=0.8)
    try:
        connection.request("GET", "/favicon.ico", headers={"Connection": "close"})
        with connection.getresponse() as response:
            return response.status == 204 and response.getheader(INSTANCE_HEADER) == INSTANCE_VERSION
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def _listen(random_port, reuse_running=False):
    # localStorage is scoped to the origin. Keep the successful socket open
    # through startup so another launch cannot take the port after a probe.
    if not random_port:
        try:
            return socket.create_server((HOST, DEFAULT_PORT))
        except OSError as exc:
            # Windows can also reserve ports or deny an exclusive bind.
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES, getattr(errno, "WSAEACCES", errno.EACCES)):
                raise
            if reuse_running and _already_running():
                return None
    return socket.create_server((HOST, 0))


def _open_toolbox(url, interactive):
    try:
        os.startfile(url)
    except (AttributeError, OSError):
        if interactive:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f"请在浏览器中打开本机地址\n{url}", "本地 PDF 工具箱", 0x40)
        else:
            print("请在浏览器中打开上方本机地址。", flush=True)


def _start_tray(url, stop):
    try:
        from windows_tray import Tray
        return Tray(url, lambda: _open_toolbox(url, True), stop)
    except Exception:
        # Explorer might be unavailable. Keep a visible way to stop the service.
        import ctypes
        if ctypes.windll.kernel32.AllocConsole():
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            sys.stderr = sys.stdout
        return None


def main():
    open_browser = "--no-browser" not in sys.argv
    interactive = sys.platform == "win32" and open_browser and "--console" not in sys.argv
    random_port = not open_browser or "--random-port" in sys.argv or os.getenv("PDF_TOOLS_RANDOM_PORT") == "1"
    tray = None

    def stop():
        server.should_exit = True

    class LocalServer(uvicorn.Server):
        async def startup(self, sockets=None):
            nonlocal tray
            await super().startup(sockets)
            if not self.started:
                return
            url = app.origin + "/"
            if interactive:
                tray = _start_tray(url, stop)
            print(f"本地 PDF 工具箱已启动   {url}", flush=True)
            if not tray:
                print("文件仅在本机处理。使用时请保留此窗口，结束后选择「退出程序」或按 Ctrl+C。", flush=True)
            if open_browser:
                _open_toolbox(url, interactive)

    listener = _listen(random_port, reuse_running=interactive)
    if listener is None:
        _open_toolbox(f"http://{HOST}:{DEFAULT_PORT}/", interactive)
        return
    with listener:
        port = listener.getsockname()[1]
        app = OfflinePDF(port, stop)
        server = LocalServer(uvicorn.Config(
            app, host=HOST, port=port, ws="none", http="h11",
            loop="asyncio", interface="asgi3", lifespan="off", proxy_headers=False,
            server_header=False, access_log=False, log_level="warning",
        ))
        try:
            server.run(sockets=[listener])
        finally:
            if tray:
                tray.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
