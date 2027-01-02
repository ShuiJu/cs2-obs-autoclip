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
import tempfile
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, ParamSpec, TypeVar

from .config import AppConfig, OutputConfig
from .cs2_detector import ProcessDetector, ProcessState, default_process_detector
from .instance_lock import InstanceLock
from .pending_store import PendingClip, PendingStore, ReplayIdentity, _sync_directory
from .replay_files import delete_verified, move_new, pinned, save_time_ns, stamp_replay
from .state_machine import RoundContext, action_end, approach_lead

if os.name == "nt":
    import _winapi

log = logging.getLogger(__name__)
_MIN_TRIM_BYTES = 64 * 1024
_TAG_ORDER = ("5K", "ACE", "KNIFE", "ZEUS", "AWP", "UTILITY_USED")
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
    return _resolve_tool(output.ffmpeg_path, "ffmpeg"), _resolve_tool(output.ffprobe_path, "ffprobe")


@dataclass(frozen=True, slots=True)
class TrimWindow:
    start: float
    end: float
    mode: str


@dataclass(slots=True)
class _Media:
    duration: float | None = None
    requested: TrimWindow | None = None
    achieved: float | None = None
    partial: bool = False
    fallback: str | None = None


def compute_trim_window(
    duration: float,
    ctx: RoundContext,
    saved_at: float,
    mode: str,
    *,
    pre_kill_lead_sec: float = 5.0,
    post_kill_tail_sec: float = 3.5,
    post_round_tail_sec: float = 2.5,
    _media: _Media | None = None,
) -> TrimWindow | None:
    """Translate the monotonic event times onto the replay's media timeline."""
    if mode not in {"kills_window", "full_round", "smart"} or not (
        math.isfinite(duration) and duration > 0 and math.isfinite(saved_at)
    ):
        return None

    def offset(at: float) -> float:
        return duration - (saved_at - at)

    media = _media if _media is not None else _Media()
    media.duration = duration
    media.partial = ctx.trigger_reason == "buffer_overflow"
    if ctx.observations:
        first_obs = ctx.observations[0]
        media.partial |= (offset(first_obs.observed_at) < 0 or ctx.observations[-1].observed_at > saved_at
                          or (first_obs.since is not None and first_obs.timing_confidence == "interval"
                              and offset(first_obs.since) < 0))
    smart = mode == "smart"
    kills = ctx.kill_timestamps
    kill_span = None
    if kills and all(map(math.isfinite, kills)):
        first, last = min(kills), max(kills)
        kill_span = first, last
        if offset(first) < 0 or last > saved_at:
            media.partial = True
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
        media.partial |= offset(live_start) < 0
        start, end = offset(live_start) - 1.0, duration
        if smart and ctx.death_at is not None and ctx.observations:
            last_action = action_end(ctx, mode, post_kill_tail_sec, post_round_tail_sec)
            if last_action is not None:
                end = offset(last_action)
        mode = "full_round"
    elif kill_span is not None and kills_usable:
        if not (
            math.isfinite(pre_kill_lead_sec) and pre_kill_lead_sec >= 0
            and math.isfinite(post_kill_tail_sec) and post_kill_tail_sec >= 0
        ):
            return None
        mode = "smart" if smart else "kills_window"
        start = offset(kill_span[0]) - approach_lead(ctx, mode, pre_kill_lead_sec)
        desired_end = action_end(ctx, mode, post_kill_tail_sec, post_round_tail_sec)
        assert desired_end is not None
        end = offset(desired_end)
    else:
        return None

    media.requested = TrimWindow(start, end, mode)
    if (smart and media.partial) or (kill_span and (offset(kill_span[0]) < 0 or kill_span[1] > saved_at)):
        return None
    start, end = max(0.0, start), min(duration, end)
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


class MediaBlocked(RuntimeError):
    """The caller should defer this operation until CS2 exits."""


