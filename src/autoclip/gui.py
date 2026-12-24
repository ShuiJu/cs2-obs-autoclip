"""Standard-library dark dashboard for the AutoClip daemon.

Tk is kept on the main thread.  HTTP, JSONL and process work are performed by
one worker so a stopped daemon or unavailable OBS never freezes the window.
"""

from __future__ import annotations

import ctypes
from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any
import urllib.error
import urllib.request

from .clipper import resolve_media_tools
from .config import AppConfig, RulesConfig, ensure_auth_token, load_config, local_settings, refresh_local_settings
from .obs_config_reader import read_obs_config
from .steam_locator import GSI_FILENAME, find_cs2_cfg_dir, install_gsi


_MAP_NAMES = {
    "de_ancient": "Ancient",
    "de_anubis": "Anubis",
    "de_dust2": "Dust2",
    "de_inferno": "Inferno",
    "de_mirage": "Mirage",
    "de_nuke": "Nuke",
    "de_overpass": "Overpass",
    "de_train": "Train",
    "de_vertigo": "Vertigo",
    "de_office": "Office",
    "de_italy": "Italy",
    "cs_office": "Office",
    "cs_italy": "Italy",
    "ancient": "Ancient",
    "anubis": "Anubis",
    "dust2": "Dust2",
    "inferno": "Inferno",
    "mirage": "Mirage",
    "nuke": "Nuke",
    "overpass": "Overpass",
    "train": "Train",
    "vertigo": "Vertigo",
}
_FILENAME_TIME = re.compile(r"(?<!\d)(?P<date>\d{8})_(?P<time>\d{6})(?!\d)")


def _display_map(value: object) -> str:
    """Turn a CS2 map id, including a workshop path, into a short name."""
    raw = str(value or "").strip()
    if not raw:
        return "未知地图"
    raw = raw.replace("\\", "/").rsplit("/", 1)[-1]
    lower = raw.lower()
    if lower in _MAP_NAMES:
        return _MAP_NAMES[lower]
    for prefix in ("de_", "cs_"):
        if lower.startswith(prefix):
            raw = raw[len(prefix):]
            break
    return raw.replace("_", " ").title()


def _as_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None


