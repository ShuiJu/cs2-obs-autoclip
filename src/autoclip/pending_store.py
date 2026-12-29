"""Crash-safe persistence for replay clips saved by OBS but not archived yet."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import ntpath
import os
import re
import stat
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any

from .state_machine import KillObservation, RoundContext, _MAX_ROUND_KILLS

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReplayIdentity:
    size: int
    mtime_ns: int
    device: int
    inode: int

    @classmethod
    def read(cls, path: Path) -> ReplayIdentity:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise ValueError(f"Expected a non-empty regular recording: {path}")
        return cls(info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino)

    def verify(self, path: Path) -> None:
        if self != self.read(path):
            raise ValueError(f"Replay identity changed: {path}")

    @classmethod
    def parse(cls, data: object) -> ReplayIdentity | None:
        if data is None:
            return None
        if not isinstance(data, dict) or any(type(v) is not int for v in data.values()):
            raise ValueError("Invalid replay identity")
        identity = cls(**data)
        if identity.size <= 0:
            raise ValueError("Invalid replay size")
        return identity


def _valid_id(value: object) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", value)
            or (ntpath.isreserved(value) if hasattr(ntpath, "isreserved") else PureWindowsPath(value).is_reserved())):
        raise ValueError("Invalid pending clip id")
    return value


@dataclass(slots=True)
class PendingClip:
    """A durable replay job. ``record_id`` is stable across restarts."""

    record_id: str
    replay_path: Path
    saved_at: float
    saved_at_wall: str
    context: RoundContext
    identity: ReplayIdentity | None = None
    generation: str | None = None
    owned: bool = False
    target: Path | None = None
    target_identity: ReplayIdentity | None = None

    @property
    def source(self) -> Path:
        return self.replay_path

    def to_record(self) -> dict[str, Any]:
        context = asdict(self.context)
        context["special_tags"] = sorted(self.context.special_tags)
        return {
            "version": 4,
            "id": self.record_id,
            "identity": asdict(self.identity) if self.identity else None,
            "generation": self.generation,
            "owned": self.owned,
            "target": str(self.target) if self.target else None,
            "target_identity": asdict(self.target_identity) if self.target_identity else None,
            "replay_path": str(self.replay_path),
            "saved_at": self.saved_at,
            "saved_at_wall": self.saved_at_wall,
            "context": context,
        }


_CONTEXT_FIELDS = frozenset(RoundContext.__dataclass_fields__)


def _finite(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def _observation(data: object) -> KillObservation:
    if not isinstance(data, dict):
        raise ValueError("Invalid observation")
    obs = KillObservation(**data)
    if (not _finite(obs.observed_at)
            or (obs.since is not None and (not _finite(obs.since) or obs.since > obs.observed_at))
            or type(obs.kills) is not int or not 1 <= obs.kills <= _MAX_ROUND_KILLS
            or (obs.headshots is not None and (type(obs.headshots) is not int or not 0 <= obs.headshots <= obs.kills))
            or (obs.weapon is not None and not isinstance(obs.weapon, str))
            or obs.weapon_confidence not in {"high", "candidate", "unknown"}
            or obs.timing_confidence not in {"observed", "interval", "unknown"}
            or (obs.timing_confidence == "observed" and
                (obs.kills != 1 or obs.since is None or obs.since >= obs.observed_at))):
        raise ValueError("Invalid kill evidence")
    return obs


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
        if name in {"map_name", "map_mode", "map_phase", "trigger_reason", "round_outcome"}:
            if not isinstance(item, str):
                raise ValueError(f"context.{name} is not a string")
        elif name in {"round_num", "own_kills", "own_hs_kills", "best_headshot_streak",
                      "awp_kills", "post_death_kills"}:
            if type(item) is not int or item < 0:
                raise ValueError(f"context.{name} is not an integer")
        elif name in {"saved_for_round", "timing_uncertain", "headshots_known"}:
            if type(item) is not bool:
                raise ValueError(f"context.{name} is not a boolean")
        elif name in {"round_started_at", "round_ended_at", "death_at", "best_double_sec", "best_triple_sec"}:
            if item is not None and not _finite(item):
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
        elif name == "observations":
            if not isinstance(item, list) or len(item) > _MAX_ROUND_KILLS:
                raise ValueError("Invalid observation list")
            item = [_observation(entry) for entry in item]
        elif name in {"special_tags", "rule_reasons"}:
            if not isinstance(item, list) or not all(isinstance(x, str) for x in item):
                raise ValueError(f"Invalid context.{name}")
            if name == "special_tags":
                item = set(item)
        kwargs[name] = item
    ctx = RoundContext(**kwargs)
    if ctx.own_hs_kills > ctx.own_kills or (ctx.observations and sum(o.kills for o in ctx.observations) != ctx.own_kills):
        raise ValueError("Inconsistent kill counts")
    # Pre-v3 jobs could expand one counter increase into repeated timestamps.
    if not ctx.observations and any(a >= b for a, b in zip(ctx.kill_timestamps, ctx.kill_timestamps[1:])):
        ctx.timing_uncertain = True
        ctx.kill_timestamps.clear()
    return ctx


def _parse(value: object) -> PendingClip:
    if not isinstance(value, dict):
        raise ValueError("record is not an object")
    version = value.get("version", 1)
    if type(version) is not int or version not in {1, 2, 3, 4}:
        raise ValueError("Unsupported pending clip version")
    record_id = _valid_id(value.get("id"))
    replay_path = value.get("replay_path")
    saved_at = value.get("saved_at")
    saved_at_wall = value.get("saved_at_wall", value.get("saved_at_iso"))
    if not isinstance(replay_path, str) or not replay_path or "\0" in replay_path:
        raise ValueError("missing replay_path")
    if (not isinstance(saved_at, (int, float)) or isinstance(saved_at, bool)
            or not math.isfinite(saved_at)):
        raise ValueError("invalid saved_at")
    if not isinstance(saved_at_wall, str) or not saved_at_wall:
        raise ValueError("missing wall timestamp")
    datetime.fromisoformat(saved_at_wall)
    identity = ReplayIdentity.parse(value.get("identity"))
    generation = value.get("generation")
    if generation is not None and (generation != record_id or identity is None):
        raise ValueError("Invalid capture generation")
    owned = value.get("owned", False) if version >= 2 else False
    if type(owned) is not bool or (owned and generation is None):
        raise ValueError("Invalid ownership evidence")
    if owned and (not Path(replay_path).is_absolute() or not Path(replay_path).name):
        raise ValueError("Invalid managed replay path")
    if owned and version < 4:
        # v1.0 could already have moved the recording before shutdown.
        original = Path(replay_path)
        staged = original.with_name(f"AutoClip-{record_id}{original.suffix}")
        if staged.exists():
            replay_path = str(staged)
    target = Path(value["target"]) if value.get("target") else None
    target_identity = ReplayIdentity.parse(value.get("target_identity"))
    if bool(target) != bool(target_identity):
        raise ValueError("Incomplete publication evidence")
    return PendingClip(record_id, Path(replay_path), float(saved_at), saved_at_wall,
                       _context(value.get("context")), identity, generation, owned, target, target_identity)


def _sync_directory(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class PendingStore:
    """One atomically replaced file per job. Only startup enumerates the queue."""

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = Path(output_dir)
        self.directory = self.output_dir / "pending"
        self.path = self.output_dir / ".pending_clips.json"  # legacy
        self._lock = threading.RLock()
        self.invalid = 0

    def recovery_store(self) -> PendingStore:
        """An independent journal, discoverable even if the output volume goes offline."""
        base = os.environ.get("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME")
        root = Path(base) if base else Path.home() / ".local" / "state"
        key = os.path.normcase(os.path.abspath(self.output_dir))
        return PendingStore(root / "cs2-obs-autoclip" / "recovery" / hashlib.sha256(os.fsencode(key)).hexdigest())

    def job_path(self, record_id: str) -> Path:
        return self.directory / f"{_valid_id(record_id)}.json"

    def _write(self, record: PendingClip) -> None:
        path = self.job_path(record.record_id)
        payload = json.dumps(record.to_record(), ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False).encode("utf-8")
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".job-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            _sync_directory(self.directory)
        finally:
            Path(name).unlink(missing_ok=True)

    def _migrate(self) -> None:
        try:
            items = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                raise ValueError("Expected a pending clip list")
        except FileNotFoundError:
            return
        except (ValueError, RecursionError) as error:
            self.invalid += 1
            log.error("Unreadable legacy queue retained at %s: %s", self.path, error)
            return

        for index, item in enumerate(items):
            try:
                record = _parse(item)
                # Legacy jobs predate ownership evidence. Never authorize their cleanup.
                record.owned = False
                record.generation = None
                record.target = record.target_identity = None
            except (TypeError, ValueError, KeyError, OverflowError, RecursionError) as error:
                self.invalid += 1
                log.warning("Legacy entry %d retained in migration backup: %s", index, error)
                continue
            # An interrupted import can leave an identical job, a conflicting
            # id or even a damaged destination. Never replace another job.
            original_id = record.record_id
            collision = 0
            while (path := self.job_path(record.record_id)).exists():
                try:
                    if json.loads(path.read_text(encoding="utf-8")) == record.to_record():
                        break
                except (OSError, ValueError, RecursionError):
                    pass
                collision += 1
                record.record_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{original_id}/{index}/{collision}").hex
            else:
                self._write(record)
        # A partial write aborts startup, leaving the original list for retry.
        # Retain malformed/unknown fields verbatim, outside the live queue.
        backup = self.path.with_name(f"{self.path.name}.{self.new_id()}.migrated")
        self.path.rename(backup)
        _sync_directory(self.output_dir)
        log.info("Migrated legacy queue. Original retained at %s", backup)

    def load(self) -> list[PendingClip]:
        with self._lock:
            self.invalid = 0
            self._migrate()
            try:
                paths = sorted(self.directory.iterdir())
            except FileNotFoundError:
                return []
            records = []
            for path in paths:
                if path.suffix != ".json":
                    continue
                try:
                    if path.is_symlink():
                        raise ValueError("Unexpected link")
                    record = _parse(json.loads(path.read_text(encoding="utf-8")))
                    if path.name != self.job_path(record.record_id).name:
                        raise ValueError("Record id and filename differ")
                except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as error:
                    self.invalid += 1
                    log.error("Skipping unreadable job, retained at %s: %s", path, error)
                    continue
                records.append(record)
            return sorted(records, key=lambda job: (job.saved_at_wall, job.saved_at))

    def add(self, record: PendingClip) -> None:
        with self._lock:
            self._write(record)

    def remove(self, record_id: str) -> None:
        with self._lock:
            try:
                self.job_path(record_id).unlink()
            except FileNotFoundError:
                return
            _sync_directory(self.directory)

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex
