from __future__ import annotations

import os
import re
import struct
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoclip import win32_tuning as tuning
from autoclip.config import AppConfig, GsiConfig, SystemConfig, ensure_auth_token, load_config, refresh_local_settings, write_config
from autoclip.obs_config_reader import ObsSettings, read_obs_config
from autoclip.steam_locator import GSI_FILENAME, _parse_keyvalues, find_cs2_cfg_dir, install_gsi, read_installed_token, uninstall_gsi


def _put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_game(library: Path, name: str = "Counter-Strike Global Offensive") -> Path:
    steamapps = library / "steamapps"
    _put(steamapps / "appmanifest_730.acf", f'"AppState" {{ "appid" "730" "installdir" "{name}" }}')
    cfg_dir = steamapps / "common" / name / "game" / "csgo" / "cfg"
    cfg_dir.mkdir(parents=True)
    return cfg_dir


def test_keyvalues_preserves_windows_paths_and_quoted_syntax():
    assert _parse_keyvalues(
        r'''// Leading comment
            "LibraryFolders" {
                /* Steam uses doubled separators in serialized paths. */
                "0" { "path" "C:\\Steam\\new\\tools" }
                1 "D:\Steam\new\tools"
                "2" { "path" "\\\\server\\share" }
                "quoted" "value \"with quotes\" and a \\ slash" // comment
                "{" "}"
            }'''
    ) == {
        "libraryfolders": {
            "0": {"path": r"C:\Steam\new\tools"},
            "1": r"D:\Steam\new\tools",
            "2": {"path": r"\\server\share"},
            "quoted": 'value "with quotes" and a \\ slash',
            "{": "}",
        }
    }


@pytest.mark.parametrize("text", ['"a" { "b" "c"', '"a" }', '"a" "unterminated', '/* comment'])
def test_keyvalues_reports_truncated_input(text):
    with pytest.raises(ValueError):
        _parse_keyvalues(text)


@pytest.mark.parametrize("modern", [True, False])
def test_find_cs2_from_secondary_steam_library(tmp_path, modern):
    steam = tmp_path / "Steam"
    library = tmp_path / "Library with spaces"
    cfg = _make_game(library, "Game installed under a nondefault name")
    path = str(library).replace("\\", "\\\\")
    entry = f'{{ "path" "{path}" "apps" {{ "999" "123" }} }}' if modern else f'"{path}"'
    _put(steam / "steamapps" / "libraryfolders.vdf", f'\ufeff"libraryfolders" {{ "1" {entry} }}')
    _put(steam / "steamapps" / "appmanifest_730.acf", '"AppState" { "installdir" "missing" }')
    assert find_cs2_cfg_dir(steam) == cfg


def test_find_cs2_from_registry_despite_corrupt_library_list(tmp_path, monkeypatch):
    steam = tmp_path / "Steam"
    cfg = _make_game(steam)
    _put(steam / "steamapps" / "libraryfolders.vdf", '"libraryfolders" {')
    hkcu = object()
    key = object()

    class RegistryKey:
        def __enter__(self):
            return key

        def __exit__(self, *_):
            pass

    def open_key(hive, subkey):
        assert hive is hkcu
        assert subkey == r"Software\Valve\Steam"
        return RegistryKey()

    def query_value(active_key, name):
        assert active_key is key
        assert name == "SteamPath"
        return steam.as_posix(), 1

    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER=hkcu, OpenKey=open_key, QueryValueEx=query_value,
    ))
    assert find_cs2_cfg_dir() == cfg


@pytest.mark.parametrize("install_name", ['../escape', r'..\\escape', 'C:/escape', 'bad:name', 'CON'])
def test_find_cs2_rejects_unsafe_manifest_names(tmp_path, install_name):
    steam = tmp_path / "Steam"
    _make_game(steam)
    (steam / "steamapps" / "escape" / "game" / "csgo" / "cfg").mkdir(parents=True)
    _put(steam / "steamapps" / "appmanifest_730.acf", f'"AppState" {{ "installdir" "{install_name}" }}')
    assert find_cs2_cfg_dir(steam) is None


def test_find_cs2_ignores_manifest_for_wrong_application(tmp_path):
    steam = tmp_path / "Steam"
    _make_game(steam, "Game")
    _put(steam / "steamapps" / "appmanifest_730.acf", '"AppState" { "appid" "570" "installdir" "Game" }')
    assert find_cs2_cfg_dir(steam) is None


