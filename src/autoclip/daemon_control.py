"""Local, identity-checked daemon discovery and graceful lifecycle control."""

from __future__ import annotations

import csv
import ctypes
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import http.client
import json
import mmap
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from .config import AppConfig, GsiConfig
from .instance_lock import InstanceLock

PROTOCOL = "cs2-obs-autoclip/1"
TASK_NAME = "CS2-OBS-AutoClip"
EXIT_TIMEOUT = 22.0


def config_identity(config: AppConfig, path: Path | None) -> str:
    # A running service owns its config path, even after a settings edit.
    location = os.path.normcase(str(path.resolve())) if path else ""
    return hashlib.sha256(location.encode()).hexdigest()


@dataclass(frozen=True)
class Daemon:
    state: str
    status: dict[str, Any] = field(default_factory=dict)

    @property
    def online(self) -> bool:
        return self.state == "running"


def classify(code: int, data: dict[str, Any], expected: str) -> Daemon:
    if code != 200:
        return Daemon({0: "absent", -1: "timeout", -2: "inaccessible", 403: "mismatch"}.get(code, "incompatible"))
    if (not isinstance(data, dict) or data.get("protocol") != PROTOCOL
            or type(data.get("pid")) is not int or not 0 < data["pid"] <= 0xFFFFFFFF
            or type(data.get("live")) is not bool or type(data.get("degraded")) is not bool
            or type(data.get("stopping")) is not bool or (not data["live"] and not data["stopping"])
            or any(type(data.get(key)) is not bool for key in ("ready", "obs_connected", "replay_buffer_active"))
            or not isinstance(data.get("workers"), dict)
            or not all(type(value) is bool for value in data["workers"].values())
            or not isinstance(data.get("instance_id"), str) or len(data["instance_id"]) != 32
            or any(ch not in "0123456789abcdef" for ch in data["instance_id"])
            or not isinstance(data.get("config_id"), str)
            or not isinstance(data.get("capture_counts", {}), dict)
            or any(data.get(key) is not None and not isinstance(data[key], str)
                   for key in ("obs_state", "map_phase"))
            or (data.get("observed_replay_seconds") is not None
                and type(data["observed_replay_seconds"]) not in (int, float))):
        return Daemon("incompatible")
    if data["config_id"] != expected:
        return Daemon("mismatch")
    return Daemon("running" if data["live"] and not data.get("stopping") else "stopping", data)


