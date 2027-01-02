import asyncio
import ctypes
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autoclip import frame_watchdog, round_hotkey as keys
from autoclip.config import ConfigError, RulesConfig
from autoclip.frame_watchdog import WindowsAudioAlert


def test_key_filter_only_accepts_foreground_down_edges(monkeypatch):
    key = keys.RoundHotkey(RulesConfig().manual_save_key, Mock())
    assert key._vk == 0xDC and keys.RoundHotkey("f8", Mock())._vk == 0x77
    with pytest.raises(ConfigError, match="manual_save_key"):
        RulesConfig(manual_save_key="unknown")
    disabled = keys.RoundHotkey("", Mock())
    disabled.start()
    assert disabled._thread is None
    foreground = Mock(return_value=False)
    assert not key._edge(0x41, False, foreground)
    foreground.assert_not_called()
    assert not key._edge(0xDC, False, foreground)
    foreground.return_value = True
    assert not key._edge(0xDC, False, foreground)  # Held across Alt+Tab.
    assert not key._edge(0xDC, True, foreground)
    assert key._edge(0xDC, False, foreground)
    assert not key._edge(0xDC, True, foreground)
    assert not key._edge(0xDC, False, foreground)


def test_raw_input_sink_keeps_legacy_input_and_unregisters_on_shutdown(monkeypatch):
    async def scenario():
        stop = threading.Event()
        pressed = asyncio.Event()
        registrations = []
        user = Mock()
        user.CreateWindowExW.return_value = 123
        user.RegisterRawInputDevices.side_effect = lambda dev, *_: registrations.append(
            (dev._obj.usage, dev._obj.flags, dev._obj.target)) or True
        user.GetForegroundWindow.return_value = 456

        def owner(hwnd, pid):
            pid._obj.value = 777
            return 1

        def get(msg, *_):
            if not msg._obj.message:
                msg._obj.message = 0xFF
                return 1
            stop.wait(2)
            return 0

        def read(handle, command, raw, *_):
            raw._obj.header.kind, raw._obj.vk = 1, 0xDC
            return ctypes.sizeof(raw._obj)

        user.GetWindowThreadProcessId.side_effect = owner
        user.GetMessageW.side_effect = get
        user.GetRawInputData.side_effect = read
        user.PostThreadMessageW.side_effect = lambda *_: stop.set()
        monkeypatch.setattr(keys, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(keys, "_is_cs2", lambda pid: pid == 777)
        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: user, raising=False)
        listener = keys.RoundHotkey("\\", pressed.set)
        listener.start()
        thread = listener._thread
        try:
            await asyncio.wait_for(pressed.wait(), 1)
        finally:
            await listener.close()
        assert registrations == [(6, 0x100, 123), (6, 1, None)]
        assert not thread.is_alive() and stop.is_set()
        user.DispatchMessageW.assert_called_once()
        user.DestroyWindow.assert_called_once_with(123)

    asyncio.run(scenario())


def test_ding_uses_an_independent_device_without_purging_warning(monkeypatch):
    async def scenario():
        warning = threading.Event()
        release = threading.Event()
        sound = Mock(SND_MEMORY=4, SND_NODEFAULT=2)

        def play(data, flags):
            if data is not None:
                warning.set()
                release.wait(2)
            else:
                release.set()

        sound.PlaySound.side_effect = play
        commands = []
        monkeypatch.setattr(frame_watchdog, "os", SimpleNamespace(name="nt", environ={}))
        monkeypatch.setattr(frame_watchdog, "_load_alert_wave", lambda: b"steam")
        monkeypatch.setattr(frame_watchdog, "winsound", sound)
        monkeypatch.setattr(frame_watchdog, "_mci", commands.append)
        alert = WindowsAudioAlert("steam")
        try:
            await alert.play_fault()
            assert warning.wait(1)
            alert.confirm_mark()
            alert._ding.join(1)
            assert [cmd.split()[0] for cmd in commands] == ["open", "play", "close"]
            assert "Windows Ding.wav" in commands[0] and "waveaudio alias ding" in commands[0]
            assert not release.is_set() and alert._worker.is_alive()
            sound.PlaySound.assert_called_once_with(b"steam", 6)
        finally:
            await alert.close()
        assert release.is_set()

    asyncio.run(scenario())
