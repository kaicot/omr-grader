"""개인별 결과지: which ranges or subjects to show, a note for the students, and where to save."""

from __future__ import annotations

import os
import re
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from omr_grader.domain.models import DashboardIndexEntry
from omr_grader.infrastructure.student_reports import StudentReportRequest
from omr_grader.ui.part_order import PartOrder

_MAX_TITLE = 60
_MAX_NOTE = 200
_PART_ENDING = re.compile(r"[\s_\-·(]*(?:p|part|파트|교시)?$", re.IGNORECASE)


def common_title(names: tuple[str, ...]) -> str:
    """The shared start of the part names ('졸업고사p1', '졸업고사p2' → '졸업고사'), or the first."""
    if len(names) == 1:
        return names[0]
    shared = _PART_ENDING.sub("", os.path.commonprefix(names)).strip()
    return shared if len(shared) >= 2 else names[0]


class StudentReportDialog(QDialog):
    """Collect a student-report request; the controller runs it.

    One exam gives reports by range of the course, several exams (parts) one report by subject.
    """

    # Emitted with the chosen path: which sample it is follows from ``combined``.
    sample_requested = Signal(str)

    def __init__(
        self, entries: tuple[DashboardIndexEntry, ...], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("studentReportDialog")
        self.setWindowTitle("개인별 결과지")
        self.setMinimumWidth(600)
        self.combined = len(entries) > 1
        self._config_path: str | None = None
        self.request: StudentReportRequest | None = None
        self.order = PartOrder(entries)

        root = QVBoxLayout(self)
        heading = QLabel(
            "고른 시험을 파트 순서대로 합쳐 학생마다 결과지 한 장을 만듭니다."
            if self.combined
            else "학생마다 결과지 한 장을 만듭니다."
        )
        root.addWidget(heading)
        promise = QLabel("결과지에는 문항 번호, 정답, 학생이 고른 답, 맞고 틀린 문항이 나오지 않습니다.")
        promise.setWordWrap(True)
        promise.setProperty("role", "muted")
        root.addWidget(promise)
        if self.combined:
            root.addWidget(self.order)

        root.addWidget(QLabel("결과지에 쓸 시험 이름"))
        self.title_edit = QLineEdit(
            common_title(tuple(entry.exam_name for entry in self.order.entries))[:_MAX_TITLE]
        )
        self.title_edit.setMaxLength(_MAX_TITLE)
        self.title_edit.setAccessibleName("결과지에 쓸 시험 이름")
        root.addWidget(self.title_edit)

        self.config_label = QLabel()
        self.config_label.setObjectName("studentReportConfigLabel")
        self.config_label.setWordWrap(True)
        root.addWidget(self.config_label)
        row = QHBoxLayout()
        self.config_button = QPushButton(
            "과목 구성 불러오기" if self.combined else "시험 범위 불러오기"
        )
        self.clear_button = QPushButton("지우기")
        self.sample_button = QPushButton("샘플 내려받기")
        row.addWidget(self.config_button)
        row.addWidget(self.clear_button)
        row.addStretch()
        row.addWidget(self.sample_button)
        root.addLayout(row)

        root.addWidget(QLabel("안내 문구 (선택): 모든 결과지 아래쪽에 적힙니다."))
        self.note_edit = QLineEdit()
        self.note_edit.setMaxLength(_MAX_NOTE)
        self.note_edit.setPlaceholderText("예: 객관식 문항만 반영한 결과입니다.")
        self.note_edit.setAccessibleName("안내 문구")
        root.addWidget(self.note_edit)

        self.one_file_button = QRadioButton("PDF 하나에 모두 담기 (한꺼번에 인쇄)")
        self.separate_button = QRadioButton("학생마다 PDF 하나씩 (따로 보내기)")
        self.one_file_button.setChecked(True)
        root.addWidget(self.one_file_button)
        root.addWidget(self.separate_button)

        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel_button = QPushButton("취소")
        self.create_button = QPushButton("결과지 만들기")
        self.create_button.setObjectName("primaryActionButton")
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.create_button)
        root.addLayout(actions)

        self.config_button.clicked.connect(self._pick_config)
        self.clear_button.clicked.connect(lambda: self.set_config_path(None))
        self.sample_button.clicked.connect(self._save_sample)
        self.cancel_button.clicked.connect(self.reject)
        self.create_button.clicked.connect(self._create)
        self.set_config_path(None)

    def set_config_path(self, path: str | None) -> None:
        self._config_path = path
        self.clear_button.setEnabled(path is not None)
        if path is not None:
            text = f"{'과목 구성' if self.combined else '시험 범위'}: {Path(path).name}"
        elif self.combined:
            text = "과목 구성 없음: 파트별 점수와 석차만 나옵니다. 과목별 결과와 합격 판정은 과목 구성 엑셀이 있어야 나옵니다."
        else:
            text = "시험 범위 없음: 점수와 반 평균만 나옵니다. 범위별 결과는 시험 범위 엑셀이 있어야 나옵니다."
        self.config_label.setText(text)

    def _pick_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "과목 구성 엑셀 선택" if self.combined else "시험 범위 엑셀 선택",
            "",
            "Excel 통합 문서 (*.xlsx)",
        )
        if path:
            self.set_config_path(path)

    def _save_sample(self) -> None:
        name = "과목구성_샘플.xlsx" if self.combined else "시험범위_샘플.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "샘플 저장", name, "Excel 통합 문서 (*.xlsx)")
        if path:
            self.sample_requested.emit(path)

    def default_filename(self) -> str:
        entries = self.order.entries
        return f"개인별결과지_{entries[0].display_folder if entries else '시험'}.pdf"

    def _create(self) -> None:
        separate = self.separate_button.isChecked()
        if separate:
            destination = QFileDialog.getExistingDirectory(self, "결과지 폴더를 만들 위치 선택")
        else:
            destination, _ = QFileDialog.getSaveFileName(
                self, "개인별 결과지 저장", self.default_filename(), "PDF 문서 (*.pdf)"
            )
            if destination and not destination.lower().endswith(".pdf"):
                destination += ".pdf"
        if not destination:
            return
        self.request = StudentReportRequest(
            self.order.session_ids,
            self._config_path,
            self.title_edit.text(),
            self.note_edit.text(),
            separate,
            destination,
        )
        self.accept()


__all__ = ["StudentReportDialog", "common_title"]