class _LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _wait_pid_exit(pid: int, timeout: float = 3.0) -> bool:
    """Wait for a process ID to exit without polling TCP ports."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        synchronize = 0x00100000
        wait_object_0 = 0x00000000
        error_invalid_parameter = 87
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(synchronize, 0, int(pid))
        if not handle:
            return ctypes.get_last_error() == error_invalid_parameter
        try:
            wait_ms = max(1, int(timeout * 1000))
            return kernel32.WaitForSingleObject(handle, wait_ms) == wait_object_0
        finally:
            kernel32.CloseHandle(handle)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.03)
    return False


def live_endpoint(config_id: str) -> mmap.mmap | None:
    """Session-local binding expires with the daemon. No credentials on disk."""
    if os.name != "nt":
        return None
    return mmap.mmap(-1, 34, tagname=f"Local\\AutoClip-Control-{config_id}")


class DaemonControl:
    def __init__(self, config: AppConfig, config_path: Path, *, manage_task: bool = False):
        self.config = config
        self._endpoint = config.gsi
        self.config_path = config_path.absolute()
        self.manage_task = manage_task
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalOnly())
        self._daemon: subprocess.Popen | None = None
        self._last_pid: int | None = None

    def _url(self, suffix: str) -> str:
        return f"http://{self._endpoint.host}:{self._endpoint.port}{suffix}"

    def _request(self, suffix: str, method: str = "GET", *, timeout: float = 3.0) -> tuple[int, dict[str, Any]]:
        headers = {
            "Authorization": f"Bearer {self._endpoint.auth_token}",
            "Connection": "close",
        }
        body = b"" if method == "GET" else json.dumps({"auth": {"token": self._endpoint.auth_token}}).encode()
        if method != "GET":
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self._url(suffix), data=body, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                raw = response.read(256 * 1024 + 1)
                if len(raw) > 256 * 1024:
                    return 200, {}
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (ValueError, RecursionError):
                    value = {}
                return int(response.status), value if isinstance(value, dict) else {}
        except urllib.error.HTTPError as error:
            error.close()
            return int(error.code), {}
        except http.client.RemoteDisconnected:
            return -2, {}
        except http.client.HTTPException:
            return 200, {}
        except (urllib.error.URLError, OSError, ValueError) as error:
            cause = getattr(error, "reason", error)
            if isinstance(cause, ConnectionRefusedError):
                return 0, {}
            return (-1 if isinstance(cause, TimeoutError) else -2), {}

    def inspect(self) -> Daemon:
        config_id = config_identity(self.config, self.config_path)
        self._endpoint = self.config.gsi
        code, data = self._request("/status")
        result = classify(code, data, config_id)
        if not result.status and (binding := live_endpoint(config_id)) is not None:
            # The user may have changed even the GSI port or secret. Use the
            # live session's control-only credential for this config path.
            with binding:
                port = int.from_bytes(binding[:2], "little")
                if port:
                    self._endpoint = GsiConfig(port=port, auth_token=binding[2:].hex())
                    result = classify(*self._request("/status"), config_id)
        if result.status:
            self._last_pid = result.status["pid"]
        elif result.state == "absent" and self._last_pid:
            if not _wait_pid_exit(self._last_pid, timeout=0.001):
                return Daemon("stopping")
            self._last_pid = None
        return result

    def require_absent(self, current: Daemon | None = None) -> None:
        current = current or self.inspect()
        if current.state != "absent":
            raise OSError(f"Expected stopped AutoClip, found {current.state}")
        self._check_owner()

    def _check_owner(self) -> None:
        # The daemon retains ownership even after its HTTP listener closes.
        lock = InstanceLock(self.config.output.output_dir, self.config_path)
        lock.acquire()
        lock.close()

    def set_autostart(self, enabled: bool) -> None:
        """A logon preference should never start or stop the current daemon."""
        state = task_state(self.config_path)
        if state not in {"enabled", "disabled", "missing"}:
            raise OSError("无法修改登录启动项，请检查任务计划程序中是否有其他安装的同名任务。")
        if enabled:
            _install_task(self.config_path, watchdog=False)
        elif state != "missing":
            _task("/delete", "/tn", TASK_NAME, "/f")
        if task_state(self.config_path) != ("enabled" if enabled else "missing"):
            raise OSError("Windows 未确认登录启动项的更改。")

    def _sync_scheduled_task(self, *, enabled: bool) -> bool:
        if not self.manage_task or sys.platform != "win32":
            return False
        state = task_state(self.config_path)
        if state in {"missing", "other", "inaccessible"}:
            return False
        if state not in {"enabled", "disabled"}:
            raise OSError(f"Cannot change scheduled task ({state})")
        desired = "enabled" if enabled else "disabled"
        if state != desired:
            _task("/change", "/tn", TASK_NAME, "/enable" if enabled else "/disable")
            if task_state(self.config_path) != desired:
                raise OSError(f"Scheduled task did not become {desired}")
        return True

    def _spawn_daemon(self) -> subprocess.Popen:
        config = self.config_path.resolve()
        env = os.environ.copy()
        executable, args, cwd = _launch_spec(config)
        if getattr(sys, "frozen", False):
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        else:
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(cwd), env.get("PYTHONPATH"))))
        command = [executable, *args]
        return subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))

    def start_service(self, *, install: bool = False) -> Daemon:
        current = self.inspect()
        if not current.online:
            self.require_absent(current)
        if install:
            _install_task(self.config_path)
        scheduled = self._sync_scheduled_task(enabled=True)
        if current.online:
            return current
        if scheduled:
            self._daemon = None
            _task("/run", "/tn", TASK_NAME)
        elif install:
            raise OSError("Scheduled task registration not confirmed")
        else:
            self._daemon = self._spawn_daemon()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            time.sleep(0.1)
            current = self.inspect()
            if current.online:
                return current
            if current.state not in {"absent", "timeout"}:
                break
            if self._daemon is not None and self._daemon.poll() is not None:
                break
        raise OSError(f"Startup not confirmed ({current.state}). Check the daemon log.")

    def stop_service(self, *, uninstall: bool = False) -> None:
        current = self.inspect()
        if current.state not in {"running", "stopping", "absent"}:
            raise OSError(f"Refusing to stop an unverified service ({current.state})")
        # A logon-only task cannot restart the daemon during this session.
        # Keep the preference when stopping manually. The CLI watchdog must
        # still be disabled to prevent its five-minute restart.
        scheduled = False
        if uninstall or not self.manage_task or task_state(self.config_path, watchdog_only=True) != "missing":
            scheduled = self._sync_scheduled_task(enabled=False)
        if current.online:
            instance = current.status["instance_id"]
            code, reply = self._request(f"/control/shutdown?instance={instance}", "POST", timeout=3.0)
            if code != 200 or reply.get("stopping") is not True:
                raise OSError("Shutdown was not acknowledged")
        if current.state != "absent":
            if not self._last_pid or not _wait_pid_exit(self._last_pid, timeout=EXIT_TIMEOUT):
                raise OSError("Daemon exit not confirmed. Pending work may still be flushing.")
            self._last_pid = None
        self._check_owner()
        if uninstall and scheduled:
            if task_state(self.config_path) != "disabled":
                raise OSError("Scheduled task changed before uninstall")
            _task("/delete", "/tn", TASK_NAME, "/f")
            if task_state(self.config_path) != "missing":
                raise OSError("Scheduled task removal not confirmed")


def _launch_spec(config_path: Path) -> tuple[Path, list[str], Path]:
    config = config_path.resolve()
    executable = Path(sys.executable)
    args = ["run", "--config", str(config), "--log-file", str(config.parent / "logs" / "autoclip.log")]
    if getattr(sys, "frozen", False):
        return executable, args, config.parent
    pythonw = executable.with_name("pythonw.exe")
    # Scheduler does not inherit the launcher's PYTHONPATH. -m searches cwd.
    return pythonw if pythonw.is_file() else executable, ["-m", "autoclip", *args], Path(__file__).resolve().parents[1]


def _install_task(config_path: Path, *, watchdog: bool = True) -> None:
    state = task_state(config_path)
    if state not in {"missing", "enabled", "disabled"}:
        raise OSError(f"Cannot register scheduled task ({state})")
    executable, args, cwd = _launch_spec(config_path)
    sid = _task_user()
    task = ET.Element("Task", version="1.2", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task")
    triggers = ET.SubElement(task, "Triggers")
    ET.SubElement(ET.SubElement(triggers, "LogonTrigger"), "UserId").text = sid
    if watchdog:
        timer = ET.SubElement(triggers, "TimeTrigger")
        ET.SubElement(ET.SubElement(timer, "Repetition"), "Interval").text = "PT5M"
        ET.SubElement(timer, "StartBoundary").text = (datetime.now() + timedelta(minutes=5)).isoformat(timespec="seconds")
    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="User")
    ET.SubElement(principal, "UserId").text = sid
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    settings = ET.SubElement(task, "Settings")
    for name, value in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                        ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"),
                        ("ExecutionTimeLimit", "PT0S")):
        ET.SubElement(settings, name).text = value
    retry = ET.SubElement(settings, "RestartOnFailure")
    ET.SubElement(retry, "Interval").text = "PT1M"
    ET.SubElement(retry, "Count").text = "999"
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="User"), "Exec")
    ET.SubElement(action, "Command").text = str(executable)
    ET.SubElement(action, "Arguments").text = subprocess.list2cmdline([*args, "--if-needed"])
    ET.SubElement(action, "WorkingDirectory").text = str(cwd)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "task.xml"
        ET.ElementTree(task).write(path, encoding="utf-16", xml_declaration=True)
        _task("/create", "/tn", TASK_NAME, "/xml", str(path), *([] if state == "missing" else ["/f"]))


def _task_user() -> str:
    try:
        result = subprocess.run(["whoami.exe", "/user", "/fo", "csv", "/nh"], capture_output=True, timeout=8,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as error:
        raise OSError("Scheduled task user lookup timed out") from error
    row = next(csv.reader(result.stdout.decode("oem", errors="replace").splitlines()), [])
    if result.returncode or len(row) != 2 or not row[1].startswith("S-1-"):
        raise OSError("Cannot identify scheduled task user")
    return row[1]


def _task(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(["schtasks.exe", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=8,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as error:
        raise OSError(f"Scheduled task command {args[0]} timed out") from error
    if check and result.returncode:
        raise OSError(f"Scheduled task command {args[0]} failed ({result.returncode})")
    return result


def task_state(config_path: Path, *, watchdog_only: bool = False) -> str:
    if sys.platform != "win32":
        return "unsupported"
    try:
        result = _task("/query", "/tn", TASK_NAME, "/xml", check=False)
        if result.returncode:
            listing = _task("/query", "/fo", "csv", "/nh").stdout.decode("mbcs", errors="replace")
            found = any(row and row[0].lstrip("\\").casefold() == TASK_NAME.casefold()
                        for row in csv.reader(listing.splitlines()))
            return "inaccessible" if found else "missing"
        data = result.stdout
        xml = data.decode("utf-16" if b"\0" in data[:20] else "mbcs")
        root = ET.fromstring(xml)
        if watchdog_only and root.find("./{*}Triggers/{*}TimeTrigger") is None:
            return "missing"
        actions = root.find("./{*}Actions")
        if actions is None or len(actions) != 1 or actions.find("{*}Exec") is None:
            return "other"
        executable, args, cwd = _launch_spec(config_path)
        action = actions[0]
        actual = action.findtext("{*}Arguments", "")
        # The original PowerShell task always quoted both paths.
        legacy = f'-m autoclip run --config "{args[-3]}" --log-file "{args[-1]}"'
        folder = Path(action.findtext("{*}WorkingDirectory", ""))
        if (Path(action.findtext("{*}Command", "")) != executable
                or not ((actual == subprocess.list2cmdline([*args, "--if-needed"]) and folder == cwd)
                        or (actual == legacy and folder == config_path.resolve().parent))):
            return "other"
        return "disabled" if root.findtext("./{*}Settings/{*}Enabled") == "false" else "enabled"
    except (OSError, ValueError, ET.ParseError, subprocess.TimeoutExpired):
        return "inaccessible"
