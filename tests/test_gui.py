from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from autoclip.config import AppConfig, RulesConfig, load_config
from autoclip.daemon_control import Daemon, EXIT_TIMEOUT
from autoclip.obs_config_reader import ObsSettings
from autoclip.service import AutoClipService
from autoclip.gui import (
    AutoClipWindow,
    DaemonController,
    format_highlight,
    format_save_reason,
    format_saved_time,
    read_jsonl_incremental,
    _pending_clip_text,
)


def test_queue_state_copy_is_separate_and_hides_empty_queue():
    assert _pending_clip_text({"pending_clips": 0}) == ""
    assert _pending_clip_text({"pending_clips": 3, "clip_deferred": True}) == "3 段待剪辑 · 退出 CS2 后开始"
    assert _pending_clip_text({"pending_clips": 2, "clip_processing": True, "clip_deferred": True}) == "正在无损剪辑 · 剩余 2 段"
    assert _pending_clip_text({"pending_clips": 1}) == "准备无损剪辑 · 共 1 段"


def test_format_saved_time_prefers_iso_filename_mtime_epoch_and_rejects_monotonic(tmp_path):
    record = {"saved_at_iso": "2026-12-12 19:03:07", "saved_at": 501.2}
    assert format_saved_time(record, tmp_path) == "2026-12-12 19:03:07"
    record = {"filename": "20261212_190307_dust2_R18_3K_1HS.mp4", "saved_at": 501.2}
    assert format_saved_time(record, tmp_path) == "2026-12-12 19:03:07"

    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"video")
    timestamp = 1_735_000_000
    os.utime(clip, (timestamp, timestamp))
    assert format_saved_time({"filename": clip.name}, tmp_path).startswith("2024-")
    assert format_saved_time({"saved_at": timestamp}, tmp_path) != "未知时间"
    assert format_saved_time({"saved_at": 501.2}, tmp_path) == "未知时间"
    assert format_saved_time({}) == "未知时间"


def test_format_save_reason_is_chinese_and_reconstructs_all_requested_rules():
    assert format_save_reason({"own_kills": 5, "own_hs_kills": 3}, RulesConfig()) == "五杀（3 爆头）"
    assert "ACE" in format_save_reason({"own_kills": 5, "map_mode": "competitive"})
    assert "ACE" not in format_save_reason({"own_kills": 5, "map_mode": "casual"})
    assert format_save_reason({"own_kills": 3, "own_hs_kills": 0}, RulesConfig()) == "3 连杀"
    assert format_save_reason({"own_kills": 2, "own_hs_kills": 2, "map_mode": "scrimcomp2v2"}, RulesConfig()) == "搭档 2 连杀（2 爆头）"
    assert format_save_reason({"own_kills": 2, "own_hs_kills": 1, "special_tags": ["KNIFE"]}, RulesConfig()) == "刀杀高光 · 2 杀（1 爆头）"
    assert "刀杀高光" not in format_save_reason(
        {"own_kills": 2, "special_tags": ["KNIFE"]}, RulesConfig(always_save_knife_or_zeus=False)
    )
    assert format_save_reason({"own_kills": 2, "kill_timestamps": [1.0, 1.4]}, RulesConfig(fast_double_kill_window_sec=1.0)) == "2 杀高光 · 极速双杀"
    assert format_save_reason({"own_kills": 3, "trigger_reason": "exit_frag"}, RulesConfig()) == "3 连杀 · 残局补枪"
    assert format_save_reason({"own_kills": 3, "trigger_reason": "round_end"}, RulesConfig()) == "3 连杀"
    assert all(word not in format_save_reason({"own_kills": 3}, RulesConfig()) for word in ("Multi", "Kill", "Reason", "Stats"))


