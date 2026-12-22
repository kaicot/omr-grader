"""4.11.0: the 시험 요약 sheet repeats the numbers of the other sheets, never its own."""

from statistics import median, pstdev

import pytest

from omr_grader.workbooks.score_book import write_final_book, write_score_book
from omr_grader.workbooks.summary_sheet import SUMMARY_SHEET_NAME
from tests.integration.test_score_book_analysis import _classroom
from tests.integration.test_score_workbook import _write


def _lines(book):
    return {row[0]: row[1:] for row in book[SUMMARY_SHEET_NAME].iter_rows(values_only=True) if row[0]}


@pytest.mark.parametrize("writer", [write_score_book, write_final_book])
def test_the_summary_agrees_with_the_student_rows(tmp_path, writer):
    book = _write(writer, tmp_path, tuple(_classroom()))
    lines = _lines(book)
    students = list(book.worksheets[0].iter_rows(min_row=2, values_only=True))
    totals = [float(row[3]) for row in students if row[3] is not None]

    assert (lines["답안지 수"][0], lines["점수가 있는 학생"][0]) == (13, 12)
    assert lines["확인 필요가 남은 학생"][0] == 1
    assert "미응시" not in lines  # no roster: nobody can be absent
    assert lines["평균"][0] == pytest.approx(sum(totals) / 12)
    assert lines["중앙값"][0] == median(totals)
    assert lines["표준편차"][0] == pytest.approx(pstdev(totals))
    assert (lines["최고"][0], lines["최저"][0]) == (max(totals), min(totals))
    assert 0 < lines["신뢰도(KR-20)"][0] <= 1


def test_marked_questions_are_the_yellow_ones_of_the_item_sheet(tmp_path):
    book = _write(write_score_book, tmp_path, tuple(_classroom()))
    yellow = {
        f"{row[0].value}번"
        for row in book["문항 분석"].iter_rows(min_row=2)
        if any(cell.fill.fill_type is not None for cell in row)
    }
    rows = [row[0].value for row in book[SUMMARY_SHEET_NAME].iter_rows()]
    assert rows[0] == "인원"
    listed = {value for value in rows[rows.index("살펴볼 문항") + 1 :] if value}

    assert yellow and listed == yellow


def test_the_distribution_counts_every_scored_student_once(tmp_path):
    book = _write(write_score_book, tmp_path, tuple(_classroom()))
    rows = [[cell.value for cell in row] for row in book[SUMMARY_SHEET_NAME].iter_rows()]
    labels = [row[0] for row in rows]
    start = labels.index("점수 분포") + 1
    bands = rows[start : start + 10]
    assert sum(row[1] for row in bands) == 12
    assert all(bool(row[2]) == bool(row[1]) for row in bands)
    start = labels.index("정답률별 문항 수") + 1
    keys = [row[1].value for row in book["문항 분석"].iter_rows(min_row=2)]
    assert sum(row[1] for row in rows[start : start + 5]) == len(keys) - keys.count("전원")
