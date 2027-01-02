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
from .round_hotkey import parse_hotkey

BUFFER_MARGIN_SEC = 3.0
MIN_CS2_POLL_SEC = 0.5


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
    capture_only: bool = False
    frozen_frame_sound: str = "default"

    def __post_init__(self) -> None:
        if self.frozen_frame_sound not in ("default", "steam"):
            raise ConfigError("obs.frozen_frame_sound must be default or steam")


@dataclass(frozen=True)
class RulesConfig:
    ignore_warmup: bool = True
    allowed_modes: tuple[str, ...] = ("competitive", "premier", "scrimcomp5v5", "wingman", "scrimcomp2v2", "casual")
    min_round_kills: int = 3
    wingman_min_round_kills: int = 2
    fast_double_kill_window_sec: float = 0.0
    always_save_knife_or_zeus: bool = True
    fast_triple_kill_window_sec: float = 0.0
    headshot_streak_min: int = 0
    perfect_headshot_min_kills: int = 0
    awp_min_kills: int = 0
    save_post_death_kill: bool = False
    manual_save_key: str = "\\"

    def __post_init__(self) -> None:
        try:
            canonical = "+".join(parse_hotkey(self.manual_save_key))
        except ValueError as error:
            raise ConfigError(f"rules.manual_save_key: {error}") from error
        object.__setattr__(self, "manual_save_key", canonical)


@dataclass(frozen=True)
class TimingConfig:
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
class UiConfig:
    theme: str = "dark"
    tray_icon: bool = False

    def __post_init__(self) -> None:
        if self.theme not in ("dark", "light"):
            raise ConfigError("ui.theme must be dark or light")


@dataclass(frozen=True)
class AppConfig:
    gsi: GsiConfig = field(default_factory=GsiConfig)
    obs: ObsConfig = field(default_factory=ObsConfig)
    rules: RulesConfig = field(default_factory=RulesConfig)
    timing: TimingConfig = field(default_factory=TimingConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    system: SystemConfig = field(default_factory=SystemConfig)
    ui: UiConfig = field(default_factory=UiConfig)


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
    # v1.0 let a nonempty timing override take precedence over output.
    if isinstance(raw.get("obs"), dict):
        raw["obs"].pop("exclusive_replay_saves", None)
    if isinstance(raw.get("timing"), dict):
        raw["timing"].pop("trigger_on_round_end", None)
        legacy_mode = raw["timing"].pop("trim_mode", "")
        if legacy_mode and isinstance(raw.setdefault("output", {}), dict):
            raw["output"]["trim_mode"] = legacy_mode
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
    if not config.obs.host:
        raise ConfigError("OBS host is required")
    _validate_retention(config)
    if min(config.rules.min_round_kills, config.rules.wingman_min_round_kills) < 1:
        raise ConfigError("Round kill thresholds must be at least one")
    for key in ("headshot_streak_min", "perfect_headshot_min_kills", "awp_min_kills"):
        if (minimum := getattr(config.rules, key)) and not 2 <= minimum <= 128:
            raise ConfigError(f"rules.{key} must be zero (disabled) or 2..128")
    if config.output.trim_mode not in {"none", "full_round", "kills_window", "smart"}:
        raise ConfigError("trim_mode must be none, full_round, kills_window, or smart")
    if not config.system.cs2_process_name.strip():
        raise ConfigError("system.cs2_process_name must not be blank")
    if config.system.cs2_poll_interval_sec < MIN_CS2_POLL_SEC:
        raise ConfigError(f"system.cs2_poll_interval_sec must be at least {MIN_CS2_POLL_SEC:g}s")
    base = Path(path).resolve().parent
    output = config.output

    def tool_path(value: str) -> str:
        expanded = os.path.expanduser(os.path.expandvars(value))
        if not expanded or Path(expanded).name == expanded:
            return expanded  # executable name on PATH
        return os.path.abspath(base / expanded)

    return replace(config, output=replace(
        output, output_dir=Path(os.path.abspath(base / output.output_dir)),
        ffmpeg_path=tool_path(output.ffmpeg_path), ffprobe_path=tool_path(output.ffprobe_path)))


def _validate_retention(config: AppConfig) -> None:
    if config.obs.replay_buffer_seconds <= config.timing.pre_kill_lead_sec + BUFFER_MARGIN_SEC:
        raise ConfigError(f"obs.replay_buffer_seconds must exceed timing.pre_kill_lead_sec + {BUFFER_MARGIN_SEC:g}s")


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
    # Only a fresh AppConfig has a relative default. Loaded destinations are
    # absolute even when their volume is temporarily disconnected.
    if folder == OutputConfig.output_dir:
        recording = settings.recording_path
        if recording and recording.is_absolute() and recording.is_dir():
            output = replace(output, output_dir=recording / "CS2_Highlights")
    updated = replace(config, obs=obs, output=output)
    _validate_retention(updated)
    return updated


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
        _validate_retention(config)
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


def save_theme(path: Path, theme: str) -> UiConfig:
    """Persist only the dashboard preference, without serializing runtime settings."""
    disk = _load(path)
    ui = replace(disk.ui, theme=theme)
    write_config(path, replace(disk, ui=ui))
    return ui


def save_preferences(path: Path, *, kills: int, wingman: int, mode: str, delete: bool, folder: str,
                     frozen_frame_sound: str | None = None, manual_save_key: str | None = None,
                     tray_icon: bool | None = None) -> AppConfig:
    """Apply just the editable fields to the latest disk copy, never runtime secrets."""
    disk = _load(path)
    if min(kills, wingman) < 1 or mode not in {"none", "full_round", "kills_window", "smart"}:
        raise ConfigError("请检查击杀门槛和剪辑方式。")
    if not folder.strip():
        raise ConfigError("请选择高光保存目录。")
    destination = path.resolve().parent / Path(folder.strip()).expanduser()
    if destination.exists() and not destination.is_dir():
        raise ConfigError("保存路径必须是文件夹。")
    rules = replace(disk.rules, min_round_kills=kills, wingman_min_round_kills=wingman)
    if manual_save_key is not None:
        rules = replace(rules, manual_save_key=manual_save_key)
    output = replace(disk.output, trim_mode=mode, delete_raw_replay_after_trim=delete, output_dir=destination)
    obs = disk.obs if frozen_frame_sound is None else replace(disk.obs, frozen_frame_sound=frozen_frame_sound)
    ui = disk.ui if tray_icon is None else replace(disk.ui, tray_icon=tray_icon)
    write_config(path, replace(disk, rules=rules, output=output, obs=obs, ui=ui))
    return load_config(path)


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