async def _require_exit(detector: ProcessDetector) -> None:
    state = await asyncio.to_thread(detector.is_running)
    if state is ProcessState.RUNNING or state is True:
        raise MediaBlocked("CS2 正在运行，请退出游戏后再试。")
    if state is not ProcessState.ABSENT and state is not False:
        raise MediaBlocked("暂时无法确认 CS2 已退出，请稍后再试。")


async def _run_media(*args: str, timeout: float, detector: ProcessDetector) -> tuple[int, bytes, bytes]:
    await _require_exit(detector)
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
        deadline = asyncio.get_running_loop().time() + timeout
        # Watch only a live media child. A game relaunch interrupts even a
        # long encode and leaves the input untouched.
        while not communicate.done():
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                raise TimeoutError(f"{Path(args[0]).name} timed out after {timeout:g}s")
            done, _ = await asyncio.wait({communicate}, timeout=min(0.25, left))
            if not done:
                await _require_exit(detector)
    except BaseException:
        _kill(process)
        with suppress(OSError):
            await _settle(communicate)
        raise
    stdout, stderr = communicate.result()
    assert process.returncode is not None
    return process.returncode, stdout, stderr


def _check_ready(replay: Path) -> None:
    if os.name == "nt":
        # Refuse outstanding writers. Release immediately after this check.
        handle = _winapi.CreateFile(
            str(replay), _winapi.GENERIC_READ,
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
    raw = ctx.map_name.replace("\\", "/").rsplit("/", 1)[-1]
    map_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw.removeprefix("de_").removeprefix("cs_"))
    map_name = map_name[:48].strip("_-") or "unknown"
    tags = "".join(f"_{tag}" for tag in ("KNIFE", "ZEUS", "AWP") if tag in ctx.special_tags)
    hs = f"_{ctx.own_hs_kills}HS" if ctx.own_hs_kills else ""
    return f"{now:%Y%m%d_%H%M%S}_{map_name}_R{ctx.round_num:02d}_{ctx.own_kills}K{hs}{tags}"


def published(job: PendingClip) -> bool:
    """Recover a commit interrupted after publication and before queue removal."""
    if job.target is None or job.target_identity is None:
        return False
    try:
        return ReplayIdentity.read(job.target) == job.target_identity
    except (OSError, ValueError):
        return False


def _publish(job: PendingClip, store: PendingStore | None, temp: Path,
             identity: ReplayIdentity, stem: str) -> Path:
    # Persist the intended name and file object before committing. An unrelated
    # winner of a name race will have a different identity, including on restart.
    assert job.identity is not None
    # The durable publication checkpoint includes mtime. Stamp the validated
    # private file before recording that identity, never the OBS source.
    identity.verify(temp)
    stamp_replay(temp, save_time_ns(job.saved_at_wall))
    # Only the timestamp may change. Do not adopt a substituted file's identity.
    identity = replace(identity, mtime_ns=temp.lstat().st_mtime_ns)
    output_dir = temp.parent.parent
    index = 0
    while True:
        discriminator = f"_{index}" if index else ""
        target = output_dir / f"{stem}{discriminator}{temp.suffix}"
        index += 1
        if os.path.lexists(target):
            continue
        job.target, job.target_identity = target, identity
        if store is not None:
            store.add(job)
        job.identity.verify(job.source)
        identity.verify(temp)
        try:
            move_new(temp, target)
        except FileExistsError:
            continue
        except OSError as error:
            if temp.stem == "trim" and temp.exists():
                raise MediaError(str(error)) from error
            raise
        identity.verify(target)
        _sync_directory(output_dir)
        return target


@contextmanager
def metadata_writer(index: Path):
    """Serialize daemon appends and GUI rewrites only during commit."""
    lock = InstanceLock(index, None)
    deadline = time.monotonic() + 3
    while True:
        try:
            lock.acquire()
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        yield
    finally:
        lock.close()


