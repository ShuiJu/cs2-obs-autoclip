import asyncio
import json
import sys
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from autoclip import clipper
from autoclip.clipper import Clipper, TrimWindow, compute_trim_window, resolve_media_tools
from autoclip.config import AppConfig, OutputConfig
from autoclip.pending_store import PendingClip, PendingStore, ReplayIdentity
from autoclip.cs2_detector import ProcessState, Win32ProcessDetector
from autoclip.state_machine import KillObservation, RoundContext


SAVED_AT = 1000.0  # OBS save request on the same monotonic clock as GSI events.
FILENAME = "20261212_035012_mirage_R02_5K_3HS_KNIFE_ZEUS"
RAW = b"original recording"
TRIM = b"x" * (64 * 1024 + 1)


@pytest.fixture
def ctx():
    return RoundContext(
        map_name="de_mirage", map_mode="competitive", round_num=2,
        own_kills=5, own_hs_kills=3, special_tags={"ZEUS", "5K", "ACE", "KNIFE"},
        rule_reasons=["knife"],
        round_started_at=895.0, kill_timestamps=[910.0, 915.0, 920.0, 925.0, 938.0],
        kill_weapons=["weapon_ak47", None, "weapon_ak47", "weapon_knife", "weapon_taser"],
    )


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 12, 3, 50, 12, tzinfo=tz)


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(clipper, "datetime", FrozenDateTime)
    replay = tmp_path / "OBS replay.MP4"
    replay.write_bytes(RAW)
    return replay, OutputConfig(output_dir=tmp_path / "highlights")


@pytest.mark.parametrize(("mode", "window"), [
    ("kills_window", TrimWindow(85.0, 121.5, "kills_window")),
    ("full_round", TrimWindow(74.0, 180.0, "full_round")),
    ("none", None),
])
def test_180_second_windows(ctx, mode, window):
    assert compute_trim_window(180.0, ctx, SAVED_AT, mode) == window


def test_padding_is_clamped_and_uses_actual_duration(ctx):
    # The first kill is present; only its lead-in is truncated.
    ctx = replace(ctx, kill_timestamps=[908.0, 970.0])
    assert compute_trim_window(95.0, ctx, SAVED_AT, "kills_window") == TrimWindow(0.0, 68.5, "kills_window")
    ctx = replace(ctx, kill_timestamps=[978.0, 998.0])
    assert compute_trim_window(95.0, ctx, SAVED_AT, "kills_window") == TrimWindow(68.0, 95.0, "kills_window")


def test_unobserved_and_uncertain_timing_use_only_reliable_alternatives(ctx):
    unknown_start = replace(ctx, round_started_at=None)
    assert compute_trim_window(180.0, unknown_start, SAVED_AT, "full_round") == TrimWindow(85.0, 121.5, "kills_window")
    # Bursts of kills may have unreliable timings, but not affect a previously
    # observed live transition or a full-round cut through the save request.
    uncertain = replace(ctx, timing_uncertain=True, kill_timestamps=[])
    assert compute_trim_window(180.0, uncertain, SAVED_AT, "kills_window") == TrimWindow(74.0, 180.0, "full_round")
    unavailable = replace(unknown_start, timing_uncertain=True)
    for mode in ("full_round", "kills_window"):
        assert compute_trim_window(180.0, unavailable, SAVED_AT, mode) is None


@pytest.mark.parametrize(("kills", "mode", "round_start"), [
    ([819.999, 938.0], "kills_window", None),  # first kill outside replay
    ([819.999, 938.0], "full_round", 810.0),
    ([824.0, 987.5], "kills_window", None),  # exactly 95%
    ([910.0, 938.0], "full_round", 830.0),  # exactly 95%, incl. 1s lead
    ([1001.0], "kills_window", None),  # timestamp beyond replay end
])
def test_discard_unsafe_or_unhelpful_windows(ctx, kills, mode, round_start):
    assert compute_trim_window(180.0, replace(ctx, kill_timestamps=kills, round_started_at=round_start),
                               SAVED_AT, mode) is None


