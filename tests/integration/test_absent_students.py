"""Roster students without an answer sheet are listed as 미응시 in the result books.

Synthetic exams only (student IDs 2026000x).  The roster lists 20260009 and 20260002; the
exam has one sheet bubbled 20260001 by the student who meant 20260009, and one for 20260002.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from openpyxl import load_workbook

from omr_grader.application.dto import (
    FinalizeCommand,
    ImportResponseCommand,
    ResponseBookRequest,
    ScoreInput,
)
from omr_grader.application.response_import_use_case import ResponseImportUseCase
from omr_grader.domain.enums import ExamTerm
from omr_grader.domain.errors import Ok
from omr_grader.domain.grading import score_effective
from omr_grader.infrastructure.detail_repository import DetailRepository
from omr_grader.infrastructure.grading_runtime import ResponseImportCommitCoordinator
from omr_grader.infrastructure.session_store import SessionStore
from omr_grader.workbooks.schemas import RESPONSE_SHEET_NAME
from omr_grader.workbooks.score_book import book_serials, scored_image_names, write_score_book
from tests.integration import test_student_id_fix as _id_fix
from tests.integration.test_score_workbook import _scoring_key, _student
from tests.integration.test_student_id_fix import (
    MEANT,
    MISREAD,
    NAMES,
    OTHER,
    _misread_sheet,
    _School,
    _score_book,
)

school = _id_fix.school  # the same pytest fixture, shared with the ID-fix tests

GRAY = "FF808080"
WARNING = "미응시(누구 것인지 확인 안 된 답안지 1장 있음)"


def _ids(sheet, column: int = 2) -> list[object]:
    return [sheet.cell(row, column).value for row in range(2, sheet.max_row + 1)]


def test_a_student_without_a_sheet_keeps_a_gray_row_in_name_order_until_a_fix_finds_it(
    school: _School,
) -> None:
    session_id, revision = school.scan("part2", (MISREAD, OTHER))
    revision = school.grade(session_id, revision)

    book = _score_book(school, session_id)
    for title in ("채점결과", "결과OX"):
        sheet = book[title]
        note = sheet.max_column
        # 가람 (absent) comes before 나래 in name order; the unnamed sheet goes last.
        assert _ids(sheet) == [MEANT, OTHER, MISREAD]
        # Every roster student takes a 순번; 총점 and 석차 stay blank.
        assert [sheet.cell(2, column).value for column in (1, 2, 3, 4, 5)] == [
            1,
            MEANT,
            NAMES[MEANT],
            None,
            None,
        ]
        assert [sheet.cell(row, 1).value for row in (3, 4)] == [2, 3]
        assert all(sheet.cell(2, column).value is None for column in range(6, note))
        # The misread sheet matches nobody yet, so the note asks for an ID check first.
        assert sheet.cell(2, note).value == WARNING
        assert {sheet.cell(2, column).font.color.rgb for column in range(1, note + 1)} == {GRAY}
        assert sheet.cell(3, 2).font.color is None or sheet.cell(3, 2).font.color.rgb != GRAY
    # Sheets that can start a new exam or explain a reading never list an absent student.
    assert MEANT not in _ids(book[RESPONSE_SHEET_NAME], 3)
    assert MEANT not in _ids(book["판독 근거"])
    # Each answer sheet keeps the 순번 it has on 채점결과 in every sheet and image name.
    for title in (RESPONSE_SHEET_NAME, "판독 근거"):
        assert [book[title].cell(row, 1).value for row in (2, 3)] == [2, 3]
    images = sorted(path.name for path in (school.folder(session_id) / "02채점결과이미지").iterdir())
    assert [name[:4] for name in images] == ["002_", "003_"]
    assert images[0].startswith(f"002_{OTHER}_")
    assert book["문항 분석"].cell(2, 4).value == 2  # 응시자 수

    repository = DetailRepository(school.coordinator)
    opened = repository.open_detail(session_id, revision)
    assert isinstance(opened, Ok)
    rosters = repository.read_rosters(opened.value[0].handle_id)
    assert isinstance(rosters, Ok) and dict(rosters.value[1]) == NAMES
    assert isinstance(repository.close_detail(opened.value[0].handle_id), Ok)

    fixed = school.fix(session_id, revision, _misread_sheet(school, session_id, revision), MEANT)
    assert isinstance(fixed, Ok)
    sheet = _score_book(school, session_id)["채점결과"]
    assert sorted(_ids(sheet)) == sorted([MEANT, OTHER])
    assert all("미응시" not in str(sheet.cell(row, sheet.max_column).value) for row in (2, 3))

    # The final book lists an absent student too, its extra columns left blank.
    revision = fixed.value.revision
    undone = school.fix(session_id, revision, _misread_sheet(school, session_id, revision), None)
    assert isinstance(undone, Ok)
    finalized = school.grading().finalize(
        FinalizeCommand(session_id, undone.value.revision, uuid4().hex)
    )
    assert isinstance(finalized, Ok)
    (final_path,) = school.folder(session_id).glob("*_최종성적표_*.xlsx")
    final = load_workbook(final_path).worksheets[0]
    headers = [cell.value for cell in final[1]]
    assert headers[-4:] == ["비고", "수정여부", "수정문항", "확정일시"]
    assert final.cell(2, 2).value == MEANT
    assert final.cell(2, len(headers) - 3).value == WARNING
    tail = range(len(headers) - 2, len(headers) + 1)
    assert [final.cell(2, column).value for column in tail] == [None, None, None]


def test_a_plain_note_when_every_sheet_matches_the_roster(school: _School) -> None:
    session_id, revision = school.scan("part1", (OTHER,))
    school.grade(session_id, revision)

    sheet = _score_book(school, session_id)["채점결과"]

    assert _ids(sheet) == [MEANT, OTHER]
    assert sheet.cell(2, sheet.max_column).value == "미응시"


def test_an_exam_started_from_a_response_book_has_no_absent_students(
    school: _School, tmp_path: Path
) -> None:
    # Its roster is made from the imported rows, so fixing an ID there leaves nobody absent.
    session_id, revision = school.scan("part2", (MISREAD, OTHER))
    school.grade(session_id, revision)
    (graded,) = school.folder(session_id).glob("*_채점결과_*.xlsx")
    copy = tmp_path / "responses.xlsx"
    copy.write_bytes(graded.read_bytes())
    importer = ResponseImportUseCase(ResponseImportCommitCoordinator(SessionStore(school.paths)))
    validation = importer.validate_response_book(
        ResponseBookRequest(str(copy), RESPONSE_SHEET_NAME, "가져온 시험", 2026, ExamTerm.FIRST)
    )
    assert isinstance(validation, Ok)
    imported = importer.import_response_book(
        ImportResponseCommand(validation.value.validation_token, uuid4().hex, uuid4().hex, 0)
    )
    assert isinstance(imported, Ok)
    imported_id = imported.value.session_id
    # The copied 응답원본 skips 1, absent 가람's 순번, and still imports.
    assert [
        load_workbook(copy)[RESPONSE_SHEET_NAME].cell(row, 1).value for row in (2, 3)
    ] == [2, 3]
    revision = school.grade(imported_id, imported.value.revision)
    # Graded without a roster of its own, it numbers its sheets from 1 again.
    assert [_score_book(school, imported_id)["채점결과"].cell(row, 1).value for row in (2, 3)] == [1, 2]
    fixed = school.fix(imported_id, revision, _misread_sheet(school, imported_id, revision), MEANT)
    assert isinstance(fixed, Ok)

    sheet = _score_book(school, imported_id)["채점결과"]

    assert sorted(_ids(sheet)) == sorted([MEANT, OTHER])
    assert all("미응시" not in str(sheet.cell(row, sheet.max_column).value) for row in (2, 3))


def _book_with(tmp_path: Path, responses, *, failed_pages: int = 0):
    key = _scoring_key()
    path = write_score_book(
        tmp_path,
        exam_name="시험",
        committed_at="2026-07-28T01:02:03.123456Z",
        session_id="session-1",
        revision=1,
        manifest_sha256="b" * 64,
        responses=responses,
        key=key,
        scores=score_effective(ScoreInput(responses, key)),
        names_by_student_id=NAMES,
        roster=tuple(NAMES.items()),
        failed_pages=failed_pages,
    )
    return load_workbook(path)["채점결과"]


def test_a_page_that_failed_recognition_keeps_the_absence_unconfirmed(tmp_path: Path) -> None:
    sheet = _book_with(tmp_path, (_student("w1", OTHER, {}),), failed_pages=1)

    assert _ids(sheet) == [MEANT, OTHER]
    assert sheet.cell(2, sheet.max_column).value == WARNING


def test_two_sheets_with_one_id_keep_the_absence_unconfirmed(tmp_path: Path) -> None:
    # The student who meant 20260009 bubbled 20260002 as well.
    sheet = _book_with(tmp_path, (_student("w1", OTHER, {}), _student("w2", OTHER, {})))

    assert _ids(sheet) == [MEANT, OTHER, OTHER]
    assert sheet.cell(2, sheet.max_column).value == "미응시(누구 것인지 확인 안 된 답안지 2장 있음)"


def test_an_absent_student_in_the_middle_leaves_a_blank_row_there(tmp_path: Path) -> None:
    roster = (("20260001", "가람"), ("20260002", "나래"), ("20260003", "다솜"))
    key = _scoring_key()
    sat = (_student("w1", "20260003", {}), _student("w2", "20260001", {}))
    path = write_score_book(
        tmp_path,
        exam_name="시험",
        committed_at="2026-07-28T01:02:03.123456Z",
        session_id="session-1",
        revision=1,
        manifest_sha256="b" * 64,
        responses=sat,
        key=key,
        scores=score_effective(ScoreInput(sat, key)),
        names_by_student_id=dict(roster),
        roster=roster,
    )
    for title in ("채점결과", "결과OX"):
        sheet = load_workbook(path)[title]
        assert [sheet.cell(row, 3).value for row in (2, 3, 4)] == ["가람", "나래", "다솜"]
        assert [sheet.cell(row, 1).value for row in (2, 3, 4)] == [1, 2, 3]
        assert sheet.cell(3, 4).value is None and sheet.cell(3, sheet.max_column).value == "미응시"
    # Sheets without the absent row keep each student's 순번; so do the image names.
    responses = load_workbook(path)[RESPONSE_SHEET_NAME]
    assert [responses.cell(row, 1).value for row in (2, 3)] == [1, 3]
    assert book_serials(sat, dict(roster), roster) == {"w2": 1, "w1": 3}
    names = scored_image_names(sat, dict(roster), roster)
    assert names["w2"].startswith("001_20260001_") and names["w1"].startswith("003_20260003_")


def test_without_a_roster_the_numbers_do_not_skip() -> None:
    sat = (_student("w1", "20260003", {}), _student("w2", "20260001", {}))
    names = {"20260001": "가람", "20260002": "나래", "20260003": "다솜"}
    assert book_serials(sat, names) == {"w2": 1, "w1": 2}
    # Everyone on the roster sat: nothing to skip either.
    everyone = (("20260001", "가람"), ("20260003", "다솜"))
    assert book_serials(sat, names, everyone) == {"w2": 1, "w1": 2}
