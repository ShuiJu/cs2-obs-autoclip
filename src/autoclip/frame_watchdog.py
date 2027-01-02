"""Low-overhead health checks for the OBS program scene."""

from __future__ import annotations

import array
import asyncio
import ctypes
import io
import logging
import math
import os
import struct
import sys
import tempfile
import threading
import time
import wave
import zlib
from collections.abc import Callable
from ctypes import wintypes as w
from pathlib import Path
from typing import Protocol

try:
    import winsound
except ImportError:
    winsound = None

from .clipper import _disk
from .cs2_detector import ProcessDetector, ProcessState
from .steam_locator import _registry_steam_path
from .win32 import bind

logger = logging.getLogger(__name__)

WATCHDOG_INTERVAL_SEC = 5 * 60.0
FRAME_WIDTH = 32
FRAME_HEIGHT = 18
FROZEN_ALERT_REPEAT_SEC = 10 * 60.0
FROZEN_NOTIFICATION_COOLDOWN_SEC = FROZEN_ALERT_REPEAT_SEC
ACTIVE_PROCESS_POLL_SEC = 5.0
HISTORICAL_FRAME_FILENAME = "obs-program-frame.png"
_PIXEL_DELTA_THRESHOLD = 8
_MIN_CHANGED_PIXEL_RATIO = 0.01

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_IHDR = b"IHDR"
_PNG_IDAT = b"IDAT"
_PNG_IEND = b"IEND"
_SUPPORTED_COLOR_TYPES = {0: 1, 2: 3, 4: 2, 6: 4}


class FrameWatchdogObs(Protocol):
    @property
    def connected(self) -> bool: ...

    @property
    def replay_buffer_active(self) -> bool: ...

    async def capture_program_frame(self, *, width: int, height: int) -> bytes: ...


class NotificationDispatch(Protocol):
    def __call__(self, title: str, message: str) -> bool: ...


class AudibleAlert(Protocol):
    def play(self) -> bool: ...

    def stop(self) -> None: ...


_ALERT_GAIN_DB = -6.0
_ALERT_GAIN = 10 ** (_ALERT_GAIN_DB / 20)
_STEAM_WARNING_FALLBACK = Path(r"C:\Program Files (x86)\Steam\resource\warning.wav")


def _bundled_warning_mp3_path() -> Path:
    package = Path(__file__).resolve().parent
    # A wheel puts assets under autoclip/, a checkout keeps them alongside src/.
    root = package.parent.parent if package.parent.name == "src" else package
    return Path(getattr(sys, "_MEIPASS", root)) / "assets" / "warning.mp3"


def _mci(command: str) -> str:
    result = ctypes.create_unicode_buffer(64)
    send = bind(ctypes.windll.winmm, "mciSendStringW", w.DWORD, w.LPCWSTR, w.LPWSTR, w.UINT, w.HWND)
    error = send(command, result, len(result), None)
    if error:
        raise OSError(error, f"MCI {command.split()[0]} failed")
    return result.value


def _play_mp3(path: Path, cancel: threading.Event) -> None:
    """Own the MCI device on this worker, including cancellation and error cleanup."""
    alias = f"autoclip{id(cancel)}"
    _mci(f'open "{path}" type mpegvideo alias {alias}')
    try:
        length_ms = int(_mci(f"status {alias} length"))
        if length_ms <= 0:
            raise ValueError("Empty alert MP3")
        _mci(f"setaudio {alias} volume to 1000")
        if cancel.is_set():
            return
        # MCI plays asynchronously. Give the decoder a short margin at the end.
        _mci(f"play {alias}")
        if cancel.wait(length_ms / 1000 + 0.25):
            _mci(f"stop {alias}")
    finally:
        _mci(f"close {alias}")


def _steam_warning_wav_path() -> Path | None:
    root = _registry_steam_path()
    candidates = [root / "resource" / "warning.wav"] if root is not None else []
    if _STEAM_WARNING_FALLBACK not in candidates:
        candidates.append(_STEAM_WARNING_FALLBACK)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _scale_pcm16_wav(path: Path, gain: float) -> bytes:
    with wave.open(str(path), "rb") as source:
        if source.getcomptype() != "NONE" or source.getsampwidth() != 2:
            raise ValueError(f"Unsupported WAV format: {path}")
        channels = source.getnchannels()
        sample_rate = source.getframerate()
        frame_count = source.getnframes()
        frames = source.readframes(frame_count)
        if not frames or len(frames) != frame_count * channels * 2:
            raise ValueError(f"Empty or truncated WAV: {path}")
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    for index, sample in enumerate(samples):
        scaled = round(sample * gain)
        samples[index] = -32_768 if scaled < -32_768 else (32_767 if scaled > 32_767 else scaled)
    if sys.byteorder != "little":
        samples.byteswap()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(2)
        target.setframerate(sample_rate)
        target.writeframes(samples.tobytes())
    return buffer.getvalue()


