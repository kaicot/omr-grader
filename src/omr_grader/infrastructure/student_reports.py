"""Read graded exams for the student reports (개인별 결과지) and save the drawn PDF files.

Drawing itself lives in the UI layer, because only that layer uses Qt; it is passed in here.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from omr_grader.domain.errors import Err, ErrorInfo, Ok, Result
from omr_grader.infrastructure.combined_report import check_config, load_part_scores
from omr_grader.infrastructure.result_layout import safe_exam_name
from omr_grader.infrastructure.session_store import SessionCommitCoordinator
from omr_grader.workbooks.range_config import (
    RangeConfig,
    parse_range_config,
    range_config_sample_bytes,
)
from omr_grader.workbooks.student_reports import (
    ReportSet,
    StudentReport,
    build_combined_reports,
    build_range_reports,
    empty_areas,
)
from omr_grader.workbooks.subject_config import SubjectConfig, parse_subject_config

FOLDER_PREFIX = "개인별결과지"
Draw = Callable[[ReportSet, Sequence[StudentReport], str, str], bytes]


@dataclass(frozen=True, slots=True)
class StudentReportRequest:
    """``session_ids`` in part order: one exam gives reports by range, several by subject.
    ``destination`` is the PDF file, or the parent folder when every student gets a file."""

    session_ids: tuple[str, ...]
    config_path: str | None
    title: str
    note: str
    separate: bool
    destination: str


@dataclass(frozen=True, slots=True)
class StudentReportSummary:
    path: str
    reports: int
    skipped: tuple[tuple[str, int], ...]
    uncovered: int


def _fail(reason: str, field: str | None = None) -> Err:
    return Err(
        (
            ErrorInfo(
                "STUDENT_REPORT_FAILED",
                "error.student_report_failed",
                field,
                context={"reason": reason},
            ),
        )
    )


def load_reports(
    coordinator: SessionCommitCoordinator, request: StudentReportRequest
) -> Result[ReportSet]:
    ids = request.session_ids
    if not ids or len(set(ids)) != len(ids):
        return _fail("결과지를 만들 시험을 중복 없이 하나 이상 골라 주세요.", "session_ids")
    ranges: RangeConfig | None = None
    subjects: SubjectConfig | None = None
    if request.config_path is not None and len(ids) == 1:
        read = parse_range_config(request.config_path)
        if isinstance(read, Err):
            return read
        ranges = read.value
    elif request.config_path is not None:
        parsed = parse_subject_config(request.config_path)
        if isinstance(parsed, Err):
            return parsed
        subjects = parsed.value
        mismatch = check_config(subjects, len(ids))
        if mismatch is not None:
            return mismatch
    parts = []
    for number, session_id in enumerate(ids, 1):
        loaded = load_part_scores(coordinator, session_id, f"파트{number}")
        if isinstance(loaded, Err):
            return loaded
        parts.append(loaded.value)
    areas = ranges.ranges if ranges else subjects.subjects if subjects else ()
    empty = empty_areas(areas, parts)
    if empty:
        return _fail(
            f"채점한 문항이 하나도 없는 범위가 있습니다: {', '.join(empty)}. "
            "엑셀의 시작문항과 끝문항이 이 시험의 문항 번호와 맞는지 확인하세요.",
            "config",
        )
    title = " ".join(request.title.split()) or parts[0].exam_name
    try:
        data = (
            build_range_reports(parts[0], ranges, title)
            if len(parts) == 1
            else build_combined_reports(parts, subjects, title)
        )
    except (ValueError, TypeError):
        return _fail("결과지를 만들 수 없습니다. 시험 기록을 확인해 주세요.")
    if not data.reports:
        reasons = ", ".join(f"{reason} {count}" for reason, count in data.skipped)
        return _fail(f"결과지를 만들 학생이 없습니다. {reasons}".rstrip())
    return Ok(data)


def export_student_reports(
    coordinator: SessionCommitCoordinator,
    request: StudentReportRequest,
    draw: Draw,
    issued: str,
) -> Result[StudentReportSummary]:
    """Make the PDF file, or a new folder with one PDF per student.  Nothing half-written is
    ever left at the place the user chose."""
    loaded = load_reports(coordinator, request)
    if isinstance(loaded, Err):
        return loaded
    data = loaded.value
    target = Path(request.destination)
    note = " ".join(request.note.split())
    try:
        if request.separate:
            path = _write_folder(target, data, lambda some: draw(data, some, issued, note))
        else:
            path = target
            _replace(target, draw(data, data.reports, issued, note))
    except PermissionError:
        return _fail(
            "결과지를 저장할 수 없습니다. 같은 이름의 PDF가 열려 있으면 닫고, 저장할 수 있는 "
            "폴더인지 확인해 주세요.",
            "destination",
        )
    except OSError:
        return _fail("결과지를 저장할 수 없습니다. 저장 위치를 확인해 주세요.", "destination")
    return Ok(StudentReportSummary(str(path), len(data.reports), data.skipped, data.uncovered))


def _replace(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)


def _write_folder(
    parent: Path, data: ReportSet, draw: Callable[[Sequence[StudentReport]], bytes]
) -> Path:
    """``<parent>/개인별결과지_<title>[ (n)]/<학번>_<이름>.pdf``: a new folder every time, so files
    of an earlier run are neither replaced nor mixed with this one."""
    parent.mkdir(parents=True, exist_ok=True)
    working = Path(tempfile.mkdtemp(prefix=f".{FOLDER_PREFIX}.", dir=parent))
    try:
        for report in data.reports:
            name = safe_exam_name(report.name) if report.name else ""
            stem = "_".join(part for part in (safe_exam_name(report.student_id), name) if part)
            (working / f"{stem}.pdf").write_bytes(draw((report,)))
        base = f"{FOLDER_PREFIX}_{safe_exam_name(data.title)}"
        for number in range(1, 1000):
            target = parent / (base if number == 1 else f"{base} ({number})")
            if target.exists():
                continue
            working.rename(target)
            return target
        raise OSError("too many report folders")
    finally:
        shutil.rmtree(working, ignore_errors=True)


def write_range_config_sample(path: str) -> Result[None]:
    """Write the sample 시험 범위 workbook."""
    try:
        _replace(Path(path), range_config_sample_bytes())
    except OSError:
        return _fail("예시 파일을 저장할 수 없습니다. 저장 위치를 확인해 주세요.", "path")
    return Ok(None)


__all__ = [
    "StudentReportRequest",
    "StudentReportSummary",
    "export_student_reports",
    "load_reports",
    "write_range_config_sample",
]
