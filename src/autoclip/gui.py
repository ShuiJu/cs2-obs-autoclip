"""Standard-library dashboard for the AutoClip daemon.

Tk is kept on the main thread.  HTTP, JSONL and process work are performed by
one worker so a stopped daemon or unavailable OBS never freezes the window.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes as w
from dataclasses import replace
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
from collections.abc import Callable, Iterable, Mapping
from typing import Any, NamedTuple

from .clipper import MediaBlocked, resolve_media_tools
from .compaction import compact_highlight, dead_gaps
from .config import (AppConfig, RulesConfig, ensure_auth_token, load_config, local_settings, refresh_local_settings,
                     save_preferences, save_theme)
from .daemon_control import Daemon, DaemonControl, task_state
from .diagnostics import buffer_state, diagnose, gsi_activity
from .instance_lock import InstanceLock
from .obs_config_reader import ObsSettings, read_obs_config
from .replay_sound import ensure_replay_sound
from .round_hotkey import KEYS, MODIFIERS, VK_NAMES, parse_hotkey
from .steam_locator import find_cs2_cfg_dir, install_gsi
from .tray import WindowsTray
from .win32 import bind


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
        main = "五杀 / ACE" if inferred else "五杀"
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

    if "manual" in reasons:
        labels.insert(0, "手工现包")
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
    achieved = record.get("achieved_duration_sec")
    if type(achieved) in (float, int) and 0 < achieved < math.inf:
        duration_text = f"{achieved:.1f} 秒"
    elif duration is not None:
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
                               manage_task=config_path is not None)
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
        self._editing = ""
        self._editor: threading.Thread | None = None
        self.wake_ui: Callable[[], None] | None = None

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
            if kind == "tray" or self.paused.is_set():
                self._wake_ui()

    def _wake_ui(self) -> None:
        if wake := self.wake_ui:
            wake()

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
        rows = []
        for record, (name, values) in zip(records, self._rows):
            action = ""
            if name and name == record.get("filename") and dead_gaps(record, self.config.timing):
                path = directory / name
                if path.is_file() and not path.is_symlink():
                    action = "精简中…" if self._editing == name else "精简垃圾时间"
            rows.append((name, (*values, action)))
        snapshot = {"online": daemon.online, "daemon": daemon.state, "status": daemon.status,
                    "json_state": state, "rows": rows}
        with self._lock:
            notify = self._latest is None
            self._latest = snapshot
        if notify:
            self._emit("snapshot", None)

    def _poll(self) -> None:
        self._emit_snapshot(self.inspect())

    def _reload(self) -> None:
        current = ensure_auth_token(self.config_path, load_config(self.config_path))
        if current != self.config:
            self.config = current
            self._json_state, self._records, self._rows = (0, 0), [], []
            self._emit("config", current)

    def _compact(self, filename: str) -> None:
        if self._editing:
            self._emit("edit-error", "正在精简另一段高光，请稍后再试。")
            return
        record = next((r for r in self._records if r.get("filename") == filename), None)
        if not record:
            self._emit("edit-error", "高光记录已变更，请刷新后再试。")
            return
        config = self.config

        def edit() -> None:
            error = ""
            try:
                asyncio.run(compact_highlight(config, record))
            except (MediaBlocked, ValueError) as exc:
                error = str(exc)
            except Exception:
                error = "精简失败，已保留原高光。请检查磁盘空间、文件占用和剪辑工具。"
            else:
                if sys.platform == "win32":
                    try:
                        _reveal_file(config.output.output_dir / filename)
                    except OSError:
                        error = "已精简高光，但无法在资源管理器中定位文件。"
            self.command(("edited", error))

        # Encoding must not block service controls or the visible status poll.
        self._editing = filename
        self._editor = threading.Thread(target=edit, name="autoclip-editor")
        self._editor.start()
        self.command("refresh")

    def _start(self) -> None:
        self._reload()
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
                elif command == "wake":
                    if not self.events.empty():
                        self._wake_ui()
                else:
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
                if action in ("start", "stop", "setup", "apply", "winget", "install", "diagnostics",
                              "preferences", "save-preferences", "theme"):
                    self._emit("done", action)

        if self._editor is not None:
            self._editor.join()

    def _dispatch(self, command: Any) -> None:
        if command in ("setup", "replay-sound"):
            if note := ensure_replay_sound(self.config.obs):
                self._emit("sound-note", note)
        if command == "start":
            self._start()
        elif command == "stop":
            self._stop_daemon()
        elif command == "diagnostics":
            self._reload()
            self._emit("report", asyncio.run(diagnose(self.config, self.config_path)).summary)
        elif command == "preferences":
            self._reload()
            self._emit("preferences", task_state(self.config_path))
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
            if action == "tray":
                self._emit("tray", value)
            elif action == "theme":
                self.config = replace(self.config, ui=save_theme(self.config_path, value))
                self._emit("config", self.config)
            elif action == "compact":
                self._compact(value)
            elif action == "edited":
                self._editing = ""
                if value:
                    self._emit("edit-error", value)
                self.command("refresh")
            elif action == "save-preferences":
                settings, startup = value
                current = save_preferences(self.config_path, **settings)
                self.config = current
                self._json_state, self._records, self._rows = (0, 0), [], []
                self._emit("config", current)
                self.command("refresh")
                if startup is not None:
                    try:
                        self.set_autostart(startup)
                    except OSError:
                        self._emit("startup-error", None)
                        return
                self._emit("saved", None)
            elif action == "apply":
                settings, directory, missing = value
                self.require_absent()
                lock = InstanceLock(self.config.output.output_dir, self.config_path)
                lock.acquire()
                try:
                    self._reload()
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
                    _reveal_file(path)
                else:
                    _open_path(path.parent)

    def _install(self, directory: Path) -> None:
        if not directory.is_dir():
            raise OSError(f"目录不可用：{directory}")
        self._reload()
        install_gsi(directory, self.config.gsi)
        self._emit("installed", None)

    def _open_folder(self) -> None:
        directory = self.config.output.output_dir
        if not directory.is_dir():
            raise OSError(f"录像目录不可用：{directory}")
        _open_path(directory)


DaemonController = _Worker


def _reveal_file(path: Path) -> None:
    # ShellExecute returns without waiting for Explorer. SW_SHOWNOACTIVATE.
    os.startfile("explorer.exe", arguments=f'/select,"{path.absolute()}"', show_cmd=4)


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


def _set_titlebar(root: Any, dark: bool) -> None:
    if sys.platform != "win32":
        return
    try:
        root.update_idletasks()
        ancestor = bind(ctypes.windll.user32, "GetAncestor", w.HWND, w.HWND, w.UINT)
        raw_hwnd = root.winfo_id()
        hwnd = ancestor(raw_hwnd, 2) or raw_hwnd
        enabled = ctypes.c_int(dark)
        dwm = bind(ctypes.windll.dwmapi, "DwmSetWindowAttribute", w.LONG,
                   w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD)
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
    if status.get("recovery_pending"):
        return f"{status['recovery_pending']} 段正在恢复"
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


_KEYSYMS = {
    "Control_L": "Ctrl", "Control_R": "Ctrl", "Alt_L": "Alt", "Alt_R": "Alt",
    "Shift_L": "Shift", "Shift_R": "Shift", "Escape": "Escape", "Return": "Enter",
    "BackSpace": "Backspace", "space": "Space", "Prior": "PageUp", "Next": "PageDown",
    "Caps_Lock": "CapsLock", "Scroll_Lock": "ScrollLock", "ISO_Left_Tab": "Tab",
    "KP_Enter": "Enter", "KP_Multiply": "Num*", "KP_Add": "Num+", "KP_Subtract": "Num-",
    "KP_Decimal": "Num.", "KP_Divide": "Num/", **{f"KP_{i}": f"Num{i}" for i in range(10)},
    "backslash": "\\", "bar": "\\", "grave": "`", "asciitilde": "`", "minus": "-", "underscore": "-",
    "equal": "=", "plus": "=", "bracketleft": "[", "braceleft": "[", "bracketright": "]", "braceright": "]",
    "semicolon": ";", "colon": ";", "apostrophe": "'", "quotedbl": "'", "comma": ",", "less": ",",
    "period": ".", "greater": ".", "slash": "/", "question": "/",
}


def _event_key(event: Any) -> str:
    # Use the same VK as Raw Input even when Tk reports a shifted symbol or "??" under an IME.
    if sys.platform == "win32" and (name := VK_NAMES.get(getattr(event, "keycode", 0))):
        return name
    symbol = event.keysym
    if len(symbol) == 1:
        symbol = symbol.upper()
    return _KEYSYMS.get(symbol, symbol if symbol in KEYS else "")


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


class Palette(NamedTuple):
    canvas: str
    stripe: str
    surface: str
    line: str
    thumb: str
    border: str
    primary: str
    body: str
    secondary: str
    muted: str
    ready: str
    amber: str
    hover: str
    selection: str
    error: str


_PALETTES = {
    "dark": Palette("#0F0F10", "#141416", "#1C1C1E", "#2A2A2C", "#2B2B2E", "#3A3A3D",
                    "#ECEAE6", "#D3D0CA", "#8A8780", "#63615C", "#8DBF8B", "#E0A24A",
                    "#222224", "#373531", "#FF938C"),
    "light": Palette("#F7F6F3", "#F2F0EB", "#FFFFFF", "#E3E0D9", "#DFDCD4", "#CFCBC2",
                     "#1C1B19", "#393732", "#6E6A62", "#A29E95", "#3F8A4A", "#B7791F",
                     "#ECE9E2", "#E5DFD3", "#B12C25"),
}
_FONT = "Microsoft YaHei UI"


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
        self.colors = _PALETTES[config.ui.theme]
        self.root.configure(bg=self.colors.canvas)
        package = Path(__file__).resolve().parent
        project_dir = package.parent.parent if package.parent.name == "src" else package
        resource_dir = Path(getattr(sys, "_MEIPASS", project_dir))
        icon_file = self._icon_file = resource_dir / "assets" / "autoclip.ico"
        if icon_file.is_file():
            try:
                self.root.iconbitmap(default=str(icon_file))
            except tk.TclError:
                pass
        _set_titlebar(self.root, config.ui.theme == "dark")
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker = _Worker(config, self.config_path, self.events)
        self._after: str | None = None
        self._close_after: str | None = None
        self._destroyed = False
        self._tray: WindowsTray | None = None
        self._attention = False
        self._dot_roles = ("muted", "muted", "muted")
        self._deferred: list[tuple[str, Any]] = []
        self._switching = ""
        self._daemon_state = "initial"
        self.row_file: dict[str, str] = {}
        self._last_json_state: tuple[int, int] = (-1, -1)
        self._rows = []
        self._operations = 0
        self._compact_buttons: dict[str, Any] = {}
        self._hover_row = ""
        self._warning = ""
        self._error = ""
        self.service_value_var = tk.StringVar(value="检测中…")
        self.service_sub_var = tk.StringVar()
        self.obs_value_var = tk.StringVar(value="未检测")
        self.obs_sub_var = tk.StringVar()
        self.cs2_value_var = tk.StringVar(value="暂无对局")
        self.cs2_sub_var = tk.StringVar()
        self.count_var = tk.StringVar(value="高光录像 · 0 段")
        self._build()
        self._update_controls()
        self.root.protocol("WM_DELETE_WINDOW", self._request_close)
        self.root.bind("<<TrayWake>>", self._tray_wake)
        self._sync_tray()
        self.root.bind("<Unmap>", self._on_unmap, add="+")
        self.root.bind("<Map>", self._on_map)
        self.worker.start()
        if self.root.winfo_ismapped():
            self._resume()

    def _operation(self, command: Any) -> None:
        self._operations += 1
        self._error = ""
        self._update_controls()
        self.worker.command(command)
        self._check_soon()

    def _check_soon(self) -> None:
        if not self._destroyed and not self.worker.paused.is_set():
            if self._after is not None:
                self.root.after_cancel(self._after)
            self._after = self.root.after(40, self._drain)

    def _build_settings(self) -> None:
        # A native Windows menu ignores the Tk palette. Keep the flyout inside
        # the client area and anchored to the header across resizes.
        menu = self.settings_menu = self.tk.Frame(self.root, bg=self.colors.surface, highlightthickness=1,
                                                  highlightbackground=self.colors.line, padx=4, pady=4)
        actions = [
            ("偏好设置", lambda: self._operation("preferences")),
            (self._theme_label(), self._toggle_theme),
            ("运行诊断", lambda: self._operation("diagnostics")),
            ("检测并配置本机", self._setup_machine),
            ("安装 CS2 GSI", self._install_gsi),
            ("打开配置目录", lambda: self.worker.command("open-config")),
        ]

        def invoke(command):
            menu.place_forget()
            self.settings_button.focus_set()
            command()

        for index, (label, command) in enumerate(actions):
            if index == 3:
                self.ttk.Frame(menu, height=1, style="Rule.TFrame").pack(fill="x", padx=6, pady=4)
            item = self.ttk.Button(menu, text=label, style="Menu.TButton", width=18, cursor="hand2",
                                   command=lambda cmd=command: invoke(cmd))
            item.pack(fill="x")
            if index == 1:
                self.theme_button = item
            item.bind("<Down>", lambda e: e.widget.tk_focusNext().focus_set())
            item.bind("<Up>", lambda e: e.widget.tk_focusPrev().focus_set())

        def dismiss(event):
            if event.widget is not self.settings_button and event.widget.master is not menu:
                menu.place_forget()

        self.root.bind("<ButtonPress-1>", dismiss, add="+")
        self.root.bind("<Escape>", lambda _: menu.place_forget())
        self.root.bind("<Unmap>", lambda e: menu.place_forget() if e.widget is self.root else None, add="+")
        self.root.bind("<FocusOut>", lambda e: menu.place_forget() if e.widget is self.root else None)

    def _toggle_settings(self) -> None:
        if self.settings_menu.winfo_manager():
            self.settings_menu.place_forget()
            return
        self.settings_menu.place(in_=self.settings_button, relx=1, rely=1, y=self.px(7), anchor="ne")
        self.settings_menu.lift()

    def _setup_machine(self) -> None:
        self._operation("setup")

    def _install_gsi(self, directory: Path | None = None) -> None:
        self._operation(("install", directory) if directory else "install")

    def _dialog(self, kind: str, value: Any) -> None:
        from tkinter import filedialog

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
            if self._notice("检测并配置本机", "\n".join(lines), confirm="应用设置"):
                self._operation(("apply", (settings, directory, missing)))
        elif kind == "choose":
            chosen = filedialog.askdirectory(parent=self.root, title="选择 CS2 的 game/csgo/cfg 目录", mustexist=True)
            if chosen:
                directory = Path(chosen)
                if tuple(part.casefold() for part in directory.parts[-3:]) != ("game", "csgo", "cfg"):
                    self._notice("安装 CS2 GSI", "请选择 CS2 的 game/csgo/cfg 目录。")
                else:
                    self._install_gsi(directory)
        elif kind == "report":
            self._diagnostic_dialog(value)
        elif kind == "preferences":
            self._preferences_dialog(value)
        elif kind == "saved":
            note = "偏好设置已保存。"
            if self._daemon_state == "running":
                note += "托盘设置立即生效。后台服务设置将在重启服务后生效。"
            self._notice("偏好设置", note)
        elif kind == "startup-error":
            self._notice("偏好设置", "其他偏好已保存。登录启动设置失败，请检查 Windows 任务计划程序。")
        elif kind == "edit-error":
            self._notice("精简垃圾时间", value)
        elif kind in {"installed", "applied"}:
            directory, missing = value if kind == "applied" else (True, False)
            text = "GSI 已安装，请重启 CS2。" if directory else "配置已保存，请手动安装 CS2 GSI。"
            self._notice("AutoClip", text)
            if missing and sys.platform == "win32" and self._notice(
                    "安装 FFmpeg", "是否打开 WinGet 联网安装 Gyan.FFmpeg.Essentials？", confirm="安装"):
                self._operation("winget")

    def _popup(self, title: str):
        dialog = self.tk.Toplevel(self.root, bg=self.colors.surface, padx=self.px(20), pady=self.px(18))
        dialog.withdraw()
        dialog.title(title)
        dialog.transient(self.root)
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        return dialog

    def _show_dialog(self, dialog) -> None:
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dialog.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dialog.winfo_reqheight()) // 2
        dialog.geometry(f"+{x}+{y}")
        dialog.deiconify()
        _set_titlebar(dialog, self.config.ui.theme == "dark")
        dialog.grab_set()
        dialog.focus_set()

    def _notice(self, title: str, message: str, *, confirm: str = "") -> bool:
        dialog = self._popup(title)
        dialog.resizable(False, False)
        accepted = False

        def accept():
            nonlocal accepted
            accepted = True
            dialog.destroy()

        self.ttk.Label(dialog, text=message, wraplength=self.px(440), justify="left").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, self.px(18)))
        if confirm:
            self.ttk.Button(dialog, text="取消", command=dialog.destroy).grid(row=1, column=0, sticky="e")
        self.ttk.Button(dialog, text=confirm or "确定", style="Primary.TButton", command=accept).grid(
            row=1, column=1, sticky="e", padx=(self.px(8), 0))
        dialog.grid_columnconfigure(0, weight=1)
        self._show_dialog(dialog)
        self.root.wait_window(dialog)
        return accepted

    def _diagnostic_dialog(self, report: str) -> None:
        dialog = self._popup("AutoClip 诊断")
        p = self.colors
        text = self.tk.Text(dialog, width=58, height=18, wrap="word", bg=p.canvas, fg=p.body,
                            font=(_FONT, 10), relief="flat", borderwidth=0, padx=self.px(16), pady=self.px(12),
                            highlightbackground=p.border, highlightcolor=p.border, highlightthickness=1,
                            selectbackground=p.selection, selectforeground=p.primary, inactiveselectbackground=p.selection,
                            spacing3=self.px(5), insertbackground=p.primary)
        text.tag_configure("section", foreground=p.primary, font=(_FONT, 10, "bold"))
        for line in report.splitlines(keepends=True):
            text.insert("end", line, "section" if line.strip() in {"连接状态", "录像与存储"} else "")
        text.configure(state="disabled")
        text.grid(row=0, column=0, columnspan=2, sticky="nsew", pady=(0, self.px(14)))
        scroll = self.ttk.Scrollbar(dialog, orient="vertical", command=text.yview)
        scroll.grid(row=0, column=2, sticky="ns", pady=(0, self.px(14)))
        text.configure(yscrollcommand=scroll.set)
        dialog.grid_rowconfigure(0, weight=1)
        dialog.grid_columnconfigure(0, weight=1)

        def copy() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(report)

        self.ttk.Button(dialog, text="复制全部", command=copy).grid(row=1, column=0, sticky="w")
        self.ttk.Button(dialog, text="关闭", style="Primary.TButton", command=dialog.destroy).grid(
            row=1, column=1, columnspan=2)
        self._show_dialog(dialog)

    def _hotkey_field(self, dialog, initial: str):
        binding = self.tk.StringVar(dialog, initial)
        held: set[str] = set()
        listening = False
        # Tk uses a separate Alt mask on Windows. Ignore toggle bits such as Num Lock.
        masks = {"Ctrl": 0x4, "Alt": 0x20000 if sys.platform == "win32" else 0x8, "Shift": 0x1}

        def idle() -> None:
            nonlocal listening
            listening = False
            parts = parse_hotkey(binding.get())
            label = " + ".join("Num " + part[3:] if part.startswith("Num") else part for part in parts)
            field.configure(text=label or "已禁用", style="Hotkey.TButton")

        def listen() -> None:
            nonlocal listening
            held.clear()
            listening = True
            field.focus_set()
            field.configure(text="请按下快捷键…（Esc 取消）", style="Listening.TButton")

        def clear() -> None:
            binding.set("")
            idle()

        def press(event):
            name = _event_key(event)
            if not listening:
                # Auto-repeat of the captured key must not reopen the field or dismiss Preferences.
                return "break" if name in held else None
            if not name:
                field.configure(text="不支持此键，请重试（Esc 取消）")
            else:
                held.add(name)
                if name not in MODIFIERS:
                    if name != "Escape":
                        modifiers = [m for m in MODIFIERS if m in held or event.state & masks[m]]
                        binding.set("+".join([*modifiers, name]))
                    idle()
            # Keep Escape, Tab and Space local to the recorder, ahead of the dialog and class bindings.
            return "break"

        def cancel(event) -> None:
            if event.widget is not field or event.type == self.tk.EventType.FocusOut:
                held.clear()
                if listening:
                    idle()

        field = self.ttk.Button(dialog, name="hotkey", cursor="hand2", command=listen)
        field.grid(row=4, column=1, sticky="ew")
        field.bind("<KeyPress>", press)
        field.bind("<KeyRelease>", lambda event: held.discard(_event_key(event)))
        field.bind("<FocusOut>", cancel)
        dialog.bind("<ButtonPress>", cancel, add="+")
        self.ttk.Button(dialog, text="清除", style="Clear.TButton", cursor="hand2", command=clear).grid(
            row=4, column=2, padx=(self.px(8), 0))
        idle()
        return binding

    def _preferences_dialog(self, startup: str) -> None:
        from tkinter import filedialog

        tk, ttk = self.tk, self.ttk
        dialog = self._popup("偏好设置")
        dialog.resizable(False, False)
        modes = {"kills_window": "首杀前至末杀后", "smart": "智能剪辑", "full_round": "完整回合", "none": "完整回放"}
        sounds = {"default": "默认提示音", "steam": "Steam 警告音"}
        rules, output = self.config.rules, self.config.output
        kills = tk.StringVar(dialog, str(rules.min_round_kills))
        wingman = tk.StringVar(dialog, str(rules.wingman_min_round_kills))
        mode = tk.StringVar(dialog, modes[output.trim_mode])
        sound = tk.StringVar(dialog, sounds[self.config.obs.frozen_frame_sound])
        folder = tk.StringVar(dialog, str(output.output_dir))
        delete = tk.BooleanVar(dialog, output.delete_raw_replay_after_trim)
        logon = tk.BooleanVar(dialog, startup == "enabled")
        tray_icon = tk.BooleanVar(dialog, self.config.ui.tray_icon)
        px = self.px
        for i, label in enumerate(("普通模式击杀门槛", "搭档模式击杀门槛", "剪辑方式", "画面冻结提示音",
                                   "手工现包快捷键", "高光保存目录")):
            ttk.Label(dialog, text=label).grid(row=i, column=0, sticky="w", padx=(0, px(24)), pady=px(12))
        for i, variable in enumerate((kills, wingman)):
            ttk.Spinbox(dialog, from_=1, to=128, width=7, textvariable=variable, font=(_FONT, 10)).grid(
                row=i, column=1, sticky="w")
        for i, (choices, variable) in enumerate(((modes, mode), (sounds, sound)), start=2):
            ttk.Combobox(dialog, values=list(choices.values()), state="readonly", textvariable=variable,
                         font=(_FONT, 10), cursor="hand2").grid(row=i, column=1, sticky="ew")
        key = self._hotkey_field(dialog, rules.manual_save_key)
        ttk.Entry(dialog, textvariable=folder, width=34, font=(_FONT, 10)).grid(row=5, column=1, sticky="ew")

        def browse() -> None:
            selected = filedialog.askdirectory(parent=dialog, title="选择高光保存目录", initialdir=folder.get())
            if selected:
                folder.set(selected)

        ttk.Button(dialog, text="浏览…", command=browse).grid(row=5, column=2, padx=(px(8), 0))
        ttk.Frame(dialog, style="Rule.TFrame", height=1).grid(row=6, column=0, columnspan=3, sticky="ew", pady=px(12))
        for i, (label, variable) in enumerate((("剪辑并验证成功后删除 OBS 原片", delete),
                                               ("登录 Windows 时自动启动后台服务", logon)), start=7):
            check = ttk.Checkbutton(dialog, text=label, variable=variable, cursor="hand2")
            check.grid(row=i, column=0, columnspan=3, sticky="w", pady=px(4))
        if startup not in {"missing", "disabled", "enabled"}:
            check.configure(state="disabled", text="登录启动项不可用，请检查 Windows 任务计划程序", cursor="")
        tray = ttk.Checkbutton(dialog, text="启用系统托盘图标（关闭窗口时最小化到托盘）", variable=tray_icon,
                               cursor="hand2")
        tray.grid(row=9, column=0, columnspan=3, sticky="w", pady=px(4))
        if sys.platform != "win32":
            tray.configure(state="disabled", cursor="")
        error = ttk.Label(dialog, foreground=self.colors.error)

        def save() -> None:
            try:
                values = [int(v.get()) for v in (kills, wingman)]
                if min(values) < 1 or not folder.get().strip():
                    raise ValueError
            except ValueError:
                error.configure(text="请填写正整数击杀门槛和高光保存目录。")
                error.grid(row=10, column=0, columnspan=3, sticky="w", pady=px(5))
                return
            options = dict(kills=values[0], wingman=values[1], mode=next(k for k in modes if modes[k] == mode.get()),
                           frozen_frame_sound=next(k for k in sounds if sounds[k] == sound.get()),
                           manual_save_key=key.get(),
                           delete=delete.get(), folder=folder.get(), tray_icon=tray_icon.get())
            change = logon.get() if logon.get() != (startup == "enabled") else None
            dialog.destroy()
            self._operation(("save-preferences", (options, change)))

        ttk.Button(dialog, text="取消", command=dialog.destroy).grid(row=11, column=1, sticky="e", pady=(px(16), 0))
        ttk.Button(dialog, text="保存", style="Primary.TButton", command=save).grid(row=11, column=2, pady=(px(16), 0))
        self._show_dialog(dialog)

    def _theme_label(self) -> str:
        return "切换浅色主题" if self.config.ui.theme == "dark" else "切换深色主题"

    def _toggle_theme(self) -> None:
        self._operation(("theme", "light" if self.config.ui.theme == "dark" else "dark"))

    def _apply_config(self, config: AppConfig) -> None:
        previous = self.config.ui
        self.config = config
        self._last_json_state = None
        if previous.theme != config.ui.theme:
            self.colors = _PALETTES[config.ui.theme]
            self.root.configure(bg=self.colors.canvas)
            self._styles()
            self.theme_button.configure(text=self._theme_label())
            self.settings_menu.configure(bg=self.colors.surface, highlightbackground=self.colors.line)
            self._paint_status()
            _set_titlebar(self.root, config.ui.theme == "dark")
        if previous.tray_icon != config.ui.tray_icon:
            self._sync_tray()

    def _styles(self) -> None:
        px, p = self.px, self.colors
        style = self.ttk.Style(self.root)
        style.configure(".", background=p.surface, foreground=p.primary, font=(_FONT, 10),
                        bordercolor=p.border, darkcolor=p.surface, lightcolor=p.surface,
                        selectbackground=p.selection, selectforeground=p.primary, focuscolor=p.secondary)
        style.map(".", background=[("active", p.surface), ("disabled", p.surface)],
                  foreground=[("disabled", p.muted)], selectbackground=[("!focus", p.selection)],
                  selectforeground=[("!focus", p.primary)])
        style.configure("TFrame", background=p.canvas)
        style.configure("Rule.TFrame", background=p.line)
        style.configure("Title.TLabel", background=p.canvas, font=(_FONT, 17, "bold"))
        style.configure("Section.TLabel", background=p.canvas, font=(_FONT, 12, "bold"))
        style.configure("Status.TLabel", background=p.canvas, foreground=p.secondary, font=(_FONT, 9))
        style.configure("Value.TLabel", background=p.canvas, foreground=p.primary, font=(_FONT, 13, "bold"))
        style.configure("Queue.TLabel", background=p.canvas, foreground=p.amber, font=(_FONT, 9))
        style.configure("Alert.TLabel", background=p.stripe, foreground=p.amber, font=(_FONT, 9))

        # Clam skips the outline for flat relief. Matching both bevel colors to the face leaves a 1px edge.
        style.configure("TButton", width=0, borderwidth=1, padding=(px(12), px(5)), font=(_FONT, 9))
        for name, bg, fg, border, hover, pressed in (
            ("TButton", p.surface, p.primary, p.border, p.hover, p.selection),
            ("Flat.TButton", p.canvas, p.body, None, p.hover, p.selection),
            ("Menu.TButton", p.surface, p.primary, None, p.hover, p.selection),
            ("Hotkey.TButton", p.canvas, p.primary, p.border, p.hover, p.selection),
            ("Listening.TButton", p.canvas, p.amber, p.amber, p.canvas, p.canvas),
            ("Clear.TButton", p.surface, p.secondary, None, p.hover, p.selection),
            ("Outline.TButton", p.canvas, p.body, p.border, p.hover, p.selection),
            ("Primary.TButton", p.primary, p.canvas, None, p.body, p.secondary),
            ("Danger.TButton", "#C63029", "#FFFFFF", None, "#D53932", "#A42621"),
            ("Compact.TButton", p.canvas, p.amber, p.border, p.hover, p.selection),
            ("Stripe.Compact.TButton", p.stripe, p.amber, p.border, p.hover, p.selection),
            ("Hover.Compact.TButton", p.hover, p.amber, p.border, p.hover, p.selection),
            ("Selected.Compact.TButton", p.selection, p.amber, p.border, p.hover, p.selection),
        ):
            colors = [("disabled", bg if border else p.stripe), ("pressed", pressed), ("active", hover)]
            outline = [("focus", p.secondary), ("active", p.secondary)] if border else colors
            style.configure(name, background=bg, foreground=fg, bordercolor=border or bg, lightcolor=bg, darkcolor=bg,
                            relief="raised" if border else "flat")
            style.map(name, background=colors, lightcolor=colors, darkcolor=colors, bordercolor=outline,
                      foreground=[("disabled", p.muted)])
        style.configure("Menu.TButton", anchor="w", padding=(px(12), px(7)))
        for name in ("Hotkey.TButton", "Listening.TButton"):
            style.configure(name, anchor="w", font=(_FONT, 10), padding=(px(8), px(5)))
        style.map("Listening.TButton", bordercolor=[("!disabled", p.amber)])
        style.configure("Compact.TButton", padding=0)
        for name in ("Primary.TButton", "Danger.TButton"):
            style.configure(name, font=(_FONT, 9, "bold"), padding=(px(14), px(6)))

        for control in ("TEntry", "TSpinbox", "TCombobox"):
            style.configure(control, fieldbackground=p.canvas, background=p.canvas, foreground=p.primary,
                            insertcolor=p.primary, bordercolor=p.border, lightcolor=p.canvas, darkcolor=p.canvas,
                            arrowcolor=p.primary, arrowsize=px(15), padding=(px(8), px(5)))
            style.map(control, fieldbackground=[("readonly", p.canvas)], foreground=[("readonly", p.primary)],
                      background=[("active", p.hover), ("readonly", p.canvas)],
                      lightcolor=[("focus", p.canvas)], darkcolor=[("focus", p.canvas)],
                      bordercolor=[("focus", p.secondary), ("active", p.secondary)])
        style.configure("ComboboxPopdownFrame", background=p.border, bordercolor=p.border, relief="flat")
        # The dropdown itself is a classic Tk Listbox, outside the ttk style.
        for option, value in (("background", p.canvas), ("foreground", p.body), ("selectBackground", p.selection),
                              ("selectForeground", p.primary), ("font", (_FONT, 10)), ("borderWidth", 0)):
            self.root.option_add(f"*TCombobox*Listbox.{option}", value)
        style.configure("TCheckbutton", indicatorbackground=p.canvas, indicatorforeground=p.canvas,
                        upperbordercolor=p.border, lowerbordercolor=p.border, indicatormargin=(0, 0, px(8), 0))
        style.map("TCheckbutton", indicatorbackground=[("disabled", p.border), ("selected", p.primary),
                                                       ("active", p.hover)], foreground=[("disabled", p.muted),
                                                                                         ("active", p.primary)])

        style.configure("Treeview", background=p.canvas, fieldbackground=p.canvas, foreground=p.body,
                        font=(_FONT, 10), rowheight=px(42), borderwidth=0, relief="flat")
        style.map("Treeview", background=[("selected", p.selection)], foreground=[("selected", p.primary)])
        style.configure("Treeview.Heading", background=p.canvas, foreground=p.muted, font=(_FONT, 9),
                        padding=(px(3), px(8)))
        self._heading_line.put(p.line, to=(0, 0, 1, 1))
        style.configure("Vertical.TScrollbar", arrowsize=px(9), background=p.thumb, troughcolor=p.canvas,
                        bordercolor=p.thumb, lightcolor=p.thumb, darkcolor=p.thumb, relief="flat",
                        borderwidth=0, gripcount=0)
        style.map("Vertical.TScrollbar", background=[("pressed", p.secondary), ("active", p.border)])

    def _paint_status(self) -> None:
        self.table.tag_configure("hover", background=self.colors.hover)
        self.table.tag_configure("stripe", background=self.colors.stripe)
        self._paint_dots()

    def _paint_dots(self) -> None:
        for dot, role in zip(self._dots, self._dot_roles):
            dot.configure(foreground=getattr(self.colors, role))

    def _build(self) -> None:
        tk, ttk, px = self.tk, self.ttk, self.px
        style = ttk.Style(self.root)
        style.theme_use("clam")
        # One stretchable pixel under each heading stays aligned during column resizing.
        self._heading_line = tk.PhotoImage(master=self.root, width=1, height=1)
        style.element_create("Heading.rule", "image", self._heading_line, sticky="ew")
        style.layout("Treeview.Heading", [
            ("Treeheading.cell", {"sticky": "nswe"}),
            ("Heading.rule", {"side": "bottom", "sticky": "ew"}),
            ("Treeheading.padding", {"sticky": "nswe", "children": [("Treeheading.text", {"sticky": "we"})]}),
        ])
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns",
                     "children": [("Vertical.Scrollbar.thumb", {"sticky": "nswe"})]})])
        self._styles()
        root = self.root
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(6, weight=1)
        margin = px(24)
        header = ttk.Frame(root)
        header.grid(row=0, column=0, sticky="ew", padx=margin, pady=px(15))
        header.grid_columnconfigure(0, weight=1)
        ttk.Label(header, text="AutoClip", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(header, text="刷新", style="Flat.TButton", cursor="hand2",
                   command=self._refresh_now).grid(row=0, column=1)
        ttk.Button(header, text="录像目录", style="Flat.TButton", cursor="hand2",
                   command=lambda: self.worker.command("open-folder")).grid(row=0, column=2)
        self.settings_button = ttk.Button(header, text="设置", style="Flat.TButton", cursor="hand2",
                                          command=self._toggle_settings)
        self.settings_button.grid(row=0, column=3)
        ttk.Frame(header, style="Rule.TFrame", width=1, height=px(20)).grid(row=0, column=4, padx=(px(6), px(18)))
        self.service_button = ttk.Button(header, command=self._toggle_service)
        self.service_button.grid(row=0, column=5)
        self._build_settings()
        ttk.Frame(root, style="Rule.TFrame", height=1).grid(row=1, column=0, sticky="ew")

        self.alert = ttk.Label(root, style="Alert.TLabel", anchor="w", justify="left", wraplength=px(700),
                               padding=(margin, px(6)))
        self.alert.grid(row=2, column=0, sticky="ew")
        self.alert.grid_remove()
        self.alert.bind("<Button-1>", self._dismiss_error)

        strip = ttk.Frame(root)
        strip.grid(row=3, column=0, sticky="ew", pady=px(20))
        self.service_queue_var = tk.StringVar()
        self._dots = []
        self._sublines = []
        metrics = (("后台服务", self.service_value_var, self.service_sub_var),
                   ("OBS 回放缓存", self.obs_value_var, self.obs_sub_var),
                   ("当前对局", self.cs2_value_var, self.cs2_sub_var))
        for index, (title, value, sub) in enumerate(metrics):
            column = index * 2
            strip.grid_columnconfigure(column, weight=1, uniform="metrics")
            if index:
                ttk.Frame(strip, style="Rule.TFrame", width=1).grid(row=0, column=column - 1, sticky="ns")
            metric = ttk.Frame(strip)
            metric.grid(row=0, column=column, sticky="nsew", padx=margin)
            metric.grid_columnconfigure(1, weight=1)
            dot = ttk.Label(metric, text="■", style="Status.TLabel")
            dot.grid(row=0, column=0, sticky="w", padx=(0, px(6)))
            self._dots.append(dot)
            ttk.Label(metric, text=title, style="Status.TLabel").grid(row=0, column=1, sticky="w")
            value_label = ttk.Label(metric, textvariable=value, style="Value.TLabel", justify="left")
            value_label.grid(row=1, column=0, columnspan=2, sticky="w", pady=(px(6), 0))
            sub_label = ttk.Label(metric, textvariable=sub, style="Status.TLabel", justify="left")
            sub_label.grid(row=2, column=0, columnspan=2, sticky="w", pady=(px(4), 0))
            self._sublines.append((sub_label, sub))
            labels = [value_label, sub_label]
            if index == 0:
                self.service_queue_label = ttk.Label(metric, textvariable=self.service_queue_var,
                                                     style="Queue.TLabel", justify="left")
                self.service_queue_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(px(3), 0))
                self.service_queue_label.grid_remove()
                labels.append(self.service_queue_label)

            def resize_labels(event, labels=tuple(labels)):
                for label in labels:
                    label.configure(wraplength=max(px(120), event.width))

            metric.bind("<Configure>", resize_labels)
        ttk.Frame(root, style="Rule.TFrame", height=1).grid(row=4, column=0, sticky="ew")

        section = ttk.Frame(root)
        section.grid(row=5, column=0, sticky="ew", padx=margin, pady=(px(17), px(6)))
        section.grid_columnconfigure(0, weight=1)
        ttk.Label(section, textvariable=self.count_var, style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.play_button = ttk.Button(section, text="播放选中", style="Outline.TButton",
                                      command=self._open_selected, state="disabled")
        self.play_button.grid(row=0, column=1, padx=(0, px(8)))
        self.locate_button = ttk.Button(section, text="定位文件", style="Outline.TButton",
                                        command=self._locate_selected, state="disabled")
        self.locate_button.grid(row=0, column=2)

        self.table_frame = ttk.Frame(root)
        self.table_frame.grid(row=6, column=0, sticky="nsew", padx=margin, pady=(0, px(12)))
        self.table_frame.grid_rowconfigure(0, weight=1)
        self.table_frame.grid_columnconfigure(0, weight=1)
        columns = ("time", "map_round", "reason", "duration", "action")
        self.table = ttk.Treeview(self.table_frame, columns=columns, show="headings", selectmode="browse")
        for column, heading, width, minimum, anchor, stretch in (
            ("time", "保存时间", 165, 150, "w", False),
            ("map_round", "地图 / 回合", 155, 135, "w", False),
            ("reason", "保存原因", 225, 130, "w", True),
            ("duration", "时长", 84, 75, "e", False),
            ("action", "操作", 122, 112, "center", False),
        ):
            self.table.heading(column, text=heading, anchor=anchor)
            self.table.column(column, width=px(width), minwidth=px(minimum), anchor=anchor, stretch=stretch)
        self.table.grid(row=0, column=0, sticky="nsew")
        self._paint_status()
        self.table.bind("<<TreeviewSelect>>", self._style_actions)
        self.table.bind("<Configure>", self._fit_table_columns)
        self.table.bind("<ButtonRelease-1>", self._position_actions)
        self.table.bind("<B1-Motion>", self._position_actions)
        self.table.bind("<Motion>", lambda e: self._hover(self.table.identify_row(e.y)))
        self.table.bind("<Leave>", lambda _: self._hover(""))
        self.table.bind("<Double-1>", self._double_click_row)
        self.table.bind("<Return>", lambda _: self._open_selected())
        scroll = ttk.Scrollbar(self.table_frame, orient="vertical", command=self.table.yview)
        scroll.grid(row=0, column=1, sticky="ns", padx=(px(5), 0))

        def scrolled(first, last):
            scroll.set(first, last)
            self._hover("")
            self._position_actions()

        self.table.configure(yscrollcommand=scrolled)
        self.empty_label = ttk.Label(self.table_frame, text="暂无高光录像", style="Status.TLabel")
        self.empty_label.place(relx=0.5, rely=0.5, anchor="center")

    def _fit_table_columns(self, _event: Any = None) -> None:
        """Keep the fixed columns visible; only the reason column absorbs extra width."""
        if not self.table.winfo_exists():
            return
        fixed = sum(self.table.column(name, "width") for name in ("time", "map_round", "duration", "action"))
        available = self.table.winfo_width()
        reason = max(self.table.column("reason", "minwidth"), available - fixed)
        self.table.column("reason", width=reason)
        self._position_actions()

    def _hover(self, iid: str) -> None:
        if iid == self._hover_row:
            return
        if self._hover_row and self.table.exists(self._hover_row):
            tags = ("stripe",) if self.table.index(self._hover_row) % 2 else ()
            self.table.item(self._hover_row, tags=tags)
        if iid:
            self.table.item(iid, tags=("hover",))
        self._hover_row = iid
        self._style_actions()

    def _style_actions(self, _event=None) -> None:
        selection = self.table.selection()
        for iid, button in self._compact_buttons.items():
            if iid in selection:
                prefix = "Selected."
            elif iid == self._hover_row:
                prefix = "Hover."
            else:
                prefix = "Stripe." if self.table.tag_has("stripe", iid) else ""
            button.configure(style=prefix + "Compact.TButton")

    def _position_actions(self, _event=None) -> None:
        # Treeview 8.6 has no per-cell widgets. Its scroll callback covers
        # the wheel, keyboard, scrollbar, and programmatic selection changes.
        for iid, button in self._compact_buttons.items():
            bounds = self.table.bbox(iid, "action")
            if not bounds or bounds[1] + (bounds[3] + self.px(28)) // 2 > self.table.winfo_height():
                button.place_forget()
                continue
            x, y, width, height = bounds
            button.place(x=x + width // 2, y=y + height // 2, anchor="center",
                         width=min(width - self.px(8), self.px(104)), height=self.px(28))

    def _set_action(self, iid: str, action: str, busy: bool) -> None:
        if not action:
            if button := self._compact_buttons.pop(iid, None):
                button.destroy()
            return
        button = self._compact_buttons.get(iid)
        if button is None:
            button = self.ttk.Button(self.table, style="Compact.TButton", takefocus=False,
                                     command=lambda: self.worker.command(("compact", self.row_file[iid])))
            button.bind("<Enter>", lambda _: self._hover(iid))
            button.bind("<Double-1>", lambda _: "break")
            button.bind("<MouseWheel>", lambda e: self.table.event_generate("<MouseWheel>", delta=e.delta))
            self._compact_buttons[iid] = button
        button.configure(text=action, state="disabled" if busy else "normal", cursor="" if busy else "hand2")

    def _double_click_row(self, event: Any) -> str:
        if self.table.identify_column(event.x) != "#5" and self.table.identify_row(event.y):
            self._open_selected()
        return "break"

    def _selected(self) -> str:
        selected = self.table.selection()
        return (self.row_file.get(selected[0]) if selected else None) or (self._rows[-1][0] if self._rows else "")

    def _open_selected(self) -> None:
        if filename := self._selected():
            self.worker.command(("open-clip", filename))

    def _locate_selected(self) -> None:
        if filename := self._selected():
            self.worker.command(("locate", filename))

    def _sync_tray(self) -> None:
        if not self.config.ui.tray_icon or sys.platform != "win32":
            self._remove_tray()
        elif self._tray is None:
            try:
                # Re-entering Tcl from a ctypes window procedure corrupts Tk's thread state.
                # Queue the action and let the worker post a virtual event to the Tk loop.
                self._tray = WindowsTray(self._icon_file, lambda action: self.worker.command(("tray", action)))
                self.worker.wake_ui = self._wake_ui
            except OSError:
                self._tray_unavailable()
            self._update_controls()

    def _remove_tray(self) -> None:
        self.worker.wake_ui = None
        if self._tray is not None:
            self._tray.close()
            self._tray = None
            if not self._destroyed and self.root.state() == "withdrawn":
                self._restore()

    def _tray_unavailable(self) -> None:
        self._remove_tray()
        self._error = "系统托盘不可用，关闭窗口将退出控制台。"

    def _wake_ui(self) -> None:
        try:
            self.root.event_generate("<<TrayWake>>", when="tail")
        except (RuntimeError, self.tk.TclError):
            # The event loop can already have exited during shutdown.
            pass

    def _tray_wake(self, _event) -> None:
        if not self._destroyed:
            if self._after is not None:
                self.root.after_cancel(self._after)
            self._drain()

    def _tray_action(self, action: str) -> None:
        if self._destroyed or self._tray is None:
            return
        if action == "show":
            self._restore()
        elif (action, self._daemon_state) in {("start", "absent"), ("stop", "running")}:
            self._toggle_service()
        elif action == "exit":
            self.close()
        elif action == "unavailable":
            self._tray_unavailable()
            self._update_controls()

    def _request_close(self) -> None:
        if self._tray is None:
            self.close()
        else:
            self._pause()
            self.root.withdraw()

    def _restore(self) -> None:
        if self.root.state() in {"iconic", "withdrawn"}:
            self.root.deiconify()
        self._resume()
        target = self.root.grab_current() or self.root
        target.lift()
        target.focus_force()

    def _on_unmap(self, event: Any) -> None:
        if event.widget is not self.root or self._destroyed:
            return
        self._pause()

    def _pause(self) -> None:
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

    def _toggle_service(self) -> None:
        if self._switching or self._daemon_state not in {"absent", "running"}:
            return
        starting = self._daemon_state == "absent"
        self._switching = "启动中…" if starting else "停止中…"
        self._error = ""
        self._update_controls()
        if starting:
            self.worker.start_daemon()
        else:
            self.worker.stop_daemon()
        self._check_soon()

    def _refresh_now(self) -> None:
        self._error = ""
        self._update_controls()
        self.worker.command("refresh")
        self._check_soon()

    def _drain(self) -> None:
        self._after = None
        if self._destroyed:
            return
        try:
            while not self._destroyed:
                if self._deferred and not self.worker.paused.is_set():
                    kind, value = self._deferred.pop(0)
                else:
                    kind, value = self.events.get_nowait()
                if kind == "snapshot":
                    snapshot = self.worker.take_snapshot()
                    if snapshot is not None:
                        self._snapshot(snapshot)
                elif kind == "done":
                    if value in {"start", "stop"}:
                        self._switching = ""
                        self._update_controls()
                    else:
                        self._operations = max(0, self._operations - 1)
                elif kind == "config":
                    self._apply_config(value)
                elif kind == "tray":
                    self._tray_action(value)
                elif kind == "sound-note":
                    self._error = value
                    self._update_controls()
                elif kind == "message":
                    self._error = f"操作失败  ·  {value[1]}"
                    self._update_controls()
                elif self.worker.paused.is_set():
                    self._deferred.append((kind, value))
                else:
                    self._dialog(kind, value)
        except queue.Empty:
            pass
        if not self._destroyed and not self.worker.paused.is_set() and self._after is None:
            delay = 40 if self._switching or self._operations else 600
            self._after = self.root.after(delay, self._drain)

    def _dismiss_error(self, _event) -> None:
        self._error = ""
        self._update_controls()

    def _update_controls(self) -> None:
        if self._tray is not None:
            try:
                self._tray.update(self._daemon_state, self._attention, bool(self._switching))
            except OSError:
                self._tray_unavailable()
        label = self._switching or {
            "running": "● 停止服务", "absent": "启动服务", "stopping": "停止中…", "initial": "检测中…",
        }.get(self._daemon_state, "状态未知")
        enabled = not self._switching and self._daemon_state in {"absent", "running"}
        self.service_button.configure(text=label, state="normal" if enabled else "disabled",
                                      style="Danger.TButton" if self._daemon_state == "running" else "Primary.TButton",
                                      cursor="hand2" if enabled else "")
        if alert := self._error or self._warning:
            self.alert.configure(text=alert + "    ×" if self._error else alert,
                                 cursor="hand2" if self._error else "")
            self.alert.grid()
        else:
            self.alert.grid_remove()

    def _snapshot(self, snapshot: Mapping[str, Any]) -> None:
        status = snapshot.get("status")
        status = status if isinstance(status, Mapping) else {}
        online = bool(snapshot.get("online"))
        obs_connected = bool(status.get("obs_connected"))
        replay_active = bool(status.get("replay_buffer_active"))
        daemon = snapshot.get("daemon", "running" if online else "absent")
        self._daemon_state = daemon
        self._warning = {
            "mismatch": "请核对当前配置是否属于正在运行的服务。",
            "incompatible": "服务端口被其他程序占用，请检查端口设置。",
            "timeout": "服务响应超时，请刷新或运行诊断。",
            "inaccessible": "无法连接后台服务，请运行诊断。",
            "unknown": "暂时无法确认服务状态，请刷新或运行诊断。",
        }.get(daemon, "")
        if online and status.get("degraded"):
            self._warning = ("有录像暂时无法归档，正在自动重试。" if status.get("archive_errors")
                             else "部分任务异常，请在设置中运行诊断。")
        if online:
            uptime = _format_uptime_cn(status.get("uptime_sec"))
            self.service_value_var.set(f"已运行 {uptime}" if uptime else "运行中")
            saved = _integer(status.get("saved_clips", status.get("saved_clips_session")))
            if status.get("capture_only"):
                saved = _integer(status.get("capture_counts", {}).get("CAPTURED"))
            saved_text = f"本次已保存 {saved} 段" if saved is not None else ""
            if status.get("capture_only"):
                saved_text = " · ".join(filter(None, ("仅在 OBS 端保存", saved_text)))
            self.service_sub_var.set(saved_text)
        else:
            self.service_value_var.set({"absent": "已停止", "stopping": "停止中…"}.get(daemon, "状态未知"))
            self.service_sub_var.set("")
        pending_text = _pending_clip_text(status) if online else ""
        self.service_queue_var.set(pending_text)
        if pending_text:
            self.service_queue_label.grid()
        else:
            self.service_queue_label.grid_remove()

        if not online:
            self.obs_value_var.set("未检测")
            self.obs_sub_var.set("")
        elif obs_connected and replay_active:
            self.obs_value_var.set("缓存已就绪")
            self.obs_sub_var.set(f"{self.config.obs.replay_buffer_seconds:g} 秒缓存")
        elif obs_connected:
            self.obs_value_var.set({"starting": "缓存启动中", "interrupted": "缓存已中断"}.get(
                buffer_state(status), "缓存未开"))
            self.obs_sub_var.set("正在连接回放缓存" if buffer_state(status) == "starting" else "请在 OBS 中开启回放缓存")
        else:
            self.obs_value_var.set("等待连接")
            self.obs_sub_var.set("请打开 OBS 并启用 WebSocket")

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
                self.cs2_sub_var.set("此模式未开启自动保存")
            elif activity == "quiet":
                self.cs2_value_var.set(f"{map_name} · 等待更新")
                self.cs2_sub_var.set("暂未收到新的对局信息")
            else:
                round_number = status.get("current_round", status.get("round_no"))
                round_text = str(_integer(round_number) or "?")
                phase = str(status.get("current_phase") or "").lower()
                suffix = {"over": "结算中", "freezetime": "准备中", "live": "进行中"}.get(phase, "等待中")
                kills = _integer(status.get("current_kills", status.get("kills"))) or 0
                self.cs2_value_var.set(f"{map_name} · {mode_name}")
                self.cs2_sub_var.set(f"第 {round_text} 回合{suffix} · {kills} 杀")
        else:
            self.cs2_value_var.set("暂无对局")
            self.cs2_sub_var.set("等待新的对局信息" if online and activity == "stale" else "")

        obs_ready = online and obs_connected and replay_active
        self._attention = bool(self._warning or pending_text or not obs_ready or status.get("ready") is False)
        self._update_controls()
        self._dot_roles = (
            "amber" if self._warning else "ready" if online else "muted",
            "ready" if obs_ready else "amber" if online else "muted",
            "primary" if online and activity == "current" else "muted",
        )
        self._paint_dots()
        for label, value in self._sublines:
            if value.get():
                label.grid()
            else:
                label.grid_remove()

        rows = snapshot.get("rows", [])
        state = snapshot.get("json_state")
        if state == self._last_json_state and rows == self._rows:
            return
        self._last_json_state = state
        self._rows = rows
        self.count_var.set(f"高光录像 · {len(rows)} 段")
        for button in (self.play_button, self.locate_button):
            button.configure(state="normal" if rows else "disabled", cursor="hand2" if rows else "")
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
        busy = any(len(values) > 4 and values[4] == "精简中…" for _, values, _ in desired)
        for position, (iid, values, filename) in enumerate(desired):
            action = values[4] if len(values) > 4 else ""
            values = values[:4]
            if iid in existing:
                if tuple(self.table.item(iid, "values")) != values:
                    self.table.item(iid, values=values)
                self.table.move(iid, "", position)
            else:
                self.table.insert("", position, iid=iid, values=values)
            tags = ("stripe",) if position % 2 else ()
            self.table.item(iid, tags=("hover",) if iid == self._hover_row else tags)
            self.row_file[iid] = filename
            self._set_action(iid, action, busy)
        for iid in existing - used:
            self._set_action(iid, "", False)
            self.table.delete(iid)
            self.row_file.pop(iid, None)
        self._position_actions()
        if selected_filename:
            for iid, _values, filename in desired:
                if filename == selected_filename:
                    self.table.selection_set(iid)
                    self.table.focus(iid)
                    break
        self._style_actions()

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
        self._remove_tray()
        if self._after is not None:
            try:
                self.root.after_cancel(self._after)
            except self.tk.TclError:
                pass
            self._after = None
        self.worker.close()
        self._finish_close()

    def run(self) -> int:
        try:
            self.root.mainloop()
        finally:
            self.close()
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
    else:
        window.worker.command("replay-sound")
    return window.run()
