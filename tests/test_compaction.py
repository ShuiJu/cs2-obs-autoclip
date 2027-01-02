import asyncio
from contextlib import contextmanager
from datetime import datetime
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, Mock

import pytest

from autoclip.clipper import Clipper, MediaBlocked, resolve_media_tools
from autoclip.compaction import _commit, compact_highlight, dead_gaps
from autoclip.config import AppConfig, OutputConfig, TimingConfig
from autoclip.cs2_detector import ProcessState, Win32ProcessDetector
from autoclip.history import BACKUP, DATABASE, edit_history, load_history
from autoclip.pending_store import ReplayIdentity
from autoclip.replay_files import inherit_output_permissions
from autoclip.state_machine import RoundContext


TIMING = TimingConfig(pre_kill_lead_sec=10, post_kill_tail_sec=5)
RECORD = dict(filename="clip.mp4", kill_offsets_sec=[10, 30, 31, 55], own_kills=4)


def test_only_cut_known_consecutive_kills_strictly_over_threshold():
    assert dead_gaps(RECORD, TIMING) == [(12.5, 25), (33.5, 50)]
    assert not dead_gaps({"kill_offsets_sec": [2, 17]}, TIMING)
    for change in (dict(compacted=True), dict(own_kills=5), dict(kill_offsets_sec=[1, None, 3, 40])):
        assert not dead_gaps(dict(RECORD, **change), TIMING)


@pytest.mark.parametrize("state", [ProcessState.RUNNING, ProcessState.UNKNOWN])
def test_game_blocks_compaction_before_any_media_launch(state, monkeypatch):
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(MediaBlocked, match="CS2"):
        asyncio.run(compact_highlight(AppConfig(), RECORD, detector=Mock(is_running=lambda: state)))
    spawn.assert_not_called()


