from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import ClientSession

from autoclip.clipper import Clipper
from autoclip.config import AppConfig, GsiConfig, ObsConfig, OutputConfig, SystemConfig
from autoclip.cs2_detector import Cs2ExitGate, ProcessDetector, ProcessState, Win32ProcessDetector
from autoclip.obs_ws import ObsError, ObsNotSubmitted, SaveAttempt
from autoclip.pending_store import PendingClip, PendingStore, ReplayIdentity
from autoclip.service import AutoClipService
from autoclip.state_machine import CaptureState, RoundContext, SaveDecision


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

    async def save_replay_buffer(self, *, attempt: SaveAttempt) -> Path:
        attempt.submitted_at = asyncio.get_running_loop().time()
        attempt.submitted_wall = datetime.now()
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


def test_remote_obs_requires_capture_only_and_never_queues_remote_paths(tmp_path):
    async def scenario():
        config = replace(make_config(tmp_path), obs=ObsConfig(host="obs-pc"))
        with pytest.raises(ValueError, match="capture_only"):
            AutoClipService(config)
        config = replace(config, obs=replace(config.obs, capture_only=True))
        obs = LocalObs(tmp_path / "obs-side.mkv")
        clipper = RecordingClipper()
        service = AutoClipService(config, obs=obs, clipper=clipper)
        await service.start()
        try:
            service._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
            await service._saves.join()
            status = service.status()
            assert status["capture_only"] and status["last_capture_path"] == str(obs.path)
            assert status["capture_counts"] == {"CAPTURED": 1} and status["pending_clips"] == 0
            assert not clipper.calls and not config.output.output_dir.exists()
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_clipper_uses_wall_time_for_filename_and_metadata(tmp_path):
    replay = tmp_path / "raw.mkv"
    replay.write_bytes(b"raw")
    wall = datetime(2026, 12, 13, 10, 20, 30)
    config = make_config(tmp_path)
    output = asyncio.run(Clipper(config).process(replay, make_context(), 123.5,
                                                  saved_at_wall=wall))
    assert output.name.startswith("20261213_102030_")
    record = json.loads((config.output.output_dir / "highlights.jsonl").read_text().strip())
    assert datetime.fromisoformat(record["saved_at_iso"]) == wall.astimezone()
    assert "saved_at" not in record


def test_pending_store_schema_and_legacy_wall_timestamp(tmp_path):
    store = PendingStore(tmp_path / "clips")
    record = make_record(tmp_path, "one.mkv")
    store.add(record)
    path = store.directory / "one.mkv.json"
    assert json.loads(path.read_text()) == record.to_record()
    record.saved_at = 99
    store.add(record)
    assert store.load() == [record]
    store.remove(record.record_id)
    assert not path.exists()
    legacy = {k: record.to_record()[k] for k in ("id", "replay_path", "saved_at", "saved_at_wall", "context")}
    legacy["saved_at_iso"] = legacy.pop("saved_at_wall")
    original = json.dumps([legacy, {"bad": True}]).encode()
    store.path.write_bytes(original)
    assert store.load() == [record] and store.invalid == 1
    backup, = store.output_dir.glob(".pending_clips.json.*.migrated")
    assert backup.read_bytes() == original and not store.path.exists()
    store.remove(record.record_id)
    assert store.load() == []


def test_interrupted_migration_and_corrupt_job_do_not_lose_valid_entries(tmp_path, monkeypatch):
    store = PendingStore(tmp_path / "clips")
    first, second = (make_record(tmp_path, name) for name in ("one", "two"))
    store.add(replace(first, saved_at=456))
    store.path.write_text(json.dumps([first.to_record(), second.to_record()]))
    write = store._write

    def interrupt(record):
        if record.record_id == "two":
            raise OSError("interrupted")
        write(record)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write", interrupt)
        with pytest.raises(OSError):
            store.load()
    assert store.path.exists()
    damaged = store.job_path("damaged")
    damaged.write_text("{")
    jobs = store.load()
    assert len(jobs) == 3 and len({job.record_id for job in jobs}) == 3
    assert store.invalid == 1 and damaged.read_text() == "{"
    assert store.load() == jobs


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
    assert {json.loads(path.read_text())["id"] for path in store.directory.iterdir()} == {
        f"{i}.mkv" for i in range(1, 12, 2)
    }
    assert not store.path.exists()


