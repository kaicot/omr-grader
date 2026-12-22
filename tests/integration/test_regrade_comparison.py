"""4.10.0: regrading says whose score and rank changed, and an earlier exam lends its roster."""

from __future__ import annotations

import json
from uuid import uuid4

from openpyxl import load_workbook

from omr_grader.application.dto import (
    FinalizeCommand,
    RegradeCommand,
    ResponseBookRequest,
    ScanCommand,
    ScanSource,
)
from omr_grader.application.response_import_use_case import ResponseImportUseCase
from omr_grader.domain.enums import ExamTerm
from omr_grader.domain.errors import Err, Ok
from omr_grader.infrastructure.grading_runtime import ResponseImportCommitCoordinator
from omr_grader.infrastructure.profile_store import ProfileStore
from omr_grader.infrastructure.roster_history import (
    EXAM_ROSTER_PREFIX,
    list_exam_rosters,
    read_exam_roster,
)
from omr_grader.infrastructure.scan_runtime import ScanRuntime, bind_scan_runtime
from omr_grader.infrastructure.session_store import SessionStore
from omr_grader.workbooks.answer_key import import_answer_key
from omr_grader.workbooks.schemas import RESPONSE_SHEET_NAME
from omr_grader.workbooks.score_book import COMPARISON_SHEET_NAME
from tests.integration import test_student_id_fix as _id_fix
from tests.integration.test_student_id_fix import (
    _ANSWERS,
    MEANT,
    MISREAD,
    NAMES,
    OTHER,
    _School,
    _score_book,
)

school = _id_fix.school


def _key(school: _School, name: str, **answers: str) -> str:
    book = load_workbook(school.inputs / "key.xlsx")
    for question, answer in answers.items():
        book["정답표"][f"B{int(question[1:]) + 1}"] = answer
    path = school.inputs / f"{name}.xlsx"
    book.save(path)
    return str(path)


def _regrade(school: _School, session_id: str, revision: int, key: str):
    heard = []
    done = school.grading().regrade(
        RegradeCommand(session_id, revision, key, "정답표", uuid4().hex), compared=heard.append
    )
    assert isinstance(done, Ok), done
    return done.value.revision, heard[0]


def test_the_comparison_lists_changed_students_and_goes_with_the_next_book(school: _School) -> None:
    session_id, revision = school.scan("part2", (MISREAD, OTHER))
    wrong = _key(school, "wrong", q1=str(_ANSWERS[1] % 5 + 1), q2=str(_ANSWERS[2] % 5 + 1))
    revision, first = _regrade(school, session_id, revision, wrong)
    assert first is None  # nothing to compare the first grading with
    assert COMPARISON_SHEET_NAME not in _score_book(school, session_id).sheetnames

    right = _key(school, "right", q2=f"{_ANSWERS[2]}또는{_ANSWERS[2] % 5 + 1}")
    revision, change = _regrade(school, session_id, revision, right)

    assert (change.raised, change.lowered, change.rescored, change.reranked) == (2, 0, 2, 0)
    assert "점수가 바뀐 학생 2명(오름 2 · 내림 0) · 석차가 바뀐 학생 0명" in change.summary()
    book = _score_book(school, session_id)
    rows = [[cell.value for cell in row] for row in book[COMPARISON_SHEET_NAME].iter_rows()]
    assert rows[0][0] == change.summary() and "다른 곳에 복사" in rows[1][0]
    assert [row[0] for row in rows[4:6]] == [1, 2]
    accepted = sorted((_ANSWERS[2], _ANSWERS[2] % 5 + 1))
    assert rows[5][1:3] == [_ANSWERS[2] % 5 + 1, f"{accepted[0]} 또는 {accepted[1]}"]
    students = {row[1]: row for row in rows[8:]}
    # 가람 is absent and takes 순번 1; each student has the same number as in the book.
    assert students[OTHER][:3] == [2, OTHER, NAMES[OTHER]]
    assert students[OTHER][3:6] == [98, 100, 2]
    assert students[OTHER][8] == "1번 X→O, 2번 X→O"

    # The same key again changes nothing: no comparison, no sheet.
    revision, same = _regrade(school, session_id, revision, right)
    assert same is None
    assert COMPARISON_SHEET_NAME not in _score_book(school, session_id).sheetnames
    # Finalizing writes the book again without one.
    revision, _ = _regrade(school, session_id, revision, wrong)
    assert COMPARISON_SHEET_NAME in _score_book(school, session_id).sheetnames
    done = school.grading().finalize(FinalizeCommand(session_id, revision, uuid4().hex))
    assert isinstance(done, Ok)
    assert COMPARISON_SHEET_NAME not in _score_book(school, session_id).sheetnames


