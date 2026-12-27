"""Shared dashboard and command-line diagnostics. Deep checks run only on request."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hmac
import math
from pathlib import Path
import shutil
import subprocess
from typing import Any, Mapping

from .clipper import resolve_media_tools
from .config import AppConfig, GsiConfig
from .cs2_detector import ProcessDetector, ProcessState, default_process_detector
from .daemon_control import DaemonControl, task_state
from .obs_config_reader import ObsSettings, read_obs_config
from .obs_ws import ObsClient, ObsConnectionError, ObsError, ObsIdentificationError
from .pending_store import PendingStore
from .steam_locator import GSI_FILENAME, _read_keyvalues, find_cs2_cfg_dir

_SUBSCRIPTIONS = {"provider", "map", "round", "player_id", "player_state", "player_weapons"}


def installation(directory: Path | None, config: GsiConfig) -> str:
    if directory is None:
        return "cs2_not_found"
    target = directory / GSI_FILENAME
    if not target.is_file():
        return "missing"
    if target.is_symlink():
        return "mismatch"
    doc = _read_keyvalues(target)
    root = next(iter(doc.values())) if len(doc) == 1 else None
    if not isinstance(root, dict):
        return "invalid"
    if root.get("uri") != f"http://{config.host}:{config.port}/gsi":
        return "wrong_endpoint"
    auth = root.get("auth")
    installed = auth.get("token") if isinstance(auth, dict) else None
    if (not isinstance(installed, str) or config.auth_token == "auto"
            or not hmac.compare_digest(installed.encode(), config.auth_token.encode())):
        return "mismatch"
    if root.get("data") != dict.fromkeys(_SUBSCRIPTIONS, "1"):
        return "outdated_subscriptions"
    return "correct"


def gsi_activity(status: Mapping[str, Any]) -> str:
    age = status.get("last_gsi_age_sec")
    if age is None:
        return "never"
    if type(age) not in (float, int) or not 0 <= age < math.inf:
        return "stale"
    # GSI's 15-second heartbeat can straddle both the game and dashboard timers.
    return "current" if age <= 20 else "quiet" if age <= 45 else "stale"


def buffer_state(status: Mapping[str, Any]) -> str:
    if not status.get("obs_connected"):
        return "offline"
    if status.get("replay_buffer_active"):
        return "active"
    return {"BUFFER_STARTING": "starting", "BUFFER_INTERRUPTED": "interrupted"}.get(
        status.get("obs_state"), "disabled")


@dataclass(frozen=True)
class ObsReport:
    connection: str
    replay: str = "unknown"
    version: str = ""
    saved: Path | None = None


async def probe_obs(config: AppConfig, *, trigger_save: bool = False, auto_start: bool = False) -> ObsReport:
    if trigger_save and config.obs.host != "127.0.0.1" and not config.obs.capture_only:
        raise ValueError("Remote OBS saves require obs.capture_only = true")
    options = replace(config.obs, auto_start_replay_buffer=auto_start and config.obs.auto_start_replay_buffer)
    try:
        async with ObsClient(options) as client:
            version = await client.request("GetVersion")
            label = f"{version.get('obsVersion', '?')} / WebSocket {version.get('obsWebSocketVersion', '?')}"
            state = buffer_state({"obs_connected": True, "obs_state": client.state,
                                  "replay_buffer_active": client.replay_buffer_active})
            saved = await client.save_replay_buffer() if trigger_save else None
            return ObsReport("available", state, label, saved)
    except (ObsError, OSError, TimeoutError) as error:
        if trigger_save:
            raise
        if isinstance(error, (ObsConnectionError, OSError)):
            return ObsReport("unreachable")
        return ObsReport("identification_failed" if isinstance(error, ObsIdentificationError) else "protocol_error")


def _version(tool: str | None, detector: ProcessDetector) -> str:
    if not tool:
        return "missing"
    # Diagnostics must honor the same launch rule as archival, even for -version.
    if detector.is_running() is not ProcessState.ABSENT:
        return f"{tool} (version deferred until CS2 exit is confirmed)"
    try:
        result = subprocess.run([tool, "-version"], capture_output=True, timeout=4,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode == 0 and result.stdout:
            return result.stdout.decode(errors="replace").splitlines()[0][:100]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "unavailable"


@dataclass(frozen=True)
class Report:
    obs: ObsReport
    gsi: str
    daemon: str
    checks: dict[str, str]

    def text(self) -> str:
        return "\n".join(f"{key}: {value}" for key, value in self.checks.items())


def storage_summary(config: AppConfig, status: Mapping[str, Any]) -> str:
    destination = config.output.output_dir
    try:
        parent = next((p for p in (destination, *destination.parents) if p.exists()), destination)
        if not parent.is_dir():
            raise OSError("Invalid output directory")
        space = f"{shutil.disk_usage(parent).free / 2**30:.1f} GiB free"
        if parent != destination:
            space += ", directory missing"
    except OSError:
        space = "unavailable"
    store = PendingStore(destination)
    try:
        pending = sum(1 for _ in store.directory.glob("*.json"))
        recovery = sum(1 for _ in store.recovery_store().directory.glob("*.json"))
        if store.path.is_file():
            space += ", legacy queue present"
    except OSError:
        pending = recovery = "unknown"
    return (f"{destination} ({space}), pending {status.get('pending_clips', pending)}, "
            f"recovery {status.get('recovery_pending', recovery)}, invalid {status.get('invalid_pending_jobs', '?')}")


def recording_summary(config: AppConfig, settings: ObsSettings) -> str:
    if config.obs.host != "127.0.0.1":
        return "remote capture only" if config.obs.capture_only else "remote path inaccessible, enable obs.capture_only"
    if config.obs.capture_only:
        return "local capture only"
    ownership = "exclusive staging requested" if config.obs.exclusive_replay_saves else "shared, originals retained"
    risk = "unknown"
    if settings.filename_format:
        risk = "possible" if "%" in settings.filename_format else "fixed name"
    if settings.overwrite:
        risk += ", overwrite enabled"
    return (f"{settings.recording_path or 'unknown path'}, {ownership}, collision risk {risk}, "
            f"automatic remux {settings.auto_remux if settings.auto_remux is not None else 'unknown'}")


async def diagnose(config: AppConfig, config_path: Path) -> Report:
    """Called in the CLI or controller thread, never from Tk or GSI ingestion."""
    remote = config.obs.host != "127.0.0.1"
    settings = ObsSettings() if remote else read_obs_config()
    directory = find_cs2_cfg_dir()
    gsi = installation(directory, config.gsi)
    daemon = DaemonControl(config, config_path).inspect()
    data = daemon.status
    obs = await probe_obs(config)
    workers = data.get("workers", {})
    failures = [key for key, alive in workers.items() if not alive]
    health = "failed " + ", ".join(failures) if failures else ("healthy" if workers else "unknown")
    coverage = data.get("observed_replay_seconds")
    profile = "remote" if remote else ("unresolved" if settings.profile_unresolved else settings.profile or "unknown")
    replay = buffer_state(data) if data.get("obs_connected") else obs.replay
    if settings.replay_enabled is False:
        replay += ", disabled in profile"
    retention = (f"configured {config.obs.replay_buffer_seconds:g}s, profile {settings.replay_buffer_seconds or '?'}s, "
                 f"last observed {coverage or '?'}s, memory limit {settings.memory_mb or '?'} MB")
    if settings.replay_buffer_seconds and settings.replay_buffer_seconds != config.obs.replay_buffer_seconds:
        retention += ", profile mismatch"
    if coverage and coverage < config.obs.replay_buffer_seconds:
        retention += ", short coverage (check buffer age and memory limit)"
    checks = {
        "CS2": str(directory or "not found"),
        "GSI": f"{gsi} on {config.gsi.host}:{config.gsi.port}, activity {gsi_activity(data)}",
        "Daemon": (f"{daemon.state}, workers {health}, degraded {data.get('degraded', '?')}, "
                   f"capture ready {data.get('ready', '?')}"),
        "OBS": (f"{config.obs.host}:{config.obs.port} {obs.connection} {obs.version}, profile {profile}"
                + (", server disabled in settings" if settings.server_enabled is False else "")),
        "Replay buffer": replay,
        "Retention": retention,
        "Recording": recording_summary(config, settings),
        "Storage": storage_summary(config, data),
        "Startup task": task_state(config_path),
    }
    if config.output.trim_mode == "none" or config.obs.capture_only:
        checks["Media tools"] = "not required"
    else:
        detector = default_process_detector(config.system.cs2_process_name)
        versions = [_version(tool, detector) for tool in resolve_media_tools(config.output)]
        checks["FFmpeg"], checks["FFprobe"] = versions
        if any(v in {"missing", "unavailable"} for v in versions):
            checks["Fallback"] = "preserve complete replay"
    return Report(obs, gsi, daemon.state, checks)
