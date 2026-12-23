"""Formula-free score and final workbook projections.

These writers are projections of committed snapshots.  They never read a
workbook back and never use a workbook as scoring authority.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from openpyxl import Workbook
from openpyxl.packaging.custom import StringProperty
from openpyxl.styles import Font, PatternFill
from openpyxl.styles.styleable import StyleableObject
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from omr_grader.application.dto import ScoreResult, ScoreSet
from omr_grader.domain.attendance import Attendance, absent_note, attendance
from omr_grader.domain.enums import KeyQuestionStatus, StudentIdStatus
from omr_grader.domain.exam_statistics import (
    DISCRIMINATION_BANDS,
    DISCRIMINATION_CAUTIONS,
    DISCRIMINATION_MEANING,
    DISCRIMINATION_SOURCE,
    exam_statistics,
)
from omr_grader.domain.grading import CORRECT, INCORRECT, REVIEW, question_outcomes
from omr_grader.domain.models import (
    AnswerKeyEntry,
    AnswerKeySnapshot,
    CellEvidence,
    EffectiveResponse,
)
from omr_grader.domain.regrade_comparison import RegradeComparison
from omr_grader.infrastructure.result_layout import (
    FINAL_KIND,
    SCORE_KIND,
    result_workbook_filename,
    scored_image_filename,
)

from .answer_key import ANSWER_KEY_HEADERS
from .response_book import (
    id_fix_note,
    join_notes,
    mark_review,
    response_text_ranges,
    review_note,
    save_workbook,
    style_header_row,
    write_effective_response_sheet,
)
from .schemas import RESPONSE_SHEET_NAME, question_count, question_headers
from .summary_sheet import ItemFinding, SummaryInput, write_summary_sheet

_SCORE_HEAD = ("순번", "학번", "이름", "총점", "석차")
_FINAL_TAIL = ("수정여부", "수정문항", "확정일시")
_OUTCOME_SHEET_NAME = "결과OX"
_ITEM_SHEET_NAME = "문항 분석"
_EVIDENCE_SHEET_NAME = "판독 근거"
_ANSWER_KEY_SHEET_NAME = "정답표"
COMPARISON_SHEET_NAME = "재채점 비교"
_EVERYONE = "전원"
_ITEM_HEADERS = (
    "문항",
    "정답",
    "배점",
    "응시자 수",
    "정답률(%)",
    *"①②③④⑤",
    "무응답",
    "중복",
    "확인 필요",
    "변별도",
)
_EVIDENCE_HEAD = ("순번", "학번", "이름")
_EVIDENCE_NOTE = "가장 진한 칸과 두 번째 칸의 차이, 작을수록 판독이 애매함"
_FREEZE_PANES = "F2"
_DANGEROUS_PREFIXES = ("=", "+", "-", "@")
# Item analysis: the top and bottom 27% of the scored students by total form the groups for
# 변별도, and fewer than 10 scored students give no meaningful groups.
_GROUP_SHARE = 0.27
_MIN_GROUP_STUDENTS = 10
_LOW_RATE_PERCENT = 30.0
_FIRST_CHOICE_COLUMN = 6
_RATE_COLUMN = _ITEM_HEADERS.index("정답률(%)") + 1
_DISCRIMINATION_COLUMN = _ITEM_HEADERS.index("변별도") + 1
# Evidence sheet: a margin under 0.10 is yellow.  A question whose darkest cell is below 0.11
# (the recognition thresholds' blank ceiling) is simply unmarked, so a tiny margin there is
# normal and stays plain.
_MARGIN_WATCH = 0.10
_NO_MARK_BELOW = 0.11
# Excel's "Bad" colors mark answers scored as wrong.  Fonts repeat openpyxl's default face and
# size so styled cells match the unstyled ones around them.
_WRONG_FILL = PatternFill(fill_type="solid", start_color="FFFFC7CE", end_color="FFFFC7CE")
_WRONG_FONT = Font(name="Calibri", size=11, color="FF9C0006")
_HEADER_FONT = Font(name="Calibri", size=11, bold=True)
# Absent students (미응시) are gray rows in their name place among the students who sat.
_ABSENT_FONT = Font(name="Calibri", size=11, color="FF808080")


def score_filename(exam_name: str, committed_at: str) -> str:
    return result_workbook_filename(SCORE_KIND, exam_name, committed_at)


def final_filename(exam_name: str, committed_at: str) -> str:
    return result_workbook_filename(FINAL_KIND, exam_name, committed_at)


def write_score_book(
    destination: str | Path,
    *,
    exam_name: str,
    committed_at: str,
    session_id: str,
    revision: int,
    manifest_sha256: str,
    responses: Sequence[EffectiveResponse],
    key: AnswerKeySnapshot,
    scores: ScoreSet,
    names_by_student_id: Mapping[str, str] | None = None,
    evidence_by_work_item: Mapping[str, Sequence[CellEvidence]] | None = None,
    id_notes: Mapping[str, str] | None = None,
    roster: Sequence[tuple[str, str]] = (),
    failed_pages: int = 0,
    comparison: RegradeComparison | None = None,
) -> Path:
    """Write the exact score projection to a generation-owned path.

    ``manifest_sha256`` identifies the immutable source generation, never the
    manifest that will later include this projection.  ``evidence_by_work_item`` is the
    automatic recognition evidence for the 판독 근거 sheet; imported rows have none.
    ``roster`` holds the (student ID, name) pairs of an imported roster; its students without
    an answer sheet are listed as 미응시 in their name place.  ``failed_pages`` counts pages that
    failed recognition, which may belong to such a student.
    """
    return _write(
        destination,
        filename=score_filename(exam_name, committed_at),
        sheet_name=SCORE_KIND,
        session_id=session_id,
        revision=revision,
        manifest_sha256=manifest_sha256,
        responses=responses,
        key=key,
        scores=scores,
        names_by_student_id=names_by_student_id or {},
        evidence_by_work_item=evidence_by_work_item or {},
        finalized_at=None,
        id_notes=id_notes or {},
        roster=roster,
        failed_pages=failed_pages,
        comparison=comparison,
    )


def write_final_book(
    destination: str | Path,
    *,
    exam_name: str,
    committed_at: str,
    session_id: str,
    revision: int,
    manifest_sha256: str,
    responses: Sequence[EffectiveResponse],
    key: AnswerKeySnapshot,
    scores: ScoreSet,
    names_by_student_id: Mapping[str, str] | None = None,
    evidence_by_work_item: Mapping[str, Sequence[CellEvidence]] | None = None,
    id_notes: Mapping[str, str] | None = None,
    roster: Sequence[tuple[str, str]] = (),
    failed_pages: int = 0,
    comparison: RegradeComparison | None = None,
) -> Path:
    """Write the exact final projection to a generation-owned path.

    ``manifest_sha256`` identifies the immutable source generation, never the
    manifest that will later include this projection.
    """
    return _write(
        destination,
        filename=final_filename(exam_name, committed_at),
        sheet_name=FINAL_KIND,
        session_id=session_id,
        revision=revision,
        manifest_sha256=manifest_sha256,
        responses=responses,
        key=key,
        scores=scores,
        names_by_student_id=names_by_student_id or {},
        evidence_by_work_item=evidence_by_work_item or {},
        finalized_at=committed_at,
        id_notes=id_notes or {},
        roster=roster,
        failed_pages=failed_pages,
        comparison=comparison,
    )


def _write(
    destination: str | Path,
    *,
    filename: str,
    sheet_name: str,
    session_id: str,
    revision: int,
    manifest_sha256: str,
    responses: Sequence[EffectiveResponse],
    key: AnswerKeySnapshot,
    scores: ScoreSet,
    names_by_student_id: Mapping[str, str],
    evidence_by_work_item: Mapping[str, Sequence[CellEvidence]],
    finalized_at: str | None,
    id_notes: Mapping[str, str] | None = None,
    roster: Sequence[tuple[str, str]] = (),
    failed_pages: int = 0,
    comparison: RegradeComparison | None = None,
) -> Path:
    if not isinstance(key, AnswerKeySnapshot) or not isinstance(scores, ScoreSet):
        raise TypeError("key and scores must be committed snapshots")
    if not all(isinstance(response, EffectiveResponse) for response in responses):
        raise TypeError("responses must be effective response snapshots")
    work_item_ids = tuple(response.work_item_id for response in responses)
    if len(set(work_item_ids)) != len(work_item_ids):
        raise ValueError("responses must have unique work_item_id values")
    if len(responses) != len(scores.rows):
        raise ValueError("responses and scores must contain one row per work item")
    scores_by_work_item = {row.work_item_id: row for row in scores.rows}
    if len(scores_by_work_item) != len(responses) or set(scores_by_work_item) != set(work_item_ids):
        raise ValueError("score rows must exactly match response work item IDs")

    duplicate_ids = {
        response.student_id
        for response in responses
        if response.student_id is not None
        and sum(item.student_id == response.student_id for item in responses) > 1
    }
    ordered = student_order(responses, names_by_student_id)
    questions = book_question_count(responses, key)
    headers = [*_SCORE_HEAD, *question_headers(questions), "비고"]
    if finalized_at is not None:
        headers.extend(_FINAL_TAIL)
    workbook = Workbook()
    chosen_sheet = workbook.active
    if chosen_sheet is None:
        raise RuntimeError("new workbook must have an active worksheet")
    chosen_sheet.title = sheet_name
    outcome_sheet = workbook.create_sheet(_OUTCOME_SHEET_NAME)
    chosen_sheet.append(headers)
    outcome_sheet.append(headers)
    outcomes_by_student: list[tuple[str, ...]] = []
    absence = attendance(
        roster,
        (
            (_shown_student_id(response), response.work_item_id in (id_notes or {}))
            for response in ordered
        ),
        failed_pages=failed_pages,
    )
    absent_note_text = absent_note(absence)
    width = len(headers)
    note_column = headers.index("비고") + 1
    serials: dict[str, int] = {}
    rows = _with_absent(ordered, absence.absent, names_by_student_id)
    for serial, row in enumerate(rows, 1):
        if not isinstance(row, EffectiveResponse):
            # An absent student keeps their place in name order and its 순번, like every
            # student on the roster: 순번, 학번, 이름 and 비고 only.
            student_id, name = row
            values: list[object] = [None] * width
            values[_SCORE_HEAD.index("순번")] = serial
            values[_SCORE_HEAD.index("학번")] = _display_text(student_id)
            values[_SCORE_HEAD.index("이름")] = _display_text(name)
            values[note_column - 1] = absent_note_text
            for sheet in (chosen_sheet, outcome_sheet):
                sheet.append(values)
                _paint_absent(sheet, sheet.max_row, width)
            continue
        response = row
        serials[response.work_item_id] = serial
        score = scores_by_work_item[response.work_item_id]
        student_id = _shown_student_id(response)
        name = names_by_student_id.get(student_id, "") if student_id else ""
        outcomes = question_outcomes(response, key)
        outcomes_by_student.append(outcomes)
        note = join_notes(
            "중복확인필요" if response.student_id in duplicate_ids else "",
            review_note(number for number, outcome in enumerate(outcomes, 1) if outcome == REVIEW),
            id_fix_note((id_notes or {}).get(response.work_item_id)),
        )
        head: list[object] = [
            serial,
            _display_text(student_id),
            _display_text(name),
            score.score,
            score.rank,
        ]
        tail: list[object] = [_display_text(note)]
        if finalized_at is not None:
            corrected = bool(response.corrected_targets)
            targets = ",".join(_correction_label(target) for target in response.corrected_targets)
            tail.extend((corrected, _display_text(targets), _display_text(finalized_at)))
        # 채점결과 shows what the student marked; 결과OX shows how each answer was scored.
        chosen = [_answer_cell(answer.choices) for answer in response.answers[:questions]]
        shown = outcomes[:questions]
        chosen_sheet.append([*head, *chosen, *tail])
        outcome_sheet.append([*head, *(_display_text(value) for value in shown), *tail])
        _mark_outcomes(chosen_sheet, chosen_sheet.max_row, shown)
        _mark_outcomes(outcome_sheet, outcome_sheet.max_row, shown)
    style_header_row(chosen_sheet, _FREEZE_PANES)
    style_header_row(outcome_sheet, _FREEZE_PANES)
    findings = _write_item_analysis(
        workbook, ordered, outcomes_by_student, key, scores_by_work_item
    )
    _write_summary(
        workbook, ordered, outcomes_by_student, key, scores, absence, bool(roster), failed_pages,
        findings,
    )
    # The raw responses in the importable 응답원본 layout, so this one book can also start a
    # new exam through '응답 엑셀로 시작'.
    response_questions = write_effective_response_sheet(
        workbook.create_sheet(RESPONSE_SHEET_NAME),
        ordered,
        names_by_student_id,
        review_notes=True,
        questions=questions,
        id_notes=id_notes,
        serials=serials,
    )
    _write_evidence(
        workbook, ordered, names_by_student_id, evidence_by_work_item, questions, serials
    )
    _write_answer_key(workbook, key, questions)
    if comparison is not None:
        _write_comparison(workbook, comparison, ordered, names_by_student_id, serials)
    _write_legend(workbook)
    _set_provenance(workbook, session_id, revision, manifest_sha256)
    target = Path(destination) / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.stem}.", suffix=".tmp", dir=target.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        save_workbook(
            workbook,
            temporary,
            _text_ranges(workbook, sheet_name, questions, response_questions),
        )
        os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


_TOTAL_COLUMN = _SCORE_HEAD.index("총점") + 1
_FIRST_QUESTION_COLUMN = len(_SCORE_HEAD) + 1


def book_question_count(responses: Sequence[EffectiveResponse], key: AnswerKeySnapshot) -> int:
    """How many Q columns the score book shows: up to the last question the key asks.

    A 50-question exam on a 100-question sheet stops at Q50; marks past it score nothing.
    A key that asks nothing falls back to the questions the answer sheets print.
    """
    asked = [
        entry.question for entry in key.entries if entry.status is not KeyQuestionStatus.UNASKED
    ]
    return max(asked) if asked else question_count(response.answers for response in responses)


def student_order(
    responses: Sequence[EffectiveResponse], names_by_student_id: Mapping[str, str]
) -> tuple[EffectiveResponse, ...]:
    """The responses in the order the books list them (순번 1, 2, ...).

    Teachers read the book by name: 가나다 order, then students without a roster name by
    student ID.  Hangul syllables sort in 가나다 order by code point.  Everything that
    carries a 순번 uses this one function so the artifacts cannot disagree.
    """
    ranked = sorted(
        enumerate(responses),
        key=lambda item: _name_order(item[0], item[1], names_by_student_id),
    )
    return tuple(response for _, response in ranked)


def book_serials(
    responses: Sequence[EffectiveResponse],
    names_by_student_id: Mapping[str, str],
    roster: Sequence[tuple[str, str]] = (),
) -> dict[str, int]:
    """The score book's 순번 by work item ID.

    ``roster`` holds the (student ID, name) pairs of an imported roster: its students without
    an answer sheet (미응시) take their own 순번 in name order, so the answer sheets' numbers
    can skip.  Without a roster the sheets are numbered 1, 2, ... as ``student_order`` lists
    them.
    """
    ordered = student_order(responses, names_by_student_id)
    absent = attendance(roster, ((_shown_student_id(response), False) for response in ordered))
    return {
        row.work_item_id: serial
        for serial, row in enumerate(_with_absent(ordered, absent.absent, names_by_student_id), 1)
        if isinstance(row, EffectiveResponse)
    }


def scored_image_names(
    responses: Sequence[EffectiveResponse],
    names_by_student_id: Mapping[str, str],
    roster: Sequence[tuple[str, str]] = (),
) -> dict[str, str]:
    """Scored page image file name (``<순번>_<학번>_<이름>.jpg``) by work item ID.

    The 순번 is the student's 순번 in the score book; see ``book_serials``.
    """
    serials = book_serials(responses, names_by_student_id, roster)
    names: dict[str, str] = {}
    for response in student_order(responses, names_by_student_id):
        serial = serials[response.work_item_id]
        student_id = _shown_student_id(response)
        name = names_by_student_id.get(student_id, "") if student_id else ""
        names[response.work_item_id] = scored_image_filename(serial, student_id, name)
    return names


def answer_margins(evidence: Iterable[CellEvidence]) -> dict[int, tuple[float, float]]:
    """Per question, the darkest choice fill and its lead over the second darkest choice.

    Questions with fewer than two measured choices are left out.
    """
    fills: dict[int, list[float]] = {}
    for cell in evidence:
        if cell.question is not None and cell.fill_score is not None:
            fills.setdefault(cell.question, []).append(float(cell.fill_score))
    margins: dict[int, tuple[float, float]] = {}
    for question, values in fills.items():
        ranked = sorted(values, reverse=True)
        if len(ranked) >= 2:
            margins[question] = (ranked[0], ranked[0] - ranked[1])
    return margins


def _answer_cell(choices: Sequence[int]) -> int | str | None:
    """One choice as a number, several as text such as "1,3", none as an empty cell."""
    if not choices:
        return None
    if len(choices) == 1:
        return choices[0]
    return ",".join(str(choice) for choice in choices)


def _shown_student_id(response: EffectiveResponse) -> str:
    """The student ID as the book shows it: blank unless it was read cleanly."""
    if response.student_id is None or response.student_id_status not in (
        StudentIdStatus.NORMAL,
        StudentIdStatus.DUPLICATE,
    ):
        return ""
    return response.student_id


def _name_order(
    position: int, response: EffectiveResponse, names_by_student_id: Mapping[str, str]
) -> tuple[bool, str, bool, str, int]:
    student_id = _shown_student_id(response)
    name = names_by_student_id.get(student_id, "") if student_id else ""
    return (not name, name, not student_id, student_id, position)


def _text_ranges(
    workbook: Workbook, score_sheet_name: str, questions: int, response_questions: int
) -> dict[str, tuple[str, ...]]:
    """Ranges that hold text on purpose (IDs, answers), so Excel flags no 'number as text'."""

    def last_row(title: str) -> int:
        return int(workbook[title].max_row)

    def column(letter: str, title: str) -> tuple[str, ...]:
        return (f"{letter}2:{letter}{last_row(title)}",) if last_row(title) >= 2 else ()

    last_choice = get_column_letter(_FIRST_CHOICE_COLUMN + questions - 1)
    answers = (
        (f"F2:{last_choice}{last_row(score_sheet_name)}",)
        if last_row(score_sheet_name) >= 2
        else ()
    )
    return {
        score_sheet_name: (*column("B", score_sheet_name), *answers),
        _OUTCOME_SHEET_NAME: column("B", _OUTCOME_SHEET_NAME),
        _ITEM_SHEET_NAME: column("B", _ITEM_SHEET_NAME),
        RESPONSE_SHEET_NAME: response_text_ranges(
            last_row(RESPONSE_SHEET_NAME), response_questions
        ),
        _EVIDENCE_SHEET_NAME: column("B", _EVIDENCE_SHEET_NAME),
        _ANSWER_KEY_SHEET_NAME: column("B", _ANSWER_KEY_SHEET_NAME),
    }


def _write_answer_key(workbook: Workbook, key: AnswerKeySnapshot, questions: int) -> None:
    """The answer key this book was graded with, as its own sheet, for the form's questions."""
    sheet = workbook.create_sheet(_ANSWER_KEY_SHEET_NAME)
    sheet.append(list(ANSWER_KEY_HEADERS))
    for entry in key.entries[:questions]:
        sheet.append([entry.question, _key_answer_cell(entry), Decimal(entry.points)])
    for cell in sheet[1]:
        cell.font = _HEADER_FONT
    sheet.freeze_panes = "A2"


