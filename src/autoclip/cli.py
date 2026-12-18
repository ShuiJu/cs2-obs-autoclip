"""Configuration, diagnostics, simulation and service entry points."""

import argparse
import asyncio
import hmac
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import signal
import sys
from dataclasses import replace
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from .clipper import resolve_media_tools
from .config import AppConfig, ConfigError, ensure_auth_token, generate_auth_token, load_config, write_config
from .obs_config_reader import read_obs_config
from .obs_ws import ObsClient, ObsError
from .service import AutoClipService
from .steam_locator import find_cs2_cfg_dir, install_gsi, read_installed_token
from .win32_tuning import tune_process

_DEFAULT_FFMPEG_SEARCH_DIRS: tuple[Path, ...] = (
    Path("C:/ffmpeg/bin"),
    Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ffmpeg" / "bin",
) if sys.platform == "win32" else ()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autoclip", description="CS2 GSI → OBS Replay Buffer highlights")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init-config", help="create local config from OBS settings and defaults")
    init.add_argument("--force", action="store_true", help="replace an existing config")
    init.add_argument("--ffmpeg-dir", type=Path, help="directory containing ffmpeg and ffprobe")
    install = commands.add_parser("install-gsi", help="install the AutoClip GSI config into CS2")
    install.add_argument("--cs2-cfg-dir", type=Path, help="override Steam discovery")
    status = commands.add_parser("status", help="check local setup and OBS availability")
    probe = commands.add_parser("probe-obs", help="verify the OBS WebSocket protocol and replay buffer")
    probe.add_argument("--trigger-save", action="store_true", help="save one real replay in OBS")
    sim = commands.add_parser("simulate", help="send a warmup 5K and a live 4K to a running AutoClip service")
    sim.add_argument("--port", type=int, help="override the configured GSI port (default: 43120)")
    run = commands.add_parser("run", help="start AutoClip daemon")
    run.add_argument("--log-file", type=Path, help="write rotating daemon logs to file")
    gui = commands.add_parser("gui", help="open the Windows dashboard")
    default_config = Path("config.toml")
    if getattr(sys, "frozen", False):
        app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        default_config = app_data / "CS2-OBS-AutoClip" / "config.toml"
    for subparser in (init, install, status, probe, sim, run, gui):
        subparser.add_argument("--config", type=Path, default=default_config)
    return parser


def _find_media(name: str, directory: Path | None) -> str:
    if directory is None and (exe := shutil.which(name)):
        return exe
    roots = _DEFAULT_FFMPEG_SEARCH_DIRS if directory is None else (directory,)
    for root in roots:
        for basename in (f"{name}.exe", name):
            if (path := root / basename).is_file():
                return str(path.resolve())
    if directory is not None:
        raise ConfigError(f"{name} was not found in {directory}")
    return ""


def _init_config(args: argparse.Namespace) -> None:
    path = args.config
    if path.exists() and not args.force:
        raise ConfigError(f"{path} already exists; use --force to replace it")
    # Keep an existing token when refreshing discovery, so the installed GSI file still works.
    token = "auto"
    if path.is_file():
        try:
            token = load_config(path).gsi.auth_token
        except (ValueError, OSError):
            pass
    settings = read_obs_config()
    defaults = AppConfig()
    obs = replace(defaults.obs, port=settings.server_port or defaults.obs.port,
                  password=settings.server_password or "",
                  replay_buffer_seconds=settings.replay_buffer_seconds or defaults.obs.replay_buffer_seconds)
    output = replace(defaults.output,
                     output_dir=settings.recording_path / "CS2_Highlights" if settings.recording_path else defaults.output.output_dir,
                     ffmpeg_path=_find_media("ffmpeg", args.ffmpeg_dir),
                     ffprobe_path=_find_media("ffprobe", args.ffmpeg_dir))
    config = replace(defaults, gsi=replace(defaults.gsi, auth_token=generate_auth_token() if token == "auto" else token),
                     obs=obs, output=output)
    write_config(path, config)
    print(f"Created {path}. Next: install-gsi, then status.")
    if settings.server_enabled is False:
        print("OBS WebSocket is disabled. Enable it in OBS → Tools → WebSocket Server Settings.")
    if settings.replay_buffer_seconds is not None and settings.replay_buffer_seconds != 180:
        print(f"OBS replay buffer is {settings.replay_buffer_seconds:g}s. Set it to 180s in OBS and update config.toml.")


