"""The 시험 요약 sheet: one page about the exam as a whole.

The bars are text, not an Excel chart: a workbook with a chart part is refused by '응답 엑셀로
시작', and this book has to stay usable for that.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from omr_grader.domain.exam_statistics import ExamStatistics

SUMMARY_SHEET_NAME = "시험 요약"
_WIDTHS = (24, 12, 62)
_BAR_CELLS = 40
_HEAD_FILL = PatternFill(fill_type="solid", start_color="FFD9D9D9", end_color="FFD9D9D9")
_HEAD_FONT = Font(name="Calibri", size=11, bold=True)
_NOTE_FONT = Font(name="Calibri", size=10, color="FF555555")
_BAR_FONT = Font(name="Calibri", size=11, color="FF4472C4")
# 정답률 bands of the questions, in percent: from, up to but not including.
_RATE_BANDS = ((0, 30), (30, 50), (50, 70), (70, 90), (90, 101))


@dataclass(frozen=True, slots=True)
class ItemFinding:
    """One asked question: its correct rate and why 문항 분석 marks it, if it does."""

    question: int
    rate: float | None
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SummaryInput:
    sheets: int
    absent: int
    # Sheets that may still belong to one of the absent students.
    unresolved: int
    has_roster: bool
    needs_check: int
    failed_pages: int
    maximum: Decimal
    average: Decimal | None
    highest: Decimal | None
    lowest: Decimal | None
    statistics: ExamStatistics
    items: tuple[ItemFinding, ...]


def write_summary_sheet(workbook: Workbook, index: int, data: SummaryInput) -> None:
    sheet = workbook.create_sheet(SUMMARY_SHEET_NAME, index)
    started = False

    def head(title: str, note: str = "") -> None:
        nonlocal started
        if started:
            sheet.append([])
        started = True
        sheet.append([title, None, note or None])
        for cell in sheet[sheet.max_row]:
            cell.fill = _HEAD_FILL
            cell.font = _HEAD_FONT
        sheet.cell(sheet.max_row, 3).font = _NOTE_FONT

    def line(label: str, value: object, note: str = "", number_format: str = "General") -> None:
        sheet.append([label, value, note or None])
        sheet.cell(sheet.max_row, 2).number_format = number_format
        sheet.cell(sheet.max_row, 3).font = _NOTE_FONT

    def bar(label: str, count: int, largest: int) -> None:
        cells = min(_BAR_CELLS, largest)
        length = 0 if not count else max(1, round(count * cells / largest))
        sheet.append([label, count, "█" * length or None])
        sheet.cell(sheet.max_row, 3).font = _BAR_FONT

    statistics = data.statistics
    head("인원")
    line("답안지 수", data.sheets)
    if data.has_roster:
        line(
            "미응시",
            data.absent,
            f"누구 것인지 확인 안 된 답안지가 {data.unresolved}장 있어 바뀔 수 있음"
            if data.absent and data.unresolved
            else "",
        )
    line("점수가 있는 학생", statistics.scored, "아래 점수 통계는 이 학생들로 계산함")
    if data.needs_check:
        line("확인 필요가 남은 학생", data.needs_check, "답을 확인하기 전이라 점수가 없음")
    if data.failed_pages:
        line("인식 실패", data.failed_pages, "읽지 못한 쪽 수")

    head("점수")
    line("만점", data.maximum)
    line("평균", None if data.average is None else float(data.average), "", "0.0")
    line("중앙값", statistics.median, "", "0.0")
    line("표준편차", statistics.deviation, "응시자 전체 기준(STDEV.P)", "0.0")
    line("최고", data.highest)
    line("최저", data.lowest)
    line(
        f"신뢰도({statistics.reliability_name})",
        statistics.reliability,
        statistics.reliability_note
        or "1에 가까울수록 점수가 일관됨. 쉬운 시험처럼 점수 차이가 작으면 문제가 없어도 낮게 나옴",
        "0.00",
    )

    head("점수 분포", "만점에 대한 비율")
    largest = max(statistics.bands, default=0)
    for band in range(9, -1, -1):
        label = f"{band * 10}% 이상 {band * 10 + 10}% 미만" if band < 9 else "90% 이상"
        bar(label, statistics.bands[band], largest)

    # A question given to everyone has no rate of its own to compare.
    rates = [item.rate for item in data.items if item.rate is not None]
    counts = [sum(low <= rate < high for rate in rates) for low, high in _RATE_BANDS]
    head("정답률별 문항 수", "'전원' 정답 처리한 문항은 제외")
    for (low, high), count in reversed(tuple(zip(_RATE_BANDS, counts, strict=True))):
        label = f"{low}% 이상" if high > 100 else f"{low}% 이상 {high}% 미만" if low else "30% 미만"
        bar(label, count, max(counts, default=0))

    head("살펴볼 문항", "정답이 잘못되었거나 문항이 애매하지 않은지 확인")
    found = [item for item in data.items if item.reasons]
    for item in found:
        line(f"{item.question}번", item.rate, " · ".join(item.reasons), '0.0"%"')
    if not found:
        line("없음", None)
    for column, width in zip("ABC", _WIDTHS, strict=True):
        sheet.column_dimensions[column].width = width


__all__ = ["SUMMARY_SHEET_NAME", "ItemFinding", "SummaryInput", "write_summary_sheet"]
