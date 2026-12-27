import asyncio
import json
import os
import re
from collections import Counter
from dataclasses import replace

import pytest
from aiohttp import ClientSession, ClientTimeout
from websockets.asyncio.server import serve

from autoclip import cli
from autoclip.cli import main
from autoclip.clipper import Clipper
from autoclip.config import AppConfig, ConfigError, GsiConfig, ObsConfig, OutputConfig, TimingConfig, load_config
from autoclip.cs2_detector import Cs2ExitGate, ProcessDetector, ProcessState, Win32ProcessDetector
from autoclip.service import AutoClipService
from autoclip.gui import read_jsonl_incremental
from autoclip.steam_locator import read_installed_token


def payload(phase, completed, kills=0, headshots=0, player="me", token="test-token"):
    return {"auth": {"token": token}, "provider": {"steamid": "me"},
            "map": {"name": "de_mirage", "mode": "competitive", "phase": "live", "round": completed},
            "round": {"phase": phase}, "player": {"steamid": player, "state": {
                "round_kills": kills, "round_killhs": headshots}}}


class FakeObs:
    def __init__(self, directory):
        self.directory = directory
        self.ready = asyncio.Event()
        self.first_save = asyncio.Event()
        self.release_first = asyncio.Event()
        self.requests = Counter()

    async def handler(self, ws):
        await ws.send(json.dumps({"op": 0, "d": {"rpcVersion": 1}}))
        identify = json.loads(await ws.recv())
        assert identify["op"] == 1
        await ws.send(json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}))
        async for message in ws:
            request = json.loads(message)
            assert request["op"] == 6
            data = request["d"]
            kind = data["requestType"]
            self.requests[kind] += 1
            response = {"op": 7, "d": {"requestType": kind, "requestId": data["requestId"],
                                       "requestStatus": {"result": True, "code": 100}}}
            if kind == "GetReplayBufferStatus":
                response["d"]["responseData"] = {"outputActive": True}
            await ws.send(json.dumps(response))
            if kind == "GetReplayBufferStatus":
                self.ready.set()
            if kind == "SaveReplayBuffer":
                number = self.requests[kind]
                if number == 1:
                    self.first_save.set()
                    await self.release_first.wait()
                path = self.directory / f"replay_{number}.mkv"
                path.write_bytes(bytes([number]) * 70_000)
                await ws.send(json.dumps({"op": 5, "d": {"eventType": "ReplayBufferSaved", "eventIntent": 64,
                                                       "eventData": {"savedReplayPath": str(path)}}}))


class FakeProcessDetector(ProcessDetector):
    def __init__(self, running=False):
        self.running = running

    def is_running(self):
        return self.running


class FakeClipper:
    def __init__(self):
        self.calls = []
        self.called = asyncio.Event()

    async def process(self, replay, ctx, saved_at, *, saved_at_wall=None):
        self.calls.append((replay, ctx, saved_at))
        self.called.set()
        return replay


def config(tmp_path, obs_port, *, tail=2.5, poll=2.0):
    return AppConfig(gsi=GsiConfig(port=0, auth_token="test-token"), obs=ObsConfig(port=obs_port),
                     timing=TimingConfig(post_round_tail_sec=tail),
                     system=replace(AppConfig().system, cs2_poll_interval_sec=poll),
                     output=OutputConfig(output_dir=tmp_path / "highlights", trim_mode="none"))


async def post(session, url, body):
    async with session.post(url, json=body) as response:
        return response.status




def test_cs2_gate_releases_a_batch_once_and_non_windows_detector_is_safe(monkeypatch):
    async def scenario():
        detector = FakeProcessDetector(running=True)
        gate = Cs2ExitGate(detector, interval=0.01)
        await gate.start()
        permit = gate.defer()
        assert permit is not None
        detector.running = False
        await asyncio.sleep(0.03)
        await gate.wait(permit)
        detector.running = True
        await asyncio.sleep(0.03)
        assert gate.defer() is not None
        await gate.close()

    asyncio.run(asyncio.wait_for(scenario(), 1), debug=True)
    monkeypatch.setattr("autoclip.cs2_detector.os.name", "posix")
    assert Win32ProcessDetector().is_running() is ProcessState.UNKNOWN


