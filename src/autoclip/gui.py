"""Standard-library dark dashboard for the AutoClip daemon.

Tk is kept on the main thread.  HTTP, JSONL and process work are performed by
one worker so a stopped daemon or unavailable OBS never freezes the window.
"""

from __future__ import annotations

import asyncio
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
from typing import Any, NamedTuple

from .clipper import resolve_media_tools
from .config import AppConfig, RulesConfig, ensure_auth_token, load_config, local_settings, refresh_local_settings
from .daemon_control import Daemon, DaemonControl
from .diagnostics import buffer_state, diagnose, gsi_activity
from .instance_lock import InstanceLock
from .obs_config_reader import ObsSettings, read_obs_config
from .steam_locator import find_cs2_cfg_dir, install_gsi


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
    if kills == 5:
        inferred = mode in {"competitive", "premier", "scrimcomp5v5"} and record.get("ace_inferred", True)
        main = "五杀（推测 ACE）" if inferred else "五杀"
    elif wingman and ("wingman" in reasons or (kills is not None and kills >= wingman_threshold)):
        main = f"搭档 {kills} 连杀" if kills is not None else "搭档模式高光"
    elif "multi_kill" in reasons or (kills is not None and kills >= normal_threshold):
        main = f"{kills} 连杀" if kills is not None else "连杀高光"

    always_special = bool(record.get("clip_id") or _rule_value(rules, "always_save_knife_or_zeus", True))
    tags = _keys(record.get("special_tags"))
    labels: list[str] = []
    if always_special and "knife" in tags:
        labels.append("刀杀高光")
    if always_special and "zeus" in tags:
        labels.append("电击枪高光")

    fast_double = "fast_double" in reasons
    if not fast_double and "rule_reasons" not in record and not record.get("timing_uncertain"):
        try:
            window = float(_rule_value(rules, "fast_double_kill_window_sec", 0.0))
            times = [float(item) for item in record.get("kill_timestamps", [])]
            fast_double = window > 0 and any(
                0 < later - earlier <= window for earlier, later in zip(times, times[1:])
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
    for key, label in (("fast_triple", "极速三杀"), ("headshot_streak", "连续爆头"),
                       ("perfect_headshot_round", "全爆头"), ("awp_multi_kill", "AWP 连杀"),
                       ("post_death_kill", "阵亡后击杀")):
        if key in reasons:
            labels.append(label)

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


class HistoryCursor(NamedTuple):
    mtime_ns: int
    size: int
    device: int
    inode: int
    complete: int
    anchor: bytes


def read_jsonl_incremental(
    path: Path,
    previous: HistoryCursor | tuple[int, int] = (0, 0),
    previous_records: Iterable[Mapping[str, Any]] = (),
    limit: int = 100,
) -> tuple[HistoryCursor | tuple[int, int], list[dict[str, Any]]]:
    """Read complete lines backwards, resuming at the last committed byte."""
    if limit <= 0:
        return (0, 0), []
    old = list(previous_records)[-limit:]
    cursor = previous if isinstance(previous, HistoryCursor) else None
    try:
        info = path.stat()
        if cursor and cursor[:4] == (info.st_mtime_ns, info.st_size, info.st_dev, info.st_ino):
            return cursor, old
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            size = info.st_size
            append = False
            if (cursor and size > cursor.size and (info.st_dev, info.st_ino) == cursor[2:4]):
                # Detect a truncate-and-regrow on the same file object.
                stream.seek(cursor.size - len(cursor.anchor))
                append = stream.read(len(cursor.anchor)) == cursor.anchor
            start = cursor.complete if append else 0
            stream.seek(max(0, size - 128))
            anchor = stream.read(min(128, size))
            # Cap malformed or exceptionally long histories as well as row count.
            floor = max(start, size - 4 * 1024 * 1024)
            pos = size
            complete = None
            carry = b""
            recent = []
            while pos > floor and len(recent) < limit:
                length = min(pos - floor, 64 * 1024)
                pos -= length
                stream.seek(pos)
                chunk = stream.read(length)
                if len(chunk) != length:
                    return previous, old  # concurrent truncation
                if complete is None:
                    end = chunk.rfind(b"\n")
                    if end < 0:
                        continue
                    complete = pos + end + 1
                    chunk = chunk[:end]
                lines = (chunk + carry).split(b"\n")
                carry = lines.pop(0) if pos > start else b""
                for line in reversed(lines):
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(record, dict):
                        recent.append(record)
                        if len(recent) == limit:
                            break
    except FileNotFoundError:
        return (0, 0), []
    except (OSError, ValueError):
        return previous, old
    current = HistoryCursor(info.st_mtime_ns, size, info.st_dev, info.st_ino,
                            complete if complete is not None else start, anchor)
    records = old if append and floor == start else []
    records.extend(reversed(recent))
    return current, records[-limit:]


read_highlights = read_jsonl_incremental


class _Worker(threading.Thread, DaemonControl):
    """All controller, disk and discovery operations stay off the Tk thread."""

    poll_interval = 2.0

    def __init__(self, config: AppConfig, config_path: Path | None, events: queue.Queue[tuple[str, Any]]) -> None:
        threading.Thread.__init__(self, name="autoclip-gui-worker", daemon=True)
        DaemonControl.__init__(self, config, config_path or Path("config.toml"),
                               manage_task=config_path is not None and not getattr(sys, "frozen", False))
        self.events = events
        self.commands: queue.Queue[Any] = queue.Queue()
        self.stop_event = threading.Event()
        self.paused = threading.Event()
        self.paused.set()
        self._lock = threading.Lock()
        self._refresh = False
        self._latest = None
        self._json_state = (0, 0)
        self._records = []
        self._rows = []

    def command(self, value: Any) -> None:
        if self.stop_event.is_set():
            return
        if value == "refresh":
            with self._lock:
                if self._refresh or self.paused.is_set():
                    return
                self._refresh = True
        self.commands.put(value)

    def set_visible(self, visible: bool) -> None:
        if visible and self.paused.is_set():
            self.paused.clear()
            self.command("refresh")
        elif not visible and not self.paused.is_set():
            self.paused.set()
            self.command("wake")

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

    def take_snapshot(self):
        with self._lock:
            snapshot, self._latest = self._latest, None
            return snapshot

    def _emit_snapshot(self, daemon: Daemon) -> None:
        directory = self.config.output.output_dir
        state, records = read_jsonl_incremental(directory / "highlights.jsonl", self._json_state, self._records)
        if state != self._json_state or records != self._records:
            self._rows = [(Path(str(record.get("filename") or "")).name,
                           format_highlight(record, directory, self.config.rules)) for record in records]
            self._json_state, self._records = state, records
        snapshot = {"online": daemon.online, "daemon": daemon.state, "status": daemon.status,
                    "json_state": state, "rows": self._rows}
        with self._lock:
            if self._latest is None:
                self._emit("snapshot", None)
            self._latest = snapshot

    def _poll(self) -> None:
        self._emit_snapshot(self.inspect())

    def _check_config(self) -> None:
        if load_config(self.config_path) != self.config:
            raise ValueError("配置已在外部更改，请重新打开控制台。")

    def _start(self) -> None:
        self._check_config()
        self._emit_snapshot(self.start_service())

    def _stop_daemon(self) -> None:
        self.stop_service()
        self._emit_snapshot(Daemon("absent"))

    def run(self) -> None:
        next_poll = time.monotonic() + self.poll_interval
        while not self.stop_event.is_set():
            try:
                if self.paused.is_set():
                    command = self.commands.get()
                else:
                    command = self.commands.get(timeout=max(0, next_poll - time.monotonic()))
            except queue.Empty:
                with self._lock:
                    if self._refresh:
                        continue
                    self._refresh = True
                command = "poll"
            if self.stop_event.is_set():
                break
            try:
                if command in ("refresh", "poll"):
                    if not self.paused.is_set():
                        self._poll()
                elif command != "wake":
                    self._dispatch(command)
            except Exception as error:
                self._emit("message", ("error", str(error)))
            finally:
                if command in ("refresh", "poll"):
                    with self._lock:
                        self._refresh = False
                if command in ("start", "stop", "refresh", "poll"):
                    next_poll = time.monotonic() + self.poll_interval
                action = command[0] if isinstance(command, tuple) and command else command
                if action in ("start", "stop", "setup", "apply", "winget", "install", "diagnostics"):
                    self._emit("done", action)

    def _dispatch(self, command: Any) -> None:
        if command == "start":
            self._start()
        elif command == "stop":
            self._stop_daemon()
        elif command == "diagnostics":
            self._emit("report", asyncio.run(diagnose(self.config, self.config_path)).text())
        elif command == "setup":
            settings = read_obs_config() if self.config.obs.host == "127.0.0.1" else ObsSettings()
            proposed = local_settings(self.config, settings)
            directory = find_cs2_cfg_dir()
            missing = (not proposed.obs.capture_only and proposed.output.trim_mode != "none"
                       and not all(resolve_media_tools(proposed.output)))
            self._emit("proposal", (settings, proposed, directory, missing))
        elif command == "install":
            directory = find_cs2_cfg_dir()
            if directory is None:
                self._emit("choose", None)
            else:
                self._install(directory)
        elif command == "open-config":
            _open_path(self.config_path.parent)
        elif command == "open-folder":
            self._open_folder()
        elif command == "winget":
            winget = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Microsoft/WindowsApps/winget.exe"
            if not winget.is_file():
                raise OSError("找不到 WinGet，请手动安装 FFmpeg 和 FFprobe。")
            subprocess.Popen([str(winget), "install", "--id", "Gyan.FFmpeg.Essentials", "--exact",
                              "--source", "winget", "--scope", "user"], creationflags=subprocess.CREATE_NEW_CONSOLE)
        elif isinstance(command, tuple):
            action, value = command
            if action == "apply":
                settings, directory, missing = value
                self.require_absent()
                lock = InstanceLock(self.config.output.output_dir, self.config_path)
                lock.acquire()
                try:
                    self._check_config()
                    self.config = refresh_local_settings(self.config_path, settings)
                    self._json_state, self._records, self._rows = (0, 0), [], []
                    self._emit("config", self.config)
                    if directory:
                        install_gsi(directory, self.config.gsi)
                finally:
                    lock.close()
                self._emit("applied", (directory, missing))
                self.command("refresh")
            elif action == "install":
                self._install(value)
            elif action in {"open-clip", "locate"}:
                path = self.config.output.output_dir / Path(value).name
                if action == "open-clip":
                    _open_path(path)
                elif sys.platform == "win32":
                    subprocess.Popen(["explorer.exe", f"/select,{os.path.normpath(path)}"])
                else:
                    _open_path(path.parent)

    def _install(self, directory: Path) -> None:
        if not directory.is_dir():
            raise OSError(f"目录不可用：{directory}")
        self._check_config()
        install_gsi(directory, self.config.gsi)
        self._emit("installed", None)

    def _open_folder(self) -> None:
        directory = self.config.output.output_dir
        if not directory.is_dir():
            raise OSError(f"录像目录不可用：{directory}")
        _open_path(directory)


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
    if status.get("capture_only"):
        return "仅保存至 OBS 端，不在本机归档"
    if status.get("recovery_pending") or status.get("invalid_pending_jobs") or status.get("archive_errors"):
        return (f"待恢复 {status.get('recovery_pending', 0)} · 无效 {status.get('invalid_pending_jobs', 0)}"
                f" · 归档错误 {status.get('archive_errors', 0)}")
    if status.get("capture_in_flight"):
        return "正在请求 OBS 保存回放"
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
        self.config_path = Path(config_path).absolute()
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
        self.worker = _Worker(config, self.config_path, self.events)
        self._after: str | None = None
        self._close_after: str | None = None
        self._destroyed = False
        self._switching = False
        self._daemon_state = "unknown"
        self.row_file: dict[str, str] = {}
        self._last_json_state: tuple[int, int] = (-1, -1)
        self._rows = []
        self._operations = 0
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
        settings.add_command(label="运行诊断…", command=lambda: self._operation("diagnostics"))
        settings.add_command(label="安装 CS2 GSI", command=self._install_gsi)
        settings.add_command(label="打开配置目录", command=lambda: self.worker.command("open-config"))
        menu.add_cascade(label="设置", menu=settings)
        self.root.configure(menu=menu)
        self._build()
        self._update_controls()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Unmap>", self._on_unmap)
        self.root.bind("<Map>", self._on_map)
        self.worker.start()
        if self.root.winfo_ismapped():
            self._resume()

    def _operation(self, command: Any) -> None:
        self._operations += 1
        self.worker.command(command)
        self._check_soon()

    def _check_soon(self) -> None:
        if not self._destroyed and not self.worker.paused.is_set():
            if self._after is not None:
                self.root.after_cancel(self._after)
            self._after = self.root.after(40, self._drain)

    def _setup_machine(self) -> None:
        self._operation("setup")

    def _install_gsi(self, directory: Path | None = None) -> None:
        self._operation(("install", directory) if directory else "install")

    def _dialog(self, kind: str, value: Any) -> None:
        from tkinter import filedialog, messagebox

        if kind == "proposal":
            settings, proposed, directory, missing = value
            lines = [f"OBS {proposed.obs.host}:{proposed.obs.port} · 回放 {proposed.obs.replay_buffer_seconds:g} 秒",
                     f"高光目录：{proposed.output.output_dir}",
                     f"CS2 GSI：{directory or '未检测到 CS2，需手动安装'}"]
            if settings.profile_unresolved:
                lines.append("未能读取选中的 OBS 配置，将保留原有回放参数。")
            if settings.server_enabled is False or settings.replay_enabled is False:
                lines.append("请在 OBS 中开启 WebSocket 和回放缓存。")
            if missing:
                lines.append("未找到完整的 FFmpeg 工具，将保留整段回放。")
            lines.append("请先停止服务。应用这些设置并在检测到 CS2 时安装 GSI？")
            if messagebox.askyesno("检测并配置本机", "\n".join(lines), parent=self.root):
                self._operation(("apply", (settings, directory, missing)))
        elif kind == "choose":
            chosen = filedialog.askdirectory(parent=self.root, title="选择 CS2 的 game/csgo/cfg 目录", mustexist=True)
            if chosen:
                directory = Path(chosen)
                if tuple(part.casefold() for part in directory.parts[-3:]) != ("game", "csgo", "cfg"):
                    messagebox.showerror("安装 CS2 GSI", "请选择 CS2 的 game/csgo/cfg 目录。", parent=self.root)
                else:
                    self._install_gsi(directory)
        elif kind == "report":
            messagebox.showinfo("AutoClip 诊断", value, parent=self.root)
        elif kind in {"installed", "applied"}:
            directory, missing = value if kind == "applied" else (True, False)
            text = "GSI 已安装，请重启 CS2。" if directory else "配置已保存，请手动安装 CS2 GSI。"
            messagebox.showinfo("AutoClip", text, parent=self.root)
            if missing and sys.platform == "win32" and messagebox.askyesno(
                    "安装 FFmpeg", "是否打开 WinGet 联网安装 Gyan.FFmpeg.Essentials？", parent=self.root):
                self._operation("winget")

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
        ttk.Button(controls, text="刷新", command=self._refresh_now).grid(row=0, column=3)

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

    def _selected(self) -> str:
        selected = self.table.selection()
        return (self.row_file.get(selected[0]) if selected else None) or (self._rows[-1][0] if self._rows else "")

    def _open_selected(self) -> None:
        if filename := self._selected():
            self.worker.command(("open-clip", filename))

    def _locate_selected(self) -> None:
        if filename := self._selected():
            self.worker.command(("locate", filename))

    def _on_unmap(self, event: Any) -> None:
        if event.widget is not self.root or self._destroyed:
            return
        self.worker.set_visible(False)
        if self._after is not None:
            self.root.after_cancel(self._after)
            self._after = None

    def _on_map(self, event: Any) -> None:
        if event.widget is self.root and not self._destroyed and self.root.state() not in {"iconic", "withdrawn"}:
            self._resume()

    def _resume(self) -> None:
        self.worker.set_visible(True)
        if self._after is None:
            self._after = self.root.after(40, self._drain)

    def _on_start_clicked(self) -> None:
        if self._switching:
            return
        self._begin_switching("正在启动服务…")
        self.worker.start_daemon()

    def _refresh_now(self) -> None:
        self.worker.command("refresh")
        self._check_soon()

    def _on_stop_clicked(self) -> None:
        if self._switching:
            return
        self._begin_switching("正在停止服务…")
        self.worker.stop_daemon()

    def _begin_switching(self, message: str) -> None:
        self._switching = True
        self.status_var.set(f"● {message}")
        self.status_label.configure(style="Switching.TLabel")
        self._update_controls()
        self._check_soon()

    def _drain(self) -> None:
        self._after = None
        if self._destroyed or self.worker.paused.is_set():
            return
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "snapshot":
                    snapshot = self.worker.take_snapshot()
                    if snapshot is not None:
                        self._snapshot(snapshot)
                elif kind == "done":
                    if value in {"start", "stop"}:
                        self._switching = False
                        self._update_controls()
                    else:
                        self._operations = max(0, self._operations - 1)
                elif kind == "config":
                    self.config = value
                    self._last_json_state = None
                elif kind == "message":
                    self.status_var.set("● 操作失败")
                    self.status_label.configure(style="Status.TLabel")
                    self.detail_var.set(str(value[1]))
                else:
                    self._dialog(kind, value)
        except queue.Empty:
            pass
        if not self._destroyed and not self.worker.paused.is_set() and self._after is None:
            delay = 40 if self._switching or self._operations else 600
            self._after = self.root.after(delay, self._drain)

    def _update_controls(self) -> None:
        self.start_button.state(["!disabled"] if self._daemon_state == "absent" and not self._switching else ["disabled"])
        self.stop_button.state(["!disabled"] if self._daemon_state == "running" and not self._switching else ["disabled"])

    def _snapshot(self, snapshot: Mapping[str, Any]) -> None:
        status = snapshot.get("status")
        status = status if isinstance(status, Mapping) else {}
        online = bool(snapshot.get("online"))
        obs_connected = bool(status.get("obs_connected"))
        replay_active = bool(status.get("replay_buffer_active"))
        daemon = snapshot.get("daemon", "running" if online else "absent")
        if daemon not in {"absent", "running"}:
            self.status_var.set("● 无法确认服务状态")
            self.status_label.configure(style="Waiting.TLabel")
            self.detail_var.set({"mismatch": "服务配置不匹配", "incompatible": "端口上的服务不兼容",
                                 "timeout": "服务响应超时", "inaccessible": "无法访问服务",
                                 "stopping": "正在等待后台服务退出"}.get(daemon, "服务状态未知"))
        elif online and status.get("degraded"):
            self.status_var.set("● 服务异常")
            self.status_label.configure(style="Status.TLabel")
            self.detail_var.set("服务仍在运行，请检查日志和待处理录像")
        elif online and obs_connected and replay_active:
            self.status_var.set("● 运行中")
            self.status_label.configure(style="Online.TLabel")
            self.detail_var.set("仅保存至 OBS 端" if status.get("capture_only") else "后台静默值守中，精彩回合结束后自动归档")
        elif online and obs_connected:
            self.status_var.set("● OBS 已连接")
            self.status_label.configure(style="Waiting.TLabel")
            self.detail_var.set("回放缓存尚未就绪，暂时无法保存高光")
        elif online:
            self.status_var.set("● 等待 OBS")
            self.status_label.configure(style="Waiting.TLabel")
            self.detail_var.set("守护已就绪，请开启 OBS Studio 回放缓存")
        else:
            self.status_var.set("● 已停止")
            self.status_label.configure(style="Status.TLabel")
            self.detail_var.set("自动回放已暂停，点击右侧「启动服务」恢复值守")
        self._daemon_state = daemon
        self._update_controls()

        if online:
            uptime = _format_uptime_cn(status.get("uptime_sec"))
            self.service_value_var.set(f"常驻监听 · 已运行 {uptime}" if uptime else "常驻监听中")
            saved = _integer(status.get("saved_clips", status.get("saved_clips_session")))
            packets = _integer(status.get("gsi_packets"))
            label = "已归档"
            if status.get("capture_only"):
                saved = _integer(status.get("capture_counts", {}).get("CAPTURED", 0))
                label = "OBS 已保存"
            self.service_sub_var.set(
                f"{label} {saved} 段 · 同步 {packets} 次" if saved is not None and packets is not None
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
        elif daemon == "absent":
            self.service_value_var.set("未运行")
            self.service_sub_var.set("服务已停止，对局高光暂不会自动保存")
            self.service_queue_var.set("")
            self.service_queue_label.grid_remove()
        else:
            self.service_value_var.set("正在退出" if daemon == "stopping" else "状态未知")
            self.service_sub_var.set("请稍候或运行诊断")
            self.service_queue_label.grid_remove()

        if not online:
            self.obs_value_var.set("未检测")
            self.obs_sub_var.set("启动后台服务后自动连接 OBS")
        elif obs_connected and replay_active:
            self.obs_value_var.set("缓存已就绪")
            self.obs_sub_var.set(f"配置上限 {self.config.obs.replay_buffer_seconds:g} 秒")
        elif obs_connected:
            self.obs_value_var.set({"starting": "缓存启动中", "interrupted": "缓存已中断"}.get(
                buffer_state(status), "OBS 已连 · 缓存未开"))
            self.obs_sub_var.set("请在 OBS 中开启「回放缓存」")
        else:
            self.obs_value_var.set("等待连接 OBS")
            self.obs_sub_var.set("启动 OBS Studio 后将自动重连")

        activity = gsi_activity(status)
        if online and activity in {"current", "quiet"}:
            map_name = _display_map(status.get("current_map"))
            mode_raw = _reason_key(status.get("current_mode") or "")
            mode_name = _MODE_NAMES.get(mode_raw, "自定义/练枪")
            canonical = _MODE_CANONICAL.get(mode_raw, mode_raw)
            allowed = {_reason_key(item) for item in self.config.rules.allowed_modes}
            allowed_canonical = {_MODE_CANONICAL.get(item, item) for item in allowed}
            if status.get("map_phase") == "warmup":
                self.cs2_value_var.set(f"{map_name} · 热身阶段")
                self.cs2_sub_var.set("热身期间不触发回放保存" if self.config.rules.ignore_warmup else "已允许热身高光")
            elif status.get("map_phase") in {"intermission", "gameover"}:
                self.cs2_value_var.set(f"{map_name} · {mode_name}")
                self.cs2_sub_var.set("中场休息" if status["map_phase"] == "intermission" else "对局结束")
            elif allowed and canonical not in allowed and canonical not in allowed_canonical:
                self.cs2_value_var.set(f"{map_name} · {mode_name}")
                self.cs2_sub_var.set("非竞技对局 · 自动屏蔽保存")
            elif activity == "quiet":
                self.cs2_value_var.set(f"{map_name} · 等待更新")
                self.cs2_sub_var.set("暂未收到新的 GSI 数据")
            else:
                round_number = status.get("current_round", status.get("round_no"))
                round_text = str(_integer(round_number) or "?")
                phase = str(status.get("current_phase") or "").lower()
                suffix = {"over": "结算中", "freezetime": "准备中", "live": "进行中"}.get(phase, "等待中")
                kills = _integer(status.get("current_kills", status.get("kills"))) or 0
                self.cs2_value_var.set(f"{map_name} · {mode_name}")
                self.cs2_sub_var.set(f"第 {round_text} 回合{suffix} · 本局 {kills} 杀")
        else:
            self.cs2_value_var.set("暂无活跃对局")
            self.cs2_sub_var.set("GSI 更新已超时" if activity == "stale" else "进入 CS2 对局后自动显示地图与连杀")

        rows = snapshot.get("rows", [])
        state = snapshot.get("json_state")
        if state == self._last_json_state and rows == self._rows:
            return
        self._last_json_state = state
        self._rows = rows
        self.count_var.set(f"近期高光录像（共 {len(rows)} 段 · 双击直接播放）")
        self._update_rows(rows)

    def _update_rows(self, records: list[tuple[str, tuple[str, ...]]]) -> None:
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
        for index, (filename, values) in enumerate(reversed(records)):
            base = f"highlight-{filename}" if filename else f"highlight-row-{index}"
            iid = base
            suffix = 1
            while iid in used:
                iid = f"{base}-{suffix}"
                suffix += 1
            used.add(iid)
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

    def prepare_config() -> tuple[AppConfig, bool]:
        first_run = not config_path.exists()
        if first_run:
            ensure_auth_token(config_path, local_settings(AppConfig(), read_obs_config()))
        return ensure_auth_token(config_path, load_config(config_path)), first_run

    config, first_run = asyncio.run(asyncio.to_thread(prepare_config))
    from .win32_tuning import tune_process
    tune_process(config.system, apply=True)
    window = AutoClipWindow(config, config_path)
    if first_run or show_setup:
        window.root.after_idle(window._setup_machine)
    return window.run()
