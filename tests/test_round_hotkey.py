import asyncio
import ctypes
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autoclip import frame_watchdog, round_hotkey as keys
from autoclip.config import ConfigError, RulesConfig, load_config, write_config
from autoclip.frame_watchdog import WindowsAudioAlert


@pytest.mark.parametrize(("binding", "canonical", "vk"), [
    ("\\", "\\", 0xDC), ("F8", "F8", 0x77), ("a", "A", 0x41), ("", "", 0),
    ("shift + CTRL + s", "Ctrl+Shift+S", 0x53), ("alt+f10", "Alt+F10", 0x79),
    ("ctrl+num+", "Ctrl+Num+", 0x6B), ("Num0", "Num0", 0x60), ("Num.", "Num.", 0x6E),
    ("Shift+;", "Shift+;", 0xBA), ("pageDown", "PageDown", 0x22), ("Backspace", "Backspace", 0x08),
])
def test_hotkey_config_roundtrip_and_virtual_key(tmp_path, binding, canonical, vk):
    path = tmp_path / "config.toml"
    path.write_text(f"[rules]\nmanual_save_key = '{binding}'\n")
    config = load_config(path)
    assert config.rules.manual_save_key == canonical
    assert keys.RoundHotkey(binding, Mock())._vk == vk
    write_config(path, config)
    assert load_config(path).rules == config.rules


@pytest.mark.parametrize("invalid", ["Ctrl", "Shift+Alt", "Esc", "Ctrl++S", "Ctrl+ctrl+S", "F8+S", "Num", "F25"])
def test_hotkey_rejects_invalid_or_ambiguous_bindings(invalid):
    with pytest.raises(ConfigError, match="manual_save_key"):
        RulesConfig(manual_save_key=invalid)


def test_hotkey_allows_movement_modifiers_and_requires_explicit_modifiers_on_main_key_down():
    foreground = Mock(return_value=True)
    bare = keys.RoundHotkey("\\", Mock())
    for vk in (0x10, 0x11):  # Shift (walk) and Ctrl (crouch)
        assert not bare._edge(vk, False, foreground)
    assert bare._edge(0xDC, False, foreground)
    foreground.assert_called_once()
    foreground.reset_mock()

    combo = keys.RoundHotkey("Ctrl+Alt+F10", Mock())
    for vk in (0x10, 0x11, 0x79, 0x12, 0x79):  # Late Alt must not activate an already held F10.
        assert not combo._edge(vk, False, foreground)
    assert not combo._edge(0x79, True, foreground)
    assert not combo._edge(0x12, True, foreground)
    assert not combo._edge(0x79, False, foreground)
    assert not combo._edge(0x79, True, foreground)
    assert not combo._edge(0xA5, False, foreground)  # right Alt
    assert not combo._edge(0x78, False, foreground)
    foreground.assert_not_called()
    assert combo._edge(0x79, False, foreground)
    foreground.assert_called_once()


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
        events = [(0x11, 0), (0x11, 2), (0x11, 1), (0xDC, 0)]  # LCtrl, RCtrl, release LCtrl, backslash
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
            if msg._obj.lParam == len(events):
                stop.wait(2)
                return 0
            msg._obj.lParam += 1
            msg._obj.message = 0xFF
            return 1

        def read(handle, command, raw, *_):
            raw._obj.header.kind = 1
            raw._obj.vk, raw._obj.flags = events[handle - 1]
            return ctypes.sizeof(raw._obj)

        user.GetWindowThreadProcessId.side_effect = owner
        user.GetMessageW.side_effect = get
        user.GetRawInputData.side_effect = read
        user.PostThreadMessageW.side_effect = lambda *_: stop.set()
        monkeypatch.setattr(keys, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(keys, "_is_cs2", lambda pid: pid == 777)
        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: user, raising=False)
        listener = keys.RoundHotkey("Ctrl+\\", pressed.set)
        listener.start()
        thread = listener._thread
        try:
            await asyncio.wait_for(pressed.wait(), 1)
        finally:
            await listener.close()
        assert registrations == [(6, 0x100, 123), (6, 1, None)]
        assert not thread.is_alive() and stop.is_set()
        assert user.DispatchMessageW.call_count == 4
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
