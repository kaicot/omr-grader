"""Committed-snapshot grading and finalization orchestration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from omr_grader.domain.enums import OperationKind, SessionState
from omr_grader.domain.errors import Err, ErrorInfo, Ok, Result
from omr_grader.domain.grading import score_effective
from omr_grader.domain.id_fixes import StudentIdFix, apply_id_fixes
from omr_grader.domain.models import AnswerKeySnapshot, EffectiveResponse
from omr_grader.domain.regrade_comparison import RegradeComparison, compare_regrade

from .dto import (
    AnswerKeyRequest,
    CommitGenerationResult,
    EffectiveResponseProjection,
    FinalizeCommand,
    GenerationMutation,
    GradingSemanticView,
    RegradeCommand,
    ScoreInput,
    ScoreSet,
)
from .form_questions import asked_off_form, off_form_reason, printed_questions, question_ranges
from .ports import AnswerKeyUseCase, InternalSessionCoordinator


@dataclass(frozen=True, slots=True)
class CommittedGradingSnapshot:
    """The only grading inputs a use case may consume for a committed revision."""

    state: SessionState
    answer_key: AnswerKeySnapshot
    responses: tuple[EffectiveResponse, ...]
    projection_request: EffectiveResponseProjection | None
    scores: ScoreSet | None
    id_fixes: tuple[StudentIdFix, ...] = ()

    @property
    def shown_responses(self) -> tuple[EffectiveResponse, ...]:
        """The responses with the teacher's student-ID fixes laid over what was read."""
        return apply_id_fixes(self.responses, self.id_fixes)


class CommittedGradingSnapshotReader(Protocol):
    """Adapter backed by a frozen generation, never by a projection workbook."""

    def read_grading_snapshot(
        self, session_id: str, expected_revision: int
    ) -> Result[CommittedGradingSnapshot]: ...


class GradingUseCase:
    def __init__(
        self,
        snapshots: CommittedGradingSnapshotReader,
        answer_keys: AnswerKeyUseCase,
        coordinator: InternalSessionCoordinator,
    ) -> None:
        self._snapshots = snapshots
        self._answer_keys = answer_keys
        self._coordinator = coordinator

    def form_questions(self, session_id: str, revision: int) -> Result[tuple[int, ...]]:
        """The questions the exam's answer sheets print, for the answer key summary."""
        committed = self._snapshots.read_grading_snapshot(session_id, revision)
        if isinstance(committed, Err):
            return committed
        return Ok(printed_questions(committed.value.responses))

    def regrade(
        self,
        command: RegradeCommand,
        progress: Callable[[int, int], None] | None = None,
        compared: Callable[[RegradeComparison | None], None] | None = None,
    ) -> Result[CommitGenerationResult]:
        """Grade again; ``compared`` hears what changed against the last grading, if any."""
        committed = self._snapshots.read_grading_snapshot(
            command.session_id, command.expected_revision
        )
        if isinstance(committed, Err):
            return committed
        validated = self._answer_keys.validate_answer_key(
            AnswerKeyRequest(command.answer_key_path, command.answer_key_sheet)
        )
        if isinstance(validated, Err):
            return validated
        snapshot = committed.value
        printed = printed_questions(snapshot.responses)
        missing = asked_off_form(validated.value.snapshot, printed)
        if missing:
            return Err(
                (
                    ErrorInfo(
                        "ANSWER_KEY_NOT_ON_FORM",
                        "error.answer_key_not_on_form",
                        "answer_key",
                        {
                            "questions": question_ranges(missing),
                            "reason": off_form_reason(missing, printed),
                        },
                    ),
                )
            )
        scores = score_effective(ScoreInput(snapshot.responses, validated.value.snapshot), progress)
        source_artifacts = (
            (
                (
                    f"sources/answer_keys/{validated.value.source_name}",
                    validated.value.source_bytes,
                ),
            )
            if validated.value.source_name is not None and validated.value.source_bytes is not None
            else ()
        )
        mutation = GenerationMutation(
            command.session_id,
            command.operation_id,
            OperationKind.REGRADE,
            command.expected_revision,
            SessionState.GRADED,
            GradingSemanticView(validated.value.snapshot, snapshot.state, scores),
            None,
            source_artifacts,
        )
        result = self._coordinator.commit_generation(mutation)
        if compared is not None and isinstance(result, Ok):
            compared(
                None
                if snapshot.scores is None
                else compare_regrade(
                    snapshot.responses,
                    snapshot.answer_key,
                    snapshot.scores,
                    validated.value.snapshot,
                    scores,
                )
            )
        return result

    def finalize(self, command: FinalizeCommand) -> Result[CommitGenerationResult]:
        committed = self._snapshots.read_grading_snapshot(
            command.session_id, command.expected_revision
        )
        if isinstance(committed, Err):
            return committed
        snapshot = committed.value
        if snapshot.state is not SessionState.GRADED:
            return _error("SESSION_STATE_INVALID", "session_id")
        scores = snapshot.scores or score_effective(
            ScoreInput(snapshot.responses, snapshot.answer_key)
        )
        mutation = GenerationMutation(
            command.session_id,
            command.operation_id,
            OperationKind.FINALIZE,
            command.expected_revision,
            SessionState.FINALIZED,
            GradingSemanticView(snapshot.answer_key, snapshot.state, scores),
            None,
        )
        return self._coordinator.commit_generation(mutation)


def _error(code: str, field_path: str) -> Err:
    return Err((ErrorInfo(code, f"error.{code.lower()}", field_path),))


__all__ = ["CommittedGradingSnapshot", "CommittedGradingSnapshotReader", "GradingUseCase"]
