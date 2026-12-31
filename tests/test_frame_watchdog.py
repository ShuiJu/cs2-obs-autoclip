import array
import asyncio
import base64
import io
import struct
import sys
import threading
import wave
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autoclip import frame_watchdog
from autoclip.config import ObsConfig
from autoclip.cs2_detector import ProcessDetector
from autoclip.frame_watchdog import (
    FRAME_HEIGHT,
    FRAME_WIDTH,
    FrameWatchdog,
    FrozenFrameAlertGate,
    WindowsAudioAlert,
    WindowsBalloonNotifier,
    _ALERT_GAIN,
    _load_alert_wave,
    atomic_store_frame,
    compare_and_store_frame,
)
from autoclip.obs_ws import ObsClient


def png_frame(color: tuple[int, int, int], *, changed_pixel: tuple[int, int, int] | None = None,
              changed_pixels: int = 1) -> bytes:
    pixels = bytearray(color * (FRAME_WIDTH * FRAME_HEIGHT))
    if changed_pixel is not None:
        for index in range(changed_pixels):
            pixels[-3 * (index + 1): -3 * index if index else None] = bytes(changed_pixel)
    scanlines = b"".join(b"\x00" + pixels[row * FRAME_WIDTH * 3:(row + 1) * FRAME_WIDTH * 3]
                         for row in range(FRAME_HEIGHT))
    header = struct.pack(">IIBBBBB", FRAME_WIDTH, FRAME_HEIGHT, 8, 2, 0, 0, 0)

    def chunk(kind: bytes, value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines))
            + chunk(b"IEND", b""))


class Detector(ProcessDetector):
    def __init__(self, running: bool) -> None:
        self.running = running
        self.calls = 0

    def is_running(self) -> bool:
        self.calls += 1
        return self.running


class FakeObs:
    connected = True
    replay_buffer_active = True

    def __init__(self, frame: bytes) -> None:
        self.frame = frame
        self.captures = 0
        self.save_started = asyncio.Event()
        self.release_save = asyncio.Event()
        self.save_calls = 0

    async def capture_program_frame(self, *, width: int, height: int) -> bytes:
        assert (width, height) == (FRAME_WIDTH, FRAME_HEIGHT)
        self.captures += 1
        return self.frame

    async def save_replay_buffer(self) -> None:
        self.save_calls += 1
        self.save_started.set()
        await self.release_save.wait()


class SilentAudio:
    def __init__(self) -> None:
        self.plays = 0
        self.stops = 0

    def play(self) -> bool:
        self.plays += 1
        return True

    def stop(self) -> None:
        self.stops += 1


def test_watchdog_is_dormant_until_cs2_activity_and_samples_on_five_minute_cadence(tmp_path):
    async def scenario():
        detector = Detector(False)
        obs = FakeObs(png_frame((10, 20, 30)))
        sound = SilentAudio()
        watchdog = FrameWatchdog(obs, detector, frame_path=tmp_path / "frame.png",
                                 cadence=0.03, process_poll_interval=0.01, notifier=lambda *_: True,
                                 sound=sound)
        await watchdog.start()
        try:
            await asyncio.sleep(0.05)
            assert obs.captures == 0 and detector.calls == 0
            detector.running = True
            watchdog.note_cs2_activity()
            await asyncio.wait_for(_wait_for_capture(obs), 0.5)
            assert obs.captures == 1
            await asyncio.wait_for(_wait_for_capture(obs, count=2), 0.5)
            for _ in range(100):
                if watchdog.alerts == 1:
                    break
                await asyncio.sleep(0.005)
            assert obs.captures == 2 and watchdog.alerts == 1
            detector.running = False
            async with asyncio.timeout(1):
                while watchdog.active:
                    await asyncio.sleep(0.005)
            assert not watchdog.frame_path.exists()
            assert sound.plays == sound.stops == 1
        finally:
            await watchdog.close()

    asyncio.run(scenario())