def test_exactly_three_seconds_is_usable_but_shorter_is_not(ctx):
    ctx = replace(ctx, kill_timestamps=[998.0, 999.0])
    assert compute_trim_window(180.0, ctx, SAVED_AT, "kills_window", pre_kill_lead_sec=1.0) == (
        TrimWindow(177.0, 180.0, "kills_window")
    )
    assert compute_trim_window(180.0, ctx, SAVED_AT, "kills_window", pre_kill_lead_sec=0.9) is None


def test_media_tool_resolution_uses_config_override_and_path(tmp_path, monkeypatch):
    explicit = str(tmp_path / "my ffmpeg.exe")
    system_probe = str(tmp_path / "ffprobe.exe")
    calls = []

    def which(command):
        calls.append(command)
        return {explicit: explicit, "ffprobe": system_probe}.get(command)

    monkeypatch.setattr(clipper.shutil, "which", which)
    output = OutputConfig(ffmpeg_path=explicit, trim_mode="none")
    assert resolve_media_tools(output) == (explicit, system_probe)
    assert calls == [explicit, "ffprobe"]


def test_untrimmed_output_collisions_and_metadata(job, ctx, monkeypatch):
    replay, output = job
    other = replay.with_stem("Another OBS replay")
    other.write_bytes(b"another recording")
    output.output_dir.mkdir()
    existing = output.output_dir / (FILENAME + ".MP4")
    existing.write_bytes(b"existing highlight")

    def must_not_resolve(_output):
        pytest.fail("trim_mode=none must not look up external media tools")

    monkeypatch.setattr(clipper, "resolve_media_tools", must_not_resolve)

    async def run():
        worker = Clipper(AppConfig(output=replace(output, trim_mode="none")))
        return await asyncio.gather(worker.process(replay, ctx, SAVED_AT), worker.process(other, ctx, SAVED_AT))

    first, second = asyncio.run(run())
    assert existing.read_bytes() == b"existing highlight"
    assert (first.name, second.name) == (FILENAME + "_1.MP4", FILENAME + "_2.MP4")
    assert first.read_bytes() == RAW
    assert second.read_bytes() == b"another recording"
    assert replay.read_bytes() == RAW and other.read_bytes() == b"another recording"
    records = [json.loads(line) for line in (first.parent / "highlights.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [record["filename"] for record in records] == [first.name, second.name]
    record = records[0]
    assert record["clip_id"] != records[1]["clip_id"]
    assert record["special_tags"] == ["5K", "ACE", "KNIFE", "ZEUS"] and record["ace_inferred"]
    assert record["rule_reasons"] == ["knife"] and record["scheduling_reason"] == "round_end"
    assert record["capture_confidence"] == "unknown" and record["map_mode"] == "competitive"
    assert datetime.fromisoformat(record["saved_at_iso"]).tzinfo is not None
    assert "saved_at" not in record and "kill_timestamps" not in record
    assert record["trim_mode"] == "none" and record["original_duration_sec"] is None


def test_sanitize_windows_filename_and_disable_metadata(job, ctx):
    replay, output = job
    mkv = replay.rename(replay.with_suffix(".mkv"))
    worker = Clipper(AppConfig(output=replace(output, trim_mode="none", write_metadata_jsonl=False)))
    dest = asyncio.run(worker.process(mkv, replace(ctx, map_name='de_..\\bad/:map?*"<name>|. '), SAVED_AT))
    assert dest.name == FILENAME.replace("mirage", "map_name") + ".mkv"
    assert set(output.output_dir.iterdir()) == {dest}


def test_denied_index_append_preserves_video_and_full_fallback_metadata(job, ctx, monkeypatch):
    replay, output = job
    output.output_dir.mkdir()
    index = output.output_dir / "highlights.jsonl"
    index.write_bytes(b"existing history\n")
    original_open = Path.open

    def deny_append(path, mode="r", *args, **kwargs):
        if path == index and mode.startswith("a"):
            raise PermissionError("denied")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_append)
    worker = Clipper(AppConfig(output=replace(output, trim_mode="none")))
    dest = asyncio.run(worker.process(replay, ctx, SAVED_AT))
    assert dest.read_bytes() == RAW and index.read_bytes() == b"existing history\n"
    record = json.loads((dest.parent / "highlights.fallback.jsonl").read_text(encoding="utf-8"))
    assert record["filename"] == dest.name and record["rule_reasons"] == ["knife"]
    assert record["clip_id"] and record["saved_at_iso"]


@pytest.mark.parametrize("commit_succeeds", [True, False])
def test_raw_copy_racing_publication_never_replaces_a_competing_file(job, ctx, monkeypatch, commit_succeeds):
    replay, output = job
    move = clipper.move_new
    attempts = []

    def compete(source, dest):
        assert replay.read_bytes() == RAW
        attempts.append(dest)
        assert not dest.exists()
        assert source.parent.name.startswith(".tmp_")
        assert source.read_bytes() == RAW
        if len(attempts) == 1:
            dest.write_bytes(b"competing file")
            move(source, dest)
        if not commit_succeeds:
            raise PermissionError("publication denied")
        move(source, dest)

    monkeypatch.setattr(clipper, "move_new", compete)
    worker = Clipper(AppConfig(output=replace(output, trim_mode="none")))
    if commit_succeeds:
        dest = asyncio.run(worker.process(replay, ctx, SAVED_AT))
        assert dest.read_bytes() == RAW and dest.name == FILENAME + "_1.MP4"
    else:
        with pytest.raises(PermissionError, match="publication denied"):
            asyncio.run(worker.process(replay, ctx, SAVED_AT))
    assert replay.read_bytes() == RAW
    assert len(attempts) == 2 and attempts[0].read_bytes() == b"competing file"
    assert not list(output.output_dir.glob(".tmp_*"))


class CompletedProcess:
    def __init__(self, stdout, returncode=0, stderr=b""):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode

    async def communicate(self):
        return self.stdout, self.stderr


def inject_tools(monkeypatch, spawn):
    monkeypatch.setattr(Win32ProcessDetector, "is_running", lambda _: ProcessState.ABSENT)
    monkeypatch.setattr(clipper, "resolve_media_tools", lambda _: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(clipper.asyncio, "create_subprocess_exec", spawn)


def video_info(duration="36.5", **fields):
    video = dict(codec_type="video", codec_name="h264", width=1920, height=1080, nb_read_frames="60")
    video.update(fields)
    return json.dumps({"streams": [video], "format": {"duration": duration}}).encode()


def managed_job(replay, ctx, output):
    store = PendingStore(output.output_dir)
    generation = store.new_id()
    record = PendingClip(generation, replay, SAVED_AT, FrozenDateTime.now().isoformat(), ctx,
                         ReplayIdentity.read(replay), generation, owned=True)
    store.add(record)
    return record, store


def assert_replay_times(dest):
    expected = int(FrozenDateTime.now().timestamp()) * 1_000_000_000
    stat = dest.stat()
    assert stat.st_atime_ns == stat.st_mtime_ns == expected
    if sys.platform == "win32":
        assert getattr(stat, "st_birthtime_ns", stat.st_ctime_ns) == expected


@pytest.mark.parametrize(("delete_raw", "suffix"), [(True, ".MP4"), (False, ".mkv")])
def test_successful_stream_copy_is_published_and_raw_deletion_is_configurable(
    job, ctx, monkeypatch, delete_raw, suffix,
):
    replay, output = job
    if suffix != replay.suffix:
        replay = replay.rename(replay.with_suffix(suffix))
    record, store = managed_job(replay, ctx, output)
    replay = record.source
    commands = []

    async def spawn(*args, **kwargs):
        commands.append(args)
        if args[0] == "ffprobe":
            if "-count_frames" in args:
                assert Path(args[-1]).read_bytes() == TRIM and replay.read_bytes() == RAW
                return CompletedProcess(video_info())
            assert "format=duration:stream=codec_type" in args
            assert args[-1] == str(replay)
            return CompletedProcess(video_info("180"))
        assert args[args.index("-ss") + 1] == "85.000000"
        assert args[args.index("-to") + 1] == "121.500000"
        assert args[args.index("-c") + 1] == "copy"
        assert args[args.index("-avoid_negative_ts") + 1] == "make_zero"
        assert ("+faststart" in args) == (suffix == ".MP4")
        temp = Path(args[-1])
        assert temp.parent.name.startswith(".tmp_") and temp.suffix == suffix
        temp.write_bytes(TRIM)
        return CompletedProcess(b"")

    inject_tools(monkeypatch, spawn)
    worker = Clipper(AppConfig(output=replace(output, delete_raw_replay_after_trim=delete_raw)))
    dest = asyncio.run(worker.archive(record, store))
    assert_replay_times(dest)
    assert [command[0] for command in commands] == ["ffprobe", "ffmpeg", "ffprobe"]
    assert dest.read_bytes() == TRIM
    assert replay.exists() is not delete_raw
    checkpoint, = store.load()
    assert checkpoint.target == dest and checkpoint.target_identity == ReplayIdentity.read(dest)
    assert not list(dest.parent.glob(".tmp_*"))
    record = json.loads((dest.parent / "highlights.jsonl").read_text(encoding="utf-8"))
    assert record["clip_id"] == checkpoint.record_id and record["capture_confidence"] == "local"
    assert record["kill_offsets_sec"] == [5, 10, 15, 20, 33]
    assert record["original_duration_sec"] == 180 and not record["partial_recording"]
    assert record["requested_duration_sec"] == record["achieved_duration_sec"] == 36.5
    assert (record["trim_mode"], record["trim_start_sec"], record["trim_end_sec"]) == ("kills_window", 85.0, 121.5)


@pytest.mark.parametrize("probe", [
    b'{"streams":[]}', video_info(codec_type="audio"), video_info(nb_read_frames="0"),
    video_info(duration="NaN"), video_info(duration="3.0"), video_info(duration="180.0"),
])
def test_unverified_trim_preserves_managed_recording(job, ctx, monkeypatch, probe):
    replay, output = job
    record, store = managed_job(replay, ctx, output)

    async def spawn(*args, **kwargs):
        if args[0] == "ffprobe":
            return CompletedProcess(probe if "-count_frames" in args else video_info("180"))
        Path(args[-1]).write_bytes(TRIM)
        return CompletedProcess(b"")

    inject_tools(monkeypatch, spawn)
    worker = Clipper(AppConfig(output=output))
    dest = asyncio.run(worker.archive(record, store))
    assert_replay_times(dest)
    assert dest.read_bytes() == record.source.read_bytes() == RAW
    assert not list(dest.parent.glob(".tmp_*"))


def test_valid_trim_without_ownership_keeps_source_and_checks_gate_before_each_tool(job, ctx, monkeypatch):
    replay, output = job
    calls = []

    def check_game(_):
        calls.append("gate")
        return ProcessState.ABSENT

    async def spawn(*args, **kwargs):
        calls.append(args[0])
        if args[0] == "ffprobe":
            return CompletedProcess(video_info() if "-count_frames" in args else video_info("180"))
        Path(args[-1]).write_bytes(TRIM)
        return CompletedProcess(b"")

    inject_tools(monkeypatch, spawn)
    monkeypatch.setattr(Win32ProcessDetector, "is_running", check_game)
    dest = asyncio.run(Clipper(AppConfig(output=output)).process(replay, ctx, SAVED_AT))
    assert calls == ["gate", "ffprobe", "gate", "ffmpeg", "gate", "ffprobe"]
    assert dest.read_bytes() == TRIM and replay.read_bytes() == RAW


@pytest.mark.parametrize("changed", ["source", "target"])
def test_cleanup_rechecks_both_identities_after_publication(job, ctx, monkeypatch, changed):
    replay, output = job
    record, store = managed_job(replay, ctx, output)

    async def spawn(*args, **kwargs):
        if args[0] == "ffprobe":
            return CompletedProcess(video_info() if "-count_frames" in args else video_info("180"))
        Path(args[-1]).write_bytes(TRIM)
        return CompletedProcess(b"")

    def replace_after_publish(target, *args):
        path = target if changed == "target" else record.source
        path.write_bytes(b"replacement")

    inject_tools(monkeypatch, spawn)
    monkeypatch.setattr(clipper, "_append_metadata", replace_after_publish)
    worker = Clipper(AppConfig(output=output))
    if changed == "target":
        with pytest.raises(ValueError, match="identity changed"):
            asyncio.run(worker.archive(record, store))
    else:
        asyncio.run(worker.archive(record, store))
    assert record.source.read_bytes() == (b"replacement" if changed == "source" else RAW)
    assert record.target.read_bytes() == (b"replacement" if changed == "target" else TRIM)


@pytest.mark.parametrize(("failure", "reason"), [
    ("missing", "missing media tools"),
    ("spawn", "executable no longer present"),
    ("probe", "ffprobe exited"),
    ("duration", "invalid format duration"),
    ("window", "no safe"),
    ("error", "ffmpeg exited"),
    ("small", "output is too small"),
    ("publish", "cannot publish trim"),
])
def test_bad_trim_archives_original_and_clears_temps(job, ctx, monkeypatch, caplog, failure, reason):
    replay, output = job
    tools = []

    async def spawn(*args, **kwargs):
        tools.append(args[0])
        if args[0] == "ffprobe":
            if "-count_frames" in args:
                return CompletedProcess(video_info())
            if failure == "spawn":
                raise FileNotFoundError("executable no longer present")
            if failure == "probe":
                return CompletedProcess(b"", 1, b"invalid container")
            if failure == "duration":
                return CompletedProcess(b"nan")
            return CompletedProcess(video_info("30") if failure == "window" else video_info("180"))
        # Neither an oversized partial file nor a 64 KiB success is publishable.
        Path(args[-1]).write_bytes(TRIM[:-1] if failure == "small" else TRIM)
        return CompletedProcess(b"", 1 if failure == "error" else 0)

    inject_tools(monkeypatch, spawn)
    if failure == "missing":
        monkeypatch.setattr(clipper, "resolve_media_tools", lambda _: (None, "ffprobe"))
    if failure == "publish":
        move = clipper.move_new

        def fail_for_trim(source, target):
            assert replay.read_bytes() == RAW
            if source.stem == "trim":
                raise PermissionError("cannot publish trim")
            move(source, target)

        monkeypatch.setattr(clipper, "move_new", fail_for_trim)
    dest = asyncio.run(Clipper(AppConfig(output=output)).process(replay, ctx, SAVED_AT))
    assert dest.read_bytes() == RAW
    assert replay.read_bytes() == RAW
    assert not list(dest.parent.glob(".tmp_*"))
    assert reason in caplog.text
    assert reason in json.loads((dest.parent / "highlights.jsonl").read_text())["fallback_reason"]
    if failure not in {"error", "small", "publish"}:
        assert "ffmpeg" not in tools


@pytest.mark.parametrize("becomes_ready", [True, False])
def test_file_ready_retries_10_times_at_150ms(job, ctx, monkeypatch, becomes_ready):
    replay, output = job
    original_check = clipper._check_ready
    delays = []
    attempts = 0

    def eventually_ready(path):
        nonlocal attempts
        attempts += 1
        if attempts < 10 or not becomes_ready:
            raise PermissionError("held by OBS")
        original_check(path)

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(clipper, "_check_ready", eventually_ready)
    monkeypatch.setattr(clipper.asyncio, "sleep", sleep)
    worker = Clipper(AppConfig(output=replace(output, trim_mode="none")))
    if becomes_ready:
        dest = asyncio.run(worker.process(replay, ctx, SAVED_AT))
        assert dest.read_bytes() == RAW
    else:
        with pytest.raises(PermissionError, match="held by OBS"):
            asyncio.run(worker.process(replay, ctx, SAVED_AT))
        assert replay.read_bytes() == RAW
        assert not output.output_dir.exists()
    assert attempts == 10 and delays == [0.15] * 9


@pytest.mark.skipif(sys.platform != "win32", reason="Windows share mode")
def test_windows_readiness_detects_an_open_writer_even_with_shared_read(job):
    import _winapi

    replay, _ = job
    # Open a writer that allows other readers and even deletion: the check must
    # still not pick up a file while OBS can write more media data into it.
    handle = _winapi.CreateFile(str(replay), _winapi.GENERIC_WRITE, 7, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        with pytest.raises(OSError) as exc:
            clipper._check_ready(replay)
        assert exc.value.winerror == 32
    finally:
        _winapi.CloseHandle(handle)
    clipper._check_ready(replay)


@pytest.mark.parametrize("cancel_during_spawn", [True, False])
def test_cancellation_reaps_ffmpeg_and_clears_temp(job, ctx, monkeypatch, cancel_during_spawn):
    replay, output = job

    async def run():
        opened, finishing_spawn = asyncio.Event(), asyncio.Event()
        killed, reaped = asyncio.Event(), asyncio.Event()

        class RunningProcess:
            returncode = None

            def kill(self):
                killed.set()

            async def communicate(self):
                if not cancel_during_spawn:
                    opened.set()
                await killed.wait()
                self.returncode = 1
                reaped.set()
                return b"", b""

        async def spawn(*args, **kwargs):
            if args[0] == "ffprobe":
                return CompletedProcess(video_info("180"))
            Path(args[-1]).write_bytes(b"incomplete trim")
            if cancel_during_spawn:
                opened.set()
                await finishing_spawn.wait()
            return RunningProcess()

        inject_tools(monkeypatch, spawn)
        task = asyncio.create_task(Clipper(AppConfig(output=output)).process(replay, ctx, SAVED_AT))
        try:
            await asyncio.wait_for(opened.wait(), timeout=3)
        finally:
            task.cancel()
            finishing_spawn.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
        assert killed.is_set() and reaped.is_set()

    asyncio.run(run())
    assert replay.read_bytes() == RAW
    assert not list(output.output_dir.iterdir())


def test_timeout_reaps_media_process_before_archiving_raw(job, ctx, monkeypatch, caplog):
    replay, output = job
    actual_run_media = clipper._run_media
    killed = False
    reaped = False

    async def run():
        stopped = asyncio.Event()

        class TimedOutProcess:
            def kill(self):
                nonlocal killed
                killed = True
                stopped.set()

            async def communicate(self):
                nonlocal reaped
                await stopped.wait()
                reaped = True
                return b"", b""

        async def spawn(*args, **kwargs):
            if args[0] == "ffprobe":
                return CompletedProcess(video_info("180"))
            Path(args[-1]).write_bytes(b"incomplete trim")
            return TimedOutProcess()

        async def shorten_timeout(*args, timeout, detector):
            return await actual_run_media(*args, detector=detector, timeout=0 if args[0] == "ffmpeg" else timeout)

        inject_tools(monkeypatch, spawn)
        monkeypatch.setattr(clipper, "_run_media", shorten_timeout)
        return await Clipper(AppConfig(output=output)).process(replay, ctx, SAVED_AT)

    dest = asyncio.run(run())
    assert killed and reaped
    assert dest.read_bytes() == RAW
    assert not list(dest.parent.glob(".tmp_*"))
    assert "ffmpeg timed out" in caplog.text


def test_cancellation_during_cross_volume_copy_leaves_raw_and_removes_partial(job, ctx, monkeypatch):
    replay, output = job
    copy_started, copy_release = threading.Event(), threading.Event()

    def replace_file(source, target):
        pytest.fail("cancelled copy must not be published")

    def copy_file(source, temp):
        temp.write_bytes(b"partial copy")
        copy_started.set()
        if not copy_release.wait(timeout=3):
            raise TimeoutError("event loop blocked by copying")
        temp.write_bytes(source.read_bytes())

    monkeypatch.setattr(clipper, "move_new", replace_file)
    monkeypatch.setattr(clipper.shutil, "copyfile", copy_file)

    async def run():
        worker = Clipper(AppConfig(output=replace(output, trim_mode="none")))
        task = asyncio.create_task(worker.process(replay, ctx, SAVED_AT))
        try:
            assert await asyncio.to_thread(copy_started.wait, 3)
        finally:
            task.cancel()
            copy_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert replay.read_bytes() == RAW
    assert not list(output.output_dir.iterdir())


@pytest.mark.parametrize("kills,tags,death,expected", [
    ([90., 92.], set(), None, (45., 55.5)),
    ([50., 92.], set(), None, (5., 55.5)),
    ([90.], {"KNIFE"}, None, (43., 53.5)),
    ([90.], {"ZEUS"}, None, (43., 53.5)),
    ([60., 62.], set(), 67., (15., 28.5)),
])
def test_smart_preserves_personal_action_and_cuts_spectator_time(kills, tags, death, expected):
    ctx = RoundContext(kill_timestamps=kills, special_tags=tags, death_at=death, round_ended_at=98.)
    assert compute_trim_window(60, ctx, 100, "smart") == TrimWindow(*expected, "smart")


@pytest.mark.parametrize("hs,outcome", [(1, "loss"), (0, "win")])
def test_smart_includes_nearby_round_confirmation(hs, outcome):
    obs = KillObservation(90, 91, 1, hs, None, "unknown", "observed")
    ctx = RoundContext(observations=[obs], kill_timestamps=[91], round_outcome=outcome, round_ended_at=94)
    assert compute_trim_window(60, ctx, 100, "smart") == TrimWindow(46, 56.5, "smart")


def test_smart_uncertain_timing_needs_observed_start_and_preserves_partial_coverage():
    ctx = RoundContext(timing_uncertain=True, round_started_at=60)
    assert compute_trim_window(60, ctx, 100, "smart") == TrimWindow(19, 60, "full_round")
    assert compute_trim_window(60, replace(ctx, round_started_at=None), 100, "smart") is None
    assert compute_trim_window(60, RoundContext(kill_timestamps=[35, 70]), 100, "smart") is None
    assert compute_trim_window(60, RoundContext(kill_timestamps=[98]), 100, "smart") == TrimWindow(53, 60, "smart")


@pytest.mark.parametrize("kills,hs,tags,suffix", [
    (4, 3, {"AWP"}, "_4K_3HS_AWP"),
    (5, 5, {"ACE", "5K"}, "_5K_5HS"),
    (2, 0, {"KNIFE"}, "_2K_KNIFE"),
])
def test_short_supported_filename_labels(kills, hs, tags, suffix):
    ctx = RoundContext(map_name="de_mirage", round_num=14, own_kills=kills, own_hs_kills=hs, special_tags=tags)
    assert clipper._file_stem(ctx, FrozenDateTime.now()) == "20261212_035012_mirage_R14" + suffix


def test_smart_clamps_padding_while_preserving_unclamped_request(job, monkeypatch):
    replay, output = job
    obs = KillObservation(41, 42, 1, 1, None, "unknown", "observed")
    ctx = RoundContext(own_kills=1, own_hs_kills=1, kill_timestamps=[42], observations=[obs])

    async def spawn(*args, **kwargs):
        if args[0] == "ffprobe":
            return CompletedProcess(video_info("5.5" if "-count_frames" in args else "60"))
        Path(args[-1]).write_bytes(TRIM)
        return CompletedProcess(b"")

    inject_tools(monkeypatch, spawn)
    worker = Clipper(AppConfig(output=replace(output, trim_mode="smart")))
    dest = asyncio.run(worker.process(replay, ctx, 100))
    record = json.loads((dest.parent / "highlights.jsonl").read_text())
    assert dest.read_bytes() == TRIM and replay.read_bytes() == RAW
    assert not record["partial_recording"] and not record["fallback_reason"]
    assert record["requested_duration_sec"] == 8.5 and record["achieved_duration_sec"] == 5.5
    assert record["kill_offsets_sec"] == [2]
    assert record["kill_observations"][0]["since_submit_sec"] == -58


@pytest.mark.parametrize("audio,valid", [(None, False), (0, False), (44, True)])
def test_long_obs_gop_requires_decodable_audio_before_cleanup(job, ctx, monkeypatch, audio, valid):
    replay, output = job
    record, store = managed_job(replay, ctx, output)

    async def spawn(*args, **kwargs):
        if args[0] == "ffprobe":
            check = "-count_frames" in args
            data = json.loads(video_info("40.7" if check else "180", start_time="0.033"))
            if not check or audio is not None:
                data["streams"].append(dict(codec_type="audio", codec_name="aac", start_time="0", nb_read_frames=audio))
            return CompletedProcess(json.dumps(data).encode())
        Path(args[-1]).write_bytes(TRIM)
        return CompletedProcess(b"")

    inject_tools(monkeypatch, spawn)
    dest = asyncio.run(Clipper(AppConfig(output=output)).archive(record, store))
    assert dest.read_bytes() == (TRIM if valid else RAW)
    assert replay.exists() is not valid
