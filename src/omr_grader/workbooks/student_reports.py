"""The values of the printed student reports (개인별 결과지), without drawing them.

Exams are used again, so nothing here carries a question number, an answer key, a student's own
answers or O/X: a report is built from sums per range or subject only.  Scores, ranks and verdicts
come from the same functions as the score books, so a report cannot disagree with the Excel files.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from omr_grader.workbooks.combined_score_book import (
    CombinedRow,
    PartScores,
    PartStudent,
    collect_rows,
    minimum_score,
    reaches,
    subject_maximum,
    validate_parts,
    whole_points,
)
from omr_grader.workbooks.range_config import RangeConfig
from omr_grader.workbooks.subject_config import (
    PassCriteria,
    Subject,
    SubjectConfig,
    SubjectRange,
)

_HUNDRED = Decimal(100)
_FOCUS_AREAS = 2

UNREAD = "학번을 읽지 못한 답안지"
OFF_ROSTER = "명단에 없는 학번의 답안지"
SHARED = "학번이 겹치는 답안지"
NEEDS_CHECK = "확인할 답이 남은 답안지"
ABSENT = "답안지가 없는 학생(미응시)"
INCOMPLETE = "확인 필요가 남은 학생"


@dataclass(frozen=True, slots=True)
class AreaResult:
    """One range, subject or part of one student.  ``average`` is the class mean in points."""

    name: str
    part: str
    earned: Decimal
    maximum: Decimal
    average: Decimal
    # None when no per-subject criterion applies.
    passed: bool | None = None


@dataclass(frozen=True, slots=True)
class StudentReport:
    student_id: str
    name: str
    total: Decimal
    # Only combined reports show a rank.
    rank: int | None
    passed: bool | None
    # False when the total criterion exists and is not reached.
    total_reached: bool
    areas: tuple[AreaResult, ...]
    parts: tuple[AreaResult, ...] = ()
    focus: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ReportSet:
    """Everything the painter needs.  ``area_word`` is 범위, 과목 or 파트."""

    title: str
    area_word: str
    maximum: Decimal
    average: Decimal
    students: int
    reports: tuple[StudentReport, ...]
    # Points of every question when they are all worth the same; then points can be shown as
    # the number of correct questions.
    unit: Decimal | None
    criteria: PassCriteria = PassCriteria()  # noqa: RUF009 - frozen, so one shared default is safe
    minimum_total: Decimal | None = None
    skipped: tuple[tuple[str, int], ...] = ()
    # Asked questions that no range covers (the ranges then do not add up to the score).
    uncovered: int = 0


def percent(earned: Decimal, maximum: Decimal) -> Decimal | None:
    return None if maximum <= 0 else earned * _HUNDRED / maximum


def percent_text(
    earned: Decimal, maximum: Decimal, digits: int = 0, criterion: Decimal | None = None
) -> str:
    """``earned / maximum`` in percent, never rounded up onto a criterion it does not reach."""
    value = percent(earned, maximum)
    if value is None:
        return "-"
    step = Decimal(1).scaleb(-digits)
    shown = value.quantize(step, rounding=ROUND_HALF_UP)
    if criterion is not None and value < criterion <= shown:
        step = min(step, Decimal("0.1"))
        shown = value.quantize(step, rounding=ROUND_DOWN)
    return f"{shown}%"


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, Decimal(0)) / len(values) if values else Decimal(0)


def _unit(parts: Sequence[PartScores]) -> Decimal | None:
    points = {item for part in parts for item in part.question_points if item}
    return points.pop() if len(points) == 1 else None


def _uncovered(ranges: Sequence[Subject], parts: Sequence[PartScores]) -> int:
    covered = {
        (item.part, question)
        for area in ranges
        for item in area.ranges
        for question in range(item.first, item.last + 1)
    }
    return sum(
        bool(points) and (number, question) not in covered
        for number, part in enumerate(parts, 1)
        for question, points in enumerate(part.question_points, 1)
    )


def empty_areas(ranges: Sequence[Subject], parts: Sequence[PartScores]) -> tuple[str, ...]:
    """Names of ranges without a single question that counts: most likely a wrong number."""
    return tuple(area.name for area in ranges if subject_maximum(area, parts) <= 0)


def _earned(area: Subject, students: Sequence[PartStudent]) -> Decimal:
    return sum(
        (
            value
            for item in area.ranges
            for value in students[item.part - 1].earned[item.first - 1 : item.last]
            if value is not None
        ),
        Decimal(0),
    )


def _focus(
    areas: Sequence[AreaResult], texts: dict[str, str]
) -> tuple[tuple[str, str], ...]:
    """The teacher's advice for the weakest ranges, leaving out ranges without a mistake."""
    weak = sorted(
        (area for area in areas if area.earned < area.maximum),
        key=lambda area: area.earned / area.maximum,
    )
    return tuple(
        (area.name, texts[area.name]) for area in weak[:_FOCUS_AREAS] if area.name in texts
    )


