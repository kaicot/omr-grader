"""Private generation-artifact materialization behind a store-owned staging token."""

from __future__ import annotations

import json
import math
import uuid
import zipfile
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

import cv2
import numpy as np
from numpy.typing import NDArray

from omr_grader.application.dto import (
    CorrectionSemanticView,
    EffectiveResponseProjection,
    GenerationMutation,
    GradingSemanticView,
    RecognitionSemanticView,
    ScoreInput,
    ScoreSet,
    StudentIdFixView,
)
from omr_grader.domain.attendance import attendance_roster, roster_names
from omr_grader.domain.corrections import (
    CorrectionState,
    project_correction_state,
    project_effective_responses,
    validate_correction_event_history,
)
from omr_grader.domain.enums import AnswerStatus, CellStatus, OperationKind
from omr_grader.domain.errors import Err
from omr_grader.domain.grading import score_effective
from omr_grader.domain.id_fixes import (
    ID_FIXES_FILE,
    StudentIdFix,
    apply_id_fixes,
    fixes_from_wire,
    fixes_to_wire,
    read_ids,
    validate_fixes,
)
from omr_grader.domain.models import (
    AnswerKeySnapshot,
    AnswerRecognition,
    AnswerValue,
    AutomaticPage,
    CellEvidence,
    CorrectionDraft,
    CorrectionEvent,
    EffectiveResponse,
    ImportedResponseRef,
    RosterSnapshot,
    SessionRecord,
)
from omr_grader.domain.regrade_comparison import compare_regrade
from omr_grader.domain.score_average import with_rounded_average
from omr_grader.infrastructure.atomic_io import atomic_write_bytes, atomic_write_json
from omr_grader.infrastructure.io_retry import retry_mkdir, retry_unlink
from omr_grader.infrastructure.result_layout import (
    SCORE_IMAGE_DIR,
    answer_key_filename,
    response_filename,
)
from omr_grader.recognition.overlay import render_scored_overlay_scaled
from omr_grader.workbooks.answer_key import answer_key_snapshot_bytes
from omr_grader.workbooks.response_book import write_effective_response_projection
from omr_grader.workbooks.score_book import scored_image_names, write_final_book, write_score_book

if TYPE_CHECKING:
    from omr_grader.domain.models import SessionManifest

