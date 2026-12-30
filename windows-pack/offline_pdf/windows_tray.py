"""Windows notification icon for the interactive standalone PDF toolbox."""
import ctypes as c
from ctypes import wintypes as w
import os
import threading


kernel = c.WinDLL("kernel32", use_last_error=True)
user = c.WinDLL("user32", use_last_error=True)
shell = c.WinDLL("shell32", use_last_error=True)
TITLE = "本地 PDF 工具箱"
WM_CLOSE, WM_DESTROY, WM_CANCELMODE = 0x10, 2, 0x1F
WM_TRAY, WM_LBUTTONUP, WM_RBUTTONUP = 0x8001, 0x202, 0x205
NIM_ADD, NIM_DELETE = 0, 2
WNDPROC = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class WindowClass(c.Structure):
    _fields_ = [
        ("style", w.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", c.c_int), ("cbWndExtra", c.c_int),
        ("hInstance", w.HINSTANCE), ("hIcon", w.HICON), ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH),
        ("lpszMenuName", w.LPCWSTR), ("lpszClassName", w.LPCWSTR),
    ]


class IconData(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
        ("guidItem", w.BYTE * 16), ("hBalloonIcon", w.HICON),
    ]


def _signature(fn, result, *args):
    # In particular, never truncate a window handle or LRESULT on 64-bit Windows.
    fn.restype, fn.argtypes = result, args


