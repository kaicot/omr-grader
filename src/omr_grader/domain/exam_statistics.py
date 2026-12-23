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


# How to read 변별도, for the workbook and the help alike.  Groups of 27%: Kelley (1939); bands: Ebel
# (1965), rules of thumb from experience.
DISCRIMINATION_MEANING = (
    "총점 상위 27% 학생의 정답률 - 하위 27% 학생의 정답률. -1에서 1 사이이며, 클수록 잘한 학생과 못한"
    " 학생을 잘 가름"
)
DISCRIMINATION_BANDS = (
    ("0.40 이상", "아주 좋은 문항"),
    ("0.30 ~ 0.39", "좋은 편"),
    ("0.20 ~ 0.29", "쓸 수 있지만 손볼 여지가 있음"),
    ("0.01 ~ 0.19", "고치거나 뺄지 검토"),
    ("0 이하", "못한 학생이 같거나 더 많이 맞힘. 정답 오류나 애매한 문항인지 먼저 확인"),
)
DISCRIMINATION_CAUTIONS = (
    "아주 쉽거나 아주 어려운 문항은 낮게 나오므로 정답률과 함께 볼 것",
    "인원이 적으면 한 명 차이로 크게 바뀜 (24명이면 상위·하위가 6명씩이라 한 명에 0.17)",
    "확인 필요가 남은 학생은 빼고 계산하며, 점수가 있는 학생이 10명 미만이면 비움",
)
DISCRIMINATION_SOURCE = "상위·하위 27%는 Kelley(1939), 구간은 Ebel(1965). 경험에서 나온 어림 기준임"


__all__ = [
    "ALPHA",
    "DISCRIMINATION_BANDS",
    "DISCRIMINATION_CAUTIONS",
    "DISCRIMINATION_MEANING",
    "DISCRIMINATION_SOURCE",
    "KR20",
    "MIN_RELIABILITY_STUDENTS",
    "ExamStatistics",
    "exam_statistics",
]
