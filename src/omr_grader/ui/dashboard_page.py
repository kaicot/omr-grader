"""Screen 3 dashboard: a passive UI over immutable index entries."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QModelIndex, Qt, Signal
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from omr_grader.domain.enums import SessionState
from omr_grader.domain.models import DashboardIndexEntry
from omr_grader.ui.dashboard_model import (
    COLUMN_AVERAGE,
    COLUMN_EXAM_NAME,
    COLUMN_GRADED_AT,
    COLUMN_HIGH_LOW,
    COLUMN_MANAGEMENT,
    COLUMN_PARTICIPANTS,
    COLUMN_SELECTION,
    COLUMN_STATUS,
    DashboardSelection,
    DashboardTableModel,
    graded_year,
)
from omr_grader.ui.trash_dialog import TrashDialog, TrashRequest

_DASHBOARD_ACTIONS = frozenset(
    {
        "detail",
        "delete",
        "backup",
        "restore",
        "trash",
        "trash_restore",
        "trash_delete",
        "grade",
        "open_book",
        "open_folder",
        "refresh",
        "combine",
        "report",
        "import_previous",
        "backup_all",
        "restore_all",
    }
)
_GLOBAL_DASHBOARD_ACTIONS = frozenset(
    {"restore", "trash", "refresh", "import_previous", "backup_all", "restore_all"}
)
# Actions that first ask the user for a file or a confirmation, so a running job is
# reported before that question instead of after it.
_ASKING_ACTIONS = frozenset({"delete", "backup", "restore"})
# Actions on the one exam of the current row.
_ROW_DASHBOARD_ACTIONS = frozenset({"detail", "grade", "open_book", "open_folder"})
_LOGGER = logging.getLogger("omr_grader.ui.dashboard")


def _validate_payload_json(payload_json: str | None) -> None:
    if payload_json is None:
        return
    if not isinstance(payload_json, str) or not payload_json:
        raise ValueError("payload_json must be a nonempty JSON object or None")
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as error:
        raise ValueError("payload_json must contain valid JSON") from error
    if not isinstance(payload, dict):
        raise ValueError("payload_json must contain a JSON object")


@dataclass(frozen=True, slots=True)
class DashboardRequest:
    """Frozen controller intent containing no Qt object or mutable payload."""

    action: str
    selection: DashboardSelection
    payload_json: str | None = None

    def __post_init__(self) -> None:
        if type(self.action) is not str:
            raise TypeError("action must be str")
        if self.action not in _DASHBOARD_ACTIONS:
            raise ValueError("unsupported dashboard action")
        if type(self.selection) is not DashboardSelection:
            raise TypeError("selection must be exactly DashboardSelection")
        _validate_payload_json(self.payload_json)


@dataclass(frozen=True, slots=True)
class DashboardGlobalRequest:
    """Frozen controller intent for a dashboard action without a selection."""

    action: str
    payload_json: str | None = None

    def __post_init__(self) -> None:
        if type(self.action) is not str:
            raise TypeError("action must be str")
        if self.action not in _GLOBAL_DASHBOARD_ACTIONS:
            raise ValueError("unsupported global dashboard action")
        _validate_payload_json(self.payload_json)


_ACTION_CELL_WIDTH = 200


def _summary(entries: tuple[DashboardIndexEntry, ...]) -> str:
    if not entries:
        return "저장된 시험이 없습니다."
    waiting = sum(
        entry.state in (SessionState.CREATED, SessionState.RECOGNIZED) for entry in entries
    )
    review = sum(entry.needs_review_count > 0 for entry in entries)
    return (
        f"시험 {len(entries)}개 · 채점 전 {waiting}개 · 확인 필요가 남은 시험 {review}개"
    )


class DashboardPage(QWidget):
    """Exam-management dashboard with controller-bound value-only signals."""

    request_emitted = Signal(object)
    # An action that asks first was refused because the controller has another job running.
    busy_blocked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dashboardPage")
        self._write_enabled = True
        self._busy = False
        # The controller's own view of "a job runs"; the page is only marked busy while shown.
        self._busy_probe: Callable[[], bool] | None = None
        self._loaded = False
        self._entry_count = 0
        self._import_available = False
        self._file_dialog: QFileDialog | None = None
        self._collision_dialog: QMessageBox | None = None
        self._error_dialog: QMessageBox | None = None
        self._pending_file_request: tuple[str, DashboardSelection | None] | None = None
        self._pending_collision_request: tuple[str, DashboardSelection, str] | None = None
        self._build_ui()
        self._refresh_state()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("dashboardScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setAccessibleName("시험 관리 대시보드 내용")
        content = QWidget()
        content.setObjectName("dashboardContent")
        content.setMinimumWidth(760)
        root = QVBoxLayout(content)
        root.setContentsMargins(32, 28, 32, 28)
        root.setSpacing(16)
        title = QLabel("시험 관리 대시보드")
        title.setObjectName("dashboardTitle")
        title.setProperty("role", "page-title")
        root.addWidget(title)
        self.summary_label = QLabel("저장된 시험이 없습니다.")
        self.summary_label.setObjectName("dashboardSummary")
        self.summary_label.setAccessibleName("시험 현황 요약")
        root.addWidget(self.summary_label)
        self.space_label = QLabel()
        self.space_label.setObjectName("dashboardSpaceWarning")
        self.space_label.setProperty("role", "warning")
        self.space_label.setWordWrap(True)
        self.space_label.hide()
        root.addWidget(self.space_label)
        toolbar = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("dashboardSearch")
        self.search_edit.setPlaceholderText("시험명 검색...")
        self.search_edit.setAccessibleName("시험명 검색")
        self.search_edit.textChanged.connect(self._apply_filters)
        toolbar.addWidget(self.search_edit, 2)
        self.year_combo = QComboBox()
        self.year_combo.setObjectName("dashboardYearFilter")
        self.year_combo.setAccessibleName("시험 연도 필터")
        self.year_combo.addItem("연도 전체", None)
        self.year_combo.currentIndexChanged.connect(self._apply_filters)
        toolbar.addWidget(self.year_combo)
        root.addLayout(toolbar)
        actions = QHBoxLayout()
        self.backup_button = self._button("백업하기", "dashboardBackupButton", "backup")
        self.backup_all_button = self._button("전체 백업", "dashboardBackupAllButton", "backup_all")
        self.backup_all_button.setToolTip(
            "모든 시험과 답안지 양식·설정을 한 폴더에 백업합니다. 다른 드라이브나 USB를 권장합니다."
        )
        self.restore_button = self._button("백업 복구하기", "dashboardRestoreButton", "restore")
        self.trash_button = self._button("휴지통 보기", "dashboardTrashButton", "trash")
        self.refresh_button = self._button("새로고침", "dashboardRefreshButton", "refresh")
        self.combine_button = self._button("합산 성적표", "dashboardCombineButton", "combine")
        self.combine_button.setToolTip("체크한 시험(파트) 둘 이상을 학번 기준으로 합칩니다.")
        self.report_button = self._button("개인별 결과지", "dashboardReportButton", "report")
        self.report_button.setToolTip(
            "체크한 시험의 학생별 결과지(PDF)를 만듭니다. 둘 이상 체크하면 파트를 합친 결과지입니다."
        )
        for button in (
            self.backup_button,
            self.backup_all_button,
            self.restore_button,
            self.trash_button,
            self.combine_button,
            self.report_button,
        ):
            actions.addWidget(button)
        actions.addStretch()
        actions.addWidget(self.refresh_button)
        root.addLayout(actions)
        # Only for a folder with no exams at all: an older install may hold the exams.
        self.empty_state = QFrame()
        self.empty_state.setObjectName("dashboardEmptyState")
        empty_layout = QHBoxLayout(self.empty_state)
        empty_layout.setContentsMargins(0, 0, 0, 0)
        empty_text = QLabel(
            "예전 버전을 쓰던 프로그램 폴더가 있으면 그 시험을 가져올 수 있습니다."
        )
        empty_text.setObjectName("dashboardEmptyText")
        empty_text.setWordWrap(True)
        empty_layout.addWidget(empty_text, 1)
        self.import_previous_button = self._button(
            "이전 버전 자료 가져오기", "dashboardImportPreviousButton", "import_previous"
        )
        empty_layout.addWidget(self.import_previous_button)
        root.addWidget(self.empty_state)
        table_frame = QFrame()
        table_frame.setObjectName("dashboardTableCard")
        table_layout = QVBoxLayout(table_frame)
        self.table = QTableView()
        self.table.setObjectName("dashboardTable")
        self.table.setAccessibleName("시험 채점 기록 목록")
        self.table.setModel(DashboardTableModel(self.table))
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.model.modelReset.connect(self._install_row_actions)
        self.model.dataChanged.connect(lambda *_: self._refresh_state())
        # Turning sorting on re-sorts by the header's indicator, which starts on column 0
        # (the check boxes); point it at the newest grading time first.
        self.table.horizontalHeader().setSortIndicator(
            COLUMN_GRADED_AT, Qt.SortOrder.DescendingOrder
        )
        self.table.setSortingEnabled(True)
        self.table.clicked.connect(self._toggle_clicked_row)
        self.table.doubleClicked.connect(self._open_detail)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._refresh_state())
        self.table.setMinimumHeight(300)
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(72)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(COLUMN_SELECTION, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COLUMN_EXAM_NAME, QHeaderView.ResizeMode.Stretch)
        for column in (
            COLUMN_STATUS,
            COLUMN_PARTICIPANTS,
            COLUMN_AVERAGE,
            COLUMN_HIGH_LOW,
        ):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COLUMN_MANAGEMENT, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(COLUMN_MANAGEMENT, _ACTION_CELL_WIDTH)
        header.resizeSection(COLUMN_GRADED_AT, 150)
        table_layout.addWidget(self.table)
        root.addWidget(table_frame)
        row_actions = QHBoxLayout()
        row_actions.addStretch()
        self.detail_button = self._button("상세 보기", "dashboardDetailButton", "detail")
        self.grade_button = self._button("채점하기", "dashboardGradeButton", "grade")
        self.open_book_button = self._button(
            "결과 엑셀 열기", "dashboardOpenBookButton", "open_book"
        )
        self.open_folder_button = self._button(
            "폴더 열기", "dashboardOpenFolderButton", "open_folder"
        )
        self.delete_button = self._button("삭제", "dashboardDeleteButton", "delete")
        for button in (
            self.detail_button,
            self.grade_button,
            self.open_book_button,
            self.open_folder_button,
            self.delete_button,
        ):
            row_actions.addWidget(button)
        root.addLayout(row_actions)
        root.addStretch()
        self.scroll_area.setWidget(content)
        outer.addWidget(self.scroll_area)

    def _button(self, text: str, name: str, action: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(name)
        button.setAccessibleName(text)
        button.clicked.connect(lambda: self._request(action))
        return button

    def _toggle_clicked_row(self, index: QModelIndex) -> None:
        if not index.isValid() or index.column() == COLUMN_MANAGEMENT:
            return
        if index.column() != 0:
            selection_index = self.model.index(index.row(), 0)
            checked = (
                self.model.data(selection_index, Qt.ItemDataRole.CheckStateRole)
                == Qt.CheckState.Checked
            )
            self.model.setData(
                selection_index,
                Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked,
                Qt.ItemDataRole.CheckStateRole,
            )
        self._refresh_state()

    def _install_row_actions(self) -> None:
        widths: list[int] = []
        for row in range(self.model.rowCount()):
            cell = QWidget(self.table)
            cell.setObjectName("dashboardActionCell")
            layout = QHBoxLayout(cell)
            layout.setContentsMargins(4, 2, 4, 2)
            layout.setSpacing(4)
            for text, name, action in (
                ("상세 보기", "dashboardDetailButton", "detail"),
                ("엑셀", "dashboardOpenBookButton", "open_book"),
                ("삭제", "dashboardDeleteButton", "delete"),
            ):
                button = QPushButton(text, cell)
                button.setObjectName(name)
                button.setAccessibleName(text)
                button.clicked.connect(
                    lambda _checked=False, action=action, row=row: self._request_row(
                        action, row
                    )
                )
                layout.addWidget(button)
            self.table.setIndexWidget(self.model.index(row, COLUMN_MANAGEMENT), cell)
            cell.ensurePolished()
            widths.append(cell.sizeHint().width())
        # A fixed width from the polished buttons: measuring the column while the page is
        # still hidden (just back from the detail page) squeezed the buttons.
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COLUMN_MANAGEMENT, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(COLUMN_MANAGEMENT, max(widths, default=_ACTION_CELL_WIDTH) + 8)

    def _request_row(self, action: str, row: int) -> None:
        if not 0 <= row < self.model.rowCount():
            return
        self.table.selectRow(row)
        self._request(action)

    @property
    def model(self) -> DashboardTableModel:
        model = self.table.model()
        if not isinstance(model, DashboardTableModel):
            raise RuntimeError("dashboard table model is unavailable")
        return model

    def set_entries(self, entries: tuple[DashboardIndexEntry, ...]) -> None:
        current_entry = self._current_entry()
        selected_id = current_entry.session_id if current_entry is not None else None
        self.model.set_entries(entries)
        self._loaded = True
        self._entry_count = len(entries)
        years = sorted(
            {year for entry in entries if (year := graded_year(entry)) is not None},
            reverse=True,
        )
        self.summary_label.setText(_summary(entries))
        current = self.year_combo.currentData()
        self.year_combo.blockSignals(True)
        self.year_combo.clear()
        self.year_combo.addItem("연도 전체", None)
        for year in years:
            self.year_combo.addItem(f"{year}년", year)
        index = self.year_combo.findData(current)
        self.year_combo.setCurrentIndex(max(index, 0))
        self.year_combo.blockSignals(False)
        self._restore_current_id(selected_id)
        self._refresh_state()

    def set_write_enabled(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise TypeError("enabled must be bool")
        self._write_enabled = enabled
        self._refresh_state()

    def set_busy(self, busy: bool) -> None:
        if type(busy) is not bool:
            raise TypeError("busy must be bool")
        self._busy = busy
        self._refresh_state()

    def set_busy_probe(self, probe: Callable[[], bool] | None) -> None:
        """Let the controller say whether a job runs, for questions asked before an action."""
        self._busy_probe = probe

    def set_import_available(self, available: bool) -> None:
        """Offer importing an older install while the list is empty."""
        if type(available) is not bool:
            raise TypeError("available must be bool")
        self._import_available = available
        self._refresh_state()

    def _apply_filters(self) -> None:
        self.model.set_filters(self.search_edit.text(), self.year_combo.currentData(), None)
        self._refresh_state()

    def _current_entry(self) -> DashboardIndexEntry | None:
        return self.model.entry_at(self.table.currentIndex().row())

    def _restore_current_id(self, session_id: str | None) -> None:
        if session_id is None:
            return
        for row in range(self.model.rowCount()):
            entry = self.model.entry_at(row)
            if entry is not None and entry.session_id == session_id:
                self.table.selectRow(row)
                break

    def _selection(self) -> DashboardSelection | None:
        checked = self.model.selection()
        if checked is not None:
            return checked
        entry = self._current_entry()
        if entry is None:
            return None
        return DashboardSelection((entry.session_id,), (entry.revision,))

    def _request(self, action: str) -> None:
        if action not in _DASHBOARD_ACTIONS:
            raise ValueError("unsupported dashboard action")
        if self._busy or (
            action in _ASKING_ACTIONS | {"import_previous", "restore_all"} and not self._write_enabled
        ):
            return
        if action in _ASKING_ACTIONS and self._busy_probe is not None and self._busy_probe():
            self.busy_blocked.emit()
            return
        if action == "restore":
            choice = self._ask_restore_kind()
            if choice == "file":
                self._open_file_dialog(action, None)
            elif choice == "folder":
                self.request_emitted.emit(DashboardGlobalRequest("restore_all"))
            return
        if action in _GLOBAL_DASHBOARD_ACTIONS:
            self.request_emitted.emit(DashboardGlobalRequest(action))
            return
        selection = self._selection()
        if action in _ROW_DASHBOARD_ACTIONS:
            entry = self._current_entry()
            if entry is None:
                return
            selection = DashboardSelection((entry.session_id,), (entry.revision,))
        if action == "delete":
            entry = self._current_entry()
            if (
                entry is None
                or QMessageBox.question(
                    self,
                    "삭제 확인",
                    f"'{entry.exam_name}' 시험을 휴지통으로 이동하시겠습니까?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            selection = DashboardSelection((entry.session_id,), (entry.revision,))
        if selection is None:
            return
        if action == "backup" and len(selection.session_ids) != 1:
            return
        if action == "combine" and len(selection.session_ids) < 2:
            return
        if action == "backup":
            self._open_file_dialog(action, selection)
            return
        self.request_emitted.emit(DashboardRequest(action, selection))

    def _ask_restore_kind(self) -> str | None:
        """'file' for one .omrbak, 'folder' for a whole 전체 백업 folder, None to cancel."""
        box = QMessageBox(self)
        box.setWindowTitle("백업 복구하기")
        box.setText("무엇을 복구할까요?")
        box.setInformativeText(
            "전체 백업 폴더를 고르면 그 안의 모든 시험을 복구합니다. 이미 있는 시험은 건너뜁니다."
        )
        one = box.addButton("백업 파일 하나", QMessageBox.ButtonRole.AcceptRole)
        everything = box.addButton("전체 백업 폴더", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        return "file" if clicked is one else "folder" if clicked is everything else None

    def set_space_warning(self, text: str | None) -> None:
        """Warn that the program's drive is nearly full, or hide the warning with None."""
        self.space_label.setText(text or "")
        self.space_label.setVisible(bool(text))

    def _open_file_dialog(
        self, action: str, selection: DashboardSelection | None
    ) -> None:
        if (
            action not in {"backup", "restore"}
            or self._file_dialog is not None
            or self._collision_dialog is not None
        ):
            return
        opened = False
        try:
            dialog = QFileDialog(self)
            dialog.setWindowModality(Qt.WindowModality.WindowModal)
            if action == "restore":
                dialog.setWindowTitle("백업 파일 선택")
                dialog.setNameFilter("OMR 백업 (*.omrbak)")
                dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
                dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
            else:
                dialog.setWindowTitle("백업 파일 저장")
                dialog.setNameFilter("OMR 백업 (*.omrbak)")
                dialog.setDefaultSuffix("omrbak")
                dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
                dialog.setFileMode(QFileDialog.FileMode.AnyFile)
                dialog.setOption(QFileDialog.Option.DontConfirmOverwrite, True)
            self._file_dialog = dialog
            self._pending_file_request = (action, selection)
            dialog.fileSelected.connect(self._file_selected)
            dialog.rejected.connect(self._file_dialog_rejected)
            dialog.finished.connect(self._file_dialog_finished)
            self._refresh_state()
            dialog.open()
            opened = True
        except Exception:
            _LOGGER.exception("dashboard_file_dialog_open_failed action=%s", action)
            self._show_file_dialog_error("파일 선택 창을 열지 못했습니다.")
        finally:
            if not opened:
                self._clear_file_dialog()

    def _file_selected(self, path: str) -> None:
        pending = self._pending_file_request
        try:
            if pending is None or not isinstance(path, str) or not path.strip():
                _LOGGER.info("dashboard_file_dialog_empty_selection")
                return
            action, selection = pending
        except Exception:
            _LOGGER.exception("dashboard_file_selection_failed")
            self._show_file_dialog_error("선택한 파일을 처리하지 못했습니다.")
            return
        finally:
            self._clear_file_dialog()
        try:
            if action == "restore":
                payload_json = json.dumps({"path": path}, ensure_ascii=False, sort_keys=True)
                self.request_emitted.emit(DashboardGlobalRequest(action, payload_json))
                return
            if selection is None:
                _LOGGER.error("dashboard_file_selection_missing_selection action=%s", action)
                return
            self._open_collision_dialog(action, selection, path)
        except Exception:
            _LOGGER.exception("dashboard_file_request_emit_failed action=%s", action)
            self._show_file_dialog_error("파일 작업을 시작하지 못했습니다.")

    def _file_dialog_rejected(self) -> None:
        _LOGGER.info("dashboard_file_dialog_cancelled")
        self._clear_file_dialog()

    def _file_dialog_finished(self, result: int) -> None:
        if self._file_dialog is None:
            return
        if result != QDialog.DialogCode.Accepted:
            _LOGGER.info("dashboard_file_dialog_closed result=%s", result)
        self._clear_file_dialog()

    def _clear_file_dialog(self) -> None:
        dialog = self._file_dialog
        self._file_dialog = None
        self._pending_file_request = None
        if dialog is not None:
            dialog.deleteLater()
        self._refresh_state()

    def _open_collision_dialog(
        self, action: str, selection: DashboardSelection, path: str
    ) -> None:
        opened = False
        try:
            dialog = QMessageBox(self)
            dialog.setWindowModality(Qt.WindowModality.WindowModal)
            dialog.setIcon(QMessageBox.Icon.Question)
            dialog.setWindowTitle("파일 충돌")
            dialog.setText("같은 이름의 파일이 있으면 바꾸시겠습니까?")
            dialog.setStandardButtons(
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel
            )
            dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
            self._collision_dialog = dialog
            self._pending_collision_request = (action, selection, path)
            dialog.finished.connect(self._collision_dialog_finished)
            self._refresh_state()
            dialog.open()
            opened = True
        except Exception:
            _LOGGER.exception("dashboard_collision_dialog_open_failed action=%s", action)
            self._show_file_dialog_error("파일 충돌 확인 창을 열지 못했습니다.")
        finally:
            if not opened:
                self._clear_collision_dialog()

    def _collision_dialog_finished(self, result: int) -> None:
        pending = self._pending_collision_request
        try:
            button = QMessageBox.StandardButton(result)
            if pending is None or button in {
                QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.NoButton,
            }:
                _LOGGER.info("dashboard_collision_dialog_cancelled")
                return
            action, selection, path = pending
            if not path:
                _LOGGER.info("dashboard_collision_dialog_empty_path")
                return
            collision = "replace" if button == QMessageBox.StandardButton.Yes else "error"
            payload_json = json.dumps(
                {"collision": collision, "path": path},
                ensure_ascii=False,
                sort_keys=True,
            )
            self.request_emitted.emit(DashboardRequest(action, selection, payload_json))
        except Exception:
            _LOGGER.exception("dashboard_collision_result_failed")
            self._show_file_dialog_error("파일 작업을 시작하지 못했습니다.")
        finally:
            self._clear_collision_dialog()

    def _clear_collision_dialog(self) -> None:
        dialog = self._collision_dialog
        self._collision_dialog = None
        self._pending_collision_request = None
        if dialog is not None:
            dialog.deleteLater()
        self._refresh_state()

    def _show_file_dialog_error(self, message: str) -> None:
        previous = self._error_dialog
        if previous is not None:
            previous.deleteLater()
        dialog = QMessageBox(self)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle("파일 선택 오류")
        dialog.setText(message)
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        self._error_dialog = dialog
        dialog.finished.connect(lambda _result, current=dialog: self._clear_error_dialog(current))
        dialog.open()

    def _clear_error_dialog(self, dialog: QMessageBox) -> None:
        if self._error_dialog is dialog:
            self._error_dialog = None
        dialog.deleteLater()

    def _open_detail(self, index: QModelIndex) -> None:
        if not self._busy:
            self._request("detail")

    def showEvent(self, event: QShowEvent) -> None:
        """Read the list again whenever the page is opened; files may have changed."""
        super().showEvent(event)
        if not self._busy:
            self.request_emitted.emit(DashboardGlobalRequest("refresh"))

    def _refresh_state(self) -> None:
        dialog_pending = self._file_dialog is not None or self._collision_dialog is not None
        available = not self._busy and not dialog_pending
        writable = self._write_enabled and available
        one = self._current_entry() is not None
        selection = self._selection()
        selected_count = 0 if selection is None else len(selection.session_ids)
        self.detail_button.setEnabled(available and one)
        current = self._current_entry()
        self.grade_button.setEnabled(
            writable and current is not None and current.state is not SessionState.FINALIZED
        )
        self.open_book_button.setEnabled(available and one)
        self.open_folder_button.setEnabled(available and one)
        self.refresh_button.setEnabled(available)
        checked = self.model.selection()
        self.combine_button.setEnabled(
            available and checked is not None and len(checked.session_ids) >= 2
        )
        self.report_button.setEnabled(available and checked is not None)
        self.delete_button.setEnabled(writable and one)
        self.backup_button.setEnabled(writable and selected_count == 1)
        # A full backup only reads the exams, so a read-only install can make one too.
        self.backup_all_button.setEnabled(available)
        self.restore_button.setEnabled(writable)
        self.trash_button.setEnabled(available)
        # Empty means no exam at all: a search or year filter that hides every row is not.
        self.empty_state.setVisible(
            self._loaded and self._entry_count == 0 and self._import_available
        )
        self.import_previous_button.setEnabled(writable)

    def create_trash_dialog(self, entries: tuple[DashboardIndexEntry, ...]) -> TrashDialog:
        dialog = TrashDialog(self)
        dialog.set_entries(entries)
        dialog.set_write_enabled(self._write_enabled)
        dialog.set_busy(self._busy)
        dialog.request_emitted.connect(self._forward_trash)
        return dialog

    def _forward_trash(self, request: TrashRequest) -> None:
        if not isinstance(request, TrashRequest):
            raise TypeError("request must be TrashRequest")
        if self._busy or not self._write_enabled:
            return
        # The dialog says restore / permanent_delete / empty; emptying deletes them all.
        action = "trash_restore" if request.action == "restore" else "trash_delete"
        wrapped = DashboardRequest(
            action, DashboardSelection(request.session_ids, request.revisions)
        )
        self.request_emitted.emit(wrapped)


__all__ = ["DashboardGlobalRequest", "DashboardPage", "DashboardRequest"]
