from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from autoclip.config import AppConfig, ConfigError, OutputConfig, RulesConfig, UiConfig, load_config
from autoclip.daemon_control import Daemon, EXIT_TIMEOUT
from autoclip.obs_config_reader import ObsSettings
from autoclip.service import AutoClipService
from autoclip.tray import WindowsTray, _TRAY
from autoclip.gui import (
    AutoClipWindow,
    DaemonController,
    format_highlight,
    format_save_reason,
    format_saved_time,
    read_jsonl_incremental,
    _event_key,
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
    assert format_save_reason({"own_kills": 1, "own_hs_kills": 1, "rule_reasons": ["manual"]}) == "手工现包 · 1 杀高光（1 爆头）"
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

    assert format_highlight(dict(record, achieved_duration_sec=36.21))[3] == "36.2 秒"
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


def test_history_recovers_five_exports_when_index_denied_then_prefers_metadata(tmp_path, monkeypatch):
    directory = tmp_path / "素材E"
    directory.mkdir()
    names = ["20270102_194714_dust2_R11_3K_2HS.mp4", "20270102_194849_dust2_R12_3K_2HS.mp4",
             "20270102_195328_dust2_R16_3K_2HS.mp4", "20270102_214157_mirage_R08_1K.mp4",
             "20270102_222552_dust2_R17_4K_3HS.mp4"]
    for name in names + ["Replay 2027-01-02 22-25-52.mp4", "notes.mp4", names[0] + ".tmp"]:
        (directory / name).write_bytes(b"clip")
    (directory / "20270102_222555_dust2_R18_3K.mp4").mkdir()
    index = directory / "highlights.jsonl"
    record = dict(filename=names[-1], achieved_duration_sec=37.86, rule_reasons=["manual"],
                  kill_offsets_sec=[3, 25])
    index.write_bytes(b"invalid\n" + json.dumps(record).encode() + b"\r\n")
    worker = DaemonController(AppConfig(output=OutputConfig(output_dir=directory)), None, queue.Queue())
    daemon = Daemon("running", {"saved_clips_session": 5})
    original_open = Path.open

    def denied(path, *args, **kwargs):
        if path == index:
            raise PermissionError("denied")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(Path, "open", denied)
        worker._emit_snapshot(daemon)
        snapshot = worker.take_snapshot()
        assert snapshot["status"]["saved_clips_session"] == 5 and "权限" in snapshot["history_warning"]
        assert [name for name, _ in snapshot["rows"]] == names
        assert snapshot["rows"][-1][1][:3] == ("2027-01-02 22:25:52", "Dust2 · 第 17 回合", "4 连杀（3 爆头）")
        assert all(not values[-1] for _, values in snapshot["rows"])
    worker._emit_snapshot(daemon)
    restored = worker.take_snapshot()
    assert not restored["history_warning"] and [name for name, _ in restored["rows"]] == names
    assert restored["rows"][-1][1][2:] == ("手工现包", "37.9 秒", "精简垃圾时间")


def test_history_refresh_bypasses_unchanged_directory_and_index_timestamps(tmp_path):
    worker = DaemonController(AppConfig(output=OutputConfig(output_dir=tmp_path)), None, queue.Queue())
    worker.inspect = lambda: Daemon("absent")
    index = tmp_path / "highlights.jsonl"
    index.write_bytes(b'{"filename":"old.mp4","achieved_duration_sec":12}\n')
    worker._poll()
    worker.take_snapshot()
    worker.events.get_nowait()
    directory_stamp, index_stamp = tmp_path.stat().st_mtime_ns, index.stat().st_mtime_ns
    name = "20270102_222552_aim_botz_R17_1K_KNIFE_2.MKV"
    (tmp_path / name).write_bytes(b"clip")
    index.write_bytes(index.read_bytes().replace(b"12", b"23"))
    os.utime(index, ns=(index_stamp, index_stamp))
    os.utime(tmp_path, ns=(directory_stamp, directory_stamp))
    worker.set_visible(True)
    worker.start()
    try:
        assert worker.events.get(timeout=2) == ("snapshot", None)
        rows = dict(worker.take_snapshot()["rows"])
        assert rows["old.mp4"][3] == "23.0 秒"
        assert rows[name][1:3] == ("Aim Botz · 第 17 回合", "刀杀高光 · 1 杀")
    finally:
        worker.close()
        worker.join(2)


def test_history_merges_new_exports_with_fallback_and_edits_imported_record(tmp_path):
    worker = DaemonController(AppConfig(output=OutputConfig(output_dir=tmp_path)), None, queue.Queue())
    daemon = Daemon("running", {"saved_clips_session": 0})
    worker._emit_snapshot(daemon)
    assert not worker.take_snapshot()["rows"]
    name = "20270102_222552_dust2_R17_4K_3HS.mp4"
    (tmp_path / name).write_bytes(b"clip")
    daemon.status["saved_clips_session"] = 1
    worker._emit_snapshot(daemon)
    assert worker.take_snapshot()["rows"][0][0] == name
    fallback = tmp_path / "highlights.fallback.jsonl"
    record = dict(filename=name, kill_offsets_sec=[3, 27], achieved_duration_sec=30)
    fallback.write_text(json.dumps(record) + "\n")
    worker._emit_snapshot(daemon)
    rows = worker.take_snapshot()["rows"]
    assert len(rows) == 1 and rows[0][1][3:] == ("30.0 秒", "精简垃圾时间")
    with patch("autoclip.gui.compact_highlight") as edit, patch("autoclip.gui._reveal_file"):
        worker._compact(name)
        worker._editor.join(2)
        edit.assert_awaited_once_with(worker.config, record)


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
        patch("autoclip.gui.ensure_replay_sound", return_value="") as check_sound,
    ):
        worker.start()
        try:
            worker.command("open-folder")
            worker.command("setup")
            assert worker.events.get(timeout=2)[0] == "message"
            kind, value = worker.events.get(timeout=2)
            assert kind == "proposal" and value[2] is worker
            check_sound.assert_called_once_with(worker.config.obs)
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
    status.update(pid=42424, live=True, workers={"new_worker": True})
    path.write_text('[gsi]\nauth_token="fixture"\n[obs]\nport=4456')
    responses = [(0, {}), (200, status), (200, status), (200, {"stopping": True})]
    with (
        patch("autoclip.daemon_control.task_state", return_value="enabled"),
        patch.object(controller, "_request", side_effect=responses) as req,
        patch.object(controller, "_spawn_daemon") as spawn,
        patch.object(controller, "_sync_scheduled_task", return_value=False) as sync_task,
        patch("autoclip.daemon_control._wait_pid_exit", return_value=True) as wait_pid,
    ):
        controller._start()
        assert controller.take_snapshot()["online"]
        assert controller.config.obs.port == 4456
        controller._stop_daemon()
        assert controller.take_snapshot()["daemon"] == "absent"
    spawn.assert_called_once()
    assert [call.kwargs["enabled"] for call in sync_task.call_args_list] == [True, False]
    assert EXIT_TIMEOUT > 15
    wait_pid.assert_called_once_with(42424, timeout=EXIT_TIMEOUT)
    assert req.call_args.args == (f"/control/shutdown?instance={status['instance_id']}", "POST")