def test_detector_exception_defers_until_confirmed_absent():
    class BrokenDetector(ProcessDetector):
        def is_running(self):
            raise OSError("test failure")

    async def scenario():
        gate = Cs2ExitGate(BrokenDetector(), interval=0.01)
        await gate.start()
        assert gate.state is ProcessState.UNKNOWN
        permit = gate.defer()
        assert permit is not None and not permit.done()
        gate.detector = FakeProcessDetector(False)
        await gate.refresh()
        await gate.wait_for_clip(permit)
        assert gate.can_clip
        await gate.close()

    asyncio.run(asyncio.wait_for(scenario(), 1), debug=True)


def test_incremental_highlights_reader_tolerates_malformed_and_limits_records(tmp_path):
    path = tmp_path / "highlights.jsonl"
    path.write_text('{"filename":"a"}\nnot-json\n{"filename":"b"}\n', encoding="utf-8")
    stat, records = read_jsonl_incremental(path, limit=1)
    assert records == [{"filename": "b"}]
    path.write_text('{"filename":"b"}\n{"filename":"c"}\n', encoding="utf-8")
    stat2, records2 = read_jsonl_incremental(path, stat, records, limit=2)
    assert records2 == [{"filename": "b"}, {"filename": "c"}]



def test_save_is_immediate_but_clip_waits_for_cs2_exit(tmp_path):
    async def scenario():
        obs = FakeObs(tmp_path)
        obs.release_first.set()
        detector = FakeProcessDetector(running=True)
        clipper = FakeClipper()
        async with serve(obs.handler, "127.0.0.1", 0) as server:
            settings = config(tmp_path, server.sockets[0].getsockname()[1], tail=0, poll=0.01)
            service = AutoClipService(settings, clipper=clipper, cs2_detector=detector)
            try:
                url = f"http://127.0.0.1:{await service.start()}/gsi"
                await obs.ready.wait()
                async with ClientSession(timeout=ClientTimeout(total=3)) as session:
                    assert await post(session, url, payload("live", 0)) == 200
                    assert await post(session, url, payload("over", 1, 4, 2)) == 200
                await asyncio.wait_for(obs.first_save.wait(), 1)
                await asyncio.wait_for(service._cs2_gate.blocked.wait(), 1)
                assert not clipper.calls
                assert service.status()["pending_clips"] == 1
                assert service.status()["clip_deferred"] is True
                detector.running = False
                await asyncio.wait_for(clipper.called.wait(), 1)
                assert len(clipper.calls) == 1
                await service._replays.join()
                assert service.status()["pending_clips"] == 0
            finally:
                await service.stop(flush=False)

    asyncio.run(asyncio.wait_for(scenario(), 3), debug=True)