def test_active_gsi_burst_does_not_trigger_process_scan_burst(tmp_path):
    async def scenario():
        detector = Detector(True)
        watchdog = FrameWatchdog(FakeObs(png_frame((1, 2, 3))), detector,
                                 frame_path=tmp_path / "frame.png", cadence=60,
                                 process_poll_interval=0.05, notifier=lambda *_: True,
                                 sound=SilentAudio())
        await watchdog.start()
        try:
            watchdog.note_cs2_activity()
            for _ in range(100):
                if watchdog.active:
                    break
                await asyncio.sleep(0.005)
            baseline = detector.calls
            for _ in range(1000):
                watchdog.note_cs2_activity()
            await asyncio.sleep(0.02)
            assert watchdog.active and detector.calls - baseline <= 1
        finally:
            await watchdog.close()

    asyncio.run(scenario())


async def _wait_for_capture(obs: FakeObs, count: int = 1) -> None:
    while obs.captures < count:
        await asyncio.sleep(0.005)


def test_frame_compare_uses_pixels_and_retains_one_atomically_replaced_file(tmp_path):
    path = tmp_path / "obs-program-frame.png"
    first = png_frame((1, 2, 3))
    tiny_overlay_flicker = png_frame((1, 2, 3), changed_pixel=(20, 30, 40))
    changed = png_frame((1, 2, 3), changed_pixel=(20, 30, 40), changed_pixels=8)
    assert compare_and_store_frame(path, first) is None
    assert compare_and_store_frame(path, first) is False
    assert compare_and_store_frame(path, tiny_overlay_flicker) is False
    assert compare_and_store_frame(path, changed) is True
    stale_temp = path.parent / f".{path.name}.stale.tmp"
    stale_temp.write_bytes(b"stale")
    atomic_store_frame(path, first)
    assert path.read_bytes() == first
    assert list(path.parent.glob("obs-program-frame*")) == [path]
    assert not stale_temp.exists()


def test_history_is_deleted_on_game_start_and_exit(tmp_path):
    async def scenario():
        path = tmp_path / "state" / "obs-program-frame.png"
        path.parent.mkdir()
        path.write_bytes(png_frame((9, 9, 9)))
        detector = Detector(True)
        obs = FakeObs(png_frame((10, 20, 30)))
        watchdog = FrameWatchdog(obs, detector, frame_path=path, cadence=60, process_poll_interval=0.01,
                                 notifier=lambda *_: True, sound=SilentAudio())
        await watchdog.start()
        try:
            assert not path.exists()
            path.write_bytes(png_frame((8, 8, 8)))
            watchdog.note_cs2_activity()
            for _ in range(100):
                if watchdog.active:
                    break
                await asyncio.sleep(0.005)
            assert watchdog.active and not path.exists()
            path.write_bytes(png_frame((7, 7, 7)))
            detector.running = False
            for _ in range(100):
                if not watchdog.active:
                    break
                await asyncio.sleep(0.005)
            assert not watchdog.active and not path.exists()
        finally:
            await watchdog.close()

    asyncio.run(scenario())


def test_locked_history_cannot_trigger_first_sample_or_prevent_shutdown(tmp_path, monkeypatch):
    async def scenario():
        path = tmp_path / "frame.png"
        obs = FakeObs(png_frame((1, 2, 3)))
        path.write_bytes(obs.frame)
        monkeypatch.setattr(frame_watchdog, "delete_historical_frame", Mock(side_effect=PermissionError))
        sound = SilentAudio()
        watchdog = FrameWatchdog(obs, Detector(True), frame_path=path, notifier=lambda *_: True, sound=sound)
        await watchdog.start()
        try:
            watchdog.note_cs2_activity()
            async with asyncio.timeout(1):
                while not watchdog.active:
                    await asyncio.sleep(0.005)
            await watchdog._capture_once()
            assert sound.plays == 0
            await watchdog._capture_once()
            assert sound.plays == 1
        finally:
            await watchdog.close()
        assert sound.stops == 1

    asyncio.run(scenario())