def _append_metadata(target: Path, job: PendingClip, window: TrimWindow | None, media: _Media) -> None:
    ctx = job.context
    achieved = media.achieved if window else media.duration
    offsets = []
    if media.duration is not None and achieved is not None:
        # Stream-copy can include frames before the requested keyframe. Anchor
        # offsets at the requested end using the measured published duration.
        origin = (window.end - achieved) if window else 0.0
        for stamp in ctx.kill_timestamps:
            offset = media.duration - (job.saved_at - stamp) - origin
            if 0 <= offset <= achieved:
                offsets.append(round(offset, 3))
    evidence = [{
        "since_submit_sec": round(obs.observed_at - job.saved_at, 3),
        "interval_start_from_submit_sec": round(obs.since - job.saved_at, 3) if obs.since is not None else None,
        "kills": obs.kills, "headshots": obs.headshots, "weapon_candidate": obs.weapon,
        "weapon_confidence": obs.weapon_confidence, "timing_confidence": obs.timing_confidence,
    } for obs in ctx.observations]
    requested = media.requested
    record = {
        "clip_id": job.record_id,
        "filename": target.name,
        "saved_at_iso": datetime.fromisoformat(job.saved_at_wall).astimezone().isoformat(),
        "trigger_reason": ctx.trigger_reason,
        "scheduling_reason": ctx.trigger_reason,
        "rule_reasons": ctx.rule_reasons,
        "rule_evidence": {reason: ("inferred" if reason in {"knife", "zeus", "awp_multi_kill", "post_death_kill"}
                                   else "observed") for reason in ctx.rule_reasons},
        "capture_confidence": "local" if job.owned else ("shared" if job.generation else "unknown"),
        "map_name": ctx.map_name,
        "map_mode": ctx.map_mode,
        "round_num": ctx.round_num,
        "round_outcome": ctx.round_outcome or None,
        "own_kills": ctx.own_kills,
        "own_hs_kills": ctx.own_hs_kills,
        "kill_offsets_sec": offsets,
        "compacted": False,
        "kill_observations": evidence,
        "kill_weapons": ctx.kill_weapons,
        "special_tags": [tag for tag in _TAG_ORDER if tag in ctx.special_tags],
        "ace_inferred": "ACE" in ctx.special_tags,
        "best_headshot_streak": ctx.best_headshot_streak,
        "fast_double_upper_bound_sec": ctx.best_double_sec,
        "fast_triple_upper_bound_sec": ctx.best_triple_sec,
        "awp_kills_inferred": ctx.awp_kills,
        "post_death_kills": ctx.post_death_kills,
        "timing_uncertain": ctx.timing_uncertain,
        "partial_recording": media.partial or ctx.trigger_reason == "buffer_overflow",
        "original_duration_sec": media.duration,
        "requested_duration_sec": requested.end - requested.start if requested else None,
        "achieved_duration_sec": achieved,
        "fallback_reason": media.fallback,
        "trim_mode": window.mode if window else "none",
        "trim_start_sec": window.start if window else None,
        "trim_end_sec": window.end if window else None,
    }
    try:
        index = target.with_name("highlights.jsonl")
        with metadata_writer(index), index.open("a", encoding="utf-8") as metadata:
            metadata.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("Archived %s but could not append highlight metadata: %s", target, exc)


class MediaError(Exception):
    """Trimming did not produce a safe, publishable highlight."""


