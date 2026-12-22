"""Whole-exam statistics for the 시험 요약 sheet: spread, reliability and score distribution."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import sqrt

# Fewer students than this say nothing about reliability (the same floor as 변별도).
MIN_RELIABILITY_STUDENTS = 10
KR20 = "KR-20"
ALPHA = "크론바흐 알파"


@dataclass(frozen=True, slots=True)
class ExamStatistics:
    """``bands[n]`` counts the students from ``n * 10``% of the maximum up to the next band; full
    marks belong to the last one.  ``reliability`` is None when ``reliability_note`` says why."""

    scored: int
    median: float | None
    deviation: float | None
    reliability: float | None
    reliability_name: str
    reliability_note: str
    bands: tuple[int, ...]


def exam_statistics(
    totals: Sequence[Decimal],
    maximum: Decimal,
    item_points: Sequence[Decimal],
    item_scores: Sequence[Sequence[Decimal]],
) -> ExamStatistics:
    """Statistics of the scored students.

    ``item_points`` holds the points of the questions that can tell students apart (asked, worth
    points, not given to everyone) and ``item_scores[student]`` what each student got for them.
    """
    if len(totals) != len(item_scores):
        raise ValueError("every scored student needs item scores")
    if any(len(row) != len(item_points) for row in item_scores):
        raise ValueError("every student needs one score per question")
    name = KR20 if len(set(item_points)) <= 1 else ALPHA
    reliability, note = _reliability(item_scores, len(item_points))
    bands = [0] * 10
    if maximum > 0:
        for total in totals:
            bands[min(9, int(total * 10 / maximum))] += 1
    return ExamStatistics(
        len(totals),
        _median(totals),
        sqrt(_variance(totals)) if totals else None,
        reliability,
        name,
        note,
        tuple(bands),
    )


def _median(values: Sequence[Decimal]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return float((ordered[middle - 1] + ordered[middle]) / 2)


def _variance(values: Sequence[Decimal]) -> Fraction:
    """Population variance: the class itself, not a sample of a larger one."""
    exact = [Fraction(value) for value in values]
    mean = sum(exact, Fraction(0)) / len(exact)
    return sum(((value - mean) ** 2 for value in exact), Fraction(0)) / len(exact)


def _reliability(
    item_scores: Sequence[Sequence[Decimal]], items: int
) -> tuple[float | None, str]:
    """Cronbach's alpha, which is KR-20 when every question is worth the same."""
    if len(item_scores) < MIN_RELIABILITY_STUDENTS:
        return None, f"점수가 있는 학생이 {MIN_RELIABILITY_STUDENTS}명 미만이라 계산하지 않음"
    if items < 2:
        return None, "문항이 2개 미만이라 계산하지 않음"
    total = _variance([sum(row, Decimal(0)) for row in item_scores])
    if total == 0:
        return None, "모두 같은 점수라 계산할 수 없음"
    parts = sum((_variance(column) for column in zip(*item_scores, strict=True)), Fraction(0))
    return float(Fraction(items, items - 1) * (1 - parts / total)), ""


__all__ = ["ALPHA", "KR20", "MIN_RELIABILITY_STUDENTS", "ExamStatistics", "exam_statistics"]
