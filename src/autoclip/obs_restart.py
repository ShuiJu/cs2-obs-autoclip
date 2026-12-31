"""Restart one local OBS instance, keeping its Windows process handle until exit."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path

from .cs2_detector import PROCESSENTRY32W, _TOOLHELP_FUNCTIONS
from .win32 import bind as _bind

logger = logging.getLogger(__name__)
_OBS_NAMES = {"obs64.exe", "obs32.exe"}
_QUERY_TERMINATE_SYNC = 0x1000 | 0x0001 | 0x100000
_WINDOWS_EPOCH = 11644473600


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", w.USHORT), ("capacity", w.USHORT), ("buffer", ctypes.c_void_p)]


def _session(kernel, pid: int) -> int:
    session = w.DWORD()
    query = _bind(kernel, "ProcessIdToSessionId", w.BOOL, w.DWORD, w.LPDWORD)
    if not query(pid, ctypes.byref(session)):
        raise ctypes.WinError(ctypes.get_last_error())
    return session.value


def _obs_pid(kernel) -> int | None:
    """Never guess between instances or touch another desktop session."""
    if not isinstance(_TOOLHELP_FUNCTIONS, tuple):
        raise OSError("Windows process enumeration unavailable")
    snapshot, close, first, following = _TOOLHELP_FUNCTIONS
    session = _session(kernel, os.getpid())
    handle = snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        pid = None
        if not first(handle, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            if entry.szExeFile.casefold() in _OBS_NAMES and _session(kernel, entry.th32ProcessID) == session:
                if pid is not None:
                    raise OSError("Multiple OBS instances")
                pid = entry.th32ProcessID
            if not following(handle, ctypes.byref(entry)):
                error = ctypes.get_last_error()
                if error != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(error)
                return pid
    finally:
        close(handle)


def _arguments(kernel, handle) -> list[str]:
    # ProcessCommandLineInformation returns a UNICODE_STRING in our own buffer.
    query = _bind(ctypes.WinDLL("ntdll"), "NtQueryInformationProcess", w.LONG,
                  w.HANDLE, w.ULONG, ctypes.c_void_p, w.ULONG, w.PULONG)
    buffer = ctypes.create_string_buffer(65536 + ctypes.sizeof(_UnicodeString))
    size = w.ULONG()
    if query(handle, 60, buffer, len(buffer), ctypes.byref(size)) < 0:
        raise OSError("OBS launch arguments unavailable")
    command = _UnicodeString.from_buffer(buffer)
    start = ctypes.addressof(buffer)
    if (not command.buffer or not command.length or command.length % 2
            or not start <= command.buffer <= start + len(buffer) - command.length):
        raise OSError("Invalid OBS launch arguments")
    line = ctypes.wstring_at(command.buffer, command.length // 2)
    split = _bind(ctypes.WinDLL("shell32"), "CommandLineToArgvW", ctypes.POINTER(w.LPWSTR),
                  w.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    free = _bind(kernel, "LocalFree", w.HANDLE, w.HANDLE)
    count = ctypes.c_int()
    argv = split(line, ctypes.byref(count))
    if not argv:
        raise OSError("Cannot parse OBS command line")
    try:
        return argv[1:count.value]
    finally:
        free(argv)


def _request_close(pid: int) -> None:
    user = ctypes.WinDLL("user32", use_last_error=True)
    visitor = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    enum = _bind(user, "EnumWindows", w.BOOL, visitor, w.LPARAM)
    owner = _bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, w.LPDWORD)
    title = _bind(user, "GetWindowTextW", ctypes.c_int, w.HWND, w.LPWSTR, ctypes.c_int)
    post = _bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    windows = []

    @visitor
    def visit(hwnd, _):
        process = w.DWORD()
        owner(hwnd, ctypes.byref(process))
        if process.value == pid:
            name = ctypes.create_unicode_buffer(128)
            title(hwnd, name, len(name))
            if name.value.startswith("OBS "):  # Includes the hidden tray window.
                windows.append(hwnd)
        return True

    if not enum(visit, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    if not windows:
        raise OSError("Cannot identify OBS main window")
    process = w.DWORD()
    owner(windows[0], ctypes.byref(process))
    if process.value != pid or not post(windows[0], 0x0010, 0, 0):  # WM_CLOSE
        raise ctypes.WinError(ctypes.get_last_error())


def _launch(exe: Path, args: list[str], *, forced: bool) -> None:
    import _winapi

    flags = ["--minimize-to-tray", "--startreplaybuffer"]
    if forced:
        # OBS 32+ skips its crash sentinel with --multi. Older versions also
        # support --disable-shutdown-check. Never remove the user's crash files.
        flags += ["--disable-shutdown-check", "--multi"]
    command = [str(exe), *args, *(flag for flag in flags if flag not in args)]
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 7  # SW_SHOWMINNOACTIVE
    # Do not pass the PyInstaller bundle's DLL search directory to OBS.
    if getattr(sys, "frozen", False):
        set_directory = _bind(ctypes.WinDLL("kernel32", use_last_error=True),
                              "SetDllDirectoryW", w.BOOL, w.LPCWSTR)
        if not set_directory(None):
            raise ctypes.WinError(ctypes.get_last_error())
    try:
        process, thread, _, _ = _winapi.CreateProcess(
            str(exe), subprocess.list2cmdline(command), None, None, False,
            _winapi.CREATE_NO_WINDOW, None, str(exe.parent), startup,
        )
        _winapi.CloseHandle(thread)
        _winapi.CloseHandle(process)
    finally:
        if getattr(sys, "frozen", False):
            set_directory(sys._MEIPASS)


@dataclass
class ObsProcess:
    kernel: object
    handle: int
    pid: int
    exe: Path
    args: list[str]

    def close(self) -> None:
        self.kernel.CloseHandle(self.handle)

    def restart(self) -> None:
        import _winapi

        def exited(timeout_ms: int) -> bool:
            return _winapi.WaitForSingleObject(self.handle, timeout_ms) == _winapi.WAIT_OBJECT_0

        if exited(0):
            raise OSError("OBS already exited")
        _request_close(self.pid)
        forced = not exited(6000)
        if forced:
            logger.warning("OBS did not exit within 6 s, terminating the original instance")
            _winapi.TerminateProcess(self.handle, 1)
            if not exited(3000):
                raise OSError("OBS termination timed out")
        if _obs_pid(self.kernel) is None:
            # A broken graphics device can also crash OBS during WM_CLOSE.
            unclean = forced or _winapi.GetExitCodeProcess(self.handle) != 0
            _launch(self.exe, self.args, forced=unclean)


def open_obs(fault_time: float) -> ObsProcess | None:
    """Acquire termination rights before disturbing OBS or stopping its buffer."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    pid = _obs_pid(kernel)
    if pid is None:
        return None
    open_process = _bind(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    close = _bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    path = _bind(kernel, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, w.LPDWORD)
    times = _bind(kernel, "GetProcessTimes", w.BOOL, w.HANDLE, *([w.LPFILETIME] * 4))
    handle = open_process(_QUERY_TERMINATE_SYNC, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        name = ctypes.create_unicode_buffer(32768)
        length = w.DWORD(len(name))
        stamps = (w.FILETIME * 4)()
        if not path(handle, 0, name, ctypes.byref(length)) or not times(handle, *map(ctypes.byref, stamps)):
            raise ctypes.WinError(ctypes.get_last_error())
        exe = Path(name.value)
        created = ((stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime) / 1e7 - _WINDOWS_EPOCH
        if (exe.name.casefold() not in _OBS_NAMES or not exe.is_file()
                or created > fault_time or _session(kernel, pid) != _session(kernel, os.getpid())):
            raise OSError("OBS instance changed since the fault")
        try:
            args = _arguments(kernel, handle)
        except (AttributeError, OSError, ValueError):
            # Do not execute launch options copied from a user-writable text log.
            logger.warning("Using standard OBS tray and replay options")
            args = []
        return ObsProcess(kernel, handle, pid, exe, args)
    except BaseException:
        close(handle)
        raise
