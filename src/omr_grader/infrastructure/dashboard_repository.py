"""Lease-backed dashboard cache adapter.

The index is strictly a disposable projection; all rebuild input is supplied as live
committed leases by the owning store adapter.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from omr_grader.application.dto import SnapshotRequest
from omr_grader.application.ports import CommittedSnapshotLease, InternalSessionCoordinator
from omr_grader.domain.enums import SnapshotPurpose
from omr_grader.domain.errors import Err, ErrorInfo, Ok, Result
from omr_grader.domain.models import (
    DashboardIndexEntry,
    SessionRecord,
    validate_portable_component,
)
from omr_grader.domain.score_average import round_average
from omr_grader.infrastructure.dashboard_index import (
    ActiveLeaseDiscovery,
    DashboardIndexBuild,
    EntryProjector,
    build_dashboard_index,
    rebuild_dashboard_index,
)


@dataclass(frozen=True, slots=True)
class DashboardListing:
    entries: tuple[DashboardIndexEntry, ...]
    warnings: tuple[ErrorInfo, ...] = ()


def _error(code: str, reason: str) -> Err:
    return Err((ErrorInfo(code, f"error.{code.lower()}", context={"reason": reason}),))


def project_trash_entry(lease: CommittedSnapshotLease) -> Result[DashboardIndexEntry]:
    """Project a trashed session; older trash folders are named by session ID."""
    return project_dashboard_entry(lease, trash=True)


def project_dashboard_entry(
    lease: CommittedSnapshotLease, *, trash: bool = False
) -> Result[DashboardIndexEntry]:
    """Project metadata from an allowlisted generation control payload."""
    try:
        ref = lease.snapshot_ref
        semantic = _semantic_statistics(lease)
        location = _location(lease, trash=trash)
        if semantic is None or location is None:
            return _error("DASHBOARD_SESSION_INVALID", "커밋된 세션 교차 참조가 올바르지 않습니다.")
        record, participant_count, average, highest, lowest = semantic
        if record.session_id != ref.session_id or record.revision != ref.revision:
            return _error(
                "DASHBOARD_SESSION_INVALID", "세션 메타데이터가 스냅샷과 일치하지 않습니다."
            )
        display_folder = location
        return Ok(
            DashboardIndexEntry(
                ref.session_id,
                ref.revision,
                ref.generation_id,
                ref.manifest_sha256,
                display_folder,
                record.exam_name,
                record.exam_year,
                record.exam_term,
                record.state,
                record.graded_at,
                participant_count,
                average,
                highest,
                lowest,
                lease.manifest.summary.manual_review,
                record.created_at,
            )
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return _error("DASHBOARD_SESSION_INVALID", "세션 메타데이터가 올바르지 않습니다.")


def read_dashboard_entry(
    coordinator: InternalSessionCoordinator, session_id: str, revision: int
) -> Result[DashboardIndexEntry]:
    """One exam's list row without reading the other exams."""
    opened = coordinator.open_committed_snapshot(
        SnapshotRequest(session_id, revision, SnapshotPurpose.COMBINED)
    )
    if isinstance(opened, Err):
        return opened
    try:
        return project_dashboard_entry(opened.value)
    finally:
        opened.value.close()


def _semantic_statistics(
    lease: CommittedSnapshotLease,
) -> tuple[SessionRecord, int, str | None, str | None, str | None] | None:
    source = lease.open_allowlisted("semantic_inputs.json")
    if isinstance(source, Err):
        return None
    try:
        with source.value:
            envelope = _mapping(json.load(source.value))
        if set(envelope) != {"combined"}:
            return None
        combined = _mapping(envelope["combined"])
        session = _mapping(combined["session"])
        record = SessionRecord.from_dict(session)
        ref = lease.snapshot_ref
        if record.session_id != ref.session_id or record.revision != ref.revision:
            return None
        scores = combined.get("scores")
        if scores is None:
            return (record, 0, None, None, None)
        score_set = _mapping(scores)
        statistics = _mapping(score_set["statistics"])
        count = statistics.get("participant_count")
        average = statistics.get("average_score")
        highest = statistics.get("highest_score")
        lowest = statistics.get("lowest_score")
        values = (average, highest, lowest)
        if type(count) is not int or count < 0:
            return None
        if count == 0:
            return (record, 0, None, None, None) if values == (None, None, None) else None
        if not (isinstance(average, str) and isinstance(highest, str) and isinstance(lowest, str)):
            return None
        parsed = (Decimal(average), Decimal(highest), Decimal(lowest))
        if any(value < 0 for value in parsed) or not parsed[2] <= parsed[0] <= parsed[1]:
            return None
        return (record, count, format(round_average(parsed[0]), "f"), highest, lowest)
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