def test_no_idle_process_scans_and_one_observation_for_unblocked_work(tmp_path):
    class CountingDetector(ProcessDetector):
        calls = 0

        def is_running(self):
            self.calls += 1
            return False

    async def scenario():
        detector = CountingDetector()
        svc = AutoClipService(make_config(tmp_path), obs=LocalObs(tmp_path / "raw.mkv"),
                              cs2_detector=detector, clipper=RecordingClipper())
        await svc.start()
        try:
            for _ in range(3):
                await asyncio.sleep(0.02)
                assert svc.status()["ok"] and detector.calls == 0
            svc._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
            await svc._saves.join()
            await svc._replays.join()
            for _ in range(3):
                await asyncio.sleep(0.02)
                assert detector.calls == 1
        finally:
            await svc.stop()
        assert detector.calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 4))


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


def test_journal_survives_restart_and_published_job_is_not_duplicated(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME", str(tmp_path / "local"))

    def fail(*args):
        raise OSError("storage failure")

    async def scenario():
        config = make_config(tmp_path)
        obs = LocalObs(tmp_path / "saved.mkv")
        first = AutoClipService(config, obs=obs, cs2_detector=ToggleDetector(True))
        monkeypatch.setattr(first._pending_store, "add", fail)
        await first.start()
        try:
            first._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
            await first._saves.join()
            backup, = first._recovery_store.load()
            assert backup.identity == ReplayIdentity.read(obs.path)
            assert backup.generation == backup.record_id and not backup.owned
        finally:
            await first.stop(flush=False)

        second = AutoClipService(config, obs=LocalObs(obs.path), cs2_detector=ToggleDetector(False))
        monkeypatch.setattr(second._pending_store, "remove", fail)
        await second.start()
        try:
            await second._replays.join()
            assert second._recovery_store.load() == []
            published, = second._pending_store.load()
            assert published.target.read_bytes() == obs.path.read_bytes()
        finally:
            await second.stop()

        third = AutoClipService(config, obs=LocalObs(obs.path), cs2_detector=ToggleDetector(False))
        await third.start()
        try:
            await third._replays.join()
            assert third._pending_store.load() == []
            assert list(config.output.output_dir.glob("*.mkv")) == [published.target]
        finally:
            await third.stop()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_shared_replay_unlocked_and_changed_generation_rejected(tmp_path):
    async def scenario():
        config = make_config(tmp_path)
        obs = LocalObs(tmp_path / "fixed.mkv")
        service = AutoClipService(config, obs=obs, cs2_detector=ToggleDetector(True))
        await service.start()
        try:
            service._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
            await service._saves.join()
            obs.path.write_bytes(b"replacement")
        finally:
            await service.stop()
        obs.path.write_bytes(b"replacement")
        clipper = RecordingClipper()
        second = AutoClipService(config, obs=LocalObs(obs.path), clipper=clipper,
                                  cs2_detector=ToggleDetector(False))
        await second.start()
        try:
            await second._replays.join()
            assert not clipper.calls and obs.path.read_bytes() == b"replacement"
            assert second.status()["archive_errors"] == 1
            assert len(second._pending_store.load()) == 1
        finally:
            await second.stop()

    asyncio.run(asyncio.wait_for(scenario(), 4))


def test_default_local_save_leaves_obs_path_available_for_remux(tmp_path):
    class LocalSave(LocalObs):
        async def save_replay_buffer(self, *, attempt):
            attempt.submitted_wall = datetime.now()
            attempt.submitted_at = asyncio.get_running_loop().time()
            attempt.owned = True
            self.saves += 1
            self.path.write_bytes(bytes([self.saves]))
            # Avoid dependence on the filesystem clock's granularity.
            stamp = attempt.submitted_wall.timestamp() + 0.01
            os.utime(self.path, (stamp, stamp))
            return self.path

    async def scenario():
        config = make_config(tmp_path)
        obs = LocalSave(tmp_path / "fixed.mkv")
        service = AutoClipService(config, obs=obs, cs2_detector=ToggleDetector(True))
        await service.start()
        try:
            service._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
            await service._saves.join()
            record, = service._pending_store.load()
            assert record.owned and record.source == obs.path
            obs.path.rename(obs.path.with_suffix(".mp4"))
        finally:
            await service.stop()

    asyncio.run(asyncio.wait_for(scenario(), 4))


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


def test_win32_detector_exception_returns_unknown(monkeypatch):
    import autoclip.cs2_detector as detector

    monkeypatch.setattr(detector.os, "name", "nt")
    monkeypatch.setattr(detector, "_TOOLHELP_FUNCTIONS", RuntimeError("broken"))
    assert Win32ProcessDetector().is_running() is ProcessState.UNKNOWN


def test_persistence_failures_are_visible_and_do_not_stop_either_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME", str(tmp_path / "local"))
    async def scenario():
        obs = LocalObs(tmp_path / "first.mkv")
        service = AutoClipService(make_config(tmp_path), obs=obs, clipper=RecordingClipper(),
                                  cs2_detector=ToggleDetector(False))
        store = service._pending_store

        def fail(*args):
            raise OSError("disk unavailable")

        port = await service.start()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(store, "add", fail)
                service._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
                await service._saves.join()
                assert service._recovery_store.load()[0].replay_path == obs.path
            assert obs.path.is_file()
            status = service.status()
            assert status["last_unpersisted_replay"] == str(obs.path)
            assert status["degraded"] and not status["ready"]
            async with ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{port}/healthz") as response:
                    public = await response.json()
                    assert response.status == 503 and public["live"] and public["degraded"]
                    assert "last_unpersisted_replay" not in public
            await service._clipper.done.wait()
            await service._replays.join()
            assert service.status()["ready"] and service._recovery_store.load() == []
            for name in ("second", "third"):
                obs.path = tmp_path / f"{name}.mkv"
                with monkeypatch.context() as patch:
                    if name == "second":
                        patch.setattr(store, "remove", fail)
                    service._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
                    await service._saves.join()
                    await service._replays.join()
            status = service.status()
            assert status["capture_counts"] == {"CAPTURED": 3, "PERSISTED": 3, "ARCHIVED": 2}
            assert status["archive_errors"] == 1 and all(status["workers"].values())
            assert [r.replay_path.name for r in store.load()] == ["second.mkv"]
            while service.status()["degraded"]:
                await asyncio.sleep(0.05)
            assert service.status()["saved_clips_session"] == 3
            assert service.status()["archive_errors"] == 0 and not store.load()
        finally:
            await service.stop()

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("manual", [False, True])
def test_quiet_round_arms_timer_and_early_capture_detaches_live_stats(tmp_path, monkeypatch, manual):
    async def scenario():
        settings = replace(make_config(tmp_path), obs=ObsConfig(replay_buffer_seconds=8.06))
        obs = LocalObs(tmp_path / "early.mkv")
        service = AutoClipService(settings, obs=obs, cs2_detector=ToggleDetector(True))
        dings = []
        monkeypatch.setattr(service._audio, "confirm_mark", lambda: dings.append(True))
        payload = {"provider": {"steamid": "A"}, "map": {"mode": "competitive", "round": 0, "phase": "live"},
                   "round": {"phase": "live"}, "player": {"steamid": "A", "state": {"round_kills": 0}}}
        await service.start()
        try:
            service._on_payload(payload)
            payload["player"]["state"]["round_kills"] = 1 if manual else 3
            service._on_payload(payload)
            if manual:
                assert not service._timers
                service._mark_round()
                service._mark_round()
                assert dings == [True]
            assert service.status()["pending_clips"] == 1
            assert service.status()["capture_state"] == "SCHEDULED"
            while not obs.saves:
                await asyncio.sleep(0.01)
            await service._saves.join()
            payload["player"]["state"]["round_kills"] = 5
            service._on_payload(payload)
            assert service.status()["current_kills"] == 5
            saved, = service._pending.values()
            assert saved.context.saved_for_round and saved.context.own_kills == (1 if manual else 3)
            assert saved.context.rule_reasons == (["manual"] if manual else ["multi_kill"])
            assert saved.context.trigger_reason == "buffer_overflow"
            payload["round"]["phase"] = "over"
            payload["map"]["round"] = 1
            service._on_payload(payload)
            service._mark_round()
            assert len(dings) == int(manual)
            assert service.status()["pending_clips"] == 1
        finally:
            await service.stop()
        assert obs.saves == 1

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_retry_only_before_submission_then_expire_backlog_without_sending(tmp_path):
    async def scenario():
        now = 1.0
        offline, reconnect = asyncio.Event(), asyncio.Event()

        class ReconnectingObs(LocalObs):
            connected = False

            async def wait_ready(self):
                offline.set()
                await reconnect.wait()
                self.connected = True

            async def save_replay_buffer(self, *, attempt):
                nonlocal now
                if not self.connected:
                    raise ObsNotSubmitted("reconnecting")
                self.saves += 1
                attempt.submitted_at = now
                attempt.submitted_wall = datetime.now()
                if self.saves == 1:
                    self.path.write_bytes(b"saved")
                    return self.path
                now = 12.0
                raise ObsError("connection lost after send")

        obs = ReconnectingObs(tmp_path / "reconnected.mkv")
        service = AutoClipService(make_config(tmp_path), clock=lambda: now, obs=obs,
                                  cs2_detector=ToggleDetector(True))
        await service.start()
        try:
            jobs = [SaveDecision(make_context(), 0, "test", expires_at=10) for _ in range(3)]
            for job in jobs:
                service._saves.put_nowait(job)
            await offline.wait()
            assert service.status()["capture_state"] == CaptureState.RETRY_PENDING
            now = 6.0
            reconnect.set()
            await service._saves.join()
            assert [job.state for job in jobs] == ["PERSISTED", "AMBIGUOUS", "EXPIRED"]
            record, = service._pending.values()
            assert obs.saves == 2 and record.saved_at == 6.0
        finally:
            await service.stop()

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_shutdown_timeout_distinguishes_unsent_and_uncertain_captures(tmp_path, caplog):
    async def scenario():
        sent = asyncio.Event()

        class SlowObs(LocalObs):
            async def save_replay_buffer(self, *, attempt):
                attempt.submitted_at = 10
                sent.set()
                await asyncio.Future()

        service = AutoClipService(make_config(tmp_path), obs=SlowObs(tmp_path / "unused.mkv"),
                                  cs2_detector=ToggleDetector(False))
        await service.start()
        for _ in range(2):
            service._saves.put_nowait(SaveDecision(make_context(), 0, "test"))
        await sent.wait()
        await service.stop(flush_timeout=0.01)
        assert service.status()["capture_counts"] == {"AMBIGUOUS": 1, "FAILED": 1}

    asyncio.run(asyncio.wait_for(scenario(), 3))
    assert "pending clips were preserved" not in caplog.text


def test_critical_worker_exit_stops_acceptance_and_requests_shutdown(tmp_path):
    class BrokenObs(LocalObs):
        async def run(self):
            raise RuntimeError("supervisor crashed")

    async def scenario():
        service = AutoClipService(make_config(tmp_path), obs=BrokenObs(tmp_path / "unused.mkv"),
                                  cs2_detector=ToggleDetector(False))
        port = await service.start()
        try:
            await service.shutdown_requested.wait()
            status = service.status()
            assert status["worker_failure"] == "obs" and not status["workers"]["obs"]
            assert status["degraded"] and not status["ok"]
            async with ClientSession() as session:
                async with session.post(f"http://127.0.0.1:{port}/gsi", json={"auth": {"token": "test"}}) as response:
                    assert response.status == 503
            assert service.status()["gsi_packets"] == 0
        finally:
            await service.stop()

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_ownership_excludes_same_config_or_output_until_shutdown_cleanup(tmp_path):
    async def scenario():
        closing, release = asyncio.Event(), asyncio.Event()

        class ClosingObs(LocalObs):
            async def close(self):
                closing.set()
                await release.wait()

        config_path = tmp_path / "a.toml"
        cfg = make_config(tmp_path)
        first = AutoClipService(cfg, config_path=config_path, obs=ClosingObs(tmp_path / "one.mkv"))
        await first.start()
        stop = asyncio.create_task(first.stop())
        try:
            await closing.wait()
            for settings, path in ((cfg, tmp_path / "b.toml"), (make_config(tmp_path / "other"), config_path)):
                second = AutoClipService(settings, config_path=path, obs=LocalObs(tmp_path / "two.mkv"))
                with pytest.raises(OSError, match="ownership"):
                    await second.start()
        finally:
            release.set()
            await stop
        replacement = AutoClipService(cfg, config_path=config_path, obs=LocalObs(tmp_path / "two.mkv"))
        await replacement.start()
        await replacement.stop()

    asyncio.run(asyncio.wait_for(scenario(), 4))


def test_gsi_single_decode_one_weapon_snapshot_and_on_demand_status(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from autoclip import gsi_server

    async def scenario():
        config = make_config(tmp_path)
        service = AutoClipService(config, obs=LocalObs(tmp_path / "real.mkv"), cs2_detector=ToggleDetector(True))
        calls = []

        def counted(name, method):
            def invoke(*args, **kwargs):
                calls.append(name)
                return method(*args, **kwargs)
            return invoke

        monkeypatch.setattr(gsi_server, "json", SimpleNamespace(loads=counted("decode", json.loads)))
        state = service._state
        monkeypatch.setattr(state, "_weapon_snapshot", counted("weapons", state._weapon_snapshot))
        monkeypatch.setattr(state, "live_status", counted("status", state.live_status))
        port = await service.start()
        try:
            data = {"auth": {"token": config.gsi.auth_token}, "provider": {"steamid": "A"},
                    "map": {"mode": "competitive", "round": 0, "phase": "live"},
                    "player": {"steamid": "A", "state": {}}, "round": {"phase": "live"}}
            async with ClientSession() as session:
                for count in (0, 1):
                    data["player"]["state"]["round_kills"] = count
                    async with session.post(f"http://127.0.0.1:{port}/gsi", json=data) as response:
                        assert response.status == 200
            assert calls == ["decode", "weapons"] * 2
            assert service.status()["current_kills"] == 1
            assert calls.count("status") == 1
        finally:
            await service.stop(flush=False)

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_recovered_job_uses_original_qualification_and_relative_evidence(tmp_path):
    from autoclip.state_machine import RoundStateMachine
    config = make_config(tmp_path)
    rules = replace(config.rules, min_round_kills=5, headshot_streak_min=2)
    machine = RoundStateMachine(rules, config.timing, config.obs)
    data = {"provider": {"steamid": "A"}, "map": {"mode": "competitive", "round": 0},
            "player": {"steamid": "A", "team": "CT"}, "round": {"phase": "live"}}
    for count in (0, 1, 2):
        data["player"]["state"] = {"round_kills": count, "round_killhs": count}
        machine.ingest(data, now=1000. + count)
    data["round"] = {"phase": "over", "win_team": "CT"}
    data["map"]["round"] = 1
    decision = machine.ingest(data, now=1003.)
    original = replace(make_record(tmp_path, "round.mkv"), context=decision.ctx, saved_at=1006.)
    store = PendingStore(config.output.output_dir)
    store.add(original)
    recovered, = store.load()
    assert original == recovered
    target = asyncio.run(Clipper(config).archive(recovered, store))
    record = json.loads((target.parent / "highlights.jsonl").read_text())
    assert record["rule_reasons"] == ["headshot_streak"] and record["round_outcome"] == "win"
    assert record["scheduling_reason"] == "round_end"
    assert [obs["since_submit_sec"] for obs in record["kill_observations"]] == [-5, -4]
