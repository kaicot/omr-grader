"""4.10.0: the regrade note belongs to one grading of one exam."""

from __future__ import annotations

from omr_grader.application.grading_presenter import ConnectedSessionDisplay
from omr_grader.ui.grading_page import GradingPage

NOTE = "다시 채점한 결과: 점수가 바뀐 학생 8명"


def _session(session_id: str, revision: int) -> ConnectedSessionDisplay:
    return ConnectedSessionDisplay(session_id, revision, "시험", "응답 결과", True)


def test_the_note_goes_when_another_exam_or_grading_is_connected(qtbot) -> None:
    page = GradingPage()
    qtbot.addWidget(page)
    for following in (_session("other", 1), _session("exam", 4), None):
        page.set_connected_session(_session("exam", 3))
        page.set_grading_history(NOTE)
        assert NOTE in page.regrade_label.text()
        page.set_connected_session(_session("exam", 3))
        assert NOTE in page.regrade_label.text()

        page.set_connected_session(following)

        assert NOTE not in page.regrade_label.text()
