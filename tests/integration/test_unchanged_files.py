"""Listing exams does not read unchanged files again; opening an exam still checks them all."""

from __future__ import annotations

import json
import os
import time
from uuid import uuid4

import pytest

from omr_grader.application.dto import SnapshotRequest
from omr_grader.domain.enums import SnapshotPurpose
from omr_grader.domain.errors import Err, Ok
from omr_grader.infrastructure import session_store
from omr_grader.infrastructure.dashboard_repository import DashboardRepository, read_dashboard_entry
from omr_grader.infrastructure.detail_repository import DetailRepository
from omr_grader.infrastructure.result_layout import SCORE_IMAGE_DIR
from tests.helpers.graded_exam import graded_exam


@pytest.fixture
def exam(tmp_path):
    made = graded_exam(tmp_path, questions=40)
    # The files were written seconds ago; an exam from yesterday is the common case.
    old = time.time() - 86_400
    for path in made.folder.rglob("*"):
        if path.is_file():
            os.utime(path, (old, old))
    return made


def _listed(exam) -> int:
    repository = DashboardRepository(
        exam.store.root / "dashboard_index.json", exam.store.discover_active_committed_leases
    )
    listing = repository.list_active()
    assert isinstance(listing, Ok)
    return len(listing.value.entries)


def _open(exam):
    return exam.coordinator.open_committed_snapshot(
        SnapshotRequest(exam.session_id, None, SnapshotPurpose.DETAIL)
    )


def _swap_one_byte(path) -> None:
    data = bytearray(path.read_bytes())
    data[-1] ^= 1
    path.write_bytes(bytes(data))


def test_the_second_listing_reads_no_exam_file_again(exam, monkeypatch):
    assert _listed(exam) == 1
    hashed = []
    real = session_store._sha
    monkeypatch.setattr(session_store, "_sha", lambda path: hashed.append(path) or real(path))

    assert _listed(exam) == 1
    assert hashed == []

    opened = _open(exam)
    assert isinstance(opened, Ok)
    opened.value.close()
    assert hashed  # opening checks every file


def test_a_changed_file_is_noticed_in_the_list_by_size_or_time(exam):
    image = next((exam.folder / SCORE_IMAGE_DIR).rglob("*.jpg"))
    original = image.read_bytes()
    assert _listed(exam) == 1

    _swap_one_byte(image)  # same size, new modification time
    assert _listed(exam) == 0
    image.write_bytes(original)
    assert _listed(exam) == 1
    image.unlink()
    assert _listed(exam) == 0


def test_damage_that_keeps_size_and_time_is_found_when_the_exam_is_opened(exam):
    assert _listed(exam) == 1
    image = next((exam.folder / SCORE_IMAGE_DIR).rglob("*.jpg"))
    before = image.stat()
    _swap_one_byte(image)
    os.utime(image, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert _listed(exam) == 1
    assert isinstance(_open(exam), Err)
    # Once found, the list leaves it out too.
    assert _listed(exam) == 0


def test_a_file_written_a_moment_ago_is_not_trusted_yet(exam):
    image = next((exam.folder / SCORE_IMAGE_DIR).rglob("*.jpg"))
    os.utime(image)
    assert _listed(exam) == 1
    assert str(image) not in exam.store._verified


def test_one_exam_is_projected_without_the_list(exam):
    entry = read_dashboard_entry(exam.coordinator, exam.session_id, exam.revision)
    assert isinstance(entry, Ok)
    details = DetailRepository(exam.coordinator)
    opened = details.open_detail(exam.session_id, exam.revision)
    assert isinstance(opened, Ok)
    handle, _ = opened.value
    assert details.dashboard_entry(handle.handle_id) == entry
    details.close_detail(handle.handle_id)
    assert isinstance(details.dashboard_entry(handle.handle_id), Err)
    assert isinstance(read_dashboard_entry(exam.coordinator, uuid4().hex, 1), Err)


def test_a_graded_exam_stores_its_geometry_once_and_the_detail_page_still_gets_it(exam):
    assert isinstance(exam.regrade(), Ok)  # reads the geometry file back
    (generation,) = (exam.folder / "generations").iterdir()
    geometry = json.loads((generation / "review_geometry.json").read_text("utf-8"))["pages"]
    (path,) = (generation / "details").iterdir()
    assert "review_geometry" not in json.loads(path.read_text("utf-8"))["payload"]

    details = DetailRepository(exam.coordinator)
    opened = details.open_detail(exam.session_id, exam.revision)
    assert isinstance(opened, Ok)
    handle, (row,) = opened.value
    loaded = details.load_work_item(handle.handle_id, row.work_item_id)
    assert isinstance(loaded, Ok)
    assert loaded.value.payload["review_geometry"] == geometry[0]
    assert loaded.value.image
    details.close_detail(handle.handle_id)
