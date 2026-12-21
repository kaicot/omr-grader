"""Answer keys that accept any of several choices ("1또는3"), added in 4.9.0 (data format 3).

A teacher widens a flawed question: a student is right when every marked choice is one of the
accepted ones (1, 3, or both), and wrong when a choice outside them is marked or none is.
"13" keeps its meaning: both 1 and 3 must be marked.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from openpyxl import Workbook, load_workbook

from omr_grader.application.dto import AnswerKeyValidation, ScoreInput
from omr_grader.application.grading_presenter import GradingPresenter
from omr_grader.domain.enums import AnswerStatus, KeyQuestionStatus
from omr_grader.domain.errors import Err, Ok
from omr_grader.domain.grading import CORRECT, INCORRECT, REVIEW, question_outcomes, score_effective
from omr_grader.domain.models import AnswerKeyEntry, AnswerValue
from omr_grader.workbooks import answer_key
from omr_grader.workbooks.score_book import write_score_book
from tests.integration.test_score_workbook import _marked, _scoring_key, _student


def _key_book(path, answers) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "정답표"
    sheet.append(answer_key.ANSWER_KEY_HEADERS)
    for question, answer in enumerate(answers, 1):
        sheet.append((question, answer, 1))
    workbook.save(path)
    workbook.close()


def _either_key(question: int = 1, choices: tuple[int, ...] = (1, 3)):
    """The 4.8.1 test key with ``question`` turned into "any of ``choices``"."""
    key = _scoring_key()
    entries = list(key.entries)
    entries[question - 1] = AnswerKeyEntry(
        question, AnswerValue(choices, AnswerStatus.MULTIPLE), "1", KeyQuestionStatus.ANY
    )
    return replace(key, entries=tuple(entries))


def test_one_or_more_spellings_of_또는_read_as_an_either_key(tmp_path):
    path = tmp_path / "key.xlsx"
    _key_book(path, ("1또는3", "1 또는 3", "5또는2또는4", 13, "13"))

    result = answer_key.import_answer_key(str(path), "정답표")

    assert isinstance(result, Ok)
    entries = result.value.entries
    for entry, choices in zip(entries[:3], ((1, 3), (1, 3), (2, 4, 5)), strict=True):
        assert entry.status is KeyQuestionStatus.ANY
        assert entry.answer == AnswerValue(choices, AnswerStatus.MULTIPLE)
    # 13 still means "mark both", as a number or as text.
    for entry in entries[3:5]:
        assert entry.status is KeyQuestionStatus.ANSWER and entry.answer.choices == (1, 3)


@pytest.mark.parametrize(
    "written", ("1,3", "1, 3", "1/3", "1또는", "또는3", "1또는1", "1또는6", "1또는34", "0또는1")
)
def test_a_comma_a_slash_and_broken_또는_are_refused_with_the_spelling_to_use(tmp_path, written):
    path = tmp_path / "key.xlsx"
    _key_book(path, (written,))

    result = answer_key.import_answer_key(str(path), "정답표")

    assert isinstance(result, Err)
    (error,) = result.errors
    assert error.code == "XLSX_ANSWER_INVALID"
    text = GradingPresenter.error_text(error)
    assert "13" in text and "1또는3" in text and "쉼표" in text


def test_the_saved_key_copy_reads_back_with_the_same_meaning(tmp_path):
    path = tmp_path / "key.xlsx"
    _key_book(path, ("3또는1", 13, "전원", 4))
    first = answer_key.import_answer_key(str(path), "정답표")
    assert isinstance(first, Ok)

    copy = tmp_path / "copy.xlsx"
    copy.write_bytes(answer_key.answer_key_snapshot_bytes(first.value))
    again = answer_key.import_answer_key(str(copy), "정답표")

    assert isinstance(again, Ok)
    assert again.value.entries == first.value.entries
    assert answer_key.answer_key_rows(first.value)[0][1] == "1또는3"


@pytest.mark.parametrize(
    ("marked", "outcome"),
    (
        ((1,), CORRECT),
        ((3,), CORRECT),
        ((1, 3), CORRECT),  # both accepted choices
        ((1, 2), INCORRECT),  # 2 is not accepted
        ((3, 4), INCORRECT),
        ((1, 2, 3), INCORRECT),
        ((2,), INCORRECT),
        ((), INCORRECT),  # blank
    ),
)
def test_every_marked_choice_must_be_an_accepted_one(marked, outcome):
    key = _either_key()
    response = _student("w1", "20260001", {1: _marked(*marked)})

    assert question_outcomes(response, key)[0] == outcome


def test_an_unsure_mark_still_waits_for_a_person():
    key = _either_key()
    unsure = AnswerValue((1,), AnswerStatus.UNCERTAIN)
    response = _student("w1", "20260001", {1: unsure})

    assert question_outcomes(response, key)[0] == REVIEW


def test_mark_both_keys_keep_their_meaning():
    key = _scoring_key()  # Q5 = 1 and 2 together
    one = _student("w1", "20260001", {5: _marked(1)})
    both = _student("w2", "20260002", {5: _marked(1, 2)})

    assert question_outcomes(one, key)[4] == INCORRECT
    assert question_outcomes(both, key)[4] == CORRECT


def test_scores_and_the_book_follow_the_either_key(tmp_path):
    key = _either_key()
    responses = (
        _student("w1", "20260001", {1: _marked(3)}),
        _student("w2", "20260002", {1: _marked(1, 3)}),
        _student("w3", "20260003", {1: _marked(2)}),
    )
    scores = score_effective(ScoreInput(responses, key))
    by_item = {row.work_item_id: row.score for row in scores.rows}
    assert by_item["w1"] == by_item["w2"] == by_item["w3"] + 1

    path = write_score_book(
        tmp_path,
        exam_name="시험",
        committed_at="2026-12-21T01:02:03.123456Z",
        session_id="session-1",
        revision=1,
        manifest_sha256="b" * 64,
        responses=responses,
        key=key,
        scores=scores,
    )
    book = load_workbook(path)
    assert book["정답표"].cell(2, 2).value == "1 또는 3"
    assert book["문항 분석"].cell(2, 2).value == "1 또는 3"
    assert book["문항 분석"].cell(2, 5).value == pytest.approx(200 / 3, abs=0.1)  # 정답률
    legend = [row[0].value for row in book["색 설명"].iter_rows()]
    assert "1 또는 3" in legend
    # Its row in the book's own 정답표 sheet reads back as the same kind of key.
    sheet = Workbook()
    target = sheet.active
    target.title = "정답표"
    for row in book["정답표"].iter_rows(max_row=2, values_only=True):
        target.append(row)
    copy = tmp_path / "reused.xlsx"
    sheet.save(copy)
    reused = answer_key.import_answer_key(str(copy), "정답표")
    assert isinstance(reused, Ok)
    assert reused.value.entries[0].status is KeyQuestionStatus.ANY


def test_the_key_summary_counts_either_questions(tmp_path):
    path = tmp_path / "key.xlsx"
    _key_book(path, ("1또는3", 2, "4또는5"))
    result = answer_key.import_answer_key(str(path), "정답표")
    assert isinstance(result, Ok)

    shown = GradingPresenter.validation(AnswerKeyValidation(result.value))

    assert not isinstance(shown, Err)
    assert (shown.question_count, shown.either_count) == (3, 2)
