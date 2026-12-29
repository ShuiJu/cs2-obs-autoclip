from __future__ import annotations

import asyncio
import ctypes
import logging
from ctypes import wintypes
from enum import StrEnum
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


class ProcessState(StrEnum):
    RUNNING = "RUNNING"
    ABSENT = "ABSENT"
    UNKNOWN = "UNKNOWN"


class ProcessDetector:
    """Small injectable interface for determining whether a process is running."""

    def is_running(self) -> ProcessState | bool:
        raise NotImplementedError


class Win32ProcessDetector(ProcessDetector):
    """Detect a process with Toolhelp32Snapshot, without spawning tasklist."""

    def __init__(self, process_name: str = "cs2.exe", *, log_interval: float = 60.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.process_name = process_name.casefold()
        self._log_interval = max(1.0, log_interval)
        self._clock = clock
        self._last_error_log = float("-inf")


    def is_running(self) -> ProcessState:
        if os.name != "nt":
            return ProcessState.UNKNOWN
        try:
            return ProcessState.RUNNING if self._scan() else ProcessState.ABSENT
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            now = self._clock()
            if now - self._last_error_log >= self._log_interval:
                logger.warning("Cannot verify CS2 exit, deferring archival: %s", error)
                self._last_error_log = now
            return ProcessState.UNKNOWN

    def _scan(self) -> bool:
        functions = _TOOLHELP_FUNCTIONS
        if functions is None:
            raise RuntimeError("Toolhelp32 functions unavailable")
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
                raise OSError(ctypes.get_last_error(), "Cannot read process snapshot")
            while True:
                # A custom process name can add a blocker, never bypass CS2.
                if entry.szExeFile.casefold() in ("cs2.exe", self.process_name):
                    return True
                if not process_next(snapshot, ctypes.byref(entry)):
                    break
            error = ctypes.get_last_error()
            if error != 18:  # ERROR_NO_MORE_FILES
                raise OSError(error, "Incomplete process enumeration")
            return False
        finally:
            close_handle(snapshot)


def default_process_detector(process_name: str) -> ProcessDetector:
    return Win32ProcessDetector(process_name)


class Cs2ExitGate:
    """Block on work, scan once per request, and poll only while a job is blocked."""

    def __init__(self, detector: ProcessDetector, *, interval: float = 2.0) -> None:
        self.detector = detector
        self.interval = float(interval)
        if self.interval <= 0:
            raise ValueError("interval must be positive")
        self._log_interval = max(1.0, self.interval)
        self._last_error_log = float("-inf")
        self.state = ProcessState.UNKNOWN
        self._waiters: set[asyncio.Future[None]] = set()
        self._task: asyncio.Task[None] | None = None
        self._scan_lock = asyncio.Lock()
        # asyncio cancellation cannot interrupt a worker thread. Keep the
        # detector call serialized even when its awaiter is cancelled.
        self._thread_scan_lock = threading.Lock()
        self._closed = False
        self._demand = asyncio.Event()
        self.blocked = asyncio.Event()

    def _scan_detector(self) -> ProcessState:
        with self._thread_scan_lock:
            result = self.detector.is_running()
        if isinstance(result, ProcessState):
            return result
        if type(result) is bool:  # Existing injected detectors
            return ProcessState.RUNNING if result else ProcessState.ABSENT
        return ProcessState.UNKNOWN

    @property
    def cs2_running(self) -> bool:
        return self.state is ProcessState.RUNNING

    @property
    def can_clip(self) -> bool:
        return self.state is ProcessState.ABSENT

    @property
    def pending(self) -> int:
        return len(self._waiters)

    @property
    def deferred(self) -> bool:
        return not self.can_clip and bool(self._waiters)

    async def start(self) -> asyncio.Task[None]:
        self._task = asyncio.create_task(self._monitor(), name="autoclip-cs2-gate")
        return self._task

    async def _monitor(self) -> None:
        delay = self.interval
        while not self._closed:
            await self._demand.wait()
            self._demand.clear()
            while self._waiters:
                await self._poll_once()
                if not self._waiters:
                    break
                try:
                    async with asyncio.timeout(delay):
                        await self._demand.wait()
                except TimeoutError:
                    pass
                self._demand.clear()
                delay = min(10.0, delay * 2) if self.state is ProcessState.UNKNOWN else self.interval
            delay = self.interval

    async def refresh(self) -> None:
        if self._waiters:
            await self._poll_once()

    async def _poll_once(self) -> None:
        if self._closed:
            return
        async with self._scan_lock:
            if self._closed or not self._waiters:
                return
            try:
                state = await asyncio.to_thread(self._scan_detector)
            except Exception as error:
                now = time.monotonic()
                if now - self._last_error_log >= self._log_interval:
                    logger.warning("Cannot verify CS2 exit, deferring archival: %s", error)
                    self._last_error_log = now
                state = ProcessState.UNKNOWN
            self.state = state
            if self.can_clip:
                self._release()
            elif self._waiters:
                self.blocked.set()

    def defer(self) -> asyncio.Future[None]:
        if self._closed:
            raise asyncio.CancelledError("CS2 gate closed")
        future = asyncio.get_running_loop().create_future()
        self._waiters.add(future)
        self._demand.set()
        return future

    async def wait(self, permit: asyncio.Future[None] | None) -> None:
        await self.wait_for_clip(permit)

    async def wait_for_clip(self, permit: asyncio.Future[None] | None = None) -> None:
        # A permit requested in advance may have gone stale before consumption.
        if permit is None or (permit.done() and not permit.cancelled()):
            permit = self.defer()
        try:
            await permit
        finally:
            self._waiters.discard(permit)
            if not self._waiters:
                self.blocked.clear()
        if self._closed:
            raise asyncio.CancelledError("CS2 gate closed")

    def _release(self) -> None:
        waiters, self._waiters = self._waiters, set()
        self.blocked.clear()
        for future in waiters:
            if not future.done():
                future.set_result(None)

    async def close(self) -> None:
        self._closed = True
        self._release()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