_signature(kernel.GetModuleHandleW, w.HMODULE, w.LPCWSTR)
_signature(kernel.GlobalAlloc, w.HGLOBAL, w.UINT, c.c_size_t)
_signature(kernel.GlobalLock, c.c_void_p, w.HGLOBAL)
_signature(kernel.GlobalUnlock, w.BOOL, w.HGLOBAL)
_signature(kernel.GlobalFree, w.HGLOBAL, w.HGLOBAL)
_signature(user.RegisterClassW, w.ATOM, c.POINTER(WindowClass))
_signature(user.UnregisterClassW, w.BOOL, w.LPCWSTR, w.HINSTANCE)
_signature(user.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
           c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
_signature(user.DestroyWindow, w.BOOL, w.HWND)
_signature(user.DefWindowProcW, c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_signature(user.GetMessageW, c.c_int, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
_signature(user.DispatchMessageW, c.c_ssize_t, c.POINTER(w.MSG))
_signature(user.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_signature(user.RegisterWindowMessageW, w.UINT, w.LPCWSTR)
_signature(user.LoadIconW, w.HICON, w.HINSTANCE, c.c_void_p)
_signature(user.CreatePopupMenu, w.HMENU)
_signature(user.AppendMenuW, w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
_signature(user.SetForegroundWindow, w.BOOL, w.HWND)
_signature(user.TrackPopupMenu, w.UINT, w.HMENU, w.UINT, c.c_int, c.c_int, c.c_int, w.HWND, c.c_void_p)
_signature(user.DestroyMenu, w.BOOL, w.HMENU)
_signature(user.GetCursorPos, w.BOOL, c.POINTER(w.POINT))
_signature(user.MessageBoxW, c.c_int, w.HWND, w.LPCWSTR, w.LPCWSTR, w.UINT)
_signature(user.OpenClipboard, w.BOOL, w.HWND)
_signature(user.SetClipboardData, w.HANDLE, w.UINT, w.HANDLE)
_signature(shell.Shell_NotifyIconW, w.BOOL, w.DWORD, c.POINTER(IconData))


def _check(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


def _copy_address(hwnd, url):
    text = c.create_unicode_buffer(url)
    memory = _check(kernel.GlobalAlloc(2, c.sizeof(text)))  # GMEM_MOVEABLE
    try:
        pointer = _check(kernel.GlobalLock(memory))
        try:
            c.memmove(pointer, text, c.sizeof(text))
        finally:
            kernel.GlobalUnlock(memory)
        _check(user.OpenClipboard(hwnd))
        try:
            _check(user.EmptyClipboard())
            _check(user.SetClipboardData(13, memory))  # CF_UNICODETEXT
            memory = None  # Clipboard owns the handle after a successful transfer.
        finally:
            user.CloseClipboard()
    finally:
        if memory:
            kernel.GlobalFree(memory)


def _menu(hwnd):
    point = w.POINT()
    _check(user.GetCursorPos(c.byref(point)))
    menu = _check(user.CreatePopupMenu())
    try:
        _check(user.AppendMenuW(menu, 0, 1, "打开 PDF 工具箱"))
        _check(user.AppendMenuW(menu, 0, 2, "复制本机地址"))
        _check(user.AppendMenuW(menu, 0x800, 0, None))  # MF_SEPARATOR
        _check(user.AppendMenuW(menu, 0, 3, "退出程序"))
        user.SetForegroundWindow(hwnd)
        # TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON
        return user.TrackPopupMenu(menu, 0x182, point.x, point.y, 0, hwnd, None)
    finally:
        user.PostMessageW(hwnd, 0, 0, 0)
        user.DestroyMenu(menu)


class Tray:
    def __init__(self, url, open_toolbox, stop):
        self.url, self.open_toolbox, self.stop = url, open_toolbox, stop
        self.hwnd = None
        self.ready, self.closed = threading.Event(), threading.Event()
        self.worker = threading.Thread(target=self._run, name="PDF tray", daemon=True)
        self.worker.start()
        if not self.ready.wait(4) or not self.hwnd:
            self.close()
            raise OSError("Unable to create the toolbox tray icon")

    def close(self):
        self.closed.set()
        hwnd = self.hwnd
        if hwnd:
            user.PostMessageW(hwnd, WM_CANCELMODE, 0, 0)
            user.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        self.worker.join(timeout=2)

    def _dispatch(self, hwnd, msg, wp, lp):
        if msg == WM_TRAY:
            try:
                command = _menu(hwnd) if lp == WM_RBUTTONUP else 1 if lp == WM_LBUTTONUP else 0
                if command == 1:
                    self.open_toolbox()
                elif command == 2:
                    _copy_address(hwnd, self.url)
                elif command == 3:
                    self.stop()
            except OSError:
                user.MessageBoxW(hwnd, f"操作未完成，请手动打开本机地址\n{self.url}", TITLE, 0x40)
            return 0
        if msg == self.taskbar_created:
            shell.Shell_NotifyIconW(NIM_ADD, c.byref(self.icon))
            return 0
        if msg == WM_CLOSE:
            user.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            shell.Shell_NotifyIconW(NIM_DELETE, c.byref(self.icon))
            self.hwnd = None
            user.PostQuitMessage(0)
            return 0
        return user.DefWindowProcW(hwnd, msg, wp, lp)

    def _run(self):
        # This thread owns both the invisible top-level window and its menu.
        # Blocking native menus must not stall Uvicorn or the HTTP quit route.
        name = "OfflinePDFTray." + str(os.getpid())
        instance = kernel.GetModuleHandleW(None)
        wc = WindowClass(lpfnWndProc=WNDPROC(self._dispatch), hInstance=instance, lpszClassName=name)
        self.icon = IconData(cbSize=c.sizeof(IconData), uID=1, uFlags=7, uCallbackMessage=WM_TRAY,
                             szTip=f"{TITLE}  {self.url}")  # NIF_MESSAGE | NIF_ICON | NIF_TIP
        try:
            self.taskbar_created = _check(user.RegisterWindowMessageW("TaskbarCreated"))
            self.icon.hIcon = _check(user.LoadIconW(instance, 1) or user.LoadIconW(None, 32512))
            _check(user.RegisterClassW(c.byref(wc)))
            self.icon.hWnd = self.hwnd = _check(user.CreateWindowExW(
                0, name, TITLE, 0, 0, 0, 0, 0, None, None, instance, None))
            _check(shell.Shell_NotifyIconW(NIM_ADD, c.byref(self.icon)))
            self.ready.set()
            msg = w.MSG()
            while not self.closed.is_set() and user.GetMessageW(c.byref(msg), None, 0, 0) > 0:
                user.DispatchMessageW(c.byref(msg))
        except OSError:
            pass  # Constructor reports failed startup so the launcher can show its console.
        finally:
            if self.hwnd:
                user.DestroyWindow(self.hwnd)
            user.UnregisterClassW(name, instance)
            self.ready.set()
