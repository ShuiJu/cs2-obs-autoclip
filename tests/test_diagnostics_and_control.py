import asyncio
from dataclasses import replace
from pathlib import Path
import socket
import subprocess
import sys
from unittest.mock import AsyncMock, Mock, patch
import xml.etree.ElementTree as ET

import pytest

from autoclip import daemon_control as control, diagnostics as diag
from autoclip.config import AppConfig, GsiConfig, ObsConfig, OutputConfig, load_config
from autoclip.cs2_detector import ProcessState
from autoclip.daemon_control import Daemon, DaemonControl
from autoclip.instance_lock import InstanceLock
from autoclip.obs_config_reader import ObsSettings
from autoclip.obs_ws import ObsConnectionError, ObsIdentificationError
from autoclip.steam_locator import install_gsi


def test_gsi_installation_checks_endpoint_token_and_subscriptions(tmp_path):
    config = GsiConfig(port=40017, auth_token="fixture")
    assert diag.installation(None, config) == "cs2_not_found"
    assert diag.installation(tmp_path, config) == "missing"
    target = install_gsi(tmp_path, config)
    assert diag.installation(tmp_path, config) == "correct"
    assert diag.installation(tmp_path, replace(config, port=40018)) == "wrong_endpoint"
    assert diag.installation(tmp_path, replace(config, auth_token="another")) == "mismatch"
    target.write_bytes(target.read_bytes().replace(b"player_weapons", b"player_match_stats"))
    assert diag.installation(tmp_path, config) == "outdated_subscriptions"


def test_diagnostic_tools_do_not_run_during_game_or_unknown_detection():
    detector = Mock()
    detector.is_running.side_effect = [ProcessState.RUNNING, ProcessState.UNKNOWN, ProcessState.ABSENT]
    with patch.object(diag.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"version 8")) as run:
        assert "deferred" in diag._version("ffmpeg", detector)
        assert "deferred" in diag._version("ffprobe", detector)
        run.assert_not_called()
        assert diag._version("ffprobe", detector) == "version 8"
        assert run.call_args.args[0] == ["ffprobe", "-version"]


def test_diagnostics_cover_capture_health_storage_and_retention(tmp_path, monkeypatch):
    config = AppConfig(gsi=GsiConfig(auth_token="fixture"), output=OutputConfig(output_dir=tmp_path))
    install_gsi(tmp_path, config.gsi)
    settings = ObsSettings(server_password="private", replay_buffer_seconds=120, memory_mb=256,
                           filename_format="static", auto_remux=True, overwrite=True)
    data = dict(workers={"obs": True, "save": False}, degraded=True, obs_connected=True,
                obs_state="BUFFER_INTERRUPTED", observed_replay_seconds=32, last_gsi_age_sec=17,
                pending_clips=4, recovery_pending=2)
    monkeypatch.setattr(diag, "read_obs_config", lambda: settings)
    monkeypatch.setattr(diag, "find_cs2_cfg_dir", lambda: tmp_path)
    monkeypatch.setattr(DaemonControl, "inspect", lambda self: Daemon("running", data))
    monkeypatch.setattr(diag, "probe_obs", AsyncMock(return_value=diag.ObsReport("available", "active", "31.0")))
    monkeypatch.setattr(diag, "task_state", lambda path: "enabled")
    monkeypatch.setattr(diag, "resolve_media_tools", lambda output: (None, None))
    report = asyncio.run(diag.diagnose(config, tmp_path / "config.toml"))
    text = report.text()
    for value in ("correct", "current", "failed save", "31.0", "interrupted", "256 MB", "short coverage",
                  "pending 4", "recovery 2", "fixed name", "automatic remux True", "enabled", "preserve complete"):
        assert value in text
    assert "private" not in text and "fixture" not in text
    assert "回放缓存" in report.summary and "待处理 4 段" in report.summary
    assert "workers" not in report.summary and "private" not in report.summary
    assert [diag.gsi_activity({"last_gsi_age_sec": age}) for age in (None, 16, 30, 60)] == [
        "never", "current", "quiet", "stale"]
    assert [diag.buffer_state({"obs_connected": True, "obs_state": state}) for state in (
        "BUFFER_DISABLED", "BUFFER_STARTING", "BUFFER_INTERRUPTED")] == ["disabled", "starting", "interrupted"]

    remote = replace(config, obs=ObsConfig(host="obs-host", capture_only=True))
    monkeypatch.setattr(diag, "read_obs_config", lambda: pytest.fail("remote OBS read local profile"))
    report = asyncio.run(diag.diagnose(remote, tmp_path / "config.toml"))
    assert "remote capture only" in report.text() and "256 MB" not in report.text()


@pytest.mark.parametrize("error, state", [(ObsConnectionError(), "unreachable"),
                                          (ObsIdentificationError(), "identification_failed")])
def test_preflight_distinguishes_obs_failures_and_never_starts_buffer(error, state):
    with patch.object(diag, "ObsClient") as client:
        client.return_value.__aenter__.side_effect = error
        assert asyncio.run(diag.probe_obs(AppConfig())).connection == state
        assert not client.call_args.args[0].auto_start_replay_buffer


