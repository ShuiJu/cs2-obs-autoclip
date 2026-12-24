"""Phase 1 config and secret handling, using only the standard library."""

import json
import math
import os
import secrets
import tempfile
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from .obs_config_reader import ObsSettings, read_obs_config


@dataclass(frozen=True)
class GsiConfig:
    host: str = "127.0.0.1"
    port: int = 43120
    auth_token: str = field(default="auto", repr=False)


@dataclass(frozen=True)
class ObsConfig:
    host: str = "127.0.0.1"
    port: int = 4455
    password: str = field(default="", repr=False)
    replay_buffer_seconds: float = 180.0
    auto_start_replay_buffer: bool = True
    follow_local_settings: bool = False


@dataclass(frozen=True)
class RulesConfig:
    ignore_warmup: bool = True
    allowed_modes: tuple[str, ...] = ("competitive", "premier", "scrimcomp5v5", "wingman", "scrimcomp2v2", "casual")
    min_round_kills: int = 3
    wingman_min_round_kills: int = 2
    fast_double_kill_window_sec: float = 0.0
    always_save_knife_or_zeus: bool = True


@dataclass(frozen=True)
class TimingConfig:
    trigger_on_round_end: bool = True
    post_round_tail_sec: float = 2.5
    exit_frag_tail_sec: float = 1.5
    pre_kill_lead_sec: float = 5.0
    post_kill_tail_sec: float = 3.5


@dataclass(frozen=True)
class OutputConfig:
    output_dir: Path = Path("highlights")
    trim_mode: str = "kills_window"
    delete_raw_replay_after_trim: bool = True
    write_metadata_jsonl: bool = True
    ffmpeg_path: str = ""
    ffprobe_path: str = ""


@dataclass(frozen=True)
class SystemConfig:
    below_normal_priority: bool = True
    bind_to_ecores: bool = True
    eco_qos: bool = False
    cs2_process_name: str = "cs2.exe"
    cs2_poll_interval_sec: float = 2.0


