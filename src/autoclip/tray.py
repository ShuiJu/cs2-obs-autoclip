"""Optional notification icon on Tk's existing Windows message loop."""

from __future__ import annotations

import ctypes as c
import logging
from collections.abc import Callable
from ctypes import wintypes as w
from pathlib import Path

from .win32 import bind

log = logging.getLogger(__name__)
_TRAY = 0x8001  # WM_APP + 1


class _WindowClass(c.Structure):
    _fields_ = [
        ("style", w.UINT), ("procedure", c.c_void_p), ("classExtra", c.c_int), ("windowExtra", c.c_int),
        ("instance", w.HINSTANCE), ("icon", w.HICON), ("cursor", w.HANDLE), ("brush", w.HBRUSH),
        ("menu", w.LPCWSTR), ("name", w.LPCWSTR),
    ]


class _NotifyData(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
        ("guidItem", c.c_byte * 16), ("hBalloonIcon", w.HICON),
    ]


class _IconInfo(c.Structure):
    _fields_ = [("icon", w.BOOL), ("x", w.DWORD), ("y", w.DWORD),
                ("mask", w.HBITMAP), ("color", w.HBITMAP)]


def _check(result):
    if not result:
        raise c.WinError(c.get_last_error())
    return result


def _badge(pixels, size: int, color: int) -> None:
    """Paint an opaque status dot with a dark keyline on the top-down BGRA bitmap."""
    radius = max(3, round(size * 0.20))
    for y in range(2 * radius):
        for x in range(2 * radius):
            distance = (x + 0.5 - radius) ** 2 + (y + 0.5 - radius) ** 2
            if distance <= radius ** 2:
                offset = y * size + size - 2 * radius + x
                pixels[offset] = 0xFF000000 | (color if distance <= (radius - 1) ** 2 else 0x0F0F10)