class Clipper:
    """One serialized worker; collision checks and publication share the lock."""

    def __init__(self, config: AppConfig, *, detector: ProcessDetector | None = None) -> None:
        self.config = config
        self.detector = detector or default_process_detector(config.system.cs2_process_name)
        self.last_duration: float | None = None
        self._lock = asyncio.Lock()

    async def process(
        self, replay: Path, ctx: RoundContext, saved_at: float, *,
        saved_at_wall: datetime | None = None,
    ) -> Path:
        now = saved_at_wall if saved_at_wall is not None else datetime.now()
        # A path alone is not sufficient evidence for cleanup.
        return await self.archive(PendingClip(PendingStore.new_id(), replay, saved_at, now.isoformat(), ctx))

    async def archive(self, job: PendingClip, store: PendingStore | None = None) -> Path:
        output = self.config.output
        replay, ctx = job.source, job.context
        now = datetime.fromisoformat(job.saved_at_wall)
        stem = _file_stem(ctx, now)
        async with self._lock:
            await _wait_ready(replay)
            if job.identity is None:
                if job.owned or job.generation is not None:
                    raise ValueError("Missing capture identity")
                job.identity = await _disk(ReplayIdentity.read, replay)
            else:
                await _disk(job.identity.verify, replay)
            suffix = replay.suffix if re.fullmatch(r"\.[a-zA-Z0-9]{1,12}", replay.suffix) else ""
            await _disk(output.output_dir.mkdir, parents=True, exist_ok=True)
            # FFmpeg requires a nonexistent output for -n. A private directory
            # reserves a unique name for both it and the fallback copy.
            scratch = None

            def reserve() -> None:
                nonlocal scratch
                scratch = Path(tempfile.mkdtemp(dir=output.output_dir, prefix=".tmp_"))

            window = None
            media = _Media()
            try:
                await _disk(reserve)
                assert scratch is not None
                if output.trim_mode != "none":
                    temp = scratch / f"trim{suffix}"
                    try:
                        try:
                            window, identity = await self._trim(replay, temp, ctx, job.saved_at, media)
                        except OSError as error:
                            raise MediaError(str(error)) from error
                        target = await _disk(_publish, job, store, temp, identity, stem)
                    except MediaError as exc:
                        media.fallback = str(exc)[:256]
                        window = None
                        log.warning("Archiving untrimmed replay %s: %s", replay, exc)
                if window is None:
                    temp = scratch / f"raw{suffix}"
                    await _disk(job.identity.verify, replay)
                    await _disk(shutil.copyfile, replay, temp)
                    identity = await _disk(ReplayIdentity.read, temp)
                    if identity.size != job.identity.size:
                        raise ValueError("Incomplete raw replay copy")
                    target = await _disk(_publish, job, store, temp, identity, stem)
                if output.write_metadata_jsonl:
                    await _disk(_append_metadata, target, job, window, media)
                if (window is not None and not media.partial and output.delete_raw_replay_after_trim
                        and job.owned and job.generation == job.record_id and self.config.obs.host == "127.0.0.1"):
                    assert job.target_identity is not None
                    await _disk(self._cleanup, job, target, job.target_identity)
                return target
            finally:
                if scratch is not None:
                    await _disk(shutil.rmtree, scratch)

    def _cleanup(self, job: PendingClip, target: Path, identity: ReplayIdentity) -> None:
        assert job.identity is not None
        with target.open("r+b") as stream:
            os.fsync(stream.fileno())
        # A lost or replaced output invalidates the commit. Leave the job
        # pending. A cleanup failure alone does not invalidate a good archive.
        with pinned(target, identity):
            try:
                delete_verified(job.source, job.identity)
            except (OSError, ValueError) as error:
                log.warning("Retaining raw replay %s: %s", job.source, error)

    async def _trim(self, replay: Path, temp: Path, ctx: RoundContext,
                    saved_at: float, media: _Media) -> tuple[TrimWindow, ReplayIdentity]:
        output, timing = self.config.output, self.config.timing
        ffmpeg, ffprobe = await _disk(resolve_media_tools, output)
        if not ffmpeg or not ffprobe:
            missing = ", ".join(name for name, tool in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not tool)
            raise MediaError(f"missing media tools: {missing}")

        source = os.path.abspath(replay)
        duration, tracks = await self.probe(ffprobe, replay)
        self.last_duration = duration

        window = compute_trim_window(
            duration, ctx, saved_at, output.trim_mode,
            pre_kill_lead_sec=timing.pre_kill_lead_sec, post_kill_tail_sec=timing.post_kill_tail_sec,
            post_round_tail_sec=timing.post_round_tail_sec, _media=media,
        )
        if window is None:
            raise MediaError(f"no safe {output.trim_mode} window for the {duration:g}s replay")
        if window.mode != output.trim_mode:
            log.info("Using %s for %s: %s timing is unavailable", window.mode, replay, output.trim_mode)

        flags = ("-movflags", "+faststart") if temp.suffix.lower() == ".mp4" else ()
        # A mid-GOP input seek copies earlier video packets with negative PTS.
        # Shift the entire mux together instead of relying on per-track edit
        # lists / discard flags that players interpret differently.
        rc, _, stderr = await self.run_media(
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-n",
            "-ss", f"{window.start:.6f}", "-to", f"{window.end:.6f}", "-i", source,
            "-map", "0", "-c", "copy", "-avoid_negative_ts", "make_zero", *flags, os.path.abspath(temp), timeout=120,
        )
        if rc or stderr.strip():
            raise MediaError(f"ffmpeg exited {rc}: {stderr.decode(errors='replace').strip()}")
        info = await _disk(temp.stat)
        size = info.st_size
        if size <= _MIN_TRIM_BYTES:
            raise MediaError(f"ffmpeg output is too small ({size} bytes)")
        identity = await _disk(ReplayIdentity.read, temp)
        media.achieved = await self.validate(ffprobe, temp, window.end - window.start, tracks, stream_copy=True)
        return window, identity

    async def run_media(self, *args: str, timeout: float) -> tuple[int, bytes, bytes]:
        return await _run_media(*args, timeout=timeout, detector=self.detector)

    async def probe(self, ffprobe: str, path: Path) -> tuple[float, int]:
        rc, stdout, stderr = await self.run_media(
            ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type",
            "-of", "json", os.path.abspath(path), timeout=15,
        )
        if rc or stderr.strip():
            raise MediaError(f"ffprobe exited {rc}: {stderr.decode(errors='replace').strip()}")
        try:
            data = json.loads(stdout)
            duration = float(data["format"]["duration"])
            kinds = [s["codec_type"] for s in data["streams"]]
            if not math.isfinite(duration) or duration <= 0 or "video" not in kinds:
                raise ValueError("invalid media")
            return duration, kinds.count("audio")
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise MediaError("ffprobe reported invalid format duration or streams") from error

    async def validate(self, ffprobe: str, temp: Path, expected: float, tracks: int,
                       *, stream_copy: bool = False) -> float:
        # Decode the opening second, including every OBS audio track. Checking
        # the container alone can accept a silent or undecodable export.
        rc, stdout, stderr = await self.run_media(
            ffprobe, "-v", "error", "-read_intervals", "%+1", "-count_frames", "-show_entries",
            "stream=codec_name,codec_type,width,height,nb_read_frames,start_time,duration:format=duration",
            "-of", "json", os.path.abspath(temp), timeout=30,
        )
        if rc or stderr.strip():
            raise MediaError(f"ffprobe could not verify trim: {stderr.decode(errors='replace').strip()}")
        try:
            data = json.loads(stdout)
            streams = data["streams"]
            video = next(s for s in streams if s["codec_type"] == "video")
            audio = [s for s in streams if s["codec_type"] == "audio"]
            if min(int(video[key]) for key in ("width", "height")) <= 0 or len(audio) != tracks:
                raise ValueError("missing video or audio")
            achieved = float(data["format"]["duration"])
            # OBS auto GOP is often 250 frames at 60 fps. Permit a keyframe
            # lead on stream copy only, never on an exact filtered cut.
            if not expected - 0.5 <= achieved <= expected + (6.0 if stream_copy else 0.5):
                raise ValueError("implausible duration")
            for stream in [video, *audio]:
                if not stream["codec_name"] or stream["codec_name"] == "unknown" or int(stream["nb_read_frames"]) <= 0:
                    raise ValueError("undecodable stream")
                if "duration" in stream and not abs(float(stream["duration"]) - achieved) <= 0.5:
                    raise ValueError("incomplete stream")
                if tracks and not abs(float(stream["start_time"]) - float(video["start_time"])) <= 0.1:
                    raise ValueError("video and audio start apart")
            return achieved
        except (KeyError, StopIteration, TypeError, ValueError, OverflowError) as error:
            raise MediaError(f"Unverified video, audio or duration: {error}") from error