def test_setup_requires_stopped_service_and_install_reloads_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[gsi]\nauth_token="fixture"')
    worker = DaemonController(load_config(path), path, queue.Queue())
    with patch.object(worker, "inspect", return_value=Daemon("running")):
        with pytest.raises(OSError, match="running"):
            worker._dispatch(("apply", (None, None, False)))
    path.write_text("[gsi]\nport=40001")
    with patch("autoclip.gui.install_gsi") as install:
        worker._install(tmp_path)
        assert install.call_args.args[1].port == 40001
    assert load_config(path).gsi.port == 40001


@pytest.mark.skipif(os.name != "nt" and not os.environ.get("DISPLAY"), reason="Tk display unavailable")
def test_real_window_states_geometry_selection_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(DaemonController, "_poll", lambda self: None)
    config = AppConfig()
    window = AutoClipWindow(config, tmp_path / "config.toml")
    try:
        assert window.root.title() == "CS2 高光自动回放"
        assert not window.root.cget("menu")
        assert window.service_button.instate(["disabled"])
        assert window.root.minsize() == (window.px(780), window.px(470))
        window.root.geometry(f"{window.px(780)}x{window.px(470)}")
        window.root.update_idletasks()
        fixed_width = sum(window.table.column(name, "width") for name in ("time", "map_round", "duration", "action"))
        assert window.table.heading("duration", "text") == "时长 / 大小"
        assert window.table.column("duration", "width") >= window.table.column("duration", "minwidth")
        assert fixed_width + window.table.column("reason", "width") <= window.table.winfo_width()
        window._snapshot({"online": False, "status": {}, "json_state": (1, 1), "rows": []})
        window.root.update_idletasks()
        assert window.empty_label.winfo_ismapped()
        assert not window.alert.winfo_ismapped()
        assert window.service_button.cget("text") == "启动服务"
        with patch.object(window.worker, "start_daemon") as start:
            window.service_button.invoke()
            window.service_button.invoke()
            assert window.service_button.instate(["disabled"])
            assert window.service_button.cget("text") == "启动中…"
            start.assert_called_once()
        window.events.put(("done", "start"))
        window.root.after_cancel(window._after)
        window._drain()
        status = {"obs_connected": True, "replay_buffer_active": False, "last_gsi_age_sec": 16,
                  "current_map": "de_dust2", "current_mode": "competitive", "current_phase": "live",
                  "map_phase": "warmup", "current_round": 18, "current_kills": 3,
                  "gsi_packets": 124, "saved_clips_session": 4}
        window._snapshot({"online": True, "status": status})
        assert "缓存未开" in window.obs_value_var.get()
        assert "热身" in window.cs2_value_var.get()
        assert window.service_sub_var.get() == "本次已保存 4 段"
        assert window.service_button.cget("text") == "● 停止服务"
        assert window.ttk.Style(window.root).lookup(window.service_button.cget("style"), "background") == "#C63029"
        assert window.service_button.instate(["!disabled"])
        window._snapshot({"online": True, "status": dict(status, degraded=True, archive_errors=1)})
        assert window.alert.winfo_manager() == "grid" and "重试" in window.alert.cget("text")
        status.update(map_phase="live", replay_buffer_active=True)
        rows = [(name, format_highlight({"filename": name})) for name in ("a.mp4", "b.mp4")]
        with patch.object(Path, "stat", side_effect=AssertionError("disk access on Tk")):
            window._snapshot({"online": True, "status": status, "json_state": (2, 2), "rows": rows[:1]})
            assert "进行中" in window.cs2_sub_var.get()
            assert "缓存已就绪" in window.obs_value_var.get()
            window.table.selection_set(window.table.get_children()[0])
            window._snapshot({"online": True, "status": status, "json_state": (3, 3), "rows": rows})
        assert window.row_file[window.table.selection()[0]] == "a.mp4"
        assert not window.alert.winfo_manager() and window.count_var.get() == "高光录像 · 2 段"
        with patch.object(window.worker, "stop_daemon") as stop:
            window.service_button.invoke()
            assert window.service_button.cget("text") == "停止中…"
            stop.assert_called_once()
        window.events.put(("done", "stop"))
        window.root.after_cancel(window._after)
        window._drain()
        window._snapshot({"online": False, "daemon": "timeout"})
        assert window.service_button.instate(["disabled"]) and "超时" in window.alert.cget("text")
        window.settings_button.invoke()
        window.root.update_idletasks()
        menu = window.settings_menu
        assert menu.winfo_ismapped() and menu.winfo_x() + menu.winfo_width() <= window.root.winfo_width()
        with patch.object(window, "_operation") as operation:
            menu.winfo_children()[0].invoke()
            operation.assert_called_once_with("preferences")
            assert not menu.winfo_manager()
        window._diagnostic_dialog("后台服务　运行中")
        report = window.root.grab_current()
        text = next(child for child in report.winfo_children() if isinstance(child, window.tk.Text))
        text.tag_add("sel", "1.0", "1.4")
        assert text.get("sel.first", "sel.last") == "后台服务"
        assert any(child.cget("text") == "复制全部" for child in report.winfo_children()
                   if isinstance(child, window.ttk.Button))
        report.destroy()
        window._preferences_dialog("missing")
        preferences = window.root.grab_current()
        children = preferences.winfo_children()
        assert sum(isinstance(child, window.ttk.Spinbox) for child in children) == 2
        checks = [child for child in children if isinstance(child, window.ttk.Checkbutton)]
        assert len(checks) == 3 and checks[-1].cget("text") == "启用系统托盘图标（关闭窗口时最小化到托盘）"
        assert checks[-1].instate(["!selected"])
        checks[-1].invoke()
        mode, sound = [child for child in children if isinstance(child, window.ttk.Combobox)]
        key = preferences.children["hotkey"]
        assert key.cget("text") == "\\"
        assert sound.instate(["readonly"]) and sound.get() == "默认提示音"
        assert tuple(sound.cget("values")) == ("默认提示音", "Steam 警告音")
        assert (sound.winfo_x(), sound.winfo_width()) == (mode.winfo_x(), mode.winfo_width())
        field = window.ttk.Style(window.root).lookup("TCombobox", "fieldbackground", ("readonly",))
        assert field == "#0F0F10"
        for combo in (mode, sound):
            popdown = window.root.tk.call("ttk::combobox::PopdownWindow", str(combo))
            assert str(window.root.tk.call(f"{popdown}.f.l", "cget", "-background")) == field
        sound.current(1)
        next(child for child in children if isinstance(child, window.ttk.Button)
             and child.cget("text") == "清除").invoke()
        assert key.cget("text") == "已禁用"
        with patch.object(window, "_operation") as operation:
            next(child for child in children if isinstance(child, window.ttk.Button)
                 and child.cget("text") == "保存").invoke()
            action, (options, _) = operation.call_args.args[0]
            assert action == "save-preferences" and options["frozen_frame_sound"] == "steam"
            assert options["manual_save_key"] == ""
            assert options["tray_icon"] is (os.name == "nt")
        for button in (window.service_button, window.settings_button, window.play_button, window.locate_button):
            assert button.winfo_exists()
        assert all(text not in window.root.winfo_toplevel().tk.call("wm", "title", window.root._w) for text in ("GSI", "Launch daemon", "/status"))
    finally:
        window.close()
        window.root.mainloop()  # complete the deferred destroy before creating another Tcl interpreter


