from __future__ import annotations

import asyncio
import json
from datetime import datetime
from dataclasses import replace
from pathlib import Path

import pytest

from autoclip.clipper import Clipper
from autoclip.config import AppConfig, GsiConfig, ObsConfig, OutputConfig, SystemConfig
from autoclip.cs2_detector import Cs2ExitGate, ProcessDetector, Win32ProcessDetector
from autoclip.pending_store import PendingClip, PendingStore
from autoclip.service import AutoClipService
from autoclip.state_machine import RoundContext, SaveDecision


class ToggleDetector(ProcessDetector):
    def __init__(self, running: bool):
        self.running = running

    def is_running(self) -> bool:
        return self.running


class LocalObs:
    connected = True
    replay_buffer_active = True

    def __init__(self, path: Path):
        self.path = path
        self.closed = asyncio.Event()
        self.saves = 0

    async def run(self) -> None:
        await self.closed.wait()

    async def close(self) -> None:
        self.closed.set()

    async def save_replay_buffer(self) -> Path:
        self.saves += 1
        self.path.write_bytes(b"replay")
        return self.path


class RecordingClipper:
    def __init__(self):
        self.calls: list[Path] = []
        self.done = asyncio.Event()

    async def process(self, replay, ctx, saved_at, *, saved_at_wall=None):
        self.calls.append(replay)
        self.done.set()
        return replay


def make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        gsi=GsiConfig(port=0, auth_token="test"),
        obs=ObsConfig(port=1),
        output=OutputConfig(output_dir=tmp_path / "clips", trim_mode="none"),
        system=replace(AppConfig().system, cs2_poll_interval_sec=0.01),
    )


def make_context() -> RoundContext:
    return RoundContext(map_name="de_mirage", map_mode="competitive", round_num=4,
                        own_kills=4, own_hs_kills=2, kill_timestamps=[10.0, 11.0],
                        round_started_at=1.0)


def make_record(tmp_path: Path, name: str, *, saved_at_wall="2026-12-13T10:20:30") -> PendingClip:
    replay = tmp_path / name
    replay.write_bytes(b"replay")
    return PendingClip(name, replay, 123.5, saved_at_wall, make_context())


def test_clipper_uses_wall_time_for_filename_and_metadata(tmp_path):
    replay = tmp_path / "raw.mkv"
    replay.write_bytes(b"raw")
    wall = datetime(2026, 12, 13, 10, 20, 30)
    config = make_config(tmp_path)
    output = asyncio.run(Clipper(config).process(replay, make_context(), 123.5,
                                                  saved_at_wall=wall))
    assert output.name.startswith("20261213_102030_")
    record = json.loads((config.output.output_dir / "highlights.jsonl").read_text().strip())
    assert record["saved_at_iso"] == "2026-12-13 10:20:30"
    assert record["saved_at"] == 123.5


def test_pending_store_schema_and_legacy_wall_timestamp(tmp_path):
    store = PendingStore(tmp_path / "clips")
    record = make_record(tmp_path, "one.mkv")
    store.add(record)
    raw = json.loads(store.path.read_text())
    assert set(raw[0]) == {"id", "replay_path", "saved_at", "saved_at_wall", "context"}
    assert "saved_at_iso" not in raw[0]
    legacy = dict(raw[0])
    legacy["saved_at_iso"] = legacy.pop("saved_at_wall")
    store.path.write_text(json.dumps([legacy]))
    assert store.load()[0].saved_at_wall == "2026-12-13T10:20:30"


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf")])
def test_pending_store_rejects_boolean_and_nonfinite_numbers(tmp_path, bad):
    store = PendingStore(tmp_path / "clips")
    record = make_record(tmp_path, "bad.mkv")
    value = record.to_record()
    value["context"]["round_started_at"] = bad
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(json.dumps([value], allow_nan=True))
    assert store.load() == []


def test_pending_store_concurrent_add_remove_keeps_valid_json(tmp_path):
    store = PendingStore(tmp_path / "clips")

    async def scenario():
        records = [make_record(tmp_path, f"{i}.mkv") for i in range(12)]
        await asyncio.gather(*(asyncio.to_thread(store.add, record) for record in records))
        await asyncio.gather(*(asyncio.to_thread(store.remove, record.record_id) for record in records[::2]))
        assert len(store.load()) == 6

    asyncio.run(scenario())
    assert isinstance(json.loads(store.path.read_text()), list)