def _write_comparison(
    workbook: Workbook,
    comparison: RegradeComparison,
    ordered: Sequence[EffectiveResponse],
    names_by_student_id: Mapping[str, str],
    serials: Mapping[str, int],
) -> None:
    """What the last regrading changed: first the key, then the students, in book order."""
    sheet = workbook.create_sheet(COMPARISON_SHEET_NAME)
    sheet.append([comparison.summary()])
    sheet.append(
        ["직전 채점과 비교한 표입니다. 다시 채점하거나 학번을 고치거나 확정하면 사라지니, 필요하면 이 엑셀을 다른 곳에 복사해 두세요."]
    )
    headers = [1]
    if comparison.keys:
        sheet.append([])
        sheet.append(["바뀐 문항", "이전 정답", "새 정답", "이전 배점", "새 배점"])
        headers.append(sheet.max_row)
        for before, after in comparison.keys:
            sheet.append(
                [
                    before.question,
                    _key_answer_cell(before) or "미출제",
                    _key_answer_cell(after) or "미출제",
                    Decimal(before.points),
                    Decimal(after.points),
                ]
            )
    changes = {change.work_item_id: change for change in comparison.changes}
    if changes:
        sheet.append([])
        sheet.append(
            ["순번", "학번", "이름", "이전 점수", "새 점수", "차이", "이전 석차", "새 석차", "결과가 바뀐 문항"]
        )
        headers.append(sheet.max_row)
        for response in ordered:
            change = changes.get(response.work_item_id)
            if change is None:
                continue
            student_id = _shown_student_id(response)
            sheet.append(
                [
                    serials[response.work_item_id],
                    _display_text(student_id),
                    _display_text(names_by_student_id.get(student_id, "") if student_id else ""),
                    REVIEW if change.old_score is None else change.old_score,
                    REVIEW if change.new_score is None else change.new_score,
                    change.difference,
                    change.old_rank,
                    change.new_rank,
                    ", ".join(
                        f"{question}번 {before or '-'}→{after or '-'}"
                        for question, before, after in change.questions
                    ),
                ]
            )
            sheet.cell(sheet.max_row, 6).number_format = "+General;-General;0"
    for row in headers:
        for cell in sheet[row]:
            cell.font = _HEADER_FONT
    for column, width in enumerate((10, 12, 12, 11, 11, 9, 11, 9, 40), 1):
        sheet.column_dimensions[get_column_letter(column)].width = width


