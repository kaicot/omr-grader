"""Choose the roster of an earlier exam for a new scan."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from omr_grader.infrastructure.roster_history import RosterChoice
from omr_grader.ui.dashboard_model import timestamp_text

_COLUMNS = ("시험", "학생 수", "스캔한 날", "같은 명단을 쓴 시험")


class RosterHistoryDialog(QDialog):
    """Value-only list; accepting reports the choice and reads nothing itself."""

    def __init__(self, choices: Sequence[RosterChoice], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._choices = tuple(choices)
        self.setObjectName("rosterHistoryDialog")
        self.setWindowTitle("이전 시험의 명단")
        self.setAccessibleName("이전 시험의 명단")
        self.setMinimumSize(620, 320)
        self.resize(720, 400)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)
        self.summary_label = QLabel(
            "내용이 같은 명단은 가장 최근 시험 하나로 보여 줍니다. 시험을 지우면 여기서도 사라집니다."
            if self._choices
            else "명단을 넣고 스캔한 시험이 아직 없습니다. 명단 엑셀을 골라 주세요."
        )
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)
        self.table = QTableWidget(len(self._choices), len(_COLUMNS))
        self.table.setObjectName("rosterHistoryTable")
        self.table.setAccessibleName("이전 시험의 명단 목록")
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in ((1, 90), (2, 160), (3, 150)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(column, width)
        for row, choice in enumerate(self._choices):
            texts = (
                choice.exam_name,
                f"{choice.students}명",
                timestamp_text(choice.created_at),
                f"{choice.exams}개",
            )
            for column, text in enumerate(texts):
                item = QTableWidgetItem(text)
                if column:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, column, item)
        root.addWidget(self.table, 1)
        actions = QHBoxLayout()
        actions.addStretch()
        self.accept_button = QPushButton("이 명단 사용")
        self.accept_button.setObjectName("primaryActionButton")
        self.accept_button.setDefault(True)
        self.cancel_button = QPushButton("취소")
        self.cancel_button.setObjectName("rosterHistoryCancelButton")
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.accept_button)
        root.addLayout(actions)
        self.accept_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        self.table.itemDoubleClicked.connect(lambda _item: self.accept())
        self.table.itemSelectionChanged.connect(self._refresh)
        if self._choices:
            self.table.selectRow(0)
        self._refresh()

    def _refresh(self) -> None:
        self.accept_button.setEnabled(self.selected() is not None)

    def selected(self) -> RosterChoice | None:
        rows = self.table.selectionModel().selectedRows()
        return self._choices[rows[0].row()] if rows else None


__all__ = ["RosterHistoryDialog"]