def test_find_cs2_rejects_an_install_symlink_outside_steam_common(tmp_path):
    steam = tmp_path / "Steam"
    outside = tmp_path / "Unrelated"
    (outside / "game" / "csgo" / "cfg").mkdir(parents=True)
    steamapps = steam / "steamapps"
    _put(steamapps / "appmanifest_730.acf", '"AppState" { "installdir" "LinkedGame" }')
    common = steamapps / "common"
    common.mkdir()
    try:
        (common / "LinkedGame").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable")
    assert find_cs2_cfg_dir(steam) is None


def test_install_gsi_is_idempotent_and_updates_only_its_file(tmp_path):
    untouched = _put(tmp_path / "gamestate_integration_other.cfg", '"Other" {}')
    token = 'tok"en\\$20'
    config = GsiConfig(port=41020, auth_token=token)
    assert read_installed_token(tmp_path) is None
    target = install_gsi(tmp_path, config)
    assert target == tmp_path / GSI_FILENAME
    assert '"http://127.0.0.1:41020/gsi"' in target.read_text(encoding="utf-8")
    subscriptions = _parse_keyvalues(target.read_text(encoding="utf-8"))
    assert next(iter(subscriptions.values()))["data"] == dict.fromkeys(
        ("provider", "map", "round", "player_id", "player_state", "player_weapons"), "1")
    assert read_installed_token(tmp_path) == token

    # Force an old timestamp so an unnecessary rewrite is visible on any FS.
    os.utime(target, (1_500_000_000, 1_500_000_000))
    modified = target.stat().st_mtime_ns
    assert install_gsi(tmp_path, config) == target
    assert target.stat().st_mtime_ns == modified

    with pytest.raises(ValueError):
        install_gsi(tmp_path, replace(config, auth_token='bad\nvalue'))
    with pytest.raises(ValueError):
        install_gsi(tmp_path, replace(config, host="192.0.2.1"))
    assert read_installed_token(tmp_path) == token
    assert install_gsi(tmp_path, replace(config, auth_token="changed")) == target
    assert read_installed_token(tmp_path) == "changed"
    assert untouched.read_text(encoding="utf-8") == '"Other" {}'
    assert set(tmp_path.iterdir()) == {untouched, target}