def test_authenticated_status_and_shutdown_control(tmp_path):
    async def scenario():
        obs = FakeObs(tmp_path)
        obs.release_first.set()
        async with serve(obs.handler, "127.0.0.1", 0) as server:
            settings = config(tmp_path, server.sockets[0].getsockname()[1])
            service = AutoClipService(settings, cs2_detector=FakeProcessDetector())
            try:
                port = await service.start()
                base = f"http://127.0.0.1:{port}"
                async with ClientSession(timeout=ClientTimeout(total=3)) as session:
                    async with session.get(base + "/status") as response:
                        assert response.status == 403
                    async with session.get(base + "/status", headers={"Authorization": "Bearer wrong"}) as response:
                        assert response.status == 403
                    async with session.get(base + "/status", headers={"Authorization": "Bearer test-token"}) as response:
                        assert response.status == 200
                        status = await response.json()
                    assert status["ok"] is True
                    assert status["pid"] == os.getpid()
                    assert status["output_dir"] == str(settings.output.output_dir)
                    async with session.post(base + "/control/shutdown", json={"auth": {"token": "wrong"}}) as response:
                        assert response.status == 403
                    async with session.post(base + "/control/shutdown?instance=previous",
                                            json={"auth": {"token": "test-token"}}) as response:
                        assert response.status == 409
                    assert not service.shutdown_requested.is_set()
                    async with session.post(base + "/control/shutdown", json={"auth": {"token": "test-token"}}) as response:
                        assert response.status == 200
                        assert await response.json() == {"ok": True, "stopping": True}
                    await asyncio.wait_for(service.shutdown_requested.wait(), 1)
            finally:
                await service.stop(flush=False)

    import os
    asyncio.run(asyncio.wait_for(scenario(), 5), debug=True)


def test_concurrent_posts_and_overlapping_rounds_archive_once_each(tmp_path):
    async def scenario():
        obs = FakeObs(tmp_path)
        async with serve(obs.handler, "127.0.0.1", 0) as server:
            settings = config(tmp_path, server.sockets[0].getsockname()[1], tail=30)
            archived = asyncio.Queue()

            class ObservedClipper(Clipper):
                async def process(self, replay, ctx, saved_at, *, saved_at_wall=None):
                    target = await super().process(replay, ctx, saved_at)
                    archived.put_nowait(target)
                    return target

            service = AutoClipService(settings, clipper=ObservedClipper(settings), cs2_detector=FakeProcessDetector())
            try:
                url = f"http://127.0.0.1:{await service.start()}"
                await obs.ready.wait()
                async with ClientSession(timeout=ClientTimeout(total=3)) as session:
                    async with session.get(url + "/healthz") as health:
                        body = await health.json()
                    assert health.status == 200 and body["ok"] and body["live"]
                    assert all(body["workers"].values()) and "output_dir" not in body
                    url += "/gsi"
                    for invalid in (b"{", b'{"auth": {"token": "test-token"}, "map": NaN}'):
                        async with session.post(url, data=invalid) as bad:
                            assert bad.status == 400
                    assert await post(session, url, [1]) == 400
                    assert await post(session, url, payload("live", 0, 5, token="wrong")) == 403
                    assert await post(session, url, payload("live", 0)) == 200
                    assert await post(session, url, payload("live", 0, 3, 1)) == 200
                    statuses = await asyncio.gather(*[post(session, url, payload("over", 1, 5, 5, "them"))
                                                      for _ in range(12)])
                    assert set(statuses) == {200}
                    assert await post(session, url, payload("over", 1, 4, 2)) == 200
                    # The next freeze advances a pending capture without leaving the old tail armed.
                    assert await post(session, url, payload("freezetime", 1)) == 200
                    await obs.first_save.wait()
                    assert await post(session, url, payload("live", 1)) == 200
                    assert await post(session, url, payload("live", 1, 3, 1)) == 200
                    assert await post(session, url, payload("over", 2, 3, 1)) == 200
                    assert await post(session, url, payload("freezetime", 2)) == 200
                    assert obs.requests["SaveReplayBuffer"] == 1
                    obs.release_first.set()
                    first, second = await archived.get(), await archived.get()
                    assert first.name.endswith("_mirage_R01_4K_2HS.mkv")
                    assert second.name.endswith("_mirage_R02_3K_1HS.mkv")
                    assert first.read_bytes() == b"\x01" * 70_000
                    assert second.read_bytes() == b"\x02" * 70_000
                    assert obs.requests["SaveReplayBuffer"] == 2
            finally:
                obs.release_first.set()
                await service.stop()
            assert not any(task.get_name().startswith("autoclip-") for task in asyncio.all_tasks())

    asyncio.run(asyncio.wait_for(scenario(), 6), debug=True)


