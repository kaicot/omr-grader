"""4.11.0: reliability, spread and distribution of a whole exam."""

from decimal import Decimal as D

import pytest

from omr_grader.domain.exam_statistics import ALPHA, KR20, exam_statistics


def _students(rows, points=None):
    points = points or [D(1)] * len(rows[0])
    scores = [[p * v for p, v in zip(points, row, strict=True)] for row in rows]
    return exam_statistics([sum(row, D(0)) for row in scores], sum(points, D(0)), points, scores)


def test_kr20_matches_a_worked_example():
    # Guttman staircase: student n answers the first n of 9 questions right.
    rows = [[int(question < n) for question in range(9)] for n in range(10)]
    # p = 9/10 .. 1/10: sum(pq) = 1.65; variance of 0..9 = 8.25; 9/8 * (1 - 1.65/8.25) = 0.9
    result = _students(rows)
    assert result.reliability == pytest.approx(0.9)
    assert (result.reliability_name, result.reliability_note) == (KR20, "")
    assert (result.median, result.deviation) == (4.5, pytest.approx(8.25**0.5))


def test_different_points_are_called_alpha_and_equal_points_do_not_change_it():
    rows = [[int(question < n) for question in range(9)] for n in range(10)]
    doubled = _students(rows, [D(2)] * 9)
    assert (doubled.reliability, doubled.reliability_name) == (pytest.approx(0.9), KR20)
    assert _students(rows, [D(1)] * 8 + [D(2)]).reliability_name == ALPHA


@pytest.mark.parametrize(
    ("rows", "words"),
    [
        ([[1, 0]] * 9, "10명 미만"),
        ([[1]] * 5 + [[0]] * 5, "2개 미만"),
        ([[1, 0]] * 12, "모두 같은 점수"),
        ([[1, 1]] * 12, "모두 같은 점수"),
    ],
)
def test_reliability_is_left_out_with_the_reason(rows, words):
    result = _students(rows)
    assert result.reliability is None and words in result.reliability_note


def test_bands_put_full_marks_in_the_last_one_and_nobody_is_lost():
    totals = [D(0), D("9.9"), D(10), D("89.99"), D(90), D(100)]
    result = exam_statistics(totals, D(100), [], [[] for _ in totals])
    assert result.bands == (2, 1, 0, 0, 0, 0, 0, 0, 1, 2)


def test_an_exam_without_scores_has_no_statistics():
    result = exam_statistics([], D(0), [], [])
    assert (result.scored, result.median, result.deviation, sum(result.bands)) == (0, None, None, 0)