def test_install_gsi_does_not_follow_managed_file_symlink(tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    target = cfg_dir / GSI_FILENAME
    other = _put(tmp_path / "other.cfg", '"Other" { "auth" { "token" "unrelated" } }')
    try:
        target.symlink_to(other)
    except (OSError, NotImplementedError):
        pytest.skip("File symlinks are unavailable")
    assert read_installed_token(cfg_dir) is None
    assert install_gsi(cfg_dir, GsiConfig(auth_token="new")) == target
    assert not target.is_symlink()
    assert read_installed_token(cfg_dir) == "new"
    assert "unrelated" in other.read_text(encoding="utf-8")


def test_uninstall_preserves_other_or_customized_gsi(tmp_path):
    owner = GsiConfig(auth_token="mine")
    target = install_gsi(tmp_path, owner)
    assert not uninstall_gsi(tmp_path, GsiConfig(auth_token="other"))
    assert read_installed_token(tmp_path) == "mine"
    target.write_bytes(target.read_bytes() + b"// custom\n")
    assert not uninstall_gsi(tmp_path, owner)
    assert target.read_bytes().endswith(b"// custom\n")
    install_gsi(tmp_path, owner)
    assert uninstall_gsi(tmp_path, owner)
    assert not target.exists()


def test_read_installed_token_ignores_malformed_managed_cfg(tmp_path):
    _put(tmp_path / GSI_FILENAME, '"Title" { "auth" { "token" "test" }')
    assert read_installed_token(tmp_path) is None


def test_read_obs_config_reads_ws_and_current_advanced_profile(tmp_path, monkeypatch):
    root = tmp_path / "obs-studio"
    monkeypatch.setenv("APPDATA", str(tmp_path))
    _put(root / "plugin_config/obs-websocket/config.json", '\ufeff{"server_enabled": true, '
         '"server_port": 4567, "server_password": "ws-fixture-password"}')
    _put(root / "user.ini", "[Basic]\nProfileDir=CS2\nProfile=Competitive\n")
    _put(root / "global.ini", "[Basic]\nProfileDir=Other\n")
    _put(root / "basic/profiles/Other/basic.ini", "[SimpleOutput]\nRecRBTime=8\n")
    _put(root / "basic/profiles/CS2/basic.ini", "\ufeff[General]\nName=Competitive\n"
         "[Output]\nMode=Advanced\n[SimpleOutput]\nRecRBTime=30\n"
         "[AdvOut]\nRecRBTime=180\nRecFilePath=C:/Clips/%Y\n")
    settings = read_obs_config()
    assert settings == ObsSettings(True, 4567, "ws-fixture-password", 180.0, Path("C:/Clips/%Y"), "Competitive")
    assert "ws-fixture-password" not in repr(settings)


def test_read_obs_config_selects_legacy_profile_by_name_with_simple_output(tmp_path):
    _put(tmp_path / "global.ini", "[Basic]\nProfile=Gaming Profile\n")
    _put(tmp_path / "basic/profiles/A/basic.ini", "[SimpleOutput]\nRecRBTime=6\n")
    _put(tmp_path / "basic/profiles/Gaming_Profile/basic.ini", "[General]\nName=Gaming Profile\n"
         "[Output]\nMode=Simple\n[SimpleOutput]\nRecRBTime=90\nFilePath=D:/Replay Files\n"
         "[AdvOut]\nRecRBTime=180\nRecFilePath=D:/Wrong\n")
    settings = read_obs_config(tmp_path)
    assert settings.profile == "Gaming Profile"
    assert settings.replay_buffer_seconds == 90.0
    assert settings.recording_path == Path("D:/Replay Files")


@pytest.mark.parametrize("local", [True, False])
def test_read_obs_config_uses_ffmpeg_file_path_only_for_local_output(tmp_path, local):
    _put(tmp_path / "basic/profiles/Game/basic.ini", "[Output]\nMode=Advanced\n"
         "[AdvOut]\nRecType=FFmpeg\nRecRBTime=180\nRecFilePath=D:/Old\n"
         f"FFFilePath=D:/Actual\nFFOutputToFile={str(local).lower()}\n")
    settings = read_obs_config(tmp_path)
    assert settings.recording_path == (Path("D:/Actual") if local else None)
    assert settings.replay_buffer_seconds == (180.0 if local else None)


def test_read_obs_config_falls_back_deterministically_and_ignores_bad_data(tmp_path):
    _put(tmp_path / "user.ini", "[Basic]\nProfileDir=../../../Outside\n")
    _put(tmp_path / "plugin_config/obs-websocket/config.json", '{"server_enabled": "true", '
         '"server_port": true, "server_password": 0}')
    _put(tmp_path / "basic/profiles/Beta/basic.ini", "[SimpleOutput]\nRecRBTime=90\n")
    _put(tmp_path / "basic/profiles/alpha/basic.ini", "[SimpleOutput]\nRecRBTime=nan\n")
    _put(tmp_path / "basic/profiles/000/bad.ini", "[SimpleOutput]\nRecRBTime=30\n")
    unresolved = read_obs_config(tmp_path)
    assert unresolved.profile_unresolved and unresolved.replay_buffer_seconds is None
    (tmp_path / "user.ini").unlink()
    assert read_obs_config(tmp_path) == ObsSettings(profile="alpha")
    _put(tmp_path / "plugin_config/obs-websocket/config.json", "not JSON")
    _put(tmp_path / "basic/profiles/alpha/basic.ini", "not INI")
    assert read_obs_config(tmp_path) == ObsSettings(replay_buffer_seconds=90.0, profile="Beta")


def test_legacy_websocket_and_unresolvable_selected_profile(tmp_path):
    _put(tmp_path / "global.ini", "[OBSWebSocket]\nServerEnabled=true\nServerPort=4517\nServerPassword=example\n"
         "[Basic]\nProfile=Main\nProfileDir=Missing\n")
    _put(tmp_path / "basic/profiles/Other/basic.ini", "[SimpleOutput]\nRecRBTime=45")
    settings = read_obs_config(tmp_path)
    assert (settings.server_enabled, settings.server_port, settings.server_password) == (True, 4517, "example")
    assert settings.profile == "Main" and settings.profile_unresolved
    assert settings.replay_buffer_seconds is None
    _put(tmp_path / "plugin_config/obs-websocket/config.json", '{"server_port": 4567}')
    _put(tmp_path / "basic/profiles/Missing/basic.ini", "[Video]\nAutoRemux=true\n"
         "[AdvOut]\nRecRBSize=512\n[Output]\nOverwriteIfExists=true\nFilenameFormatting=%CCYY")
    settings = read_obs_config(tmp_path)
    assert settings.server_port == 4567 and settings.server_password is None
    assert settings.memory_mb == 512 and settings.auto_remux and settings.overwrite


def test_relative_paths_use_config_directory_and_legacy_options_migrate(tmp_path, monkeypatch):
    path = _put(tmp_path / "app/config.toml", '[output]\noutput_dir="../data/./sub/../clips"\n'
                'ffmpeg_path="tools/../bin/ffmpeg.exe"\nffprobe_path="ffprobe"')
    monkeypatch.chdir(tmp_path.parent)
    output = load_config(path).output
    assert output.output_dir == tmp_path / "data/clips"
    assert output.ffmpeg_path == str(tmp_path / "app/bin/ffmpeg.exe")
    assert output.ffprobe_path == "ffprobe"
    _put(path, '[obs]\nexclusive_replay_saves=false\n[timing]\ntrigger_on_round_end=false\ntrim_mode="smart"'
               '\n[output]\ntrim_mode="full_round"')
    config = load_config(path)
    assert config.output.trim_mode == "smart"
    write_config(path, config)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "exclusive_replay_saves" not in data["obs"]
    assert not {"trigger_on_round_end", "trim_mode"} & data["timing"].keys()


def test_moving_to_new_pc_follows_obs_without_copying_secrets_or_resetting_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "env-only")
    recording = tmp_path / "录像 Files"
    recording.mkdir()
    root = tmp_path / "obs-studio"
    ws = _put(root / "plugin_config/obs-websocket/config.json", '{"server_port": 4567, "server_password": "ws-only"}')
    _put(root / "basic/profiles/Game/basic.ini", "[Output]\nMode=Advanced\n[AdvOut]\nRecRB=true\n"
         f"RecRBTime=150\nRecFilePath={recording}\n")
    old = tmp_path / "missing-drive" / "clips"
    path = _put(tmp_path / "config.toml", '[gsi]\nauth_token="keep"\n[rules]\nmin_round_kills=4\n'
                f'[output]\noutput_dir="{old.as_posix()}"\n[obs]\nport=4444\npassword="previous"\n')
    assert load_config(path).obs.port == 4444
    settings = read_obs_config()
    assert settings.replay_enabled is True
    updated = refresh_local_settings(path, settings)
    assert updated.gsi.auth_token == "keep" and updated.rules.min_round_kills == 4
    assert updated.output.output_dir == old
    assert updated.obs.password == "env-only" and updated.obs.replay_buffer_seconds == 150
    assert tomllib.loads(path.read_text(encoding="utf-8"))["obs"]["password"] == ""
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD")
    ws.write_text('{"server_port": 4568, "server_password": "changed"}', encoding="utf-8")
    current = load_config(path)
    assert (current.obs.password, current.obs.port) == ("changed", 4568)
    custom = tmp_path / "custom"
    custom.mkdir()
    write_config(path, replace(updated, obs=replace(updated.obs, host="other-pc", password="remote"),
                               output=replace(updated.output, output_dir=custom)))
    remote = refresh_local_settings(path, settings)
    assert remote.obs.password == "remote" and remote.output.output_dir == custom