def _format_datetime(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S") if value.tzinfo else value.strftime("%Y-%m-%d %H:%M:%S")


def format_saved_time(record: Mapping[str, Any], output_dir: Path | str | None = None) -> str:
    """Choose and format ISO, filename, file-mtime, or real Unix time metadata."""
    saved_iso = _as_datetime(record.get("saved_at_iso"))
    if saved_iso is not None:
        return _format_datetime(saved_iso)

    filename = str(record.get("filename") or "")
    match = _FILENAME_TIME.search(Path(filename).name)
    if match:
        try:
            stamp = datetime.strptime(
                f"{match.group('date')}_{match.group('time')}", "%Y%m%d_%H%M%S"
            )
        except ValueError:
            stamp = None
        if stamp is not None:
            return _format_datetime(stamp)

    if output_dir is not None and filename:
        try:
            modified = (Path(output_dir) / Path(filename).name).stat().st_mtime
            return _format_datetime(datetime.fromtimestamp(modified).astimezone())
        except (OSError, ValueError, OverflowError):
            pass

    epoch = record.get("saved_at")
    # Values from monotonic() are intentionally rejected: they are not wall time.
    if type(epoch) in (int, float) and math.isfinite(float(epoch)) and float(epoch) > 1_000_000_000:
        try:
            return _format_datetime(datetime.fromtimestamp(float(epoch)).astimezone())
        except (OSError, OverflowError, ValueError):
            pass
    return "未知时间"


def _rule_value(rules: object | None, name: str, default: object) -> object:
    if isinstance(rules, Mapping):
        return rules.get(name, default)
    return getattr(rules, name, default)


def _reason_key(value: object) -> str:
    return str(value).strip().lower().replace("-", "_").replace(" ", "_")


def _integer(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.strip():
        try:
            result = int(value.strip())
        except ValueError:
            return None
        return result if result >= 0 else None
    return None


def _keys(value: object) -> set[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Iterable) or isinstance(value, (bytes, Mapping)):
        return set()
    return {_reason_key(item) for item in value}


def format_save_reason(record: Mapping[str, Any], rules: object | None = None) -> str:
    """Return a compact, entirely Chinese explanation for a saved highlight."""
    reasons = _keys(record.get("rule_reasons"))
    kills = _integer(record.get("own_kills"))
    headshots = _integer(record.get("own_hs_kills"))
    mode = _reason_key(record.get("map_mode") or record.get("mode") or "")
    wingman = mode in {"wingman", "scrimcomp2v2"}
    try:
        normal_threshold = int(_rule_value(rules, "min_round_kills", 3))
    except (TypeError, ValueError):
        normal_threshold = 3
    try:
        wingman_threshold = int(_rule_value(rules, "wingman_min_round_kills", 2))
    except (TypeError, ValueError):
        wingman_threshold = 2

    main: str | None = None
    if "ace" in reasons or (kills is not None and kills >= 5):
        main = "五杀 ACE"
    elif wingman and ("wingman" in reasons or (kills is not None and kills >= wingman_threshold)):
        main = f"搭档 {kills} 连杀" if kills is not None else "搭档模式高光"
    elif "multi_kill" in reasons or (kills is not None and kills >= normal_threshold):
        main = f"{kills} 连杀" if kills is not None else "连杀高光"

    always_special = bool(_rule_value(rules, "always_save_knife_or_zeus", True))
    tags = _keys(record.get("special_tags"))
    labels: list[str] = []
    if always_special and "knife" in tags:
        labels.append("刀杀高光")
    if always_special and "zeus" in tags:
        labels.append("电击枪高光")

    fast_double = "fast_double" in reasons
    if not fast_double:
        try:
            window = float(_rule_value(rules, "fast_double_kill_window_sec", 0.0))
            times = [float(item) for item in record.get("kill_timestamps", [])]
            fast_double = window > 0 and any(
                later - earlier <= window for earlier, later in zip(times, times[1:])
            )
        except (TypeError, ValueError, OverflowError):
            fast_double = False
    if main:
        labels.insert(0, main)
    elif labels and kills is not None and kills > 0:
        if labels == ["极速双杀"]:
            labels.insert(0, f"{kills} 杀高光")
        else:
            labels.append(f"{kills} 杀")
    elif not labels and kills is not None and kills > 0:
        labels.append(f"{kills} 杀高光")

    if fast_double:
        labels.append("极速双杀")

    if headshots is not None and headshots > 0:
        if labels:
            labels[-1] += f"（{headshots} 爆头）"
        else:
            labels.append(f"{headshots} 爆头")

    trigger = _reason_key(record.get("trigger_reason") or "")
    if trigger == "exit_frag":
        labels.append("残局补枪")
    elif trigger in {"buffer_overflow", "round_boundary"}:
        labels.append("超长局保护")
    return " · ".join(labels) or "普通高光"


def _numeric_pair(record: Mapping[str, Any]) -> tuple[float, float] | None:
    try:
        start = float(record.get("trim_start_sec"))
        end = float(record.get("trim_end_sec"))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(start) or not math.isfinite(end) or end <= start:
        return None
    return start, end


def format_highlight(
    record: Mapping[str, Any],
    output_dir: Path | str | None = None,
    rules: object | None = None,
) -> tuple[str, str, str, str]:
    """Return the four user-facing columns for one saved highlight."""
    stamp = format_saved_time(record, output_dir)
    map_name = _display_map(record.get("map_name"))
    round_num = record.get("round_num")
    try:
        valid_round = round_num is not None and str(round_num).strip() != "" and int(round_num) > 0
    except (TypeError, ValueError):
        valid_round = False
    map_round = f"{map_name} · 第 {int(round_num)} 回合" if valid_round else map_name

    duration = _numeric_pair(record)
    if duration is not None:
        duration_text = f"{duration[1] - duration[0]:.1f} 秒"
    else:
        filename = str(record.get("filename") or "")
        if output_dir is None:
            duration_text = "完整回放"
        elif filename:
            try:
                size = (Path(output_dir) / Path(filename).name).stat().st_size
            except (OSError, ValueError):
                duration_text = "文件已移走"
            else:
                duration_text = f"{size / (1024 * 1024):.1f} MB"
        else:
            duration_text = "完整回放"
    return stamp, map_round, format_save_reason(record, rules), duration_text


def read_jsonl_incremental(
    path: Path,
    previous: tuple[int, int] = (0, 0),
    previous_records: Iterable[Mapping[str, Any]] = (),
    limit: int = 100,
) -> tuple[tuple[int, int], list[dict[str, Any]]]:
    """Read only appended JSONL bytes when possible and ignore malformed lines."""
    path = Path(path)
    if limit <= 0:
        return (0, 0), []
    try:
        info = path.stat()
    except OSError:
        return (0, 0), list(previous_records)[-limit:]
    current = (int(info.st_mtime_ns), int(info.st_size))
    old_records = list(previous_records)
    if current == previous:
        return current, old_records[-limit:]
    incremental = previous[1] >= 0 and current[1] > previous[1]
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            if incremental:
                stream.seek(previous[1])
            text = stream.read()
    except (OSError, ValueError):
        return previous, old_records[-limit:]
    records = old_records if incremental else []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(item, dict):
            records.append(item)
    return current, records[-limit:]


read_highlights = read_jsonl_incremental


_SCHEDULED_TASK_NAME = "CS2-OBS-AutoClip"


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
        except OSError:
            return True
        time.sleep(0.03)
    return False


class _Worker(threading.Thread):
    """HTTP/filesystem/process worker; no Tk objects are touched here."""

    poll_interval = 2.0

    def __init__(self, config: AppConfig, script: Path | None, events: queue.Queue[tuple[str, Any]]) -> None:
        super().__init__(name="autoclip-gui-worker", daemon=True)
        self.config = config
        self.script = script
        self.events = events
        self.commands: queue.Queue[Any] = queue.Queue()
        self.stop_event = threading.Event()
        self.paused = threading.Event()
        self._daemon: subprocess.Popen[Any] | None = None
        self._last_pid: int | None = None
        self._json_state = (0, 0)
        self._records: list[dict[str, Any]] = []
        self._config_path = Path("config.toml")
        # Bypass Windows system/environment proxies for loopback daemon requests.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def command(self, value: Any) -> None:
        if not self.stop_event.is_set():
            self.commands.put(value)

    def start_daemon(self) -> None:
        self.command("start")

    def stop_daemon(self) -> None:
        self.command("stop")

    def close(self) -> None:
        self.stop_event.set()
        self.commands.put("wake")

    def _emit(self, kind: str, value: Any) -> None:
        if not self.stop_event.is_set():
            self.events.put((kind, value))

    def _url(self, suffix: str) -> str:
        return f"http://{self.config.gsi.host}:{self.config.gsi.port}{suffix}"

    def _request(self, suffix: str, method: str = "GET", *, timeout: float = 0.25) -> tuple[int, dict[str, Any]]:
        headers = {
            "Authorization": f"Bearer {self.config.gsi.auth_token}",
            "Connection": "close",
        }
        body = b"" if method == "GET" else json.dumps({"auth": {"token": self.config.gsi.auth_token}}).encode()
        if method != "GET":
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self._url(suffix), data=body, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                raw = response.read(256 * 1024)
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeError):
                    value = {}
                return int(response.status), value if isinstance(value, dict) else {}
        except urllib.error.HTTPError as error:
            return int(error.code), {}
        except (urllib.error.URLError, OSError, TimeoutError, ValueError):
            return 0, {}

    def _emit_snapshot(self, online: bool, status: dict[str, Any]) -> None:
        pid = _integer(status.get("pid")) if online else None
        self._last_pid = pid if online else None
        self._json_state, self._records = read_jsonl_incremental(
            self.config.output.output_dir / "highlights.jsonl", self._json_state, self._records
        )
        self._emit("snapshot", {"online": online, "status": status, "json_state": self._json_state, "records": self._records})

    def _poll(self) -> None:
        status_code, status = self._request("/status")
        if status_code == 404:
            health_code, _ = self._request("/healthz")
            if health_code == 200:
                status_code, status = health_code, {"legacy_healthz": True}
        online = status_code == 200 and bool(status.get("ok", True))
        self._emit_snapshot(online, status)

    @staticmethod
    def _creation_flags() -> int:
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)

    @staticmethod
    def _detached_flags() -> int:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return flags

    def _sync_scheduled_task(self, *, enabled: bool) -> subprocess.Popen[Any] | None:
        """Toggle the Windows Scheduled Task asynchronously without spawning PowerShell."""
        if sys.platform != "win32" or self.script is None or not self.script.is_file():
            return None
        flag = "/enable" if enabled else "/disable"
        try:
            return subprocess.Popen(
                ["schtasks.exe", "/change", "/tn", _SCHEDULED_TASK_NAME, flag],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=self._creation_flags(),
            )
        except OSError:
            return None

    def _spawn_daemon(self) -> subprocess.Popen[Any]:
        cwd = Path.cwd()
        env: dict[str, str] | None = None
        if getattr(sys, "frozen", False):
            config_path = self.config_path.resolve()
            cwd = config_path.parent
            command = [sys.executable, "run", "--config", str(config_path),
                       "--log-file", str(cwd / "logs" / "autoclip.log")]
            env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        else:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            executable = pythonw if pythonw.is_file() else Path(sys.executable)
            command = [str(executable), "-m", "autoclip", "run", "--config", str(self.config_path)]
        if self.script is not None and self.script.is_file():
            project_root = self.script.parent
            cwd = project_root
            command.extend(["--log-file", str(project_root / "logs" / "autoclip.log")])
            src_dir = project_root / "src"
            if src_dir.is_dir():
                env = os.environ.copy()
                old_pythonpath = env.get("PYTHONPATH", "")
                env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{old_pythonpath}" if old_pythonpath else str(src_dir)
        return subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=self._detached_flags(),
            close_fds=True,
        )

    def _start(self) -> None:
        self._emit("message", ("switching", "正在启动服务…"))
        status_code, status = self._request("/status", timeout=0.12)
        if status_code == 200 and bool(status.get("ok", True)):
            self._sync_scheduled_task(enabled=True)
            self._emit_snapshot(True, status)
            return
        try:
            self._daemon = self._spawn_daemon()
        except OSError as error:
            self._emit("message", ("error", f"启动服务失败：{error}"))
            self._emit_snapshot(False, {})
            return
        self._sync_scheduled_task(enabled=True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not self.stop_event.is_set():
            status_code, status = self._request("/status", timeout=0.08)
            if status_code == 200 and bool(status.get("ok", True)):
                self._emit_snapshot(True, status)
                return
            if self._daemon is not None and self._daemon.poll() is not None:
                break
            time.sleep(0.03)
        self._poll()

    def _stop_daemon(self) -> None:
        self._emit("message", ("switching", "正在停止服务…"))
        pid = self._last_pid
        if pid is None and self._daemon is not None and self._daemon.poll() is None:
            pid = self._daemon.pid
        if pid is None:
            code, status = self._request("/status", timeout=0.15)
            if code == 200:
                pid = _integer(status.get("pid"))
        # Disable the scheduled task concurrently so the 5m watchdog cannot revive the daemon.
        task_proc = self._sync_scheduled_task(enabled=False)
        self._request("/control/shutdown", "POST", timeout=0.8)
        exited = False
        if pid is not None:
            exited = _wait_pid_exit(pid, timeout=3.0)
        if not exited:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not self.stop_event.is_set():
                if self._request("/healthz", timeout=0.1)[0] != 200:
                    exited = True
                    break
                time.sleep(0.04)
        if not exited and self._daemon is not None and self._daemon.poll() is None:
            self._daemon.terminate()
            try:
                self._daemon.wait(timeout=1.0)
                exited = True
            except subprocess.TimeoutExpired:
                pass
        if task_proc is not None:
            try:
                task_proc.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                pass
        if exited:
            self._emit_snapshot(False, {})
        else:
            self._poll()

    @property
    def config_path(self) -> Path:
        return self._config_path

    @config_path.setter
    def config_path(self, value: Path) -> None:
        self._config_path = Path(value)

    def run(self) -> None:
        next_poll = 0.0
        while not self.stop_event.is_set():
            try:
                command = self.commands.get(timeout=0.15)
            except queue.Empty:
                command = ""
            immediate = False
            if command == "start":
                self._start()
                next_poll = time.monotonic() + self.poll_interval
                continue
            if command == "stop":
                self._stop_daemon()
                next_poll = time.monotonic() + self.poll_interval
                continue
            if isinstance(command, AppConfig):
                self.config = command
                self._json_state, self._records = (0, 0), []
                immediate = True
            elif command == "refresh":
                immediate = True
            elif command == "open-folder":
                self._open_folder()
            elif command == "open-clip":
                self._open_clip()
            elif isinstance(command, tuple) and command and command[0] == "open-clip":
                self._open_clip(str(command[1]) if len(command) > 1 else None)
            if self.stop_event.is_set():
                break
            now = time.monotonic()
            if immediate or (not self.paused.is_set() and now >= next_poll):
                if not self.paused.is_set():
                    self._poll()
                next_poll = time.monotonic() + self.poll_interval

    def _open_folder(self) -> None:
        _open_path(self.config.output.output_dir)

    def _open_clip(self, filename: str | None = None) -> None:
        if filename is None and self._records:
            filename = self._records[-1].get("filename")
        if filename:
            _open_path(self.config.output.output_dir / Path(str(filename)).name)


DaemonController = _Worker


def _open_path(path: Path) -> None:
    path = Path(path)
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _set_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("CS2.OBS.AutoClip.GUI")
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def _set_dark_titlebar(root: Any) -> None:
    if sys.platform != "win32":
        return
    try:
        root.update_idletasks()
        user32 = ctypes.windll.user32
        raw_hwnd = root.winfo_id()
        hwnd = ctypes.c_void_p(user32.GetAncestor(raw_hwnd, 2) or raw_hwnd)
        enabled = ctypes.c_int(1)
        dwm = ctypes.windll.dwmapi.DwmSetWindowAttribute
        for attribute in (20, 19):
            if dwm(hwnd, attribute, ctypes.byref(enabled), ctypes.sizeof(enabled)) == 0:
                break
    except (AttributeError, OSError, TypeError):
        pass


def _format_uptime_cn(value: object) -> str:
    try:
        seconds = max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return ""
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} 小时" if not minutes else f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分钟"