def _key_answer_cell(entry: AnswerKeyEntry) -> int | str | None:
    """The key's answer the way a key workbook writes it, so the 정답표 sheet can be used as one:
    a number, "13" (mark both), "1 또는 3" (any of them), or 전원 for everyone-correct."""
    if entry.status is KeyQuestionStatus.UNASKED:
        return ""
    if entry.status is KeyQuestionStatus.ALL:
        return _EVERYONE
    if entry.status is KeyQuestionStatus.ANY:
        return " 또는 ".join(str(choice) for choice in entry.answer.choices)
    if len(entry.answer.choices) == 1:
        return entry.answer.choices[0]
    return "".join(str(choice) for choice in entry.answer.choices)


def _write_item_analysis(
    workbook: Workbook,
    ordered: Sequence[EffectiveResponse],
    outcomes_by_student: Sequence[tuple[str, ...]],
    key: AnswerKeySnapshot,
    scores_by_work_item: Mapping[str, ScoreResult],
) -> tuple[ItemFinding, ...]:
    """One row per asked question: correct rate, choice counts and discrimination.

    Returns what the 시험 요약 sheet repeats: the rates and why questions are marked.
    """
    findings: list[ItemFinding] = []
    sheet = workbook.create_sheet(_ITEM_SHEET_NAME)
    sheet.append(list(_ITEM_HEADERS))
    groups = _discrimination_groups(ordered, scores_by_work_item)
    for index, entry in enumerate(key.entries):
        if entry.status is KeyQuestionStatus.UNASKED:
            continue
        outcomes = [student[index] for student in outcomes_by_student]
        choices = [response.answers[index].choices for response in ordered]
        values = _item_row(entry, outcomes, choices, groups)
        sheet.append(values)
        reasons = _mark_item_row(sheet, sheet.max_row, entry, values, outcomes.count(CORRECT))
        everyone = entry.status is KeyQuestionStatus.ALL
        rate = cast("float | None", values[_RATE_COLUMN - 1])
        findings.append(ItemFinding(entry.question, None if everyone else rate, reasons))
        sheet.cell(sheet.max_row, _RATE_COLUMN).number_format = "0.0"
        sheet.cell(sheet.max_row, _DISCRIMINATION_COLUMN).number_format = "0.00"
    for cell in sheet[1]:
        cell.font = _HEADER_FONT
    sheet.freeze_panes = "A2"
    return tuple(findings)


