from __future__ import annotations

from collections.abc import Callable
from weakref import ref

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QMargins, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QScrollArea

from omr_grader.ui.dashboard_page import DashboardPage
from omr_grader.ui.detail_page import DetailPage
from omr_grader.ui.grading_page import GradingPage
from omr_grader.ui.main_window import MainWindow
from omr_grader.ui.scan_page import ScanPage
from omr_grader.ui.settings_page import SettingsPage
from omr_grader.ui.theme import Theme, palette_for, stylesheet_for, tokens_for


class _ScanPage(ScanPage):
    @property
    def write_enabled(self) -> bool:
        return self._write_enabled


class _GradingPage(GradingPage):
    @property
    def write_enabled(self) -> bool:
        return self._write_enabled


def _window(qtbot) -> tuple[MainWindow, _ScanPage, _GradingPage]:
    scan = _ScanPage()
    grading = _GradingPage()
    window = MainWindow(scan, grading)
    qtbot.addWidget(window)
    window.show()
    return window, scan, grading


def _contrast(first: str, second: str) -> float:
    def luminance(value: str) -> float:
        channels = [int(value[index : index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [
            channel / 12.92
            if channel <= 0.04045
            else ((channel + 0.055) / 1.055) ** 2.4
            for channel in channels
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_checkbox_tokens_keep_light_and_dark_contrast() -> None:
    for theme in Theme:
        tokens = tokens_for(theme)
        assert _contrast(tokens.checkbox_bg, tokens.checkbox_border) >= 3
        assert _contrast(tokens.checkbox_checked_bg, tokens.checkbox_checked_border) >= 3
        assert _contrast(tokens.checkbox_checked_bg, tokens.check_icon_color) >= 4.5


def test_navigation_preserves_all_workflow_pages_and_page_state(qtbot) -> None:
    window, scan, grading = _window(qtbot)
    scan.exam_name_edit.setText("2026년 2학기 중간고사")
    window.set_grading_available(True)

    assert isinstance(window.dashboard_page, DashboardPage)
    assert isinstance(window.detail_page, DetailPage)
    assert isinstance(window.settings_page, SettingsPage)
    expected_pages = (
        window.scan_page,
        window.grading_page,
        window.exam_page,
        window.settings_page,
    )
    for index, page in enumerate(expected_pages):
        qtbot.mouseClick(window.nav_buttons[index], Qt.MouseButton.LeftButton)
        assert window.pages.currentIndex() == index
        scroll_area = window.pages.currentWidget()
        assert isinstance(scroll_area, QScrollArea)
        assert scroll_area is window.page_scroll_areas[index]
        assert scroll_area.widget() is page

    qtbot.mouseClick(window.nav_buttons[MainWindow.SCAN_PAGE], Qt.MouseButton.LeftButton)
    assert scan.exam_name_edit.text() == "2026년 2학기 중간고사"
    assert window.page_scroll_areas[MainWindow.GRADING_PAGE].widget() is grading


def test_grading_navigation_requires_scan_result_then_activates(qtbot) -> None:
    window, _, grading = _window(qtbot)
    grading_button = window.navigation.button(MainWindow.GRADING_PAGE)

    assert not grading_button.isEnabled()
    qtbot.mouseClick(grading_button, Qt.MouseButton.LeftButton)
    assert window.pages.currentIndex() == MainWindow.SCAN_PAGE

    window.set_grading_available(True)
    grading_button.setFocus()
    qtbot.keyClick(grading_button, Qt.Key.Key_Space)
    assert window.pages.currentIndex() == MainWindow.GRADING_PAGE
    assert window.pages.currentWidget() is window.page_scroll_areas[MainWindow.GRADING_PAGE]
    assert window.pages.currentWidget().widget() is grading


def test_shell_accessibility_status_and_write_authority_contract(qtbot) -> None:
    window, scan, grading = _window(qtbot)

    assert window.minimumWidth() <= MainWindow.MINIMUM_USABLE_SIZE.width()
    assert window.minimumHeight() <= MainWindow.MINIMUM_USABLE_SIZE.height()
    assert window.sidebar.width() == 280
    assert window.help_button.accessibleName() == "도움말"
    assert all(button.accessibleName() for button in window.nav_buttons)
    stylesheet = stylesheet_for(Theme.LIGHT)
    assert "QLabel#brandTitle" in stylesheet
    assert "QLabel#brandMark" in stylesheet
    assert "background: transparent" in stylesheet
    assert "QFrame#scanExamCard" in stylesheet
    assert "QFrame#rosterImportWidget" in stylesheet
    assert "QPushButton#navButton:focus" in stylesheet

    window.set_current_session("2026년 2학기 중간고사")
    assert window.session_name_label.text() == "2026년 2학기 중간고사"
    assert window.session_status_label.text() == "세션: 2026년 2학기 중간고사"

    requested: list[bool] = []
    window.write_authority_requested.connect(requested.append)
    window.request_write_authority(False)
    assert requested == [False]
    assert window.write_enabled

    window.set_write_authority(False)
    assert not window.write_enabled
    assert not scan.write_enabled
    assert not grading.write_enabled
    assert not window.dashboard_page.detail_button.isEnabled()
    assert not window.settings_page.save_button.isEnabled()
    assert window.help_button.isEnabled()
    assert "읽기 전용" in window.status_label.text()


def test_minimum_size_keeps_scan_and_grading_workflows_scrollable(qtbot) -> None:
    window, scan, grading = _window(qtbot)
    scan.setMinimumHeight(1500)
    grading.setMinimumHeight(1500)
    window.resize(1280, 800)
    qtbot.waitUntil(lambda: window.isVisible())

    for index in (MainWindow.SCAN_PAGE, MainWindow.GRADING_PAGE):
        if index == MainWindow.GRADING_PAGE:
            window.set_grading_available(True)
        qtbot.mouseClick(window.nav_buttons[index], Qt.MouseButton.LeftButton)
        scroll_area = window.page_scroll_areas[index]
        assert scroll_area.widgetResizable()
        qtbot.waitUntil(
            lambda scroll_area=scroll_area: scroll_area.verticalScrollBar().maximum() > 0
        )


@pytest.mark.parametrize(
    "available",
    (
        QRect(0, 0, 1366, 768),
        QRect(0, 0, 1920, 1080),
        QRect(0, 0, 1536, 864),
        QRect(0, 0, 1280, 720),
        QRect(0, 0, 960, 540),
    ),
)
def test_initial_size_policy_caps_the_decorated_window_to_available_geometry(available) -> None:
    margins = QMargins(8, 32, 8, 8)

    initial = MainWindow.initial_size_for_available_geometry(available, margins)
    minimum = MainWindow.minimum_size_for_available_geometry(available, margins)

    assert initial.width() + margins.left() + margins.right() <= available.width()
    assert initial.height() + margins.top() + margins.bottom() <= available.height()
    assert minimum.width() + margins.left() + margins.right() <= available.width()
    assert minimum.height() + margins.top() + margins.bottom() <= available.height()


def test_focused_primary_workflow_control_scrolls_into_view(qtbot) -> None:
    window, scan, _ = _window(qtbot)
    bottom_action = QPushButton("아래 작업", scan)
    bottom_action.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    scan.layout().addStretch(1)
    scan.layout().addWidget(bottom_action)
    scan.setMinimumHeight(1500)
    window.resize(960, 540)
    window.show()

    scroll_area = window.page_scroll_areas[MainWindow.SCAN_PAGE]
    qtbot.waitUntil(lambda: scroll_area.verticalScrollBar().maximum() > 0)
    bottom_action.show()
    qtbot.waitUntil(bottom_action.isVisible)
    bottom_action.setFocus()
    window._ensure_current_focus_is_visible(ref(bottom_action))
    qtbot.waitUntil(lambda: scroll_area.verticalScrollBar().value() > 0)

    assert bottom_action.isVisible()
    assert scroll_area.viewport().rect().contains(
        bottom_action.mapTo(scroll_area.viewport(), bottom_action.rect().center())
    )


def test_screen_resize_preserves_active_input_and_focus(qtbot) -> None:
    window, scan, _ = _window(qtbot)
    scan.exam_name_edit.setText("2026년 2학기 중간고사")
    scan.exam_name_edit.setSelection(6, 3)
    selected_text = scan.exam_name_edit.selectedText()
    selection_start = scan.exam_name_edit.selectionStart()
    scan.exam_name_edit.setFocus()
    qtbot.waitUntil(scan.exam_name_edit.hasFocus)

    window._initial_geometry_applied = True
    window.resize(1400, 900)
    window._fit_to_available_geometry(QRect(0, 0, 960, 540))

    qtbot.waitUntil(scan.exam_name_edit.hasFocus)
    assert scan.exam_name_edit.text() == "2026년 2학기 중간고사"
    assert scan.exam_name_edit.selectedText() == selected_text
    assert scan.exam_name_edit.selectionStart() == selection_start
    assert window.frameGeometry().width() <= 960
    assert window.frameGeometry().height() <= 540


@pytest.mark.parametrize("theme", (Theme.LIGHT, Theme.DARK))
def test_fit_clamps_the_shown_decorated_frame_inside_available_geometry(
    qtbot, theme
) -> None:
    window, _, _ = _window(qtbot)
    window.set_theme(theme)
    QApplication.processEvents()
    # Reuse the shown window across virtual-screen transitions. A QWidget's
    # cached frame can look correct before queued native move events arrive.
    for available in _available_probe_rects():
        window.resize(1400, 900)
        window.move(1500, 900)
        window._fit_to_available_geometry(available)

        for _ in range(2):
            QApplication.processEvents()
            assert available.contains(window.frameGeometry()), (
                available.getRect(), window.frameGeometry().getRect()
            )
            assert available.contains(window.windowHandle().frameGeometry())


def _available_probe_rects() -> list[QRect]:
    # Build the probe areas from the real screens so they exist on this machine (offscreen,
    # a single laptop panel, or a multi-monitor desktop with negative origins).
    rects: list[QRect] = []
    for screen in QGuiApplication.screens():
        area = screen.availableGeometry()
        width = min(960, area.width())
        height = min(520, area.height())
        rects.append(QRect(area.left(), area.top(), width, height))
        rects.append(QRect(area.right() - width + 1, area.top(), width, height))
        rects.append(QRect(area.left(), area.bottom() - height + 1, width, height))
        rects.append(QRect(area.right() - width + 1, area.bottom() - height + 1, width, height))
    assert rects, "no screens available for the fit probe"
    return rects + rects[:1]


def test_queued_focus_visibility_does_not_restore_stale_focus(qtbot) -> None:
    window, _, _ = _window(qtbot)
    window.set_grading_available(True)
    scan_button = window.nav_buttons[MainWindow.SCAN_PAGE]
    exam_button = window.nav_buttons[MainWindow.EXAM_PAGE]
    scan_button.setFocus()
    qtbot.waitUntil(scan_button.hasFocus)

    qtbot.keyClick(scan_button, Qt.Key.Key_Tab)
    qtbot.keyClick(window.focusWidget(), Qt.Key.Key_Tab)
    qtbot.waitUntil(exam_button.hasFocus)
    qtbot.wait(0)

    assert window.focusWidget() is exam_button


def test_queued_focus_visibility_ignores_a_deleted_widget(qtbot) -> None:
    window, _, _ = _window(qtbot)
    transient = QPushButton("temporary", window)
    window._queue_focus_visibility(transient)
    transient.deleteLater()

    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qtbot.wait(0)


def test_theme_help_and_sidebar_tab_keyboard_activation(qtbot) -> None:
    window, _, _ = _window(qtbot)
    window.set_grading_available(True)

    light_palette = palette_for(Theme.LIGHT)
    dark_palette = palette_for(Theme.DARK)
    assert light_palette.color(QPalette.ColorRole.Window) == QColor("#F4F7FB")
    assert dark_palette.color(QPalette.ColorRole.Window) == QColor("#17212B")
    assert light_palette.color(QPalette.ColorRole.WindowText) == QColor("#172B4D")
    assert dark_palette.color(QPalette.ColorRole.WindowText) == QColor("#F1F5F9")

    assert window.theme_button.focusPolicy() == Qt.FocusPolicy.StrongFocus
    assert window.help_button.focusPolicy() == Qt.FocusPolicy.StrongFocus
    window.nav_buttons[MainWindow.SCAN_PAGE].setFocus()
    qtbot.waitUntil(window.nav_buttons[MainWindow.SCAN_PAGE].hasFocus)
    for page_index, key in (
        (MainWindow.GRADING_PAGE, Qt.Key.Key_Space),
        (MainWindow.EXAM_PAGE, Qt.Key.Key_Return),
        (MainWindow.SETTINGS_PAGE, Qt.Key.Key_Space),
    ):
        qtbot.keyClick(window.focusWidget(), Qt.Key.Key_Tab)
        button = window.nav_buttons[page_index]
        qtbot.waitUntil(button.hasFocus)
        qtbot.keyClick(button, key)
        assert window.pages.currentIndex() == page_index

    qtbot.keyClick(window.nav_buttons[MainWindow.SETTINGS_PAGE], Qt.Key.Key_Tab)
    qtbot.waitUntil(window.theme_button.hasFocus)
    qtbot.keyClick(window.theme_button, Qt.Key.Key_Space)
    assert window.theme is Theme.DARK
    assert window.theme_button.text() == "밝은 테마"

    qtbot.keyClick(window.theme_button, Qt.Key.Key_Tab)
    qtbot.waitUntil(window.help_button.hasFocus)
    qtbot.keyClick(window.help_button, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: window.help_dialog.isVisible())
    help_text = window.help_browser.toPlainText()
    assert "OMR 스캔" in help_text
    assert "정답/채점" in help_text
    assert "시험 관리" in help_text
    assert "조승현" in help_text
    assert "https://github.com/kaicot/omr-grader" in window.help_browser.toHtml()


def test_global_help_is_the_only_visible_help_button(qtbot) -> None:
    window, _, _ = _window(qtbot)

    help_buttons = [
        button
        for button in window.findChildren(QPushButton)
        if "도움말" in button.text() and button.isVisible()
    ]

    assert help_buttons == [window.help_button]


def test_light_theme_keeps_help_text_and_links_high_contrast(qtbot) -> None:
    window, _, _ = _window(qtbot)
    window.show_help()
    palette = QApplication.instance().palette()

    assert palette.color(QPalette.ColorRole.Text).name() == "#172b4d"
    assert palette.color(QPalette.ColorRole.Link).name() == "#1d4ed8"
    assert window.help_browser.palette().color(QPalette.ColorRole.Link).name() == "#1d4ed8"
    assert "text-decoration: underline" in window.help_browser.document().defaultStyleSheet()
    assert "color:#1d4ed8" in window.help_browser.toHtml().lower()
    assert "color:#99ebff" not in window.help_browser.toHtml().lower()


def test_session_card_displays_live_scan_progress(qtbot) -> None:
    window, _, _ = _window(qtbot)

    window.set_current_session("중간고사")
    window.set_session_progress("OMR 인식 3 / 10 (30%)")

    assert window.session_name_label.text() == "중간고사"
    assert window.session_progress_label.text() == "OMR 인식 3 / 10 (30%)"


def test_long_status_session_name_is_elided_with_full_tooltip(qtbot) -> None:
    window, _, _ = _window(qtbot)
    name = "아주 긴 세션 이름 " * 30

    window.set_current_session(name)
    window.resize(1280, 800)
    window.show()

    assert window.session_status_label.maximumWidth() <= 320
    assert window.session_status_label.toolTip() == name.strip()
    assert window.session_status_label.text().endswith("…")


def test_scan_actions_are_visually_button_like_and_have_pressed_feedback(qtbot) -> None:
    window, _, _ = _window(qtbot)
    stylesheet = stylesheet_for(Theme.LIGHT)

    for object_name in (
        "freshResponseButton",
        "scanResetButton",
        "scanCancelButton",
        "scanRunButton",
        "profileImportButton",
    ):
        assert f"QPushButton#{object_name}" in stylesheet
    assert "QPushButton#scanRunButton:pressed" in stylesheet
    assert "QPushButton#scanResetButton:pressed" in stylesheet


def test_theme_keeps_shell_surfaces_and_standard_actions_opaque(qtbot) -> None:
    _window(qtbot)
    stylesheet = stylesheet_for(Theme.DARK)

    assert "QFrame#sidebar QLabel" in stylesheet
    assert "QFrame#topBar QLabel" in stylesheet
    # '응답 엑셀로 시작' is a plain secondary action like '초기화 / 재설정', not blue (4.8.0).
    assert "QPushButton#freshResponseButton:hover" in stylesheet
    assert "QPushButton#freshResponseButton:hover:enabled" not in stylesheet
    assert "QPushButton#scanRunButton:hover:enabled" in stylesheet
    for object_name in (
        "sampleAnswerKeyButton",
        "answerKeyUploadButton",
        "cancelGradingButton",
        "dashboardDetailButton",
        "dashboardDeleteButton",
        "detailBackButton",
    ):
        assert f"QPushButton#{object_name}" in stylesheet


def test_primary_tab_order_skips_disabled_navigation_in_both_directions(qtbot) -> None:
    window, _, _ = _window(qtbot)
    scan_button = window.nav_buttons[MainWindow.SCAN_PAGE]
    exam_button = window.nav_buttons[MainWindow.EXAM_PAGE]

    assert not window.nav_buttons[MainWindow.GRADING_PAGE].isEnabled()
    scan_button.setFocus()
    qtbot.waitUntil(scan_button.hasFocus)

    qtbot.keyClick(scan_button, Qt.Key.Key_Tab)
    qtbot.waitUntil(exam_button.hasFocus)

    qtbot.keyClick(
        exam_button,
        Qt.Key.Key_Backtab,
        modifier=Qt.KeyboardModifier.ShiftModifier,
    )
    qtbot.waitUntil(scan_button.hasFocus)


def test_detail_sidebar_navigation_is_deferred_to_controller(qtbot) -> None:
    window, _, _ = _window(qtbot)
    window.navigate_to(MainWindow.EXAM_PAGE)
    window.show_detail()
    requested: list[int] = []
    window.detail_navigation_requested.connect(requested.append)

    window.navigate_to(MainWindow.SETTINGS_PAGE)

    assert requested == [MainWindow.SETTINGS_PAGE]
    assert window.pages.currentIndex() == MainWindow.EXAM_PAGE
    assert window.exam_page.currentWidget() is window.detail_page


def _answer_next_message_box(act: Callable[[QMessageBox], None]) -> dict[str, object]:
    """Run `act` on the next visible message box, because its exec() blocks the test.

    The box is polled for rather than assumed ready, and it is closed whatever `act`
    does, so a mistake surfaces as a failed assertion instead of a hung test run.
    `seen["dismissed"]` tells whether `act` itself ended the dialog.
    """
    seen: dict[str, object] = {}
    attempts = 0

    def poll() -> None:
        nonlocal attempts
        box = next(
            (
                widget
                for widget in QApplication.topLevelWidgets()
                if isinstance(widget, QMessageBox) and widget.isVisible()
            ),
            None,
        )
        if box is None:
            attempts += 1
            if attempts < 300:
                QTimer.singleShot(10, poll)
            return
        try:
            seen["title"] = box.windowTitle()
            seen["text"] = box.text()
            seen["icon"] = box.icon()
            seen["parent"] = box.parent()
            seen["buttons"] = {button.text() for button in box.buttons()}
            default = box.defaultButton()
            seen["default"] = None if default is None else default.text()
            act(box)
            seen["dismissed"] = not box.isVisible()
        finally:
            if box.isVisible():
                box.close()

    QTimer.singleShot(0, poll)
    return seen


def _click(text: str) -> Callable[[QMessageBox], None]:
    return lambda box: next(button for button in box.buttons() if button.text() == text).click()


@pytest.mark.parametrize(
    ("button_text", "decision"),
    [("저장", "save"), ("저장하지 않고 나가기", "discard"), ("취소", "cancel")],
)
def test_confirm_detail_exit_maps_each_clicked_button_to_its_decision(
    qtbot, button_text: str, decision: str
) -> None:
    window, _, _ = _window(qtbot)
    seen = _answer_next_message_box(_click(button_text))

    assert window.confirm_detail_exit() == decision

    assert seen["dismissed"] is True
    assert seen["title"] == "저장되지 않은 수정사항"
    assert seen["text"] == "수정사항을 저장하시겠습니까?"
    assert seen["icon"] == QMessageBox.Icon.Warning
    assert seen["parent"] is window
    assert seen["buttons"] == {"저장", "저장하지 않고 나가기", "취소"}
    assert seen["default"] == "저장"


@pytest.mark.parametrize("dismiss", ["escape", "close"])
def test_confirm_detail_exit_treats_dismissing_the_dialog_as_cancel(qtbot, dismiss: str) -> None:
    window, _, _ = _window(qtbot)
    answered: list[str] = []

    def act(box: QMessageBox) -> None:
        answered.append(dismiss)
        if dismiss == "escape":
            qtbot.keyClick(box, Qt.Key.Key_Escape)
        else:
            box.close()

    seen = _answer_next_message_box(act)

    assert window.confirm_detail_exit() == "cancel"
    assert answered == [dismiss]
    assert seen["dismissed"] is True
