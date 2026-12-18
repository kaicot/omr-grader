"""4.8.0: a roster with one student ID under two names now gives the first row's name
everywhere.  An exam graded before (when books and scored images took the last row's name)
must still fix IDs, regrade, finalize and back up and restore cleanly."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import openpyxl
from openpyxl import load_workbook

from omr_grader.application.backup_use_case import BackupApplicationService
from omr_grader.application.dto import (
    BackupExportRequest,
    BackupValidateRequest,
    CollisionPolicy,
    FinalizeCommand,
    RestoreCommand,
    SnapshotRequest,
)
from omr_grader.domain.enums import SnapshotPurpose
from omr_grader.domain.errors import Ok
from omr_grader.domain.models import RosterSnapshot
from omr_grader.infrastructure import generation_materializer, scan_runtime
from omr_grader.infrastructure.session_store import SessionCommitCoordinator, SessionStore
from tests.integration import test_student_id_fix as _id_fix
from tests.integration.test_student_id_fix import (
    MEANT,
    MISREAD,
    OTHER,
    _misread_sheet,
    _School,
    _score_book,
)

school = _id_fix.school  # the same pytest fixture, shared with the ID-fix tests


def _last_names(roster: RosterSnapshot) -> Mapping[str, str]:
    """The rule before 4.8.0: a repeated ID kept its last row's name."""
    return {row.student_id: row.name for row in roster.rows if row.student_id is not None}


def _names(school: _School, session_id: str) -> dict[str, str]:
    sheet = _score_book(school, session_id)["채점결과"]
    return {
        sheet.cell(row, 2).value: sheet.cell(row, 3).value for row in range(2, sheet.max_row + 1)
    }


def test_an_exam_graded_under_the_last_name_rule_keeps_working(
    school: _School, monkeypatch, tmp_path: Path
) -> None:
    roster = openpyxl.Workbook()
    sheet = roster.active
    sheet.title = "명단"
    sheet.append(["연번", "학번", "이름"])
    for serial, (student_id, name) in enumerate(
        ((MISREAD, "다솜"), (OTHER, "나래"), (MEANT, "가람"), (MISREAD, "누리")), 1
    ):
        sheet.append([serial, student_id, name])
    roster.save(school.inputs / "roster.xlsx")

    with monkeypatch.context() as old:
        old.setattr(generation_materializer, "roster_names", _last_names)
        old.setattr(scan_runtime, "roster_names", _last_names)
        session_id, revision = school.scan("old", (MISREAD, OTHER))
        revision = school.grade(session_id, revision)
        assert _names(school, session_id)[MISREAD] == "누리"
    images = sorted(
        path.name for path in (school.folder(session_id) / "02채점결과이미지").iterdir()
    )
    assert any("누리" in name for name in images)

    # Now under 4.8.0: fix the misread sheet to 가람, undo it, regrade and finalize.
    sheet_id = _misread_sheet(school, session_id, revision)
    fixed = school.fix(session_id, revision, sheet_id, MEANT)
    assert isinstance(fixed, Ok)
    undone = school.fix(session_id, fixed.value.revision, sheet_id, None)
    assert isinstance(undone, Ok)
    assert _names(school, session_id)[MISREAD] == "다솜"
    revision = school.grade(session_id, undone.value.revision)
    finalized = school.grading().finalize(FinalizeCommand(session_id, revision, uuid4().hex))
    assert isinstance(finalized, Ok)
    (final,) = school.folder(session_id).glob("*_최종성적표_*.xlsx")
    names = {
        row[1]: row[2]
        for row in load_workbook(final).worksheets[0].iter_rows(min_row=2, values_only=True)
    }
    assert names[MISREAD] == "다솜"
    images = sorted(
        path.name for path in (school.folder(session_id) / "02채점결과이미지").iterdir()
    )
    assert any("다솜" in name for name in images) and not any("누리" in name for name in images)

    store = SessionStore(school.paths)
    store._validate_current(school.folder(session_id))
    destination = SessionStore(tmp_path / "restore")
    service = BackupApplicationService(
        SessionCommitCoordinator(store), restore_publisher=destination.restore_publisher()
    )
    archive = tmp_path / "exam.omrbak"
    exported = service.export_backup(
        BackupExportRequest(
            SnapshotRequest(session_id, None, SnapshotPurpose.BACKUP),
            str(archive),
            CollisionPolicy.ERROR,
            "backup-1",
        )
    )
    assert isinstance(exported, Ok)
    validated = service.validate_backup(BackupValidateRequest(str(archive)))
    assert isinstance(validated, Ok)
    restored = service.restore_backup(
        RestoreCommand(validated.value, str(destination.root), "restore-1")
    )
    assert isinstance(restored, Ok)
