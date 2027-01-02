import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autoclip import replay_sound
from autoclip.config import ObsConfig


@pytest.fixture
def collection(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(replay_sound, "sys", SimpleNamespace(platform="win32"))
    root = tmp_path / "roaming/obs-studio"
    scenes = root / "basic/scenes"
    scenes.mkdir(parents=True)
    (root / "user.ini").write_text("[Basic]\nSceneCollectionFile=未命名\n", encoding="utf-8-sig")
    (root / "global.ini").write_text("[Basic]\nSceneCollectionFile=inactive\n")
    (scenes / "inactive.json").write_bytes(b"{}")
    scene = scenes / "未命名.json"
    script = tmp_path / "local/CS2-OBS-AutoClip/scripts/replay_sound.lua"
    return scene, script


def test_existing_replay_sound_is_left_byte_identical_even_in_live_obs(collection, monkeypatch):
    scene, script = collection
    entry = {"path": "C:/Program Files/obs-studio/data/obs-plugins/frontend-tools/scripts/replay_sound.lua",
             "settings": {"custom": True}}
    original = json.dumps({"modules": {"scripts-tool": [entry]}}).encode("utf-8-sig")
    scene.write_bytes(original)
    monkeypatch.setattr(replay_sound, "_running", Mock(side_effect=AssertionError))
    assert not replay_sound.ensure_replay_sound(ObsConfig())
    assert scene.read_bytes() == original and not script.exists()


def test_offline_registration_preserves_collection_and_commits_atomically(collection, monkeypatch):
    scene, script = collection
    data = {"name": "未命名", "sources": [{"uuid": "original"}],
            "modules": {"other": True, "scripts-tool": [{"path": "other.lua", "settings": {}}]}}
    scene.write_text(json.dumps(data))
    monkeypatch.setattr(replay_sound, "_running", lambda: False)
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(os, "replace", replace)
    assert not replay_sound.ensure_replay_sound(ObsConfig())
    assert not replay_sound.ensure_replay_sound(ObsConfig())
    replace.assert_called_once()
    temp, target = replace.call_args.args
    assert target == scene and temp.parent == scene.parent and not temp.exists()
    data["modules"]["scripts-tool"].append({"path": script.as_posix(), "settings": {}, "enabled": True})
    assert json.loads(scene.read_text(encoding="utf-8")) == data
    assert scene.with_name("inactive.json").read_bytes() == b"{}"
    lua = script.read_text(encoding="utf-8")
    assert "OBS_FRONTEND_EVENT_REPLAY_BUFFER_SAVED" in lua and "Windows Ding.wav" in lua
    assert "PlaySoundW(sound, nil, 0x00020001)" in lua


@pytest.mark.parametrize("running", [[True], [False, True]])
def test_live_obs_or_startup_during_install_defers_without_overwriting_scene(collection, monkeypatch, running):
    scene, script = collection
    original = b'{"sources": []}'
    scene.write_bytes(original)
    monkeypatch.setattr(replay_sound, "_running", Mock(side_effect=running))
    assert "退出 OBS" in replay_sound.ensure_replay_sound(ObsConfig())
    assert scene.read_bytes() == original and not list(scene.parent.glob("*.tmp"))
    if running[0]:
        assert not script.exists()
