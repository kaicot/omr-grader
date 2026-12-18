"""4.7.0: the exam list opens newest graded first; the detail summary counts absent students."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from omr_grader.application.detail_presenter import (
    DetailPageDisplay,
    DetailStudentDisplay,
    DetailSummaryDisplay,
)
from omr_grader.domain.enums import ExamTerm, SessionState
from omr_grader.domain.models import DashboardIndexEntry
from omr_grader.ui.dashboard_model import COLUMN_GRADED_AT, COLUMN_SELECTION
from omr_grader.ui.dashboard_page import DashboardPage
from omr_grader.ui.detail_page import DetailPage


def _entry(session_id: str, folder: str, graded_at: str | None) -> DashboardIndexEntry:
    return DashboardIndexEntry(
        session_id,
        1,
        f"generation-{session_id}",
        "a" * 64,
        folder,
        folder,
        2026,
        ExamTerm.SECOND,
        SessionState.GRADED if graded_at else SessionState.RECOGNIZED,
        graded_at,
        3,
        "70" if graded_at else None,
        "90" if graded_at else None,
        "50" if graded_at else None,
        0,
    )


# Session IDs are random; here they run against the expected order on purpose.
_ENTRIES = (
    _entry("session-a", "261001_090000_중간고사", "2026-10-01T01:00:00.000000Z"),
    _entry("session-b", "261020_090000_기말고사", None),
    _entry("session-c", "261105_090000_퀴즈", "2026-11-05T01:00:00.000000Z"),
    _entry("session-d", "261110_090000_재시험", None),
    _entry("session-e", "260915_090000_쪽지시험", "2026-10-15T01:00:00.000000Z"),
)


def _order(page: DashboardPage) -> list[str]:
    return [page.model.entry_at(row).session_id for row in range(page.model.rowCount())]


def test_the_exam_list_opens_newest_graded_first_and_ungraded_exams_last(qtbot) -> None:
    page = DashboardPage()
    qtbot.addWidget(page)

    page.set_entries(_ENTRIES)

    header = page.table.horizontalHeader()
    assert header.sortIndicatorSection() == COLUMN_GRADED_AT
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
    # Graded newest first, then the exams not graded yet, newest folder first.
    assert _order(page) == ["session-c", "session-e", "session-a", "session-d", "session-b"]

    # Reloading keeps the order, and other columns still sort on a header click.
    page.set_entries(tuple(reversed(_ENTRIES)))
    assert _order(page) == ["session-c", "session-e", "session-a", "session-d", "session-b"]
    # Oldest grading first keeps the exams not graded yet at the bottom, newest first.
    page.table.sortByColumn(COLUMN_GRADED_AT, Qt.SortOrder.AscendingOrder)
    assert _order(page) == ["session-a", "session-e", "session-c", "session-d", "session-b"]
    page.table.sortByColumn(COLUMN_GRADED_AT, Qt.SortOrder.DescendingOrder)
    assert _order(page) == ["session-c", "session-e", "session-a", "session-d", "session-b"]


def test_sorting_by_the_check_box_column_is_never_random(qtbot) -> None:
    page = DashboardPage()
    qtbot.addWidget(page)
    page.set_entries(_ENTRIES)
    checked = _order(page).index("session-a")
    page.model.setData(
        page.model.index(checked, COLUMN_SELECTION),
        Qt.CheckState.Checked,
        Qt.ItemDataRole.CheckStateRole,
    )

    header = page.table.horizontalHeader()
    position = QPoint(header.sectionViewportPosition(COLUMN_SELECTION) + 5, 5)

    # A real header click, twice: Qt flips the order each time, the list keeps its meaning.
    for _ in range(2):
        QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=position)
        assert header.sortIndicatorSection() == COLUMN_SELECTION
        # Checked first, then the grading-time order.
        assert _order(page) == ["session-a", "session-c", "session-e", "session-d", "session-b"]


def test_exams_not_graded_yet_follow_their_creation_time_even_after_a_rename(qtbot) -> None:
    page = DashboardPage()
    qtbot.addWidget(page)
    renamed = replace(
        _ENTRIES[3], display_folder="재시험", created_at="2026-11-10T00:00:00.000000Z"
    )
    older = replace(_ENTRIES[1], created_at="2026-10-20T00:00:00.000000Z")

    page.set_entries((older, renamed))

    # The renamed folder lost its date prefix, but it was made later, so it stays on top.
    assert _order(page) == ["session-d", "session-b"]


def _student(work_item_id: str, student_id: str, fixed_from: str | None = None):
    return DetailStudentDisplay(work_item_id, student_id, "", 1, "90", (), fixed_from=fixed_from)


def _detail(students, attendance_roster) -> DetailPageDisplay:
    return DetailPageDisplay(
        "session-1",
        3,
        "생리학",
        DetailSummaryDisplay(len(students), "80", "90", "70"),
        tuple(students),
        "handle-1",
        tuple(attendance_roster),
        True,
        tuple(attendance_roster),
    )


def test_the_detail_summary_counts_roster_students_without_a_sheet(qtbot) -> None:
    page = DetailPage()
    qtbot.addWidget(page)
    roster = (("20260001", "가람"), ("20260002", "나래"), ("20260003", "다솜"))

    page.set_display(_detail((_student("w1", "20260001"),), roster))
    assert "미응시 2명" in page.summary_label.text()
    assert "미응시" in page.summary_label.toolTip()

    # A sheet fixed to a roster student counts as that student's sheet.
    page.set_display(
        _detail(
            (_student("w1", "20260001"), _student("w2", "20260003", fixed_from="20260008")),
            roster,
        )
    )
    assert "미응시 1명" in page.summary_label.text()

    # No roster workbook (an exam started from a response book): nobody is absent.
    display = _detail((_student("w1", "20260001"),), roster)
    page.set_display(replace(display, attendance_roster=()))
    assert "미응시" not in page.summary_label.text()
    assert page.summary_label.toolTip() == ""
