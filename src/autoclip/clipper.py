"""Archive OBS replays, optionally losslessly trimming a known time window."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import math
import os
import re
import shutil
import stat
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, ParamSpec, TypeVar

from .config import AppConfig, OutputConfig
from .state_machine import RoundContext, matching_reasons

if os.name == "nt":
    import _winapi

log = logging.getLogger(__name__)
_MIN_TRIM_BYTES = 64 * 1024
_TAG_ORDER = ("ACE", "KNIFE", "ZEUS")
_P = ParamSpec("_P")
_T = TypeVar("_T")


_DEFAULT_FFMPEG_SEARCH_DIRS = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Microsoft/WinGet/Links",
    Path(os.environ.get("SystemDrive", "C:") + "/ffmpeg/bin"),
    Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ffmpeg/bin",
) if os.name == "nt" else ()


def _resolve_tool(configured: str, name: str) -> str | None:
    if configured:
        command = os.path.expanduser(os.path.expandvars(configured))
        if found := shutil.which(command):
            return os.path.abspath(found)
    if found := shutil.which(name):
        return os.path.abspath(found)
    for directory in _DEFAULT_FFMPEG_SEARCH_DIRS:
        candidate = directory / f"{name}.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_media_tools(output: OutputConfig) -> tuple[str | None, str | None]:
    """Prefer configured tools, rediscover missing executables after a move."""
    if output.trim_mode == "none":
        return None, None
    return _resolve_tool(output.ffmpeg_path, "ffmpeg"), _resolve_tool(output.ffprobe_path, "ffprobe")


@dataclass(frozen=True, slots=True)
class TrimWindow:
    start: float
    end: float
    mode: str


def compute_trim_window(
    duration: float,
    ctx: RoundContext,
    saved_at: float,
    mode: str,
    *,
    pre_kill_lead_sec: float = 5.0,
    post_kill_tail_sec: float = 3.5,
) -> TrimWindow | None:
    """Translate the monotonic event times onto the replay's media timeline."""
    if mode not in {"kills_window", "full_round"} or not (
        math.isfinite(duration) and duration > 0 and math.isfinite(saved_at)
    ):
        return None

    def offset(at: float) -> float:
        return duration - (saved_at - at)

    kills = ctx.kill_timestamps
    kill_span = None
    if kills and all(map(math.isfinite, kills)):
        first, last = min(kills), max(kills)
        if offset(first) < 0 or last > saved_at:
            return None
        kill_span = first, last
    kills_usable = kill_span is not None and not ctx.timing_uncertain

    live_start = ctx.round_started_at
    # A recorded live transition is independent of the quality of kill timing.
    if (
        (mode == "full_round" or not kills_usable)
        and live_start is not None
        and math.isfinite(live_start)
        and live_start <= saved_at
        and (kill_span is None or live_start <= kill_span[0])
    ):
        start, end = max(0.0, offset(live_start) - 1.0), duration
        mode = "full_round"
    elif kill_span is not None and kills_usable:
        if not (
            math.isfinite(pre_kill_lead_sec) and pre_kill_lead_sec >= 0
            and math.isfinite(post_kill_tail_sec) and post_kill_tail_sec >= 0
        ):
            return None
        start = max(0.0, offset(kill_span[0]) - pre_kill_lead_sec)
        end = min(duration, offset(kill_span[1]) + post_kill_tail_sec)
        mode = "kills_window"
    else:
        return None

    length = end - start
    return TrimWindow(start, end, mode) if 3.0 <= length < 0.95 * duration else None


