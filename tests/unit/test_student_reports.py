"""4.11.0: what a student report says, and what it must never say."""

from __future__ import annotations

from dataclasses import fields
from decimal import Decimal as D
from io import BytesIO

import openpyxl
import pytest

from omr_grader.domain.errors import Err, Ok
from omr_grader.workbooks.combined_score_book import (
    PartScores,
    PartStudent,
    build_combined_score_book,
)
from omr_grader.workbooks.range_config import (
    RangeConfig,
    parse_range_config,
    range_config_sample_bytes,
)
from omr_grader.workbooks.student_reports import (
    ABSENT,
    INCOMPLETE,
    NEEDS_CHECK,
    OFF_ROSTER,
    SHARED,
    UNREAD,
    AreaResult,
    StudentReport,
    build_combined_reports,
    build_range_reports,
    empty_areas,
    percent_text,
)
from omr_grader.workbooks.subject_config import (
    PassCriteria,
    Subject,
    SubjectConfig,
    SubjectRange,
)

GA, NA, DA, RA = ("20260001", "가람"), ("20260002", "나래"), ("20260003", "다솜"), ("20260004", "라온")


def _points(values):
    return (*map(D, values), *(None,) * (100 - len(values)))


def _row(student, right, points, *, known=True, held=False):
    """``right`` marks the questions answered correctly."""
    earned = _points([p if r else 0 for p, r in zip(points, right, strict=True)])
    student_id, name = student
    total = sum((v for v in earned if v is not None), D(0))
    return PartStudent(student_id, name, None if held else total, () if held else earned, "", 1, known)


def _part(rows, points, roster=(), label="파트1", unresolved=0):
    return PartScores(label, "견본", "견본", None, _points(points), tuple(rows), tuple(roster), unresolved)


def _area(name, *ranges):
    return Subject(name, tuple(SubjectRange(*item) for item in ranges))


ONES = [1] * 6
RANGES = RangeConfig(
    (_area("앞", (1, 1, 2)), _area("뒤", (1, 3, 6))), (("앞", "앞을 다시"), ("뒤", "뒤를 다시"))
)


def test_a_range_report_adds_up_and_averages_the_same_students_as_the_book():
    part = _part([_row(GA, [1, 1, 1, 0, 0, 0], ONES), _row(NA, [1, 0, 1, 1, 1, 1], ONES)], ONES)
    data = build_range_reports(part, RANGES, "견본")
    first, second = data.reports

    assert (data.maximum, data.average, data.students, data.unit) == (6, 4, 2, 1)
    assert [(a.name, a.earned, a.maximum, a.average) for a in first.areas] == [
        ("앞", 2, 2, D("1.5")),
        ("뒤", 1, 4, D("2.5")),
    ]
    assert sum(a.earned for a in first.areas) == first.total == 3
    assert (first.rank, first.passed) == (None, None)
    # Only ranges with a mistake get advice, the weakest first.
    assert first.focus == (("뒤", "뒤를 다시"),)
    assert second.focus == (("앞", "앞을 다시"),)


def test_different_points_use_points_everywhere_so_the_page_adds_up():
    points = [1, 1, 2, 2, 2, 2]
    data = build_range_reports(_part([_row(GA, [1, 0, 1, 1, 0, 0], points)], points), RANGES, "견본")
    assert data.unit is None
    assert [(a.earned, a.maximum) for a in data.reports[0].areas] == [(1, 2), (4, 8)]
    assert sum(a.maximum for a in data.reports[0].areas) == data.maximum == 10


def test_sheets_whose_owner_is_not_sure_get_no_report_but_stay_in_the_average():
    full, none = [1] * 6, [0] * 6
    rows = [
        _row(GA, full, ONES),
        _row(NA, none, ONES, held=True),
        _row((None, ""), none, ONES),
        _row(("20269999", ""), none, ONES, known=False),
        _row(DA, full, ONES),
        _row(DA, none, ONES),
    ]
    data = build_range_reports(_part(rows, ONES, [GA, NA, DA, RA]), RANGES, "견본")
    assert [item.student_id for item in data.reports] == ["20260001"]
    assert dict(data.skipped) == {NEEDS_CHECK: 1, UNREAD: 1, OFF_ROSTER: 1, SHARED: 2, ABSENT: 1}
    assert (data.students, data.average) == (5, D("2.4"))


