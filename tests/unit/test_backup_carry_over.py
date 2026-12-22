"""4.10.0: importing an older install takes over its last full backup and reminder switch."""

from __future__ import annotations

from omr_grader.infrastructure.backup_prefs import (
    BACKUP_PREFS_FILENAME,
    BackupPreferences,
    carry_backup_record,
)

OLD = BackupPreferences(False, "2026-11-01T00:00:00+00:00", {"exam-1": 3})
NEW = BackupPreferences(True, "2026-12-01T00:00:00+00:00", {"exam-2": 1})


def _folders(tmp_path, old: BackupPreferences | None, new: BackupPreferences | None):
    for name, prefs in (("old", old), ("new", new)):
        (tmp_path / name).mkdir()
        if prefs is not None:
            (tmp_path / name / BACKUP_PREFS_FILENAME).write_bytes(prefs.to_json())
    return tmp_path / "old", tmp_path / "new"


def _read(folder) -> BackupPreferences | None:
    path = folder / BACKUP_PREFS_FILENAME
    return BackupPreferences.from_json(path.read_bytes()) if path.is_file() else None


def test_a_fresh_folder_takes_everything(tmp_path) -> None:
    old, new = _folders(tmp_path, OLD, None)
    carry_backup_record(old, new)
    assert _read(new) == OLD == _read(old)


def test_the_newer_backup_wins_and_the_switch_here_stays(tmp_path) -> None:
    old, new = _folders(tmp_path, OLD, NEW)
    carry_backup_record(old, new)
    assert _read(new) == NEW

    other = tmp_path / "other"
    other.mkdir()
    _folders(other, NEW, OLD)
    carry_backup_record(other / "old", other / "new")
    assert _read(other / "new") == BackupPreferences(False, NEW.last_full_backup_at, NEW.revisions)


def test_nothing_is_written_when_the_old_folder_has_no_record(tmp_path) -> None:
    old, new = _folders(tmp_path, None, None)
    carry_backup_record(old, new)
    assert _read(new) is None