def build_range_reports(
    part: PartScores, config: RangeConfig | None, title: str
) -> ReportSet:
    """Reports of one exam, by range of the course.  The class average is the one the score book
    shows: every sheet with a score counts, also one that gets no report."""
    ranges = config.ranges if config is not None else ()
    validate_parts((part,), SubjectConfig(ranges) if ranges else None)
    texts = dict(config.focus) if config is not None else {}
    scored = [row for row in part.rows if row.total is not None]
    maxima = [subject_maximum(area, (part,)) for area in ranges]
    averages = [_mean([_earned(area, (row,)) for row in scored]) for area in ranges]
    uses = Counter(row.readable_id for row in part.rows)
    skipped: Counter[str] = Counter()
    reports: list[StudentReport] = []
    for row in part.rows:
        student_id = row.readable_id
        if student_id is None:
            skipped[UNREAD] += 1
        elif uses[student_id] > 1:
            skipped[SHARED] += 1
        elif not row.owner_known:
            skipped[OFF_ROSTER] += 1
        elif row.total is None:
            skipped[NEEDS_CHECK] += 1
        else:
            areas = tuple(
                AreaResult(area.name, "", _earned(area, (row,)), maximum, average)
                for area, maximum, average in zip(ranges, maxima, averages, strict=True)
            )
            reports.append(
                StudentReport(
                    student_id, row.name, row.total, None, None, True, areas, (),
                    _focus(areas, texts),
                )
            )
    absent = len({student_id for student_id, _ in part.roster} - set(uses))
    if absent:
        skipped[ABSENT] = absent
    return ReportSet(
        title,
        "범위",
        part.maximum,
        _mean([row.total for row in scored if row.total is not None]),
        len(scored),
        tuple(reports),
        _unit((part,)),
        skipped=tuple(skipped.items()),
        uncovered=_uncovered(ranges, (part,)) if ranges else 0,
    )


def build_combined_reports(
    parts: Sequence[PartScores], config: SubjectConfig | None, title: str
) -> ReportSet:
    """Reports of an exam in several parts, by subject (by part without a subject workbook),
    for the students the 합산 성적표 gives a total, with its rank and verdict."""
    validate_parts(parts, config)
    rows, unread = collect_rows(parts, config)
    complete = [row for row in rows if row.complete]
    criteria = config.criteria if config is not None else PassCriteria()
    maximum = sum((part.maximum for part in parts), Decimal(0))
    part_averages = [
        _mean([row.part_totals[index] or Decimal(0) for row in complete])
        for index in range(len(parts))
    ]
    subjects = config.subjects if config is not None else ()
    maxima = [subject_maximum(subject, parts) for subject in subjects]
    averages = [
        _mean([row.subject_points[index] or Decimal(0) for row in complete])
        for index in range(len(subjects))
    ]
    skipped: Counter[str] = Counter()
    reports: list[StudentReport] = []
    for row in rows:
        if row.absent:
            skipped[ABSENT] += 1
        elif not row.complete:
            skipped[INCOMPLETE] += 1
        elif not row.owner_known:
            skipped[OFF_ROSTER] += 1
        else:
            by_part = tuple(
                AreaResult(part.label, "", earned or Decimal(0), part.maximum, average)
                for part, earned, average in zip(
                    parts, row.part_totals, part_averages, strict=True
                )
            )
            by_subject = _subject_results(row, subjects, maxima, averages, criteria, parts)
            reports.append(
                StudentReport(
                    row.student_id,
                    row.name,
                    row.total or Decimal(0),
                    row.rank,
                    row.passed,
                    criteria.total_percent is None
                    or reaches(row.total or Decimal(0), maximum, criteria.total_percent),
                    by_subject or by_part,
                    by_part if by_subject else (),
                )
            )
    if unread:
        skipped[UNREAD] = len(unread)
    everything = Subject(
        "", tuple(SubjectRange(number, 1, 100) for number in range(1, len(parts) + 1))
    )
    return ReportSet(
        title,
        "과목" if subjects else "파트",
        maximum,
        _mean([row.total for row in complete if row.total is not None]),
        len(complete),
        tuple(reports),
        None,
        criteria,
        None
        if criteria.total_percent is None
        else minimum_score(maximum, criteria.total_percent, whole_points(everything, parts)),
        tuple(skipped.items()),
        _uncovered(subjects, parts) if subjects else 0,
    )


def _subject_results(
    row: CombinedRow,
    subjects: Sequence[Subject],
    maxima: Sequence[Decimal],
    averages: Sequence[Decimal],
    criteria: PassCriteria,
    parts: Sequence[PartScores],
) -> tuple[AreaResult, ...]:
    cut = criteria.per_subject_percent
    return tuple(
        AreaResult(
            subject.name,
            " · ".join(dict.fromkeys(parts[item.part - 1].label for item in subject.ranges)),
            earned or Decimal(0),
            maximum,
            average,
            None if cut is None else reaches(earned or Decimal(0), maximum, cut),
        )
        for subject, earned, maximum, average in zip(
            subjects, row.subject_points, maxima, averages, strict=True
        )
    )


__all__ = [
    "AreaResult",
    "ReportSet",
    "StudentReport",
    "build_combined_reports",
    "build_range_reports",
    "empty_areas",
    "percent",
    "percent_text",
]
