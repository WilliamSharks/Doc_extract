"""Loopback-only standalone startup tests. Never launch a browser."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import errno
import io
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import unittest
from unittest.mock import Mock, call, patch

import httpx
from fastapi.testclient import TestClient

import launcher


class LauncherTests(unittest.TestCase):
    def test_preferred_port_reused_after_close_and_busy_port_falls_back(self):
        # Reserve a test-specific preferred port to avoid touching a user's service.
        with launcher._listen(True) as first:
            host, port = first.getsockname()
            self.assertEqual(host, "127.0.0.1")
            with patch.object(launcher, "DEFAULT_PORT", port), launcher._listen(False) as other:
                self.assertEqual(other.getsockname()[0], host)
                self.assertNotEqual(other.getsockname()[1], port)
        with patch.object(launcher, "DEFAULT_PORT", port), launcher._listen(False) as restarted:
            self.assertEqual(restarted.getsockname(), (host, port))

    def test_reserved_port_falls_back_but_random_mode_skips_it_entirely(self):
        with patch.object(socket, "create_server", side_effect=[PermissionError(errno.EACCES, "reserved"),
                                                               "fallback", "random"]) as bind:
            self.assertEqual(launcher._listen(False), "fallback")
            self.assertEqual(launcher._listen(True), "random")
            self.assertEqual(bind.call_args_list, [call(("127.0.0.1", 18423)),
                                                  call(("127.0.0.1", 0)), call(("127.0.0.1", 0))])

    def test_launch_modes_use_actual_port_in_console_browser_and_session(self):
        async def started(server, sockets):
            server.started = True

        def run(server, sockets):
            host, port = sockets[0].getsockname()
            self.assertEqual((server.config.host, server.config.port), (host, port))
            self.assertEqual(server.config.app.origin, f"http://{host}:{port}")
            asyncio.run(server.startup(sockets))

        for args, env, random_port, browser in (
            ([], "0", False, True),
            (["--no-browser"], "0", True, False),
            (["--console"], "0", False, True),
            (["--console", "--no-browser"], "0", True, False),
            (["--random-port"], "0", True, True),
            ([], "1", True, True),
        ):
            with (self.subTest(args=args, env=env), patch.object(sys, "argv", ["launcher", *args]),
                  patch.dict(os.environ, PDF_TOOLS_RANDOM_PORT=env),
                  patch.object(os, "startfile", create=True) as start,
                  patch.object(launcher.uvicorn.Server, "startup", started),
                  patch.object(launcher.uvicorn.Server, "run", run),
                  socket.create_server(("127.0.0.1", 0)) as listener,
                  patch.object(launcher, "_listen", return_value=listener) as listen,
                  patch.object(launcher, "_start_tray") as tray,
                  redirect_stdout(io.StringIO()) as output):
                url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
                launcher.main()
                interactive = sys.platform == "win32" and browser and "--console" not in args
                listen.assert_called_once_with(random_port, reuse_running=interactive)
                if interactive:
                    tray.assert_called_once()
                    self.assertEqual(tray.call_args.args[0], url)
                    tray.return_value.close.assert_called_once_with()
                else:
                    tray.assert_not_called()
                self.assertEqual(output.getvalue().splitlines()[0], f"本地 PDF 工具箱已启动   {url}")
                if browser:
                    start.assert_called_once_with(url)
                else:
                    start.assert_not_called()

    def test_other_program_on_preferred_port_is_never_opened_or_followed(self):
        for status, marker in [(204, None), (200, launcher.INSTANCE_VERSION),
                               (302, launcher.INSTANCE_VERSION), (204, "other")]:
            with (self.subTest(status=status, marker=marker), patch.object(launcher, "HTTPConnection") as connect,
                  launcher._listen(True) as occupied, patch.object(launcher, "DEFAULT_PORT", occupied.getsockname()[1])):
                response = connect.return_value.getresponse.return_value.__enter__.return_value
                response.status, response.getheader.return_value = status, marker
                with launcher._listen(False, reuse_running=True) as other:
                    self.assertNotEqual(other.getsockname(), occupied.getsockname())
                self.assertEqual(connect.call_args.args, occupied.getsockname())
                connect.return_value.request.assert_called_once_with("GET", "/favicon.ico", headers={"Connection": "close"})
                connect.return_value.close.assert_called_once_with()

    def test_headless_real_process_announces_accepts_probe_and_exits_without_ui(self):
        command = [sys.executable, "-B", "-X", "utf8", str(Path(launcher.__file__)), "--no-browser"]
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    try:
                        line = pool.submit(proc.stdout.readline).result(timeout=20).decode("utf-8").strip()
                    except BaseException:
                        proc.terminate()
                        raise
                match = re.fullmatch(r"本地 PDF 工具箱已启动   (http://127\.0\.0\.1:(\d+)/)", line)
                self.assertIsNotNone(match, line)
                url, port = match[1], int(match[2])
                with patch.object(launcher, "DEFAULT_PORT", port):
                    self.assertIsNone(launcher._listen(False, reuse_running=True))
                    if sys.platform == "win32":
                        with (patch.dict(os.environ, PDF_TOOLS_RANDOM_PORT="0"), patch.object(sys, "argv", ["launcher"]),
                              patch.object(launcher, "_start_tray") as tray, patch.object(os, "startfile") as start,
                              patch.object(launcher.uvicorn.Server, "run") as serve):
                            launcher.main()
                            start.assert_called_once_with(url)
                            tray.assert_not_called()
                            serve.assert_not_called()
                with httpx.Client(base_url=url, trust_env=False, timeout=5) as client:
                    marker = client.get("/favicon.ico")
                    self.assertEqual(marker.status_code, 204)
                    self.assertEqual(marker.headers[launcher.INSTANCE_HEADER], launcher.INSTANCE_VERSION)
                    self.assertEqual(client.get("/favicon.ico", headers={"Host": "wrong.invalid"}).status_code, 403)
                    token = re.search(r'<meta name="pdf-session" content="([\w-]+)">', client.get("/").text)[1]
                    self.assertNotIn(token, str(marker.headers))
                    self.assertEqual(client.post("/quit").status_code, 403)
                    headers = {"Origin": url.rstrip("/"), "X-PDF-Session": token}
                    self.assertEqual(client.post("/quit", headers=headers).status_code, 204)
                self.assertEqual(proc.wait(timeout=8), 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()

    @unittest.skipUnless(sys.platform == "win32", "Win32 notification area")
    def test_hidden_window_and_icon_cleanup_without_registering_a_real_icon(self):
        import windows_tray
        with patch.object(windows_tray.shell, "Shell_NotifyIconW", return_value=1) as notify:
            tray = windows_tray.Tray("http://127.0.0.1:18423/", Mock(), Mock())
            try:
                self.assertTrue(tray.hwnd)
                self.assertTrue(tray.worker.is_alive())
            finally:
                tray.close()
            self.assertEqual([args.args[0] for args in notify.call_args_list],
                             [windows_tray.NIM_ADD, windows_tray.NIM_DELETE])
            self.assertFalse(tray.worker.is_alive())
            self.assertIsNone(tray.hwnd)
        with patch.object(windows_tray.shell, "Shell_NotifyIconW", return_value=0):
            with self.assertRaises(OSError):
                windows_tray.Tray("http://127.0.0.1:18423/", Mock(), Mock())

    @unittest.skipUnless(sys.platform == "win32", "Win32 console handles")
    def test_windowed_streams_prefer_pipes_and_never_allocate_a_headless_console(self):
        import ctypes
        for args, pipe, parent, destination in [
                (["--no-browser"], True, False, 123),
                (["--no-browser"], False, True, "CONOUT$"),
                (["--no-browser", "--console"], False, False, os.devnull),
                (["--console"], False, False, "CONOUT$")]:
            with (self.subTest(args=args, pipe=pipe, parent=parent),
                  patch.object(sys, "argv", ["launcher", *args]),
                  patch.object(sys, "stdout", None), patch.object(sys, "stderr", None),
                  patch.object(sys, "stdin", None), patch.object(ctypes.windll, "kernel32") as kernel,
                  patch("msvcrt.open_osfhandle", return_value=123), patch("builtins.open") as opened):
                kernel.GetStdHandle.return_value = 42 if pipe else None
                kernel.GetFileType.return_value = 3
                kernel.AttachConsole.return_value = parent
                kernel.GetConsoleWindow.return_value = 0
                kernel.AllocConsole.return_value = 1
                launcher._prepare_streams()
                self.assertEqual(opened.call_args_list[0].args[0], destination)
                self.assertTrue(sys.stdout and sys.stderr and sys.stdin)
                if pipe:
                    kernel.AttachConsole.assert_not_called()
                else:
                    kernel.AttachConsole.assert_called_once_with(-1)
                self.assertEqual(kernel.AllocConsole.called, "--no-browser" not in args)

    @unittest.skipUnless(sys.platform == "win32", "Win32 notification area")
    def test_tray_menu_actions_without_opening_browser_or_touching_clipboard(self):
        import windows_tray
        tray = windows_tray.Tray.__new__(windows_tray.Tray)
        tray.url = "http://127.0.0.1:18423/"
        tray.open_toolbox, tray.stop = Mock(), Mock()
        with (patch.object(windows_tray, "_menu", side_effect=[1, 2, 3]),
              patch.object(windows_tray, "_copy_address") as copy):
            for _ in range(3):
                tray._dispatch(123, windows_tray.WM_TRAY, 1, windows_tray.WM_RBUTTONUP)
            tray.open_toolbox.assert_called_once_with()
            copy.assert_called_once_with(123, tray.url)
            tray.stop.assert_called_once_with()

    def test_old_browser_tab_cannot_quit_new_session_on_same_origin(self):
        old = launcher.OfflinePDF(launcher.DEFAULT_PORT, Mock())
        new = launcher.OfflinePDF(launcher.DEFAULT_PORT, Mock())
        self.assertEqual(old.origin, new.origin)
        client = TestClient(new, base_url=new.origin, client=("127.0.0.1", 12345))
        self.addCleanup(client.close)
        headers = {"Origin": new.origin, "X-PDF-Session": old.session}
        self.assertEqual(client.post("/quit", headers=headers).status_code, 403)
        new.stop.assert_not_called()
        headers["X-PDF-Session"] = new.session
        self.assertEqual(client.post("/quit", headers=headers).status_code, 204)
        new.stop.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
