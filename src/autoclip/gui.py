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

from .clipper import MediaBlocked, resolve_media_tools
from .compaction import compact_highlight, dead_gaps
from .config import (AppConfig, RulesConfig, ensure_auth_token, load_config, local_settings, refresh_local_settings,
                     save_preferences)
from .daemon_control import Daemon, DaemonControl, task_state
from .diagnostics import buffer_state, diagnose, gsi_activity
from .instance_lock import InstanceLock
from .obs_config_reader import ObsSettings, read_obs_config
from .replay_sound import ensure_replay_sound
from .round_hotkey import KEYS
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
            if self._latest is None:
                self._emit("snapshot", None)
            self._latest = snapshot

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
                if action in ("start", "stop", "setup", "apply", "winget", "install", "diagnostics",
                              "preferences", "save-preferences"):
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
            if action == "compact":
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
        return "仅在 OBS 端保存"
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


_BG = "#11151D"
_PANEL = "#1A202B"
_BORDER = "#2D3748"
_FIELD = "#202938"
_TEXT = "#EEF3FB"
_MUTED = "#9FAFC5"
_ACCENT = "#79B7FF"
_SELECTION = "#294768"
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
        self.root.configure(bg=_BG)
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
        self.root.protocol("WM_DELETE_WINDOW", self.close)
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
        menu = self.settings_menu = self.tk.Frame(self.root, bg=_FIELD, highlightthickness=1,
                                                  highlightbackground="#3B4A60", padx=4, pady=4)
        actions = [
            ("偏好设置", lambda: self._operation("preferences")),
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
            if index == 2:
                self.tk.Frame(menu, height=1, bg="#38465B").pack(fill="x", padx=6, pady=4)
            item = self.ttk.Button(menu, text=label, style="Menu.TButton", width=18, cursor="hand2",
                                   command=lambda cmd=command: invoke(cmd))
            item.pack(fill="x")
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
                note += "重启后台服务后使用新设置。"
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
        dialog = self.tk.Toplevel(self.root, bg=_BG, padx=self.px(20), pady=self.px(18))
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
        _set_dark_titlebar(dialog)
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
        text = self.tk.Text(dialog, width=58, height=18, wrap="word", bg=_PANEL, fg=_TEXT,
                            font=(_FONT, 10), relief="flat", borderwidth=0, padx=self.px(16), pady=self.px(12),
                            highlightbackground=_BORDER, highlightcolor=_BORDER, highlightthickness=1,
                            selectbackground=_SELECTION, selectforeground=_TEXT, inactiveselectbackground=_SELECTION,
                            spacing3=self.px(5), insertbackground=_TEXT)
        text.tag_configure("section", foreground=_ACCENT, font=(_FONT, 10, "bold"))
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

    def _preferences_dialog(self, startup: str) -> None:
        from tkinter import filedialog

        tk, ttk = self.tk, self.ttk
        dialog = self._popup("偏好设置")
        dialog.resizable(False, False)
        modes = {"kills_window": "首杀前至末杀后", "smart": "智能剪辑", "full_round": "完整回合", "none": "完整回放"}
        sounds = {"default": "默认提示音", "steam": "Steam 警告音"}
        keys = {"\\": r"\（反斜杠，默认）", "": "禁用"}
        keys.update((key, key) for key in KEYS if key not in keys)
        rules, output = self.config.rules, self.config.output
        kills = tk.StringVar(dialog, str(rules.min_round_kills))
        wingman = tk.StringVar(dialog, str(rules.wingman_min_round_kills))
        mode = tk.StringVar(dialog, modes[output.trim_mode])
        sound = tk.StringVar(dialog, sounds[self.config.obs.frozen_frame_sound])
        key = tk.StringVar(dialog, keys[rules.manual_save_key.upper()])
        folder = tk.StringVar(dialog, str(output.output_dir))
        delete = tk.BooleanVar(dialog, output.delete_raw_replay_after_trim)
        logon = tk.BooleanVar(dialog, startup == "enabled")
        px = self.px
        for i, label in enumerate(("普通模式击杀门槛", "搭档模式击杀门槛", "剪辑方式", "画面冻结提示音",
                                   "手工现包快捷键", "高光保存目录")):
            ttk.Label(dialog, text=label).grid(row=i, column=0, sticky="w", padx=(0, px(24)), pady=px(12))
        for i, variable in enumerate((kills, wingman)):
            ttk.Spinbox(dialog, from_=1, to=128, width=7, textvariable=variable, font=(_FONT, 10)).grid(
                row=i, column=1, sticky="w")
        for i, (choices, variable) in enumerate(((modes, mode), (sounds, sound), (keys, key)), start=2):
            ttk.Combobox(dialog, values=list(choices.values()), state="readonly", textvariable=variable,
                         font=(_FONT, 10), cursor="hand2").grid(row=i, column=1, sticky="ew")
        ttk.Entry(dialog, textvariable=folder, width=34, font=(_FONT, 10)).grid(row=5, column=1, sticky="ew")

        def browse() -> None:
            selected = filedialog.askdirectory(parent=dialog, title="选择高光保存目录", initialdir=folder.get())
            if selected:
                folder.set(selected)

        ttk.Button(dialog, text="浏览…", command=browse).grid(row=5, column=2, padx=(px(8), 0))
        tk.Frame(dialog, bg=_BORDER, height=1).grid(row=6, column=0, columnspan=3, sticky="ew", pady=px(12))
        for i, (label, variable) in enumerate((("剪辑并验证成功后删除 OBS 原片", delete),
                                               ("登录 Windows 时自动启动后台服务", logon)), start=7):
            check = ttk.Checkbutton(dialog, text=label, variable=variable, cursor="hand2")
            check.grid(row=i, column=0, columnspan=3, sticky="w", pady=px(4))
        if startup not in {"missing", "disabled", "enabled"}:
            check.configure(state="disabled", text="登录启动项不可用，请检查 Windows 任务计划程序", cursor="")
        error = ttk.Label(dialog, foreground="#FFAC94")

        def save() -> None:
            try:
                values = [int(v.get()) for v in (kills, wingman)]
                if min(values) < 1 or not folder.get().strip():
                    raise ValueError
            except ValueError:
                error.configure(text="请填写正整数击杀门槛和高光保存目录。")
                error.grid(row=9, column=0, columnspan=3, sticky="w", pady=px(5))
                return
            options = dict(kills=values[0], wingman=values[1], mode=next(k for k in modes if modes[k] == mode.get()),
                           frozen_frame_sound=next(k for k in sounds if sounds[k] == sound.get()),
                           manual_save_key=next(k for k in keys if keys[k] == key.get()),
                           delete=delete.get(), folder=folder.get())
            change = logon.get() if logon.get() != (startup == "enabled") else None
            dialog.destroy()
            self._operation(("save-preferences", (options, change)))

        ttk.Button(dialog, text="取消", command=dialog.destroy).grid(row=10, column=1, sticky="e", pady=(px(16), 0))
        ttk.Button(dialog, text="保存", style="Primary.TButton", command=save).grid(row=10, column=2, pady=(px(16), 0))
        self._show_dialog(dialog)

    def _styles(self) -> None:
        px = self.px
        style = self.ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=_BG, foreground=_TEXT, font=(_FONT, 10), bordercolor=_BORDER,
                        darkcolor=_BORDER, lightcolor=_BORDER, selectbackground=_SELECTION, selectforeground=_TEXT)
        style.map(".", background=[("active", _BG), ("disabled", _BG)], foreground=[("disabled", _MUTED)],
                  selectbackground=[("!focus", _SELECTION)], selectforeground=[("!focus", _TEXT)])
        style.configure("Title.TLabel", font=(_FONT, 16, "bold"))
        style.configure("Section.TLabel", font=(_FONT, 11, "bold"))
        style.configure("CardTitle.TLabel", background=_PANEL, foreground=_MUTED, font=(_FONT, 9))
        style.configure("CardValue.TLabel", background=_PANEL, foreground=_TEXT, font=(_FONT, 12, "bold"))
        style.configure("CardSub.TLabel", background=_PANEL, foreground=_MUTED, font=(_FONT, 9))
        style.configure("Queue.TLabel", background=_PANEL, foreground=_ACCENT, font=(_FONT, 9))
        style.configure("QueueDeferred.TLabel", background=_PANEL, foreground="#F6C276", font=(_FONT, 9))

        style.configure("TButton", width=0, relief="flat", borderwidth=1, padding=(px(12), px(6)), font=(_FONT, 9))
        for name, bg, fg, hover, pressed in (
            ("TButton", "#283346", _TEXT, "#35455D", "#202C3E"),
            ("Primary.TButton", "#2966DA", "#FFFFFF", "#3778EA", "#2157BB"),
            ("Menu.TButton", _FIELD, _TEXT, "#304563", _SELECTION),
            ("Compact.TButton", "#1F3B5D", "#A4D2FF", "#2D5686", "#254870"),
        ):
            colors = [("disabled", "#242F40"), ("pressed", pressed), ("active", hover)]
            style.configure(name, background=bg, foreground=fg, bordercolor=bg, lightcolor=bg, darkcolor=bg)
            style.map(name, background=colors, lightcolor=colors, darkcolor=colors,
                      bordercolor=[("focus", _ACCENT), *colors], foreground=[("disabled", "#93A3BB")])
        style.configure("Menu.TButton", anchor="w", padding=(px(12), px(7)))
        style.configure("Compact.TButton", font=(_FONT, 9, "bold"), padding=0, bordercolor="#355D89")

        for control in ("TEntry", "TSpinbox", "TCombobox"):
            style.configure(control, fieldbackground=_FIELD, background=_FIELD, foreground=_TEXT, insertcolor=_TEXT,
                            bordercolor="#3B4960", lightcolor=_FIELD, darkcolor=_FIELD, arrowcolor=_TEXT,
                            arrowsize=px(15), padding=(px(8), px(5)))
            style.map(control, fieldbackground=[("readonly", _FIELD)], foreground=[("readonly", _TEXT)],
                      background=[("active", "#36465C"), ("readonly", _FIELD)],
                      lightcolor=[("focus", _FIELD)], darkcolor=[("focus", _FIELD)],
                      bordercolor=[("focus", _ACCENT), ("active", "#56749A")])
        style.configure("ComboboxPopdownFrame", background=_BORDER, bordercolor=_BORDER, relief="flat")
        # The dropdown itself is a classic Tk Listbox, outside the ttk style.
        for option, value in (("background", _FIELD), ("foreground", _TEXT), ("selectBackground", _SELECTION),
                              ("selectForeground", _TEXT), ("font", (_FONT, 10)), ("borderWidth", 0)):
            self.root.option_add(f"*TCombobox*Listbox.{option}", value)
        style.configure("TCheckbutton", indicatorbackground=_FIELD, indicatormargin=(0, 0, px(8), 0))
        style.map("TCheckbutton", indicatorbackground=[("disabled", _BORDER), ("selected", "#2966DA"),
                                                      ("active", "#38557A")], foreground=[("disabled", _MUTED),
                                                                                         ("active", _ACCENT)])

        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("Treeview", background=_PANEL, fieldbackground=_PANEL, foreground="#DBE5F2",
                        font=(_FONT, 10), rowheight=px(42), borderwidth=0, relief="flat")
        style.map("Treeview", background=[("selected", _SELECTION)], foreground=[("selected", "#FFFFFF")])
        style.configure("Treeview.Heading", background=_FIELD, foreground=_MUTED, bordercolor=_FIELD,
                        lightcolor=_FIELD, darkcolor=_FIELD, font=(_FONT, 9, "bold"), relief="flat",
                        borderwidth=0, padding=(px(3), px(8)))
        style.map("Treeview.Heading", background=[("active", "#283447")])
        style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns",
                     "children": [("Vertical.Scrollbar.thumb", {"sticky": "nswe"})]})])
        style.configure("Vertical.TScrollbar", arrowsize=px(10), background="#45536A", troughcolor=_PANEL,
                        bordercolor=_PANEL, lightcolor="#45536A", darkcolor="#45536A", relief="flat", borderwidth=0)
        style.map("Vertical.TScrollbar", background=[("pressed", _ACCENT), ("active", "#687E9E")])

    def _build(self) -> None:
        tk, ttk, px = self.tk, self.ttk, self.px
        self._styles()
        root_frame = ttk.Frame(self.root, padding=px(18))
        root_frame.grid(row=0, column=0, sticky="nsew")
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(0, weight=1)
        root_frame.grid_columnconfigure(0, weight=1)
        root_frame.grid_rowconfigure(4, weight=1)

        header = ttk.Frame(root_frame)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        ttk.Label(header, text="CS2 高光自动回放", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.service_button = ttk.Button(header, style="Primary.TButton", command=self._toggle_service)
        self.settings_button = ttk.Button(header, text="设置  ▾", cursor="hand2", command=self._toggle_settings)
        self.service_button.grid(row=0, column=1)
        ttk.Button(header, text="录像目录", cursor="hand2", command=lambda: self.worker.command("open-folder")).grid(
            row=0, column=2, padx=px(7))
        ttk.Button(header, text="刷新", cursor="hand2", command=self._refresh_now).grid(row=0, column=3)
        self.settings_button.grid(row=0, column=4, padx=(px(7), 0))
        self._build_settings()

        self.alert = tk.Label(root_frame, bg="#332A21", fg="#FFCE8B", font=(_FONT, 9), anchor="w",
                              justify="left", wraplength=px(700), padx=px(12), pady=px(6))
        self.alert.grid(row=1, column=0, sticky="ew", pady=(px(12), 0))
        self.alert.grid_remove()
        self.alert.bind("<Button-1>", self._dismiss_error)

        cards = ttk.Frame(root_frame)
        cards.grid(row=2, column=0, sticky="ew", pady=(px(16), px(14)))
        self.service_queue_var = tk.StringVar()
        self._card_dots = []
        self._card_subs = []
        card_data = (("后台服务", self.service_value_var, self.service_sub_var),
                     ("OBS 回放缓存", self.obs_value_var, self.obs_sub_var),
                     ("当前对局", self.cs2_value_var, self.cs2_sub_var))
        for column, (title, value, sub) in enumerate(card_data):
            cards.grid_columnconfigure(column, weight=1, uniform="cards")
            card = tk.Frame(cards, bg=_PANEL, highlightthickness=1, highlightbackground=_BORDER,
                            padx=px(14), pady=px(12))
            card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else px(5), px(5) if column < 2 else 0))
            card.grid_columnconfigure(0, weight=1)
            ttk.Label(card, text=title, style="CardTitle.TLabel").grid(row=0, column=0, sticky="w")
            dot = ttk.Label(card, text="●", style="CardTitle.TLabel", foreground="#65748B")
            dot.grid(row=0, column=1, sticky="e")
            self._card_dots.append(dot)
            value_label = ttk.Label(card, textvariable=value, style="CardValue.TLabel", justify="left")
            value_label.grid(row=1, column=0, columnspan=2, sticky="w", pady=(px(5), 0))
            sub_label = ttk.Label(card, textvariable=sub, style="CardSub.TLabel", justify="left")
            sub_label.grid(row=2, column=0, columnspan=2, sticky="w", pady=(px(4), 0))
            self._card_subs.append((sub_label, sub))
            card_labels = [value_label, sub_label]
            if column == 0:
                self.service_queue_label = ttk.Label(card, textvariable=self.service_queue_var,
                                                     style="Queue.TLabel", justify="left")
                self.service_queue_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(px(3), 0))
                self.service_queue_label.grid_remove()
                card_labels.append(self.service_queue_label)

            def resize_labels(event, labels=tuple(card_labels)):
                for label in labels:
                    label.configure(wraplength=max(px(120), event.width - px(30)))

            card.bind("<Configure>", resize_labels)

        section = ttk.Frame(root_frame)
        section.grid(row=3, column=0, sticky="ew", pady=(0, px(8)))
        section.grid_columnconfigure(0, weight=1)
        ttk.Label(section, textvariable=self.count_var, style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.play_button = ttk.Button(section, text="播放选中", command=self._open_selected, state="disabled")
        self.play_button.grid(row=0, column=1, padx=(0, px(7)))
        self.locate_button = ttk.Button(section, text="定位文件", command=self._locate_selected, state="disabled")
        self.locate_button.grid(row=0, column=2)

        self.table_frame = tk.Frame(root_frame, bg=_PANEL, highlightthickness=1, highlightbackground=_BORDER)
        self.table_frame.grid(row=4, column=0, sticky="nsew")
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
        self.table.grid(row=0, column=0, sticky="nsew", padx=(px(10), 0), pady=px(8))
        self.table.tag_configure("hover", background="#232E40")
        self.table.bind("<Configure>", self._fit_table_columns)
        self.table.bind("<ButtonRelease-1>", self._position_actions)
        self.table.bind("<B1-Motion>", self._position_actions)
        self.table.bind("<Motion>", lambda e: self._hover(self.table.identify_row(e.y)))
        self.table.bind("<Leave>", lambda _: self._hover(""))
        self.table.bind("<Double-1>", self._double_click_row)
        self.table.bind("<Return>", lambda _: self._open_selected())
        scroll = ttk.Scrollbar(self.table_frame, orient="vertical", command=self.table.yview)
        scroll.grid(row=0, column=1, sticky="ns", padx=(0, px(4)), pady=px(8))

        def scrolled(first, last):
            scroll.set(first, last)
            self._hover("")
            self._position_actions()

        self.table.configure(yscrollcommand=scrolled)
        self.empty_label = ttk.Label(self.table_frame, text="暂无高光录像", style="CardSub.TLabel")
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
            self.table.item(self._hover_row, tags=())
        if iid:
            self.table.item(iid, tags=("hover",))
        self._hover_row = iid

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
                        self._switching = ""
                        self._update_controls()
                    else:
                        self._operations = max(0, self._operations - 1)
                elif kind == "config":
                    self.config = value
                    self._last_json_state = None
                elif kind == "sound-note":
                    self._error = value
                    self._update_controls()
                elif kind == "message":
                    self._error = f"操作失败  ·  {value[1]}"
                    self._update_controls()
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
        label = self._switching or {
            "running": "停止服务", "absent": "启动服务", "stopping": "停止中…", "initial": "检测中…",
        }.get(self._daemon_state, "状态未知")
        enabled = not self._switching and self._daemon_state in {"absent", "running"}
        self.service_button.configure(text=label, state="normal" if enabled else "disabled",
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
        self._update_controls()

        if online:
            uptime = _format_uptime_cn(status.get("uptime_sec"))
            self.service_value_var.set(f"已运行 {uptime}" if uptime else "运行中")
            saved = _integer(status.get("saved_clips", status.get("saved_clips_session")))
            if status.get("capture_only"):
                saved = _integer(status.get("capture_counts", {}).get("CAPTURED"))
            self.service_sub_var.set(f"本次已保存 {saved} 段" if saved is not None else "")
        else:
            self.service_value_var.set({"absent": "已停止", "stopping": "停止中…"}.get(daemon, "状态未知"))
            self.service_sub_var.set("")
        pending_text = _pending_clip_text(status) if online else ""
        self.service_queue_var.set(pending_text)
        if pending_text:
            self.service_queue_label.grid()
            self.service_queue_label.configure(
                style="QueueDeferred.TLabel" if status.get("clip_deferred") and not status.get("clip_processing")
                else "Queue.TLabel")
        else:
            self.service_queue_label.grid_remove()

        if not online:
            self.obs_value_var.set("未检测")
            self.obs_sub_var.set("")
        elif obs_connected and replay_active:
            self.obs_value_var.set("缓存已就绪")
            self.obs_sub_var.set(f"最多保留 {self.config.obs.replay_buffer_seconds:g} 秒")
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

        neutral, ready, attention = "#63718A", "#48CFA1", "#F5B85E"
        colors = (
            attention if self._warning else ready if online else neutral,
            ready if online and obs_connected and replay_active else attention if online else neutral,
            _ACCENT if online and activity == "current" else neutral,
        )
        for dot, color in zip(self._card_dots, colors):
            dot.configure(foreground=color)
        for label, value in self._card_subs:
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
    else:
        window.worker.command("replay-sound")
    return window.run()
