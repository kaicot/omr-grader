"""The parts of a split exam in order, with buttons to move them."""

from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QListWidget, QPushButton, QVBoxLayout, QWidget

from omr_grader.domain.models import DashboardIndexEntry


class PartOrder(QWidget):
    def __init__(
        self, entries: tuple[DashboardIndexEntry, ...], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        # Parts start in exam-name order, which puts p1 before p2.
        self.entries = tuple(sorted(entries, key=lambda entry: entry.exam_name))
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.part_list = QListWidget()
        self.part_list.setObjectName("combinedPartList")
        self.part_list.setAccessibleName("합칠 시험과 파트 순서")
        root.addWidget(self.part_list)
        order = QHBoxLayout()
        self.up_button = QPushButton("위로")
        self.down_button = QPushButton("아래로")
        order.addWidget(self.up_button)
        order.addWidget(self.down_button)
        order.addStretch()
        root.addLayout(order)
        self.up_button.clicked.connect(lambda: self._move(-1))
        self.down_button.clicked.connect(lambda: self._move(1))
        self.part_list.currentRowChanged.connect(lambda _: self._refresh())
        self._fill()

    @property
    def session_ids(self) -> tuple[str, ...]:
        return tuple(entry.session_id for entry in self.entries)

    def _fill(self, current: int = 0) -> None:
        self.part_list.clear()
        for number, entry in enumerate(self.entries, 1):
            self.part_list.addItem(
                f"파트{number}   {entry.display_folder}   ({entry.participant_count}명)"
            )
        if self.entries:
            self.part_list.setCurrentRow(current)
        self._refresh()

    def _move(self, step: int) -> None:
        row = self.part_list.currentRow()
        target = row + step
        if not 0 <= row < len(self.entries) or not 0 <= target < len(self.entries):
            return
        entries = list(self.entries)
        entries[row], entries[target] = entries[target], entries[row]
        self.entries = tuple(entries)
        self._fill(target)

    def _refresh(self) -> None:
        row = self.part_list.currentRow()
        self.up_button.setEnabled(row > 0)
        self.down_button.setEnabled(0 <= row < len(self.entries) - 1)


__all__ = ["PartOrder"]