def _build_alert_wave() -> bytes:
    sample_rate = 44_100
    segments = ((880, 0.28), (0, 0.08), (1320, 0.28), (0, 0.08),
                (1760, 0.28), (0, 0.08), (1320, 0.28), (0, 0.08), (880, 0.42))
    payload = bytearray()
    for frequency, duration in segments:
        for index in range(round(sample_rate * duration)):
            sample = 0 if frequency == 0 else int(
                (0.72 * _ALERT_GAIN) * 32_767 * math.sin(2 * math.pi * frequency * index / sample_rate)
            )
            payload.extend(struct.pack("<h", sample))
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(payload), b"WAVE", b"fmt ",
        16, 1, 1, sample_rate, sample_rate * 2, 2, 16, b"data", len(payload),
    )
    return header + payload


def _load_alert_wave(path: Path | None = None, *, gain: float = _ALERT_GAIN) -> bytes:
    try:
        source = path if path is not None else _steam_warning_wav_path()
        if source is not None:
            return _scale_pcm16_wav(source, gain)
    except (EOFError, OSError, RuntimeError, ValueError, struct.error, wave.Error):
        logger.debug("Steam warning unavailable, using synthesized alert", exc_info=True)
    return _build_alert_wave()


class WindowsAudioAlert:
    """The watchdog loop controls one worker, independent of Windows notifications."""

    def __init__(self, sound: str = "default") -> None:
        self._sound = sound
        self._worker: threading.Thread | None = None
        self._purge: threading.Thread | None = None
        self._fault_worker: threading.Thread | None = None
        self._ding: threading.Thread | None = None
        self._closed = False
        self._cancel = threading.Event()
        self._wav_playing = False
        self._wave_bytes: bytes | None = None

    def play(self) -> bool:
        if self._closed or os.name != "nt":
            return False
        if self._worker is not None and self._worker.is_alive():
            return True
        self._cancel.clear()
        # Let the worker finish closing its device even during interpreter shutdown.
        self._worker = threading.Thread(target=self._play_worker, name="autoclip-frozen-audio", daemon=False)
        try:
            self._worker.start()
        except (OSError, RuntimeError):
            self._worker = None
            return False
        return True

    def confirm_mark(self) -> None:
        if self._closed or os.name != "nt" or (self._ding and self._ding.is_alive()):
            return
        worker = threading.Thread(target=self._play_ding, name="autoclip-round-ding")
        try:
            worker.start()
            self._ding = worker
        except (OSError, RuntimeError):
            logger.debug("Cannot start confirmation sound", exc_info=True)

    def _play_ding(self) -> None:
        # A separate waveaudio device cannot cancel a PlaySound WAV or the MP3.
        path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Media" / "Windows Ding.wav"
        alias = f"ding{id(self)}"
        try:
            _mci(f'open "{path}" type waveaudio alias {alias}')
            try:
                _mci(f"play {alias} wait")
            finally:
                _mci(f"close {alias}")
        except (AttributeError, OSError):
            logger.debug("Round confirmation sound unavailable", exc_info=True)

    async def play_fault(self) -> None:
        # PlaySound(None) stops *any* WAV in this process. Serialize cancellation
        # and reuse the single configured player for both watchdogs.
        if self._worker is not None and self._worker.is_alive():
            self.stop()
        await self._join()
        if self.play():
            self._fault_worker = self._worker

    async def _join(self) -> None:
        for worker in (self._worker, self._purge):
            if worker is not None and worker.is_alive():
                await asyncio.to_thread(worker.join)

    async def close(self) -> None:
        self._closed = True
        self._fault_worker = None
        self.stop()
        await self._join()
        if self._ding is not None:
            await asyncio.to_thread(self._ding.join)

    def _play_worker(self) -> None:
        if self._sound == "default":
            try:
                path = _bundled_warning_mp3_path()
                if path.is_file() and not self._cancel.is_set():
                    _play_mp3(path, self._cancel)
                    return
            except (AttributeError, OSError, ValueError):
                logger.debug("Bundled MP3 unavailable, trying Steam warning", exc_info=True)
        if self._cancel.is_set() or winsound is None:
            return
        try:
            if self._wave_bytes is None:
                self._wave_bytes = _load_alert_wave()
            self._wav_playing = True
            if not self._cancel.is_set():
                winsound.PlaySound(self._wave_bytes, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        except (OSError, RuntimeError):
            logger.debug("Windows audio alert playback failed", exc_info=True)
        finally:
            self._wav_playing = False

    def stop(self) -> None:
        if self._worker is None or self._worker is self._fault_worker or self._cancel.is_set():
            return
        self._cancel.set()
        if not self._wav_playing:
            return
        worker = threading.Thread(target=self._purge_worker, name="autoclip-frozen-audio-stop", daemon=True)
        try:
            worker.start()
            self._purge = worker
        except (OSError, RuntimeError):
            logger.debug("Windows audio alert stop failed", exc_info=True)

    @staticmethod
    def _purge_worker() -> None:
        try:
            if winsound is None:
                return
            # SND_PURGE is unsupported on modern Windows.
            winsound.PlaySound(None, 0)
        except (ImportError, OSError, RuntimeError):
            logger.debug("Windows audio alert purge failed", exc_info=True)


def default_historical_frame_path() -> Path:
    """Return state storage outside the repository and highlights directory."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "CS2-OBS-AutoClip" / "state" / HISTORICAL_FRAME_FILENAME


def _paeth(left: int, above: int, upper_left: int) -> int:
    predictor = left + above - upper_left
    left_distance = abs(predictor - left)
    above_distance = abs(predictor - above)
    upper_left_distance = abs(predictor - upper_left)
    if left_distance <= above_distance and left_distance <= upper_left_distance:
        return left
    if above_distance <= upper_left_distance:
        return above
    return upper_left


def _unfilter_png(raw: bytes, width: int, height: int, channels: int) -> bytes:
    stride = width * channels
    expected = height * (stride + 1)
    if len(raw) != expected:
        raise ValueError("PNG scanline data has an unexpected length")
    pixels = bytearray(height * stride)
    source_offset = 0
    for row in range(height):
        filter_type = raw[source_offset]
        source_offset += 1
        current = bytearray(raw[source_offset:source_offset + stride])
        source_offset += stride
        previous_offset = (row - 1) * stride
        output_offset = row * stride
        for index in range(stride):
            left = current[index - channels] if index >= channels else 0
            above = pixels[previous_offset + index] if row else 0
            upper_left = pixels[previous_offset + index - channels] if row and index >= channels else 0
            if filter_type == 1:
                current[index] = (current[index] + left) & 0xFF
            elif filter_type == 2:
                current[index] = (current[index] + above) & 0xFF
            elif filter_type == 3:
                current[index] = (current[index] + ((left + above) // 2)) & 0xFF
            elif filter_type == 4:
                current[index] = (current[index] + _paeth(left, above, upper_left)) & 0xFF
            elif filter_type != 0:
                raise ValueError(f"Unsupported PNG filter type {filter_type}")
        pixels[output_offset:output_offset + stride] = current
    return bytes(pixels)


def decode_png_pixels(data: bytes) -> tuple[int, int, int, bytes]:
    """Decode the small 8-bit PNG returned by OBS using the standard library."""
    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("OBS screenshot is not a PNG")
    offset = len(_PNG_SIGNATURE)
    width = height = bit_depth = color_type = interlace = None
    compressed = bytearray()
    while offset + 12 <= len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        offset += 4
        chunk_type = data[offset:offset + 4]
        offset += 4
        end = offset + length
        if end + 4 > len(data):
            raise ValueError("Truncated PNG chunk")
        chunk = data[offset:end]
        offset = end + 4  # CRC is validated by OBS and need not be recomputed here.
        if chunk_type == _PNG_IHDR:
            if len(chunk) != 13:
                raise ValueError("Invalid PNG header")
            width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            if (not width or not height or bit_depth != 8 or compression != 0
                    or filter_method != 0 or interlace != 0 or color_type not in _SUPPORTED_COLOR_TYPES):
                raise ValueError("Unsupported OBS PNG format")
        elif chunk_type == _PNG_IDAT:
            compressed.extend(chunk)
        elif chunk_type == _PNG_IEND:
            break
    if width is None or height is None or not compressed:
        raise ValueError("PNG has no image data")
    channels = _SUPPORTED_COLOR_TYPES[color_type]
    try:
        raw = zlib.decompress(bytes(compressed))
    except zlib.error as error:
        raise ValueError("Invalid PNG compression") from error
    return width, height, channels, _unfilter_png(raw, width, height, channels)


def _temporary_paths(path: Path) -> list[Path]:
    if not path.parent.is_dir():
        return []
    return list(path.parent.glob(f".{path.name}.*.tmp"))


def delete_historical_frame(path: Path) -> None:
    """Delete the current frame and any interrupted atomic-write temporary."""
    path = Path(path)
    path.unlink(missing_ok=True)
    for temporary in _temporary_paths(path):
        temporary.unlink(missing_ok=True)


def atomic_store_frame(path: Path, frame: bytes) -> None:
    """Atomically replace the one retained historical frame."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for stale in _temporary_paths(path):
        stale.unlink(missing_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            file.write(frame)
            file.flush()
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _meaningfully_changed(previous: tuple[int, int, int, bytes], current: tuple[int, int, int, bytes]) -> bool:
    previous_width, previous_height, previous_channels, previous_pixels = previous
    current_width, current_height, current_channels, current_pixels = current
    if (previous_width, previous_height, previous_channels) != (current_width, current_height, current_channels):
        return True
    channels = min(current_channels, 3)
    minimum_changed = max(4, round(current_width * current_height * _MIN_CHANGED_PIXEL_RATIO))
    changed_pixels = 0
    for offset in range(0, len(current_pixels), current_channels):
        if any(abs(current_pixels[offset + channel] - previous_pixels[offset + channel]) >= _PIXEL_DELTA_THRESHOLD
               for channel in range(channels)):
            changed_pixels += 1
            if changed_pixels >= minimum_changed:
                return True
    return False


def compare_and_store_frame(path: Path, frame: bytes) -> bool | None:
    """Compare decoded pixels, replace the historical frame, and return the result.

    ``None`` means that there was no valid previous frame, so no frozen alert is
    emitted for the first observation of a game session.
    """
    current = decode_png_pixels(frame)
    previous_path = Path(path)
    changed = None
    if previous_path.is_file():
        try:
            previous = decode_png_pixels(previous_path.read_bytes())
        except (OSError, ValueError):
            logger.debug("Discarding invalid historical OBS frame %s", previous_path)
        else:
            changed = _meaningfully_changed(previous, current)
    atomic_store_frame(previous_path, frame)
    return changed


class FrozenFrameAlertGate:
    """Repeat a frozen alert at a bounded cadence until the picture changes."""

    def __init__(self, dispatch: NotificationDispatch, *, clock: Callable[[], float] = time.monotonic,
                 cooldown: float = FROZEN_NOTIFICATION_COOLDOWN_SEC,
                 sound: AudibleAlert | None = None) -> None:
        self._dispatch = dispatch
        self._clock = clock
        self._cooldown = max(0.0, float(cooldown))
        self._last_alert = float("-inf")
        self._sound = sound

    def observe(self, changed: bool | None) -> bool:
        if changed is None:
            return False
        if changed:
            self.reset()
            return False
        now = self._clock()
        if now - self._last_alert < self._cooldown:
            return False
        try:
            notification_sent = bool(self._dispatch(
                "OBS 录制画面提醒",
                "OBS 录制画面可能已经冻结或保持不变，请检查游戏采集和回放缓存。",
            ))
        except Exception:
            logger.debug("Windows frozen-frame notification failed", exc_info=True)
            notification_sent = False
        try:
            sound_sent = self._sound.play() if self._sound is not None else False
        except Exception:
            logger.debug("Windows frozen-frame audio alert failed", exc_info=True)
            sound_sent = False
        sent = notification_sent or sound_sent
        if sent:
            self._last_alert = now
        return sent

    def reset(self) -> None:
        self._last_alert = float("-inf")
        if self._sound is not None:
            self._sound.stop()


class WindowsBalloonNotifier:
    """Dispatch a tray balloon through Shell_NotifyIcon without activating a window."""

    def __init__(self) -> None:
        self._closed = threading.Event()
        self._workers: list[threading.Thread] = []

    def __call__(self, title: str, message: str) -> bool:
        if os.name != "nt" or self._closed.is_set():
            return False
        try:
            worker = threading.Thread(target=self._notify, args=(title, message),
                                      name="autoclip-frozen-notification", daemon=True)
            worker.start()
            self._workers = [t for t in self._workers if t.is_alive()] + [worker]
            return True
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            logger.debug("Windows notification dispatch failed", exc_info=True)
            return False

    async def close(self) -> None:
        self._closed.set()
        for worker in self._workers:
            await asyncio.to_thread(worker.join)
        self._workers.clear()

    def _notify(self, title: str, message: str) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        HWND = ctypes.c_void_p

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("hWnd", HWND),
                ("uID", ctypes.c_uint),
                ("uFlags", ctypes.c_uint),
                ("uCallbackMessage", ctypes.c_uint),
                ("hIcon", HWND),
                ("szTip", ctypes.c_wchar * 128),
                ("dwState", ctypes.c_uint),
                ("dwStateMask", ctypes.c_uint),
                ("szInfo", ctypes.c_wchar * 256),
                ("uTimeoutOrVersion", ctypes.c_uint),
                ("szInfoTitle", ctypes.c_wchar * 64),
                ("dwInfoFlags", ctypes.c_uint),
                ("guidItem", ctypes.c_byte * 16),
                ("hBalloonIcon", HWND),
            ]

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", HWND),
                ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t),
                ("lParam", ctypes.c_ssize_t),
                ("time", ctypes.c_uint),
                ("pt", POINT),
                ("lPrivate", ctypes.c_uint),
            ]

        create = bind(user32, "CreateWindowExW", HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, HWND, w.HMENU,
                      w.HINSTANCE, ctypes.c_void_p)
        destroy = bind(user32, "DestroyWindow", w.BOOL, HWND)
        load_icon = bind(user32, "LoadIconW", w.HICON, w.HINSTANCE, ctypes.c_void_p)
        notify = bind(shell32, "Shell_NotifyIconW", w.BOOL, w.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
        peek = bind(user32, "PeekMessageW", w.BOOL, ctypes.POINTER(MSG), HWND, w.UINT, w.UINT, w.UINT)
        dispatch = bind(user32, "DispatchMessageW", ctypes.c_ssize_t, ctypes.POINTER(MSG))
        hwnd = None
        added = False
        data = None
        try:
            # Built-in class, message-only parent. No visible window or callback lifetime.
            hwnd = create(0, "STATIC", "", 0, 0, 0, 0, 0, HWND(-3), None, None, None)
            if not hwnd:
                return
            icon = load_icon(None, 32516)  # IDI_INFORMATION
            data = NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            data.hWnd = hwnd
            data.uID = 1
            data.uFlags = 0x0002 | 0x0004  # NIF_ICON | NIF_TIP
            data.hIcon = icon
            data.szTip = "CS2 OBS AutoClip"
            added = bool(notify(0, ctypes.byref(data)))  # NIM_ADD
            if not added:
                return
            data.uFlags = 0x00000010  # NIF_INFO
            data.szInfo = message
            data.szInfoTitle = title
            data.dwInfoFlags = 0x00000001 | 0x00000010  # NIIF_INFO | NIIF_NOSOUND
            notify(1, ctypes.byref(data))  # NIM_MODIFY
            deadline = time.monotonic() + 10
            msg = MSG()
            while time.monotonic() < deadline and not self._closed.wait(0.2):
                while peek(ctypes.byref(msg), hwnd, 0, 0, 1):
                    dispatch(ctypes.byref(msg))
        except (AttributeError, OSError, TypeError, ValueError):
            logger.debug("Windows notification worker failed", exc_info=True)
        finally:
            if hwnd and added and data is not None:
                notify(2, ctypes.byref(data))  # NIM_DELETE
            if hwnd:
                destroy(hwnd)


class FrameWatchdog:
    """Watch the active CS2 session and sample OBS once every five minutes."""

    def __init__(self, obs: FrameWatchdogObs, detector: ProcessDetector, *,
                 frame_path: Path | None = None, clock: Callable[[], float] = time.monotonic,
                 cadence: float = WATCHDOG_INTERVAL_SEC, process_poll_interval: float = ACTIVE_PROCESS_POLL_SEC,
                 notifier: NotificationDispatch | None = None, sound: AudibleAlert | None = None) -> None:
        self._obs = obs
        self._detector = detector
        self._frame_path = Path(frame_path) if frame_path is not None else default_historical_frame_path()
        self._clock = clock
        self._cadence = float(cadence)
        self._process_poll_interval = max(0.1, float(process_poll_interval))
        if self._cadence <= 0:
            raise ValueError("cadence must be positive")
        self._alert_gate = FrozenFrameAlertGate(notifier or WindowsBalloonNotifier(), clock=clock, sound=sound)
        self._stop = asyncio.Event()
        self._activate = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._active = False
        self._has_baseline = False
        self._next_capture_at: float | None = None
        self.captures = 0
        self.alerts = 0

    @property
    def active(self) -> bool:
        return self._active

    @property
    def frame_path(self) -> Path:
        return self._frame_path

    def note_cs2_activity(self) -> None:
        """Mark an accepted GSI packet as evidence that CS2 is active."""
        if not self._stop.is_set() and not self._active:
            self._activate.set()

    async def start(self) -> asyncio.Task[None]:
        if self._task is not None:
            return self._task
        await self._clear_history()
        self._task = asyncio.create_task(self._run(), name="autoclip-frame-watchdog")
        return self._task

    async def _clear_history(self) -> None:
        self._has_baseline = False
        try:
            await _disk(delete_historical_frame, self._frame_path)
        except OSError:
            logger.debug("Could not clear OBS frame history %s", self._frame_path, exc_info=True)

    def request_stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self._activate.set()
        self._alert_gate.reset()

    async def close(self) -> None:
        self.request_stop()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if task is not None or self._active:
            self._active = False
            await self._clear_history()

    async def _run(self) -> None:
        try:
            while not self._stop.is_set():
                await self._activate.wait()
                self._activate.clear()
                if self._stop.is_set():
                    return
                state = await asyncio.to_thread(self._scan)
                if state is not ProcessState.RUNNING:
                    continue
                await self._clear_history()
                self._activate.clear()
                self._active = True
                self._next_capture_at = self._clock() + self._cadence
                while self._active and not self._stop.is_set():
                    now = self._clock()
                    until_capture = max(0.0, (self._next_capture_at or now) - now)
                    delay = min(self._process_poll_interval, until_capture)
                    try:
                        async with asyncio.timeout(delay):
                            await self._stop.wait()
                    except TimeoutError:
                        pass
                    if self._stop.is_set():
                        return
                    state = await asyncio.to_thread(self._scan)
                    if state is ProcessState.ABSENT:
                        await self._deactivate()
                        break
                    if self._next_capture_at is not None and self._clock() >= self._next_capture_at:
                        if state is ProcessState.RUNNING and not self._stop.is_set():
                            await self._capture_once()
                        # Never replay missed checks back-to-back after sleep or a slow OBS response.
                        self._next_capture_at = self._clock() + self._cadence
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("OBS frame watchdog stopped after an unexpected error")

    def _scan(self) -> ProcessState:
        result = self._detector.is_running()
        if isinstance(result, ProcessState):
            return result
        if type(result) is bool:
            return ProcessState.RUNNING if result else ProcessState.ABSENT
        return ProcessState.UNKNOWN

    async def _deactivate(self) -> None:
        self._next_capture_at = None
        self._alert_gate.reset()
        await self._clear_history()
        self._active = False

    async def _capture_once(self) -> None:
        if not self._active or not self._obs.connected or not self._obs.replay_buffer_active:
            return
        try:
            frame = await self._obs.capture_program_frame(width=FRAME_WIDTH, height=FRAME_HEIGHT)
            # Shutdown must finish a pending replacement before deleting the frame.
            changed = await _disk(compare_and_store_frame, self._frame_path, frame)
        except (OSError, ValueError, RuntimeError) as error:
            logger.debug("OBS frame watchdog sample failed: %s", error)
            return
        self.captures += 1
        # A locked file may have survived cleanup from a previous CS2 session.
        if not self._has_baseline:
            self._has_baseline = True
            return
        if not self._stop.is_set() and self._alert_gate.observe(changed):
            self.alerts += 1