def test_gate_refresh_is_nonblocking_and_rechecks_after_reopen():
    async def scenario():
        detector = ToggleDetector(True)
        gate = Cs2ExitGate(detector, interval=0.01)
        await gate.start()
        first = asyncio.create_task(gate.wait_for_clip(gate.defer()))
        await asyncio.sleep(0.02)
        detector.running = False
        await asyncio.wait_for(first, 1)
        detector.running = True
        second = asyncio.create_task(gate.wait_for_clip())
        await asyncio.sleep(0.02)
        assert not second.done()
        detector.running = False
        await asyncio.wait_for(second, 1)
        await gate.close()

    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_service_stop_preserves_running_cs2_and_restart_recovers(tmp_path):
    async def scenario():
        settings = make_config(tmp_path)
        detector = ToggleDetector(True)
        obs = LocalObs(tmp_path / "source.mkv")
        service = AutoClipService(settings, obs=obs, clipper=RecordingClipper(), cs2_detector=detector)
        await service.start()
        service._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
        await asyncio.wait_for(service._saves.join(), 1)
        assert service.status()["pending_clips"] == 1
        await service.stop(flush=True)
        assert len(PendingStore(settings.output.output_dir).load()) == 1

        recovered = RecordingClipper()
        second = AutoClipService(settings, obs=LocalObs(tmp_path / "unused.mkv"),
                                  clipper=recovered, cs2_detector=ToggleDetector(False))
        await second.start()
        await asyncio.wait_for(recovered.done.wait(), 1)
        await second._replays.join()
        assert len(recovered.calls) == 1
        await second.stop(flush=False)
        assert PendingStore(settings.output.output_dir).load() == []

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_service_reopens_gate_between_two_pending_clips(tmp_path):
    async def scenario():
        settings = make_config(tmp_path)
        store = PendingStore(settings.output.output_dir)
        first, second = make_record(tmp_path, "first.mkv"), make_record(tmp_path, "second.mkv")
        store.add(first)
        store.add(second)
        detector = ToggleDetector(False)
        clipper = RecordingClipper()
        first_done = asyncio.Event()

        class ReopenClipper(RecordingClipper):
            async def process(self, replay, ctx, saved_at, *, saved_at_wall=None):
                self.calls.append(replay)
                if len(self.calls) == 1:
                    first_done.set()
                    detector.running = True
                else:
                    self.done.set()
                return replay

        clipper = ReopenClipper()
        service = AutoClipService(settings, obs=LocalObs(tmp_path / "unused.mkv"),
                                  clipper=clipper, cs2_detector=detector)
        await service.start()
        await asyncio.wait_for(first_done.wait(), 1)
        await asyncio.sleep(0.05)
        assert len(clipper.calls) == 1
        assert service.status()["clip_deferred"] is True
        detector.running = False
        await service._cs2_gate.refresh()
        await asyncio.wait_for(clipper.done.wait(), 1)
        assert len(clipper.calls) == 2
        await service.stop(flush=False)

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_win32_loader_configures_pointer_safe_prototypes(monkeypatch):
    import autoclip.cs2_detector as detector

    class Function:
        argtypes = None
        restype = None

    class Kernel:
        CreateToolhelp32Snapshot = Function()
        CloseHandle = Function()
        Process32FirstW = Function()
        Process32NextW = Function()

    monkeypatch.setattr(detector.os, "name", "nt")
    monkeypatch.setattr(detector.ctypes, "WinDLL", lambda *args, **kwargs: Kernel())
    functions = detector._load_toolhelp_functions()
    assert functions is not None and not isinstance(functions, BaseException)
    create, close, first, next_ = functions
    assert create.argtypes == [detector.ctypes.c_uint32, detector.ctypes.c_uint32]
    assert create.restype is detector.ctypes.c_void_p
    assert close.argtypes == [detector.ctypes.c_void_p]
    assert close.restype is detector.wintypes.BOOL
    assert first.argtypes[0] is detector.ctypes.c_void_p
    assert next_.argtypes[0] is detector.ctypes.c_void_p


def test_win32_detector_exception_falls_back_false(monkeypatch):
    import autoclip.cs2_detector as detector

    monkeypatch.setattr(detector.os, "name", "nt")
    monkeypatch.setattr(detector, "_TOOLHELP_FUNCTIONS", RuntimeError("broken"))
    assert Win32ProcessDetector().is_running() is False