@pytest.mark.parametrize("flush", [True, False])
def test_stop_handles_pending_gameover_tail_and_closes_http_and_websocket(tmp_path, flush):
    async def scenario():
        tasks_before = asyncio.all_tasks()
        obs = FakeObs(tmp_path)
        obs.release_first.set()
        async with serve(obs.handler, "127.0.0.1", 0) as server:
            settings = config(tmp_path, server.sockets[0].getsockname()[1])
            service = AutoClipService(settings, cs2_detector=FakeProcessDetector())
            try:
                url = f"http://127.0.0.1:{await service.start()}/gsi"
                await obs.ready.wait()
                async with ClientSession(timeout=ClientTimeout(total=3)) as session:
                    assert await post(session, url, payload("live", 23)) == 200
                    assert await post(session, url, payload("live", 23, 4, 2)) == 200
                    final = payload("over", 24, 5, 5, "them")
                    final["map"]["phase"] = "gameover"
                    assert await post(session, url, final) == 200
                assert obs.requests["SaveReplayBuffer"] == 0
                await asyncio.wait_for(service.stop(flush=flush), 2)
                assert service.gsi.port is None
                await service.stop()
            finally:
                await service.stop(flush=False)
        assert obs.requests["SaveReplayBuffer"] == int(flush)
        if flush:
            target, = settings.output.output_dir.glob("*_mirage_R24_4K_2HS.mkv")
            assert target.read_bytes() == b"\x01" * 70_000
            assert (settings.output.output_dir / "highlights.jsonl").is_file()
        else:
            assert not settings.output.output_dir.exists()
        assert asyncio.all_tasks() == tasks_before

    asyncio.run(asyncio.wait_for(scenario(), 7), debug=True)


def test_shutdown_flush_timeout_cancels_inflight_archival(tmp_path, caplog):
    async def scenario():
        tasks_before = asyncio.all_tasks()
        obs = FakeObs(tmp_path)
        obs.release_first.set()
        clipping = asyncio.Event()
        canceled = asyncio.Event()

        class SlowClipper:
            async def process(self, replay, ctx, saved_at, *, saved_at_wall=None):
                clipping.set()
                try:
                    await asyncio.Future()
                finally:
                    canceled.set()

        async with serve(obs.handler, "127.0.0.1", 0) as server:
            settings = config(tmp_path, server.sockets[0].getsockname()[1], tail=0)
            service = AutoClipService(settings, clipper=SlowClipper(), cs2_detector=FakeProcessDetector())
            try:
                url = f"http://127.0.0.1:{await service.start()}/gsi"
                await obs.ready.wait()
                async with ClientSession(timeout=ClientTimeout(total=3)) as session:
                    assert await post(session, url, payload("live", 0)) == 200
                    assert await post(session, url, payload("over", 1, 4, 2)) == 200
                await clipping.wait()
                await service.stop(flush_timeout=0.01)
                assert canceled.is_set()
                assert (tmp_path / "replay_1.mkv").is_file()
            finally:
                await service.stop(flush=False)
        assert asyncio.all_tasks() == tasks_before

    asyncio.run(asyncio.wait_for(scenario(), 3), debug=True)
    assert "Shutdown flush timed out" in caplog.text


def test_simulate_dry_run_never_connects_even_with_port_override(tmp_path, capsys, monkeypatch):
    path = tmp_path / "offline.toml"
    path.write_text("[rules]\nmin_round_kills=4")
    monkeypatch.setattr(cli, "ClientSession", lambda **kwargs: pytest.fail("network access"))
    assert main(["simulate", "--config", str(path), "--port", "45678"]) == 0
    output = capsys.readouterr().out
    assert "Dry run" in output and "live 4K/2HS" in output and "5K" not in output
    assert list(tmp_path.iterdir()) == [path]


