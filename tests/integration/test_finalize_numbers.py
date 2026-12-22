"""Finalizing writes the score book again, so all of an exam's numbers agree (4.9.1)."""

from __future__ import annotations

from uuid import uuid4

from openpyxl import load_workbook

from omr_grader.application.dto import FinalizeCommand
from omr_grader.domain.errors import Ok
from omr_grader.infrastructure import generation_materializer as materializer
from omr_grader.infrastructure.result_layout import SCORE_IMAGE_DIR
from omr_grader.workbooks.answer_key import import_answer_key
from tests.integration import test_student_id_fix as _id_fix
from tests.integration.test_student_id_fix import MEANT, OTHER, _School

school = _id_fix.school


def _numbers(folder, kind: str) -> dict[str, object]:
    (path,) = folder.glob(f"*_{kind}_*.xlsx")
    sheet = load_workbook(path).worksheets[0]
    return {str(row[1].value): row[0].value for row in sheet.iter_rows(min_row=2)}


def test_an_exam_graded_before_481_gets_one_numbering_when_finalized(
    school: _School, monkeypatch
) -> None:
    # Up to 4.8.0 the book and the images numbered only the sheets: absent 가람 had no number.
    real_book, real_names = materializer.write_score_book, materializer.scored_image_names
    monkeypatch.setattr(
        materializer, "write_score_book", lambda *a, **k: real_book(*a, **{**k, "roster": ()})
    )
    monkeypatch.setattr(
        materializer, "scored_image_names", lambda responses, names, roster=(): real_names(responses, names)
    )
    session_id, revision = school.scan("part2", (OTHER,))
    revision = school.grade(session_id, revision)
    folder = school.folder(session_id)
    assert _numbers(folder, "채점결과") == {OTHER: 1}
    monkeypatch.undo()

    finalized = school.grading().finalize(FinalizeCommand(session_id, revision, uuid4().hex))

    assert isinstance(finalized, Ok)
    assert _numbers(folder, "채점결과") == _numbers(folder, "최종성적표") == {MEANT: 1, OTHER: 2}
    (image,) = (folder / SCORE_IMAGE_DIR).iterdir()
    assert image.name.startswith(f"002_{OTHER}_")


def test_a_result_workbook_can_be_chosen_as_the_answer_key(school: _School, tmp_path) -> None:
    key = school.inputs / "key.xlsx"
    book = load_workbook(key)
    book["정답표"]["B2"], book["정답표"]["B3"], book["정답표"]["B4"] = "13", "2또는4", "전원"
    book.save(key)
    session_id, revision = school.scan("part2", (OTHER,))
    school.grade(session_id, revision)
    (result,) = school.folder(session_id).glob("*_채점결과_*.xlsx")
    copy = tmp_path / "result.xlsx"
    copy.write_bytes(result.read_bytes())

    first, again = import_answer_key(str(key), "정답표"), import_answer_key(str(copy), "정답표")

    assert isinstance(first, Ok) and isinstance(again, Ok), again
    assert again.value.entries == first.value.entries