def _report_tuning(config: AppConfig, *, apply: bool) -> None:
    report = tune_process(config.system, apply=apply)
    for label, action in (("BelowNormal", report.priority), ("E-core affinity", report.affinity),
                          ("EcoQoS", report.eco_qos)):
        line = f"{label}: {action.status} ({action.detail})"
        if apply:
            logging.info("%s", line)
        elif sys.stdout is not None:
            print(line)


async def _status(config: AppConfig) -> int:
    print(f"Python: {sys.version.split()[0]} ({sys.executable})")
    _report_tuning(config, apply=False)
    cfg_dir = find_cs2_cfg_dir()
    installed = read_installed_token(cfg_dir) if cfg_dir is not None else None
    if cfg_dir is None:
        print("CS2 GSI: Steam install not found; use install-gsi --cs2-cfg-dir.")
    elif installed is None:
        print(f"CS2 GSI: AutoClip config or token missing in {cfg_dir}; run install-gsi.")
    else:
        same = config.gsi.auth_token != "auto" and hmac.compare_digest(
            installed.encode("utf-8"), config.gsi.auth_token.encode("utf-8"),
        )
        print(f"CS2 GSI: {cfg_dir}; token {'matches' if same else 'mismatch (rerun install-gsi)'}")
    print(f"Clip output: {config.output.output_dir} ({config.output.trim_mode})")
    if config.output.trim_mode == "none":
        print("FFmpeg/FFprobe: not required in trim_mode = none.")
    else:
        ffmpeg, ffprobe = resolve_media_tools(config.output)
        print(f"FFmpeg: {ffmpeg or 'not found'}; FFprobe: {ffprobe or 'not found'}")
        if not (ffmpeg and ffprobe):
            print("Clips will be archived untrimmed. Set ffmpeg_path and ffprobe_path to enable trimming.")
    try:
        async with ClientSession(timeout=ClientTimeout(total=1.5)) as session:
            async with session.get(f"http://{config.gsi.host}:{config.gsi.port}/healthz") as resp:
                daemon_up = resp.status == 200
    except (ClientError, OSError, TimeoutError):
        daemon_up = False
    print(f"AutoClip daemon ({config.gsi.host}:{config.gsi.port}): {'running' if daemon_up else 'stopped'}")
    settings = read_obs_config()
    if settings.replay_buffer_seconds is not None:
        print(f"OBS profile replay length: {settings.replay_buffer_seconds:g}s; AutoClip: {config.obs.replay_buffer_seconds:g}s")
        if settings.replay_buffer_seconds != config.obs.replay_buffer_seconds:
            print("Replay length mismatch; use the same setting in OBS and AutoClip (recommended: 180s).")
    if settings.recording_path:
        print(f"OBS recording path: {settings.recording_path}")
    if settings.server_enabled is False:
        print("OBS WebSocket: disabled in OBS Tools → WebSocket Server Settings.")
        return 1
    try:
        return await _probe(config, trigger_save=False, auto_start=False)
    except (ObsError, OSError, TimeoutError) as error:
        print(f"OBS WebSocket: {error}. Open OBS, enable WebSocket, and check its port/password.")
        return 1


async def _probe(config: AppConfig, *, trigger_save: bool, auto_start: bool) -> int:
    obs_config = config.obs if auto_start else replace(config.obs, auto_start_replay_buffer=False)
    async with ObsClient(obs_config) as client:
        version = await client.request("GetVersion")
        status = await client.request("GetReplayBufferStatus")
        print(f"OBS {version.get('obsVersion', '?')}; WebSocket {version.get('obsWebSocketVersion', '?')}")
        print("Replay Buffer: active" if status.get("outputActive") else
              "Replay Buffer: inactive; enable it in OBS → Settings → Output, then start it.")
        if trigger_save:
            print(f"savedReplayPath: {await client.save_replay_buffer()}")
    return 0


