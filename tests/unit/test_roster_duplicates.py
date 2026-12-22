"""4.8.0: rows sharing a student ID are reported while a roster is chosen, and every reader of
the roster keeps the first row's name for a repeated ID."""

from __future__ import annotations

from openpyxl import Workbook

from omr_grader.domain.attendance import attendance, attendance_roster, roster_names
from omr_grader.domain.errors import Err, Ok
from omr_grader.ingestion import roster
from omr_grader.ui.scan_page import duplicate_rows_text


def _book(path, rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "명단"
    sheet.append(roster.ROSTER_HEADERS)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()


def test_rows_sharing_an_id_are_grouped_by_workbook_row(tmp_path) -> None:
    path = tmp_path / "roster.xlsx"
    _book(
        path,
        [
            ("1", "20260001", "가람"),
            ("2", "20260002", "나래"),
            ("3", "20260003", "다솜"),
            ("4", "20260001", "가람"),
            ("5", "20260002", "누리"),
            ("6", "20260002", "나래"),
        ],
    )

    preview = roster.preview_roster(str(path))
    assert isinstance(preview, Ok) and preview.value.duplicate_rows == ((2, 5), (3, 6, 7))
    assert preview.value.students == 3


def test_a_clean_roster_has_no_duplicates_and_an_unreadable_one_says_why(tmp_path) -> None:
    clean = tmp_path / "clean.xlsx"
    _book(clean, [("1", "20260001", "가람"), ("2", "20260002", "나래")])
    broken = tmp_path / "broken.xlsx"
    broken.write_bytes(b"not a workbook")

    preview = roster.preview_roster(str(clean))
    assert isinstance(preview, Ok) and preview.value.duplicate_rows == ()
    assert isinstance(roster.preview_roster(str(broken)), Err)
    assert isinstance(roster.preview_roster(str(tmp_path / "missing.xlsx")), Err)


def test_the_warning_names_the_rows() -> None:
    assert duplicate_rows_text(()) is None
    assert duplicate_rows_text(((5, 12),)).startswith("명단에 같은 학번이 있습니다: 5행과 12행.")
    assert "5행 · 12행 · 20행" in duplicate_rows_text(((5, 12, 20),))
    many = duplicate_rows_text(((2, 3), (4, 5), (6, 7), (8, 9), (10, 11)))
    assert "2행과 3행, 4행과 5행, 6행과 7행 외 2건" in many
    assert "처음 행의 이름" in many


def test_a_repeated_id_keeps_its_first_name_everywhere(tmp_path) -> None:
    path = tmp_path / "roster.xlsx"
    _book(path, [("1", "20260001", "가람"), ("2", "20260002", "나래"), ("3", "20260001", "누리")])
    imported = roster.import_roster(str(path), "명단")
    assert isinstance(imported, Ok)

    snapshot = imported.value
    assert roster_names(snapshot) == {"20260001": "가람", "20260002": "나래"}
    absent = attendance(attendance_roster(snapshot), [("20260002", False)])
    assert absent.absent == (("20260001", "가람"),)
