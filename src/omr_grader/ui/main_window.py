"""Persistent, keyboard-accessible application shell for OMR Grader."""

from __future__ import annotations

from itertools import pairwise
from weakref import ref

from PySide6.QtCore import QEvent, QMargins, QObject, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QDesktopServices,
    QGuiApplication,
    QKeyEvent,
    QKeySequence,
    QResizeEvent,
    QScreen,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QStatusBar,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from omr_grader import __version__

from .dashboard_page import DashboardPage
from .detail_page import DetailPage
from .grading_page import GradingPage
from .help_content import PAGE_SECTIONS, help_html, help_stylesheet
from .help_dialog import HelpDialog
from .scan_page import ScanPage
from .settings_page import SettingsPage
from .theme import Theme, apply_theme

AUTHOR_CREDIT = "조승현 (kaic21@gmail.com)"


class MainWindow(QMainWindow):
    """Main shell retaining page instances while the user moves between workflows.

    `ScanPage` and `GradingPage` are expected to be QWidget subclasses constructible
    without arguments.  Integrators may instead pass preconfigured page instances.
    Workflow pages are kept in scroll areas so their complete controls remain reachable
    at the minimum window size. The controller owns write authority through
    `set_write_authority(bool)`.
    """

    page_changed = Signal(str)
    write_authority_requested = Signal(bool)
    close_requested = Signal()
    detail_navigation_requested = Signal(int)
    update_download_requested = Signal()
    update_skip_requested = Signal()
    backup_now_requested = Signal()

    SCAN_PAGE = 0
    GRADING_PAGE = 1
    EXAM_PAGE = 2
    SETTINGS_PAGE = 3

    # The preferred size remains comfortable on a standard desktop, while the
    # minimum keeps the shell usable when Windows logical pixels shrink at a
    # higher scale factor. Workflow content stays reachable through the page
    # scroll areas instead of making the native window exceed its screen.
    PREFERRED_INITIAL_SIZE = QSize(1500, 1000)
    MINIMUM_USABLE_SIZE = QSize(480, 360)

    def __init__(
        self,
        scan_page: ScanPage | None = None,
        grading_page: GradingPage | None = None,
        dashboard_page: DashboardPage | None = None,
        detail_page: DetailPage | None = None,
        settings_page: SettingsPage | None = None,
        *,
        session_name: str = "진행 중인 세션이 없습니다",
        write_enabled: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = Theme.LIGHT
        self._write_enabled = write_enabled
        self._close_requires_controller = False
        self._close_requested = False
        self._close_permitted = False
        self._full_session_name = ""
        self.diagnostic_log_path: str | None = None
        self.setObjectName("mainWindow")
        self.setWindowTitle("OMR Grader")
        self._screen_tracking_installed = False
        self._tracked_screen: QScreen | None = None
        self._initial_geometry_applied = False
        self.initial_size = self.initial_size_for_available_geometry(
            self._available_geometry_for_current_screen()
        )
        self.setMinimumSize(
            self.minimum_size_for_available_geometry(self._available_geometry_for_current_screen())
        )
        self.resize(self.initial_size)
        self.setAccessibleName("OMR Grader 메인 창")
        self.help_dialog, self.help_browser = self._create_help_dialog()
        self.help_shortcut = QShortcut(QKeySequence(Qt.Key.Key_F1), self)
        self.help_shortcut.activated.connect(lambda: self.show_help())

        root = QWidget(self)
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        self.sidebar = self._create_sidebar()
        root_layout.addWidget(self.sidebar)

        content = QWidget(root)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(self._create_top_bar())
        self.pages = QStackedWidget(content)
        self.pages.setObjectName("contentPages")
        self.pages.setAccessibleName("작업 화면")
        self.pages.setAccessibleDescription("선택한 OMR 작업 화면을 표시합니다.")
        self.pages.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.scan_page: ScanPage = scan_page if scan_page is not None else ScanPage()
        self.grading_page: GradingPage = grading_page if grading_page is not None else GradingPage()
        self.dashboard_page: DashboardPage = (
            dashboard_page if dashboard_page is not None else DashboardPage()
        )
        self.detail_page: DetailPage = detail_page if detail_page is not None else DetailPage()
        self.exam_page = QStackedWidget(content)
        self.exam_page.setObjectName("examManagementPage")
        self.exam_page.setAccessibleName("시험 관리")
        self.exam_page.addWidget(self.dashboard_page)
        self.exam_page.addWidget(self.detail_page)
        self.settings_page: SettingsPage = (
            settings_page if settings_page is not None else SettingsPage()
        )
        self.page_scroll_areas: list[QScrollArea] = []
        for page, label in (
            (self.scan_page, "OMR 스캔"),
            (self.grading_page, "정답/채점"),
            (self.exam_page, "시험 관리"),
            (self.settings_page, "환경 설정"),
        ):
            page.setAccessibleName(label)
            scroll_area = QScrollArea(content)
            scroll_area.setObjectName(f"{page.objectName() or 'workflow'}ScrollArea")
            scroll_area.setAccessibleName(f"{label} 작업 영역")
            scroll_area.setAccessibleDescription(
                f"{label} 화면의 모든 항목을 스크롤하여 사용할 수 있습니다."
            )
            scroll_area.setWidgetResizable(True)
            scroll_area.setFrameShape(QFrame.Shape.NoFrame)
            scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll_area.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            scroll_area.setWidget(page)
            self.page_scroll_areas.append(scroll_area)
            self.pages.addWidget(scroll_area)
        content_layout.addWidget(self.pages, 1)
        root_layout.addWidget(content, 1)
        self.setCentralWidget(root)

        status_bar = QStatusBar(self)
        status_bar.setObjectName("statusBar")
        status_bar.setAccessibleName("작업 상태")
        self.status_label = QLabel(status_bar)
        self.status_label.setObjectName("statusLabel")
        self.status_label.setAccessibleName("현재 작업 상태")
        self.session_status_label = QLabel(status_bar)
        self.session_status_label.setObjectName("sessionStatusLabel")
        self.session_status_label.setAccessibleName("현재 세션 상태")
        self.session_status_label.setMaximumWidth(320)
        status_bar.addWidget(self.status_label, 1)
        status_bar.addPermanentWidget(self.session_status_label)
        self.setStatusBar(status_bar)

        self.pages.currentChanged.connect(self._on_page_changed)
        self.set_current_session(session_name)
        self.set_grading_available(False)
        self.set_write_authority(write_enabled)
        self.navigate_to(self.SCAN_PAGE)
        self._set_tab_order()
        self._apply_current_theme()

        application = QApplication.instance()
        if isinstance(application, QApplication):
            application.focusChanged.connect(self._ensure_focused_control_is_visible)

    @classmethod
    def initial_size_for_available_geometry(
        cls, available_geometry: QRect, frame_margins: QMargins | None = None
    ) -> QSize:
        """Return a client size whose native frame fits the available screen.

        Qt's ``resize`` accepts a client size, whereas Windows constrains the
        decorated frame to ``QScreen.availableGeometry``.  Keeping this policy
        public makes the distinction testable without a physical DPI change.
        """
        return cls._available_client_size(available_geometry, frame_margins).boundedTo(
            cls.PREFERRED_INITIAL_SIZE
        )

    @classmethod
    def minimum_size_for_available_geometry(
        cls, available_geometry: QRect, frame_margins: QMargins | None = None
    ) -> QSize:
        """Return a usable minimum that never forces a frame beyond the screen."""
        return cls.MINIMUM_USABLE_SIZE.boundedTo(
            cls._available_client_size(available_geometry, frame_margins)
        )

    @staticmethod
    def _available_client_size(
        available_geometry: QRect, frame_margins: QMargins | None = None
    ) -> QSize:
        margins = frame_margins or QMargins()
        return QSize(
            max(1, available_geometry.width() - margins.left() - margins.right()),
            max(1, available_geometry.height() - margins.top() - margins.bottom()),
        )

    def _available_geometry_for_current_screen(self) -> QRect:
        window_handle = self.windowHandle()
        screen = window_handle.screen() if window_handle is not None else self.screen()
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else QRect(0, 0, 1500, 1000)

    def _frame_margins(self) -> QMargins:
        window_handle = self.windowHandle()
        if window_handle is not None:
            margins = window_handle.frameMargins()
            if not margins.isNull():
                return margins
        frame = self.frameGeometry()
        client = self.geometry()
        return QMargins(
            max(0, client.left() - frame.left()),
            max(0, client.top() - frame.top()),
            max(0, frame.right() - client.right()),
            max(0, frame.bottom() - client.bottom()),
        )

    def _fit_to_available_geometry(self, available_geometry: QRect | None = None) -> None:
        """Cap this window after show and after a monitor/DPI transition."""
        if self.isMaximized():
            return
        available = available_geometry or self._available_geometry_for_current_screen()
        margins = self._frame_margins()
        maximum_client = self._available_client_size(available, margins)
        self.setMinimumSize(self.minimum_size_for_available_geometry(available, margins))

        target = self.size().boundedTo(maximum_client)
        if not self._initial_geometry_applied:
            target = self.initial_size_for_available_geometry(available, margins)
            self.initial_size = QSize(target)
            self._initial_geometry_applied = True
        if target != self.size():
            focused = self.focusWidget()
            self.resize(target)
            if focused is not None:
                self._queue_focus_visibility(focused)

        window_handle = self.windowHandle()
        frame = window_handle.frameGeometry() if window_handle is not None else self.frameGeometry()
        left = min(max(frame.left(), available.left()), available.right() - frame.width() + 1)
        top = min(max(frame.top(), available.top()), available.bottom() - frame.height() + 1)
        if (left, top) != (frame.left(), frame.top()):
            if window_handle is not None:
                # Use native frame coordinates: QWidget.move() can temporarily
                # report the requested negative origin before queued native
                # events replace it with a different position.
                window_handle.setFramePosition(QPoint(left, top))
            else:
                self.move(left, top)

    def _install_screen_tracking(self) -> None:
        if self._screen_tracking_installed:
            return
        window_handle = self.windowHandle()
        if window_handle is None:
            return
        window_handle.screenChanged.connect(self._on_screen_changed)
        self._screen_tracking_installed = True
        self._track_screen(window_handle.screen())

    def _track_screen(self, screen: QScreen | None) -> None:
        if screen is self._tracked_screen:
            return
        if self._tracked_screen is not None:
            try:
                self._tracked_screen.availableGeometryChanged.disconnect(
                    self._on_available_geometry_changed
                )
                self._tracked_screen.logicalDotsPerInchChanged.disconnect(
                    self._on_logical_dpi_changed
                )
            except (RuntimeError, TypeError):
                pass
        self._tracked_screen = screen
        if screen is not None:
            screen.availableGeometryChanged.connect(self._on_available_geometry_changed)
            screen.logicalDotsPerInchChanged.connect(self._on_logical_dpi_changed)

    def _on_screen_changed(self, screen: QScreen | None) -> None:
        self._track_screen(screen)
        QTimer.singleShot(0, self._fit_to_available_geometry)

    def _on_available_geometry_changed(self, _geometry: QRect) -> None:
        QTimer.singleShot(0, self._fit_to_available_geometry)

    def _on_logical_dpi_changed(self, _dpi: float) -> None:
        QTimer.singleShot(0, self._fit_to_available_geometry)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._install_screen_tracking()
        QTimer.singleShot(0, self._fit_to_available_geometry)

    def _ensure_focused_control_is_visible(
        self, _previous: QWidget | None, current: QWidget | None
    ) -> None:
        if current is not None:
            self._queue_focus_visibility(current)

    def _queue_focus_visibility(self, widget: QWidget) -> None:
        widget_reference = ref(widget)
        # Bound to the window, so a window closed meanwhile cancels the check.
        QTimer.singleShot(0, self, lambda: self._ensure_current_focus_is_visible(widget_reference))

    def _ensure_current_focus_is_visible(self, widget_reference: ref[QWidget]) -> None:
        widget = widget_reference()
        if (
            widget is None
            or not isValid(widget)
            or self.focusWidget() is not widget
            or widget.window() is not self
            or not widget.isVisible()
            or not widget.isEnabled()
        ):
            return
        scroll_area = self._scroll_area_containing(widget)
        if scroll_area is not None:
            scroll_area.ensureWidgetVisible(widget, 12, 12)

    @staticmethod
    def _scroll_area_containing(widget: QWidget) -> QScrollArea | None:
        parent = widget.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea):
                content = parent.widget()
                if content is not None and content.isAncestorOf(widget):
                    return parent
            parent = parent.parentWidget()
        return None

    def _create_sidebar(self) -> QFrame:
        sidebar = QFrame(self)
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(280)
        sidebar.setAccessibleName("주요 탐색 메뉴")
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(18, 24, 18, 20)
        layout.setSpacing(8)

        brand = QHBoxLayout()
        mark = QLabel("◒", sidebar)
        mark.setObjectName("brandMark")
        mark.setAccessibleName("OMR Grader 로고")
        brand_text = QVBoxLayout()
        self.brand_title = QLabel("OMR Grader", sidebar)
        self.brand_title.setObjectName("brandTitle")
        self.brand_subtitle = QLabel("정확한 답안 판독과 채점", sidebar)
        self.brand_subtitle.setObjectName("brandSubtitle")
        brand_text.addWidget(self.brand_title)
        brand_text.addWidget(self.brand_subtitle)
        brand.addWidget(mark)
        brand.addLayout(brand_text, 1)
        layout.addLayout(brand)
        layout.addSpacing(28)

        self.navigation = QButtonGroup(self)
        self.navigation.setExclusive(True)
        self.nav_buttons: list[QPushButton] = []
        for index, text, icon in (
            (self.SCAN_PAGE, "OMR 스캔", "▣"),
            (self.GRADING_PAGE, "정답/채점", "✓"),
            (self.EXAM_PAGE, "시험 관리", "▤"),
            (self.SETTINGS_PAGE, "환경 설정", "⚙"),
        ):
            button = QPushButton(f"{icon}   {text}", sidebar)
            button.setProperty("baseText", f"{icon}   {text}")
            button.setObjectName("navButton")
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setAccessibleName(text)
            button.setAccessibleDescription(f"{text} 화면으로 이동")
            button.setProperty("pageIndex", index)
            button.clicked.connect(
                lambda checked=False, page_index=index: self.navigate_to(page_index)
            )
            self.navigation.addButton(button, index)
            self.nav_buttons.append(button)
            layout.addWidget(button)
        layout.addSpacing(18)
        self.credit_label = QLabel(
            f"프로그램 제작\n{AUTHOR_CREDIT}\nv{__version__}", sidebar
        )
        self.credit_label.setObjectName("sidebarCredit")
        self.credit_label.setContentsMargins(16, 0, 0, 0)
        self.credit_label.setAccessibleName("프로그램 제작자")
        layout.addWidget(self.credit_label)
        layout.addStretch(1)

        # Shown only when the update check found a newer release.
        self.update_banner = QFrame(sidebar)
        self.update_banner.setObjectName("updateBanner")
        self.update_banner.setAccessibleName("새 버전 안내")
        banner_layout = QVBoxLayout(self.update_banner)
        banner_layout.setContentsMargins(14, 12, 14, 12)
        banner_layout.setSpacing(8)
        self.update_label = QLabel(self.update_banner)
        self.update_label.setObjectName("updateLabel")
        self.update_label.setWordWrap(True)
        banner_buttons = QHBoxLayout()
        self.update_download_button = QPushButton("다운로드 페이지", self.update_banner)
        self.update_download_button.setObjectName("updateDownloadButton")
        self.update_skip_button = QPushButton("건너뛰기", self.update_banner)
        self.update_skip_button.setObjectName("updateSkipButton")
        self.update_skip_button.setToolTip("이 버전은 다시 알리지 않습니다.")
        banner_buttons.addWidget(self.update_download_button)
        banner_buttons.addWidget(self.update_skip_button)
        banner_layout.addWidget(self.update_label)
        banner_layout.addLayout(banner_buttons)
        self.update_download_button.clicked.connect(self.update_download_requested.emit)
        self.update_skip_button.clicked.connect(self.update_skip_requested.emit)
        self.update_banner.hide()
        layout.addWidget(self.update_banner)

        # Shown when the last full backup is old and some exam changed since.
        self.backup_banner = QFrame(sidebar)
        self.backup_banner.setObjectName("backupBanner")
        self.backup_banner.setAccessibleName("백업 알림")
        backup_layout = QVBoxLayout(self.backup_banner)
        backup_layout.setContentsMargins(14, 12, 14, 12)
        backup_layout.setSpacing(8)
        self.backup_label = QLabel(self.backup_banner)
        self.backup_label.setObjectName("backupLabel")
        self.backup_label.setWordWrap(True)
        backup_buttons = QHBoxLayout()
        self.backup_now_button = QPushButton("지금 백업", self.backup_banner)
        self.backup_now_button.setObjectName("backupNowButton")
        self.backup_later_button = QPushButton("나중에", self.backup_banner)
        self.backup_later_button.setObjectName("backupLaterButton")
        self.backup_later_button.setToolTip("다음에 프로그램을 켤 때 다시 알립니다.")
        backup_buttons.addWidget(self.backup_now_button)
        backup_buttons.addWidget(self.backup_later_button)
        backup_layout.addWidget(self.backup_label)
        backup_layout.addLayout(backup_buttons)
        self.backup_now_button.clicked.connect(self.backup_now_requested.emit)
        self.backup_later_button.clicked.connect(self.backup_banner.hide)
        self.backup_banner.hide()
        layout.addWidget(self.backup_banner)
        layout.addSpacing(8)

        self.session_card = QFrame(sidebar)
        self.session_card.setObjectName("sessionCard")
        self.session_card.setAccessibleName("현재 세션")
        card_layout = QVBoxLayout(self.session_card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        caption = QLabel("현재 세션", self.session_card)
        caption.setObjectName("sessionCaption")
        self.session_name_label = QLabel(self.session_card)
        self.session_name_label.setObjectName("sessionName")
        self.session_name_label.setWordWrap(True)
        self.session_name_label.setAccessibleName("현재 시험 세션")
        self.session_progress_label = QLabel("작업 대기 중", self.session_card)
        self.session_progress_label.setObjectName("sessionProgress")
        self.session_progress_label.setWordWrap(True)
        self.session_progress_label.setAccessibleName("현재 작업 진행 상태")
        card_layout.addWidget(caption)
        card_layout.addWidget(self.session_name_label)
        card_layout.addWidget(self.session_progress_label)
        layout.addWidget(self.session_card)
        return sidebar

    def _create_top_bar(self) -> QFrame:
        top_bar = QFrame(self)
        top_bar.setObjectName("topBar")
        top_bar.setFixedHeight(72)
        layout = QHBoxLayout(top_bar)
        layout.setContentsMargins(28, 0, 28, 0)
        self.page_title = QLabel("OMR 스캔", top_bar)
        self.page_title.setObjectName("pageTitle")
        self.page_title.setAccessibleName("현재 화면")
        layout.addWidget(self.page_title, 1)
        self.theme_button = QPushButton("테마", top_bar)
        self.theme_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.theme_button.setObjectName("themeButton")
        self.theme_button.setAccessibleName("화면 테마 전환")
        self.theme_button.clicked.connect(self.toggle_theme)
        self.help_button = QPushButton("?  도움말", top_bar)
        self.help_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.help_button.setObjectName("helpButton")
        self.help_button.setAccessibleName("도움말")
        self.help_button.clicked.connect(lambda: self.show_help())
        layout.addWidget(self.theme_button)
        layout.addWidget(self.help_button)
        return top_bar

    def _create_help_dialog(self) -> tuple[HelpDialog, QTextBrowser]:
        dialog = HelpDialog(self)
        self._help_html = help_html(__version__, AUTHOR_CREDIT)
        dialog.set_document(self._help_html, help_stylesheet(Theme.LIGHT))
        return dialog, dialog.browser

    def _set_tab_order(self) -> None:
        widgets = [*self.nav_buttons, self.theme_button, self.help_button, self.pages]
        for current, following in pairwise(widgets):
            self.setTabOrder(current, following)
        for widget in widgets:
            widget.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """Keep the primary navigation sequence deterministic across Qt platforms."""
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                widgets = [*self.nav_buttons, self.theme_button, self.help_button, self.pages]
                if isinstance(watched, QWidget) and watched in widgets:
                    backwards = event.key() == Qt.Key.Key_Backtab or bool(
                        event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                    )
                    offset = -1 if backwards else 1
                    reason = (
                        Qt.FocusReason.BacktabFocusReason
                        if backwards
                        else Qt.FocusReason.TabFocusReason
                    )
                    if watched is self.pages:
                        scroll_area = self.pages.currentWidget()
                        if isinstance(scroll_area, QScrollArea):
                            content = scroll_area.widget()
                            if isinstance(content, QWidget):
                                controls = content.findChildren(QWidget)
                                if backwards:
                                    controls.reverse()
                                for control in controls:
                                    if (
                                        control.isVisible()
                                        and control.isEnabled()
                                        and control.focusPolicy() != Qt.FocusPolicy.NoFocus
                                    ):
                                        control.setFocus(reason)
                                        return True
                    current_index = widgets.index(watched)
                    for distance in range(1, len(widgets) + 1):
                        candidate = widgets[(current_index + offset * distance) % len(widgets)]
                        if (
                            candidate.isEnabled()
                            and candidate.isVisible()
                            and candidate.focusPolicy() != Qt.FocusPolicy.NoFocus
                        ):
                            candidate.setFocus(reason)
                            return True
            if (
                isinstance(watched, QPushButton)
                and watched in [*self.nav_buttons, self.theme_button, self.help_button]
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            ):
                watched.click()
                return True
        return super().eventFilter(watched, event)

    def navigate_to(self, page_index: int) -> None:
        """Show an existing page instance; page input is deliberately never recreated."""
        if page_index < 0 or page_index >= self.pages.count():
            raise ValueError(f"Unknown page index: {page_index}")
        button = self.navigation.button(page_index)
        if button is not None and not button.isEnabled():
            self.set_status("이 작업은 OMR 스캔의 응답 결과를 만든 뒤 사용할 수 있습니다.")
            return
        if (
            self.pages.currentIndex() == self.EXAM_PAGE
            and self.exam_page.currentWidget() is self.detail_page
        ):
            self.detail_navigation_requested.emit(page_index)
            return
        if button is not None:
            button.setChecked(True)
        if button is not None and button.property("nextStep"):
            self.set_next_step(None)  # the user reached the suggested step
        self.pages.setCurrentIndex(page_index)

    def set_next_step(self, page_index: int | None) -> None:
        """Mark the sidebar entry the user should open next, or clear the mark."""
        for button in self.nav_buttons:
            marked = button.property("pageIndex") == page_index
            base = str(button.property("baseText"))
            button.setText(f"{base}   ◀ 다음" if marked else base)
            button.setProperty("nextStep", marked)
            button.style().unpolish(button)
            button.style().polish(button)

    def set_grading_available(self, available: bool) -> None:
        """Enable grading only after the scan workflow has produced responses."""
        button = self.navigation.button(self.GRADING_PAGE)
        if button is not None:
            button.setEnabled(available)
            button.setAccessibleDescription(
                "정답/채점 화면으로 이동" if available else "OMR 스캔 완료 후 사용할 수 있음"
            )
        if not available and self.pages.currentIndex() == self.GRADING_PAGE:
            self.navigate_to(self.SCAN_PAGE)

    def set_current_session(self, session_name: str) -> None:
        """Set the persistent session context from an immutable display value."""
        if not isinstance(session_name, str):
            raise TypeError("session_name must be a string")
        display_name = session_name.strip() or "진행 중인 세션이 없습니다"
        self.session_name_label.setText(display_name)
        self.session_name_label.setToolTip(display_name)
        self._full_session_name = display_name
        self._render_session_status()
        self.session_status_label.setToolTip(display_name)

    def _render_session_status(self) -> None:
        text = f"세션: {self._full_session_name}"
        width = max(80, self.session_status_label.maximumWidth() - 12)
        self.session_status_label.setText(
            self.session_status_label.fontMetrics().elidedText(
                text, Qt.TextElideMode.ElideRight, width
            )
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if hasattr(self, "session_status_label"):
            self._render_session_status()

    def set_session_progress(self, message: str) -> None:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message must be a non-empty string")
        self.session_progress_label.setText(message)
        self.session_progress_label.setToolTip(message)

    def set_diagnostic_log_path(self, path: str) -> None:
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a non-empty string")
        self.diagnostic_log_path = path

    def show_error_dialog(self, title: str, message: str) -> None:
        """Report a failed action in a dialog that cannot be missed."""
        box = QMessageBox(QMessageBox.Icon.Warning, title, message, parent=self)
        box.setObjectName("actionErrorDialog")
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.open()

    def show_info_dialog(self, title: str, message: str) -> None:
        """Report a finished action that has no file to open."""
        box = QMessageBox(QMessageBox.Icon.Information, title, message, parent=self)
        box.setObjectName("actionInfoDialog")
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.addButton("확인", QMessageBox.ButtonRole.AcceptRole)
        box.open()

    def show_result_dialog(
        self, title: str, message: str, path: str, open_text: str = "파일 열기"
    ) -> None:
        """Report a saved file or folder with a button that opens it."""
        box = QMessageBox(QMessageBox.Icon.Information, title, message, parent=self)
        box.setObjectName("actionResultDialog")
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        open_button = box.addButton(open_text, QMessageBox.ButtonRole.ActionRole)
        box.addButton("닫기", QMessageBox.ButtonRole.RejectRole)
        open_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
        box.open()

    def show_diagnostic(self, message: str) -> None:
        """Keep startup diagnostics visible without preventing help or navigation."""
        self.set_status(message, role="error")

    def set_write_authority(self, enabled: bool) -> None:
        """Receive the controller-owned, value-only write-authority state."""
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool")
        self._write_enabled = enabled
        self.scan_page.set_write_enabled(enabled)
        self.grading_page.set_write_enabled(enabled)
        self.dashboard_page.set_write_enabled(enabled)
        self.settings_page.set_write_enabled(enabled)
        self.detail_page.set_write_enabled(enabled)
        if enabled:
            self.set_status("시스템 준비 완료")
        else:
            self.set_status(
                "읽기 전용 모드: 저장 및 변경 작업을 사용할 수 없습니다.",
                role="error",
            )

    def request_write_authority(self, enabled: bool) -> None:
        """Request a controller-owned write-authority update using a bool value."""
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool")
        self.write_authority_requested.emit(enabled)

    def set_status(self, message: str, *, role: str | None = None) -> None:
        """Expose a status area for controllers without coupling to page internals."""
        self.status_label.setText(message)
        self.status_label.setProperty("role", role or "")
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    def show_update(self, version: str | None) -> None:
        """Show the newer release in the sidebar, or hide the notice with ``None``."""
        if version is None:
            self.update_banner.hide()
            return
        self.update_label.setText(
            f"새 버전 v{version}이 있습니다.\n다운로드 페이지에서 받아 새 폴더에 풀고,"
            " 환경 설정에서 이전 버전 자료를 가져오세요."
        )
        self.update_banner.show()

    def show_backup_reminder(self, text: str | None) -> None:
        """Show the backup reminder in the sidebar, or hide it with ``None``."""
        if text is None:
            self.backup_banner.hide()
            return
        self.backup_label.setText(
            f"{text}\n시험 자료는 이 PC에만 있습니다. 다른 드라이브나 USB에 전체 백업하세요."
        )
        self.backup_banner.show()

    def show_help(self, section: str | None = None) -> None:
        """Open the manual at ``section`` or at the chapter for the current screen."""
        if not isinstance(section, str):
            index = self.pages.currentIndex()
            section = PAGE_SECTIONS[index] if 0 <= index < len(PAGE_SECTIONS) else "exam"
        self.help_dialog.show()
        self.help_dialog.show_section(section)
        self.help_dialog.raise_()
        self.help_dialog.activateWindow()
        self.set_status("도움말 / 사용 설명서를 열었습니다.")

    def set_close_requires_controller(self, required: bool) -> None:
        """Record whether a close must wait for an active worker to finish."""
        if type(required) is not bool:
            raise TypeError("required must be bool")
        self._close_requires_controller = required
        if not required:
            self._close_requested = False

    def cancel_close_request(self) -> None:
        """Permit a later close attempt after the controller keeps this window open."""
        self._close_requested = False

    def allow_close(self) -> None:
        """Perform the controller-authorized final close exactly once."""
        if self._close_permitted:
            return
        self._close_permitted = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._close_permitted or not self._close_requires_controller:
            event.accept()
            return
        event.ignore()
        if not self._close_requested:
            self._close_requested = True
            self.close_requested.emit()
        if self._close_permitted:
            event.accept()

    def set_theme(self, theme: Theme | str) -> None:
        self._theme = Theme(theme)
        self._apply_current_theme()

    def toggle_theme(self) -> None:
        self.set_theme(Theme.DARK if self._theme is Theme.LIGHT else Theme.LIGHT)

    @property
    def theme(self) -> Theme:
        return self._theme

    @property
    def write_enabled(self) -> bool:
        return self._write_enabled

    def show_dashboard(self) -> None:
        """Return to the persisted exam-management dashboard."""
        self.exam_page.setCurrentWidget(self.dashboard_page)

    def confirm_large_scan(self, pages: int) -> bool:
        """Ask before a scan big enough to run short of memory; ``True`` means go on."""
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "스캔 장수가 많습니다",
            f"한 번에 {pages}장을 인식하려고 합니다. 200장이 넘으면 메모리가 부족해 느려지거나"
            " 멈출 수 있습니다.\n\nPDF를 나눠 따로 채점한 뒤 시험 관리에서 '합산 성적표'로 합칠 수"
            " 있습니다. 그래도 지금 인식할까요?",
            QMessageBox.StandardButton.NoButton,
            self,
        )
        box.setObjectName("largeScanDialog")
        proceed = box.addButton("계속", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        return clicked is proceed

    def confirm_detail_exit(self) -> str:
        """Ask the user to save, discard, or cancel an unsaved detail edit."""
        # The static QMessageBox helpers return plain ints in PySide6 6.11, so a
        # `choice is StandardButton.X` test never matches. Compare the clicked
        # button object instead; anything else, such as Escape, is a cancel.
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "저장되지 않은 수정사항",
            "수정사항을 저장하시겠습니까?",
            QMessageBox.StandardButton.NoButton,
            self,
        )
        box.setObjectName("unsavedDetailDialog")
        save = box.addButton("저장", QMessageBox.ButtonRole.AcceptRole)
        discard = box.addButton("저장하지 않고 나가기", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(save)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        if clicked is save:
            return "save"
        if clicked is discard:
            return "discard"
        return "cancel"

    def show_detail(self) -> None:
        """Show the persisted detail page without changing sidebar navigation."""
        self.exam_page.setCurrentWidget(self.detail_page)

    def _apply_current_theme(self) -> None:
        application = QApplication.instance()
        if isinstance(application, QApplication):
            apply_theme(application, self._theme)
        self.help_dialog.set_document(self._help_html, help_stylesheet(self._theme))
        self.theme_button.setText("밝은 테마" if self._theme is Theme.DARK else "어두운 테마")

    def _on_page_changed(self, page_index: int) -> None:
        button = self.navigation.button(page_index)
        if button is not None:
            button.setChecked(True)
        title = ("OMR 스캔", "정답/채점", "시험 관리", "환경 설정")[page_index]
        self.page_title.setText(title)
        self.set_status(f"현재 활성 화면: {title}")
        self.page_changed.emit(title)


__all__ = ["MainWindow"]
