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
    summary: str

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
    ownership = "verified local cleanup" if config.output.delete_raw_replay_after_trim else "originals retained"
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
    service = {"running": "运行中", "absent": "已停止", "stopping": "正在停止", "timeout": "响应超时",
               "inaccessible": "无法连接", "incompatible": "端口被其他程序占用", "mismatch": "请核对本机服务配置"}
    connection = {"available": "已连接", "unreachable": "无法连接，请打开 OBS 并启用 WebSocket 服务器",
                  "identification_failed": "连接验证失败，请核对 OBS 密码", "protocol_error": "连接异常，请检查 OBS 版本"}
    buffer = {"active": "已开启", "starting": "正在启动", "interrupted": "已中断，请重新开启",
              "disabled": "未开启，请在 OBS 中开启回放缓存", "offline": "未连接"}
    startup = {"enabled": "已开启", "disabled": "已关闭", "missing": "未开启", "other": "已有其他安装的启动项"}
    activity = {"current": "正在接收", "quiet": "暂时无更新", "stale": "较久未更新", "never": "尚未收到对局信息"}
    lines = [
        "连接状态",
        f"后台服务　{service.get(daemon.state, '未知')}" + ("，部分任务异常" if data.get("degraded") else ""),
        f"登录启动　{startup.get(checks['Startup task'], '无法读取')}",
        f"OBS　{connection.get(obs.connection, '未知')}  {obs.version}",
        f"回放缓存　{buffer.get(replay.split(',')[0], '无法读取')}（设置 {config.obs.replay_buffer_seconds:g} 秒）",
        "游戏数据　" + ("已安装，" + activity[gsi_activity(data)] if gsi == "correct"
                       else "请在「设置」中安装 CS2 GSI，然后重启游戏"),
        "", "录像与存储",
        f"高光目录　{config.output.output_dir}",
        f"待处理 {data.get('pending_clips', '—')} 段　自动重试 {data.get('archive_errors', 0)} 段",
    ]
    if coverage:
        lines.append(f"最近回放　{coverage:g} 秒" + ("，请检查缓存内存上限" if coverage < config.obs.replay_buffer_seconds else ""))
    if settings.overwrite or (settings.filename_format and "%" not in settings.filename_format):
        lines.append("请在 OBS 中使用含日期和时间的文件名，避免覆盖旧录像。")
    if config.obs.capture_only:
        lines.append("仅在 OBS 所在电脑上保存。")
    elif "Media tools" in checks:
        lines.append("已选择保留完整回放。")
    else:
        for name in ("FFmpeg", "FFprobe"):
            result = checks[name]
            state = ("未找到或无法使用" if result in {"missing", "unavailable"} else
                     "已找到，退出 CS2 后可检查版本" if "deferred" in result else "可用")
            lines.append(f"{name}　{state}")
        if "Fallback" in checks:
            lines.append("工具不可用时将保留完整回放。")
    return Report(obs, gsi, daemon.state, checks, "\n".join(lines))
