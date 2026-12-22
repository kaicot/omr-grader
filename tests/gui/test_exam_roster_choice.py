"""4.10.0: '이전 시험의 명단' puts an earlier exam's roster into the next scan."""

from __future__ import annotations

from PySide6.QtWidgets import QDialog

from omr_grader.application.dto import Settings
from omr_grader.application.settings_use_case import SettingsState
from omr_grader.domain.errors import Ok
from omr_grader.infrastructure.roster_history import RosterChoice
from omr_grader.ui import app_controller
from omr_grader.ui.app_controller import AppController, ServicePorts
from omr_grader.ui.main_window import MainWindow
from omr_grader.ui.roster_history_dialog import RosterHistoryDialog

CHOICES = (
    RosterChoice("session-2", "둘째 시험", 24, "2026-12-20T01:00:00.000000Z", 2),
    RosterChoice("session-1", "첫 시험", 15, "2026-12-01T01:00:00.000000Z", 1),
)


def test_the_dialog_lists_rosters_and_returns_the_choice(qtbot) -> None:
    dialog = RosterHistoryDialog(CHOICES)
    qtbot.addWidget(dialog)
    assert dialog.table.rowCount() == 2
    assert [dialog.table.item(0, column).text() for column in (0, 1, 3)] == ["둘째 시험", "24명", "2개"]
    assert dialog.selected() == CHOICES[0]
    dialog.table.selectRow(1)
    assert dialog.selected() == CHOICES[1]


def test_without_exams_the_dialog_says_so(qtbot) -> None:
    dialog = RosterHistoryDialog(())
    qtbot.addWidget(dialog)
    assert dialog.selected() is None and not dialog.accept_button.isEnabled()
    assert "아직 없습니다" in dialog.summary_label.text()


def test_the_chosen_roster_reaches_the_scan_and_reset_drops_it(qtbot, monkeypatch) -> None:
    window = MainWindow()
    qtbot.addWidget(window)
    services = ServicePorts(
        settings_load=lambda: Ok(SettingsState(Settings("", 3, False), 1)),
        exam_rosters=lambda: CHOICES,
    )
    AppController(window, window.scan_page, window.grading_page, services, write_enabled=True)
    page = window.scan_page

    class Accepting(RosterHistoryDialog):
        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(app_controller, "RosterHistoryDialog", Accepting)
    page.exam_roster_button.click()

    assert page._roster_path == "exam:session-2"
    assert page.roster_status.text() == "24명 · 이전 시험의 명단"
    page.set_roster(None)
    assert page._roster_path is None