@pytest.mark.parametrize("failure,state", [
    (ConnectionRefusedError(), "absent"), (TimeoutError(), "timeout"), (PermissionError(), "inaccessible")
])
def test_transport_failure_classification_and_launch_guard(tmp_path, failure, state):
    controller = DaemonControl(AppConfig(output=OutputConfig(output_dir=tmp_path)), tmp_path / "app.toml")
    lock = InstanceLock(tmp_path, controller.config_path)
    lock.acquire()
    try:
        with (
            patch.object(controller._opener, "open", side_effect=failure),
            patch.object(controller, "_spawn_daemon") as spawn,
        ):
            assert controller.inspect().state == state
            with pytest.raises(OSError):
                controller.start_service()
            spawn.assert_not_called()
    finally:
        lock.close()


def test_incompatible_service_cannot_be_started_over_or_stopped(tmp_path):
    controller = DaemonControl(AppConfig(), tmp_path / "app.toml")
    with (
        patch.object(controller, "_request", return_value=(200, {"ok": True, "pid": 42})) as request,
        patch.object(controller, "_sync_scheduled_task") as sync,
    ):
        for action in (controller.start_service, controller.stop_service):
            with pytest.raises(OSError, match="incompatible"):
                action()
        assert [call.args for call in request.call_args_list] == [("/status",), ("/status",)]
        sync.assert_not_called()


def test_closed_http_does_not_imply_confirmed_exit(tmp_path):
    controller = DaemonControl(AppConfig(), tmp_path / "app.toml")
    controller._last_pid = 123
    with (
        patch.object(controller, "_request", return_value=(0, {})),
        patch.object(control, "_wait_pid_exit", return_value=False) as wait,
    ):
        assert controller.inspect().state == "stopping"
        with pytest.raises(OSError, match="exit not confirmed"):
            controller.stop_service()
        wait.assert_called_with(123, timeout=control.EXIT_TIMEOUT)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows task scheduler")
def test_task_registration_ownership_and_single_launch(tmp_path, monkeypatch):
    path = tmp_path / "custom config & spaces.toml"
    app = DaemonControl(AppConfig(output=OutputConfig(output_dir=tmp_path)), path, manage_task=True)
    registered = None
    calls = []

    def task(*args, **kwargs):
        nonlocal registered
        calls.append(args[0])
        if args[0] == "/delete":
            registered = None
        elif args[0] == "/create":
            registered = Path(args[args.index("/xml") + 1]).read_bytes()
        elif args[0] == "/query":
            if "/xml" in args and not registered:
                return subprocess.CompletedProcess(args, 1)
            return subprocess.CompletedProcess(args, 0, registered or b"")

    monkeypatch.setattr(control, "_task", task)
    monkeypatch.setattr(control, "_task_user", lambda: "S-1-5-21-1001")
    monkeypatch.setattr(app, "inspect", Mock(side_effect=[Daemon("absent"), Daemon("running")]))
    monkeypatch.setattr(app, "_spawn_daemon", lambda: pytest.fail("started detached copy"))
    assert app.start_service(install=True).online
    assert calls.count("/create") == calls.count("/run") == 1
    cwd = ET.fromstring(registered).findtext("./{*}Actions/{*}Exec/{*}WorkingDirectory")
    assert (Path(cwd) / "autoclip/__main__.py").is_file()
    assert control.task_state(tmp_path / "other.toml") == "other"
    with pytest.raises(OSError, match="did not become disabled"):
        app._sync_scheduled_task(enabled=False)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    registered = None
    app.set_autostart(True)
    task_xml = ET.fromstring(registered)
    assert task_xml.find("./{*}Triggers/{*}LogonTrigger") is not None
    assert task_xml.find("./{*}Triggers/{*}TimeTrigger") is None
    action = task_xml.find("./{*}Actions/{*}Exec")
    assert action.findtext("{*}Command") == sys.executable
    assert action.findtext("{*}Arguments").startswith("run --config ")
    assert Path(action.findtext("{*}WorkingDirectory")) == path.parent
    app.set_autostart(False)
    assert registered is None


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell launcher")
def test_powershell_custom_port_toml_identity_and_real_exit(tmp_path):
    launcher = Path(__file__).resolve().parents[1] / "Run-AutoClip.ps1"
    script = launcher.read_text(encoding="utf-8").lower()
    assert not any(word in script for word in ("43120", "select-string", "stop-process", "stop-scheduledtask"))
    path = tmp_path / "custom settings.toml"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    path.write_text(f"[gsi]\n  auth_token = 'local-fixture' # literal\nport = {port}\n"
                    "[obs]\nport=1\ncapture_only=true\n[output]\ntrim_mode='none'\n")
    app = DaemonControl(load_config(path), path)
    command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher)]
    try:
        assert app.start_service().online
        path.write_text(path.read_text() + "[rules]\nmin_round_kills=4\n")
        result = subprocess.run([*command, "run", "--config", str(path)], cwd=tmp_path,
                                timeout=15, capture_output=True)
        assert result.returncode == 0 and str(port).encode() in result.stdout
        other = tmp_path / "other.toml"
        other.write_bytes(path.read_bytes())
        result = subprocess.run([*command, "stop-bg", "--config", str(other)], cwd=tmp_path,
                                timeout=15, capture_output=True)
        assert result.returncode == 1 and b"mismatch" in result.stderr
        assert app.inspect().online
        changed = path.read_text().replace("local-fixture", "new-value").replace(f"port = {port}", "port = 1")
        path.write_text(changed)
        result = subprocess.run([*command, "stop-bg", "--config", str(path)], cwd=tmp_path,
                                timeout=30, capture_output=True)
        assert result.returncode == 0, result.stderr
    finally:
        app.stop_service()
        if app._daemon:
            assert app._daemon.wait(timeout=5) == 0