MAX_REVIEW_LONG_EDGE = 1600
MAX_REVIEW_BYTES = 500_000
REVIEW_JPEG_QUALITY = 75
MIN_REVIEW_LONG_EDGE = 320
_IMAGE_THREADS = 4
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _scored_image(
    source: Path,
    evidence: tuple[CellEvidence, ...],
    answers: tuple[AnswerRecognition, ...],
    effective_answers: tuple[AnswerValue, ...],
    answer_key: AnswerKeySnapshot,
) -> bytes:
    raster = cv2.imdecode(np.frombuffer(source.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if raster is None:
        raise ValueError("committed detail image cannot be decoded")
    return _encode_review_image(
        np.asarray(raster, dtype=np.uint8), evidence, answers, effective_answers, answer_key
    )


def _encode_review_image(
    raster: NDArray[np.uint8],
    evidence: tuple[CellEvidence, ...],
    answers: tuple[AnswerRecognition, ...],
    effective_answers: tuple[AnswerValue, ...],
    answer_key: AnswerKeySnapshot,
) -> bytes:
    if len(effective_answers) != 100:
        raise ValueError("effective review answers are incomplete")
    rendered_evidence = tuple(
        cell
        if cell.question is None
        else replace(
            cell,
            selected=(
                effective_answers[cell.question - 1].status is AnswerStatus.ALL
                or cell.choice in effective_answers[cell.question - 1].choices
            ),
            status=_render_cell_status(
                effective_answers[cell.question - 1],
                effective_answers[cell.question - 1].status is AnswerStatus.ALL
                or cell.choice in effective_answers[cell.question - 1].choices,
            ),
        )
        for cell in evidence
    )
    rendered: list[AnswerRecognition] = []
    for answer in answers:
        value = effective_answers[answer.question - 1]
        cells = tuple(
            replace(
                cell,
                selected=(value.status is AnswerStatus.ALL or cell.choice in value.choices),
            )
            for cell in answer.cells
        )
        try:
            rendered.append(AnswerRecognition(answer.question, value, cells))
        except ValueError as error:
            raise ValueError(
                f"effective review answer is inconsistent at question {answer.question}"
            ) from error
    rendered_answers = tuple(rendered)
    source_height, source_width = raster.shape[:2]
    edge = min(MAX_REVIEW_LONG_EDGE, max(source_width, source_height))
    while True:
        scale = min(1.0, edge / max(source_width, source_height))
        target_size = (
            max(1, round(source_width * scale)),
            max(1, round(source_height * scale)),
        )
        scored = render_scored_overlay_scaled(
            raster,
            rendered_evidence,
            rendered_answers,
            answer_key.entries,
            target_size,
        )
        if isinstance(scored, Err):
            raise ValueError("scored detail overlay cannot be rendered")
        encoded, encoded_payload = cv2.imencode(
            ".jpg",
            scored.value,
            [
                cv2.IMWRITE_JPEG_QUALITY,
                REVIEW_JPEG_QUALITY,
                cv2.IMWRITE_JPEG_OPTIMIZE,
                1,
            ],
        )
        if not encoded:
            raise ValueError("scored detail overlay cannot be encoded")
        payload = encoded_payload.tobytes()
        if len(payload) <= MAX_REVIEW_BYTES or edge <= MIN_REVIEW_LONG_EDGE:
            return payload
        ratio = math.sqrt(MAX_REVIEW_BYTES / len(payload)) * 0.95
        edge = max(MIN_REVIEW_LONG_EDGE, min(edge - 1, int(edge * ratio)))


def _render_cell_status(value: AnswerValue, selected: bool) -> CellStatus:
    if value.status is AnswerStatus.UNCERTAIN:
        return CellStatus.UNCERTAIN
    if value.status is AnswerStatus.MULTIPLE and selected:
        return CellStatus.MULTIPLE
    return CellStatus.NORMAL if selected else CellStatus.BLANK


@dataclass(frozen=True, slots=True)
class RecognitionArtifactInput:
    """Pinned recognition artifacts keyed by automatic-page work-item ID."""

    normalized_images: Mapping[str, bytes] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not all(
            isinstance(work_item_id, str) and work_item_id and type(image) is bytes and image
            for work_item_id, image in self.normalized_images.items()
        ):
            raise TypeError("recognition artifacts must be nonempty pinned bytes")


@dataclass(frozen=True, slots=True)
class _ReviewGeometryPage:
    work_item_id: str
    evidence: tuple[CellEvidence, ...]
    answers: tuple[AnswerRecognition, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "work_item_id": self.work_item_id,
            "evidence": [item.to_dict() for item in self.evidence],
            "answers": [item.to_dict() for item in self.answers],
        }

    @classmethod
    def from_dict(cls, value: object) -> _ReviewGeometryPage:
        payload = _mapping(value)
        if set(payload) != {"work_item_id", "evidence", "answers"}:
            raise ValueError("review geometry fields are invalid")
        work_item_id = payload["work_item_id"]
        if not isinstance(work_item_id, str) or not work_item_id:
            raise ValueError("review geometry work item is invalid")
        evidence = tuple(
            (item, CellEvidence.from_dict(item))
            for item in map(_mapping, _list(payload["evidence"]))
        )
        # Every answer lists its cells, which are the evidence cells again: parse each once.
        parsed = {(item.get("question"), item.get("choice")): (item, cell) for item, cell in evidence}

        def cell_of(value: object) -> CellEvidence:
            item = _mapping(value)
            known = parsed.get((item.get("question"), item.get("choice")))
            if known is not None and known[0] == item:
                return known[1]
            return CellEvidence.from_dict(item)

        answers: list[AnswerRecognition] = []
        for item in map(_mapping, _list(payload["answers"])):
            if set(item) != {"question", "value", "cells"}:
                raise ValueError("review geometry answer fields are invalid")
            question = item["question"]
            if type(question) is not int:
                raise ValueError("review geometry question is invalid")
            answers.append(
                AnswerRecognition(
                    question,
                    AnswerValue.from_dict(_mapping(item["value"])),
                    tuple(cell_of(cell) for cell in _list(item["cells"])),
                )
            )
        return cls(work_item_id, tuple(cell for _, cell in evidence), tuple(answers))


@dataclass(frozen=True, slots=True)
class StagingToken:
    """Capability for a single store-created staging directory."""

    _root: Path

    def path(self, relative: str) -> Path:
        parts = relative.split("/")
        if not relative or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("materializer path escapes staging")
        candidate = self._root.joinpath(*parts)
        if candidate.parent != self._root and self._root not in candidate.parents:
            raise ValueError("materializer path escapes staging")
        return candidate

    def write_json(self, relative: str, value: object) -> None:
        target = self.path(relative)
        retry_mkdir(target.parent, parents=True, exist_ok=True)
        result = atomic_write_json(target, value)
        if isinstance(result, Err):
            raise OSError(result.errors[0].context.get("reason", "JSON write failed"))

    def write_bytes(self, relative: str, value: bytes) -> None:
        if type(value) is not bytes:
            raise TypeError("artifact bytes must be pinned bytes")
        target = self.path(relative)
        retry_mkdir(target.parent, parents=True, exist_ok=True)
        result = atomic_write_bytes(target, value)
        if isinstance(result, Err):
            raise OSError(result.errors[0].context.get("reason", "byte write failed"))


@dataclass(frozen=True, slots=True)
class GenerationMaterializationInput:
    token: StagingToken
    mutation: GenerationMutation
    record: SessionRecord
    parent_manifest: SessionManifest
    parent_manifest_sha256: str
    parent_generation: Path
    generation_id: str
    recognition_artifacts: RecognitionArtifactInput | None = None

    def __post_init__(self) -> None:
        if not self.generation_id:
            raise ValueError("generation ID is required for snapshot-bound details")


class GenerationMaterializer:
    """Regenerates only projections whose inputs are pinned by the mutation."""

    def materialize(self, request: GenerationMaterializationInput) -> None:
        mutation = request.mutation
        for relative, payload in mutation.source_artifacts:
            request.token.write_bytes(relative, payload)
        parent = _read_combined(request.parent_generation)
        if parent is not None:
            _validate_parent_combined(parent, request.parent_manifest)
        parent_projection = _read_parent_projection(
            request.parent_generation, request.parent_manifest
        )
        parent_review_geometry = _read_review_geometry(
            request.parent_generation, request.parent_manifest
        )
        _validate_parent_projection(request, parent, parent_projection)
        projection = _projection(request)
        _validate_projection_lineage(request, parent_projection, projection)
        parent_correction_state = _read_parent_correction_state(
            request, parent, parent_projection
        )
        correction_state = _target_correction_state(
            request, parent_correction_state, parent, parent_projection
        )
        if correction_state is not None:
            correction_state = replace(
                correction_state,
                snapshot_revision=request.record.revision,
                snapshot_generation_id=request.generation_id,
            )
        if projection is not None:
            request.token.write_json(
                "projection_request.json",
                _projection_envelope(request, projection),
            )
        _materialize_correction_events(request, correction_state)
        combined = _combined(request, parent, projection, correction_state)
        # What was read stays canonical in semantic_inputs.json; teacher ID fixes are laid
        # over it for everything that shows a student (details, books, image names).
        fixes = _target_id_fixes(request, combined)
        if fixes:
            request.token.write_json(ID_FIXES_FILE, fixes_to_wire(fixes))
        shown = _with_id_fixes(combined, fixes)
        id_notes = read_ids(fixes)
        review_pages: tuple[AutomaticPage | _ReviewGeometryPage, ...] = (
            projection.automatic_pages
            if projection is not None
            else parent_projection.automatic_pages
            if parent_projection is not None
            else parent_review_geometry
        )
        if combined is not None:
            request.token.write_json("semantic_inputs.json", {"combined": combined})
            if correction_state is not None:
                current = project_correction_state(
                    correction_state, session_id=request.mutation.session_id
                )
                canonical = tuple(
                    EffectiveResponse.from_dict(_mapping(value))
                    for value in _array(combined, "responses")
                )
                if isinstance(current, Err) or current.value != canonical:
                    raise ValueError("correction state does not reproduce canonical responses")
                request.token.write_json("correction_state.json", correction_state.to_dict())
            compact = mutation.operation_kind in (
                OperationKind.REGRADE,
                OperationKind.FINALIZE,
            )
            # A regraded exam keeps its geometry file as it is: the pages were read from it.
            geometry_kept = (
                review_pages is parent_review_geometry
                and request.token.path("review_geometry.json").is_file()
            )
            if compact and review_pages and not geometry_kept:
                request.token.write_json(
                    "review_geometry.json",
                    {
                        "schema_version": 1,
                        "pages": [
                            (
                                _ReviewGeometryPage(
                                    page.page_ref.work_item_id,
                                    page.evidence,
                                    page.answers,
                                )
                                if isinstance(page, AutomaticPage)
                                else page
                            ).to_dict()
                            for page in review_pages
                        ],
                    },
                )
            self._write_details(
                request,
                cast(dict[str, object], shown),
                review_pages,
                persist_recognition=not compact,
                id_notes=id_notes,
            )
        if mutation.operation_kind in (
            OperationKind.REGRADE,
            OperationKind.FINALIZE,
            OperationKind.CORRECT,
        ) or (
            mutation.operation_kind is OperationKind.FIX_STUDENT_ID
            and shown is not None
            and shown.get("scores") is not None
        ):
            self._write_workbook(request, shown, review_pages, id_notes, parent)
        elif mutation.operation_kind is OperationKind.FIX_STUDENT_ID:
            self._write_response_book(request, shown, id_notes)

    def _write_response_book(
        self,
        request: GenerationMaterializationInput,
        combined: dict[str, object] | None,
        id_notes: Mapping[str, str],
    ) -> None:
        """Rewrite the before-grading response book of an exam whose student IDs changed."""
        if combined is None:
            raise ValueError("required pinned generation inputs are absent")
        responses = tuple(
            EffectiveResponse.from_dict(_mapping(value)) for value in _array(combined, "responses")
        )
        roster = RosterSnapshot.from_dict(_object(combined, "roster"))
        names = roster_names(roster)
        for relative in (
            response_filename(request.record.exam_name, request.record.created_at),
            "responses.xlsx",
        ):
            output = request.token.path(relative)
            write_effective_response_projection(
                output,
                responses,
                session_id=request.record.session_id,
                revision=request.record.revision,
                manifest_sha256=request.parent_manifest_sha256,
                names_by_student_id=names,
                review_notes=True,
                id_notes=id_notes,
            )
            _validate_xlsx(output)

    def _write_workbook(
        self,
        request: GenerationMaterializationInput,
        combined: dict[str, object] | None,
        review_pages: tuple[AutomaticPage | _ReviewGeometryPage, ...],
        id_notes: Mapping[str, str] | None = None,
        parent: dict[str, object] | None = None,
    ) -> None:
        if combined is None:
            raise ValueError("required pinned generation inputs are absent")
        answer_key, scores = _grading_envelope(request.mutation.operation_kind, combined)
        responses = tuple(
            EffectiveResponse.from_dict(_mapping(value)) for value in _array(combined, "responses")
        )
        roster = RosterSnapshot.from_dict(_object(combined, "roster"))
        names = roster_names(roster)
        response_output = request.token.path(
            response_filename(request.record.exam_name, request.record.created_at)
        )
        write_effective_response_projection(
            response_output,
            responses,
            session_id=request.record.session_id,
            revision=request.record.revision,
            manifest_sha256=request.parent_manifest_sha256,
            names_by_student_id=names,
            id_notes=id_notes,
        )
        _validate_xlsx(response_output)
        evidence = {_page_work_item_id(page): page.evidence for page in review_pages}
        key_output = request.token.path(
            answer_key_filename(request.record.exam_name, request.record.created_at)
        )
        request.token.write_bytes(key_output.name, answer_key_snapshot_bytes(answer_key))
        _validate_xlsx(key_output)
        # This is deliberately the parent digest: embedding the target manifest
        # digest in an artifact would make the manifest's own hash cyclic.
        # A finalized exam shows both books.  Its score book is written again as well, so one
        # graded by an older version cannot keep numbers its images no longer have.
        writers = (
            (write_score_book, write_final_book)
            if request.mutation.operation_kind is OperationKind.FINALIZE
            else (write_score_book,)
        )
        comparison = None
        if (
            request.mutation.operation_kind is OperationKind.REGRADE
            and parent is not None
            and parent.get("scores") is not None
        ):
            old_key = AnswerKeySnapshot.from_dict(_object(parent, "answer_key"))
            comparison = compare_regrade(
                responses,
                old_key,
                score_effective(ScoreInput(responses, old_key)),
                answer_key,
                scores,
            )
        for write_book in writers:
            output = write_book(
                request.token.path("artifacts"),
                exam_name=request.record.exam_name,
                committed_at=request.record.created_at,
                session_id=request.record.session_id,
                revision=request.record.revision,
                manifest_sha256=request.parent_manifest_sha256,
                responses=responses,
                key=answer_key,
                scores=scores,
                names_by_student_id=names,
                evidence_by_work_item=evidence,
                id_notes=id_notes,
                roster=attendance_roster(roster),
                failed_pages=len(_array(combined, "failures")),
                comparison=comparison,
            )
            _validate_xlsx(output)
            request.token.write_bytes(output.name, output.read_bytes())
            retry_unlink(output)
        output.parent.rmdir()

    def _write_details(
        self,
        request: GenerationMaterializationInput,
        combined: dict[str, object],
        review_pages: tuple[AutomaticPage | _ReviewGeometryPage, ...],
        *,
        persist_recognition: bool = True,
        id_notes: Mapping[str, str] | None = None,
    ) -> None:
        """Write immutable, allowlisted detail documents from pinned canonical inputs.

        A sheet whose student ID was fixed records the ID it read as under ``fixed_from``.
        """
        responses = tuple(
            EffectiveResponse.from_dict(_mapping(value)) for value in _array(combined, "responses")
        )
        roster = RosterSnapshot.from_dict(_object(combined, "roster"))
        names = roster_names(roster)
        scores = _score_rows(combined.get("scores"))
        pages = {_page_work_item_id(page): page for page in review_pages}
        # Image names carry the score book's 순번, which numbers absent students too.
        image_names = scored_image_names(responses, names, attendance_roster(roster))
        snapshot = {
            "session_id": request.record.session_id,
            "revision": request.record.revision,
            "generation_id": request.generation_id,
        }
        index: list[dict[str, object]] = []
        artifacts = (
            request.recognition_artifacts.normalized_images
            if request.recognition_artifacts is not None
            else {}
        )
        answer_key = (
            AnswerKeySnapshot.from_dict(_object(combined, "answer_key"))
            if combined.get("scores") is not None
            else None
        )
        # The detail page reads a sheet's geometry from review_geometry.json when there is one,
        # so its own file does not repeat it.
        geometry_file = request.token.path("review_geometry.json").is_file()
        scored_images: list[tuple[str, Callable[[], bytes]]] = []
        for response in responses:
            page = pages.get(response.work_item_id)
            image_path: str | None = None
            if page is not None:
                if persist_recognition and isinstance(page, AutomaticPage):
                    request.token.write_json(
                        f"evidence/{response.work_item_id}.json", page.to_dict()
                    )
                image = artifacts.get(response.work_item_id)
                if image is not None:
                    suffix = ".png" if image.startswith(_PNG_SIGNATURE) else ".jpg"
                    image_path = f"images/{response.work_item_id}{suffix}"
                    request.token.write_bytes(image_path, image)
                else:
                    # 4.0.2 stores pages as JPEG; earlier sessions keep their PNG pages.
                    image_path = next(
                        (
                            candidate
                            for candidate in (
                                f"images/{response.work_item_id}.jpg",
                                f"images/{response.work_item_id}.png",
                            )
                            if request.token.path(candidate).is_file()
                        ),
                        None,
                    )
                if answer_key is not None and image_path is not None:
                    source = request.token.path(image_path)
                    image_path = f"{SCORE_IMAGE_DIR}/{image_names[response.work_item_id]}"
                    scored_images.append(
                        (
                            image_path,
                            partial(
                                _scored_image,
                                source,
                                page.evidence,
                                page.answers,
                                response.answers,
                                answer_key,
                            ),
                        )
                    )
            score, rank = scores.get(response.work_item_id, (None, None))
            detail_path = f"details/{response.work_item_id}.json"
            payload: dict[str, object] = {"response": response.to_dict()}
            if page is not None and not geometry_file:
                payload["review_geometry"] = (
                    page.to_dict()
                    if isinstance(page, _ReviewGeometryPage)
                    else _ReviewGeometryPage(
                        page.page_ref.work_item_id, page.evidence, page.answers
                    ).to_dict()
                )
            if page is not None and persist_recognition and isinstance(page, AutomaticPage):
                payload["recognition"] = page.to_dict()
                payload["evidence_path"] = f"evidence/{response.work_item_id}.json"
            request.token.write_json(
                detail_path,
                {
                    "schema_version": 1,
                    "snapshot": snapshot,
                    "work_item_id": response.work_item_id,
                    "payload": payload,
                },
            )
            entry: dict[str, object] = {
                "work_item_id": response.work_item_id,
                "detail_path": detail_path,
                "image_path": image_path,
                "student_id": response.student_id,
                "student_name": (
                    names.get(response.student_id) if response.student_id is not None else None
                ),
                "score": score,
                "rank": rank,
            }
            if id_notes and response.work_item_id in id_notes:
                entry["fixed_from"] = id_notes[response.work_item_id]
            index.append(entry)
        # OpenCV releases the GIL while it decodes, draws and encodes.
        with ThreadPoolExecutor(_IMAGE_THREADS) as pool:
            encoded = pool.map(lambda item: item[1](), scored_images)
            for (path, _), data in zip(scored_images, encoded, strict=True):
                request.token.write_bytes(path, data)
        request.token.write_json(
            "detail_index.json",
            {"schema_version": 1, "snapshot": snapshot, "work_items": index},
        )


def _target_id_fixes(
    request: GenerationMaterializationInput, combined: dict[str, object] | None
) -> tuple[StudentIdFix, ...]:
    """The fixes this generation carries: the operation's own, else the parent's."""
    semantic = request.mutation.semantic_inputs
    if isinstance(semantic, StudentIdFixView):
        fixes = semantic.fixes
    elif ID_FIXES_FILE in {entry.path for entry in request.parent_manifest.files}:
        try:
            document = json.loads(
                (request.parent_generation / ID_FIXES_FILE).read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError("committed student ID fixes are unreadable") from error
        fixes = fixes_from_wire(document)
    else:
        return ()
    if combined is not None:
        validate_fixes(
            fixes,
            (
                str(_mapping(value).get("work_item_id"))
                for value in _array(combined, "responses")
            ),
        )
    return fixes


def _with_id_fixes(
    combined: dict[str, object] | None, fixes: tuple[StudentIdFix, ...]
) -> dict[str, object] | None:
    if combined is None or not fixes:
        return combined
    responses = tuple(
        EffectiveResponse.from_dict(_mapping(value)) for value in _array(combined, "responses")
    )
    shown = apply_id_fixes(responses, fixes)
    return {**combined, "responses": [item.to_dict() for item in shown]}


def _page_work_item_id(page: AutomaticPage | _ReviewGeometryPage) -> str:
    return page.page_ref.work_item_id if isinstance(page, AutomaticPage) else page.work_item_id


def _validate_xlsx(path: Path) -> None:
    """Reject a partially-written or non-workbook ZIP before it reaches a manifest."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if "[Content_Types].xml" not in names or "xl/workbook.xml" not in names:
                raise ValueError("XLSX structural entries are absent")
            if archive.testzip() is not None:
                raise ValueError("XLSX contains corrupt member data")
    except (OSError, zipfile.BadZipFile) as error:
        raise ValueError("XLSX structural validation failed") from error


def _projection(request: GenerationMaterializationInput) -> EffectiveResponseProjection | None:
    semantic = request.mutation.semantic_inputs
    projection = request.mutation.projection_request
    if projection is None and isinstance(semantic, RecognitionSemanticView):
        projection = EffectiveResponseProjection(
            tuple(
                page
                for page in semantic.pages
                if page.processing_status.value in {"processed", "needs_manual_review"}
            ),
            (),
            (),
        )
    return projection


def _projection_envelope(
    request: GenerationMaterializationInput, projection: EffectiveResponseProjection
) -> dict[str, object]:
    parent = request.parent_manifest
    return {
        "schema_version": 1,
        "base_snapshot": {
            "session_id": parent.session_id,
            "revision": parent.revision,
            "generation_id": parent.generation_id,
            "manifest_sha256": request.parent_manifest_sha256,
        },
        "base_response_ids": list(parent.base_response_ids),
        "projection": {
            "automatic_pages": [page.to_dict() for page in projection.automatic_pages],
            "imported_responses": [row.to_dict() for row in projection.imported_responses],
            "corrections": [draft.to_dict() for draft in projection.corrections],
        },
    }


def _manifest_declares(manifest: SessionManifest, path: str) -> bool:
    return any(item.path == path for item in manifest.files)


def _read_parent_correction_state(
    request: GenerationMaterializationInput,
    parent: dict[str, object] | None,
    projection: EffectiveResponseProjection | None,
) -> CorrectionState | None:
    """Read new correction authority or adapt only a verified older format.

    A missing file named by the manifest is corruption, not an invitation to
    manufacture legacy history.  The adapter is intentionally limited to the
    compact fixed20 shape: canonical graded responses without an old projection
    or correction-event authority.
    """
    path = request.parent_generation / "correction_state.json"
    declared = _manifest_declares(request.parent_manifest, "correction_state.json")
    if declared != path.is_file():
        raise ValueError("declared correction state is missing or unlisted")
    if declared:
        try:
            state = CorrectionState.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError("committed correction state is corrupt") from error
        if (
            state.snapshot_revision != request.parent_manifest.revision
            or state.snapshot_generation_id != request.parent_manifest.generation_id
            or state.baseline_snapshot_revision > request.parent_manifest.revision
            or (
                state.baseline_snapshot_revision == request.parent_manifest.revision
                and state.baseline_snapshot_generation_id != request.parent_manifest.generation_id
            )
            or any(
                event.session_id != request.parent_manifest.session_id
                or event.expected_base_revision < state.baseline_snapshot_revision
                or event.expected_base_revision >= event.committed_revision
                or event.committed_revision > request.parent_manifest.revision
                for event in state.events
            )
        ):
            raise ValueError("committed correction state binding is invalid")
        return state
    if parent is None:
        return None
    if projection is not None:
        base_projection = EffectiveResponseProjection(
            projection.automatic_pages, projection.imported_responses, ()
        )
        baseline = project_effective_responses(
            base_projection,
            session_id=request.parent_manifest.session_id,
            expected_base_revision=request.parent_manifest.revision,
        )
        if isinstance(baseline, Err):
            raise ValueError("legacy correction baseline is invalid")
        events = _read_correction_events(request.parent_generation, request.parent_manifest)
        if projection.corrections and not events:
            raise ValueError("legacy correction authority events are absent")
        state = CorrectionState(
            1,
            request.parent_manifest.revision,
            request.parent_manifest.generation_id,
            request.parent_manifest.revision,
            request.parent_manifest.generation_id,
            baseline.value,
            events,
            True,
            "effective-baseline",
        )
        current = project_correction_state(state, session_id=request.parent_manifest.session_id)
        canonical = tuple(
            EffectiveResponse.from_dict(_mapping(value))
            for value in _array(parent, "responses")
        )
        if isinstance(current, Err) or current.value != canonical:
            raise ValueError("legacy correction state does not match canonical responses")
        return state
    events = _read_correction_events(request.parent_generation, request.parent_manifest)
    if events:
        raise ValueError("compact legacy correction events lack their declared baseline")
    if request.parent_manifest.state.value not in {"graded", "finalized"}:
        return None
    compact_baseline = tuple(
        EffectiveResponse.from_dict(_mapping(value)) for value in _array(parent, "responses")
    )
    return CorrectionState(
        1,
        request.parent_manifest.revision,
        request.parent_manifest.generation_id,
        request.parent_manifest.revision,
        request.parent_manifest.generation_id,
        compact_baseline,
        (),
        False,
        "legacy-fixed20",
    )


def _target_correction_state(
    request: GenerationMaterializationInput,
    parent: CorrectionState | None,
    combined_parent: dict[str, object] | None,
    parent_projection: EffectiveResponseProjection | None,
) -> CorrectionState | None:
    operation = request.mutation.operation_kind
    if operation is OperationKind.RECOGNIZE:
        return None
    state = parent
    if state is None and operation in (OperationKind.REGRADE, OperationKind.FINALIZE):
        # A newly graded recognised generation receives the first explicit
        # effective baseline.  If no projection existed, the compact adapter
        # above would already have supplied a fixed20 baseline.
        if combined_parent is None or parent_projection is None:
            raise ValueError("grading generation lacks correction baseline authority")
        state = _read_parent_correction_state(request, combined_parent, parent_projection)
    if state is None:
        return None
    if operation is not OperationKind.CORRECT:
        return state
    semantic = request.mutation.semantic_inputs
    if not isinstance(semantic, CorrectionSemanticView):
        raise ValueError("correction mutation lacks typed edits")
    events = state.events + tuple(
        CorrectionEvent(
            1,
            str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{request.mutation.session_id}:{request.mutation.operation_id}:{position}",
                )
            ),
            request.mutation.session_id,
            draft.work_item_id,
            draft.target_kind,
            draft.target_key,
            request.parent_manifest.revision,
            draft.before,
            draft.after,
            draft.reason,
            "local",
            request.record.updated_at,
            request.record.revision,
            f"{request.mutation.operation_id}:{position}",
        )
        for position, draft in enumerate(semantic.corrections)
    )
    drafts = tuple(
        CorrectionDraft(
            event.work_item_id,
            event.target_kind,
            event.target_key,
            event.before,
            event.after,
            event.reason,
        )
        for event in events
    )
    validated = validate_correction_event_history(
        events,
        drafts,
        session_id=request.mutation.session_id,
        expected_new_base_revision=request.parent_manifest.revision,
    )
    if isinstance(validated, Err):
        raise ValueError("correction state event authority is invalid")
    return CorrectionState(
        state.schema_version,
        state.snapshot_revision,
        state.snapshot_generation_id,
        state.baseline_snapshot_revision,
        state.baseline_snapshot_generation_id,
        state.baseline_responses,
        events,
        state.history_complete,
        state.source_kind,
    )


def _read_parent_projection(
    generation: Path, manifest: SessionManifest
) -> EffectiveResponseProjection | None:
    path = generation / "projection_request.json"
    declared = _manifest_declares(manifest, "projection_request.json")
    if declared != path.is_file():
        raise ValueError("declared projection inputs are missing or unlisted")
    if not declared:
        return None
    try:
        document = _mapping(json.loads(path.read_text(encoding="utf-8")))
        if (
            set(document) != {"schema_version", "base_snapshot", "base_response_ids", "projection"}
            or document["schema_version"] != 1
        ):
            raise ValueError("projection request envelope is invalid")
        base_snapshot_value = document["base_snapshot"]
        base_snapshot = (
            None if base_snapshot_value is None else _mapping(base_snapshot_value)
        )
        if base_snapshot is not None and set(base_snapshot) != {
            "session_id",
            "revision",
            "generation_id",
            "manifest_sha256",
        }:
            raise ValueError("projection base snapshot is invalid")
        base_response_ids = _list(document["base_response_ids"])
        if not all(isinstance(item, str) for item in base_response_ids):
            raise ValueError("projection base response IDs are invalid")
        if (
            (
                base_snapshot is None
                and (
                    manifest.parent_revision is not None
                    or manifest.parent_generation_id is not None
                    or manifest.parent_manifest_sha256 is not None
                )
            )
            or (
                base_snapshot is not None
                and (
                    base_snapshot["session_id"] != manifest.session_id
                    or base_snapshot["revision"] != manifest.parent_revision
                    or base_snapshot["generation_id"] != manifest.parent_generation_id
                    or base_snapshot["manifest_sha256"] != manifest.parent_manifest_sha256
                )
            )
            or tuple(sorted(base_response_ids, key=lambda item: str(item).encode()))
            != manifest.base_response_ids
        ):
            raise ValueError("projection base snapshot does not match parent lineage")
        payload = _mapping(document["projection"])
        if set(payload) != {"automatic_pages", "imported_responses", "corrections"}:
            raise ValueError("projection request fields are invalid")
        return EffectiveResponseProjection(
            tuple(
                AutomaticPage.from_dict(_mapping(page))
                for page in _list(payload["automatic_pages"])
            ),
            tuple(
                ImportedResponseRef.from_dict(_mapping(row))
                for row in _list(payload["imported_responses"])
            ),
            tuple(
                CorrectionDraft.from_dict(_mapping(draft))
                for draft in _list(payload["corrections"])
            ),
        )
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError("committed projection inputs are corrupt") from error


def _read_review_geometry(
    generation: Path, manifest: SessionManifest
) -> tuple[_ReviewGeometryPage, ...]:
    path = generation / "review_geometry.json"
    declared = _manifest_declares(manifest, "review_geometry.json")
    if declared != path.is_file():
        raise ValueError("declared review geometry is missing or unlisted")
    if not declared:
        return ()
    try:
        document = _mapping(json.loads(path.read_text(encoding="utf-8")))
        if set(document) != {"schema_version", "pages"} or document["schema_version"] != 1:
            raise ValueError("review geometry envelope is invalid")
        pages = tuple(_ReviewGeometryPage.from_dict(item) for item in _list(document["pages"]))
        if len({page.work_item_id for page in pages}) != len(pages):
            raise ValueError("review geometry work items are duplicated")
        return pages
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError("committed review geometry is corrupt") from error


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("projection JSON array is invalid")
    return value


def _validate_parent_projection(
    request: GenerationMaterializationInput,
    parent: dict[str, object] | None,
    projection: EffectiveResponseProjection | None,
) -> None:
    if projection is None:
        return
    if parent is None:
        raise ValueError("projection parent lacks canonical inputs")
    from omr_grader.domain.corrections import project_effective_responses

    responses = project_effective_responses(
        projection,
        session_id=request.parent_manifest.session_id,
        expected_base_revision=request.parent_manifest.revision,
    )
    if isinstance(responses, Err):
        raise ValueError("committed parent projection is invalid")
    canonical = tuple(
        EffectiveResponse.from_dict(_mapping(value)) for value in _array(parent, "responses")
    )
    if (
        responses.value != canonical
        or tuple(sorted((item.work_item_id for item in responses.value), key=str.encode))
        != request.parent_manifest.base_response_ids
    ):
        raise ValueError("committed parent projection does not match canonical authority")


def _validate_projection_lineage(
    request: GenerationMaterializationInput,
    parent: EffectiveResponseProjection | None,
    projection: EffectiveResponseProjection | None,
) -> None:
    operation = request.mutation.operation_kind
    if operation is OperationKind.RECOGNIZE:
        return
    if operation in (OperationKind.CORRECT, OperationKind.REGRADE, OperationKind.FINALIZE):
        if operation is OperationKind.CORRECT:
            # New correction-state generations deliberately avoid recreating a
            # discarded AutomaticPage projection.  Retained legacy projections,
            # when supplied, still receive their old lineage validation.
            if projection is None:
                return
            if parent is None:
                raise ValueError("correction projection lacks parent authority")
            semantic = request.mutation.semantic_inputs
            prefix = len(parent.corrections)
            delta = projection.corrections[prefix:]
            if (
                projection.automatic_pages != parent.automatic_pages
                or projection.imported_responses != parent.imported_responses
                or projection.corrections[:prefix] != parent.corrections
                or not delta
                or type(semantic) is not CorrectionSemanticView
                or semantic.corrections != delta
            ):
                raise ValueError("correction projection is not parent authority plus exact delta")
        elif projection is not None and projection != parent:
            raise ValueError("lifecycle projection must exactly preserve parent authority")


def _read_correction_events(
    generation: Path, manifest: SessionManifest
) -> tuple[CorrectionEvent, ...]:
    path = generation / "correction_events.json"
    declared = _manifest_declares(manifest, "correction_events.json")
    if declared != path.is_file():
        raise ValueError("declared correction events are missing or unlisted")
    if not declared:
        return ()
    try:
        document = _mapping(json.loads(path.read_text(encoding="utf-8")))
        if set(document) != {"schema_version", "events"} or document["schema_version"] != 1:
            raise ValueError("correction event envelope is invalid")
        return tuple(
            CorrectionEvent.from_dict(_mapping(value)) for value in _list(document["events"])
        )
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError("committed correction events are corrupt") from error


def _materialize_correction_events(
    request: GenerationMaterializationInput,
    state: CorrectionState | None,
) -> None:
    if state is None or not state.events:
        return
    drafts = tuple(
        CorrectionDraft(
            event.work_item_id,
            event.target_kind,
            event.target_key,
            event.before,
            event.after,
            event.reason,
        )
        for event in state.events
    )
    validated = validate_correction_event_history(state.events, drafts, session_id=request.mutation.session_id)
    if isinstance(validated, Err):
        raise ValueError("correction event authority does not match target projection")
    request.token.write_json(
        "correction_events.json",
        {"schema_version": 1, "events": [event.to_dict() for event in state.events]},
    )


def _combined(
    request: GenerationMaterializationInput,
    parent: dict[str, object] | None,
    projection: EffectiveResponseProjection | None,
    correction_state: CorrectionState | None,
) -> dict[str, object] | None:
    semantic = request.mutation.semantic_inputs
    if request.mutation.operation_kind is OperationKind.FINALIZE and (
        parent is None or parent.get("scores") is None
    ):
        raise ValueError("score-bearing lifecycle generation requires canonical parent scores")
    if request.mutation.operation_kind is OperationKind.CORRECT:
        if correction_state is None:
            raise ValueError("correction generation lacks correction state authority")
        corrected = project_correction_state(correction_state, session_id=request.mutation.session_id)
        if isinstance(corrected, Err):
            raise ValueError("correction state cannot reproduce effective responses")
        effective_responses = corrected.value
    elif projection is None:
        if parent is None:
            return None
        effective_responses = tuple(
            EffectiveResponse.from_dict(_mapping(value)) for value in _array(parent, "responses")
        )
    else:
        from omr_grader.domain.corrections import project_effective_responses

        responses = project_effective_responses(
            projection,
            session_id=request.mutation.session_id,
            expected_base_revision=request.parent_manifest.revision,
        )
        if isinstance(responses, Err):
            raise ValueError("effective-response projection is invalid")
        effective_responses = responses.value
    roster = _object(parent, "roster") if parent is not None else None
    if roster is None and isinstance(semantic, RecognitionSemanticView):
        roster = semantic.roster.to_dict()
    if roster is None:
        raise ValueError("required pinned roster input is absent")
    answer_key = (
        semantic.answer_key.to_dict()
        if isinstance(semantic, GradingSemanticView)
        else (
            _object(parent, "answer_key") if parent is not None and "answer_key" in parent else None
        )
    )
    scores: object
    if request.mutation.operation_kind in (
        OperationKind.CORRECT,
        OperationKind.REGRADE,
        OperationKind.FINALIZE,
    ):
        if answer_key is None:
            raise ValueError("required pinned grading answer key is absent")
        key = AnswerKeySnapshot.from_dict(answer_key)
        recomputed = score_effective(ScoreInput(effective_responses, key))
        if isinstance(semantic, GradingSemanticView):
            if semantic.scores is None:
                raise ValueError("score-bearing grading generation requires typed scores")
            if semantic.scores != recomputed:
                raise ValueError("typed scores do not match recomputed scores")
        scores = _score_set_wire(recomputed)
    else:
        scores = parent.get("scores") if parent else None
    failures = parent.get("failures", []) if parent else []
    return {
        "session": request.record.to_dict(),
        "roster": roster,
        "responses": [item.to_dict() for item in effective_responses],
        "scores": scores,
        "answer_key": answer_key,
        "failures": failures,
    }


def _validate_parent_combined(parent: dict[str, object], manifest: SessionManifest) -> None:
    if set(parent) != {"session", "roster", "responses", "scores", "answer_key", "failures"}:
        raise ValueError("canonical parent combined envelope is invalid")
    record = SessionRecord.from_dict(_object(parent, "session"))
    if (
        record.session_id != manifest.session_id
        or record.revision != manifest.revision
        or record.state is not manifest.state
    ):
        raise ValueError("parent combined session identity mismatch")
    scores = parent["scores"]
    if scores is not None:
        responses = tuple(
            EffectiveResponse.from_dict(_mapping(value)) for value in _array(parent, "responses")
        )
        answer_key = AnswerKeySnapshot.from_dict(_object(parent, "answer_key"))
        recomputed = _score_set_wire(score_effective(ScoreInput(responses, answer_key)))
        if with_rounded_average(scores) != recomputed:
            raise ValueError("canonical parent scores do not match recomputed scores")


def _score_rows(value: object) -> dict[str, tuple[str | None, int | None]]:
    if not isinstance(value, Mapping):
        return {}
    rows = value.get("rows")
    if not isinstance(rows, list):
        return {}
    result: dict[str, tuple[str | None, int | None]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("work_item_id"), str):
            raise ValueError("canonical score row is invalid")
        score = row.get("score")
        rank = row.get("rank")
        if score is not None and not isinstance(score, str):
            raise ValueError("canonical score is invalid")
        if rank is not None and type(rank) is not int:
            raise ValueError("canonical rank is invalid")
        if row["work_item_id"] in result:
            raise ValueError("duplicate canonical score row")
        result[row["work_item_id"]] = (score, rank)
    return result


def _read_combined(generation: Path) -> dict[str, object] | None:
    path = generation / "semantic_inputs.json"
    if not path.is_file():
        return None
    try:
        payload = _mapping(json.loads(path.read_text(encoding="utf-8")))
        if set(payload) != {"combined"}:
            raise ValueError("semantic input envelope is invalid")
        return _object(payload, "combined")
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError("committed semantic inputs are corrupt") from error


def _mapping(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise ValueError("combined JSON value is invalid")
    return {key: item for key, item in value.items() if isinstance(key, str)}


def _grading_envelope(
    operation: OperationKind, combined: dict[str, object]
) -> tuple[AnswerKeySnapshot, ScoreSet]:
    if operation in (
        OperationKind.CORRECT,
        OperationKind.REGRADE,
        OperationKind.FINALIZE,
        OperationKind.FIX_STUDENT_ID,
    ):
        key = AnswerKeySnapshot.from_dict(_object(combined, "answer_key"))
        responses = tuple(
            EffectiveResponse.from_dict(_mapping(value)) for value in _array(combined, "responses")
        )
        recomputed = score_effective(ScoreInput(responses, key))
        if _object(combined, "scores") != _score_set_wire(recomputed):
            raise ValueError("canonical scores do not match recomputed scores")
        return key, recomputed
    raise ValueError("required pinned grading inputs are absent")


def _score_set_wire(scores: ScoreSet) -> dict[str, object]:
    statistics = scores.statistics
    return {
        "maximum_score": str(scores.maximum_score),
        "rows": [
            {
                "work_item_id": row.work_item_id,
                "score": None if row.score is None else str(row.score),
                "rank": row.rank,
            }
            for row in scores.rows
        ],
        "statistics": {
            "participant_count": statistics.participant_count,
            "average_score": (
                None if statistics.average_score is None else str(statistics.average_score)
            ),
            "highest_score": (
                None if statistics.highest_score is None else str(statistics.highest_score)
            ),
            "lowest_score": None
            if statistics.lowest_score is None
            else str(statistics.lowest_score),
        },
    }


def _object(value: Mapping[str, object], key: str) -> dict[str, object]:
    item = value.get(key)
    if not isinstance(item, dict):
        raise ValueError(f"combined {key} is absent")
    return item


def _array(value: Mapping[str, object], key: str) -> list[object]:
    item = value.get(key)
    if not isinstance(item, list):
        raise ValueError(f"combined {key} is absent")
    return item