def test_an_exam_without_a_roster_reports_every_readable_id():
    data = build_range_reports(_part([_row(("20260009", ""), [1] * 6, ONES)], ONES), None, "견본")
    assert len(data.reports) == 1 and data.reports[0].areas == () and data.skipped == ()


def test_questions_outside_the_ranges_and_empty_ranges_are_noticed():
    part = _part([_row(GA, [1] * 6, ONES)], ONES)
    short = RangeConfig((_area("앞", (1, 1, 2)),))
    assert build_range_reports(part, short, "견본").uncovered == 4
    assert empty_areas((_area("앞", (1, 1, 2)), _area("없음", (1, 50, 60))), (part,)) == ("없음",)


SUBJECTS = SubjectConfig(
    (_area("가", (1, 1, 5)), _area("나", (1, 6, 10), (2, 1, 5)), _area("다", (2, 6, 10))),
    PassCriteria(None, D(60)),
)


def _graduation():
    ten = [1] * 10
    roster = [GA, NA, DA, RA]
    one = _part(
        [
            _row(GA, [1] * 10, ten),
            _row(NA, [1, 1, 0, 0, 0] + [1] * 5, ten),  # 가 = 2/5 = 40%
            _row(DA, [1, 1, 1, 0, 0] + [1] * 5, ten),  # 가 = 3/5 = 60% exactly
        ],
        ten,
        roster,
    )
    two = _part(
        [_row(GA, [1] * 10, ten), _row(NA, [1] * 10, ten), _row(DA, [1] * 10, ten)],
        ten,
        roster,
        "파트2",
    )
    return one, two


def test_every_subject_must_reach_the_criterion_and_the_book_agrees():
    parts = _graduation()
    data = build_combined_reports(parts, SUBJECTS, "졸업고사")
    by_name = {item.name: item for item in data.reports}

    assert {name: item.passed for name, item in by_name.items()} == {
        "가람": True, "나래": False, "다솜": True,
    }
    assert [area.passed for area in by_name["나래"].areas] == [False, True, True]
    assert [area.part for area in by_name["나래"].areas] == ["파트1", "파트1 · 파트2", "파트2"]
    assert dict(data.skipped) == {ABSENT: 1}

    book = openpyxl.load_workbook(BytesIO(build_combined_score_book(parts, SUBJECTS, "now")))
    head, *rows = book["합산결과"].iter_rows(values_only=True)
    for row in (dict(zip(head, values, strict=True)) for values in rows):
        report = by_name.get(row["이름"])
        if report is None:
            assert row["비고"] == "미응시"
            continue
        assert (row["총점"], row["통합 석차"]) == (report.total, report.rank)
        assert row["합격 여부"] == ("합격" if report.passed else "불합격")
        assert [row[area.name] for area in report.areas] == [area.earned for area in report.areas]


def test_a_total_criterion_is_judged_only_when_the_workbook_has_one():
    parts = _graduation()
    without = build_combined_reports(parts, SUBJECTS, "x")
    assert without.minimum_total is None and all(item.total_reached for item in without.reports)
    strict = SubjectConfig(SUBJECTS.subjects, PassCriteria(D(90), None))
    data = build_combined_reports(parts, strict, "x")
    assert data.minimum_total == 18
    assert {item.name: item.total_reached for item in data.reports} == {
        "가람": True, "나래": False, "다솜": True,
    }
    assert all(area.passed is None for item in data.reports for area in item.areas)


def test_without_subjects_the_parts_are_the_areas_and_an_incomplete_student_is_left_out():
    one, two = _graduation()
    held = _part([_row(GA, [0] * 10, [1] * 10, held=True), *two.rows[1:]], [1] * 10, two.roster, "파트2")
    data = build_combined_reports((one, held), None, "x")
    assert [area.name for area in data.reports[0].areas] == ["파트1", "파트2"]
    assert (data.reports[0].passed, data.area_word) == (None, "파트")
    assert dict(data.skipped) == {INCOMPLETE: 1, ABSENT: 1}
    # The rank counts the students with a total.
    assert (data.students, [item.rank for item in data.reports]) == (2, [2, 1])


