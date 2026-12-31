import asyncio
import ctypes
import os
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from autoclip import frame_watchdog, gpu_watchdog as gpu, obs_restart
from autoclip.config import AppConfig, GsiConfig, ObsConfig, OutputConfig
from autoclip.frame_watchdog import FrozenFrameAlertGate, WindowsAudioAlert
from autoclip.service import AutoClipService


def test_subscription_filters_future_system_events_and_releases_callback(monkeypatch):
    xml = """<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System>
        <Provider Name="nvlddmkm"/><EventID Qualifiers="0">153</EventID>
        <TimeCreated SystemTime="2026-12-31T05:10:20.1234567Z"/></System></Event>"""
    assert gpu._driver_time(xml.replace("nvlddmkm", "unrelated")) is None
    assert gpu._driver_time(xml.replace("153", "154")) is None

    def render(ctx, event, flag, size, output, used, count):
        used._obj.value = (len(xml) + 1) * ctypes.sizeof(ctypes.c_wchar)
        if output is not None:
            output.value = xml
            return True
        return False

    api = SimpleNamespace(EvtSubscribe=Mock(return_value=77), EvtRender=render, EvtClose=Mock())
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: api, raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    dispatch = Mock()
    sub = gpu.DriverSubscription(dispatch)
    sub.start()
    _, _, channel, xpath, bookmark, _, callback, flags = api.EvtSubscribe.call_args.args
    assert channel == "System" and "nvlddmkm" in xpath and "EventID=153" in xpath
    assert bookmark is None and flags == 1  # EvtSubscribeToFutureEvents
    assert callback is sub._callback
    dispatch.assert_not_called()
    callback(1, None, 123)
    dispatch.assert_called_once_with("nvlddmkm 153", gpu._driver_time(xml))
    sub.close()
    assert sub._callback is None
    api.EvtClose.assert_called_once_with(77)


def test_log_tail_skips_history_and_only_follows_newer_sessions(tmp_path):
    old = tmp_path / "2026-12-31 05-10-20.txt"
    old.write_bytes(b"887A0005\n" * 4731)
    active = tmp_path / "2027-01-01 03-47-43.txt"
    active.write_bytes(b"Device Removed Reason: 887A0005\n")
    tail = gpu.ObsLogTail(tmp_path)
    assert tail.poll(initial=True) is None
    with old.open("ab") as file:
        file.write(b"0x887A0005\n")
    with active.open("ab") as file:
        file.write(b"unrelated 887A0006\nD3D11: Failed (887A")
    assert tail.poll() is None
    with active.open("ab") as file:
        file.write(b"0005)\n")
    assert tail.poll()[0] == "OBS 887A0005" and tail.poll() is None
    rotated = tmp_path / "2027-01-02 03-47-43.txt"
    rotated.write_bytes(b"03:47:43.511: Device Removed Reason: other\n")
    assert tail.poll()[0] == "OBS Device Removed Reason" and tail.poll() is None
    rotated.unlink()
    with active.open("ab") as file:
        file.write(b"device_texture_create (D3D11): failed (0x887a0005)\n")
    assert tail.poll() is None


def test_driver_and_obs_burst_share_one_restart_until_quiet(monkeypatch):
    async def scenario():
        calls = []
        now = [0.0]
        audio = SimpleNamespace(play_fault=AsyncMock(side_effect=lambda: calls.append("sound")))
        target = SimpleNamespace(restart=lambda: calls.append("restart"), close=lambda: calls.append("close"))
        obs = SimpleNamespace(prepare_restart=nullcontext)
        watchdog = gpu.GpuWatchdog(ObsConfig(), obs, audio, lambda title, msg: calls.append(msg),
                                   clock=lambda: now[0])
        monkeypatch.setattr(gpu, "open_obs", lambda stamp: target)
        watchdog.fault("nvlddmkm 153", 100)
        watchdog.fault("OBS 887A0005", 101)
        await watchdog._recovery
        assert calls[0] == "sound" and "nvlddmkm 153" in calls[1] and "正在重启" in calls[1]
        assert calls[2:] == ["restart", "close"]
        for now[0] in range(4, 720, 4):
            watchdog.fault("OBS 887A0005", 102)
        assert audio.play_fault.await_count == 1
        now[0] += 301
        watchdog.fault("OBS 887A0005", 105)
        await watchdog._recovery
        assert calls.count("restart") == 2 and "OBS 887A0005" in calls[5]
        await watchdog.close()
        now[0] += 301
        watchdog.fault("nvlddmkm 153", 106)
        assert watchdog._recovery.done()

    asyncio.run(scenario())