def test_config_partial_defaults_and_password_override(tmp_path, monkeypatch):
    path = _put(tmp_path / "config.toml", '[obs]\nport = 4444\npassword = "file-fixture"\n')
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "env-fixture")
    config = load_config(path)
    assert config.obs.port == 4444
    assert config.obs.password == "env-fixture"
    assert config.gsi == AppConfig().gsi
    assert config.rules == AppConfig().rules
    assert "env-fixture" not in repr(config)
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD")
    assert load_config(path).obs.password == "file-fixture"


def test_smart_override_and_opt_in_rules(tmp_path):
    path = _put(tmp_path / "config.toml", '[timing]\ntrim_mode = "smart"\n[rules]\nawp_min_kills = 2')
    config = load_config(path)
    assert config.output.trim_mode == "smart"
    assert config.rules.awp_min_kills == 2 and config.rules.fast_triple_kill_window_sec == 0
    path.write_text("[rules]\nheadshot_streak_min = 1")
    with pytest.raises(ValueError, match="headshot_streak_min"):
        load_config(path)


def test_capture_timing_limits_apply_to_disk_and_followed_obs_profile(tmp_path, monkeypatch):
    path = _put(tmp_path / "config.toml", "[system]\ncs2_poll_interval_sec=0.01\n")
    with pytest.raises(ValueError, match="cs2_poll_interval_sec"):
        load_config(path)
    _put(path, "[obs]\nreplay_buffer_seconds=8\n")
    with pytest.raises(ValueError, match="replay_buffer_seconds"):
        load_config(path)
    _put(path, "[obs]\nfollow_local_settings=true\n")
    monkeypatch.setattr("autoclip.config.read_obs_config", lambda: ObsSettings(replay_buffer_seconds=7))
    with pytest.raises(ValueError, match="replay_buffer_seconds"):
        load_config(path)


