"""Filesystem primitives for preserving and publishing replay generations."""

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .pending_store import ReplayIdentity
from .win32 import bind


def save_time_ns(iso: str) -> int:
    delta = datetime.fromisoformat(iso).astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000


def stamp_replay(path: Path, ns: int) -> None:
    """Write the OBS submission time, including creation time on Windows."""
    if os.name != "nt":
        os.utime(path, ns=(ns, ns))
        return
    import ctypes
    import _winapi
    from ctypes import wintypes as w

    set_time = bind(ctypes.WinDLL("kernel32", use_last_error=True), "SetFileTime",
                    w.BOOL, w.HANDLE, w.LPFILETIME, w.LPFILETIME, w.LPFILETIME)
    ticks = ns // 100 + 116444736000000000
    stamp = w.FILETIME(ticks & 0xffffffff, ticks >> 32)
    ptr = ctypes.byref(stamp)
    handle = _winapi.CreateFile(str(path), 0x100, 1, 0, _winapi.OPEN_EXISTING, 0, 0)  # FILE_WRITE_ATTRIBUTES
    try:
        if not set_time(handle, ptr, ptr, ptr):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _winapi.CloseHandle(handle)


def move_new(source: Path, target: Path) -> None:
    """Publish within a volume, failing atomically if the destination exists."""
    if os.name == "nt":
        os.rename(source, target)  # MoveFileEx without REPLACE_EXISTING
    else:
        os.link(source, target, follow_symlinks=False)
        source.unlink()


@contextmanager
def pinned(path: Path, identity: ReplayIdentity):
    """Protect the verified export only during the final raw deletion."""
    handle = None
    if os.name == "nt":
        import _winapi

        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        identity.verify(path)
        yield
    finally:
        if handle is not None:
            _winapi.CloseHandle(handle)


def delete_verified(path: Path, expected: ReplayIdentity) -> None:
    """Delete only the validated generation. Pin the Win32 object through deletion."""
    if os.name != "nt":
        expected.verify(path)
        path.unlink()
        return
    import ctypes
    import _winapi
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    dispose = kernel.SetFileInformationByHandle
    dispose.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    dispose.restype = wintypes.BOOL
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ | 0x10000,
                                1, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        expected.verify(path)
        flag = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile
        if not dispose(handle, 4, ctypes.byref(flag), ctypes.sizeof(flag)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _winapi.CloseHandle(handle)
