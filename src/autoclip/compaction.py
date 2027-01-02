"""On-demand, frame-accurate removal of long gaps in a published highlight."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import tempfile

from .clipper import Clipper, MediaError, _disk, _require_exit, metadata_writer, resolve_media_tools
from .config import AppConfig, TimingConfig
from .cs2_detector import ProcessDetector
from .pending_store import ReplayIdentity
from .replay_files import save_time_ns, stamp_replay


def dead_gaps(record: dict, timing: TimingConfig) -> list[tuple[float, float]]:
    """Only cut between known consecutive kills, never across a missing kill."""
    kills = record.get("kill_offsets_sec")
    if (record.get("compacted") or record.get("timing_uncertain")
            or not isinstance(kills, list) or len(kills) < 2 or record.get("own_kills", len(kills)) != len(kills)
            or not all(type(t) in (int, float) and 0 <= t < math.inf for t in kills)
            or kills != sorted(kills)):
        return []
    pre, post = timing.pre_kill_lead_sec, timing.post_kill_tail_sec
    return [(a + post / 2, b - pre / 2) for a, b in zip(kills, kills[1:]) if b - a > pre + post]


def _filters(segments: list[tuple[float, float]], tracks: int) -> list[str]:
    # Concatenate audio independently so concat never pads a shorter audio
    # segment with silence to match a fractional video frame at the join.
    filters, maps = [], []
    for channel in range(tracks + 1):
        video = channel == 0
        source = "V:0" if video else f"a:{channel - 1}"
        prefix = "" if video else "a"
        labels = []
        for i, (start, end) in enumerate(segments):
            label = f"[s{channel}_{i}]"
            # Use the same origin for video and audio. Resetting each stream
            # to its own first packet would shift one by the mux preroll.
            filters.append(f"[0:{source}]{prefix}trim=start={start:.6f}:end={end:.6f},"
                           f"{prefix}setpts=PTS-{start:.6f}/TB{label}")
            labels.append(label)
        out = f"[out{channel}]"
        filters.append(f"{''.join(labels)}concat=n={len(segments)}:v={int(video)}:a={int(not video)}{out}")
        maps.extend(("-map", out))
    return ["-filter_complex", ";".join(filters), *maps]


def _commit(source: Path, identity: ReplayIdentity, temp: Path, record: dict, updated: dict) -> None:
    index = source.with_name("highlights.jsonl")
    staged = temp.with_name("index.tmp")
    backup = temp.with_name("original.bak")
    try:
        stamp = save_time_ns(record.get("saved_at_iso") or record.get("saved_at_wall"))
    except (ValueError, TypeError, OverflowError, OSError):
        stamp = identity.mtime_ns
    with metadata_writer(index):
        # Re-read after encoding so concurrent daemon appends survive.
        found = False
        with index.open("rb") as current, staged.open("xb") as new:
            for line in current:
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                if isinstance(row, dict) and row.get("filename") == source.name:
                    if found or row != record:
                        raise ValueError("高光记录已变更，请刷新后再试。")
                    found = True
                    line = (json.dumps(updated) + "\n").encode()
                new.write(line)
            if not found:
                raise ValueError("找不到原高光记录，请刷新后再试。")
            new.flush()
            os.fsync(new.fileno())
        identity.verify(source)
        try:
            os.link(source, backup)
        except OSError:
            shutil.copyfile(source, backup)
        identity.verify(source)
        os.replace(temp, source)
        try:
            stamp_replay(source, stamp)
            os.replace(staged, index)
        except BaseException:
            os.replace(backup, source)
            raise


async def compact_highlight(config: AppConfig, record: dict, *, detector: ProcessDetector | None = None) -> dict:
    """Replace the selected export only after encoding and checking all tracks."""
    gaps = dead_gaps(record, config.timing)
    name = record.get("filename")
    if not gaps or not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError("这段高光没有可精简的间隔。")
    source = config.output.output_dir / name
    worker = Clipper(config, detector=detector)
    await _require_exit(worker.detector)
    identity = ReplayIdentity.read(source)
    # An explicit edit is independent of the automatic export mode.
    ffmpeg, ffprobe = resolve_media_tools(config.output)
    if not ffmpeg or not ffprobe:
        raise ValueError("精简需要 FFmpeg 和 FFprobe，请先安装这两个工具。")
    duration, tracks = await worker.probe(ffprobe, source)
    known = record.get("achieved_duration_sec")
    if record["kill_offsets_sec"][-1] > duration or (known is not None and abs(duration - known) > 0.1):
        raise ValueError("视频时长与高光记录不符，已保留原片。")
    starts = [0.0, *(end for _, end in gaps)]
    ends = [*(start for start, _ in gaps), duration]
    segments = list(zip(starts, ends))
    expected = sum(b - a for a, b in segments)
    with tempfile.TemporaryDirectory(dir=source.parent, prefix=".compact_") as scratch:
        temp = Path(scratch) / ("compact" + source.suffix)
        rc, _, stderr = await worker.run_media(
            ffmpeg, "-nostdin", "-v", "error", "-xerror", "-n", "-i", str(source.absolute()),
            *_filters(segments, tracks), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
            "-fps_mode", "cfr",
            "-c:a", "aac", "-b:a", "192k", str(temp.absolute()), timeout=1800,
        )
        if rc or stderr.strip():
            raise MediaError(f"ffmpeg exited {rc}: {stderr.decode(errors='replace').strip()}")
        achieved = await worker.validate(ffprobe, temp, expected, tracks)
        offsets = [round(t - sum(b - a for a, b in gaps if b <= t), 3) for t in record["kill_offsets_sec"]]
        updated = dict(record, compacted=True, achieved_duration_sec=achieved, kill_offsets_sec=offsets)
        await _disk(_commit, source, identity, temp, record, updated)
    return updated
