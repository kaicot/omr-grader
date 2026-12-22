"""시험 범위 workbook for student reports: which questions belong to which range of the course.

One ``시험범위`` sheet (범위명, 시작문항, 끝문항, optional 복습 초점), read as strictly as the subject
configuration.  Question numbers stay with the teacher; a report only shows the range names.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from openpyxl import Workbook

from omr_grader.domain.errors import Err, Ok, Result
from omr_grader.workbooks.subject_config import (
    Subject,
    config_problem,
    parse_ranges,
    read_config_book,
)

RANGE_SHEET_NAME = "시험범위"
RANGE_HEADERS = ("범위명", "시작문항", "끝문항")
FOCUS_HEADER = "복습 초점"
MAX_FOCUS_LENGTH = 100


@dataclass(frozen=True, slots=True)
class RangeConfig:
    """``ranges`` are subjects of a single part; ``focus`` pairs a range name with the text the
    teacher wrote for students who should review it."""

    ranges: tuple[Subject, ...]
    focus: tuple[tuple[str, str], ...] = ()


def _read_focus(sheet: Any) -> Result[tuple[tuple[str, str], ...]]:
    rows = sheet.iter_rows(values_only=True)
    labels = ["".join(item.split()) if isinstance(item, str) else "" for item in next(rows, ())]
    wanted = "".join(FOCUS_HEADER.split())
    if wanted not in labels:
        return Ok(())
    name_column, focus_column = labels.index(RANGE_HEADERS[0]), labels.index(wanted)
    found: dict[str, list[str]] = {}
    for number, row in enumerate(rows, 2):
        cells = tuple(row) + (None,) * (len(labels) - len(row))
        name, focus = cells[name_column], cells[focus_column]
        if not isinstance(name, str) or focus is None or not str(focus).strip():
            continue
        text = " ".join(str(focus).split())
        if len(text) > MAX_FOCUS_LENGTH:
            where = f"{RANGE_SHEET_NAME} {number}행"
            return Err(
                (
                    config_problem(
                        f"{where}: 복습 초점은 {MAX_FOCUS_LENGTH}자까지 쓸 수 있습니다.", where
                    ),
                )
            )
        texts = found.setdefault(name.strip(), [])
        if text not in texts:
            texts.append(text)
    return Ok(tuple((name, " / ".join(texts)) for name, texts in found.items()))


def _read(workbook: Any) -> Result[RangeConfig]:
    if RANGE_SHEET_NAME not in workbook.sheetnames:
        return Err(
            (config_problem(f"'{RANGE_SHEET_NAME}' 시트가 없습니다.", RANGE_SHEET_NAME),)
        )
    sheet = workbook[RANGE_SHEET_NAME]
    ranges = parse_ranges(sheet, RANGE_SHEET_NAME, RANGE_HEADERS, frozenset())
    if isinstance(ranges, Err):
        return ranges
    focus = _read_focus(sheet)
    if isinstance(focus, Err):
        return focus
    return Ok(RangeConfig(ranges.value, focus.value))


def parse_range_config(path: str) -> Result[RangeConfig]:
    """Read and validate a 시험 범위 workbook without executing anything in it."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return Err((config_problem("엑셀 파일을 읽을 수 없습니다.", "path"),))
    return read_config_book(data, _read)


def range_config_sample_bytes() -> bytes:
    """A deterministic sample for a 40-question exam."""
    workbook = Workbook()
    sheet = workbook.active
    if sheet is None:
        raise RuntimeError("new workbook must have an active worksheet")
    sheet.title = RANGE_SHEET_NAME
    sheet.append([*RANGE_HEADERS, FOCUS_HEADER])
    for row in (
        ("1장 기본 개념", 1, 10, "핵심 용어의 뜻과 서로의 차이를 표로 정리하기"),
        ("2장 평가", 11, 25, "평가 도구마다 무엇을 재는지 한 줄로 적어 보기"),
        ("3장 중재", 26, 40, "사례를 읽고 어떤 중재를 고를지 근거와 함께 말해 보기"),
    ):
        sheet.append(list(row))
    for column, width in zip("ABCD", (24, 10, 10, 60), strict=True):
        sheet.column_dimensions[column].width = width
    guide = workbook.create_sheet("설명")
    for line in (
        "시험범위: 결과지에 보여 줄 범위 이름과 문항 번호를 적습니다. 문항 번호는 결과지에 나오지 않습니다.",
        "같은 범위명을 여러 줄에 적으면 문항이 합쳐집니다. 범위끼리 문항이 겹치면 안 됩니다.",
        "복습 초점(선택): 그 범위의 정답률이 낮은 학생에게 적은 그대로 보여 줍니다. 정답을 알려 주는 말은 쓰지 마세요.",
        "이 시트는 읽지 않습니다.",
    ):
        guide.append([line])
    guide.column_dimensions["A"].width = 100
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


__all__ = [
    "FOCUS_HEADER",
    "RANGE_HEADERS",
    "RANGE_SHEET_NAME",
    "RangeConfig",
    "parse_range_config",
    "range_config_sample_bytes",
]
