"""4.10.0: sample pages are read in worker processes, with the same decision as before."""

from __future__ import annotations

from dataclasses import replace

import pytest

from omr_grader.bootstrap import bootstrap
from omr_grader.domain.errors import Ok
from omr_grader.infrastructure import form_detection
from omr_grader.infrastructure.form_detection import FormDetector
from omr_grader.infrastructure.paths import ManagedPaths
from omr_grader.infrastructure.profile_store import ProfileStore
from tests.helpers.omr_engine import reference_sheet
from tests.helpers.pdf_writer import write_pdf


@pytest.fixture
def profiles(tmp_path) -> ProfileStore:
    (tmp_path / "root").mkdir()
    outcome = bootstrap(ManagedPaths.from_root(tmp_path / "root"))
    assert isinstance(outcome, Ok)
    return ProfileStore(outcome.value.paths, outcome.value.capability_token)


def test_workers_reach_the_same_decision_and_report_every_page(profiles, tmp_path) -> None:
    pdf = str(write_pdf(tmp_path / "scan.pdf", [reference_sheet().image] * 3))
    alone = FormDetector(profiles)
    together = replace(alone, parallel=lambda: True)

    seen: list[tuple[int, int]] = []
    for _ in range(2):  # a new form first, then the saved one
        seen.clear()
        expected = alone.detect((pdf,))
        assert isinstance(expected, Ok)
        assert together.detect((pdf,), lambda done, total: seen.append((done, total))) == expected
        assert seen == [(1, 3), (2, 3), (3, 3)]
        if expected.value.generated_profile is not None:
            saved = profiles.save_generated(
                expected.value.generated_profile, expected.value.suggested_filename
            )
            assert isinstance(saved, Ok)
    assert expected.value.profile_filename is not None


def test_a_page_a_worker_could_not_read_is_read_again_alone(profiles, tmp_path, monkeypatch) -> None:
    pdf = str(write_pdf(tmp_path / "scan.pdf", [reference_sheet().image] * 3))
    expected = FormDetector(profiles).detect((pdf,))

    class Starved:
        def __init__(self, _count, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def map(self, function, items):
            return [(None, None) if index else function(item) for index, item in enumerate(items)]

    monkeypatch.setattr(form_detection, "ProcessPoolExecutor", Starved)

    assert FormDetector(profiles, lambda: True).detect((pdf,)) == expected
    assert expected.value.pages_checked == 3


def test_detection_goes_on_alone_when_workers_cannot_start(profiles, tmp_path, monkeypatch) -> None:
    pdf = str(write_pdf(tmp_path / "scan.pdf", [reference_sheet().image] * 2))

    def refuse(_count, **_):
        raise OSError("no more processes")

    monkeypatch.setattr(form_detection, "ProcessPoolExecutor", refuse)

    assert isinstance(FormDetector(profiles, lambda: True).detect((pdf,)), Ok)
