"""Install the OBS replay notification script only in the selected offline collection."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import tempfile
from pathlib import Path, PureWindowsPath

from .config import ObsConfig
from .obs_config_reader import _read_ini
from .obs_restart import _obs_pid
from .replay_files import move_new

logger = logging.getLogger(__name__)
_SCRIPT = "replay_sound.lua"
_DEFER = "已暂缓安装回放提示音，请退出 OBS 后点击「设置 → 检测并配置本机」。"


def _collection(root: Path) -> Path | None:
    scenes = root / "basic" / "scenes"
    for source in ("user.ini", "global.ini"):
        ini = _read_ini(root / source)
        if ini is None:
            continue
        stem = ini.get("Basic", "SceneCollectionFile", fallback="")
        if not stem:
            stem = ini.get("Basic", "SceneCollection", fallback="")
        if not stem:
            continue
        if PureWindowsPath(stem).name != stem or ":" in stem:
            return None
        path = scenes / (stem if stem.lower().endswith(".json") else stem + ".json")
        return path if path.is_file() and not path.is_symlink() else None
    return None


def _asset() -> Path:
    package = Path(__file__).resolve().parent
    root = package.parent.parent if package.parent.name == "src" else package
    return Path(getattr(sys, "_MEIPASS", root)) / "assets" / _SCRIPT


def _running() -> bool:
    return _obs_pid(ctypes.WinDLL("kernel32", use_last_error=True)) is not None


def _stage(path: Path, contents: bytes) -> Path:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    return temp


def _install(root: Path, script: Path) -> str:
    scene = _collection(root)
    if scene is None:
        return ""
    original = scene.read_bytes()
    data = json.loads(original.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.setdefault("modules", {}), dict):
        raise ValueError("Invalid OBS collection")
    entries = data["modules"].setdefault("scripts-tool", [])
    if not isinstance(entries, list):
        raise ValueError("Invalid OBS scripts list")
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if isinstance(path, str) and PureWindowsPath(path).name.casefold() == _SCRIPT:
            return ""
    if _running():
        return _DEFER

    contents = _asset().read_bytes()
    script.parent.mkdir(parents=True, exist_ok=True)
    if not script.exists():
        staged = _stage(script, contents)
        try:
            move_new(staged, script)
        finally:
            staged.unlink(missing_ok=True)
    if script.is_symlink() or script.read_bytes() != contents:
        raise ValueError("Refusing to replace or register an unrelated script")

    entries.append({"path": script.as_posix(), "settings": {}, "enabled": True})
    encoded = json.dumps(data, ensure_ascii=False, indent=4, allow_nan=False).encode("utf-8")
    staged = _stage(scene, encoded)
    try:
        if _collection(root) != scene or scene.read_bytes() != original or _running():
            return _DEFER
        os.replace(staged, scene)
    finally:
        staged.unlink(missing_ok=True)
    return ""


def ensure_replay_sound(config: ObsConfig) -> str:
    """Return a non-modal setup hint when installation needs a retry."""
    appdata, local = os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")
    if (sys.platform != "win32" or config.host != "127.0.0.1" or config.capture_only
            or not appdata or not local):
        return ""
    try:
        return _install(Path(appdata) / "obs-studio", Path(local) / "CS2-OBS-AutoClip" / "scripts" / _SCRIPT)
    except (OSError, ValueError, RuntimeError, AttributeError, ctypes.ArgumentError):
        logger.warning("Cannot register OBS replay notification script", exc_info=True)
        return _DEFER