@pytest.mark.parametrize("denied", [False, True])
def test_unavailable_obs_warns_without_stopping_buffer_or_launching(monkeypatch, denied):
    async def scenario():
        obs, notify, audio = Mock(), Mock(), AsyncMock()
        probe = Mock(side_effect=PermissionError if denied else None, return_value=None)
        monkeypatch.setattr(gpu, "open_obs", probe)
        watchdog = gpu.GpuWatchdog(ObsConfig(), obs, audio, notify)
        watchdog.fault("nvlddmkm 153", 100)
        await watchdog._recovery
        watchdog.fault("OBS 887A0005", 101)
        await watchdog.close()
        probe.assert_called_once_with(100)
        audio.play_fault.assert_awaited_once()
        obs.prepare_restart.assert_not_called()
        assert ("权限不足，请手动重启" if denied else "未运行") in notify.call_args.args[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("config", [ObsConfig(capture_only=True), ObsConfig(host="remote")])
def test_remote_driver_alert_skips_local_logs_and_processes(monkeypatch, config):
    async def scenario():
        monkeypatch.setattr(gpu, "os", SimpleNamespace(name="nt", environ={"APPDATA": "unused"}))
        monkeypatch.setattr(gpu, "DriverSubscription", Mock())
        monkeypatch.setattr(gpu, "ObsLogTail", Mock())
        monkeypatch.setattr(gpu, "open_obs", Mock())
        audio, notify = AsyncMock(), Mock()
        watchdog = gpu.GpuWatchdog(config, None, audio, notify)
        await watchdog.start()
        watchdog.fault("nvlddmkm 153", 100)
        await watchdog._recovery
        await watchdog.close()
        audio.play_fault.assert_awaited_once()
        assert "手动重启" in notify.call_args.args[1]
        gpu.ObsLogTail.assert_not_called()
        gpu.open_obs.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.skipif(sys.platform != "win32", reason="Windows process startup flags")
def test_restart_preserves_live_arguments_and_only_forces_after_timeout(monkeypatch, forced):
    import _winapi
    import subprocess

    calls = []
    kernel = Mock()
    exe = Path(r"C:\OBS Studio\bin\64bit\obs64.exe")
    target = obs_restart.ObsProcess(kernel, 333, 777, exe, ["--profile", "Game Capture", "--startreplaybuffer"])
    monkeypatch.setattr(obs_restart, "_request_close", lambda pid: calls.append(("close", pid)))
    monkeypatch.setattr(obs_restart, "_obs_pid", lambda kernel: None)
    results = iter([258, 258 if forced else 0, 0])
    fake = SimpleNamespace(WAIT_OBJECT_0=0, CREATE_NO_WINDOW=_winapi.CREATE_NO_WINDOW,
                           GetExitCodeProcess=lambda handle: 0,
                           WaitForSingleObject=lambda handle, timeout: next(results),
                           TerminateProcess=lambda handle, status: calls.append(("terminate", handle)),
                           CreateProcess=Mock(return_value=(111, 222, 1, 2)), CloseHandle=Mock())
    monkeypatch.setitem(sys.modules, "_winapi", fake)
    target.restart()
    assert calls == [("close", 777)] + ([("terminate", 333)] if forced else [])
    path, command, _, _, inherit, flags, _, cwd, startup = fake.CreateProcess.call_args.args
    assert path == str(exe) and cwd == str(exe.parent) and not inherit
    assert command.startswith(subprocess.list2cmdline([str(exe), *target.args]))
    assert command.count("--startreplaybuffer") == 1 and "--minimize-to-tray" in command
    assert ("--disable-shutdown-check" in command) == ("--multi" in command) == forced
    assert flags == _winapi.CREATE_NO_WINDOW and startup.wShowWindow == 7
    assert fake.CloseHandle.call_count == 2


def test_frame_recovery_cannot_purge_gpu_warning(monkeypatch):
    async def scenario():
        events = [threading.Event(), threading.Event()]
        released = [threading.Event(), threading.Event()]
        plays = []

        def play(data, flags):
            if data is None:
                released[len(plays) - 1].set()
            else:
                i = len(plays)
                plays.append(data)
                events[i].set()
                released[i].wait(2)

        monkeypatch.setattr(frame_watchdog, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(frame_watchdog, "_load_alert_wave", lambda: b"steam")
        monkeypatch.setattr(frame_watchdog, "winsound", SimpleNamespace(PlaySound=play, SND_MEMORY=4, SND_NODEFAULT=2))
        audio = WindowsAudioAlert("steam")
        frame = FrozenFrameAlertGate(lambda *_: False, sound=audio)
        try:
            assert frame.observe(False) and events[0].wait(1)
            await audio.play_fault()
            assert released[0].is_set() and events[1].wait(1)
            frame.observe(True)
            assert not audio._cancel.is_set() and audio._worker.is_alive()
        finally:
            await audio.close()
        assert released[1].is_set() and not audio._worker.is_alive()

    asyncio.run(scenario())


def test_service_tails_new_fault_even_if_event_log_restricted_and_stops_cleanly(tmp_path, monkeypatch):
    async def scenario():
        logs = tmp_path / "obs-studio/logs"
        logs.mkdir(parents=True)
        log = logs / "2027-01-01 03-47-43.txt"
        log.write_bytes(b"Device Removed Reason: 887A0005\n")
        monkeypatch.setenv("APPDATA", str(tmp_path))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        monkeypatch.setattr(gpu, "os", SimpleNamespace(name="nt", environ=os.environ, scandir=os.scandir,
                                                       fstat=os.fstat))
        sub = Mock()
        sub.start.side_effect = PermissionError
        monkeypatch.setattr(gpu, "DriverSubscription", lambda callback: sub)
        obs = SimpleNamespace(run=asyncio.Event().wait, close=AsyncMock(), connected=False)
        config = AppConfig(gsi=GsiConfig(port=0, auth_token="test-session"), output=OutputConfig(output_dir=tmp_path))
        service = AutoClipService(config, obs=obs)
        fault = asyncio.Event()
        monkeypatch.setattr(service._audio, "play_fault", AsyncMock(side_effect=fault.set))
        service._gpu_watchdog._notify = Mock()
        await service.start()
        try:
            assert not fault.is_set()
            with log.open("ab") as file:
                file.write(b"(D3D11): Failed (0x887A0005)\n")
            await asyncio.wait_for(fault.wait(), 3)
        finally:
            await service.stop()
        sub.close.assert_called_once()
        assert service._gpu_watchdog._tail_task.done() and service._gpu_watchdog._recovery.done()
        assert service._audio._closed and service._notifier._closed.is_set()
        obs.close.assert_awaited_once()

    asyncio.run(scenario())
