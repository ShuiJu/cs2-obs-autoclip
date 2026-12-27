"""Filesystem primitives for preserving and publishing replay generations."""

import os
from contextlib import contextmanager
from pathlib import Path

from .pending_store import PendingClip, ReplayIdentity


def move_new(source: Path, target: Path) -> None:
    """Publish within a volume, failing atomically if the destination exists."""
    if os.name == "nt":
        os.rename(source, target)  # MoveFileEx without REPLACE_EXISTING
    else:
        os.link(source, target, follow_symlinks=False)
        source.unlink()


def pin(path: Path, identity: ReplayIdentity) -> int | None:
    """Share read only on Windows, blocking template reuse for the life of the job."""
    handle = None
    if os.name == "nt":
        import _winapi

        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ,
                                    1, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        identity.verify(path)
    except BaseException:
        release(handle)
        raise
    return handle


def preserve(record: PendingClip) -> int | None:
    """Stage only after the job is durable. Restart can finish an interrupted move."""
    identity = record.identity
    if identity is None:
        raise ValueError("Missing source identity")
    if record.owned:
        if not record.source.exists():
            identity.verify(record.replay_path)
            move_new(record.replay_path, record.source)
        identity.verify(record.source)
        return None
    return pin(record.source, identity)


def release(handle: int | None) -> None:
    if handle is not None:
        import _winapi

        _winapi.CloseHandle(handle)


@contextmanager
def pinned(path: Path, identity: ReplayIdentity):
    handle = pin(path, identity)
    try:
        yield
    finally:
        release(handle)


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
        release(handle)
