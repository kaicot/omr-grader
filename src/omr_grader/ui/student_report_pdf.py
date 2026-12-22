"""Draw student reports (개인별 결과지) as A4 PDF pages, in grays for black-and-white printing."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QMarginsF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QPageLayout,
    QPageSize,
    QPainter,
    QPainterPath,
    QPdfWriter,
)

from omr_grader.workbooks.student_reports import (
    AreaResult,
    ReportSet,
    StudentReport,
    percent,
    percent_text,
)

_DPI = 300
_MM = _DPI / 25.4
_FONT = "Malgun Gothic"
_INK, _SUB, _LINE = "#191919", "#5f5f5f", "#c4c4c4"
_TRACK, _WASH, _HEAD, _MISS = "#dcdcdc", "#f3f3f3", "#e4e4e4", "#ebebeb"
_LEFT, _WIDTH, _TOP, _BOTTOM = 16.0, 178.0, 16.0, 279.0
_ROW = 9.5


def _number(value: Decimal, digits: int | None = None) -> str:
    """Points as people write them: 12, 12.5; ``digits`` rounds a mean."""
    if digits is not None:
        value = value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
        return format(value, "f")
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class _Canvas:
    """Millimetre drawing on the current page; ``y`` is where the next block starts."""

    def __init__(self, painter: QPainter, writer: QPdfWriter) -> None:
        self._painter, self._writer = painter, writer
        self.y = _TOP

    def new_page(self) -> None:
        self._writer.newPage()
        self.y = _TOP

    def _font(self, size: float, bold: bool) -> QFont:
        font = QFont(_FONT)
        font.setPointSizeF(size)
        font.setBold(bold)
        return font

    def height(self, width: float, value: str, size: float, bold: bool = False) -> float:
        """How tall ``value`` is when it wraps inside ``width``."""
        metrics = QFontMetricsF(self._font(size, bold), self._writer)
        flags = int(Qt.TextFlag.TextWordWrap)
        return metrics.boundingRect(QRectF(0, 0, width * _MM, 1e6), flags, value).height() / _MM

    def text(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        value: str,
        size: float = 10,
        color: str = _INK,
        bold: bool = False,
        align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft,
        wrap: bool = False,
    ) -> None:
        """One line that shrinks a little and then ends in …, or wrapped text from the top."""
        font = self._font(size, bold)
        if wrap:
            flags = int(align | Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap)
        else:
            flags = int(align | Qt.AlignmentFlag.AlignVCenter) | int(Qt.TextFlag.TextSingleLine)
            room = width * _MM
            metrics = QFontMetricsF(font, self._writer)
            needed = metrics.horizontalAdvance(value)
            if needed > room:
                font = self._font(max(size * 0.72, size * room / needed), bold)
                metrics = QFontMetricsF(font, self._writer)
                value = metrics.elidedText(value, Qt.TextElideMode.ElideRight, room)
        self._painter.setFont(font)
        self._painter.setPen(QColor(color))
        self._painter.drawText(
            QRectF(x * _MM, y * _MM, width * _MM, height * _MM), flags, value
        )

    def box(self, x: float, y: float, width: float, height: float, color: str) -> None:
        self._painter.fillRect(
            QRectF(x * _MM, y * _MM, width * _MM, height * _MM), QColor(color)
        )

    def rule(self, y: float, color: str = _LINE, thickness: float = 0.2) -> None:
        self.box(_LEFT, y, _WIDTH, thickness, color)

    def meter(self, x: float, y: float, width: float, share: float, cut: float | None) -> None:
        for length, color in ((width, _TRACK), (width * min(1.0, share), _INK)):
            if length <= 0:
                continue
            path = QPainterPath()
            radius = min(1.5, length / 2) * _MM
            path.addRoundedRect(
                QRectF(x * _MM, y * _MM, length * _MM, 3 * _MM), radius, radius
            )
            self._painter.fillPath(path, QColor(color))
        if cut is not None:
            mark = x + width * cut
            self.box(mark - 0.6, y - 1.4, 1.2, 5.8, "#ffffff")
            self.box(mark - 0.25, y - 1.4, 0.5, 5.8, _INK)


_RIGHT = Qt.AlignmentFlag.AlignRight


class _Report:
    """The blocks of one student's report, top to bottom, going on to a new page when full."""

    def __init__(
        self, canvas: _Canvas, data: ReportSet, report: StudentReport, issued: str, note: str
    ) -> None:
        self._canvas, self._data, self._report = canvas, data, report
        self._issued, self._note = issued, note

    def draw(self) -> None:
        self._header()
        self._tiles()
        if self._report.areas:
            self._table()
            self._highlights()
        if self._report.focus:
            self._focus()
        self._closing()
        self._footer()

    def _area_title(self) -> str:
        return "시험 범위" if self._data.area_word == "범위" else self._data.area_word

    def _room(self, height: float) -> None:
        if self._canvas.y + height > _BOTTOM:
            self._footer()
            self._canvas.new_page()
            self._header(continued=True)

    def _header(self, continued: bool = False) -> None:
        canvas, report = self._canvas, self._report
        canvas.rule(canvas.y, _INK, 0.7)
        top = canvas.y + 2.5
        canvas.text(_LEFT, top, 128, 9, self._data.title, 17, bold=True)
        kind = f"{self._area_title()}별 결과 안내" if self._report.areas else "시험 결과 안내"
        more = "  ·  이어서" if continued else ""
        canvas.text(_LEFT, top + 9, 128, 6, f"{kind}  ·  {self._issued}{more}", 9.5, _SUB)
        canvas.text(146, top, 48, 9, report.name or report.student_id, 15, bold=True, align=_RIGHT)
        if report.name:
            canvas.text(146, top + 9, 48, 6, report.student_id, 9.5, _SUB, align=_RIGHT)
        canvas.y += 22

    def _tiles(self) -> None:
        data, report = self._data, self._report
        maximum = _number(data.maximum)
        average = _number(data.average, 1)
        mean = (
            "전체 평균" if data.area_word != "범위" else "반 평균",
            f"{average} / {maximum}",
            f"{percent_text(data.average, data.maximum, 1)}  ·  {data.students}명",
        )
        own = f"{_number(report.total)} / {maximum}"
        share = percent_text(report.total, data.maximum, 1, data.criteria.total_percent)
        if report.rank is None:
            mine, others = percent(report.total, data.maximum), percent(data.average, data.maximum)
            tenth = Decimal("0.1")
            # From the two numbers as printed, so the page adds up.
            gap = (
                "-"
                if mine is None or others is None
                else f"{mine.quantize(tenth, ROUND_HALF_UP) - others.quantize(tenth, ROUND_HALF_UP):+}%p"
            )
            tiles = [("내 점수", own, share), mean, ("반 평균과의 차이", gap, "만점 대비 비율의 차이")]
        else:
            criterion = data.criteria.total_percent
            rule = (
                f"  ·  기준 {_number(data.minimum_total)}점"
                if criterion is not None and data.minimum_total is not None
                else ""
            )
            tiles = [
                ("총점", own, share + rule),
                ("석차", f"{report.rank}등", f"{data.students}명 중"),
                mean,
            ]
            if report.passed is not None:
                tiles.insert(0, ("판정", "합격" if report.passed else "불합격", self._verdict()))
        canvas = self._canvas
        gap_mm = 4.0
        width = (_WIDTH - gap_mm * (len(tiles) - 1)) / len(tiles)
        for index, (label, value, small) in enumerate(tiles):
            x = _LEFT + index * (width + gap_mm)
            canvas.box(x, canvas.y, width, 25, _WASH)
            canvas.box(x, canvas.y, 1.1, 25, _INK if index == 0 else _SUB)
            canvas.text(x + 4, canvas.y + 2.5, width - 5, 5.5, label, 9, _SUB)
            canvas.text(x + 4, canvas.y + 8.5, width - 5, 9, value, 15.5, bold=True)
            canvas.text(x + 4, canvas.y + 18, width - 5, 5, small, 8.5, _SUB)
        canvas.y += 31

    def _verdict(self) -> str:
        failed = sum(area.passed is False for area in self._report.areas)
        reasons = ([] if self._report.total_reached else ["총점 미달"]) + (
            [f"{failed}과목 미달"] if failed else []
        )
        if reasons:
            return " · ".join(reasons)
        per_subject = self._data.criteria.per_subject_percent is not None
        return "모든 과목 통과" if per_subject else "총점 기준 통과"

    def _table(self) -> None:
        canvas, data, report = self._canvas, self._data, self._report
        cut = data.criteria.per_subject_percent if report.passed is not None else None
        judged = cut is not None
        with_part = any(area.part for area in report.areas)
        rate = "정답률" if data.unit is not None else "득점률"
        self._room(18 + _ROW)
        canvas.text(_LEFT, canvas.y, 78, 7, f"{self._area_title()}별 결과", 12.5, bold=True)
        if cut is not None:
            canvas.text(
                94, canvas.y, 100, 7, f"막대의 세로선 = 합격 기준 {_number(cut)}%", 9, _SUB,
                align=_RIGHT,
            )
        canvas.y += 9
        name_width = 48.0 if with_part else 62.0
        bar = 88.0 if with_part else 82.0
        points = 23.0 if judged else 35.0

        def headings() -> None:
            canvas.box(_LEFT, canvas.y, _WIDTH, 8, _HEAD)
            cells = [
                (19.0, name_width, self._area_title(), None),
                (bar, 36.0, rate, None),
                (126.0, 14.0, "나", _RIGHT),
                (141.0, 14.0, "평균", _RIGHT),
                (156.0, points, "맞힌 문항" if data.unit is not None else "점수", _RIGHT),
            ]
            if with_part:
                cells.append((68.0, 19.0, "파트", None))
            if judged:
                cells.append((180.0, 12.0, "기준", _RIGHT))
            for x, width, label, align in cells:
                canvas.text(
                    x, canvas.y, width, 8, label, 9, _SUB, True,
                    align or Qt.AlignmentFlag.AlignLeft,
                )
            canvas.y += 8

        headings()
        for area in report.areas:
            if canvas.y + _ROW > _BOTTOM:
                self._room(_ROW)
                headings()
            y = canvas.y
            if area.passed is False:
                canvas.box(_LEFT, y, _WIDTH, _ROW, _MISS)
            share = percent(area.earned, area.maximum)
            canvas.text(19, y, name_width, _ROW, area.name, 10, bold=True)
            if with_part:
                canvas.text(68, y, 19, _ROW, area.part, 8.5, _SUB)
            canvas.meter(
                bar, y + 3.2, 36, 0.0 if share is None else float(share) / 100,
                None if cut is None else float(cut) / 100,
            )
            canvas.text(
                126, y, 14, _ROW, percent_text(area.earned, area.maximum, 0, cut), 10, bold=True,
                align=_RIGHT,
            )
            canvas.text(
                141, y, 14, _ROW, percent_text(area.average, area.maximum), 10, _SUB, align=_RIGHT
            )
            canvas.text(156, y, points, _ROW, self._points(area), 9.5, align=_RIGHT)
            if judged:
                canvas.text(
                    180, y, 12, _ROW, "미달" if area.passed is False else "통과", 9.5,
                    bold=area.passed is False, align=_RIGHT,
                )
            canvas.y += _ROW
            canvas.rule(canvas.y)
        if report.parts:
            subtotal = "      ".join(
                f"{part.name} 소계  {_number(part.earned)} / {_number(part.maximum)}"
                f"  ({percent_text(part.earned, part.maximum)})"
                for part in report.parts
            )
            self._room(8)
            canvas.text(_LEFT, canvas.y + 1.5, _WIDTH, 6, subtotal, 9, _SUB)
            canvas.y += 7
        canvas.y += 6

    def _points(self, area: AreaResult) -> str:
        unit = self._data.unit or Decimal(1)
        return f"{_number(area.earned / unit)} / {_number(area.maximum / unit)}"

    def _highlights(self) -> None:
        """Which areas went best and which to review first, straight from the percentages."""
        word = self._data.area_word
        areas = [area for area in self._report.areas if area.maximum > 0]
        shares = [area.earned / area.maximum for area in areas]
        if len(areas) < 2:
            return
        best = [a for a, share in zip(areas, shares, strict=True) if share == max(shares)]
        worst = [a for a, share in zip(areas, shares, strict=True) if share == min(shares)]
        failed = [area for area in areas if area.passed is False]
        if max(shares) == min(shares):
            left = f"모든 {word}의 결과가 같습니다."
        else:
            left = self._listed(best)
        if failed:
            right_title, right = f"기준에 못 미친 {word}", self._listed(failed)
        elif max(shares) == min(shares):
            right_title, right = f"먼저 복습할 {word}", "따로 낮은 곳이 없습니다."
        else:
            right_title, right = f"먼저 복습할 {word}", self._listed(worst)
        canvas = self._canvas
        width = (_WIDTH - 5) / 2
        tall = 14 + max(canvas.height(width - 8, text, 9.5) for text in (left, right))
        self._room(tall)
        for index, (title, text) in enumerate(
            ((f"상대적으로 높은 {word}", left), (right_title, right))
        ):
            x = _LEFT + index * (width + 5)
            canvas.box(x, canvas.y, width, tall, _WASH)
            canvas.box(x, canvas.y, 1.1, tall, _INK if index == 0 else _SUB)
            canvas.text(x + 4, canvas.y + 3, width - 6, 6, title, 10.5, bold=True)
            canvas.text(x + 4, canvas.y + 10.5, width - 8, tall - 10.5, text, 9.5, wrap=True)
        canvas.y += tall + 6

    def _listed(self, areas: Sequence[AreaResult]) -> str:
        cut = self._data.criteria.per_subject_percent
        return " · ".join(
            # No line break between a name and its percentage.
            f"{area.name} {percent_text(area.earned, area.maximum, 0, cut)}".replace(" ", "\u00a0")
            for area in areas
        )

    def _focus(self) -> None:
        canvas = self._canvas
        lines = [f"{name}:  {text}" for name, text in self._report.focus]
        heights = [canvas.height(_WIDTH - 8, line, 9.5) + 2.5 for line in lines]
        self._room(9 + sum(heights))
        canvas.text(_LEFT, canvas.y, 100, 7, "다음 복습 초점", 12.5, bold=True)
        canvas.y += 9
        for line, tall in zip(lines, heights, strict=True):
            canvas.text(_LEFT + 2, canvas.y, 4, tall, "•", 9.5, wrap=True)
            canvas.text(_LEFT + 6, canvas.y, _WIDTH - 8, tall, line, 9.5, wrap=True)
            canvas.y += tall
        canvas.y += 3

    def _closing(self) -> None:
        data, word = self._data, self._data.area_word
        sentences = []
        if self._report.passed is not None:
            rules = []
            if data.criteria.per_subject_percent is not None:
                rules.append(f"모든 과목이 각각 {_number(data.criteria.per_subject_percent)}% 이상")
            if data.criteria.total_percent is not None:
                rules.append(f"총점 {_number(data.criteria.total_percent)}% 이상")
            sentences.append(f"합격 기준: {', '.join(rules)}.")
        if len(self._report.areas) > 1:
            rate = "정답률" if data.unit is not None else "득점률"
            sentences.append(f"{word}마다 문항 수가 달라 {rate}로 비교했습니다.")
        if word == "범위":
            sentences.append(
                "이 결과는 이번 시험에서 다룬 내용에 대한 점검이며, 전체 학습 수준을 단정하지 않습니다."
            )
        text = "\n".join(part for part in (" ".join(sentences), self._note) if part)
        if not text:
            return
        canvas = self._canvas
        tall = canvas.height(_WIDTH - 10, text, 9.5) + 7
        self._room(tall)
        canvas.box(_LEFT, canvas.y, _WIDTH, tall, _WASH)
        canvas.text(_LEFT + 5, canvas.y + 3.5, _WIDTH - 10, tall, text, 9.5, wrap=True)
        canvas.y += tall

    def _footer(self) -> None:
        canvas = self._canvas
        canvas.rule(281)
        canvas.text(
            _LEFT, 282, _WIDTH, 6, "문항 내용과 정답은 공개하지 않습니다.", 8, _SUB
        )


def render_reports(
    data: ReportSet, reports: Sequence[StudentReport], issued: str, note: str = ""
) -> bytes:
    """One PDF with the given students, each starting on a new page.  Safe off the GUI thread."""
    if not reports:
        raise ValueError("a PDF needs at least one report")
    payload = QByteArray()
    buffer = QBuffer(payload)
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError("cannot open the PDF buffer")
    writer = QPdfWriter(buffer)
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageMargins(QMarginsF(0, 0, 0, 0), QPageLayout.Unit.Millimeter)
    writer.setResolution(_DPI)
    writer.setTitle("개인별 결과지")
    writer.setCreator("OMR Grader")
    painter = QPainter()
    if not painter.begin(writer):
        raise OSError("cannot start the PDF")
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        canvas = _Canvas(painter, writer)
        for index, report in enumerate(reports):
            if index:
                canvas.new_page()
            _Report(canvas, data, report, issued, note).draw()
    finally:
        painter.end()
    del painter, writer
    buffer.close()
    return bytes(payload.data())


__all__ = ["render_reports"]