def _write_summary(
    workbook: Workbook,
    ordered: Sequence[EffectiveResponse],
    outcomes_by_student: Sequence[tuple[str, ...]],
    key: AnswerKeySnapshot,
    scores: ScoreSet,
    absence: Attendance,
    has_roster: bool,
    failed_pages: int,
    findings: tuple[ItemFinding, ...],
) -> None:
    """The 시험 요약 sheet, right after the two sheets that list the students."""
    score_of = {row.work_item_id: row.score for row in scores.rows}
    totals: list[Decimal] = []
    item_scores: list[list[Decimal]] = []
    # Questions everyone gets, or worth nothing, tell nothing about how consistent scores are.
    telling = [
        (index, Decimal(entry.points))
        for index, entry in enumerate(key.entries)
        if entry.status not in (KeyQuestionStatus.UNASKED, KeyQuestionStatus.ALL)
        and Decimal(entry.points) > 0
    ]
    for response, outcomes in zip(ordered, outcomes_by_student, strict=True):
        total = score_of[response.work_item_id]
        if total is None:
            continue
        totals.append(total)
        item_scores.append(
            [points if outcomes[index] == CORRECT else Decimal(0) for index, points in telling]
        )
    write_summary_sheet(
        workbook,
        2,
        SummaryInput(
            len(ordered),
            len(absence.absent),
            absence.unresolved_sheets,
            has_roster,
            len(ordered) - len(totals),
            failed_pages,
            scores.maximum_score,
            scores.statistics.average_score,
            scores.statistics.highest_score,
            scores.statistics.lowest_score,
            exam_statistics(
                totals, scores.maximum_score, [points for _, points in telling], item_scores
            ),
            findings,
        ),
    )


