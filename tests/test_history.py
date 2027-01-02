"""Recovery and upgrade paths use only the test's isolated output folder."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

import pytest

from autoclip.history import BACKUP, DATABASE, LEGACY, edit_history, load_history, save_highlight


def _rows(path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        return {key: json.loads(payload) for key, payload in db.execute("SELECT name, payload FROM clips")}


def test_lossless_upgrade_imports_all_records_once_and_isolates_bad_bytes(tmp_path):
    primary, fallback = (tmp_path / name for name in LEGACY)
    first = {"filename": "录像.mp4", "saved_at_iso": "2026-12-31T23:59:59.123456-05:00",
             "clip_id": "historical", "kill_offsets_sec": [3.1, 8.234], "compacted": True,
             "unknown": {"extra": [1, "地图", None, {"opaque": True}]}}
    lines = [json.dumps(first, ensure_ascii=False).encode() + b"\r\n"]
    lines.extend(json.dumps({"filename": f"{i}.mkv", "opaque": i}).encode() + b"\n" for i in range(120))
    bad = [b"\xffbroken\r\n", b"not JSON\n", b'{"filename":"truncated']
    primary.write_bytes(b"\xef\xbb\xbf" + lines[0] + bad[0] + b"".join(lines[1:]) + b"".join(bad[1:]))
    fallback.write_bytes(json.dumps(dict(first, fallback_field=7)).encode() + b'\n{"filename":"only.mov"}')
    originals = primary.read_bytes(), fallback.read_bytes()
    history = load_history(tmp_path)
    assert not history.warning and "隔离 3 条" in history.notice
    assert len(history.records) == 100  # presentation limit must never limit migration
    live, safety = tmp_path / DATABASE, tmp_path / BACKUP
    items = _rows(live)
    assert items == _rows(safety) and len(items) == 122
    assert items[first["filename"]] == dict(first, fallback_field=7)
    assert items["only.mov"] == {"filename": "only.mov"}
    with closing(sqlite3.connect(live)) as db:
        assert {r[0] for r in db.execute("SELECT raw FROM legacy WHERE NOT valid")} == set(bad)
        assert db.execute("SELECT count(*) FROM legacy").fetchone()[0] == 126
    before = (live.read_bytes(), safety.read_bytes())
    again = load_history(tmp_path)
    assert not again.warning and not again.notice
    assert before == (live.read_bytes(), safety.read_bytes())
    assert originals == (primary.read_bytes(), fallback.read_bytes())


@pytest.mark.parametrize("fault", ["missing", "truncated", "silent_loss"])
def test_validated_backup_recovers_without_promoting_bad_primary(tmp_path, fault):
    record = dict(filename="old.mp4", compacted=False, unknown=42)
    save_highlight(tmp_path, record)
    live, safety = tmp_path / DATABASE, tmp_path / BACKUP
    assert _rows(live) == _rows(safety) == {"old.mp4": record}
    updated = dict(record, compacted=True, achieved_duration_sec=10)
    with edit_history(tmp_path, record, updated):
        pass
    assert _rows(safety) == {"old.mp4": updated}
    before = safety.read_bytes()
    if fault == "missing":
        live.unlink()
    elif fault == "truncated":
        live.write_bytes(live.read_bytes()[:150])
    else:
        with closing(sqlite3.connect(live)) as db, db:
            db.execute("DELETE FROM clips")
    damaged = live.read_bytes() if live.exists() else None
    restored = load_history(tmp_path)
    assert "备份恢复" in restored.notice and not restored.warning
    assert restored.records == [updated] and _rows(live) == {"old.mp4": updated}
    assert safety.read_bytes() == before
    if damaged is not None:
        assert next(tmp_path.glob("highlights.sqlite3.*.damaged")).read_bytes() == damaged


def test_denied_primary_uses_backup_and_recovers_pending_legacy_rows_later(tmp_path, monkeypatch):
    live, safety = tmp_path / DATABASE, tmp_path / BACKUP
    original = {"filename": "a.mp4", "unknown": [3, "test"]}
    save_highlight(tmp_path, original)
    (tmp_path / LEGACY[0]).unlink()
    before = live.read_bytes(), safety.read_bytes()
    original_open = Path.open

    def deny(path, *args, **kwargs):
        if path == live:
            raise PermissionError("blocked")
        return original_open(path, *args, **kwargs)

    extra = {"filename": "b.mp4", "saved_at_iso": "2026-02-02T16:44:55"}
    with monkeypatch.context() as m:
        m.setattr(Path, "open", deny)
        save_highlight(tmp_path, extra)
        readonly = load_history(tmp_path)
        assert readonly.records == [original, extra] and "权限" in readonly.warning and not readonly.notice
    assert before == (live.read_bytes(), safety.read_bytes())
    assert load_history(tmp_path).records == [original, extra]
    assert _rows(live) == _rows(safety) == {"a.mp4": original, "b.mp4": extra}


def test_blocked_legacy_upgrade_promotes_filename_rows_after_permission_restored(tmp_path, monkeypatch):
    primary, fallback = (tmp_path / name for name in LEGACY)
    name = "20270102_222552_dust2_R17_4K_3HS.mp4"
    (tmp_path / name).write_bytes(b"video")
    old = dict(filename=name, clip_id="full", extra={"future": "kept"}, kill_offsets_sec=[1, 14])
    primary.write_bytes(json.dumps(old).encode() + b"\n")
    fallback.write_bytes(b'{"filename":"other.mp4","extra":5}\n')
    originals = primary.read_bytes(), fallback.read_bytes()
    original_open = Path.open

    def deny(path, *args, **kwargs):
        if path == primary:
            raise PermissionError("blocked")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "open", deny)
        result = load_history(tmp_path)
        assert "权限" in result.warning and len(result.records) == 2
        assert "kill_offsets_sec" not in _rows(tmp_path / DATABASE)[name.casefold()]
    assert not load_history(tmp_path).warning
    assert _rows(tmp_path / BACKUP) == {name.casefold(): old, "other.mp4": {"filename": "other.mp4", "extra": 5}}
    assert originals == (primary.read_bytes(), fallback.read_bytes())


def test_failed_backup_publication_keeps_verified_snapshot_and_retries(tmp_path, monkeypatch):
    save_highlight(tmp_path, dict(filename="original.mp4"))
    backup = tmp_path / BACKUP
    before = backup.read_bytes()
    replace = os.replace

    def deny(src, dst):
        if dst == backup:
            raise PermissionError("blocked")
        replace(src, dst)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", deny)
        save_highlight(tmp_path, dict(filename="second.mp4"))
        result = load_history(tmp_path)
        assert "备份未更新" in result.warning and len(result.records) == 2
        assert backup.read_bytes() == before and not list(tmp_path.glob(".history-*"))
    assert not load_history(tmp_path).warning
    assert len(_rows(backup)) == 2
