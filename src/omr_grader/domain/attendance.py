"""Who sat the exam: roster students without an answer sheet (미응시).

The score books and the detail page both ask this one function, so they cannot disagree.
Only a roster the teacher imported counts: an exam started from a response workbook builds
its roster from those same rows, so a student ID fixed there is not an absence.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from omr_grader.domain.enums import RosterSnapshotKind
from omr_grader.domain.models import RosterSnapshot


@dataclass(frozen=True, slots=True)
class Attendance:
    # (student ID, name) of roster students with no answer sheet, in 가나다 order and then
    # by student ID for students without a name.
    absent: tuple[tuple[str, str], ...]
    # Answer sheets that may still belong to an "absent" student: pages that failed
    # recognition, sheets whose ID matches nobody on the roster (unread, or not on it) and that
    # a teacher has not fixed, and sheets that share their ID with another sheet.
    unresolved_sheets: int


NO_ATTENDANCE = Attendance((), 0)


def attendance_roster(roster: RosterSnapshot) -> tuple[tuple[str, str], ...]:
    """(student ID, name) pairs that can be absent: rows of an imported roster workbook."""
    if roster.snapshot_kind is not RosterSnapshotKind.WORKBOOK:
        return ()
    return tuple((row.student_id, row.name) for row in roster.rows if row.student_id is not None)


def roster_names(roster: RosterSnapshot) -> dict[str, str]:
    """Name per student ID on the roster; a repeated ID keeps the name of its first row."""
    names: dict[str, str] = {}
    for row in roster.rows:
        if row.student_id is not None:
            names.setdefault(row.student_id, row.name)
    return names


def attendance(
    roster: Iterable[tuple[str, str]],
    sheets: Iterable[tuple[str, bool]],
    *,
    failed_pages: int = 0,
) -> Attendance:
    """Absent students and the sheets that could still change who is absent.

    ``roster`` holds (student ID, name) pairs of the roster rows with a valid student ID;
    a repeated ID counts once under its first name.  ``sheets`` holds, per answer sheet, the
    student ID as shown (``""`` when it was not read) and whether a teacher fixed it.
    ``failed_pages`` counts pages that failed recognition and so have no sheet at all.  With
    no roster nobody is absent.
    """
    names: dict[str, str] = {}
    for student_id, name in roster:
        if student_id:
            names.setdefault(student_id, name)
    if not names:
        return NO_ATTENDANCE
    listed = tuple(sheets)
    uses = Counter(student_id for student_id, _ in listed if student_id)
    unresolved = failed_pages + sum(
        (not fixed and (not student_id or student_id not in names))
        or (bool(student_id) and uses[student_id] > 1)
        for student_id, fixed in listed
    )
    absent = sorted(
        ((student_id, name) for student_id, name in names.items() if student_id not in uses),
        key=lambda item: (not item[1], item[1], item[0]),
    )
    return Attendance(tuple(absent), unresolved)


def absent_note(result: Attendance) -> str:
    """비고 for an absent student: a plain '미응시', or a warning while sheets are unresolved."""
    if result.unresolved_sheets:
        return f"미응시(누구 것인지 확인 안 된 답안지 {result.unresolved_sheets}장 있음)"
    return "미응시"


__all__ = ["NO_ATTENDANCE", "Attendance", "absent_note", "attendance", "attendance_roster", "roster_names"]