def _discrimination_groups(
    ordered: Sequence[EffectiveResponse], scores_by_work_item: Mapping[str, ScoreResult]
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Positions of the top and bottom 27% by total; empty with fewer than 10 scored students."""
    scored = [
        (position, score)
        for position, response in enumerate(ordered)
        if (score := scores_by_work_item[response.work_item_id].score) is not None
    ]
    if len(scored) < _MIN_GROUP_STUDENTS:
        return (), ()
    size = int(len(scored) * _GROUP_SHARE + 0.5)
    ranked = [position for position, _ in sorted(scored, key=lambda item: item[1], reverse=True)]
    return tuple(ranked[:size]), tuple(ranked[-size:])


def _correct_rate(outcomes: Sequence[str], positions: Iterable[int]) -> float:
    chosen = tuple(positions)
    return sum(outcomes[position] == CORRECT for position in chosen) / len(chosen)


def _item_row(
    entry: AnswerKeyEntry,
    outcomes: Sequence[str],
    choices: Sequence[tuple[int, ...]],
    groups: tuple[tuple[int, ...], tuple[int, ...]],
) -> list[object]:
    """Values of one 문항 분석 row.

    Unconfirmed answers are left out of the head count.  중복 counts several marks scored as
    wrong; several marks that match a multi-answer key are correct and count only in 정답률.
    """
    scored = [position for position, outcome in enumerate(outcomes) if outcome != REVIEW]
    correct = sum(outcomes[position] == CORRECT for position in scored)
    upper, lower = groups
    discrimination = (
        round(_correct_rate(outcomes, upper) - _correct_rate(outcomes, lower), 2) if upper else None
    )
    return [
        entry.question,
        _key_answer_cell(entry),
        Decimal(entry.points),
        len(scored),
        round(correct / len(scored) * 100, 1) if scored else None,
        *(_choice_count(choices, scored, number) for number in range(1, 6)),
        sum(not choices[position] for position in scored),
        sum(len(choices[position]) > 1 and outcomes[position] != CORRECT for position in scored),
        sum(outcome == REVIEW for outcome in outcomes),
        discrimination,
    ]


def _choice_count(choices: Sequence[tuple[int, ...]], scored: Sequence[int], number: int) -> int:
    """Students who marked only this choice."""
    return sum(choices[position] == (number,) for position in scored)


def _mark_item_row(
    sheet: Worksheet, row: int, entry: AnswerKeyEntry, values: Sequence[object], correct: int
) -> tuple[str, ...]:
    """Yellow for a correct rate under 30%, a wrong choice picked more than the answer, 변별도 <= 0.

    Everyone-correct questions are never marked.  Returns the reasons in words.
    """
    if entry.status is KeyQuestionStatus.ALL:
        return ()
    reasons: list[str] = []
    rate = values[_RATE_COLUMN - 1]
    if isinstance(rate, float) and rate < _LOW_RATE_PERCENT:
        mark_review(sheet.cell(row, _RATE_COLUMN))
        reasons.append("정답률 30% 미만")
    for number in range(1, 6):
        count = values[_RATE_COLUMN - 1 + number]
        if number not in entry.answer.choices and cast(int, count) > correct:
            mark_review(sheet.cell(row, _RATE_COLUMN + number))
            reasons.append(f"정답보다 {number}번을 많이 고름({count}명)")
    discrimination = values[_DISCRIMINATION_COLUMN - 1]
    # A question everyone answered right separates nobody; its 0 is not a warning sign.
    all_right = isinstance(rate, float) and rate >= 100
    if isinstance(discrimination, float) and (
        discrimination < 0 or (discrimination == 0 and not all_right)
    ):
        mark_review(sheet.cell(row, _DISCRIMINATION_COLUMN))
        reasons.append(f"변별도 {discrimination:.2f}")
    return tuple(reasons)


def _write_evidence(
    workbook: Workbook,
    ordered: Sequence[EffectiveResponse],
    names_by_student_id: Mapping[str, str],
    evidence_by_work_item: Mapping[str, Sequence[CellEvidence]],
    questions: int,
    serials: Mapping[str, int],
) -> None:
    """Per student and question, how far the darkest choice leads the second darkest."""
    sheet = workbook.create_sheet(_EVIDENCE_SHEET_NAME)
    sheet.append([*_EVIDENCE_HEAD, *question_headers(questions), _EVIDENCE_NOTE])
    for output_row, response in enumerate(ordered, 2):
        serial = serials[response.work_item_id]
        student_id = _shown_student_id(response)
        name = names_by_student_id.get(student_id, "") if student_id else ""
        margins = answer_margins(evidence_by_work_item.get(response.work_item_id, ()))
        row: list[object] = [serial, _display_text(student_id), _display_text(name)]
        row.extend(
            None if question not in margins else round(margins[question][1], 2)
            for question in range(1, questions + 1)
        )
        sheet.append(row)
        for question, (darkest, lead) in margins.items():
            if question > questions:
                continue
            cell = sheet.cell(output_row, 3 + question)
            cell.number_format = "0.00"
            if darkest >= _NO_MARK_BELOW and round(lead, 2) < _MARGIN_WATCH:
                mark_review(cell)
    style_header_row(sheet, "D2")


def _mark_wrong(cell: StyleableObject) -> None:
    cell.fill = _WRONG_FILL
    cell.font = _WRONG_FONT


def _mark_outcomes(sheet: Worksheet, row: int, outcomes: Sequence[str]) -> None:
    """Pink for answers scored as wrong, yellow for answers waiting for a check.

    Correct and unasked questions stay plain.  A student with an unconfirmed answer has no
    total yet, so the total is yellow as well.
    """
    for column, outcome in enumerate(outcomes, _FIRST_QUESTION_COLUMN):
        if outcome == INCORRECT:
            _mark_wrong(sheet.cell(row, column))
        elif outcome == REVIEW:
            mark_review(sheet.cell(row, column))
    if REVIEW in outcomes:
        mark_review(sheet.cell(row, _TOTAL_COLUMN))


def _with_absent(
    ordered: Sequence[EffectiveResponse],
    absent: Sequence[tuple[str, str]],
    names_by_student_id: Mapping[str, str],
) -> list[EffectiveResponse | tuple[str, str]]:
    """The answer sheets in book order with each absent student slotted into its name place.

    Sheets keep exactly the order of ``student_order``; every row takes the next 순번.
    """
    keyed: list[tuple[tuple[bool, str, bool, str, int], EffectiveResponse | tuple[str, str]]] = []
    for position, response in enumerate(ordered):
        student_id = _shown_student_id(response)
        name = names_by_student_id.get(student_id, "") if student_id else ""
        keyed.append(((not name, name, not student_id, student_id, position), response))
    for student_id, name in absent:
        keyed.append(((not name, name, False, student_id, -1), (student_id, name)))
    keyed.sort(key=lambda item: item[0])
    return [row for _, row in keyed]


def _paint_absent(sheet: Worksheet, row: int, width: int) -> None:
    for column in range(1, width + 1):
        sheet.cell(row, column).font = _ABSENT_FONT


def _write_legend(workbook: Workbook) -> None:
    """Explain the colors and special cells on a small extra sheet."""
    sheet = workbook.create_sheet("색 설명")
    sheet.append(["분홍", "오답, 무응답, 중복 표기 (틀린 것으로 채점)"])
    sheet.append(
        [
            "노랑",
            "확인 필요: 인식이 애매해 검토 전까지 채점하지 않음 (총점도 노랑, 비고에 문항 번호)",
        ]
    )
    sheet.append(["색 없음", "정답, 또는 정답표에 없는 문항"])
    sheet.append(
        [
            "노랑 (문항 분석)",
            "정답률 30% 미만, 정답보다 많이 고른 오답 보기, 변별도 0 이하(모두 맞힌 문항 제외)",
        ]
    )
    sheet.append(["노랑 (판독 근거)", f"{_EVIDENCE_NOTE}. 0.10 미만이면 노랑, 학번·답을 직접 확인"])
    sheet.append(["전원", "정답표의 '전원' = 모든 학생 정답 처리"])
    sheet.append(
        [
            "1 또는 3",
            "정답표의 '1또는3' = 적힌 번호만 골랐으면 정답(하나든 여럿이든), 다른 번호가 섞이면 오답."
            " '13'은 1번과 3번을 모두 골라야 정답",
        ]
    )
    sheet.append(
        [
            "회색 글씨",
            "미응시: 명단에 있지만 답안지가 없는 학생 (이름순 자리에 빈 행, 순번은 있고 총점·석차 없음,"
            " 평균·석차·문항 분석에서 제외)",
        ]
    )
    sheet.cell(sheet.max_row, 1).font = _ABSENT_FONT
    _mark_wrong(sheet.cell(1, 1))
    for row in (2, 4, 5):
        mark_review(sheet.cell(row, 1))
    sheet.append([])
    sheet.append(["변별도 읽는 법", DISCRIMINATION_MEANING])
    sheet.cell(sheet.max_row, 1).font = _HEADER_FONT
    for band in DISCRIMINATION_BANDS:
        sheet.append(band)
    for caution in DISCRIMINATION_CAUTIONS:
        sheet.append(["주의", caution])
    sheet.append(["근거", DISCRIMINATION_SOURCE])
    sheet.column_dimensions["A"].width = 18
    sheet.column_dimensions["B"].width = 90


def _set_provenance(
    workbook: Workbook, session_id: str, revision: int, manifest_sha256: str
) -> None:
    properties = cast(Any, workbook).custom_doc_props
    properties.append(StringProperty(name="schema", value="1"))
    properties.append(StringProperty(name="session_id", value=session_id))
    properties.append(StringProperty(name="revision", value=str(revision)))
    properties.append(StringProperty(name="manifest_sha256", value=manifest_sha256))


def _display_text(value: str) -> str:
    return f"'{value}" if value.startswith(_DANGEROUS_PREFIXES) else value


def _correction_label(target: str) -> str:
    kind, number = target.split(":", 1)
    return f"학번{int(number) + 1}" if kind == "id_cell" else f"Q{int(number)}"


__all__ = [
    "answer_margins",
    "book_question_count",
    "book_serials",
    "final_filename",
    "score_filename",
    "scored_image_names",
    "student_order",
    "write_final_book",
    "write_score_book",
]