def test_format_highlight_is_four_columns_and_cleans_workshop_map(tmp_path):
    record = {
        "filename": "clip.mp4",
        "saved_at_iso": "2026-12-12T19:03:07",
        "map_name": "workshop/3070244462/aim_botz",
        "round_num": "18",
        "own_kills": 3,
        "own_hs_kills": 1,
        "trim_start_sec": 2,
        "trim_end_sec": 34.4,
    }
    columns = format_highlight(record, tmp_path, RulesConfig())
    assert len(columns) == 4
    assert columns == ("2026-12-12 19:03:07", "Aim Botz · 第 18 回合", "3 连杀（1 爆头）", "32.4 秒")
    assert not any(word in " ".join(columns) for word in ("Stats", "Reason", "Multi-kill"))

    record.pop("trim_start_sec")
    record.pop("trim_end_sec")
    assert format_highlight(record, tmp_path)[3] == "文件已移走"
    assert format_highlight(record, None)[3] == "完整回放"


def test_jsonl_incremental_cache_append_truncate_and_bad_lines(tmp_path):
    path = tmp_path / "highlights.jsonl"
    path.write_text('{"filename":"a"}\nnope\n{"filename":"b"}\n', encoding="utf-8")
    state, records = read_jsonl_incremental(path, limit=100)
    assert [item["filename"] for item in records] == ["a", "b"]

    with patch.object(Path, "open", wraps=Path.open) as open_method:
        cached_state, cached = read_jsonl_incremental(path, state, records)
        assert cached == records
        assert open_method.call_count == 0

    with path.open("a", encoding="utf-8") as stream:
        stream.write('{"filename":"c"}\n')
    appended_state, appended = read_jsonl_incremental(path, state, records)
    assert appended_state[1] > state[1]
    assert [item["filename"] for item in appended] == ["a", "b", "c"]

    path.write_text('{"filename":"replacement"}\n', encoding="utf-8")
    _, replaced = read_jsonl_incremental(path, appended_state, appended)
    assert replaced == [{"filename": "replacement"}]


def test_jsonl_retains_partial_utf8_and_detects_replacement_and_regrowth(tmp_path):
    path = tmp_path / "highlights.jsonl"
    first = b'{"n":1}\n'
    second = '{"name":"录像"}'.encode()
    path.write_bytes(first + second[:-3])
    state, rows = read_jsonl_incremental(path)
    assert rows == [{"n": 1}] and state.complete == len(first)
    with path.open("ab") as stream:
        stream.write(second[-3:])
    state, rows = read_jsonl_incremental(path, state, rows)
    assert rows == [{"n": 1}] and state.complete == len(first)
    with path.open("ab") as stream:
        stream.write(b"\r\n")
    state, rows = read_jsonl_incremental(path, state, rows)
    assert rows == [{"n": 1}, {"name": "录像"}] and state.complete == state.size

    other = path.with_suffix(".new")
    other.write_bytes(path.read_bytes().replace(b'"n":1', b'"n":2'))
    os.utime(other, ns=(state.mtime_ns, state.mtime_ns))
    other.replace(path)
    state, rows = read_jsonl_incremental(path, state, rows)
    assert rows[0] == {"n": 2}
    path.write_bytes(b'{"n":3}\n' * 8)
    _, rows = read_jsonl_incremental(path, state, rows)
    assert rows == [{"n": 3}] * 8


def test_jsonl_startup_reads_only_tail_and_reassembles_chunk_boundaries(tmp_path):
    path = tmp_path / "highlights.jsonl"
    with path.open("wb") as stream:
        stream.seek(5 * 1024 * 1024)
        stream.write(b"\n")
        for n in range(150):
            stream.write((json.dumps({"n": n, "s": "x" * 900}) + "\n").encode())
    with path.open("rb") as stream:
        with patch.object(Path, "open", return_value=stream), patch.object(stream, "read", wraps=stream.read) as read:
            _, rows = read_jsonl_incremental(path)
    assert [r["n"] for r in rows] == list(range(50, 150))
    assert sum(call.args[0] for call in read.call_args_list) <= 128 + 2 * 65536