def test_program_scene_capture_does_not_use_preview_and_requests_minimal_png():
    async def scenario():
        client = ObsClient(ObsConfig())
        calls = []
        image = png_frame((1, 2, 3))

        async def request(request_type, request_data=None, *, timeout=5.0):
            calls.append((request_type, request_data))
            if request_type == "GetCurrentProgramScene":
                return {"sceneName": "CS2 Program"}
            return {"imageData": "data:image/png;base64," + base64.b64encode(image).decode("ascii")}

        client.request = request
        assert await client.capture_program_frame(width=FRAME_WIDTH, height=FRAME_HEIGHT) == image
        assert calls == [
            ("GetCurrentProgramScene", None),
            ("GetSourceScreenshot", {
                "sourceName": "CS2 Program",
                "imageFormat": "png",
                "imageWidth": FRAME_WIDTH,
                "imageHeight": FRAME_HEIGHT,
            }),
        ]

    asyncio.run(scenario())


def test_watchdog_capture_never_calls_replay_buffer_save(tmp_path):
    async def scenario():
        obs = FakeObs(png_frame((1, 2, 3)))
        detector = Detector(True)
        watchdog = FrameWatchdog(obs, detector, frame_path=tmp_path / "frame.png", notifier=lambda *_: True)
        watchdog._active = True
        save = asyncio.create_task(obs.save_replay_buffer())
        await obs.save_started.wait()
        await watchdog._capture_once()
        assert obs.captures == 1 and obs.save_calls == 1 and not save.done()
        obs.release_save.set()
        await save
        await watchdog.close()

    asyncio.run(scenario())


def test_frozen_notification_and_audio_are_throttled_until_recovery():
    sent = []
    sound = SilentAudio()
    now = [0.0]
    gate = FrozenFrameAlertGate(lambda title, message: sent.append((title, message)) or True,
                                clock=lambda: now[0], cooldown=10, sound=sound)
    assert gate.observe(None) is False
    assert gate.observe(False) is True
    assert gate.observe(False) is False
    now[0] = 10
    assert gate.observe(False) is True
    assert gate.observe(True) is False
    assert sound.stops == 1
    assert gate.observe(False) is True
    assert len(sent) == 3
    assert "OBS 录制画面提醒" in sent[0][0]
    assert "冻结" in sent[0][1] and "回放缓存" in sent[0][1]


def test_bundled_mp3_paths(tmp_path, monkeypatch):
    asset = Path("assets/warning.mp3")
    source = frame_watchdog._bundled_warning_mp3_path()
    assert source == Path(__file__).resolve().parents[1] / asset and source.is_file()
    monkeypatch.setattr(frame_watchdog, "__file__", str(tmp_path / "autoclip/frame_watchdog.py"))
    assert frame_watchdog._bundled_warning_mp3_path() == tmp_path / "autoclip" / asset
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_internal"), raising=False)
    assert frame_watchdog._bundled_warning_mp3_path() == tmp_path / "_internal" / asset