class WindowsTray:
    def __init__(self, icon: Path, dispatch: Callable[[str], None]):
        self._dispatch = dispatch
        self._name = f"AutoClipTray_{id(self)}"
        self._data = _NotifyData(c.sizeof(_NotifyData), None, 1, 7, _TRAY)  # MESSAGE | ICON | TIP
        self._registered = self._added = False
        self._icons = {}
        self._state = "initial"
        self._busy = False
        self._bind_api()
        try:
            self._create_window()
            self._load_icons(icon)
            self.update("initial", False, False)
        except BaseException:
            self.close()
            raise

    def _bind_api(self) -> None:
        user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        shell = c.WinDLL("shell32", use_last_error=True)
        gdi = c.WinDLL("gdi32", use_last_error=True)
        self._module = _check(bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)(None))
        self._taskbar = _check(bind(user, "RegisterWindowMessageW", w.UINT, w.LPCWSTR)("TaskbarCreated"))
        self._register = bind(user, "RegisterClassW", w.ATOM, c.POINTER(_WindowClass))
        self._unregister = bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
        self._create = bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                            c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
        self._destroy = bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self._default = bind(user, "DefWindowProcW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self._post = bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self._notify = bind(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, c.POINTER(_NotifyData))
        self._metric = bind(user, "GetSystemMetrics", c.c_int, c.c_int)
        self._load = bind(user, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, c.c_int, c.c_int, w.UINT)
        self._info = bind(user, "GetIconInfo", w.BOOL, w.HICON, c.POINTER(_IconInfo))
        self._make = bind(user, "CreateIconIndirect", w.HICON, c.POINTER(_IconInfo))
        self._destroy_icon = bind(user, "DestroyIcon", w.BOOL, w.HICON)
        self._read = bind(gdi, "GetBitmapBits", w.LONG, w.HBITMAP, w.LONG, c.c_void_p)
        self._write = bind(gdi, "SetBitmapBits", w.LONG, w.HBITMAP, w.DWORD, c.c_void_p)
        self._delete = bind(gdi, "DeleteObject", w.BOOL, w.HGDIOBJ)
        self._popup = bind(user, "CreatePopupMenu", w.HMENU)
        self._append = bind(user, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
        self._cursor = bind(user, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        self._foreground = bind(user, "SetForegroundWindow", w.BOOL, w.HWND)
        self._track = bind(user, "TrackPopupMenuEx", w.UINT, w.HMENU, w.UINT, c.c_int, c.c_int, w.HWND, c.c_void_p)
        self._destroy_menu = bind(user, "DestroyMenu", w.BOOL, w.HMENU)

    def _create_window(self) -> None:
        proc = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self._callback = proc(self._window_proc)
        wc = _WindowClass(instance=self._module, name=self._name, procedure=c.cast(self._callback, c.c_void_p))
        _check(self._register(c.byref(wc)))
        self._registered = True
        # A hidden top-level window receives broadcasts. HWND_MESSAGE would miss Explorer restarts.
        self._data.hWnd = _check(self._create(0, self._name, "", 0x80000000, 0, 0, 0, 0,
                                              None, None, self._module, None))

    def _load_icons(self, path: Path) -> None:
        size = max(16, self._metric(49))  # SM_CXSMICON
        base = self._icons["off"] = _check(self._load(None, str(path), 1, size, size, 0x10))
        info = _IconInfo()
        _check(self._info(base, c.byref(info)))
        try:
            pixels = (c.c_uint32 * (size * size))()
            length = c.sizeof(pixels)
            if self._read(info.color, length, pixels) != length:
                raise OSError("AutoClip tray icon requires a 32-bit bitmap")
            for key, color in (("ready", 0x8DBF8B), ("attention", 0xE0A24A)):
                _badge(pixels, size, color)
                if self._write(info.color, length, pixels) != length:
                    raise OSError("Cannot draw AutoClip status badge")
                self._icons[key] = _check(self._make(c.byref(info)))
        finally:
            self._delete(info.color)
            self._delete(info.mask)

    def update(self, state: str, attention: bool, busy: bool) -> None:
        self._state, self._busy = state, busy
        if busy or state == "stopping":
            badge, label = "attention", "正在切换服务状态"
        elif state == "running":
            badge, label = ("attention", "运行中 · 有待处理任务或需检查") if attention else ("ready", "回放缓存已就绪")
        elif state == "absent":
            badge, label = "off", "服务已停止"
        else:
            badge, label = "off", "服务状态待确认"
        icon, tip = self._icons[badge], f"AutoClip · {label}"
        if self._added and self._data.hIcon == icon and self._data.szTip == tip:
            return
        self._data.hIcon, self._data.szTip = icon, tip
        _check(self._notify(1 if self._added else 0, c.byref(self._data)))  # NIM_MODIFY / NIM_ADD
        self._added = True

    def _menu(self, hwnd) -> None:
        menu = _check(self._popup())
        try:
            _check(self._append(menu, 0, 1, "显示主窗口"))
            running = self._state == "running"
            enabled = not self._busy and self._state in {"running", "absent"}
            _check(self._append(menu, 0 if enabled else 1, 2, "停止服务" if running else "启动服务"))
            _check(self._append(menu, 0x800, 0, None))
            _check(self._append(menu, 0, 3, "退出 AutoClip"))
            point = w.POINT()
            _check(self._cursor(c.byref(point)))
            self._foreground(hwnd)
            choice = self._track(menu, 0x102, point.x, point.y, hwnd, None)  # RETURNCMD | RIGHTBUTTON
            self._post(hwnd, 0, 0, 0)  # WM_NULL lets a subsequent outside click dismiss the popup.
            # Preserve the selected intent even if a status update is queued behind the menu.
            actions = {1: "show", 2: "stop" if running else "start", 3: "exit"}
            if choice in actions:
                self._dispatch(actions[choice])
        finally:
            self._destroy_menu(menu)

    def _window_proc(self, hwnd, message, wp, lp):
        try:
            if message == self._taskbar and self._added:
                # Explorer also broadcasts on some DPI changes with the original icon still present.
                if not self._notify(0, c.byref(self._data)) and not self._notify(1, c.byref(self._data)):
                    self._dispatch("unavailable")
            elif message == _TRAY and wp == 1:
                if lp in (0x202, 0x203):  # WM_LBUTTONUP / WM_LBUTTONDBLCLK
                    self._dispatch("show")
                elif lp == 0x205:  # WM_RBUTTONUP
                    self._menu(hwnd)
            elif message == 0x10:  # WM_CLOSE
                self._dispatch("exit")
            else:
                return self._default(hwnd, message, wp, lp)
        except Exception:
            log.exception("Tray message failed")
        return 0

    def close(self) -> None:
        if self._added:
            self._notify(2, c.byref(self._data))  # NIM_DELETE
            self._added = False
        if self._data.hWnd:
            self._destroy(self._data.hWnd)
            self._data.hWnd = None
        if self._registered:
            self._unregister(self._name, self._module)
            self._registered = False
        self._callback = None
        for icon in self._icons.values():
            self._destroy_icon(icon)
        self._icons.clear()