def test_preferences_keep_secrets_on_disk_and_change_packaged_startup(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[gsi]\nauth_token="fixture"\n[obs]\npassword="disk"\n[rules]\nawp_min_kills=3')
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "runtime-only")
    monkeypatch.setattr("sys.frozen", True, raising=False)
    worker = DaemonController(load_config(path), path, queue.Queue())
    assert worker.config.ui == UiConfig("dark", False)
    worker._dispatch(("theme", "light"))
    assert load_config(path).ui == UiConfig("light", False)
    assert worker.config.obs.frozen_frame_sound == "default"
    assert worker.config.rules.manual_save_key == "\\"
    with patch.object(worker, "set_autostart") as change:
        worker._dispatch(("save-preferences", (dict(kills=4, wingman=1, mode="smart", delete=False,
                                                    folder="new clips", frozen_frame_sound="steam",
                                                    manual_save_key="F8", tray_icon=True), True)))
        change.assert_called_once_with(True)
    assert worker.manage_task and worker.config.rules.min_round_kills == 4
    assert worker.config.rules.wingman_min_round_kills == 1 and worker.config.rules.awp_min_kills == 3
    assert worker.config.output.output_dir == tmp_path / "new clips" and worker.config.output.trim_mode == "smart"
    assert not worker.config.output.delete_raw_replay_after_trim
    assert worker.config.obs.frozen_frame_sound == load_config(path).obs.frozen_frame_sound == "steam"
    assert load_config(path).rules.manual_save_key == "F8"
    assert worker.config.ui == load_config(path).ui == UiConfig("light", True)
    worker._dispatch(("theme", "dark"))
    with pytest.raises(ConfigError, match="ui.theme"):
        worker._dispatch(("theme", "blue"))
    assert load_config(path).ui == UiConfig("dark", True)
    assert "runtime-only" not in path.read_text() and "disk" in path.read_text()
    with pytest.raises(ValueError, match="frozen_frame_sound"):
        worker._dispatch(("save-preferences", (dict(kills=4, wingman=1, mode="smart", delete=False,
                                                    folder="new clips", frozen_frame_sound="invalid"), None)))
    assert load_config(path).obs.frozen_frame_sound == "steam"


