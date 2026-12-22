"""4.8.0: choosing a roster with rows that share a student ID shows an orange warning on the
scan page; choosing a clean roster or resetting the inputs hides it."""

from __future__ import annotations

from openpyxl import Workbook

from omr_grader.application.dto import Settings
from omr_grader.application.settings_use_case import SettingsState
from omr_grader.domain.errors import Ok
from omr_grader.ingestion.roster import ROSTER_HEADERS
from omr_grader.ui.app_controller import AppController, ServicePorts
from omr_grader.ui.main_window import MainWindow


def _book(path, rows) -> str:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "명단"
    sheet.append(ROSTER_HEADERS)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()
    return str(path)


def test_a_roster_with_a_shared_id_is_flagged_when_chosen(qtbot, tmp_path) -> None:
    window = MainWindow()
    qtbot.addWidget(window)
    services = ServicePorts(settings_load=lambda: Ok(SettingsState(Settings("", 3, False), 1)))
    AppController(window, window.scan_page, window.grading_page, services, write_enabled=True)
    page = window.scan_page
    shared = _book(
        tmp_path / "shared.xlsx",
        [("1", "20260001", "가람"), ("2", "20260002", "나래"), ("3", "20260001", "가람")],
    )
    clean = _book(tmp_path / "clean.xlsx", [("1", "20260001", "가람"), ("2", "20260002", "나래")])

    # Through the picker (set_roster) and by dropping a file (the drop widget's selection).
    page.set_roster(shared)
    assert not page.roster_warning.isHidden()
    assert page.roster_warning.text().startswith("명단에 같은 학번이 있습니다: 2행과 4행.")

    page.set_roster(clean)
    assert page.roster_warning.isHidden()
    assert page.roster_status.text() == "2명 읽음 · 학번 B열, 이름 C열"

    # A roster the scan could not use says so now, not after the scan.
    unusable = Workbook()
    unusable.active.append(["반", "비고"])
    unusable.save(tmp_path / "unusable.xlsx")
    page.set_roster(str(tmp_path / "unusable.xlsx"))
    assert page.roster_status.text() == "명단을 읽지 못했습니다"
    assert "'학번' 열을 찾지 못했습니다" in page.roster_warning.text()

    page.roster_widget.set_selection((shared,))
    assert not page.roster_warning.isHidden()

    page.set_roster(None)
    assert page.roster_warning.isHidden()

    # A file the roster box refuses also clears an earlier warning.
    page.set_roster(shared)
    assert not page.roster_warning.isHidden()
    page.set_roster(str(tmp_path / "notes.txt"))
    assert page.roster_warning.isHidden()


def test_the_scan_page_announces_each_chosen_roster(qtbot, tmp_path) -> None:
    window = MainWindow()
    qtbot.addWidget(window)
    page = window.scan_page
    path = _book(tmp_path / "roster.xlsx", [("1", "20260001", "가람")])

    with qtbot.waitSignal(page.roster_chosen) as chosen:
        page.roster_widget.set_selection((path,))

    assert chosen.args == [path]
