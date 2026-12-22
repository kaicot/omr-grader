"""4.10.0: a roster is read by finding its 학번 and 이름 columns, or refused with the reason."""

from __future__ import annotations

import pytest
from openpyxl import Workbook

from omr_grader.domain.errors import Err, Ok
from omr_grader.ingestion.roster import import_roster, preview_roster, roster_reason
from omr_grader.ui.scan_page import roster_warning_text

STUDENTS = (("20260001", "가람"), ("20260002", "나래"), ("20260003", "다솜"))


def _book(tmp_path, rows) -> str:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "명단"
    for row in rows:
        sheet.append(row)
    path = tmp_path / "roster.xlsx"
    workbook.save(path)
    workbook.close()
    return str(path)


def _read(path: str) -> tuple[tuple[str | None, str], ...]:
    result = import_roster(path, "명단")
    assert isinstance(result, Ok), result
    return tuple((row.student_id, row.name) for row in result.value.rows)


@pytest.mark.parametrize(
    ("rows", "letters"),
    (
        # As the sample, in another order, and with the school's other columns around it.
        ([("연번", "학번", "이름"), *((i, *s) for i, s in enumerate(STUDENTS, 1))], "BC"),
        ([("이름", "학번"), *((name, sid) for sid, name in STUDENTS)], "BA"),
        ([("학과", "학년", "성명", "학 번", "비고"), *(("가나학과", 2, n, s, "재수강") for s, n in STUDENTS)], "DC"),
        # A title and a blank row above the headers.
        ([("2026학년도 수강생 명단",), (), ("번호", "학번", "이름"), *((i, *s) for i, s in enumerate(STUDENTS, 1))], "BC"),
        # The learning system's own word, and a word nobody listed: the IDs show the column.
        ([("학년", "아이디", "이름"), *(("2", *s) for s in STUDENTS)], "BC"),
        ([("학년", "고유코드", "이름"), *(("2", *s) for s in STUDENTS)], "BC"),
        ([("학번", "수강생"), *STUDENTS], "AB"),
        # No header row at all.
        ([(i, *s) for i, s in enumerate(STUDENTS, 1)], "BC"),
        # Numbers as Excel stores them, and stray spaces.
        ([("학번", "이름"), *((int(s), f" {n} ") for s, n in STUDENTS)], "AB"),
    ),
)
def test_the_columns_are_found(tmp_path, rows, letters) -> None:
    path = _book(tmp_path, rows)

    assert _read(path) == STUDENTS
    preview = preview_roster(path)
    assert isinstance(preview, Ok)
    assert preview.value.students == 3
    assert preview.value.columns.id_letter + preview.value.columns.name_letter == letters
    assert preview.value.invalid_rows == preview.value.duplicate_rows == ()


def test_birth_dates_are_not_taken_for_student_ids(tmp_path) -> None:
    rows = [("이름", "생년월일", "사번"), *((n, "20050101", f"a{s}") for s, n in STUDENTS)]

    result = preview_roster(_book(tmp_path, rows))

    assert isinstance(result, Err)
    assert result.errors[0].code == "XLSX_HEADERS_INVALID"
    assert "'학번' 열을 찾지 못했습니다" in roster_reason("XLSX_HEADERS_INVALID", result.errors[0].field_path)


def test_two_columns_that_could_be_the_id_are_not_guessed(tmp_path) -> None:
    unknown = [("갑", "을", "이름"), *((s, s[::-1], n) for s, n in STUDENTS)]
    assert isinstance(preview_roster(_book(tmp_path, unknown)), Err)
    twice = [("학번", "학번", "이름"), *((s, s, n) for s, n in STUDENTS)]
    refused = preview_roster(_book(tmp_path, twice))
    assert isinstance(refused, Err)
    assert refused.errors[0].code == "ROSTER_COLUMNS_AMBIGUOUS"
    assert "A,B열" in roster_reason("ROSTER_COLUMNS_AMBIGUOUS", refused.errors[0].field_path)


def test_a_formula_matters_only_where_it_is_read(tmp_path) -> None:
    beside = [("연번", "학번", "이름", "합계"), *(("=ROW()-1", s, n, "=1+1") for s, n in STUDENTS)]
    assert _read(_book(tmp_path, beside)) == STUDENTS
    inside = [("학번", "이름"), ("20260001", "가람"), ('="2026"&"0002"', "나래")]
    refused = preview_roster(_book(tmp_path, inside))
    assert isinstance(refused, Err)
    assert (refused.errors[0].code, refused.errors[0].field_path) == ("XLSX_FORMULA_FORBIDDEN", "A3")


def test_rows_without_a_valid_id_are_pointed_out(tmp_path) -> None:
    rows = [("학번", "이름"), ("20260001", "가람"), ("2026002", "나래"), (None, "다솜")]
    preview = preview_roster(_book(tmp_path, rows))
    assert isinstance(preview, Ok)
    assert (preview.value.students, preview.value.invalid_rows) == (1, (3, 4))
    assert roster_warning_text(preview.value) == "학번이 8자리 숫자가 아닌 줄은 쓰지 않습니다: 3행, 4행."


def test_a_roster_without_students_is_flagged(tmp_path) -> None:
    preview = preview_roster(_book(tmp_path, [("학번", "이름")]))
    assert isinstance(preview, Ok) and preview.value.students == 0
    assert "학생이 없습니다" in str(roster_warning_text(preview.value))