def test_simulate_only_archives_live_4k(tmp_path, capsys):
    async def scenario():
        obs = FakeObs(tmp_path)
        obs.release_first.set()
        async with serve(obs.handler, "127.0.0.1", 0) as server:
            settings = config(tmp_path, server.sockets[0].getsockname()[1])
            service = AutoClipService(settings, cs2_detector=FakeProcessDetector())
            try:
                port = await service.start()
                await obs.ready.wait()
                # Run through the actual CLI and use --port because the test binds an ephemeral port.
                path = tmp_path / "simulate.toml"
                cli.write_config(path, replace(settings, gsi=replace(settings.gsi, port=43120)))
                assert await asyncio.to_thread(main, ["simulate", "--e2e", "--config", str(path), "--port", str(port)]) == 0
                await service.stop()
                assert obs.requests["SaveReplayBuffer"] == 1
                (target,) = settings.output.output_dir.glob("*.mkv")
                assert target.name.endswith("_mirage_R01_4K_2HS.mkv")
            finally:
                await service.stop(flush=False)

    asyncio.run(asyncio.wait_for(scenario(), 5), debug=True)
    assert "expect only the 4K replay" in capsys.readouterr().out


def test_media_discovery_prefers_explicit_dir_then_path_then_defaults(tmp_path, monkeypatch):
    from autoclip import clipper

    fallback = tmp_path / "fallback"
    explicit = tmp_path / "explicit"
    for directory in (fallback, explicit):
        directory.mkdir()
        (directory / "ffmpeg.exe").touch()
    monkeypatch.setattr(clipper, "_DEFAULT_FFMPEG_SEARCH_DIRS", (tmp_path / "missing", fallback))
    on_path = str(tmp_path / "path-ffmpeg")
    monkeypatch.setattr(clipper.shutil, "which", lambda name: on_path if name == "ffmpeg" else None)
    assert cli._find_media("ffmpeg", explicit) == str((explicit / "ffmpeg.exe").resolve())
    moved = OutputConfig(ffmpeg_path=str(tmp_path / "old-pc" / "ffmpeg.exe"))
    assert clipper.resolve_media_tools(moved) == (on_path, None)
    monkeypatch.setattr(clipper.shutil, "which", lambda _: None)
    assert clipper.resolve_media_tools(moved) == (str(fallback / "ffmpeg.exe"), None)
    with pytest.raises(ConfigError, match="ffprobe was not found"):
        cli._find_media("ffprobe", explicit)


def test_init_and_install_keep_matching_token_without_touching_other_gsi_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "password-from-env")
    path = tmp_path / "config.toml"
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    other = cfg_dir / "gamestate_integration_pwa.cfg"
    other.write_bytes(b"not managed by autoclip")
    assert main(["init-config", "--config", str(path)]) == 0
    token = load_config(path).gsi.auth_token
    assert re.fullmatch(r"[0-9a-f]{32}", token)
    assert main(["init-config", "--config", str(path)]) == 1
    assert main(["init-config", "--config", str(path), "--force"]) == 0
    assert main(["install-gsi", "--config", str(path), "--cs2-cfg-dir", str(cfg_dir)]) == 0
    assert read_installed_token(cfg_dir) == token
    assert other.read_bytes() == b"not managed by autoclip"
    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert "password-from-env" not in path.read_text(encoding="utf-8")


def test_windowless_rotating_log_and_obs_offline_deduplication(tmp_path, monkeypatch):
    log_path = tmp_path / "logs" / "autoclip.log"
    monkeypatch.setattr(cli.sys, "stdout", None)
    monkeypatch.setattr(cli.sys, "stderr", None)
    handlers = cli._configure_logging(log_path)
    try:
        cli._report_tuning(AppConfig(), apply=True)
    finally:
        root = cli.logging.getLogger()
        for handler in handlers:
            root.removeHandler(handler)
            handler.close()
    text = log_path.read_text(encoding="utf-8")
    assert "BelowNormal:" in text and "E-core affinity:" in text
