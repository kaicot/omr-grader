"""4.11.0: student reports made from graded exams, read back from the PDF files."""

from __future__ import annotations

import re
from pathlib import Path

import openpyxl
import pypdfium2 as pdfium
import pytest

from omr_grader.domain.errors import Err, Ok
from omr_grader.infrastructure.combined_report import write_subject_config_sample
from omr_grader.infrastructure.student_reports import (
    StudentReportRequest,
    export_student_reports,
    write_range_config_sample,
)
from omr_grader.ui.student_report_pdf import render_reports
from tests.integration.test_combined_report import _Workshop

ROSTER = [("20260001", "가람"), ("20260002", "나래"), ("20260003", "다솜")]


def _pages(path: Path) -> list[str]:
    document = pdfium.PdfDocument(str(path))
    try:
        return [page.get_textpage().get_text_range() for page in document]
    finally:
        document.close()


def _export(workshop, ids, config, destination, *, separate=False, note="", title="견본 시험"):
    return export_student_reports(
        workshop.coordinator,
        StudentReportRequest(ids, config, title, note, separate, str(destination)),
        render_reports,
        "2026-12-23",
    )


@pytest.fixture
def workshop(tmp_path, qapp):
    return _Workshop(tmp_path)


def test_one_exam_by_range_as_one_file_and_as_one_file_per_student(workshop, tmp_path):
    exam = workshop.graded_session("견본", [("20260001", 100), ("20260002", 30)], roster=ROSTER)
    sample = tmp_path / "ranges.xlsx"
    assert isinstance(write_range_config_sample(str(sample)), Ok)
    target = tmp_path / "out" / "결과지.pdf"

    done = _export(workshop, (exam,), str(sample), target, note="객관식만 반영했습니다.")

    assert isinstance(done, Ok), done
    assert (done.value.reports, done.value.path, done.value.uncovered) == (2, str(target), 60)
    assert dict(done.value.skipped) == {"답안지가 없는 학생(미응시)": 1}
    first, second = _pages(target)
    for word in ("견본 시험", "가람", "20260001", "100 / 100", "객관식만 반영했습니다.", "65.0 / 100"):
        assert word in first
    # Questions 26 to 30 of the 15 in the third range are right: 33%.
    for word in ("나래", "30 / 100", "3장 중재", "33%", "5 / 15", "-35.0%p", "사례를 읽고"):
        assert word in second
    assert "가람" not in second
    for page in (first, second):
        assert not re.search(r"석차|합격|오답|Q\d|\d번", page)

    folder = _export(workshop, (exam,), None, tmp_path / "each", separate=True)
    again = _export(workshop, (exam,), None, tmp_path / "each", separate=True)
    assert isinstance(folder, Ok) and isinstance(again, Ok)
    assert Path(again.value.path).name == "개인별결과지_견본_시험 (2)"
    names = sorted(path.name for path in Path(folder.value.path).iterdir())
    assert names == ["20260001_가람.pdf", "20260002_나래.pdf"]
    assert [path.name for path in (tmp_path / "each").iterdir() if path.name.startswith(".")] == []
    (only,) = _pages(Path(folder.value.path) / names[1])
    assert "나래" in only and "가람" not in only


def test_an_awkward_title_and_a_student_without_a_name_still_get_files(workshop, tmp_path):
    exam = workshop.graded_session("견본", [("20260001", 100)])  # no roster, so no name
    title = "2026/1: 중간? *최종* <a|b>\"c\"."
    done = _export(workshop, (exam,), None, tmp_path / "each", separate=True, title=title)
    assert isinstance(done, Ok), done
    folder = Path(done.value.path)
    assert folder.is_dir() and not re.search(r'[/:?*<>|"]|[. ]$', folder.name)
    assert [path.name for path in folder.iterdir()] == ["20260001.pdf"]
    (page,) = _pages(folder / "20260001.pdf")
    assert title in page and "시험 범위별" not in page