def test_config_round_trips_paths_sequences_and_escaped_strings(tmp_path, monkeypatch):
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    path = tmp_path / "nested" / "config.toml"
    base = AppConfig()
    config = replace(
        base,
        gsi=replace(base.gsi, port=4242, auth_token="already-set"),
        obs=replace(base.obs, password='quotes" and \\ slash'),
        output=replace(base.output, output_dir=tmp_path / "保存 Clips"),
        rules=replace(base.rules, allowed_modes=("wingman", "competitive")),
    )
    write_config(path, config)
    assert load_config(path) == config
    assert ensure_auth_token(path, config) == config


def test_automatic_token_persists_without_saving_environment_password(tmp_path, monkeypatch):
    path = _put(tmp_path / "config.toml", '[obs]\nport = 4444\npassword = "file-fixture"\n')
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "env-fixture")
    config = load_config(path)
    initialized = ensure_auth_token(path, config)
    assert re.fullmatch(r"[0-9a-f]{32}", initialized.gsi.auth_token)
    assert initialized.obs.password == "env-fixture"
    with path.open("rb") as handle:
        disk = tomllib.load(handle)
    assert disk["obs"]["password"] == "file-fixture"
    assert disk["obs"]["port"] == 4444
    assert disk["gsi"]["auth_token"] == initialized.gsi.auth_token
    assert ensure_auth_token(path, config) == initialized  # not regenerated by a stale caller
    assert load_config(path) == initialized


def _core(klass: int, group: int, mask: int) -> bytes:
    return struct.pack("<IIBB20xHQH6x", 0, 48, 0, klass, 1, mask, group)


def _cpu_set(cpu_set_id: int, group: int, bit: int, flags: int = 0) -> bytes:
    return struct.pack("<IIIHB4xB12x", 32, 0, cpu_set_id, group, bit, flags)


def test_x64_topology_preserves_high_bits_groups_and_efficiency_classes():
    data = (_core(7, 0, 0b11) + _core(2, 0, 0b100) + struct.pack("<II", 1, 8)
            + _core(2, 0, 1 << 63) + _core(2, 1, 1 << 63))
    assert tuning._parse_processor_cores(data) == {7: {0: 0b11}, 2: {0: (1 << 63) | 4, 1: 1 << 63}}
    with pytest.raises(ValueError):
        tuning._parse_processor_cores(data[:-1])
    with pytest.raises(ValueError):
        tuning._parse_processor_cores(struct.pack("<II", 0, 0))


def test_cpu_set_mapping_checks_group_logical_index_and_exclusive_allocations():
    data = (_cpu_set(101, 0, 3) + _cpu_set(202, 1, 3) + _cpu_set(303, 1, 63, 2)
            + _cpu_set(304, 1, 10, 6) + _cpu_set(404, 2, 3))
    assert tuning._eligible_cpu_sets(data, {0: 1 << 3, 1: (1 << 63) | (1 << 10)}) == [101, 304]


def test_non_windows_tuning_reports_each_requested_action(monkeypatch):
    monkeypatch.setattr(tuning.sys, "platform", "linux")
    report = tuning.tune_process(SystemConfig(below_normal_priority=True, bind_to_ecores=True, eco_qos=False))
    assert (report.priority.status, report.affinity.status, report.eco_qos.status) == (
        "unavailable", "unavailable", "disabled",
    )


