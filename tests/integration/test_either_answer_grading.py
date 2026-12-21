"""A real scanned exam graded with a "3또는4" key: scores, books, images, finalize and backup."""

from __future__ import annotations

import json
import zipfile
from uuid import uuid4

import openpyxl

from omr_grader.application.answer_key_use_case import AnswerKeyWorkbookUseCase
from omr_grader.application.backup_use_case import BackupApplicationService
from omr_grader.application.dto import (
    BackupExportRequest,
    BackupValidateRequest,
    CollisionPolicy,
    FinalizeCommand,
    RegradeCommand,
    RestoreCommand,
    SnapshotRequest,
)
from omr_grader.application.grading_use_case import GradingUseCase
from omr_grader.domain.enums import KeyQuestionStatus, SnapshotPurpose
from omr_grader.domain.errors import Ok
from omr_grader.infrastructure.combined_report import load_part_scores
from omr_grader.infrastructure.detail_repository import DetailRepository
from omr_grader.infrastructure.grading_runtime import CommittedGradingSnapshotReader
from omr_grader.infrastructure.session_store import SessionCommitCoordinator, SessionStore
from omr_grader.workbooks.answer_key import ANSWER_KEY_HEADERS
from tests.integration.test_combined_report import _answer, _Workshop


def _revision(coordinator: SessionCommitCoordinator, session_id: str) -> int:
    opened = coordinator.open_committed_snapshot(
        SnapshotRequest(session_id, None, SnapshotPurpose.DETAIL)
    )
    assert isinstance(opened, Ok)
    try:
        return opened.value.snapshot_ref.revision
    finally:
        opened.value.close()


def _either_key(path) -> None:
    """Q1 accepts 3 or 4; every other question keeps its single answer."""
    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "정답표"
    sheet.append(list(ANSWER_KEY_HEADERS))
    for question in range(1, 101):
        sheet.append([question, "3또는4" if question == 1 else str(_answer(question)), 1])
    book.save(path)


def _scores(coordinator: SessionCommitCoordinator, session_id: str) -> list[object]:
    read = CommittedGradingSnapshotReader(coordinator).read_grading_snapshot(
        session_id, _revision(coordinator, session_id)
    )
    assert isinstance(read, Ok) and read.value.scores is not None
    by_item = {row.work_item_id: row.score for row in read.value.scores.rows}
    return sorted((by_item[r.work_item_id] for r in read.value.shown_responses), reverse=True)


def test_an_either_key_grades_through_regrade_finalize_and_backup(tmp_path):
    workshop = _Workshop(tmp_path)
    # Q1's answer is 3; the second student marks 4 everywhere a choice is off by one.
    session_id = workshop.graded_session("시험", [("20260001", 100), ("20260002", 0)])
    assert _answer(1) == 3
    assert _scores(workshop.coordinator, session_id) == [100, 0]

    key = tmp_path / "either.xlsx"
    _either_key(key)
    grading = GradingUseCase(
        CommittedGradingSnapshotReader(workshop.coordinator),
        AnswerKeyWorkbookUseCase(),
        workshop.coordinator,
    )
    graded = grading.regrade(
        RegradeCommand(
            session_id, _revision(workshop.coordinator, session_id), str(key), "정답표", uuid4().hex
        )
    )
    assert isinstance(graded, Ok), graded

    # 4 is now accepted on Q1, so the second student gains exactly that point.
    assert _scores(workshop.coordinator, session_id) == [100, 1]
    folder = next(
        path for path in workshop.paths.data_dir.iterdir() if path.name.endswith("_시험")
    )
    (book_path,) = folder.glob("*_채점결과_*.xlsx")
    book = openpyxl.load_workbook(book_path)
    assert book["정답표"].cell(2, 2).value == "3 또는 4"
    assert book["문항 분석"].cell(2, 5).value == 100  # 정답률 of Q1
    assert len(list((folder / "02채점결과이미지").iterdir())) == 2
    details = DetailRepository(workshop.coordinator)
    opened = details.open_detail(session_id, _revision(workshop.coordinator, session_id))
    assert isinstance(opened, Ok)
    handle, rows = opened.value
    assert sorted((row.score for row in rows), key=float) == ["1", "100"]
    assert isinstance(details.close_detail(handle.handle_id), Ok)
    part = load_part_scores(workshop.coordinator, session_id, "파트1")
    assert isinstance(part, Ok)
    assert sorted((row.total for row in part.value.rows), reverse=True) == [100, 1]

    finalized = grading.finalize(
        FinalizeCommand(session_id, _revision(workshop.coordinator, session_id), uuid4().hex)
    )
    assert isinstance(finalized, Ok), finalized
    assert _scores(workshop.coordinator, session_id) == [100, 1]

    target = SessionStore(tmp_path / "restored")
    service = BackupApplicationService(
        workshop.coordinator, restore_publisher=target.restore_publisher()
    )
    archive = tmp_path / "exam.omrbak"
    exported = service.export_backup(
        BackupExportRequest(
            SnapshotRequest(session_id, None, SnapshotPurpose.BACKUP),
            str(archive),
            CollisionPolicy.ERROR,
            uuid4().hex,
        )
    )
    assert isinstance(exported, Ok), exported
    validated = service.validate_backup(BackupValidateRequest(str(archive)))
    assert isinstance(validated, Ok), validated
    with zipfile.ZipFile(archive) as package:
        wrapper = next(n for n in package.namelist() if n.endswith("archive_manifest.json"))
        assert json.loads(package.read(wrapper))["format_version"] == 3
    restored = service.restore_backup(
        RestoreCommand(validated.value, str(target.root), uuid4().hex)
    )
    assert isinstance(restored, Ok), restored
    again = SessionCommitCoordinator(target)
    assert _scores(again, session_id) == [100, 1]
    read = CommittedGradingSnapshotReader(again).read_grading_snapshot(
        session_id, _revision(again, session_id)
    )
    assert isinstance(read, Ok)
    assert read.value.answer_key.entries[0].status is KeyQuestionStatus.ANY
