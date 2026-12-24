"""Locate the Steam installation of CS2 and manage AutoClip's GSI file."""

from __future__ import annotations

import ntpath
import os
import sys
from importlib import resources
from pathlib import Path, PureWindowsPath
from string import Template
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Iterator, TypeAlias, TypeGuard

if TYPE_CHECKING:
    from .config import GsiConfig

GSI_FILENAME = "gamestate_integration_autoclip.cfg"
_TEMPLATE_NAME = GSI_FILENAME + ".tpl"
_KeyValues: TypeAlias = dict[str, "str | _KeyValues"]


def _kv_tokens(text: str) -> Iterator[tuple[str, bool]]:
    """Yield (value, structural brace), keeping quoted braces as ordinary strings."""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch.isspace():
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i + 2)
            i = len(text) if end < 0 else end + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("Unterminated KeyValues comment")
            i = end + 2
        elif ch in "{}":
            yield ch, True
            i += 1
        elif ch == '"':
            i += 1
            parts: list[str] = []
            start = i
            while i < len(text) and text[i] != '"':
                if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in '\\"':
                    parts.append(text[start:i])
                    parts.append(text[i + 1])
                    i += 2
                    start = i
                else:
                    i += 1
            if i == len(text):
                raise ValueError("Unterminated KeyValues string")
            parts.append(text[start:i])
            yield "".join(parts), False
            i += 1
        else:
            start = i
            i += 1
            while i < len(text) and not text[i].isspace() and text[i] not in '{}"':
                i += 1
            yield text[start:i], False


def _parse_keyvalues(text: str) -> _KeyValues:
    root: _KeyValues = {}
    stack = [root]
    key: str | None = None
    for token, brace in _kv_tokens(text.lstrip("\ufeff")):
        if brace and token == "}":
            if key is not None or len(stack) == 1:
                raise ValueError("Unexpected KeyValues closing brace")
            stack.pop()
        elif key is None:
            if brace:
                raise ValueError("Missing KeyValues object key")
            key = token.casefold()
        else:
            if brace:
                child: _KeyValues = {}
                stack[-1][key] = child
                stack.append(child)
            else:
                stack[-1][key] = token
            key = None
    if key is not None or len(stack) != 1:
        raise ValueError("Incomplete KeyValues document")
    return root


def _read_keyvalues(path: Path) -> _KeyValues:
    try:
        return _parse_keyvalues(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _registry_steam_path() -> Path | None:
    try:
        import winreg
    except ImportError:
        return None
    for hive, subkey, value in (
        ("HKEY_CURRENT_USER", r"Software\Valve\Steam", "SteamPath"),
        ("HKEY_LOCAL_MACHINE", r"Software\WOW6432Node\Valve\Steam", "InstallPath"),
        ("HKEY_LOCAL_MACHINE", r"Software\Valve\Steam", "InstallPath"),
    ):
        try:
            with winreg.OpenKey(getattr(winreg, hive), subkey) as key:
                path, _ = winreg.QueryValueEx(key, value)
        except OSError:
            continue
        if isinstance(path, str) and path and "\0" not in path:
            root = Path(path)
            if root.is_absolute() and (root / "steamapps").is_dir():
                return root
    programs = os.environ.get("ProgramFiles(x86)")
    return Path(programs) / "Steam" if programs else None


def _steam_libraries(root: Path) -> Iterator[Path]:
    yield root
    folders = _read_keyvalues(root / "steamapps" / "libraryfolders.vdf").get("libraryfolders")
    if not isinstance(folders, dict):
        return
    seen = {root}
    for key, entry in folders.items():
        if not key.isascii() or not key.isdecimal():
            continue
        path = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(path, str) or not path or "\0" in path:
            continue
        library = Path(path)
        if library.is_absolute() and library not in seen:
            seen.add(library)
            yield library


def _safe_install_name(name: object) -> TypeGuard[str]:
    if not isinstance(name, str) or not name or name.endswith((".", " ")):
        return False
    if any(ch in '/\\:<>|?*"' or ord(ch) < 32 for ch in name):
        return False
    if hasattr(ntpath, "isreserved"):
        return not ntpath.isreserved(name)
    return not PureWindowsPath(name).is_reserved()


def find_cs2_cfg_dir(steam_path: Path | None = None) -> Path | None:
    """Find an existing CS2 cfg directory named by a Steam app 730 manifest."""
    root = _registry_steam_path() if steam_path is None else steam_path
    if root is None:
        return None
    for library in _steam_libraries(root):
        steamapps = library / "steamapps"
        state = _read_keyvalues(steamapps / "appmanifest_730.acf").get("appstate")
        if not isinstance(state, dict) or state.get("appid", "730") != "730":
            continue
        name = state.get("installdir")
        if not _safe_install_name(name):
            continue
        common = steamapps / "common"
        install_dir = common / name
        cfg_dir = install_dir / "game" / "csgo" / "cfg"
        try:
            if not cfg_dir.is_dir():
                continue
            resolved_install = install_dir.resolve()
            if (
                resolved_install.parent == common.resolve()
                and cfg_dir.resolve().is_relative_to(resolved_install)
            ):
                return cfg_dir
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def _read_template() -> str:
    try:
        return resources.files("autoclip._templates").joinpath(_TEMPLATE_NAME).read_text(encoding="utf-8")
    except (ModuleNotFoundError, FileNotFoundError):
        root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
        return (root / "cfg" / _TEMPLATE_NAME).read_text(encoding="utf-8")


def _quote_value(value: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("GSI config values cannot contain control characters")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _gsi_payload(config: GsiConfig) -> bytes:
    if not config.auth_token.strip() or config.auth_token == "auto":
        raise ValueError("Generate a GSI auth token before installing the GSI config")
    if config.host != "127.0.0.1" or not 1 <= config.port <= 65535:
        raise ValueError("The GSI endpoint must use 127.0.0.1 and a valid port")
    uri = f"http://{config.host}:{config.port}/gsi"
    text = Template(_read_template()).substitute(uri=uri, token=_quote_value(config.auth_token))
    return text.encode("utf-8")


def uninstall_gsi(cfg_dir: Path, config: GsiConfig) -> bool:
    """Leave modified files and files belonging to other installations alone."""
    target = cfg_dir / GSI_FILENAME
    if target.is_symlink() or not target.is_file() or target.read_bytes() != _gsi_payload(config):
        return False
    target.unlink()
    return True


def install_gsi(cfg_dir: Path, config: GsiConfig) -> Path:
    """Render and atomically replace only AutoClip's GSI file if contents changed."""
    payload = _gsi_payload(config)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    target = cfg_dir / GSI_FILENAME
    if not target.is_symlink() and target.is_file():
        try:
            if target.read_bytes() == payload:
                return target
        except FileNotFoundError:
            pass  # Removed after is_file(); install a new copy.

    temporary: Path | None = None
    try:
        with NamedTemporaryFile(dir=cfg_dir, prefix=f".{GSI_FILENAME}.", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def read_installed_token(cfg_dir: Path) -> str | None:
    """Read the auth token (if any) from AutoClip's own GSI config."""
    target = cfg_dir / GSI_FILENAME
    if target.is_symlink() or not target.is_file():
        return None
    document = _read_keyvalues(target)
    if len(document) != 1:
        return None
    root = next(iter(document.values()))
    auth = root.get("auth") if isinstance(root, dict) else None
    token = auth.get("token") if isinstance(auth, dict) else None
    return token if isinstance(token, str) and token else None