def test_tuning_reports_failures_independently_and_dry_run_does_not_mutate(monkeypatch):
    calls: list[tuple[str, int]] = []

    def set_priority(_process, priority):
        calls.append(("priority", priority))
        return 0

    def get_affinity(_process, allowed, system):
        allowed._obj.value = 0b1011
        system._obj.value = 0b1111
        return 1

    def set_affinity(_process, mask):
        calls.append(("affinity", mask))
        return 1

    def set_info(_process, info_class, payload, size):
        state = payload._obj
        assert (info_class, size, state.version, state.control_mask, state.state_mask) == (4, 12, 1, 1, 1)
        calls.append(("eco_qos", info_class))
        return 1

    kernel = SimpleNamespace(GetCurrentProcess=lambda: -1, SetPriorityClass=set_priority,
                             GetProcessAffinityMask=get_affinity, SetProcessAffinityMask=set_affinity,
                             SetProcessInformation=set_info)
    monkeypatch.setattr(tuning.sys, "platform", "win32")
    monkeypatch.setattr(tuning.C, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    monkeypatch.setattr(tuning.C, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(tuning, "_topology", lambda _kernel: {5: {6: 0b11}, 2: {6: 0b1100}})
    config = SystemConfig(below_normal_priority=True, bind_to_ecores=True, eco_qos=True)
    dry_run = tuning.tune_process(config, apply=False)
    assert (dry_run.priority.status, dry_run.affinity.status, dry_run.eco_qos.status) == ("ready", "ready", "ready")
    assert not calls
    report = tuning.tune_process(config)
    assert report.priority.status == "failed"
    assert report.affinity.applied and report.eco_qos.applied
    assert calls == [("priority", 0x4000), ("affinity", 0b1000), ("eco_qos", 4)]


def test_affinity_uses_cpu_set_ids_across_groups_and_skips_homogeneous_topology(monkeypatch):
    data = _cpu_set(101, 0, 3) + _cpu_set(202, 1, 3) + _cpu_set(303, 1, 0) + _cpu_set(404, 1, 4)
    assignments: list[list[int]] = []

    def get_sets(buffer, capacity, size, _process, flags):
        assert flags == 0
        size._obj.value = len(data)
        if buffer is None:
            assert capacity == 0
            return 0
        assert capacity == len(data)
        buffer.raw = data
        return 1

    def set_sets(_process, ids, count):
        assignments.append(list(ids[:count]))
        return 1

    kernel = SimpleNamespace(GetCurrentProcess=lambda: -1, GetSystemCpuSetInformation=get_sets,
                             SetProcessDefaultCpuSets=set_sets)
    monkeypatch.setattr(tuning.sys, "platform", "win32")
    monkeypatch.setattr(tuning.C, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    monkeypatch.setattr(tuning.C, "get_last_error", lambda: 122, raising=False)
    topology = {7: {0: 0b1, 1: 0b1}}
    monkeypatch.setattr(tuning, "_topology", lambda _kernel: topology)
    config = SystemConfig(below_normal_priority=False, bind_to_ecores=True, eco_qos=False)
    assert tuning.tune_process(config).affinity.status == "unavailable"
    topology[2] = {0: 0b1000, 1: 0b1000}
    assert tuning.tune_process(config, apply=False).affinity.status == "ready"
    assert not assignments
    assert tuning.tune_process(config).affinity.applied
    assert assignments == [[101, 202]]

    def get_groups(_process, count, groups):
        count._obj.value = 1
        groups[0] = 0
        return 1

    # The only E-core is in group 1; a group-0 affinity mask with the same
    # logical processor bit number must not be used for hard affinity.
    kernel.GetProcessGroupAffinity = get_groups
    topology[2] = {1: 0b1000}
    assert tuning.tune_process(config).affinity.applied
    assert assignments == [[101, 202], [202]]

    # LP-E and E cores share group 1; E cores also span group 0. P cores
    # overlap the same group numbers but must not be added to either mask.
    topology.clear()
    topology.update({0: {1: 0b1000}, 1: {0: 0b1000, 1: 0b10000}, 2: {0: 0b1, 1: 0b1}})
    assert tuning.tune_process(config).affinity.applied
    assert assignments[-1] == [101, 202, 404]