async def _settle(task: asyncio.Task[_T]) -> _T:
    """Wait for an operation already in flight, even if cancellation is repeated."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


async def _finish(task: asyncio.Task[_T]) -> _T:
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(OSError):
            await _settle(task)
        raise


async def _disk(operation: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs) -> _T:
    # A thread cannot be interrupted. Keep the lock and don't clean up its
    # temp path until it has stopped writing (or finished the atomic commit).
    return await _finish(asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs)))


def _kill(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        process.kill()


async def _run_media(*args: str, timeout: float) -> tuple[int, bytes, bytes]:
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        creationflags=_winapi.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ))
    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        # Cancellation may arrive after the OS starts the process but before
        # create_subprocess_exec returns it. Reap it even in that case.
        with suppress(OSError):
            process = await _settle(spawn)
            _kill(process)
            await _settle(asyncio.create_task(process.communicate()))
        raise

    communicate = asyncio.create_task(process.communicate())
    try:
        done, _ = await asyncio.wait({communicate}, timeout=timeout)
    except asyncio.CancelledError:
        _kill(process)
        with suppress(OSError):
            await _settle(communicate)
        raise
    if not done:
        _kill(process)
        with suppress(OSError):
            await _finish(communicate)
        raise TimeoutError(f"{Path(args[0]).name} timed out after {timeout:g}s")
    stdout, stderr = communicate.result()
    assert process.returncode is not None
    return process.returncode, stdout, stderr


def _check_ready(replay: Path) -> None:
    if os.name == "nt":
        # Refuse an outstanding writer even if it allows other readers. Ask
        # for DELETE as well: a handle that denies it would block the archive.
        handle = _winapi.CreateFile(
            str(replay), _winapi.GENERIC_READ | 0x00010000,  # DELETE
            0x00000001, 0, _winapi.OPEN_EXISTING, 0, 0,  # FILE_SHARE_READ
        )
        _winapi.CloseHandle(handle)
    with replay.open("rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Not a regular replay file: {replay}")
        if not info.st_size:
            raise BlockingIOError(errno.EAGAIN, "Replay file is empty", replay)


async def _wait_ready(replay: Path) -> None:
    for attempt in range(10):
        try:
            await _disk(_check_ready, replay)
            return
        except OSError as exc:
            if attempt == 9 or not (
                isinstance(exc, (FileNotFoundError, PermissionError, BlockingIOError))
                or getattr(exc, "winerror", None) in (32, 33)  # sharing/lock violation
            ):
                raise
            await asyncio.sleep(0.15)


def _file_stem(ctx: RoundContext, now: datetime) -> str:
    map_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", ctx.map_name.removeprefix("de_"))
    map_name = map_name[:96].strip("_-") or "unknown"
    tags = "".join(f"_{tag}" for tag in _TAG_ORDER if tag in ctx.special_tags)
    return f"{now:%Y%m%d_%H%M%S}_{map_name}_R{ctx.round_num:02d}_{ctx.own_kills}K_{ctx.own_hs_kills}HS{tags}"


def _available_paths(output_dir: Path, stem: str, suffix: str) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    index = 0
    while True:
        discriminator = f"_{index}" if index else ""
        target = output_dir / f"{stem}{discriminator}{suffix}"
        temp = target.with_name(f".tmp_{target.name}")
        if not os.path.lexists(target) and not os.path.lexists(temp):
            return target, temp
        index += 1


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not remove %s: %s", path, exc)


def _append_metadata(
    target: Path, ctx: RoundContext, saved_at: float, saved_at_wall: datetime,
    window: TrimWindow | None, rules,
) -> None:
    record = {
        "filename": target.name,
        "saved_at": saved_at,
        "saved_at_iso": saved_at_wall.strftime("%Y-%m-%d %H:%M:%S"),
        "trigger_reason": ctx.trigger_reason,
        "rule_reasons": matching_reasons(ctx, rules),
        "map_name": ctx.map_name,
        "map_mode": ctx.map_mode,
        "round_num": ctx.round_num,
        "own_kills": ctx.own_kills,
        "own_hs_kills": ctx.own_hs_kills,
        "kill_timestamps": ctx.kill_timestamps,
        "kill_weapons": ctx.kill_weapons,
        "special_tags": [tag for tag in _TAG_ORDER if tag in ctx.special_tags],
        "trim_mode": window.mode if window else "none",
        "trim_start_sec": window.start if window else None,
        "trim_end_sec": window.end if window else None,
    }
    try:
        with target.with_name("highlights.jsonl").open("a", encoding="utf-8") as metadata:
            metadata.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("Archived %s but could not append highlight metadata: %s", target, exc)


class _UseRaw(Exception):
    """Trimming did not produce a safe, publishable highlight."""


class Clipper:
    """One serialized worker; collision checks and publication share the lock."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._lock = asyncio.Lock()

    async def process(
        self, replay: Path, ctx: RoundContext, saved_at: float, *,
        saved_at_wall: datetime | None = None,
    ) -> Path:
        now = saved_at_wall if saved_at_wall is not None else datetime.now()
        output = self.config.output
        async with self._lock:
            await _wait_ready(replay)
            suffix = replay.suffix if re.fullmatch(r"\.[a-zA-Z0-9]{1,12}", replay.suffix) else ""
            target, temp = await _disk(_available_paths, output.output_dir, _file_stem(ctx, now), suffix)

            def publish(source: Path, window: TrimWindow | None, *, remove_replay: bool) -> None:
                os.replace(source, target)
                if remove_replay:
                    _unlink(replay)
                if output.write_metadata_jsonl:
                    _append_metadata(target, ctx, saved_at, now, window, self.config.rules)

            def move_replay() -> bool:
                try:
                    publish(replay, None, remove_replay=False)
                except OSError as exc:
                    if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17:
                        return False  # target is on another volume
                    raise
                return True

            try:
                if output.trim_mode != "none":
                    try:
                        window = await self._trim(replay, temp, ctx, saved_at)
                        await _disk(publish, temp, window, remove_replay=output.delete_raw_replay_after_trim)
                    except (_UseRaw, OSError) as exc:
                        log.warning("Archiving untrimmed replay %s: %s", replay, exc)
                    else:
                        return target
                if not await _disk(move_replay):
                    await _disk(shutil.copyfile, replay, temp)
                    await _disk(publish, temp, None, remove_replay=True)
                return target
            finally:
                await _disk(_unlink, temp)

    async def _trim(self, replay: Path, temp: Path, ctx: RoundContext, saved_at: float) -> TrimWindow:
        output, timing = self.config.output, self.config.timing
        ffmpeg, ffprobe = await _disk(resolve_media_tools, output)
        if not ffmpeg or not ffprobe:
            missing = ", ".join(name for name, tool in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not tool)
            raise _UseRaw(f"missing media tools: {missing}")

        # Absolute paths also prevent a leading '-' in a relative name from
        # being parsed as a tool option.
        source = os.path.abspath(replay)
        rc, stdout, stderr = await _run_media(
            ffprobe, "-v", "error", "-show_entries", "format=duration", "-of",
            "default=noprint_wrappers=1:nokey=1", source, timeout=15,
        )
        if rc:
            raise _UseRaw(f"ffprobe exited {rc}: {stderr.decode(errors='replace').strip()}")
        try:
            duration = float(stdout)
        except ValueError as exc:
            raise _UseRaw(f"ffprobe did not report a numeric format duration: {stdout!r}") from exc
        if not math.isfinite(duration) or duration <= 0:
            raise _UseRaw(f"ffprobe reported an invalid format duration: {duration}")

        window = compute_trim_window(
            duration, ctx, saved_at, output.trim_mode,
            pre_kill_lead_sec=timing.pre_kill_lead_sec, post_kill_tail_sec=timing.post_kill_tail_sec,
        )
        if window is None:
            raise _UseRaw(f"no safe {output.trim_mode} window for the {duration:g}s replay")
        if window.mode != output.trim_mode:
            log.info("Using %s for %s: %s timing is unavailable", window.mode, replay, output.trim_mode)

        flags = ("-movflags", "+faststart") if temp.suffix.lower() == ".mp4" else ()
        rc, _, stderr = await _run_media(
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-n",
            "-ss", f"{window.start:.6f}", "-to", f"{window.end:.6f}", "-i", source,
            "-map", "0", "-c", "copy", *flags, os.path.abspath(temp), timeout=120,
        )
        if rc:
            raise _UseRaw(f"ffmpeg exited {rc}: {stderr.decode(errors='replace').strip()}")
        size = (await _disk(temp.stat)).st_size
        if size <= _MIN_TRIM_BYTES:
            raise _UseRaw(f"ffmpeg output is too small ({size} bytes)")
        return window