def _location(lease: CommittedSnapshotLease, *, trash: bool = False) -> str | None:
    """Read only the session-local metadata bound to the pinned generation identity."""
    try:
        session = Path(lease.root_path).parent.parent
        if Path(lease.root_path).parent.name != "generations":
            return None
        payload = _mapping(json.loads((session / "LOCATION.json").read_text(encoding="utf-8")))
        display_name = payload.get("display_name")
        if (
            payload.get("schema_version") != 1
            or payload.get("session_id") != lease.snapshot_ref.session_id
            or not isinstance(display_name, str)
            or not validate_portable_component(display_name)
        ):
            return None
        if session.name != display_name and not (
            trash and session.name == lease.snapshot_ref.session_id
        ):
            # Renamed in Explorer: a writable store records the new name as it lists, and a
            # read-only one cannot, so the folder is listed under the name it has now.
            validate_portable_component(session.name)
            return session.name
        return display_name
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise ValueError("session payload is not an object")
    return {key: item for key, item in value.items() if isinstance(key, str)}


def trash_lister(
    discover_trash_leases: ActiveLeaseDiscovery,
) -> Callable[[], Result[tuple[DashboardIndexEntry, ...]]]:
    """List the trashed sessions the way the dashboard lists active ones."""

    def list_entries() -> Result[tuple[DashboardIndexEntry, ...]]:
        discovered = discover_trash_leases()
        if isinstance(discovered, Err):
            return discovered
        built = build_dashboard_index(discovered.value, project_trash_entry)
        if isinstance(built, Err):
            return built
        warnings = (*discovered.warnings, *built.value.quarantined)
        return Ok(built.value.record.entries, warnings)

    return list_entries


class DashboardRepository:
    """Read cache when sound, otherwise rebuild from store-owned active leases."""

    def __init__(
        self,
        index_path: str | Path,
        discover_active_leases: ActiveLeaseDiscovery,
        *,
        projector: EntryProjector = project_dashboard_entry,
        list_trash_entries: Callable[[], Result[tuple[DashboardIndexEntry, ...]]] | None = None,
        index_writable: bool = True,
    ) -> None:
        self._index_path = Path(index_path)
        self._index_writable = index_writable
        self._discover = discover_active_leases
        self._projector = projector
        self._list_trash_entries = list_trash_entries

    def list_active(self) -> Result[DashboardListing]:
        # A cache cannot establish that it still represents CURRENT. Rebuild from
        # committed leases, retaining index replacement failures as warnings.
        rebuilt = self.rebuild_index()
        if isinstance(rebuilt, Err):
            return rebuilt
        return Ok(
            DashboardListing(rebuilt.value.record.entries, rebuilt.value.quarantined),
            rebuilt.value.quarantined,
        )

    def list_trash(self) -> Result[DashboardListing]:
        if self._list_trash_entries is None:
            return Ok(DashboardListing(()))
        rows = self._list_trash_entries()
        if isinstance(rows, Err):
            return rows
        return Ok(DashboardListing(rows.value, rows.warnings), rows.warnings)

    def rebuild_index(self) -> Result[DashboardIndexBuild]:
        return rebuild_dashboard_index(
            self._discover, self._projector, self._index_path, writable=self._index_writable
        )


__all__ = [
    "DashboardListing",
    "DashboardRepository",
    "project_dashboard_entry",
    "project_trash_entry",
    "read_dashboard_entry",
    "trash_lister",
]
