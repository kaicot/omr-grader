"""Who is absent (미응시): one rule for the result books and the detail page."""

from __future__ import annotations

from omr_grader.domain.attendance import (
    NO_ATTENDANCE,
    Attendance,
    absent_note,
    attendance,
    attendance_roster,
)
from omr_grader.domain.enums import RosterRowStatus, RosterSnapshotKind
from omr_grader.domain.models import RosterEntry, RosterSnapshot

ROSTER = (
    ("20260003", "다솜"),
    ("20260001", "가람"),
    ("20260004", ""),
    ("20260002", "나래"),
    ("20260001", "가람2"),  # a repeated ID counts once, under its first name
)


def test_absent_students_are_roster_students_without_a_sheet_in_name_order() -> None:
    result = attendance(ROSTER, (("20260002", False),))

    assert result == Attendance((("20260001", "가람"), ("20260003", "다솜"), ("20260004", "")), 0)
    assert absent_note(result) == "미응시"


def test_unread_and_unknown_sheets_are_counted_unless_a_teacher_fixed_them() -> None:
    result = attendance(
        ROSTER,
        (
            ("", False),  # unread
            ("20260008", False),  # not on the roster
            ("20260007", True),  # fixed by a teacher to an ID off the roster
            ("20260001", True),  # fixed to a roster student: that student sat the exam
        ),
    )

    assert [student_id for student_id, _ in result.absent] == ["20260002", "20260003", "20260004"]
    assert result.unresolved_sheets == 2
    assert absent_note(result) == "미응시(누구 것인지 확인 안 된 답안지 2장 있음)"


def test_failed_pages_and_shared_ids_keep_the_absence_unconfirmed() -> None:
    # 20260003 bubbled 20260001 as well: both sheets need a check, and a page that failed
    # recognition may belong to anyone absent.
    result = attendance(
        ROSTER,
        (("20260001", False), ("20260001", False), ("20260002", False)),
        failed_pages=1,
    )

    assert [student_id for student_id, _ in result.absent] == ["20260003", "20260004"]
    assert result.unresolved_sheets == 3
    assert absent_note(result) == "미응시(누구 것인지 확인 안 된 답안지 3장 있음)"
    assert attendance(ROSTER, (("20260001", False),), failed_pages=2).unresolved_sheets == 2


def test_without_a_roster_nobody_is_absent() -> None:
    assert attendance((), (("", False), ("20260001", False))) == NO_ATTENDANCE


def _roster(kind: RosterSnapshotKind) -> RosterSnapshot:
    rows = (
        RosterEntry("row-1", 2, 0, "20260001", "20260001", "가람", RosterRowStatus.NORMAL, ()),
        RosterEntry(
            "row-2",
            3,
            1,
            "2026",
            None,
            "나래",
            RosterRowStatus.INVALID_ID,
            (RosterRowStatus.INVALID_ID.value,),
        ),
    )
    return RosterSnapshot(1, kind, "roster.xlsx", "a" * 64, "명단", "v1", rows, ())


def test_only_an_imported_roster_workbook_can_make_a_student_absent() -> None:
    assert attendance_roster(_roster(RosterSnapshotKind.WORKBOOK)) == (("20260001", "가람"),)
    assert attendance_roster(_roster(RosterSnapshotKind.IMPORTED_RESPONSE)) == ()