def _run_until(root, condition):
    """Pump a real Tk mainloop, including cross-thread virtual events."""
    def check():
        if condition():
            root.quit()
        else:
            root.after(10, check)

    root.after(10, check)
    timeout = root.after(3000, root.quit)
    root.mainloop()
    root.after_cancel(timeout)
    assert condition()


def test_hotkey_recorder_uses_windows_vk_before_ime_or_shifted_keysyms(monkeypatch):
    monkeypatch.setattr("autoclip.gui.sys", SimpleNamespace(platform="win32"))
    assert _event_key(SimpleNamespace(keycode=0xDC, keysym="bar")) == "\\"
    assert _event_key(SimpleNamespace(keycode=0xBE, keysym="??")) == "."
    assert _event_key(SimpleNamespace(keycode=0x60, keysym="0")) == "Num0"
    assert _event_key(SimpleNamespace(keycode=0, keysym="KP_Add")) == "Num+"


@pytest.mark.skipif(os.name != "nt" and not os.environ.get("DISPLAY"), reason="Tk display unavailable")
def test_hotkey_recorder_captures_cancels_and_saves_only_on_confirmation(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[rules]\nmanual_save_key="F8"\n[ui]\ntheme="light"')
    monkeypatch.setattr(DaemonController, "_poll", lambda self: None)
    window = AutoClipWindow(load_config(path), path)
    root = window.root
    try:
        root.update()
        window._preferences_dialog("missing")
        dialog = root.grab_current()
        dialog.focus_force()
        field = dialog.children["hotkey"]
        assert field.cget("text") == "F8"

        def listen():
            field.invoke()
            root.update()
            assert field.focus_get() == field and "Esc" in field.cget("text")

        listen()
        if os.name == "nt":
            field.event_generate("<KeyPress>", keycode=0x60)
            assert field.cget("text") == "Num 0"
        else:
            field.event_generate("<KeyPress-F9>")
            assert field.cget("text") == "F9"
        listen()
        field.event_generate("<KeyPress-Alt_L>")
        assert "Esc" in field.cget("text")
        field.event_generate("<KeyPress-F10>")
        field.event_generate("<KeyRelease-Alt_L>")
        assert field.cget("text") == "Alt + F10"
        listen()
        field.event_generate("<Escape>")
        field.event_generate("<Escape>")  # held key auto-repeat
        field.event_generate("<KeyRelease-Escape>")
        assert dialog.winfo_exists() and field.cget("text") == "Alt + F10"
        listen()
        dialog.focus_set()
        root.update()
        assert field.cget("text") == "Alt + F10"
        listen()
        dialog.event_generate("<ButtonPress-1>", x=3, y=3)
        assert field.cget("text") == "Alt + F10"
        for symbol, expected in [("Delete", "Delete"), ("BackSpace", "Backspace"), ("Tab", "Tab")]:
            listen()
            field.event_generate(f"<KeyPress-{symbol}>")
            assert field.cget("text") == expected
        listen()
        field.event_generate("<Control-Shift-KeyPress-S>")
        assert field.cget("text") == "Ctrl + Shift + S"
        assert load_config(path).rules.manual_save_key == window.config.rules.manual_save_key == "F8"
        with patch.object(window, "_notice"):
            next(child for child in dialog.winfo_children() if isinstance(child, window.ttk.Button)
                 and child.cget("text") == "保存").invoke()
            _run_until(root, lambda: window._operations == 0)
        assert load_config(path).rules.manual_save_key == window.config.rules.manual_save_key == "Ctrl+Shift+S"
    finally:
        window.close()
        root.mainloop()


@pytest.mark.skipif(os.name != "nt" and not os.environ.get("DISPLAY"), reason="Tk display unavailable")
def test_live_theme_switch_preserves_table_and_recolors_status_and_dialogs(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[output]\noutput_dir="."')
    monkeypatch.setattr(DaemonController, "_poll", lambda self: None)
    window = AutoClipWindow(load_config(path), path)
    root, table = window.root, window.table
    try:
        rows = [(str(i), ("时间", "地图", "原因", "21 秒", "精简垃圾时间")) for i in range(20)]
        status = dict(obs_connected=True, replay_buffer_active=True, pending_clips=2, clip_deferred=True)
        window._snapshot(dict(online=True, status=status, rows=rows))
        root.update()
        items = table.get_children()
        table.selection_set(items[8])
        table.yview_moveto(0.25)
        root.update()
        view = table.yview()
        style = window.ttk.Style(root)
        menu = window.settings_menu.winfo_children()
        assert [item.cget("text") if isinstance(item, window.ttk.Button) else "-" for item in menu] == [
            "偏好设置", "切换浅色主题", "运行诊断", "-", "检测并配置本机", "安装 CS2 GSI", "打开配置目录"]
        assert root.cget("background") == "#0F0F10"
        assert str(table.tag_configure("stripe", "background")) == "#141416"
        window._hover(items[7])
        window._hover("")
        assert table.tag_has("stripe", items[7])
        with patch("autoclip.gui._set_titlebar") as titlebar:
            window.settings_button.invoke()
            window.theme_button.invoke()
            _run_until(root, lambda: window.config.ui.theme == "light")
            titlebar.assert_called_with(root, False)
            assert load_config(path).ui.theme == "light" and window.theme_button.cget("text") == "切换深色主题"
            assert window.table is table and table.selection() == (items[8],) and table.yview() == view
            assert root.cget("background") == "#F7F6F3"
            assert window.settings_menu.cget("background") == "#FFFFFF"
            assert str(window._dots[1].cget("foreground")) == "#3F8A4A"
            assert style.lookup("Queue.TLabel", "foreground") == "#B7791F"
            assert str(table.tag_configure("stripe", "background")) == "#F2F0EB"
            button = window._compact_buttons[items[7]]
            assert style.lookup(button.cget("style"), "background") == "#F2F0EB"
            assert style.lookup(button.cget("style"), "foreground") == "#B7791F"
            window._preferences_dialog("missing")
            dialog = root.grab_current()
            titlebar.assert_called_with(dialog, False)
            assert dialog.cget("background") == "#FFFFFF"
            assert style.lookup("TCombobox", "fieldbackground", ("readonly",)) == "#F7F6F3"
            dialog.destroy()
            window.theme_button.invoke()
            _run_until(root, lambda: window.config.ui.theme == "dark")
            titlebar.assert_called_with(root, True)
            assert load_config(path).ui.theme == "dark"
            assert str(window._dots[1].cget("foreground")) == "#8DBF8B"
            assert style.lookup(button.cget("style"), "foreground") == "#E0A24A"
    finally:
        window.close()
        root.mainloop()


@pytest.mark.skipif(os.name != "nt", reason="Win32 notification area")
def test_tray_native_messages_pause_and_restore_once_and_exit_without_stopping(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[output]\noutput_dir="."\n[ui]\ntray_icon=true')
    bind_api = WindowsTray._bind_api
    notifications = Mock(return_value=True)

    def bind_tray(tray):
        bind_api(tray)
        # Use a real HWND, icon and HMENU. Keep the test out of the desktop notification area.
        tray._notify = notifications
        tray._foreground = Mock()
        tray._track = Mock(side_effect=[2, 3])
        tray._append = Mock(wraps=tray._append)
        tray._post = Mock(wraps=tray._post)
        tray._destroy_menu = Mock(wraps=tray._destroy_menu)

    monkeypatch.setattr(WindowsTray, "_bind_api", bind_tray)
    ready = {"obs_connected": True, "replay_buffer_active": True, "ready": True}
    inspect = Mock(return_value=Daemon("running", ready))
    monkeypatch.setattr(DaemonController, "inspect", inspect)
    stop = Mock()
    monkeypatch.setattr(DaemonController, "stop_service", stop)
    window = AutoClipWindow(load_config(path), path)
    root, worker, tray = window.root, window.worker, window._tray
    try:
        _run_until(root, lambda: window._daemon_state == "running")
        hwnd = tray._data.hWnd
        assert tray._data.hIcon == tray._icons["ready"]
        for status in (dict(ready, pending_clips=1), dict(ready, degraded=True), dict(ready, replay_buffer_active=False)):
            window._snapshot(dict(online=True, status=status))
            assert tray._data.hIcon == tray._icons["attention"]
        tray._window_proc(hwnd, tray._taskbar, 0, 0)
        assert notifications.call_args.args[0] == 0  # NIM_ADD after TaskbarCreated
        root.tk.call(root.protocol("WM_DELETE_WINDOW"))
        assert root.state() == "withdrawn" and worker.paused.is_set() and window._after is None
        assert tray._post(hwnd, _TRAY, 1, 0x205)  # WM_RBUTTONUP, select stop
        _run_until(root, lambda: tray._state == "absent" and not tray._busy)
        assert tray._data.hIcon == tray._icons["off"]
        assert [call.args[3] for call in tray._append.call_args_list] == ["显示主窗口", "停止服务", None, "退出 AutoClip"]
        tray._foreground.assert_called_once_with(hwnd)
        tray._post.assert_called_with(hwnd, 0, 0, 0)
        assert worker.paused.is_set() and window._after is None
        inspect.assert_called_once()
        assert tray._post(hwnd, _TRAY, 1, 0x202) and tray._post(hwnd, _TRAY, 1, 0x203)
        _run_until(root, lambda: window._daemon_state == "running" and worker.commands.empty())
        assert root.state() == "normal" and not worker.paused.is_set() and inspect.call_count == 2
        window._request_close()
        assert tray._post(hwnd, _TRAY, 1, 0x205)  # choose exit while running
        root.after(3000, root.quit)
        root.mainloop()
        assert window._destroyed and not worker.is_alive() and not tray._data.hWnd
        assert notifications.call_args.args[0] == 2 and tray._destroy_menu.call_count == 2
        stop.assert_called_once()
    finally:
        window.close()
        root.mainloop()


@pytest.mark.skipif(os.name != "nt", reason="Win32 notification area")
def test_tray_disable_and_failed_add_release_native_resources(tmp_path, monkeypatch):
    bind_api = WindowsTray._bind_api
    trays = []

    def bind_tray(tray):
        bind_api(tray)
        trays.append(tray)
        tray._notify = Mock(return_value=len(trays) == 1)
        for name in ("_delete", "_destroy_icon", "_destroy", "_unregister"):
            setattr(tray, name, Mock(wraps=getattr(tray, name)))

    monkeypatch.setattr(WindowsTray, "_bind_api", bind_tray)
    monkeypatch.setattr(DaemonController, "_poll", lambda self: None)
    config = AppConfig()
    enabled = replace(config, ui=UiConfig(tray_icon=True))
    window = AutoClipWindow(config, tmp_path / "config.toml")
    try:
        assert window._tray is None
        window._apply_config(enabled)
        tray = window._tray
        tray._track = Mock(return_value=0)
        tray._foreground = Mock()
        tray._append = Mock(wraps=tray._append)
        tray.update("absent", False, False)
        tray._menu(tray._data.hWnd)
        assert tray._append.call_args_list[1].args[3] == "启动服务"
        window._apply_config(config)
        assert window._tray is None and window.worker.wake_ui is None
        assert tray._notify.call_args.args[0] == 2
        window._apply_config(enabled)
        assert window._tray is None and "托盘不可用" in window._error
        assert len(trays) == 2
        for tray in trays:
            tray.close()  # idempotent on both the normal and failed paths
            assert tray._delete.call_count == 2 and tray._destroy_icon.call_count == 3
            tray._destroy.assert_called_once()
            tray._unregister.assert_called_once()
            assert not tray._icons and not tray._callback
        window._request_close()
        assert window._destroyed
    finally:
        window.close()
        window.root.mainloop()


@pytest.mark.parametrize("success", [True, False])
def test_editor_reveals_only_successfully_replaced_video(tmp_path, monkeypatch, success):
    path = tmp_path / "config.toml"
    path.write_text('[output]\noutput_dir="."')
    worker = DaemonController(load_config(path), path, queue.Queue())
    name = "a highlight.mp4"
    worker._records = [dict(filename=name)]
    monkeypatch.setattr("autoclip.gui.sys", SimpleNamespace(platform="win32"))
    with (patch("autoclip.gui.compact_highlight", side_effect=None if success else ValueError("failed")),
          patch.object(os, "startfile", create=True) as start):
        worker._compact(name)
        worker._editor.join(2)
        assert not worker._editor.is_alive()
        if success:
            start.assert_called_once_with("explorer.exe", arguments=f'/select,"{tmp_path / name}"', show_cmd=4)
        else:
            start.assert_not_called()


def test_compact_action_requires_existing_eligible_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[output]\noutput_dir="."')
    worker = DaemonController(load_config(path), path, queue.Queue())
    records = [dict(filename=f"{i}.mp4", kill_offsets_sec=times, compacted=i == 2)
               for i, times in enumerate(([3, 23], [4, 6], [2, 30], [3, 23]))]
    for r in records[:3]:
        (tmp_path / r["filename"]).write_bytes(b"clip")
    (tmp_path / "highlights.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    worker._emit_snapshot(Daemon("absent"))
    assert [values[-1] for _, values in worker.take_snapshot()["rows"]] == ["精简垃圾时间", "", "", ""]
    (tmp_path / "0.mp4").unlink()
    worker._emit_snapshot(Daemon("absent"))
    assert not worker.take_snapshot()["rows"][0][1][-1]


@pytest.mark.skipif(os.name != "nt" and not os.environ.get("DISPLAY"), reason="Tk display unavailable")
def test_compaction_buttons_follow_scrolling_and_isolate_playback(tmp_path, monkeypatch):
    monkeypatch.setattr(DaemonController, "_poll", lambda self: None)
    window = AutoClipWindow(AppConfig(), tmp_path / "config.toml")
    try:
        window.root.update()
        table = window.table
        rows = [(f"{i}.mp4", ("时间", "地图", "原因", "21 秒", "精简垃圾时间" if i in {0, 19} else ""))
                for i in range(20)]
        window._snapshot({"online": False, "rows": rows.copy()})
        window.root.update_idletasks()
        first, *_, last = table.get_children()
        assert set(window._compact_buttons) == {first, last}
        button = window._compact_buttons[first]
        assert button.winfo_ismapped() and not window._compact_buttons[last].winfo_ismapped()
        assert button.cget("text") == "精简垃圾时间" and str(button.cget("cursor")) == "hand2"
        assert not table.set(first, "action")
        x, y, width, height = table.bbox(first, "action")
        assert button.winfo_x() + button.winfo_width() // 2 == x + width // 2
        with patch.object(window.worker, "command") as command:
            button.invoke()
            assert window._double_click_row(SimpleNamespace(x=x + 5, y=y + height // 2)) == "break"
            command.assert_called_once_with(("compact", "19.mp4"))
        rows[-1] = ("19.mp4", (*rows[-1][1][:4], "精简中…"))
        window._snapshot({"online": False, "rows": rows.copy()})
        assert button.cget("text") == "精简中…" and button.instate(["disabled"])
        table.yview_moveto(1)
        window.root.update_idletasks()
        assert not button.winfo_ismapped() and window._compact_buttons[last].winfo_ismapped()
        window._snapshot({"online": False, "rows": rows[:-1]})
        assert not button.winfo_exists() and window._compact_buttons[last].instate(["!disabled"])
    finally:
        window.close()
        window.root.mainloop()
