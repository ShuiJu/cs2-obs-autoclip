from __future__ import annotations

import json
import os
from pathlib import Path
import time
from unittest.mock import patch

import pytest

from autoclip.config import AppConfig, RulesConfig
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
    assert format_save_reason({"own_kills": 5, "own_hs_kills": 3}, RulesConfig()) == "五杀 ACE（3 爆头）"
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


def test_daemon_controller_uses_two_second_poll_and_healthz_compatibility(tmp_path):
    config = AppConfig()
    controller = DaemonController(config, None, __import__("queue").Queue())
    responses = {"/status": (404, {}), "/healthz": (200, {})}
    with patch.object(controller, "_request", side_effect=lambda suffix, method="GET": responses[suffix]):
        with patch("autoclip.gui.read_jsonl_incremental", return_value=((1, 1), [])):
            controller._poll()
    assert controller.poll_interval == 2.0
    event = controller.events.get_nowait()
    assert event[0] == "snapshot"
    assert event[1]["online"] is True
    assert event[1]["status"] == {"legacy_healthz": True}


def test_closing_dashboard_ends_worker_without_stopping_service():
    controller = DaemonController(AppConfig(), None, __import__("queue").Queue())
    with patch.object(controller, "_request", return_value=(200, {"ok": True})) as request:
        controller.start()
        controller.close()
        controller.join(timeout=2)
        assert not controller.is_alive()
        assert all(call.args[0] != "/control/shutdown" for call in request.call_args_list)


def test_daemon_controller_start_stop_bypasses_powershell_and_waits_by_pid(tmp_path):
    config = AppConfig()
    script = tmp_path / "Run-AutoClip.ps1"
    script.write_text("", encoding="utf-8")
    controller = DaemonController(config, script, __import__("queue").Queue())
    controller.config_path = tmp_path / "config.toml"

    class FakeProc:
        pid = 42424

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    responses = iter([
        (0, {}),
        (200, {"ok": True, "pid": 42424}),
        (200, {"ok": True, "stopping": True}),
    ])
    with (
        patch.object(controller, "_request", side_effect=lambda suffix, method="GET", **kw: next(responses)) as req,
        patch.object(controller, "_spawn_daemon", return_value=FakeProc()) as spawn,
        patch.object(controller, "_sync_scheduled_task", return_value=FakeProc()) as sync_task,
        patch("autoclip.gui._wait_pid_exit", return_value=True) as wait_pid,
        patch("autoclip.gui.read_jsonl_incremental", return_value=((1, 1), [])),
    ):
        controller._start()
        controller._stop_daemon()

    assert spawn.call_count == 1
    assert [call.kwargs["enabled"] for call in sync_task.call_args_list] == [True, False]
    wait_pid.assert_called_once_with(42424, timeout=3.0)
    assert req.call_count == 3
    events = []
    while not controller.events.empty():
        events.append(controller.events.get_nowait())
    snapshots = [payload for kind, payload in events if kind == "snapshot"]
    assert [snap["online"] for snap in snapshots] == [True, False]


@pytest.mark.skipif(os.name != "nt" and not os.environ.get("DISPLAY"), reason="Tk display unavailable")
def test_real_window_states_geometry_selection_and_cleanup(tmp_path):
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
        window._snapshot({"online": False, "status": {}, "json_state": (1, 1), "records": []})
        window.root.update_idletasks()
        assert window.empty_label.winfo_ismapped()
        window._snapshot({
            "online": True,
            "status": {"obs_connected": True, "replay_buffer_active": True, "last_gsi_age_sec": 1,
                       "current_map": "de_dust2", "current_mode": "competitive", "current_phase": "live",
                       "current_round": 18, "current_kills": 3},
            "json_state": (2, 2),
            "records": [{"filename": "a.mp4", "map_name": "de_dust2", "round_num": 18, "own_kills": 3}],
        })
        item = window.table.get_children()[0]
        window.table.selection_set(item)
        window._snapshot({
            "online": True, "status": {"obs_connected": True, "replay_buffer_active": True, "last_gsi_age_sec": 1},
            "json_state": (3, 3), "records": [{"filename": "a.mp4", "map_name": "de_dust2", "round_num": 18, "own_kills": 3},
                                                {"filename": "b.mp4", "map_name": "de_dust2", "round_num": 19, "own_kills": 5}],
        })
        assert window.row_file[window.table.selection()[0]] == "a.mp4"
        for button in (window.start_button, window.stop_button, window.play_button, window.locate_button):
            assert button.winfo_exists()
        assert all(text not in window.root.winfo_toplevel().tk.call("wm", "title", window.root._w) for text in ("GSI", "Launch daemon", "/status"))
    finally:
        window.close()
        window.root.update()