def test_controller_replaces_snapshot_and_rejects_legacy_health():
    worker = DaemonController(AppConfig(), None, queue.Queue())
    with patch.object(worker, "_request", side_effect=[(404, {}), (200, {"ok": True})]) as request:
        worker._poll()
        worker._poll()
    assert worker.poll_interval == 2.0
    assert [call.args for call in request.call_args_list] == [("/status",), ("/status",)]
    assert worker.events.get_nowait() == ("snapshot", None)
    assert worker.events.empty()
    assert worker.take_snapshot()["daemon"] == "incompatible"
    assert worker.take_snapshot() is None


def test_root_visibility_coalesces_refresh_and_hidden_worker_blocks():
    waits = queue.Queue()

    class Commands(queue.Queue):
        def get(self, block=True, timeout=None):
            waits.put(timeout)
            return super().get(block, timeout)

    worker = DaemonController(AppConfig(), None, queue.Queue())
    worker.commands = Commands()
    worker._poll = Mock()
    window = AutoClipWindow.__new__(AutoClipWindow)
    window.root = Mock()
    window.worker = worker
    window._after, window._destroyed = None, False
    root, child = SimpleNamespace(widget=window.root), SimpleNamespace(widget=object())
    for _ in range(35):
        window._on_map(child)
    assert worker.paused.is_set() and worker.commands.empty()
    for _ in range(35):
        window._on_map(root)
        window._on_unmap(child)
        worker.command("refresh")
    assert worker.commands.qsize() == 1
    window.root.after.assert_called_once()
    worker.start()
    try:
        assert 0 <= waits.get(timeout=2) <= worker.poll_interval
        assert 0 < waits.get(timeout=2) <= worker.poll_interval
        worker._poll.assert_called_once()
        window._on_unmap(root)
        assert waits.get(timeout=2) is None
        window.root.after_cancel.assert_called_once()
        worker.command("refresh")
        window._on_map(child)
        assert worker.commands.empty()
        window._on_map(root)
        assert 0 < waits.get(timeout=2) <= worker.poll_interval
        assert worker._poll.call_count == 2
    finally:
        worker.close()
        worker.join(2)