def test_game_relaunch_interrupts_encode_without_publishing(tmp_path, monkeypatch):
    source = tmp_path / RECORD["filename"]
    source.write_bytes(b"original")
    index = tmp_path / "highlights.jsonl"
    index.write_text(json.dumps(RECORD))
    config = AppConfig(output=OutputConfig(output_dir=tmp_path), timing=TIMING)
    detector = Mock()
    detector.is_running.return_value = ProcessState.ABSENT
    killed = asyncio.Event()

    async def interrupted():
        detector.is_running.return_value = ProcessState.RUNNING
        await killed.wait()
        return b"", b""

    async def spawn(*args, **kwargs):
        Path(args[-1]).write_bytes(b"incomplete")
        return Mock(communicate=interrupted, kill=killed.set)

    monkeypatch.setattr("autoclip.compaction.resolve_media_tools", lambda _: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(Clipper, "probe", AsyncMock(return_value=(60, 1)))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(MediaBlocked):
        asyncio.run(asyncio.wait_for(compact_highlight(config, RECORD, detector=detector), timeout=3))
    assert killed.is_set() and source.read_bytes() == b"original"
    assert json.loads(index.read_text()) == RECORD and not list(tmp_path.glob(".compact_*"))


@pytest.mark.parametrize("legacy", [True, False])
def test_compact_commit_preserves_replay_save_time(tmp_path, legacy):
    source = tmp_path / RECORD["filename"]
    source.write_bytes(b"original")
    temp = tmp_path / "temp.mp4"
    temp.write_bytes(b"new")
    record = dict(RECORD)
    expected = 1_700_000_000_000_000_000
    os.utime(source, ns=(expected, expected))
    if not legacy:
        record["saved_at_iso"] = "2025-04-05T01:02:03.123456-06:00"
        expected = int(datetime.fromisoformat(record["saved_at_iso"]).timestamp()) * 1_000_000_000 + 123456000
    (tmp_path / "highlights.jsonl").write_text(json.dumps(record))
    _commit(source, ReplayIdentity.read(source), temp, record, dict(record, compacted=True))
    stat = source.stat()
    assert stat.st_atime_ns == stat.st_mtime_ns == expected
    if os.name == "nt":
        assert getattr(stat, "st_birthtime_ns", stat.st_ctime_ns) == expected
    assert source.read_bytes() == b"new"


def test_failed_database_commit_rolls_back_video(tmp_path, monkeypatch):
    source = tmp_path / RECORD["filename"]
    source.write_bytes(b"original")
    temp = tmp_path / "temp.mp4"
    temp.write_bytes(b"new")
    index = tmp_path / "highlights.jsonl"
    index.write_text(json.dumps(RECORD))

    @contextmanager
    def fail_commit(*args):
        with edit_history(*args):
            yield
            assert source.read_bytes() == b"new"
            raise PermissionError("commit denied")

    monkeypatch.setattr("autoclip.compaction.edit_history", fail_commit)
    with pytest.raises(PermissionError):
        _commit(source, ReplayIdentity.read(source), temp, RECORD, dict(RECORD, compacted=True))
    assert source.read_bytes() == b"original" and json.loads(index.read_text()) == RECORD
    assert load_history(tmp_path).records == [RECORD]


@pytest.mark.skipif(os.name != "nt", reason="Windows access control")
def test_publication_and_compaction_keep_inherited_permissions(tmp_path):
    import ctypes
    from ctypes import wintypes as w
    from autoclip.win32 import bind

    def dacl(path):
        security = ctypes.WinDLL("advapi32", use_last_error=True)
        get = bind(security, "GetFileSecurityW", w.BOOL, w.LPCWSTR, w.DWORD, w.LPVOID, w.DWORD, w.LPDWORD)
        extract = bind(security, "GetSecurityDescriptorDacl", w.BOOL, w.LPVOID, w.LPBOOL,
                       ctypes.POINTER(w.LPVOID), w.LPBOOL)
        descriptor = ctypes.create_string_buffer(65536)
        assert get(str(path), 4, descriptor, len(descriptor), ctypes.byref(w.DWORD()))
        acl = w.LPVOID()
        assert extract(descriptor, ctypes.byref(w.BOOL()), ctypes.byref(acl), ctypes.byref(w.BOOL()))
        return ctypes.string_at(acl, ctypes.c_ushort.from_address(acl.value + 2).value)

    source = tmp_path / RECORD["filename"]
    source.write_bytes(b"original")
    primary = tmp_path / "highlights.jsonl"
    primary.write_bytes(b"existing history\n")
    fallback = tmp_path / "highlights.fallback.jsonl"
    fallback.write_text(json.dumps(RECORD))
    inherited = dacl(source)
    with tempfile.TemporaryDirectory(dir=tmp_path, prefix=".tmp_") as scratch:
        staged = Path(scratch) / "raw.mp4"
        staged.write_bytes(b"video")
        inherit_output_permissions(staged, tmp_path)
        assert dacl(staged) == inherited
    with tempfile.TemporaryDirectory(dir=tmp_path, prefix=".compact_") as scratch:
        temp = Path(scratch) / "compact.mp4"
        temp.write_bytes(b"new")
        _commit(source, ReplayIdentity.read(source), temp, RECORD, dict(RECORD, compacted=True))
    assert all(dacl(p) == inherited for p in (source, tmp_path / DATABASE, tmp_path / BACKUP))
    assert primary.read_bytes() == b"existing history\n" and json.loads(fallback.read_text()) == RECORD
    assert load_history(tmp_path).records == [dict(RECORD, compacted=True)]


def test_real_mid_gop_trim_and_compaction_have_continuous_audio(tmp_path):
    config = AppConfig(output=OutputConfig(output_dir=tmp_path / "out"),
                       timing=replace(TIMING, pre_kill_lead_sec=2, post_kill_tail_sec=1))
    ffmpeg, ffprobe = resolve_media_tools(config.output)
    if not (ffmpeg and ffprobe) or Win32ProcessDetector().is_running() != ProcessState.ABSENT:
        pytest.skip("Real media checks require FFmpeg and confirmed CS2 exit")
    worker = Clipper(config)

    async def run(*args):
        rc, out, err = await worker.run_media(*args, timeout=30)
        assert rc == 0, err
        return out, err

    async def check(path):
        out, _ = await run(ffprobe, "-v", "error", "-show_entries", "packet=stream_index,pts_time",
                           "-of", "json", str(path))
        pts = [[], []]
        for packet in json.loads(out)["packets"]:
            pts[packet["stream_index"]].append(float(packet["pts_time"]))
        video, audio = pts
        assert abs(video[0] - audio[0]) < 0.08 and min(video[0], audio[0]) >= -0.025
        assert max(b - a for a, b in zip(audio, audio[1:])) < 0.025
        _, err = await run(ffmpeg, "-nostdin", "-i", str(path), "-vn", "-af",
                           "silencedetect=noise=-45dB:d=0.03", "-f", "null", "-")
        assert b"silence_start" not in err

    async def scenario():
        raw = tmp_path / "source.mp4"
        await run(ffmpeg, "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=192x108:r=60:d=16",
                  "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=16",
                  "-c:v", "libx264", "-preset", "veryfast", "-g", "240", "-sc_threshold", "0",
                  "-c:a", "aac", str(raw))
        ctx = RoundContext(own_kills=3, kill_timestamps=[8.7, 12.7, 13.5])
        dest = await worker.process(raw, ctx, 16)
        index = dest.with_name("highlights.jsonl")
        record = json.loads(index.read_text())
        assert record["trim_start_sec"] == pytest.approx(6.7)
        assert not record["compacted"] and record["kill_offsets_sec"][1] - record["kill_offsets_sec"][0] == pytest.approx(4)
        await check(dest)
        updated = await compact_highlight(config, record)
        assert load_history(dest.parent).records == [updated] and updated["compacted"]
        assert json.loads(index.read_text()) == record  # immutable export-time metadata
        assert updated["achieved_duration_sec"] == pytest.approx(record["achieved_duration_sec"] - 2.5, abs=0.1)
        a, b, c = updated["kill_offsets_sec"]
        assert (b - a, c - b) == pytest.approx((1.5, 0.8))
        await check(dest)

    asyncio.run(scenario())
