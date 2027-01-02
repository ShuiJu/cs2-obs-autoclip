"""Listen for one key via a message-only Raw Input window. Legacy input stays enabled."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import threading
import time
from collections.abc import Callable
from ctypes import wintypes as w

from .cs2_detector import PROCESSENTRY32W, _TOOLHELP_FUNCTIONS
from .win32 import bind

logger = logging.getLogger(__name__)
KEYS = {"\\": 0xDC, **{f"F{i}": 0x6F + i for i in range(1, 25)},
        **{key: ord(key) for key in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"}, "": 0}


class _Device(ctypes.Structure):
    _fields_ = [("page", w.USHORT), ("usage", w.USHORT), ("flags", w.DWORD), ("target", w.HWND)]


class _Header(ctypes.Structure):
    _fields_ = [("kind", w.DWORD), ("size", w.DWORD), ("device", w.HANDLE), ("param", w.WPARAM)]


class _Keyboard(ctypes.Structure):
    _fields_ = [("header", _Header), ("make", w.USHORT), ("flags", w.USHORT), ("reserved", w.USHORT),
                ("vk", w.USHORT), ("message", w.UINT), ("extra", w.ULONG)]


def _is_cs2(pid: int) -> bool:
    # Only inspect the process list on a matching key edge. No game process handle.
    if not pid or not isinstance(_TOOLHELP_FUNCTIONS, tuple):
        return False
    snapshot, close, first, following = _TOOLHELP_FUNCTIONS
    handle = snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        return False
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = first(handle, ctypes.byref(entry))
        while more:
            if entry.th32ProcessID == pid:
                return entry.szExeFile.casefold() == "cs2.exe"
            more = following(handle, ctypes.byref(entry))
        return False
    finally:
        close(handle)


class RoundHotkey:
    def __init__(self, key: str, pressed: Callable[[], None]):
        self._vk = KEYS[key.upper()]
        self._pressed = pressed
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._down = False
        self._last = float("-inf")

    def _edge(self, vk: int, released: bool, foreground: Callable[[], bool]) -> bool:
        if not self._vk or vk != self._vk:
            return False
        repeat, self._down = self._down, not released
        if released or repeat or time.monotonic() - self._last < 0.25 or not foreground():
            return False
        self._last = time.monotonic()
        return True

    def start(self) -> None:
        if not self._vk or os.name != "nt":
            return
        loop = asyncio.get_running_loop()
        worker = threading.Thread(target=self._listen, args=(loop,), name="autoclip-round-key")
        try:
            worker.start()
            self._thread = worker
        except (OSError, RuntimeError):
            logger.warning("Manual round key unavailable", exc_info=True)

    async def close(self) -> None:
        worker, self._thread = self._thread, None
        if worker is not None:
            await asyncio.to_thread(self._ready.wait)
            if worker.is_alive() and hasattr(self, "_post"):
                self._post(worker.native_id, 0x0012, 0, 0)  # WM_QUIT
            await asyncio.to_thread(worker.join)

    def _listen(self, loop: asyncio.AbstractEventLoop) -> None:
        hwnd = None
        registered = False
        try:
            user = ctypes.WinDLL("user32", use_last_error=True)
            create = bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                          ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU,
                          w.HINSTANCE, ctypes.c_void_p)
            destroy = bind(user, "DestroyWindow", w.BOOL, w.HWND)
            register = bind(user, "RegisterRawInputDevices", w.BOOL, ctypes.POINTER(_Device), w.UINT, w.UINT)
            read = bind(user, "GetRawInputData", w.UINT, w.HANDLE, w.UINT, ctypes.c_void_p,
                        ctypes.POINTER(w.UINT), w.UINT)
            get = bind(user, "GetMessageW", ctypes.c_int, ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
            dispatch = bind(user, "DispatchMessageW", ctypes.c_ssize_t, ctypes.POINTER(w.MSG))
            active = bind(user, "GetForegroundWindow", w.HWND)
            owner = bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, w.LPDWORD)
            self._post = bind(user, "PostThreadMessageW", w.BOOL, w.DWORD, w.UINT, w.WPARAM, w.LPARAM)

            def foreground() -> bool:
                window = active()
                pid = w.DWORD()
                return bool(window and owner(window, ctypes.byref(pid)) and _is_cs2(pid.value)
                            and active() == window)

            hwnd = create(0, "STATIC", "", 0, 0, 0, 0, 0, w.HWND(-3), None, None, None)
            device = _Device(1, 6, 0x100, hwnd)  # RIDEV_INPUTSINK only, no RIDEV_NOLEGACY
            if not hwnd or not register(ctypes.byref(device), 1, ctypes.sizeof(device)):
                raise ctypes.WinError(ctypes.get_last_error())
            registered = True
            self._ready.set()
            msg, key = w.MSG(), _Keyboard()
            while get(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x00FF:  # WM_INPUT
                    size = w.UINT(ctypes.sizeof(key))
                    count = read(msg.lParam, 0x10000003, ctypes.byref(key), ctypes.byref(size), ctypes.sizeof(_Header))
                    if (count == ctypes.sizeof(key) and key.header.kind == 1
                            and self._edge(key.vk, bool(key.flags & 1), foreground)):
                        loop.call_soon_threadsafe(self._pressed)
                dispatch(ctypes.byref(msg))
        except (OSError, RuntimeError, AttributeError, ctypes.ArgumentError):
            logger.warning("Manual round key unavailable", exc_info=True)
        finally:
            if registered:
                remove = _Device(1, 6, 1, None)  # RIDEV_REMOVE
                register(ctypes.byref(remove), 1, ctypes.sizeof(remove))
            if hwnd:
                destroy(hwnd)
            self._ready.set()