async def _simulate(config: AppConfig, port: int | None) -> None:
    if config.gsi.auth_token == "auto":
        raise ConfigError("Generate a token with init-config or install-gsi before simulating")
    port = config.gsi.port if port is None else port
    if not 1 <= port <= 65535:
        raise ConfigError("Simulation port must be in 1..65535")
    url = f"http://{config.gsi.host}:{port}/gsi"
    # The over packet follows a view switch; the new observed player's stats must not count.
    async with ClientSession(timeout=ClientTimeout(total=5)) as session:
        for map_phase, phase, completed, player, kills, headshots in (
            ("warmup", "live", 0, "self", 5, 2), ("warmup", "over", 0, "self", 5, 2),
            ("live", "freezetime", 0, "self", 0, 0), ("live", "live", 0, "self", 0, 0),
            ("live", "live", 0, "self", 1, 0), ("live", "live", 0, "self", 2, 1),
            ("live", "live", 0, "self", 3, 1), ("live", "live", 0, "self", 4, 2),
            ("live", "over", 1, "observer-target", 5, 5),
        ):
            body = {"auth": {"token": config.gsi.auth_token}, "provider": {"steamid": "self"},
                    "map": {"name": "de_mirage", "mode": "competitive", "phase": map_phase, "round": completed},
                    "round": {"phase": phase}, "player": {"steamid": player, "state": {
                        "round_kills": kills, "round_killhs": headshots}}}
            async with session.post(url, json=body) as response:
                response.raise_for_status()
    print("Sent a warmup 5K and a live 4K/2HS with a spectator transition. "
          "With default rules, expect only the 4K replay; check the AutoClip log and output directory.")


async def _run(config: AppConfig) -> None:
    _report_tuning(config, apply=True)
    if config.output.trim_mode != "none" and not all(resolve_media_tools(config.output)):
        logging.warning("FFmpeg or FFprobe not found: saving complete untrimmed replays")
    service = AutoClipService(config)
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    # asyncio.run handles Ctrl+C; install SIGTERM handling separately on both loop types.
    previous = signal.getsignal(signal.SIGTERM)
    try:
        loop.add_signal_handler(signal.SIGTERM, stopped.set)
    except NotImplementedError:
        signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(stopped.set))
        loop_handler = False
    else:
        loop_handler = True
    try:
        port = await service.start()
        logging.info("Listening for GSI on http://%s:%d/gsi", config.gsi.host, port)
        stop_tasks = (asyncio.create_task(stopped.wait()),
                      asyncio.create_task(service.shutdown_requested.wait()))
        try:
            await asyncio.wait(stop_tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in stop_tasks:
                task.cancel()
            await asyncio.gather(*stop_tasks, return_exceptions=True)
    finally:
        try:
            await service.stop()
        finally:
            if loop_handler:
                loop.remove_signal_handler(signal.SIGTERM)
            signal.signal(signal.SIGTERM, previous)


def _configure_logging(log_file: Path | None) -> list[logging.Handler]:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"))
    if not handlers:
        handlers.append(logging.NullHandler())
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    return handlers


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    frozen = getattr(sys, "frozen", False)
    added_handlers = []
    try:
        if frozen:
            args.config = args.config.resolve()
            if args.command in {"gui", "init-config"}:
                args.config.parent.mkdir(parents=True, exist_ok=True)
            os.chdir(args.config.parent)
        added_handlers = _configure_logging(getattr(args, "log_file", None))
        if args.command == "init-config":
            _init_config(args)
            return 0
        if args.command == "gui":
            from .gui import run_gui
            if frozen and not args.config.exists():
                _init_config(argparse.Namespace(config=args.config, force=False, ffmpeg_dir=None))
            return run_gui(args.config)
        config = load_config(args.config)
        if args.command == "install-gsi":
            directory = args.cs2_cfg_dir or find_cs2_cfg_dir()
            if directory is None:
                raise ConfigError("CS2 not found; pass --cs2-cfg-dir pointing to game/csgo/cfg")
            if not directory.is_dir():
                raise ConfigError(f"CS2 cfg directory does not exist: {directory}")
            config = ensure_auth_token(args.config, config)
            print(f"Installed {install_gsi(directory, config.gsi)}. Restart CS2 to load it.")
        elif args.command == "status":
            return asyncio.run(_status(config))
        elif args.command == "probe-obs":
            return asyncio.run(_probe(config, trigger_save=args.trigger_save, auto_start=args.trigger_save))
        elif args.command == "simulate":
            asyncio.run(_simulate(config, args.port))
        elif args.command == "run":
            asyncio.run(_run(config))
    except KeyboardInterrupt:
        return 130
    except (ClientError, ObsError, ValueError, OSError) as error:
        if frozen and args.command == "gui":
            from tkinter import messagebox
            messagebox.showerror("CS2 高光自动回放", str(error))
        elif sys.stderr is not None:
            print(f"AutoClip: {error}", file=sys.stderr)
        else:
            logging.error("AutoClip: %s", error)
        return 1
    finally:
        root = logging.getLogger()
        for handler in added_handlers:
            root.removeHandler(handler)
            handler.close()
    return 0