def test_a_book_with_the_comparison_can_be_used_again(school: _School, tmp_path) -> None:
    session_id, revision = school.scan("part2", (OTHER,))
    revision, _ = _regrade(school, session_id, revision, str(school.inputs / "key.xlsx"))
    wider = _key(school, "wider", q1=f"{_ANSWERS[1]}또는{_ANSWERS[1] % 5 + 1}", q2="13", q3="전원")
    _regrade(school, session_id, revision, wider)
    (path,) = school.folder(session_id).glob("*_채점결과_*.xlsx")
    copy = tmp_path / "result.xlsx"
    copy.write_bytes(path.read_bytes())
    assert COMPARISON_SHEET_NAME in load_workbook(copy).sheetnames

    key, again = import_answer_key(wider, "정답표"), import_answer_key(str(copy), "정답표")
    assert isinstance(key, Ok) and isinstance(again, Ok), again
    assert again.value.entries == key.value.entries
    importer = ResponseImportUseCase(ResponseImportCommitCoordinator(SessionStore(school.paths)))
    started = importer.validate_response_book(
        ResponseBookRequest(str(copy), RESPONSE_SHEET_NAME, "가져온 시험", 2026, ExamTerm.FIRST)
    )
    assert isinstance(started, Ok), started


def test_a_key_change_that_moves_nobody_is_still_said(school: _School) -> None:
    session_id, revision = school.scan("part2", (OTHER,))
    revision, _ = _regrade(school, session_id, revision, str(school.inputs / "key.xlsx"))
    wider = _key(school, "wider", q3=f"{_ANSWERS[3]}또는{_ANSWERS[3] % 5 + 1}")

    _, change = _regrade(school, session_id, revision, wider)

    assert change.changes == () and len(change.keys) == 1
    assert "점수와 석차가 바뀐 학생은 없습니다" in change.summary()


def test_an_earlier_exams_roster_is_offered_once_and_scans_like_the_file(school: _School) -> None:
    first, _ = school.scan("첫 시험", (OTHER,))
    second, revision = school.scan("둘째 시험", (OTHER,))
    data = school.paths.data_dir
    (data / "잡동사니").mkdir()

    (choice,) = list_exam_rosters(data)

    assert (choice.session_id, choice.exam_name) == (second, "둘째 시험")
    assert (choice.students, choice.exams) == (2, 2)
    store = SessionStore(school.paths)
    scanned = bind_scan_runtime(
        ScanRuntime(ProfileStore(school.paths, school.token), store)
    ).run_scan(
        ScanCommand(
            f"scan-{uuid4().hex}", uuid4().hex, 0, "셋째 시험", None, ExamTerm.UNSPECIFIED,
            school.profile, EXAM_ROSTER_PREFIX + first,
            ScanSource((str(school.inputs / "첫 시험.pdf"),)), 5, False,
        )
    )
    assert isinstance(scanned, Ok), scanned
    assert read_exam_roster(store, scanned.value.session_id) == read_exam_roster(store, first)
    graded = school.grade(scanned.value.session_id, scanned.value.revision)
    assert graded
    sheet = _score_book(school, scanned.value.session_id)["채점결과"]
    assert [sheet.cell(row, 2).value for row in (2, 3)] == [MEANT, OTHER]  # 가람 absent, 나래

    gone = read_exam_roster(store, uuid4().hex)
    assert isinstance(gone, Err) and "명단을 다시 고르세요" in str(gone.errors[0].context["reason"])


def test_a_damaged_exam_is_left_out_of_the_roster_list(school: _School) -> None:
    session_id, _ = school.scan("시험", (OTHER,))
    pointer = school.folder(session_id) / "CURRENT.json"
    pointer.write_text(json.dumps({"generation_relpath": "../../elsewhere"}), encoding="utf-8")
    assert list_exam_rosters(school.paths.data_dir) == ()
