"""Pages are rendered and read in worker processes; a source that fails stops the scan."""

from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path

import pytest

from omr_grader.domain.errors import Err
from omr_grader.infrastructure.system_resources import pages_at_once
from omr_grader.ingestion.pdf import enumerate_pdf, render_pdf_page
from omr_grader.recognition.pipeline import (
    PdfPageInput,
    PipelineInput,
    PipelineSuccess,
    recognize_page,
    recognize_pdf_page,
)
from omr_grader.ui import workers
from omr_grader.ui.workers import ScanWorker, WorkerTask
from tests.helpers.omr_engine import make_thresholds, reference_sheet
from tests.helpers.pdf_writer import write_pdf
from tests.helpers.synthetic_omr import encode_png

GIB = 1024**3


class _Inline:
    """Runs a task on submit; ``failures`` tasks fail first the way a starved process does."""

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures

    def submit(self, fn, task):
        future: Future = Future()
        if self.failures:
            self.failures -= 1
            future.set_exception(MemoryError())
        else:
            future.set_result(fn(task))
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        return None


@pytest.fixture
def pdf(tmp_path: Path) -> Path:
    return write_pdf(tmp_path / "scan.pdf", [reference_sheet().image] * 2)


def _tasks(pdf: Path) -> tuple[WorkerTask, ...]:
    inputs = enumerate_pdf(pdf, "session").value.inputs
    profile = reference_sheet().profile
    return tuple(
        WorkerTask(number, PdfPageInput(item.page_ref, item, profile, make_thresholds()))
        for number, item in enumerate(inputs)
    )


@pytest.mark.parametrize(
    ("threads", "memory", "expected"),
    (
        (12, 16 * GIB, 6),
        (12, 3 * GIB, 6),
        (12, 2 * GIB, 4),  # not enough room for two more
        (8, 16 * GIB, 4),
        (4, 16 * GIB, 4),  # as before 4.9.1
        (12, GIB, 2),
        (12, None, 4),
    ),
)
def test_pages_at_once_follow_the_pc(threads, memory, expected):
    assert pages_at_once(threads, memory) == expected


def test_a_page_rendered_by_the_worker_reads_as_the_png_did_before(pdf):
    task = _tasks(pdf)[0].pipeline_input
    assert isinstance(task, PdfPageInput)
    pixels = render_pdf_page(task.pdf_input).value.pixels
    before = recognize_page(
        PipelineInput(task.page_ref, encode_png(pixels), task.profile, task.thresholds)
    )

    now = recognize_pdf_page(task)

    assert isinstance(now, PipelineSuccess)
    assert now == before


@pytest.mark.parametrize("multiprocessing", (False, True))
def test_a_pdf_replaced_while_scanning_stops_the_scan(pdf, multiprocessing):
    tasks = _tasks(pdf)
    pdf.write_bytes(pdf.read_bytes() + b"\n")

    batch = ScanWorker(_Inline, max_in_flight=2).run(tasks, multiprocessing=multiprocessing)

    assert isinstance(batch.source_error, Err)
    assert batch.source_error.errors[0].code == "SCAN_SOURCE_CHANGED"
    assert batch.results == () and not batch.cancelled


def test_a_page_whose_worker_ran_out_of_memory_is_read_again_when_the_workers_are_gone(
    pdf, monkeypatch
):
    pool = _Inline(failures=1)
    gone = []
    monkeypatch.setattr(pool, "shutdown", lambda **_: gone.append(True))
    real = workers._run_again
    monkeypatch.setattr(workers, "_run_again", lambda task: real(task) if gone else pytest.fail())

    batch = ScanWorker(lambda: pool, max_in_flight=2).run(_tasks(pdf), multiprocessing=True)

    assert [item.ordinal for item in batch.results] == [0, 1]
    assert all(isinstance(item.result, PipelineSuccess) for item in batch.results)


def test_a_failure_the_moment_may_have_caused_is_read_again_but_not_a_foreign_page(
    pdf, monkeypatch
):
    real = workers.run_pipeline_task
    for code, runs in (("INVALID_PROFILE_GEOMETRY", 2), ("FORM_NOT_FOUND", 1)):
        seen = []

        def once(task, code=code, seen=seen):
            seen.append(task.ordinal)
            return workers._task_failure(task, code, "error") if len(seen) == 1 else real(task)

        monkeypatch.setattr(workers, "run_pipeline_task", once)
        batch = ScanWorker(_Inline, max_in_flight=1).run(_tasks(pdf)[:1], multiprocessing=True)
        assert len(seen) == runs
        assert isinstance(batch.results[0].result, PipelineSuccess) is (runs == 2)


def test_a_page_that_fails_again_is_reported_and_the_rest_are_kept(pdf, monkeypatch):
    real = workers.run_pipeline_task

    def broken(task):
        if task.ordinal == 0:
            raise MemoryError
        return real(task)

    monkeypatch.setattr(workers, "run_pipeline_task", broken)

    batch = ScanWorker(lambda: _Inline(failures=1), max_in_flight=1).run(
        _tasks(pdf), multiprocessing=True
    )

    first, second = batch.results
    assert first.result.failure.errors[0].code == "WORKER_TASK_FAILED"
    assert isinstance(second.result, PipelineSuccess)