@pytest.mark.parametrize("recover", [True, False])
def test_default_mp3_one_worker_full_volume_and_close(monkeypatch, recover):
    started = threading.Event()
    commands = []
    threads = set()

    def mci(command):
        threads.add(threading.get_ident())
        commands.append(command)
        if command.startswith("status "):
            return "11871" if recover else "1"
        if command.startswith("play "):
            started.set()

    monkeypatch.setattr(frame_watchdog, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(frame_watchdog, "_mci", mci)
    monkeypatch.setattr(frame_watchdog, "winsound", None)
    alert = WindowsAudioAlert()
    gate = FrozenFrameAlertGate(lambda *_: False, sound=alert)
    try:
        assert gate.observe(False) and started.wait(1)
        if recover:
            gate.observe(True)
        alert._worker.join(1)
        assert not alert._worker.is_alive()
    finally:
        alert.stop()
    assert len(threads) == 1 and threading.get_ident() not in threads
    alias = commands[0].split()[-1]
    assert commands == [
        f'open "{frame_watchdog._bundled_warning_mp3_path()}" type mpegvideo alias {alias}',
        f"status {alias} length", f"setaudio {alias} volume to 1000", f"play {alias}",
        *([f"stop {alias}"] if recover else []), f"close {alias}",
    ]


@pytest.mark.parametrize("failure", ["missing", "open", "play"])
def test_mp3_failure_releases_device_and_plays_wav(monkeypatch, tmp_path, failure):
    commands = []

    def mci(command):
        action = command.split()[0]
        commands.append(action)
        if action == failure:
            raise OSError("MCI failure")
        return "1000"

    if failure == "missing":
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    sound = SimpleNamespace(PlaySound=Mock(), SND_MEMORY=4, SND_NODEFAULT=2)
    monkeypatch.setattr(frame_watchdog, "_mci", mci)
    monkeypatch.setattr(frame_watchdog, "winsound", sound)
    monkeypatch.setattr(frame_watchdog, "_load_alert_wave", lambda: b"fallback")
    WindowsAudioAlert()._play_worker()
    assert commands == {"missing": [], "open": ["open"], "play": ["open", "status", "setaudio", "play", "close"]}[failure]
    sound.PlaySound.assert_called_once_with(b"fallback", 6)


def test_steam_selection_skips_mp3_and_stops_wav_off_thread(monkeypatch):
    class FakeWinSound:
        SND_MEMORY = 1
        SND_NODEFAULT = 2

        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.calls = []

        def PlaySound(self, sound, flags):
            self.calls.append((sound, flags, threading.get_ident()))
            if sound is not None:
                self.started.set()
                self.release.wait(1)
            else:
                self.release.set()

    fake = FakeWinSound()
    monkeypatch.setattr(frame_watchdog, "winsound", fake)
    monkeypatch.setattr(frame_watchdog, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(frame_watchdog, "_load_alert_wave", lambda: b"steam")
    monkeypatch.setattr(frame_watchdog, "_mci", lambda cmd: pytest.fail(cmd))
    alert = WindowsAudioAlert("steam")
    assert alert.play() is True
    assert fake.started.wait(0.5)
    assert alert._worker.is_alive()
    alert.stop()
    alert._worker.join(1)
    assert [(sound, flags) for sound, flags, _ in fake.calls] == [(b"steam", 3), (None, 0)]
    assert all(thread != threading.get_ident() for _sound, _flags, thread in fake.calls)


def test_load_alert_wave_scales_steam_pcm16_by_6db_and_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(frame_watchdog, "_registry_steam_path", lambda: tmp_path)
    source = tmp_path / "resource/warning.wav"
    source.parent.mkdir()
    samples = array.array("h", [20_000, -20_000, 10_000, -10_000])
    with wave.open(str(source), "wb") as wav_file:
        wav_file.setnchannels(2)
        wav_file.setsampwidth(2)
        wav_file.setframerate(44_100)
        wav_file.writeframes(samples.tobytes())

    scaled_bytes = _load_alert_wave()
    with wave.open(io.BytesIO(scaled_bytes), "rb") as scaled_wav:
        assert (scaled_wav.getnchannels(), scaled_wav.getsampwidth(), scaled_wav.getframerate(),
                scaled_wav.getnframes()) == (2, 2, 44_100, 2)
        out = array.array("h")
        out.frombytes(scaled_wav.readframes(2))
    assert list(out) == [round(s * _ALERT_GAIN) for s in samples]
    assert abs(max(out) / max(samples) - 10 ** (-6 / 20)) < 0.001

    invalid = tmp_path / "bad.wav"
    invalid.write_bytes(b"not a wav")
    corrupt = tmp_path / "bad-chunk.wav"
    corrupt.write_bytes(struct.pack("<4sI8sI", b"RIFF", 12, b"WAVEJUNK", 42))
    for candidate in (tmp_path / "missing.wav", invalid, corrupt):
        fallback = _load_alert_wave(candidate)
        assert fallback.startswith(b"RIFF") and fallback[8:12] == b"WAVE"


def test_windows_notifier_has_no_non_windows_side_effect(monkeypatch):
    monkeypatch.setattr(frame_watchdog.os, "name", "posix")
    assert WindowsBalloonNotifier()("title", "message") is False


def test_windows_notifier_dispatches_through_its_platform_adapter(monkeypatch):
    calls = []
    finished = threading.Event()
    monkeypatch.setattr(frame_watchdog.os, "name", "nt")

    def fake_notify(title, message):
        calls.append((title, message, threading.get_ident()))
        finished.set()

    monkeypatch.setattr(WindowsBalloonNotifier, "_notify",
                        staticmethod(fake_notify))
    main_thread = threading.get_ident()
    assert WindowsBalloonNotifier()("title", "message") is True
    assert finished.wait(0.5)
    assert calls and calls[0][:2] == ("title", "message") and calls[0][2] != main_thread