def _pending_clip_text(status: Mapping[str, Any]) -> str:
    """Return the separate queue line shown only while work remains."""
    pending = _integer(status.get("pending_clips")) or 0
    if pending <= 0:
        return ""
    if bool(status.get("clip_processing")):
        return f"正在无损剪辑 · 剩余 {pending} 段"
    if bool(status.get("clip_deferred")):
        return f"{pending} 段待剪辑 · 退出 CS2 后开始"
    return f"准备无损剪辑 · 共 {pending} 段"


_MODE_NAMES = {
    "competitive": "竞技模式",
    "premier": "优先模式",
    "scrimcomp5v5": "优先模式",
    "wingman": "搭档模式",
    "scrimcomp2v2": "搭档模式",
    "casual": "休闲模式",
    "deathmatch": "死斗模式",
    "custom": "自定义/练枪",
}
_MODE_CANONICAL = {"scrimcomp2v2": "wingman", "scrimcomp5v5": "premier"}


class AutoClipWindow:
    def __init__(self, config: AppConfig, config_path: Path) -> None:
        import tkinter as tk
        from tkinter import ttk

        _set_dpi_awareness()
        self.tk = tk
        self.ttk = ttk
        self.config = config
        self.config_path = Path(config_path)
        self.root = tk.Tk()
        try:
            dpi_scale = max(1.0, float(self.root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            dpi_scale = 1.0
        self.dpi_scale = dpi_scale
        self.px = lambda value: int(round(value * dpi_scale))
        self.root.title("CS2 高光自动回放")
        self.root.geometry(f"{self.px(900)}x{self.px(560)}")
        self.root.minsize(self.px(780), self.px(470))
        self.root.configure(bg="#12151C")
        project_dir = Path(__file__).resolve().parents[2]
        resource_dir = Path(getattr(sys, "_MEIPASS", project_dir))
        icon_file = resource_dir / "assets" / "autoclip.ico"
        if icon_file.is_file():
            try:
                self.root.iconbitmap(default=str(icon_file))
            except tk.TclError:
                pass
        _set_dark_titlebar(self.root)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        script = project_dir / "Run-AutoClip.ps1"
        try:
            use_script = (not getattr(sys, "frozen", False) and script.is_file()
                          and self.config_path.resolve() == (script.parent / "config.toml").resolve())
        except OSError:
            use_script = False
        self.worker = _Worker(config, script if use_script else None, self.events)
        self.worker.config_path = self.config_path
        self._after: str | None = None
        self._close_after: str | None = None
        self._destroyed = False
        self._switching = False
        self.row_file: dict[str, str] = {}
        self._last_json_state: tuple[int, int] = (-1, -1)
        self._last_records: list[dict[str, Any]] = []
        self.status_var = tk.StringVar(value="● 已停止")
        self.detail_var = tk.StringVar(value="自动回放已暂停，点击右侧「启动服务」恢复值守")
        self.service_value_var = tk.StringVar(value="未运行")
        self.service_sub_var = tk.StringVar(value="服务已停止，对局高光暂不会自动保存")
        self.obs_value_var = tk.StringVar(value="未检测")
        self.obs_sub_var = tk.StringVar(value="启动后台服务后自动连接 OBS")
        self.cs2_value_var = tk.StringVar(value="暂无活跃对局")
        self.cs2_sub_var = tk.StringVar(value="进入 CS2 对局后自动显示地图与连杀")
        self.count_var = tk.StringVar(value="近期高光录像（共 0 段 · 双击直接播放）")
        menu = tk.Menu(self.root)
        settings = tk.Menu(menu, tearoff=False)
        settings.add_command(label="检测并配置本机…", command=self._setup_machine)
        settings.add_command(label="安装 CS2 GSI", command=self._install_gsi)
        settings.add_command(label="打开配置目录", command=lambda: _open_path(self.config_path.resolve().parent))
        menu.add_cascade(label="设置", menu=settings)
        self.root.configure(menu=menu)
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Unmap>", self._on_unmap)
        self.root.bind("<Map>", self._on_map)
        self.worker.start()
        self._after = self.root.after(250, self._drain)

    def _setup_machine(self) -> None:
        from tkinter import messagebox

        title = "检测并配置本机"
        settings = read_obs_config()
        proposed = local_settings(self.config, settings)
        directory = find_cs2_cfg_dir()
        lines = []
        if proposed.obs.follow_local_settings and proposed.obs.host == "127.0.0.1":
            if settings.server_enabled is not True:
                lines.append("请在 OBS → 工具 → WebSocket 服务器设置中启用服务。")
            else:
                lines.append(f"OBS WebSocket：已启用，端口 {proposed.obs.port}")
            if settings.replay_enabled is not True:
                lines.append("请在 OBS → 设置 → 输出中启用回放缓存。")
            else:
                lines.append(f"回放缓存：{proposed.obs.replay_buffer_seconds:g} 秒（建议 180 秒）")
            lines.append("启动时跟随本机 OBS 的端口、密码和缓存时长。")
        else:
            lines.append("保留自定义 OBS 服务器设置。")
        missing_tools = proposed.output.trim_mode != "none" and not all(resolve_media_tools(proposed.output))
        if proposed.output.trim_mode != "none":
            lines.append("未找到完整的 FFmpeg 工具，将保留整段回放。" if missing_tools else "FFmpeg 和 FFprobe 已就绪。")
        lines.append(f"高光目录：{proposed.output.output_dir.absolute()}")
        if directory is None:
            lines.append("未找到 CS2，可在「设置 → 安装 CS2 GSI」手动选择目录。")
        else:
            action = "更新" if (directory / GSI_FILENAME).exists() else "安装"
            lines.append(f"将{action} AutoClip 的 GSI 配置：\n{directory}")
        lines.append("\n应用以上配置？不会修改 OBS 设置或其他 GSI 文件。")
        if not messagebox.askyesno(title, "\n".join(lines), parent=self.root):
            return
        try:
            self.config = refresh_local_settings(self.config_path, settings)
            self._last_json_state = (-1, -1)
            self.worker.command(self.config)
        except (OSError, ValueError) as error:
            messagebox.showerror(title, str(error), parent=self.root)
            return
        if directory is not None:
            self._install_gsi(directory)
        else:
            messagebox.showinfo(title, "本机配置已保存。请安装 CS2 GSI 后启动服务。", parent=self.root)
        if missing_tools and sys.platform == "win32":
            self._offer_ffmpeg()

    def _offer_ffmpeg(self) -> None:
        from tkinter import messagebox

        title = "安装 FFmpeg"
        winget = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Microsoft/WindowsApps/winget.exe"
        if not winget.is_file():
            messagebox.showinfo(title, "请安装 FFmpeg 和 FFprobe 并加入 PATH，或在 config.toml 中指定路径。", parent=self.root)
            return
        if messagebox.askyesno(title, "是否打开 WinGet 联网安装 Gyan.FFmpeg.Essentials？\n安装完成后可重新检测本机。", parent=self.root):
            try:
                subprocess.Popen([str(winget), "install", "--id", "Gyan.FFmpeg.Essentials", "--exact",
                                  "--source", "winget", "--scope", "user"], creationflags=subprocess.CREATE_NEW_CONSOLE)
            except OSError as error:
                messagebox.showerror(title, str(error), parent=self.root)

    def _install_gsi(self, directory: Path | None = None) -> None:
        from tkinter import filedialog, messagebox

        title = "安装 CS2 GSI"
        try:
            directory = directory or find_cs2_cfg_dir()
            if directory is None:
                selected = filedialog.askdirectory(parent=self.root, title="选择 CS2 的 game/csgo/cfg 目录", mustexist=True)
                if not selected:
                    return
                directory = Path(selected)
                if tuple(part.casefold() for part in directory.parts[-3:]) != ("game", "csgo", "cfg"):
                    messagebox.showerror(title, "请选择 CS2 的 game/csgo/cfg 目录。", parent=self.root)
                    return
            install_gsi(directory, self.config.gsi)
        except (OSError, ValueError) as error:
            messagebox.showerror(title, str(error), parent=self.root)
        else:
            messagebox.showinfo(title, "GSI 已安装。请重启 CS2，开启 OBS 并点击「启动服务」。\n如果服务已在运行，请停止后重新启动。", parent=self.root)

    def _build(self) -> None:
        tk, ttk, px = self.tk, self.ttk, self.px
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("App.TFrame", background="#12151C")
        style.configure("Card.TFrame", background="#1A1F29")
        style.configure("Title.TLabel", background="#12151C", foreground="#F0F4F8", font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Muted.TLabel", background="#12151C", foreground="#94A3B8", font=("Microsoft YaHei UI", 9))
        style.configure("Section.TLabel", background="#12151C", foreground="#94A3B8", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Status.TLabel", background="#12151C", foreground="#EF4444", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Online.TLabel", background="#12151C", foreground="#22C55E", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Waiting.TLabel", background="#12151C", foreground="#F59E0B", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Switching.TLabel", background="#12151C", foreground="#3B82F6", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("CardTitle.TLabel", background="#1A1F29", foreground="#94A3B8", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("CardValue.TLabel", background="#1A1F29", foreground="#F0F4F8", font=("Microsoft YaHei UI", 12, "bold"))
        style.configure("CardSub.TLabel", background="#1A1F29", foreground="#94A3B8", font=("Microsoft YaHei UI", 9))
        style.configure("Queue.TLabel", background="#1A1F29", foreground="#60A5FA", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("QueueDeferred.TLabel", background="#1A1F29", foreground="#F59E0B", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Primary.TButton", background="#2563EB", foreground="#FFFFFF", padding=(px(11), px(6)), borderwidth=0)
        style.map("Primary.TButton", background=[("active", "#3B82F6"), ("disabled", "#1E293B")], foreground=[("disabled", "#64748B")])
        style.configure("TButton", background="#2B3548", foreground="#F0F4F8", padding=(px(10), px(6)), borderwidth=0)
        style.map("TButton", background=[("active", "#3B82F6"), ("disabled", "#1C222D")], foreground=[("disabled", "#64748B")])
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("Treeview", background="#1A1F29", fieldbackground="#1A1F29", foreground="#F0F4F8",
                        bordercolor="#1A1F29", lightcolor="#1A1F29", darkcolor="#1A1F29",
                        font=("Microsoft YaHei UI", 10), rowheight=px(32), borderwidth=0, relief="flat")
        style.map("Treeview", background=[("selected", "#2B3548")], foreground=[("selected", "#FFFFFF")])
        style.configure("Treeview.Heading", background="#222836", foreground="#94A3B8", bordercolor="#222836",
                        lightcolor="#222836", darkcolor="#222836", font=("Microsoft YaHei UI", 9, "bold"),
                        borderwidth=0, relief="flat", padding=(px(10), px(7)))
        style.map("Treeview.Heading", background=[("active", "#2B3548")], foreground=[("active", "#F0F4F8")])
        style.configure("Dark.Vertical.TScrollbar", background="#2B3548", troughcolor="#1A1F29",
                        bordercolor="#1A1F29", lightcolor="#2B3548", darkcolor="#2B3548",
                        arrowcolor="#94A3B8", relief="flat", borderwidth=0)
        style.map("Dark.Vertical.TScrollbar", background=[("active", "#3B82F6")])

        root_frame = ttk.Frame(self.root, style="App.TFrame", padding=px(18))
        root_frame.grid(row=0, column=0, sticky="nsew")
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(0, weight=1)
        root_frame.grid_columnconfigure(0, weight=1)
        root_frame.grid_rowconfigure(3, weight=1)

        header = ttk.Frame(root_frame, style="App.TFrame")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        title_box = ttk.Frame(header, style="App.TFrame")
        title_box.grid(row=0, column=0, sticky="w")
        title_line = ttk.Frame(title_box, style="App.TFrame")
        title_line.grid(row=0, column=0, sticky="w")
        ttk.Label(title_line, text="CS2 高光自动回放", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.status_label = ttk.Label(title_line, textvariable=self.status_var, style="Status.TLabel")
        self.status_label.grid(row=0, column=1, sticky="w", padx=(px(12), 0))
        ttk.Label(title_box, textvariable=self.detail_var, style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=(px(3), 0))
        controls = ttk.Frame(header, style="App.TFrame")
        controls.grid(row=0, column=1, sticky="e", padx=(px(12), 0))
        self.start_button = ttk.Button(controls, text="启动服务", style="Primary.TButton", command=self._on_start_clicked)
        self.start_button.grid(row=0, column=0, padx=(0, px(6)))
        self.stop_button = ttk.Button(controls, text="停止服务", command=self._on_stop_clicked)
        self.stop_button.grid(row=0, column=1, padx=(0, px(6)))
        ttk.Button(controls, text="打开录像目录", command=lambda: self.worker.command("open-folder")).grid(row=0, column=2, padx=(0, px(6)))
        ttk.Button(controls, text="刷新", command=lambda: self.worker.command("refresh")).grid(row=0, column=3)

        cards = ttk.Frame(root_frame, style="App.TFrame")
        cards.grid(row=1, column=0, sticky="ew", pady=(px(18), px(12)))
        for column in range(3):
            cards.grid_columnconfigure(column, weight=1, uniform="cards")
        self.service_queue_var = tk.StringVar(value="")
        self.service_queue_label = None
        card_data = (("后台服务", self.service_value_var, self.service_sub_var),
                     ("OBS 回放缓存", self.obs_value_var, self.obs_sub_var),
                     ("当前对局", self.cs2_value_var, self.cs2_sub_var))
        for column, (title, value, sub) in enumerate(card_data):
            card = ttk.Frame(cards, style="Card.TFrame", padding=px(12))
            card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else px(5), px(5) if column < 2 else 0))
            ttk.Label(card, text=title, style="CardTitle.TLabel").grid(row=0, column=0, sticky="w")
            card.grid_columnconfigure(0, weight=1)
            value_label = ttk.Label(card, textvariable=value, style="CardValue.TLabel", justify="left")
            value_label.grid(row=1, column=0, sticky="w", pady=(px(5), 0))
            sub_label = ttk.Label(card, textvariable=sub, style="CardSub.TLabel", justify="left")
            sub_label.grid(row=2, column=0, sticky="w", pady=(px(3), 0))
            card_labels = [value_label, sub_label]
            if column == 0:
                self.service_queue_label = ttk.Label(card, textvariable=self.service_queue_var,
                                                      style="Queue.TLabel", justify="left")
                self.service_queue_label.grid(row=3, column=0, sticky="w", pady=(px(3), 0))
                self.service_queue_label.grid_remove()
                card_labels.append(self.service_queue_label)
            def resize_labels(_event, labels=tuple(card_labels), frame=card):
                width = max(px(120), frame.winfo_width() - px(24))
                for label in labels:
                    label.configure(wraplength=width)
            card.bind("<Configure>", resize_labels)

        ttk.Label(root_frame, text="高光录像", style="Section.TLabel").grid(row=2, column=0, sticky="w", pady=(px(4), px(7)))
        self.table_frame = ttk.Frame(root_frame, style="Card.TFrame")
        self.table_frame.grid(row=3, column=0, sticky="nsew")
        self.table_frame.grid_rowconfigure(0, weight=1)
        self.table_frame.grid_columnconfigure(0, weight=1)
        columns = ("time", "map_round", "reason", "duration")
        self.table = ttk.Treeview(self.table_frame, columns=columns, show="headings", selectmode="browse")
        for column, heading, width, minimum, anchor, stretch in (
            ("time", "保存时间", 155, 145, "w", False),
            ("map_round", "地图 / 回合", 155, 135, "w", False),
            ("reason", "保存原因", 255, 180, "w", True),
            ("duration", "片段时长", 90, 80, "e", False),
        ):
            self.table.heading(column, text=heading, anchor=anchor)
            self.table.column(column, width=px(width), minwidth=px(minimum), anchor=anchor, stretch=stretch)
        self.table.grid(row=0, column=0, sticky="nsew", padx=(px(8), 0), pady=px(8))
        self.table.bind("<Configure>", self._fit_table_columns, add="+")
        scroll = ttk.Scrollbar(self.table_frame, orient="vertical", command=self.table.yview, style="Dark.Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns", padx=(0, px(8)), pady=px(8))
        self.table.configure(yscrollcommand=scroll.set)
        self.empty_label = tk.Label(self.table_frame, text="暂无高光录像 — 进入 CS2 正式对局完成连杀或刀杀后，回合结束将自动归档至此",
                                    bg="#1A1F29", fg="#94A3B8", font=("Microsoft YaHei UI", 10))
        self.empty_label.place(relx=0.5, rely=0.5, anchor="center")
        self.empty_label.lift()
        self.table.bind("<Double-1>", lambda _event: self._open_selected())
        self.table.bind("<Return>", lambda _event: self._open_selected())

        footer = ttk.Frame(root_frame, style="App.TFrame")
        footer.grid(row=4, column=0, sticky="ew", pady=(px(10), 0))
        ttk.Label(footer, textvariable=self.count_var, style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        footer.grid_columnconfigure(1, weight=1)
        self.play_button = ttk.Button(footer, text="播放选中", command=self._open_selected)
        self.play_button.grid(row=0, column=2, padx=(px(6), 0))
        self.locate_button = ttk.Button(footer, text="在文件夹中定位", command=self._locate_selected)
        self.locate_button.grid(row=0, column=3, padx=(px(6), 0))

    def _fit_table_columns(self, _event: Any = None) -> None:
        """Keep the fixed columns visible; only the reason column absorbs extra width."""
        if not self.table.winfo_exists():
            return
        fixed = sum(self.table.column(name, "width") for name in ("time", "map_round", "duration"))
        available = max(0, self.table.winfo_width() - 2)
        reason = max(self.table.column("reason", "minwidth"), available - fixed)
        self.table.column("reason", width=reason)

    def _open_selected(self) -> None:
        item = self.table.selection()
        filename = self.row_file.get(item[0]) if item else None
        if not filename and self._last_records:
            filename = str(self._last_records[-1].get("filename") or "")
        if filename:
            _open_path(self.config.output.output_dir / Path(filename).name)

    def _locate_selected(self) -> None:
        item = self.table.selection()
        filename = self.row_file.get(item[0]) if item else None
        if not filename and self._last_records:
            filename = str(self._last_records[-1].get("filename") or "")
        if not filename:
            return
        clip_path = self.config.output.output_dir / Path(filename).name
        if sys.platform == "win32":
            subprocess.Popen(["explorer.exe", f"/select,{os.path.normpath(clip_path)}"])
        else:
            _open_path(clip_path.parent)

    def _on_unmap(self, _event: Any) -> None:
        if not self._destroyed and self.root.state() == "iconic":
            self.worker.paused.set()
            if self._after is not None:
                try:
                    self.root.after_cancel(self._after)
                except self.tk.TclError:
                    pass
                self._after = None

    def _on_map(self, _event: Any) -> None:
        if not self._destroyed and self.root.state() != "iconic":
            self.worker.paused.clear()
            self.worker.command("refresh")
            if self._after is None:
                self._after = self.root.after(250, self._drain)

    def _on_start_clicked(self) -> None:
        if self._switching:
            return
        self._begin_switching("正在启动服务…")
        self.worker.start_daemon()

    def _on_stop_clicked(self) -> None:
        if self._switching:
            return
        self._begin_switching("正在停止服务…")
        self.worker.stop_daemon()

    def _begin_switching(self, message: str) -> None:
        self._switching = True
        self.status_var.set(f"● {message}")
        self.status_label.configure(style="Switching.TLabel")
        self.start_button.state(["disabled"])
        self.stop_button.state(["disabled"])
        if not self._destroyed:
            if self._after is not None:
                try:
                    self.root.after_cancel(self._after)
                except self.tk.TclError:
                    pass
            self._after = self.root.after(40, self._drain)

    def _drain(self) -> None:
        if self._destroyed:
            return
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "snapshot":
                    self._snapshot(value)
                elif kind == "message":
                    level, message = value
                    if level == "switching":
                        self._switching = True
                        self.status_var.set(f"● {message}")
                        self.status_label.configure(style="Switching.TLabel")
                        self.start_button.state(["disabled"])
                        self.stop_button.state(["disabled"])
                    elif level == "error":
                        self._switching = False
                        self.status_var.set("● 服务异常")
                        self.status_label.configure(style="Status.TLabel")
                        self.detail_var.set(str(message))
        except queue.Empty:
            pass
        if not self._destroyed and self.root.state() != "iconic":
            delay = 40 if self._switching else 250
            self._after = self.root.after(delay, self._drain)

    def _snapshot(self, snapshot: Mapping[str, Any]) -> None:
        status = snapshot.get("status")
        status = status if isinstance(status, Mapping) else {}
        online = bool(snapshot.get("online"))
        if self._switching:
            self._switching = False
        obs_connected = bool(status.get("obs_connected"))
        replay_active = bool(status.get("replay_buffer_active"))
        if online and obs_connected:
            self.status_var.set("● 运行中")
            self.status_label.configure(style="Online.TLabel")
            self.detail_var.set("后台静默值守中，精彩回合结束后自动归档")
        elif online:
            self.status_var.set("● 等待 OBS")
            self.status_label.configure(style="Waiting.TLabel")
            self.detail_var.set("守护已就绪，请开启 OBS Studio 回放缓存")
        else:
            self.status_var.set("● 已停止")
            self.status_label.configure(style="Status.TLabel")
            self.detail_var.set("自动回放已暂停，点击右侧「启动服务」恢复值守")
        self.start_button.state(["disabled"] if online or self._switching else ["!disabled"])
        self.stop_button.state(["disabled"] if not online or self._switching else ["!disabled"])

        if online:
            uptime = _format_uptime_cn(status.get("uptime_sec"))
            self.service_value_var.set(f"常驻监听 · 已运行 {uptime}" if uptime else "常驻监听中")
            saved = _integer(status.get("saved_clips", status.get("saved_clips_session")))
            packets = _integer(status.get("gsi_packets"))
            self.service_sub_var.set(
                f"已归档 {saved} 段 · 同步 {packets} 次" if saved is not None and packets is not None
                else "正在同步服务状态"
            )
            pending_text = _pending_clip_text(status)
            self.service_queue_var.set(pending_text)
            if pending_text:
                self.service_queue_label.grid()
                self.service_queue_label.configure(
                    style="QueueDeferred.TLabel" if bool(status.get("clip_deferred")) and not bool(status.get("clip_processing")) else "Queue.TLabel"
                )
            else:
                self.service_queue_label.grid_remove()
        else:
            self.service_value_var.set("未运行")
            self.service_sub_var.set("服务已停止，对局高光暂不会自动保存")
            self.service_queue_var.set("")
            self.service_queue_label.grid_remove()

        if not online:
            self.obs_value_var.set("未检测")
            self.obs_sub_var.set("启动后台服务后自动连接 OBS")
        elif obs_connected and replay_active:
            self.obs_value_var.set("缓存已就绪")
            self.obs_sub_var.set(f"{self.config.obs.replay_buffer_seconds:g} 秒循环缓存随时可存")
        elif obs_connected:
            self.obs_value_var.set("OBS 已连 · 缓存未开")
            self.obs_sub_var.set("请在 OBS 中开启「回放缓存」")
        else:
            self.obs_value_var.set("等待连接 OBS")
            self.obs_sub_var.set("启动 OBS Studio 后将自动重连")

        age = status.get("last_gsi_age_sec")
        try:
            live = online and age is not None and float(age) < 15.0
        except (TypeError, ValueError):
            live = False
        if live:
            map_name = _display_map(status.get("current_map"))
            mode_raw = _reason_key(status.get("current_mode") or "")
            mode_name = _MODE_NAMES.get(mode_raw, "自定义/练枪")
            canonical = _MODE_CANONICAL.get(mode_raw, mode_raw)
            allowed = {_reason_key(item) for item in self.config.rules.allowed_modes}
            allowed_canonical = {_MODE_CANONICAL.get(item, item) for item in allowed}
            if allowed and canonical not in allowed and canonical not in allowed_canonical:
                self.cs2_value_var.set(f"{map_name} · {mode_name}")
                self.cs2_sub_var.set("非竞技对局 · 自动屏蔽保存")
            elif str(status.get("current_phase") or "").lower() == "warmup":
                self.cs2_value_var.set(f"{map_name} · 热身阶段")
                self.cs2_sub_var.set("热身期间不触发回放保存")
            else:
                round_number = status.get("current_round", status.get("round_no"))
                round_text = str(_integer(round_number) or "?")
                phase = str(status.get("current_phase") or "").lower()
                suffix = "结算中" if phase == "over" else "进行中"
                kills = _integer(status.get("current_kills", status.get("kills"))) or 0
                self.cs2_value_var.set(f"{map_name} · {mode_name}")
                self.cs2_sub_var.set(f"第 {round_text} 回合{suffix} · 本局 {kills} 杀")
        else:
            self.cs2_value_var.set("暂无活跃对局")
            self.cs2_sub_var.set("进入 CS2 对局后自动显示地图与连杀")

        records = [dict(record) for record in (snapshot.get("records") or []) if isinstance(record, Mapping)]
        json_state = snapshot.get("json_state")
        state = (int(json_state[0]), int(json_state[1])) if isinstance(json_state, (tuple, list)) and len(json_state) == 2 else (-1, -1)
        if state == self._last_json_state and records == self._last_records:
            return
        self._last_json_state = state
        self._last_records = records
        self.count_var.set(f"近期高光录像（共 {len(records)} 段 · 双击直接播放）")
        self._update_rows(records)

    def _update_rows(self, records: list[Mapping[str, Any]]) -> None:
        selected_filename = None
        selection = self.table.selection()
        if selection:
            selected_filename = self.row_file.get(selection[0])
        if records:
            self.empty_label.place_forget()
        else:
            self.empty_label.place(relx=0.5, rely=0.5, anchor="center")
            self.empty_label.lift()
        desired: list[tuple[str, tuple[str, ...], str]] = []
        used: set[str] = set()
        for index, record in enumerate(reversed(records)):
            filename = Path(str(record.get("filename") or "")).name
            base = f"highlight-{filename}" if filename else f"highlight-row-{index}"
            iid = base
            suffix = 1
            while iid in used:
                iid = f"{base}-{suffix}"
                suffix += 1
            used.add(iid)
            values = tuple(format_highlight(record, self.config.output.output_dir, self.config.rules))
            desired.append((iid, values, filename))
        existing = set(self.table.get_children())
        for position, (iid, values, filename) in enumerate(desired):
            if iid in existing:
                if tuple(self.table.item(iid, "values")) != values:
                    self.table.item(iid, values=values)
                self.table.move(iid, "", position)
            else:
                self.table.insert("", position, iid=iid, values=values)
            self.row_file[iid] = filename
        for iid in existing - used:
            self.table.delete(iid)
            self.row_file.pop(iid, None)
        if selected_filename:
            for iid, _values, filename in desired:
                if filename == selected_filename:
                    self.table.selection_set(iid)
                    self.table.focus(iid)
                    break

    def _finish_close(self) -> None:
        if not self._destroyed:
            return
        if self.worker.is_alive():
            self._close_after = self.root.after(25, self._finish_close)
            return
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass

    def close(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        if self._after is not None:
            try:
                self.root.after_cancel(self._after)
            except self.tk.TclError:
                pass
            self._after = None
        self.worker.close()
        self._finish_close()

    def run(self) -> int:
        self.root.mainloop()
        return 0


def run_gui(config_path: Path = Path("config.toml"), *, show_setup: bool = False) -> int:
    """Load settings, tune this process, and run the dashboard."""
    config_path = Path(config_path)
    config = ensure_auth_token(config_path, load_config(config_path))
    from .win32_tuning import tune_process
    tune_process(config.system, apply=True)
    window = AutoClipWindow(config, config_path)
    if show_setup:
        window.root.after_idle(window._setup_machine)
    return window.run()