def test_an_id_that_is_on_no_roster_gets_no_combined_report():
    points = [1] * 10
    stray = ("20269999", "")
    parts = tuple(
        _part([_row(stray, points, points, known=False), _row(GA, points, points)], points, [GA], label)
        for label in ("파트1", "파트2")
    )
    data = build_combined_reports(parts, None, "x")
    assert [item.student_id for item in data.reports] == [GA[0]]
    assert dict(data.skipped) == {OFF_ROSTER: 1}


@pytest.mark.parametrize(
    ("earned", "maximum", "digits", "criterion", "shown"),
    [
        ("5", "8", 0, None, "63%"),
        ("2", "3", 1, None, "66.7%"),
        ("59.6", "100", 0, "60", "59.6%"),  # never shown as the 60% it misses
        ("59.96", "100", 1, "60", "59.9%"),
        ("60", "100", 0, "60", "60%"),
        ("0", "0", 0, None, "-"),
    ],
)
def test_a_missed_criterion_is_never_rounded_onto_it(earned, maximum, digits, criterion, shown):
    assert (
        percent_text(D(earned), D(maximum), digits, None if criterion is None else D(criterion))
        == shown
    )


def test_a_report_has_no_field_for_questions_keys_or_answers():
    """Exams are used again: only sums per area may reach the painter."""
    names = {field.name for kind in (StudentReport, AreaResult) for field in fields(kind)}
    assert names == {
        "student_id", "name", "total", "rank", "passed", "total_reached", "areas", "parts", "focus",
        "part", "earned", "maximum", "average",
    }


def _range_file(tmp_path, rows, header=("범위명", "시작문항", "끝문항", "복습 초점")):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "시험범위"
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    path = tmp_path / "ranges.xlsx"
    book.save(path)
    return str(path)


def test_the_sample_reads_back_and_rows_of_one_range_are_joined(tmp_path):
    path = tmp_path / "sample.xlsx"
    path.write_bytes(range_config_sample_bytes())
    sample = parse_range_config(str(path))
    assert isinstance(sample, Ok) and [item.name for item in sample.value.ranges] == [
        "1장 기본 개념", "2장 평가", "3장 중재",
    ]
    assert len(sample.value.focus) == 3

    joined = parse_range_config(
        _range_file(tmp_path, [("앞", 1, 5, "다시"), ("뒤", 6, 10, None), ("앞", 11, 12, "다시")])
    )
    assert isinstance(joined, Ok)
    assert joined.value.ranges[0].ranges == (SubjectRange(1, 1, 5), SubjectRange(1, 11, 12))
    assert joined.value.focus == (("앞", "다시"),)


@pytest.mark.parametrize(
    ("rows", "words"),
    [
        ([("앞", 1, 5, None), ("뒤", 5, 6, None)], "3행: 5~6번이 2행의 1~5번과 겹칩니다"),
        ([(None, 1, 5, None)], "범위명이 비어 있습니다"),
        ([("앞", 6, 5, None)], "시작문항이 끝문항보다 큽니다"),
        ([("앞", 1, 5, "가" * 101)], "100자까지"),
        ([], "범위가 없습니다"),
    ],
)
def test_a_wrong_range_row_is_refused_in_words(tmp_path, rows, words):
    read = parse_range_config(_range_file(tmp_path, rows))
    assert isinstance(read, Err) and words in str(read.errors[0].context["reason"])


def test_the_focus_column_is_optional_and_a_subject_workbook_is_refused(tmp_path):
    plain = parse_range_config(_range_file(tmp_path, [("앞", 1, 5)], ("범위명", "시작문항", "끝문항")))
    assert isinstance(plain, Ok) and plain.value.focus == ()
    book = openpyxl.Workbook()
    book.active.title = "과목구성"
    book.save(tmp_path / "other.xlsx")
    refused = parse_range_config(str(tmp_path / "other.xlsx"))
    assert isinstance(refused, Err)
    assert "'시험범위' 시트가 없습니다" in str(refused.errors[0].context["reason"])
