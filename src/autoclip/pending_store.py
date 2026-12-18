"""Crash-safe persistence for replay clips saved by OBS but not archived yet."""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .state_machine import RoundContext

log = logging.getLogger(__name__)


@dataclass(slots=True)
class PendingClip:
    """A durable replay job. ``record_id`` is stable across restarts."""

    record_id: str
    replay_path: Path
    saved_at: float
    saved_at_wall: str
    context: RoundContext

    def to_record(self) -> dict[str, Any]:
        context = asdict(self.context)
        context["special_tags"] = sorted(self.context.special_tags)
        return {
            "id": self.record_id,
            "replay_path": str(self.replay_path),
            "saved_at": self.saved_at,
            "saved_at_wall": self.saved_at_wall,
            "context": context,
        }


_CONTEXT_FIELDS = frozenset(RoundContext.__dataclass_fields__)


def _context(value: object) -> RoundContext:
    if not isinstance(value, dict):
        raise ValueError("context is not an object")
    if not _CONTEXT_FIELDS.issuperset(value):
        raise ValueError("context contains unknown fields")
    # Explicitly construct the dataclass so malformed values cannot leak into
    # the clipper (and so a future dataclass field gets a safe default).
    kwargs: dict[str, Any] = {}
    for name in _CONTEXT_FIELDS:
        if name not in value:
            continue
        item = value[name]
        if name in {"map_name", "map_mode", "map_phase", "trigger_reason"}:
            if not isinstance(item, str):
                raise ValueError(f"context.{name} is not a string")
        elif name in {"round_num", "own_kills", "own_hs_kills"}:
            if type(item) is not int:
                raise ValueError(f"context.{name} is not an integer")
        elif name in {"saved_for_round", "timing_uncertain"}:
            if type(item) is not bool:
                raise ValueError(f"context.{name} is not a boolean")
        elif name in {"round_started_at", "round_ended_at"}:
            if item is not None and (not isinstance(item, (int, float)) or isinstance(item, bool)
                                      or not math.isfinite(item)):
                raise ValueError(f"context.{name} is not a finite number")
        elif name in {"kill_timestamps"}:
            if not isinstance(item, list) or not all(
                    isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                    for x in item):
                raise ValueError("context.kill_timestamps is not a list of finite numbers")
            item = list(item)
        elif name == "kill_weapons":
            if not isinstance(item, list) or not all(x is None or isinstance(x, str) for x in item):
                raise ValueError("context.kill_weapons is not a list")
            item = list(item)
        elif name == "special_tags":
            if not isinstance(item, list) or not all(isinstance(x, str) for x in item):
                raise ValueError("context.special_tags is not a list")
            item = set(item)
        kwargs[name] = item
    return RoundContext(**kwargs)


def _parse(value: object) -> PendingClip:
    if not isinstance(value, dict):
        raise ValueError("record is not an object")
    record_id = value.get("id")
    replay_path = value.get("replay_path")
    saved_at = value.get("saved_at")
    saved_at_wall = value.get("saved_at_wall", value.get("saved_at_iso"))
    if not isinstance(record_id, str) or not record_id:
        raise ValueError("missing id")
    if not isinstance(replay_path, str) or not replay_path:
        raise ValueError("missing replay_path")
    if (not isinstance(saved_at, (int, float)) or isinstance(saved_at, bool)
            or not math.isfinite(saved_at)):
        raise ValueError("invalid saved_at")
    if not isinstance(saved_at_wall, str) or not saved_at_wall:
        raise ValueError("missing wall timestamp")
    return PendingClip(record_id, Path(replay_path), float(saved_at), saved_at_wall,
                       _context(value.get("context")))


class PendingStore:
    """Small, locked, atomically replaced JSON queue."""

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = Path(output_dir)
        self.path = self.output_dir / ".pending_clips.json"
        self._lock = threading.RLock()

    def _write(self, records: list[PendingClip]) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps([record.to_record() for record in records], ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
        fd, temporary = tempfile.mkstemp(prefix=".pending_clips.", suffix=".tmp",
                                         dir=str(self.output_dir))
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            # The file's rename is durable after its containing directory is
            # flushed where the platform permits it.
            if os.name != "nt":
                try:
                    directory_fd = os.open(self.output_dir, os.O_RDONLY)
                except OSError:
                    directory_fd = -1
                if directory_fd >= 0:
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def load(self) -> list[PendingClip]:
        with self._lock:
            try:
                with self.path.open("r", encoding="utf-8") as stream:
                    raw = json.load(stream)
            except FileNotFoundError:
                return []
            except (OSError, ValueError, TypeError) as error:
                log.warning("Ignoring corrupt pending clips file %s: %s", self.path, error)
                self._write([])
                return []
            if not isinstance(raw, list):
                log.warning("Ignoring corrupt pending clips file %s: expected a list", self.path)
                self._write([])
                return []
            valid: list[PendingClip] = []
            changed = False
            seen: set[str] = set()
            for item in raw:
                try:
                    record = _parse(item)
                    if record.record_id in seen:
                        raise ValueError("duplicate id")
                    seen.add(record.record_id)
                except (TypeError, ValueError, KeyError) as error:
                    log.warning("Removing corrupt pending clip from %s: %s", self.path, error)
                    changed = True
                else:
                    valid.append(record)
            if changed:
                self._write(valid)
            return valid

    def add(self, record: PendingClip) -> None:
        with self._lock:
            records = self.load()
            records = [item for item in records if item.record_id != record.record_id]
            records.append(record)
            self._write(records)

    def remove(self, record_id: str) -> None:
        with self._lock:
            records = self.load()
            filtered = [item for item in records if item.record_id != record_id]
            if len(filtered) != len(records):
                self._write(filtered)

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex
