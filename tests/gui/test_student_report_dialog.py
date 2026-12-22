"""4.11.0: 개인별 결과지 from the exam list to the saved file."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog

from omr_grader.domain.errors import Ok
from omr_grader.infrastructure.student_reports import StudentReportRequest, StudentReportSummary
from omr_grader.ui.app_controller import AppController, ServicePorts
from omr_grader.ui.dashboard_model import COLUMN_SELECTION, DashboardSelection
from omr_grader.ui.dashboard_page import DashboardPage, DashboardRequest
from omr_grader.ui.main_window import MainWindow
from omr_grader.ui.student_report_dialog import StudentReportDialog, common_title
from tests.gui.test_combined_report_dialog import P1, P2, _entry


def test_the_shared_name_of_the_parts_is_suggested():
    assert common_title(("졸업고사p1", "졸업고사p2")) == "졸업고사"
    assert common_title(("2026 졸업고사 파트1", "2026 졸업고사 파트2")) == "2026 졸업고사"
    assert common_title(("중간고사 P1",)) == "중간고사 P1"
    assert common_title(("해부", "생리")) == "해부"


def test_one_exam_asks_for_ranges_and_several_for_subjects(qtbot, monkeypatch):
    one = StudentReportDialog((P1,))
    qtbot.addWidget(one)
    assert not one.combined and one.config_button.text() == "시험 범위 불러오기"
    several = StudentReportDialog((P2, P1))
    qtbot.addWidget(several)
    assert several.combined and several.title_edit.text() == "졸업고사"
    assert several.order.session_ids == ("session-1", "session-2")

    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: ("D:/out/결과", ""))
    one.set_config_path("D:/in/범위.xlsx")
    one.note_edit.setText("객관식만")
    one.create_button.click()
    assert one.request == StudentReportRequest(
        ("session-1",), "D:/in/범위.xlsx", "졸업고사p1", "객관식만", False, "D:/out/결과.pdf"
    )

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    several.separate_button.setChecked(True)
    several.create_button.click()
    assert several.request is None  # cancelled the folder question
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "D:/each")
    several.create_button.click()
    assert several.request is not None
    assert (several.request.separate, several.request.destination) == (True, "D:/each")


def test_the_list_offers_reports_for_one_checked_exam(qtbot):
    page = DashboardPage()
    qtbot.addWidget(page)
    page.set_entries((P1, _entry("session-3", "다른 시험")))
    requests: list[object] = []
    page.request_emitted.connect(requests.append)
    assert not page.report_button.isEnabled()
    page.model.setData(
        page.model.index(0, COLUMN_SELECTION), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole
    )
    assert page.report_button.isEnabled() and not page.combine_button.isEnabled()
    page.report_button.click()
    assert isinstance(requests[-1], DashboardRequest) and requests[-1].action == "report"


def test_the_controller_makes_the_reports_and_says_what_was_left_out(qtbot, monkeypatch):
    window = MainWindow()
    qtbot.addWidget(window)
    seen: list[StudentReportRequest] = []
    shown: list[tuple[str, ...]] = []

    def make(request):
        seen.append(request)
        return Ok(StudentReportSummary("D:/each/개인별결과지_x", 22, (("미응시한 학생", 2), ("확인할 답안지", 1)), 3))

    monkeypatch.setattr(window, "show_result_dialog", lambda *args: shown.append(args))
    controller = AppController(
        window,
        window.scan_page,
        window.grading_page,
        ServicePorts(student_reports=make),
        write_enabled=True,
    )
    request = StudentReportRequest(("session-1",), None, "x", "", True, "D:/each")

    class _Accepting(StudentReportDialog):
        def exec(self):
            self.request = request
            return self.DialogCode.Accepted

    controller._report_dialog_factory = _Accepting
    window.dashboard_page.set_entries((P1, P2))
    controller._make_student_reports(DashboardSelection(("session-1",), (1,)))
    qtbot.waitUntil(lambda: bool(shown))

    assert seen == [request]
    title, message, path, button = shown[0]
    assert (title, path, button) == ("개인별 결과지", "D:/each/개인별결과지_x", "폴더 열기")
    assert "22명분" in message and "미응시한 학생 2명" in message and "확인할 답안지 1장" in message
    assert "3개" in message
    qtbot.waitUntil(lambda: controller._active_bridge is None)
