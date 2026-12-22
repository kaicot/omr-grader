"""Rosters of earlier exams, offered again for a new scan.

Nothing is stored for this: every exam already holds the roster it was scanned with, and a
roster leaves the list with its last exam.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from omr_grader.application.dto import SnapshotRequest
from omr_grader.domain.enums import RosterSnapshotKind, SnapshotPurpose
from omr_grader.domain.errors import Err, ErrorInfo, Ok, Result
from omr_grader.domain.models import RosterSnapshot
from omr_grader.infrastructure.session_store import SessionStore

# ``ScanCommand.roster_path`` names a file, or an exam whose roster is used again.
EXAM_ROSTER_PREFIX = "exam:"


@dataclass(frozen=True, slots=True)
class RosterChoice:
    """One distinct roster, under the newest exam that used it."""

    session_id: str
    exam_name: str
    students: int
    created_at: str
    # How many exams used this roster.
    exams: int


def list_exam_rosters(data_dir: Path) -> tuple[RosterChoice, ...]:
    """Distinct rosters, newest exam first; an exam that cannot be read is left out.

    A quick look for choosing only: the chosen exam is opened and checked like any other.
    """
    newest: dict[tuple[tuple[str, str], ...], RosterChoice] = {}
    exams: dict[tuple[tuple[str, str], ...], int] = {}
    for folder in data_dir.iterdir() if data_dir.is_dir() else ():
        try:
            pointer = _mapping(json.loads((folder / "CURRENT.json").read_text(encoding="utf-8")))
            generation = folder.joinpath(*str(pointer["generation_relpath"]).split("/"))
            document = json.loads((generation / "semantic_inputs.json").read_text(encoding="utf-8"))
            combined = _mapping(_mapping(document)["combined"])
            roster, session = _mapping(combined["roster"]), _mapping(combined["session"])
            rows = roster["rows"]
            if roster["snapshot_kind"] != RosterSnapshotKind.WORKBOOK.value or not isinstance(rows, list):
                continue
            students = tuple(
                sorted((str(row["student_id"]), str(row["name"])) for row in rows if row["student_id"])
            )
            choice = RosterChoice(
                str(session["session_id"]),
                str(session["exam_name"]),
                len({student_id for student_id, _ in students}),
                str(session["created_at"]),
                1,
            )
        except (OSError, KeyError, TypeError, ValueError):
            continue
        if not students:
            continue
        exams[students] = exams.get(students, 0) + 1
        if students not in newest or newest[students].created_at < choice.created_at:
            newest[students] = choice
    return tuple(
        RosterChoice(item.session_id, item.exam_name, item.students, item.created_at, exams[key])
        for key, item in sorted(newest.items(), key=lambda pair: pair[1].created_at, reverse=True)
    )


def read_exam_roster(store: SessionStore, session_id: str) -> Result[RosterSnapshot]:
    """The roster of one exam, from its checked current record."""
    opened = store.open_committed_snapshot(
        SnapshotRequest(session_id, None, SnapshotPurpose.COMBINED)
    )
    if isinstance(opened, Err):
        return _error()
    try:
        source = opened.value.open_allowlisted("semantic_inputs.json")
        if isinstance(source, Err):
            return _error()
        with source.value:
            combined = _mapping(_mapping(json.load(source.value))["combined"])
        return Ok(RosterSnapshot.from_dict(_mapping(combined["roster"])))
    except (OSError, KeyError, TypeError, ValueError):
        return _error()
    finally:
        opened.value.close()


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError("exam record is not an object")
    return value


def _error() -> Err:
    reason = (
        "고른 시험의 명단을 읽지 못했습니다. 시험이 지워졌는지 확인하고 명단을 다시 고르세요."
        " 명단 없이도 인식할 수 있습니다."
    )
    return Err(
        (ErrorInfo("EXAM_ROSTER_UNAVAILABLE", "error.exam_roster_unavailable", "roster_path", {"reason": reason}),)
    )


__all__ = ["EXAM_ROSTER_PREFIX", "RosterChoice", "list_exam_rosters", "read_exam_roster"]
