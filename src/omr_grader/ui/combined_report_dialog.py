"""Combined score report: order the parts, optionally pick a subject workbook, choose where to save."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from omr_grader.domain.models import DashboardIndexEntry
from omr_grader.ui.part_order import PartOrder


@dataclass(frozen=True, slots=True)
class CombinedReportChoice:
    """What the user chose: parts in order, an optional subject workbook, the output file."""

    session_ids: tuple[str, ...]
    subject_config_path: str | None
    destination: str


class CombinedReportDialog(QDialog):
    """Collect a combined-report request; the controller runs it."""

    sample_requested = Signal(str)

    def __init__(
        self, entries: tuple[DashboardIndexEntry, ...], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("combinedReportDialog")
        self.setWindowTitle("합산 성적표")
        self.setMinimumWidth(560)
        self._subject_path: str | None = None
        self.choice: CombinedReportChoice | None = None

        root = QVBoxLayout(self)
        title = QLabel("고른 시험을 파트 순서대로 합칩니다.")
        title.setObjectName("combinedReportTitle")
        root.addWidget(title)
        self.order = PartOrder(entries)
        self.part_list = self.order.part_list
        self.up_button, self.down_button = self.order.up_button, self.order.down_button
        root.addWidget(self.order)

        subject_title = QLabel(
            "과목 구성 (선택): 여러 과목을 따로 집계하거나 합격을 판정할 때만 불러옵니다."
        )
        subject_title.setWordWrap(True)
        root.addWidget(subject_title)
        self.subject_label = QLabel("과목 구성 없음: 파트별 점수, 총점, 통합 석차만 만듭니다.")
        self.subject_label.setObjectName("combinedSubjectLabel")
        self.subject_label.setWordWrap(True)
        root.addWidget(self.subject_label)
        subject_row = QHBoxLayout()
        self.subject_button = QPushButton("과목 구성 불러오기")
        self.subject_clear_button = QPushButton("지우기")
        self.sample_button = QPushButton("샘플 내려받기")
        subject_row.addWidget(self.subject_button)
        subject_row.addWidget(self.subject_clear_button)
        subject_row.addStretch()
        subject_row.addWidget(self.sample_button)
        root.addLayout(subject_row)

        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel_button = QPushButton("취소")
        self.create_button = QPushButton("합산 성적표 만들기")
        self.create_button.setObjectName("primaryActionButton")
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.create_button)
        root.addLayout(actions)

        self.subject_button.clicked.connect(self._pick_subject)
        self.subject_clear_button.clicked.connect(lambda: self.set_subject_path(None))
        self.sample_button.clicked.connect(self._save_sample)
        self.cancel_button.clicked.connect(self.reject)
        self.create_button.clicked.connect(self._create)
        self._refresh()

    @property
    def ordered_entries(self) -> tuple[DashboardIndexEntry, ...]:
        return self.order.entries

    def set_subject_path(self, path: str | None) -> None:
        self._subject_path = path
        self.subject_label.setText(
            "과목 구성 없음: 파트별 점수, 총점, 통합 석차만 만듭니다."
            if path is None
            else f"과목 구성: {Path(path).name}"
        )
        self._refresh()

    def _refresh(self) -> None:
        self.subject_clear_button.setEnabled(self._subject_path is not None)
        self.create_button.setEnabled(len(self.ordered_entries) >= 2)

    def _pick_subject(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "과목 구성 엑셀 선택", "", "Excel 통합 문서 (*.xlsx)"
        )
        if path:
            self.set_subject_path(path)

    def _save_sample(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "과목 구성 샘플 저장", "과목구성_샘플.xlsx", "Excel 통합 문서 (*.xlsx)"
        )
        if path:
            self.sample_requested.emit(path)

    def default_filename(self) -> str:
        first = self.ordered_entries[0].display_folder if self.ordered_entries else "시험"
        return f"합산성적표_{first}.xlsx"

    def _create(self) -> None:
        if len(self.ordered_entries) < 2:
            return
        destination, _ = QFileDialog.getSaveFileName(
            self, "합산 성적표 저장", self.default_filename(), "Excel 통합 문서 (*.xlsx)"
        )
        if not destination:
            return
        if not destination.lower().endswith(".xlsx"):
            destination += ".xlsx"
        self.choice = CombinedReportChoice(
            self.order.session_ids,
            self._subject_path,
            destination,
        )
        self.accept()


__all__ = ["CombinedReportChoice", "CombinedReportDialog"]