def test_worker_survives_missing_folder_and_runs_setup_off_tk(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[output]\ntrim_mode="none"')
    worker = DaemonController(load_config(path), path, queue.Queue())
    with (
        patch("autoclip.gui.find_cs2_cfg_dir", side_effect=threading.current_thread),
        patch("autoclip.gui.read_obs_config", return_value=ObsSettings()),
    ):
        worker.start()
        try:
            worker.command("open-folder")
            worker.command("setup")
            assert worker.events.get(timeout=2)[0] == "message"
            kind, value = worker.events.get(timeout=2)
            assert kind == "proposal" and value[2] is worker
            assert worker.is_alive()
        finally:
            worker.close()
            worker.join(2)


def test_closing_dashboard_ends_worker_without_stopping_service():
    controller = DaemonController(AppConfig(), None, queue.Queue())
    with patch.object(controller, "_request", return_value=(200, {"ok": True})) as request:
        controller.start()
        controller.close()
        controller.join(timeout=2)
        assert not controller.is_alive()
        assert all(call.args[0] != "/control/shutdown" for call in request.call_args_list)


def test_daemon_controller_start_stop_bypasses_powershell_and_waits_by_pid(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[gsi]\nauth_token="fixture"')
    config = load_config(path)
    controller = DaemonController(config, path, queue.Queue())
    status = AutoClipService(config, config_path=path).status()
    status.update(pid=42424, live=True, workers=dict.fromkeys(("obs", "clip", "save", "cs2", "recovery"), True))
    responses = [(0, {}), (200, status), (200, status), (200, {"stopping": True})]
    with (
        patch.object(controller, "_request", side_effect=responses) as req,
        patch.object(controller, "_spawn_daemon") as spawn,
        patch.object(controller, "_sync_scheduled_task", return_value=False) as sync_task,
        patch("autoclip.daemon_control._wait_pid_exit", return_value=True) as wait_pid,
    ):
        controller._start()
        assert controller.take_snapshot()["online"]
        controller._stop_daemon()
        assert controller.take_snapshot()["daemon"] == "absent"
    spawn.assert_called_once()
    assert [call.kwargs["enabled"] for call in sync_task.call_args_list] == [True, False]
    assert EXIT_TIMEOUT > 15
    wait_pid.assert_called_once_with(42424, timeout=EXIT_TIMEOUT)
    assert req.call_args.args == (f"/control/shutdown?instance={status['instance_id']}", "POST")


def test_apply_requires_stopped_service_and_unchanged_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[gsi]\nauth_token="fixture"')
    worker = DaemonController(load_config(path), path, queue.Queue())
    with patch.object(worker, "inspect", return_value=Daemon("running")):
        with pytest.raises(OSError, match="running"):
            worker._dispatch(("apply", (None, None, False)))
    path.write_text("[gsi]\nport=40001")
    with patch.object(worker, "inspect", return_value=Daemon("absent")):
        with pytest.raises(ValueError, match="外部更改"):
            worker._dispatch(("apply", (None, None, False)))
    assert load_config(path).gsi.port == 40001


@pytest.mark.skipif(os.name != "nt" and not os.environ.get("DISPLAY"), reason="Tk display unavailable")
def test_real_window_states_geometry_selection_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(DaemonController, "_poll", lambda self: None)
    config = AppConfig()
    window = AutoClipWindow(config, tmp_path / "config.toml")
    try:
        assert window.root.title() == "CS2 高光自动回放"
        assert window.root.minsize() == (window.px(780), window.px(470))
        window.root.geometry(f"{window.px(780)}x{window.px(470)}")
        window.root.update_idletasks()
        fixed_width = sum(window.table.column(name, "width") for name in ("time", "map_round", "duration"))
        assert window.table.column("duration", "width") >= window.table.column("duration", "minwidth")
        assert fixed_width + window.table.column("reason", "width") <= window.table.winfo_width()
        window._snapshot({"online": False, "status": {}, "json_state": (1, 1), "rows": []})
        window.root.update_idletasks()
        assert window.empty_label.winfo_ismapped()
        status = {"obs_connected": True, "replay_buffer_active": False, "last_gsi_age_sec": 16,
                  "current_map": "de_dust2", "current_mode": "competitive", "current_phase": "live",
                  "map_phase": "warmup", "current_round": 18, "current_kills": 3}
        window._snapshot({"online": True, "status": status})
        assert "缓存未开" in window.obs_value_var.get()
        assert "热身" in window.cs2_value_var.get()
        status.update(map_phase="live", replay_buffer_active=True)
        rows = [(name, format_highlight({"filename": name})) for name in ("a.mp4", "b.mp4")]
        with patch.object(Path, "stat", side_effect=AssertionError("disk access on Tk")):
            window._snapshot({"online": True, "status": status, "json_state": (2, 2), "rows": rows[:1]})
            assert "进行中" in window.cs2_sub_var.get()
            assert "缓存已就绪" in window.obs_value_var.get()
            window.table.selection_set(window.table.get_children()[0])
            window._snapshot({"online": True, "status": status, "json_state": (3, 3), "rows": rows})
        assert window.row_file[window.table.selection()[0]] == "a.mp4"
        for button in (window.start_button, window.stop_button, window.play_button, window.locate_button):
            assert button.winfo_exists()
        assert all(text not in window.root.winfo_toplevel().tk.call("wm", "title", window.root._w) for text in ("GSI", "Launch daemon", "/status"))
    finally:
        window.close()
        window.root.update()
