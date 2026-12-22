"""What regrading changed: scores, ranks and answer-key entries, old against new."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from omr_grader.application.dto import ScoreSet
from omr_grader.domain.grading import question_outcomes
from omr_grader.domain.models import AnswerKeyEntry, AnswerKeySnapshot, EffectiveResponse


@dataclass(frozen=True, slots=True)
class ScoreChange:
    """One sheet whose score or rank changed; ``None`` while an answer needs a check."""

    work_item_id: str
    old_score: Decimal | None
    new_score: Decimal | None
    old_rank: int | None
    new_rank: int | None
    # (question, old outcome, new outcome) where the outcome changed.
    questions: tuple[tuple[int, str, str], ...]

    @property
    def difference(self) -> Decimal | None:
        if self.old_score is None or self.new_score is None:
            return None
        return self.new_score - self.old_score


@dataclass(frozen=True, slots=True)
class RegradeComparison:
    keys: tuple[tuple[AnswerKeyEntry, AnswerKeyEntry], ...]
    changes: tuple[ScoreChange, ...]

    @property
    def raised(self) -> int:
        return sum((change.difference or 0) > 0 for change in self.changes)

    @property
    def lowered(self) -> int:
        return sum((change.difference or 0) < 0 for change in self.changes)

    @property
    def rescored(self) -> int:
        return sum(change.old_score != change.new_score for change in self.changes)

    @property
    def reranked(self) -> int:
        return sum(change.old_rank != change.new_rank for change in self.changes)

    def summary(self) -> str:
        """The change in one line, for the grading page and the sheet's first row."""
        if not self.changes:
            return f"정답이나 배점이 {len(self.keys)}문항 바뀌었지만 점수와 석차가 바뀐 학생은 없습니다."
        return (
            f"점수가 바뀐 학생 {self.rescored}명(오름 {self.raised} · 내림 {self.lowered})"
            f" · 석차가 바뀐 학생 {self.reranked}명"
            f" · 정답이나 배점이 바뀐 문항 {len(self.keys)}개"
        )


def compare_regrade(
    responses: Sequence[EffectiveResponse],
    old_key: AnswerKeySnapshot,
    old_scores: ScoreSet,
    new_key: AnswerKeySnapshot,
    new_scores: ScoreSet,
) -> RegradeComparison | None:
    """Old grading against new for the same sheets; ``None`` when nothing changed."""
    keys = tuple(
        (before, after)
        for before, after in zip(old_key.entries, new_key.entries, strict=True)
        if before != after
    )
    old_rows = {row.work_item_id: row for row in old_scores.rows}
    new_rows = {row.work_item_id: row for row in new_scores.rows}
    changes: list[ScoreChange] = []
    for response in responses:
        old, new = old_rows.get(response.work_item_id), new_rows[response.work_item_id]
        if old is None or (old.score, old.rank) == (new.score, new.rank):
            continue
        changes.append(
            ScoreChange(
                response.work_item_id,
                old.score,
                new.score,
                old.rank,
                new.rank,
                tuple(
                    (question, before, after)
                    for question, (before, after) in enumerate(
                        zip(
                            question_outcomes(response, old_key),
                            question_outcomes(response, new_key),
                            strict=True,
                        ),
                        1,
                    )
                    if before != after
                ),
            )
        )
    return RegradeComparison(keys, tuple(changes)) if keys or changes else None


__all__ = ["RegradeComparison", "ScoreChange", "compare_regrade"]
