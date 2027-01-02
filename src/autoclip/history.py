"""Transactional highlight history, non-destructive legacy import and verified recovery."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing, contextmanager, ExitStack
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any
import uuid

from .instance_lock import InstanceLock
from .pending_store import _sync_directory

log = logging.getLogger(__name__)
DATABASE = "highlights.sqlite3"
BACKUP = "highlights.backup.sqlite3"
LEGACY = ("highlights.jsonl", "highlights.fallback.jsonl")
_FILENAME_TIME = re.compile(r"(?<!\d)(?P<date>\d{8})_(?P<time>\d{6})(?!\d)")
HISTORY_LIMIT = 100
# Match _file_stem and _publish, including legacy zero-headshot and collision suffixes.
_EXPORT_NAME = re.compile(
    r"(?P<stamp>\d{8}_\d{6})_(?P<map>[a-z0-9_-]{1,48})_R(?P<round>\d{2,})_(?P<kills>\d+)K"
    r"(?:_(?P<hs>\d+)HS)?(?P<tags>(?:_KNIFE)?(?:_ZEUS)?(?:_AWP)?)(?:_\d+)?"
    r"\.(?:mp4|mkv|mov|flv|ts|m4v)", re.IGNORECASE | re.ASCII,
)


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
        try:
            return _format_datetime(saved_iso)
        except (OSError, ValueError, OverflowError):
            pass  # Outside the host's local-time range. Try the export name.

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
    if type(epoch) in (int, float) and 1_000_000_000 < epoch < math.inf:
        try:
            return _format_datetime(datetime.fromtimestamp(float(epoch)).astimezone())
        except (OSError, OverflowError, ValueError):
            pass
    return "未知时间"


@contextmanager
def _writer(directory: Path):
    """Serialize migration, publication, backup and recovery across GUI and daemon."""
    lock = InstanceLock(directory / DATABASE, None)
    deadline = time.monotonic() + 3
    while True:
        try:
            lock.acquire()
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        yield
    finally:
        lock.close()


@dataclass
class History:
    records: list[dict] = field(default_factory=list)
    warning: str = ""
    notice: str = ""
    blocked: list[Path] = field(default_factory=list)


def history_signature(directory: Path, blocked=()) -> tuple:
    """Only cheap metadata probes on an unchanged dashboard poll."""
    result = []
    for path in (directory, *(directory / name for name in (DATABASE, BACKUP, *LEGACY))):
        try:
            info = path.stat()
            if path in blocked:
                with path.open("rb"):
                    pass
            result.append((info.st_ino, info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            result.append(None)
        except OSError:
            result.append(False)
    return tuple(result)


def _export_records(directory: Path):
    with os.scandir(directory) as entries:
        for entry in entries:
            match = _EXPORT_NAME.fullmatch(entry.name)
            if not match or not entry.is_file(follow_symlinks=False):
                continue
            try:
                datetime.strptime(match["stamp"], "%Y%m%d_%H%M%S")
            except ValueError:
                continue
            yield dict(filename=entry.name, map_name=match["map"], round_num=int(match["round"]),
                       own_kills=int(match["kills"]), own_hs_kills=int(match["hs"] or 0),
                       special_tags=match["tags"].split("_")[1:])


def _create(db: sqlite3.Connection) -> None:
    db.executescript("""
        PRAGMA application_id = 1094929488;
        PRAGMA user_version = 1;
        CREATE TABLE clips (name TEXT PRIMARY KEY, saved TEXT NOT NULL, priority INTEGER NOT NULL,
                            payload TEXT NOT NULL);
        CREATE INDEX recent ON clips(saved DESC);
        CREATE TABLE legacy (source TEXT, fingerprint BLOB, raw BLOB NOT NULL, valid INTEGER NOT NULL,
                             UNIQUE(source, fingerprint));
        CREATE TABLE snapshot (generation INTEGER, digest BLOB);
    """)


def _digest(db: sqlite3.Connection) -> bytes:
    # quick_check detects page damage, but a valid row can also disappear or
    # be silently truncated. Seal the logical contents in the same transaction.
    digest = hashlib.sha256()
    for name, saved, priority, payload in db.execute("SELECT * FROM clips ORDER BY name"):
        digest.update(f"{name}\0{saved}\0{priority}\0{payload}\n".encode())
    for source, fingerprint, raw, valid in db.execute("SELECT * FROM legacy ORDER BY rowid"):
        digest.update(source.encode() + fingerprint + bytes([valid]) + len(raw).to_bytes(8, "little") + raw)
    return digest.digest()


def _seal(db: sqlite3.Connection, generation: int) -> None:
    db.execute("DELETE FROM snapshot")
    db.execute("INSERT INTO snapshot VALUES (?, ?)", (generation, _digest(db)))


class _Damaged(Exception):
    pass


def _verify(db: sqlite3.Connection) -> tuple[int, bytes]:
    if db.execute("PRAGMA application_id").fetchone()[0] != 1094929488:
        raise ValueError("Unrecognized database")
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("Unsupported database version")
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise _Damaged("SQLite integrity check failed")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"clips", "legacy", "snapshot"} <= tables:
        raise _Damaged("Incomplete history schema")
    row = db.execute("SELECT generation, digest FROM snapshot").fetchone()
    if not row or row[1] != _digest(db):
        raise _Damaged("History checksum mismatch")
    return row


def _open(path: Path, *, writable: bool) -> sqlite3.Connection:
    if path.is_symlink():
        raise PermissionError("Refusing a linked database")
    with path.open("rb") as stream:
        if not stream.read(1):
            raise _Damaged("Empty database")
    mode = "rw" if writable else "ro"
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True, timeout=0.5)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        if writable:
            db.execute("PRAGMA synchronous=FULL")
    except BaseException:
        db.close()
        raise
    return db


def _inspect(path: Path, stack: ExitStack, result: History, writable: bool):
    """Distinguish physical corruption from ACL, sharing and newer-schema failures."""
    try:
        db = _open(path, writable=writable)
        try:
            version = _verify(db)
        except BaseException:
            db.close()
            raise
        stack.callback(db.close)
        return db, version, "ok"
    except FileNotFoundError:
        return None, None, "missing"
    except (_Damaged, sqlite3.Error, OSError, ValueError) as exc:
        log.warning("Checking %s: %s", path, exc)
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if isinstance(exc, _Damaged) or code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return None, None, "damaged"
        result.blocked.append(path)
        if isinstance(exc, ValueError):
            result.warning = "录像库版本不兼容，已保留原文件。请使用较新版本打开。"
        elif path.name == BACKUP:
            result.warning = "无法读取录像备份，已保留原文件。请检查文件权限。"
        else:
            result.warning = "录像库暂时无法访问，已保留原文件。请检查权限或文件占用。"
        return None, None, "blocked"


def _copy_db(source: sqlite3.Connection, dest: sqlite3.Connection) -> None:
    def progress(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError("History busy")
    source.backup(dest, progress=progress)


def _publish(db: sqlite3.Connection, path: Path, damaged: bool) -> None:
    """Never install a private-directory ACL, an unchecked snapshot or a partial file."""
    fd, name = tempfile.mkstemp(prefix=".history-", suffix=".tmp", dir=path.parent)
    os.close(fd)
    temp = Path(name)
    try:
        with closing(sqlite3.connect(temp, timeout=0.5)) as staged:
            _copy_db(db, staged)
            _verify(staged)
        if any(os.path.lexists(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")):
            raise OSError("Database has an active journal")
        if damaged:
            # Retain the exact bytes before replacement, including partially recoverable pages.
            quarantine = path.with_name(f"{path.name}.{uuid.uuid4().hex}.damaged")
            with path.open("rb") as original, quarantine.open("xb") as copy:
                while chunk := original.read(1024 * 1024):
                    copy.write(chunk)
                copy.flush()
                os.fsync(copy.fileno())
        os.replace(temp, path)
        _sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _put(db, record, priority):
    name = record["filename"].casefold()
    current = db.execute("SELECT priority, payload FROM clips WHERE name=?", (name,)).fetchone()
    if current:
        if priority == 0:
            return
        old = json.loads(current[1])
        # Keep extra fields from split sources. A later import can never undo a
        # committed edit or replace a real record with filename guesses.
        if current[0] > priority:
            if old.get("clip_id") and record.get("clip_id") not in (None, old["clip_id"]):
                return
            record = {**record, **old}
            priority = current[0]
        elif current[0] > 0 and priority < 3:
            record = {**old, **record}
        if record == old and priority == current[0]:
            return
    # A moved/restored file's mtime must not reorder undated legacy entries.
    saved = format_saved_time(record)
    db.execute("INSERT OR REPLACE INTO clips VALUES (?, ?, ?, ?)",
               (name, "" if saved == "未知时间" else saved, priority, json.dumps(record, allow_nan=False)))


def _import(db, directory, result):
    bad = merged = 0
    for priority, name in enumerate(reversed(LEGACY), 1):
        path = directory / name
        try:
            with path.open("rb") as source:
                for raw in source:
                    if not raw.strip():
                        continue
                    # Retain all source bytes, even conflicting versions of a filename.
                    fingerprint = hashlib.sha256(raw).digest()
                    added = db.execute("INSERT OR IGNORE INTO legacy VALUES (?, ?, ?, 1)",
                                       (name, fingerprint, raw))
                    if not added.rowcount:
                        continue
                    try:
                        record = json.loads(raw.decode("utf-8-sig"))
                        filename = record.get("filename") if isinstance(record, dict) else None
                        if (not isinstance(filename, str) or not filename or "\0" in filename
                                or Path(filename).name != filename):
                            raise ValueError("Invalid clip name")
                        _put(db, record, priority)
                        merged += int(priority == 1)
                    except (ValueError, RecursionError, OverflowError):
                        db.execute("UPDATE legacy SET valid=0 WHERE source=? AND fingerprint=?", (name, fingerprint))
                        bad += 1
        except FileNotFoundError:
            pass
        except OSError as exc:
            result.blocked.append(path)
            result.warning = result.warning or "旧索引无法读取，已显示可恢复的录像。请检查权限后刷新。"
            log.warning("Reading %s: %s", path, exc)
    try:
        for record in _export_records(directory):
            _put(db, record, 0)
    except OSError:
        result.warning = result.warning or "无法读取录像目录，请检查路径和访问权限。"
    if bad:
        result.notice = f"已隔离 {bad} 条异常记录，原索引已保留。"
    elif merged and not result.notice:
        result.notice = "已将备用索引中的录像合并到录像库。"


def _recent(db):
    rows = db.execute("SELECT payload FROM clips ORDER BY saved DESC, rowid DESC LIMIT ?", (HISTORY_LIMIT,))
    return list(reversed([json.loads(row[0]) for row in rows]))


def _maintain(directory: Path, *, persist=True, incoming=None) -> History:
    primary, backup = directory / DATABASE, directory / BACKUP
    result = History()
    with ExitStack() as stack:
        live, version, state = _inspect(primary, stack, result, persist)
        good, previous, safety = _inspect(backup, stack, result, False)
        persist = persist and state != "blocked"
        restore = live is None or (previous is not None and previous[0] > version[0])
        if not persist or restore:
            db = stack.enter_context(closing(sqlite3.connect(":memory:")))
            base = good if restore else live
            if base:
                _copy_db(base, db)
            else:
                _create(db)
        else:
            db = live
        if restore and good:
            result.notice = "已从备份恢复录像库。"
        elif state == "damaged":
            result.notice = "已从可用记录重建录像库，损坏的原文件已保留。"
        if good and live and previous != version:
            # A stale but structurally valid copy may predate a successful commit.
            # Take the union before advancing either copy.
            other = live if restore else good
            db.executemany("""INSERT INTO clips VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET
                              saved=excluded.saved, priority=excluded.priority, payload=excluded.payload
                              WHERE excluded.priority > clips.priority""",
                           other.execute("SELECT * FROM clips"))
            db.executemany("INSERT OR IGNORE INTO legacy VALUES (?, ?, ?, ?)",
                           other.execute("SELECT * FROM legacy"))
        if live and live is not db:
            live.close()
        if good:
            good.close()
        generation = max((v[0] for v in (version, previous) if v), default=0)
        _import(db, directory, result)
        if incoming:
            _put(db, incoming, 3)
        changed = db.total_changes > 0
        result.records = _recent(db)
        if not persist or (not live and not good and not changed):
            result.notice = ""
            if state == "damaged" and not good and not changed:
                result.warning = "录像库损坏，暂未找到可恢复的记录。原文件已保留。"
            return result
        if changed:
            _seal(db, generation + 1)
        db.commit()
        if restore:
            _publish(db, primary, state == "damaged" or live is not None)
        if safety != "blocked" and (changed or not good or (not restore and previous != version)):
            try:
                _publish(db, backup, safety == "damaged")
                if safety == "damaged" and not result.notice:
                    result.notice = "已重新创建录像备份，损坏的原文件已保留。"
            except (OSError, sqlite3.Error, _Damaged, ValueError) as exc:
                log.warning("Could not update %s: %s", backup, exc)
                result.warning = result.warning or "录像库已保存，备份未更新。请检查权限和磁盘空间。"
        return result


def load_history(directory: Path, *, persist: bool = True) -> History:
    try:
        try:
            directory.stat()
        except FileNotFoundError:
            return History()
        with _writer(directory):
            return _maintain(directory, persist=persist)
    except (OSError, sqlite3.Error, _Damaged, ValueError) as exc:
        log.warning("History unavailable, using read-only recovery: %s", exc)
        try:
            result = _maintain(directory, persist=False)
        except (OSError, sqlite3.Error, _Damaged, ValueError):
            result = History()
        result.warning = result.warning or "录像库暂时无法更新。请检查权限、磁盘空间或文件占用。"
        return result


def save_highlight(directory: Path, record: dict) -> None:
    """Keep the JSONL export usable independently of the SQLite database."""
    try:
        with _writer(directory):
            for name in LEGACY:
                path = directory / name
                try:
                    # Separate a torn last line without altering any original bytes.
                    with path.open("a+b") as stream:
                        if stream.tell():
                            stream.seek(-1, os.SEEK_END)
                            if stream.read(1) != b"\n":
                                stream.write(b"\n")
                        stream.write(json.dumps(record).encode() + b"\n")
                    break
                except OSError as exc:
                    log.warning("Cannot append metadata to %s: %s", path, exc)
            result = _maintain(directory, incoming=record)
            if result.warning:
                log.warning("%s", result.warning)
    except (OSError, sqlite3.Error, _Damaged, ValueError) as exc:
        log.warning("Archived %s but could not update the database: %s", record["filename"], exc)


@contextmanager
def edit_history(directory: Path, original: dict, updated: dict):
    """Commit the indexed edit while the caller can still roll back the video."""
    with _writer(directory):
        _maintain(directory)
        with closing(_open(directory / DATABASE, writable=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            generation, _ = _verify(db)
            row = db.execute("SELECT payload FROM clips WHERE name=?",
                             (original["filename"].casefold(),)).fetchone()
            if row is None or json.loads(row[0]) != original:
                raise ValueError("高光记录已变更，请刷新后再试。")
            _put(db, updated, 4)
            _seal(db, generation + 1)
            yield
            db.commit()
            # A backup failure after the commit must not roll back only the video.
            try:
                backup = directory / BACKUP
                with ExitStack() as stack:
                    _, _, state = _inspect(backup, stack, History(), False)
                if state != "blocked":
                    _publish(db, backup, state == "damaged")
            except (OSError, sqlite3.Error, _Damaged, ValueError) as exc:
                log.warning("Could not back up edited history: %s", exc)