@dataclass(frozen=True)
class AppConfig:
    gsi: GsiConfig = field(default_factory=GsiConfig)
    obs: ObsConfig = field(default_factory=ObsConfig)
    rules: RulesConfig = field(default_factory=RulesConfig)
    timing: TimingConfig = field(default_factory=TimingConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    system: SystemConfig = field(default_factory=SystemConfig)


class ConfigError(ValueError):
    """Invalid AutoClip settings."""


def _coerce(value: object, default: object, key: str) -> object:
    if isinstance(default, Path) and isinstance(value, str) and value:
        return Path(value).expanduser()
    if isinstance(default, tuple) and isinstance(value, list) and all(
        isinstance(item, str) and item for item in value
    ):
        return tuple(value)
    if isinstance(default, float) and type(value) in (float, int):
        try:
            seconds = float(value)
        except OverflowError:
            pass
        else:
            if 0 <= seconds < math.inf:
                return seconds
    if type(default) in (str, int, bool) and type(value) is type(default):
        return value
    raise ConfigError(f"Invalid value for {key}")


def _load(path: Path) -> AppConfig:
    with Path(path).open("rb") as file:
        raw = tomllib.load(file)
    defaults = AppConfig()
    sections = {item.name: getattr(defaults, item.name) for item in fields(defaults)}
    if unknown := raw.keys() - sections.keys():
        raise ConfigError(f"Unknown config section: {min(unknown)}")
    for name, options in raw.items():
        defaults_section = sections[name]
        if not isinstance(options, dict):
            raise ConfigError(f"[{name}] must be a table")
        valid = {item.name for item in fields(defaults_section)}
        if unknown := options.keys() - valid:
            raise ConfigError(f"Unknown config key: {name}.{min(unknown)}")
        values = {key: _coerce(value, getattr(defaults_section, key), f"{name}.{key}")
                  for key, value in options.items()}
        sections[name] = replace(defaults_section, **values)
    config = AppConfig(**sections)
    if config.gsi.host != "127.0.0.1":
        raise ConfigError("gsi.host must be 127.0.0.1")
    for name, port in (("gsi", config.gsi.port), ("obs", config.obs.port)):
        if not 1 <= port <= 65535:
            raise ConfigError(f"{name}.port must be in 1..65535")
    token = config.gsi.auth_token
    if not token.strip() or any(ord(char) < 32 or ord(char) == 127 for char in token):
        raise ConfigError("gsi.auth_token must not be blank or contain control characters")
    if not config.obs.host or config.obs.replay_buffer_seconds <= 0:
        raise ConfigError("OBS host and a positive replay buffer duration are required")
    if min(config.rules.min_round_kills, config.rules.wingman_min_round_kills) < 1:
        raise ConfigError("Round kill thresholds must be at least one")
    if not config.timing.trigger_on_round_end:
        raise ConfigError("Phase 1 requires timing.trigger_on_round_end = true")
    if config.output.trim_mode not in {"none", "full_round", "kills_window"}:
        raise ConfigError("output.trim_mode must be none, full_round, or kills_window")
    if not config.system.cs2_process_name.strip():
        raise ConfigError("system.cs2_process_name must not be blank")
    if config.system.cs2_poll_interval_sec <= 0:
        raise ConfigError("system.cs2_poll_interval_sec must be positive")
    return config


def local_settings(config: AppConfig, settings: ObsSettings) -> AppConfig:
    """Prepare on-disk defaults without copying credentials or moving existing clips."""
    obs = config.obs
    if obs.host != "127.0.0.1":
        return config
    obs = replace(obs, follow_local_settings=True, port=settings.server_port or obs.port,
                  replay_buffer_seconds=settings.replay_buffer_seconds or obs.replay_buffer_seconds,
                  password="" if settings.server_password is not None else obs.password)
    output = config.output
    folder = output.output_dir
    if (folder == OutputConfig.output_dir and not folder.exists()) or (
        folder.is_absolute() and not folder.parent.is_dir()
    ):
        recording = settings.recording_path
        base = recording / "CS2_Highlights" if recording and recording.is_dir() else OutputConfig.output_dir
        output = replace(output, output_dir=base)
    return replace(config, obs=obs, output=output)


def load_config(path: Path) -> AppConfig:
    config = _load(path)
    obs = config.obs
    if obs.follow_local_settings and obs.host == "127.0.0.1":
        settings = read_obs_config()
        config = replace(config, obs=replace(
            obs, port=settings.server_port or obs.port,
            password=settings.server_password if settings.server_password is not None else obs.password,
            replay_buffer_seconds=settings.replay_buffer_seconds or obs.replay_buffer_seconds,
        ))
    if (password := os.environ.get("OBS_WEBSOCKET_PASSWORD")) is not None:
        config = replace(config, obs=replace(config.obs, password=password))
    return config


def _toml_value(value: object) -> str:
    if isinstance(value, Path):
        value = value.as_posix()
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def write_config(path: Path, config: AppConfig) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for item in fields(config):
        section = getattr(config, item.name)
        lines.append(f"[{item.name}]")
        for entry in fields(section):
            lines.append(f"{entry.name} = {_toml_value(getattr(section, entry.name))}")
        lines.append("")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            file.write("\n".join(lines))
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def generate_auth_token() -> str:
    return secrets.token_hex(16)


def refresh_local_settings(path: Path, settings: ObsSettings) -> AppConfig:
    # Never serialize runtime secrets, including OBS_WEBSOCKET_PASSWORD.
    disk = _load(path)
    updated = local_settings(disk, settings)
    if updated != disk:
        write_config(path, updated)
    return load_config(path)


def ensure_auth_token(path: Path, config: AppConfig) -> AppConfig:
    if config.gsi.auth_token != "auto":
        return config
    # Use on-disk settings so an injected OBS password never gets serialized.
    try:
        disk = _load(path)
    except FileNotFoundError:
        disk = replace(config, obs=replace(config.obs, password=""))
    token = disk.gsi.auth_token
    if token == "auto":
        token = generate_auth_token()
        write_config(path, replace(disk, gsi=replace(disk.gsi, auth_token=token)))
    return replace(config, gsi=replace(config.gsi, auth_token=token))