def test_without_a_criterion_there_is_no_verdict_and_no_cut_line(workshop, tmp_path):
    part1 = workshop.graded_session("졸업고사p1", [("20260001", 10)], roster=ROSTER)
    part2 = workshop.graded_session("졸업고사p2", [("20260001", 10)], roster=ROSTER)
    config = tmp_path / "subjects.xlsx"
    assert isinstance(write_subject_config_sample(str(config)), Ok)
    book = openpyxl.load_workbook(config)
    del book["합격기준"]
    book.save(config)
    for chosen in (str(config), None):
        target = tmp_path / "졸업.pdf"
        assert isinstance(_export(workshop, (part1, part2), chosen, target), Ok)
        (page,) = _pages(target)
        assert "1등" in page and "20 / 200" in page
        assert not re.search(r"판정|합격|기준|미달|통과", page)


def test_two_parts_by_subject_with_verdict_and_rank(workshop, tmp_path):
    part1 = workshop.graded_session("졸업고사p1", [("20260001", 100), ("20260002", 70)], roster=ROSTER)
    part2 = workshop.graded_session("졸업고사p2", [("20260001", 100), ("20260002", 90)], roster=ROSTER)
    config = tmp_path / "subjects.xlsx"
    assert isinstance(write_subject_config_sample(str(config)), Ok)
    target = tmp_path / "졸업.pdf"

    done = _export(workshop, (part1, part2), str(config), target, title="졸업고사")

    assert isinstance(done, Ok), done
    passed, failed = _pages(target)
    assert "합격" in passed and "불합격" not in passed and "1등" in passed and "200 / 200" in passed
    # P1 1~70 right: 신경계 (61~90) = 10/30, below 60%.
    assert "불합격" in failed and "2등" in failed and "160 / 200" in failed and "33%" in failed
    assert "모든 과목이 각각 60% 이상" in failed and "2명 중" in failed


def test_problems_are_explained_and_nothing_is_written(workshop, tmp_path):
    exam = workshop.graded_session("견본", [("20260001", 100)])
    ungraded = workshop.graded_session("미채점", [("20260001", 100)], grade=False)
    target = tmp_path / "out.pdf"
    assert isinstance(_export(workshop, (ungraded,), None, target), Err)
    book = openpyxl.Workbook()
    book.active.title = "과목구성"
    book.save(tmp_path / "wrong.xlsx")
    wrong = _export(workshop, (exam,), str(tmp_path / "wrong.xlsx"), target)
    assert isinstance(wrong, Err) and "시험범위" in str(wrong.errors[0].context["reason"])
    config = tmp_path / "subjects.xlsx"
    write_subject_config_sample(str(config))
    other = workshop.graded_session("견본2", [("20260001", 100)])
    third = workshop.graded_session("견본3", [("20260001", 100)])
    assert isinstance(_export(workshop, (exam, other, third), str(config), target), Ok)
    target.unlink()

    def broken(*_):
        raise OSError("disk")

    failed = export_student_reports(
        workshop.coordinator,
        StudentReportRequest((exam,), None, "x", "", True, str(tmp_path / "each")),
        broken,
        "now",
    )
    assert isinstance(failed, Err)
    assert not target.exists() and list((tmp_path / "each").iterdir()) == []


def test_a_report_with_thirty_long_ranges_goes_on_without_losing_a_line(qapp, tmp_path):
    from decimal import Decimal as D

    from omr_grader.workbooks.student_reports import AreaResult, ReportSet, StudentReport

    areas = tuple(
        AreaResult(f"{n:02d}범위", "", D(n % 4), D(3), D(1)) for n in range(1, 31)
    )
    report = StudentReport(
        "20260001", "가" * 30, D(45), None, None, True, areas,
        focus=(("01범위", "말 " * 45), ("02범위", "글 " * 45)),
    )
    data = ReportSet("긴 이름 " * 12, "범위", D(90), D(30), 24, (report,), D(1))
    path = tmp_path / "long.pdf"
    path.write_bytes(render_reports(data, data.reports, "2026-12-23", "끝 문구"))
    pages = _pages(path)
    assert len(pages) >= 2 and "이어서" in pages[1]
    text = "".join(pages)
    assert all(area.name in text for area in areas) and "끝 문구" in pages[-1]
