"""Windows driver and OBS device-loss signals, independent of CS2 activity."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import re
import time
from ctypes import wintypes as w
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

from .clipper import _finish
from .config import ObsConfig
from .frame_watchdog import WindowsAudioAlert, WindowsBalloonNotifier
from .obs_restart import open_obs
from .obs_ws import ObsClient
from .win32 import bind as _bind

logger = logging.getLogger(__name__)
_DRIVER = "nvlddmkm 153"
_QUERY = "*[System[Provider[@Name='nvlddmkm'] and EventID=153]]"
_FUTURE_ONLY = 1  # EvtSubscribeToFutureEvents
_LOG_NAME = re.compile(r"\d{4}-\d\d-\d\d \d\d-\d\d-\d\d\.txt")
_REMOVED = re.compile(rb"\b(?:0x)?887a0005\b|\bDevice Removed Reason\b", re.I)
_QUIET_SECONDS = 300.0


def _driver_time(xml: str) -> float | None:
    system = ElementTree.fromstring(xml).find("{*}System")
    if system is None:
        return None
    provider = system.find("{*}Provider")
    if (provider is None or provider.get("Name", "").casefold() != "nvlddmkm"
            or system.findtext("{*}EventID") != "153"):
        return None
    created = system.find("{*}TimeCreated")
    if created is not None and created.get("SystemTime"):
        return datetime.fromisoformat(created.get("SystemTime")).timestamp()
    return time.time()


class DriverSubscription:
    """WinEvt push subscription. Windows owns the event passed to the callback."""

    def __init__(self, dispatch):
        self._dispatch = dispatch
        self._handle = None

    def start(self) -> None:
        api = ctypes.WinDLL("wevtapi", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(w.DWORD, w.DWORD, ctypes.c_void_p, w.HANDLE)
        subscribe = _bind(api, "EvtSubscribe", w.HANDLE, w.HANDLE, w.HANDLE, w.LPCWSTR,
                          w.LPCWSTR, w.HANDLE, ctypes.c_void_p, callback_type, w.DWORD)
        self._render = _bind(api, "EvtRender", w.BOOL, w.HANDLE, w.HANDLE, w.DWORD,
                             w.DWORD, ctypes.c_void_p, w.LPDWORD, w.LPDWORD)
        self._close = _bind(api, "EvtClose", w.BOOL, w.HANDLE)
        self._callback = callback_type(self._receive)
        self._handle = subscribe(None, None, "System", _QUERY, None, None, self._callback, _FUTURE_ONLY)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def _receive(self, action, context, event) -> int:
        try:
            if action != 1:  # EvtSubscribeActionDeliver
                logger.warning("System event subscription error %s", event)
                return 0
            used, count = w.DWORD(), w.DWORD()
            self._render(None, event, 1, 0, None, ctypes.byref(used), ctypes.byref(count))
            if not used.value:
                raise ctypes.WinError(ctypes.get_last_error())
            xml = ctypes.create_unicode_buffer(used.value // ctypes.sizeof(ctypes.c_wchar))
            if not self._render(None, event, 1, used.value, xml, ctypes.byref(used), ctypes.byref(count)):
                raise ctypes.WinError(ctypes.get_last_error())
            stamp = _driver_time(xml.value)
            if stamp is not None:
                self._dispatch(_DRIVER, stamp)
        except Exception:
            logger.warning("Cannot read System driver event", exc_info=True)
        return 0

    def close(self) -> None:
        if self._handle:
            self._close(self._handle)
            self._handle = None
        self._callback = None


class ObsLogTail:
    """Keep a high-water mark by OBS session name, never by last write time."""

    def __init__(self, directory: Path):
        self.directory = directory
        self._name = ""
        self._offset = 0
        self._suffix = b""
        self._started = time.time()

    def poll(self, *, initial: bool = False) -> tuple[str, float] | None:
        try:
            with os.scandir(self.directory) as files:
                name = max((f.name for f in files if _LOG_NAME.fullmatch(f.name)
                            and f.is_file(follow_symlinks=False)), default="")
            if not name or name < self._name:
                return None
            with (self.directory / name).open("rb") as stream:
                info = os.fstat(stream.fileno())
                born = getattr(info, "st_birthtime", info.st_ctime)
                if name != self._name:
                    self._name = name
                    self._offset = info.st_size if initial or born < self._started else 0
                    self._suffix = b""
                if info.st_size < self._offset:
                    self._offset = 0
                    self._suffix = b""
                if info.st_size == self._offset:
                    return None
                stream.seek(self._offset)
                while self._offset < info.st_size:
                    chunk = stream.read(min(65536, info.st_size - self._offset))
                    if not chunk:
                        break
                    self._offset += len(chunk)
                    data = self._suffix + chunk
                    if _REMOVED.search(data):
                        self._offset = info.st_size
                        self._suffix = b""
                        # Never restart a replacement which launched after this log.
                        source = "OBS 887A0005" if b"887a0005" in data.lower() else "OBS Device Removed Reason"
                        return source, min(born, time.time())
                    self._suffix = data.rsplit(b"\n", 1)[-1][-32:]
        except FileNotFoundError:
            pass  # OBS has not started or rotated its log during the scan.
        except OSError:
            logger.debug("Cannot read OBS log", exc_info=True)
        return None


class GpuWatchdog:
    def __init__(self, config: ObsConfig, obs: ObsClient, audio: WindowsAudioAlert,
                 notify: WindowsBalloonNotifier, *, clock=time.monotonic):
        self._local = not config.capture_only and config.host == "127.0.0.1"
        self._obs = obs
        self._audio = audio
        self._notify = notify
        self._clock = clock
        self._next_alert = float("-inf")
        self._subscription = None
        self._tail_task = self._recovery = None
        self._stopped = asyncio.Event()

    async def start(self) -> None:
        if os.name != "nt":
            return
        loop = asyncio.get_running_loop()
        self._subscription = DriverSubscription(
            lambda source, stamp: loop.call_soon_threadsafe(self.fault, source, stamp))
        try:
            # Startup cancellation must not race EvtClose against EvtSubscribe.
            await _finish(asyncio.create_task(asyncio.to_thread(self._subscription.start)))
        except (AttributeError, OSError, RuntimeError, ctypes.ArgumentError):
            logger.warning("System driver alerts unavailable", exc_info=True)
        if self._local and (appdata := os.environ.get("APPDATA")):
            tail = ObsLogTail(Path(appdata) / "obs-studio" / "logs")
            await asyncio.to_thread(tail.poll, initial=True)
            self._tail_task = asyncio.create_task(self._watch_log(tail), name="autoclip-obs-log")

    async def _watch_log(self, tail: ObsLogTail) -> None:
        while not self._stopped.is_set():
            try:
                await asyncio.wait_for(self._stopped.wait(), 1.0)
            except TimeoutError:
                signal = await asyncio.to_thread(tail.poll)
                if signal is not None:
                    self.fault(*signal)

    def fault(self, source: str, stamp: float) -> None:
        if self._stopped.is_set():
            return
        now = self._clock()
        quiet_until = self._next_alert
        self._next_alert = now + _QUIET_SECONDS
        if now < quiet_until or (self._recovery and not self._recovery.done()):
            return
        logger.warning("Detected %s", source)
        self._recovery = asyncio.create_task(self._recover(source, stamp), name="autoclip-obs-restart")

    async def _recover(self, source: str, stamp: float) -> None:
        def report(message):
            if not self._stopped.is_set():
                self._notify("OBS 显卡故障提醒", f"检测到 {source}。{message}")

        try:
            await self._audio.play_fault()
        except Exception:
            logger.warning("GPU warning audio unavailable", exc_info=True)
        if self._stopped.is_set():
            return
        if not self._local:
            report("请检查录制主机，必要时手动重启 OBS。")
            return
        try:
            process = await asyncio.to_thread(open_obs, stamp)
            if process is None:
                report("本机 OBS 未运行，请按需手动启动。")
                return
            try:
                if self._stopped.is_set():
                    return
                report("正在重启 OBS 并恢复回放缓存。")
                async with self._obs.prepare_restart():
                    await asyncio.to_thread(process.restart)
            finally:
                process.close()
        except PermissionError:
            logger.warning("OBS restart denied by Windows")
            report("权限不足，请手动重启 OBS。")
        except Exception:
            logger.exception("Automatic OBS restart failed")
            report("无法自动恢复，请手动重启 OBS。")

    def request_stop(self) -> None:
        self._stopped.set()

    async def close(self) -> None:
        self.request_stop()
        if self._subscription is not None:
            await asyncio.to_thread(self._subscription.close)
        # Do not abandon a restart between closing the old instance and relaunch.
        for task in (self._tail_task, self._recovery):
            if task:
                try:
                    await task
                except Exception:
                    logger.exception("GPU watchdog worker failed")
