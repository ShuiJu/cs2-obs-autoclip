"""Hold exclusive daemon ownership until all pending-store operations finish."""

import ctypes
import hashlib
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path


class InstanceLock:
    def __init__(self, output: Path, config: Path | None) -> None:
        self._paths = (output, config) if config else (output,)
        self._handles = ExitStack()

    def acquire(self) -> None:
        # Independent keys also exclude different configs sharing one output,
        # and a changed output with a still-running copy of the same config.
        try:
            for path in self._paths:
                canonical = os.path.normcase(str(path.resolve()))
                key = hashlib.sha256(os.fsencode(canonical)).hexdigest()
                try:
                    self._lock(key)
                except OSError as error:
                    raise OSError(f"Cannot acquire AutoClip ownership of {path}: {error}") from error
        except BaseException:
            self.close()
            raise

    def _lock(self, key: str) -> None:
        if os.name == "nt":
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateMutexW
            create.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            create.restype = wintypes.HANDLE
            close = kernel.CloseHandle
            close.argtypes = [wintypes.HANDLE]
            close.restype = wintypes.BOOL
            # Only the lifetime of the named object matters. No thread owns it.
            handle = create(None, False, f"Global\\CS2-OBS-AutoClip-{key}")
            error = ctypes.get_last_error()
            if not handle:
                raise ctypes.WinError(error)
            self._handles.callback(close, handle)
            if error == 183:  # ERROR_ALREADY_EXISTS
                raise FileExistsError("another daemon is still running")
        else:
            import fcntl

            # Never unlink a live lock inode. The kernel releases it on exit.
            file = Path(tempfile.gettempdir()) / f"autoclip-{key}.lock"
            stream = self._handles.enter_context(file.open("a+b"))
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def close(self) -> None:
        self._handles.close()
