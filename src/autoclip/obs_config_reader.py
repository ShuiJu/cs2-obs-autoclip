"""Read the OBS WebSocket configuration and the selected OBS profile."""

from __future__ import annotations

import configparser
import json
import math
import os
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path


@dataclass(frozen=True)
class ObsSettings:
    server_enabled: bool | None = None
    server_port: int | None = None
    server_password: str | None = field(default=None, repr=False)
    replay_buffer_seconds: float | None = None
    recording_path: Path | None = None
    profile: str | None = None
    replay_enabled: bool | None = None
    memory_mb: int | None = None
    auto_remux: bool | None = None
    filename_format: str | None = None
    overwrite: bool | None = None
    profile_unresolved: bool = False


def _read_ini(path: Path) -> configparser.ConfigParser | None:
    ini = configparser.ConfigParser(interpolation=None, delimiters=("=",), strict=False)
    try:
        with path.open(encoding="utf-8-sig") as handle:
            ini.read_file(handle)
    except (OSError, ValueError, configparser.Error):
        return None
    return ini


def _read_websocket(root: Path) -> tuple[bool | None, int | None, str | None]:
    path = root / "plugin_config" / "obs-websocket" / "config.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        # obs-websocket 5.0.1 stored settings in the OBS INI before the
        # plugin-specific JSON format. Never override a present JSON file.
        for ini_path in (root / "global.ini", root / "user.ini"):
            ini = _read_ini(ini_path)
            if ini is None:
                continue
            for section in ini.sections():
                if section.lower().replace("-", "") != "obswebsocket":
                    continue
                legacy = {k.replace("_", ""): v for k, v in ini[section].items()}
                enabled = configparser.ConfigParser.BOOLEAN_STATES.get(legacy.get("serverenabled", "").lower())
                try:
                    port = int(legacy.get("serverport", ""))
                except ValueError:
                    port = 0
                return enabled, port if 1 <= port <= 65535 else None, legacy.get("serverpassword")
        return None, None, None
    except (OSError, ValueError, RecursionError):
        return None, None, None
    if not isinstance(settings, dict):
        return None, None, None
    enabled = settings.get("server_enabled")
    port = settings.get("server_port")
    password = settings.get("server_password")
    return (
        enabled if isinstance(enabled, bool) else None,
        port if type(port) is int and 1 <= port <= 65535 else None,
        password if isinstance(password, str) else None,
    )


def _find_profile(root: Path) -> tuple[str | None, configparser.ConfigParser | None]:
    profiles = root / "basic" / "profiles"
    try:
        parent = profiles.resolve()
        directories = sorted(profiles.iterdir(), key=lambda p: (p.name.casefold(), p.name))
    except (OSError, RuntimeError):
        directories = []

    @cache
    def read_profile(directory: Path) -> tuple[str, configparser.ConfigParser] | None:
        path = directory / "basic.ini"
        try:
            if not path.resolve().is_relative_to(parent):
                return None
        except (OSError, RuntimeError):
            return None
        ini = _read_ini(path)
        return None if ini is None else (ini.get("General", "Name", fallback=""), ini)

    # Newer OBS versions moved [Basic] out of global.ini into user.ini.
    for filename in ("user.ini", "global.ini"):
        selector = _read_ini(root / filename)
        if selector is None:
            continue
        wanted_dir = selector.get("Basic", "ProfileDir", fallback="")
        label = selector.get("Basic", "Profile", fallback="")
        if wanted_dir:
            for directory in directories:
                if directory.name.casefold() == wanted_dir.casefold() and (profile := read_profile(directory)):
                    name, ini = profile
                    return name or label or directory.name, ini
            return label or wanted_dir, None
        if label:
            wanted_name = label.casefold()
            folder_match = None
            for directory in directories:
                if profile := read_profile(directory):
                    name, ini = profile
                    if wanted_name == name.casefold():
                        return name, ini
                    if not name and folder_match is None and wanted_name == directory.name.casefold():
                        folder_match = (directory.name, ini)
            if folder_match is not None:
                return folder_match
            return label, None

    for directory in directories:
        if profile := read_profile(directory):
            name, ini = profile
            return name or directory.name, ini
    return None, None


def _output_section(ini: configparser.ConfigParser) -> str:
    mode = ini.get("Output", "Mode", fallback="").casefold()
    if mode != "advanced" and (mode == "simple" or ini.has_section("SimpleOutput")):
        return "SimpleOutput"
    return "AdvOut"


def _read_output(ini: configparser.ConfigParser, section: str) -> tuple[float | None, Path | None, bool | None]:
    if section == "SimpleOutput":
        path_key = "FilePath"
    elif ini.get("AdvOut", "RecType", fallback="").casefold() == "ffmpeg":
        if ini.get("AdvOut", "FFOutputToFile", fallback="").casefold() not in {"true", "1"}:
            return None, None, False  # FFmpeg URL output has no local recording or replay path.
        path_key = "FFFilePath"
    else:
        path_key = "RecFilePath"
    raw_path = ini.get(section, path_key, fallback="")
    path = Path(raw_path) if raw_path and "\0" not in raw_path else None
    try:
        seconds = ini.getfloat(section, "RecRBTime", fallback=None)
    except ValueError:
        seconds = None
    if seconds is not None and (not math.isfinite(seconds) or seconds <= 0):
        seconds = None
    try:
        enabled = ini.getboolean(section, "RecRB", fallback=None)
    except ValueError:
        enabled = None
    return seconds, path, enabled


def read_obs_config(root: Path | None = None) -> ObsSettings:
    """Read available settings without changing OBS files or logging credentials."""
    if root is None:
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return ObsSettings()
        root = Path(appdata) / "obs-studio"
    enabled, port, password = _read_websocket(root)
    profile, ini = _find_profile(root)
    if ini is None:
        return ObsSettings(enabled, port, password, profile=profile, profile_unresolved=bool(profile))
    section = _output_section(ini)
    seconds, path, replay_enabled = _read_output(ini, section)
    try:
        memory = ini.getint(section, "RecRBSize", fallback=None)
    except ValueError:
        memory = None

    def flag(group: str, key: str) -> bool | None:
        try:
            return ini.getboolean(group, key, fallback=None)
        except ValueError:
            return None

    return ObsSettings(enabled, port, password, seconds, path, profile, replay_enabled, memory,
                       flag("Video", "AutoRemux"), ini.get("Output", "FilenameFormatting", fallback=None),
                       flag("Output", "OverwriteIfExists"))
