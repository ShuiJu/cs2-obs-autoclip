from __future__ import annotations

import asyncio
import ctypes
import logging
from ctypes import wintypes
import os
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)


class PROCESSENTRY32W(ctypes.Structure):
    """Toolhelp process entry layout, including pointer-sized fields."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _load_toolhelp_functions():
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_snapshot = kernel32.CreateToolhelp32Snapshot
        create_snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        create_snapshot.restype = ctypes.c_void_p
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = wintypes.BOOL
        process_first = kernel32.Process32FirstW
        process_first.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        process_first.restype = wintypes.BOOL
        process_next = kernel32.Process32NextW
        process_next.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        process_next.restype = wintypes.BOOL
    except (AttributeError, OSError) as error:
        return error
    return create_snapshot, close_handle, process_first, process_next


# Toolhelp entry points are immutable process-wide configuration; do not load
# or configure them for every polling scan.
_TOOLHELP_FUNCTIONS = _load_toolhelp_functions()


class ProcessDetector:
    """Small injectable interface for determining whether a process is running."""

    def is_running(self) -> bool:
        raise NotImplementedError


class Win32ProcessDetector(ProcessDetector):
    """Detect a process with Toolhelp32Snapshot, without spawning tasklist."""

    def __init__(self, process_name: str = "cs2.exe", *, log_interval: float = 60.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.process_name = process_name.casefold()
        self._log_interval = max(1.0, log_interval)
        self._clock = clock
        self._last_error_log = float("-inf")


    def is_running(self) -> bool:
        if os.name != "nt":
            return False
        try:
            return self._scan()
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            now = self._clock()
            if now - self._last_error_log >= self._log_interval:
                logger.warning("无法检测 CS2 进程，按未运行处理：%s", error)
                self._last_error_log = now
            return False

    def _scan(self) -> bool:
        functions = _TOOLHELP_FUNCTIONS
        if functions is None:
            return False
        if isinstance(functions, BaseException):
            raise RuntimeError("Toolhelp32 functions unavailable") from functions
        create_snapshot, close_handle, process_first, process_next = functions
        snapshot = create_snapshot(0x00000002, 0)
        invalid = ctypes.c_void_p(-1).value
        if snapshot == invalid:
            error = ctypes.get_last_error()
            raise OSError(error, "CreateToolhelp32Snapshot failed")

        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if not process_first(snapshot, ctypes.byref(entry)):
                return False
            while True:
                if entry.szExeFile.casefold() == self.process_name:
                    return True
                if not process_next(snapshot, ctypes.byref(entry)):
                    return False
        finally:
            close_handle(snapshot)


def default_process_detector(process_name: str) -> ProcessDetector:
    return Win32ProcessDetector(process_name)


class Cs2ExitGate:
    """Release clip jobs after an observed CS2 run ends.

    A service that starts while CS2 is absent is deliberately open immediately;
    only an observed running state creates a wait. Polls are serialized and a
    clip performs one final observation before release, so a later CS2 run can
    re-block a clip that has not started yet.
    """

    def __init__(self, detector: ProcessDetector, *, interval: float = 2.0) -> None:
        self.detector = detector
        self.interval = float(interval)
        if self.interval < 0:
            raise ValueError("interval must not be negative")
        self._log_interval = max(1.0, self.interval)
        self._last_error_log = float("-inf")
        self._running: bool | None = None
        self._waiters: set[asyncio.Future[None]] = set()
        self._task: asyncio.Task[None] | None = None
        self._scan_lock = asyncio.Lock()
        # asyncio cancellation cannot interrupt a worker thread. Keep the
        # detector call serialized even when its awaiter is cancelled.
        self._thread_scan_lock = threading.Lock()
        self._bypassed = False

    def _scan_detector(self) -> bool:
        with self._thread_scan_lock:
            return bool(self.detector.is_running())

    @property
    def cs2_running(self) -> bool:
        return self._running is True

    @property
    def pending(self) -> int:
        return len(self._waiters)

    @property
    def deferred(self) -> bool:
        return self.cs2_running and bool(self._waiters)

    async def start(self) -> None:
        await self._poll_once()
        self._task = asyncio.create_task(self._monitor(), name="autoclip-cs2-gate")

    async def _monitor(self) -> None:
        try:
            while not self._bypassed:
                await asyncio.sleep(self.interval)
                await self._poll_once()
        except asyncio.CancelledError:
            raise

    async def refresh(self) -> None:
        """Perform one serialized, non-blocking process-state observation."""
        await self._poll_once()

    async def _poll_once(self) -> None:
        if self._bypassed:
            return
        async with self._scan_lock:
            if self._bypassed:
                return
            try:
                running = bool(await asyncio.to_thread(self._scan_detector))
            except Exception as error:
                now = time.monotonic()
                if now - self._last_error_log >= self._log_interval:
                    logger.warning("CS2 进程检测异常，按未运行处理：%s", error)
                    self._last_error_log = now
                running = False
            previous = self._running
            self._running = running
            if not running and previous is not False:
                self._release()

    def defer(self) -> asyncio.Future[None] | None:
        """Reserve a one-shot release permit without blocking the save worker."""
        if self._bypassed or not self.cs2_running:
            return None
        future = asyncio.get_running_loop().create_future()
        self._waiters.add(future)
        return future

    async def wait(self, permit: asyncio.Future[None] | None) -> None:
        """Wait for a reserved permit, then perform a strict current-state check."""
        if permit is not None:
            try:
                await permit
            except asyncio.CancelledError:
                self._waiters.discard(permit)
                raise
        await self.wait_for_clip()

    async def wait_for_clip(self, permit: asyncio.Future[None] | None = None) -> None:
        """Release only after a clear state observed immediately before clipping."""
        if permit is not None:
            try:
                await permit
            except asyncio.CancelledError:
                self._waiters.discard(permit)
                raise
        while not self._bypassed:
            await self._poll_once()
            if not self.cs2_running:
                return
            permit = asyncio.get_running_loop().create_future()
            self._waiters.add(permit)
            try:
                await permit
            except asyncio.CancelledError:
                self._waiters.discard(permit)
                raise

    def _release(self) -> None:
        waiters, self._waiters = self._waiters, set()
        for future in waiters:
            if not future.done():
                future.set_result(None)

    def bypass(self) -> None:
        self._bypassed = True
        self._release()

    async def close(self) -> None:
        self.bypass()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
