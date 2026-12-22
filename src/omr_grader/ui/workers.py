"""Non-Qt scan worker coordination with value-only process-pool messages."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from threading import Event, Lock
from time import monotonic
from typing import Protocol

from omr_grader.application.dto import ScanProgress
from omr_grader.domain.errors import Err, ErrorInfo
from omr_grader.infrastructure.system_resources import available_memory_bytes, cpu_threads
from omr_grader.recognition.pipeline import (
    PdfPageInput,
    PipelineFailure,
    PipelineInput,
    PipelineResult,
    recognize_page,
    recognize_pdf_page,
)

_GIB = 1024**3


def pages_at_once(threads: int, available_memory: int | None) -> int:
    """How many pages to read at the same time on this PC.

    A worker takes about 200 to 300 MB.  Four is the long-standing default; six pays off from
    ten threads up when memory allows it, and a PC short of memory gets two.
    """
    if available_memory is not None and available_memory < 3 * _GIB // 2:
        return 2
    roomy = available_memory is not None and available_memory >= 3 * _GIB
    return 6 if threads >= 10 and roomy else 4


@dataclass(frozen=True, slots=True)
class WorkerTask:
    ordinal: int
    pipeline_input: PipelineInput | PdfPageInput

    def __post_init__(self) -> None:
        if type(self.ordinal) is not int or self.ordinal < 0:
            raise ValueError("ordinal must be nonnegative")
        if not isinstance(self.pipeline_input, PipelineInput | PdfPageInput):
            raise TypeError("worker tasks accept only page input values")


@dataclass(frozen=True, slots=True)
class WorkerResult:
    ordinal: int
    # ``Err``: the scan source itself failed, so no page of this scan can be kept.
    result: PipelineResult | Err


@dataclass(frozen=True, slots=True)
class WorkerBatchResult:
    results: tuple[WorkerResult, ...]
    cancelled: bool
    source_error: Err | None = None


class ExecutorLike(Protocol):
    def submit(
        self, fn: Callable[[WorkerTask], WorkerResult], task: WorkerTask
    ) -> Future[WorkerResult]: ...

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None: ...


ExecutorFactory = Callable[[], ExecutorLike]
ProgressCallback = Callable[[ScanProgress], None]


def run_pipeline_task(task: WorkerTask) -> WorkerResult:
    """Top-level pickle-safe process-pool task. It owns no session or UI resource."""
    page = task.pipeline_input
    return WorkerResult(
        task.ordinal,
        recognize_pdf_page(page) if isinstance(page, PdfPageInput) else recognize_page(page),
    )


class ScanWorker:
    """Main-process coordinator for sequential or process-pool recognition."""

    def __init__(
        self, executor_factory: ExecutorFactory | None = None, *, max_in_flight: int | None = None
    ) -> None:
        if max_in_flight is None:
            max_in_flight = pages_at_once(cpu_threads(), available_memory_bytes())
        if type(max_in_flight) is not int or max_in_flight < 1:
            raise ValueError("max_in_flight must be a positive integer")
        self._executor_factory = executor_factory or ProcessPoolExecutor
        self._max_in_flight = max_in_flight
        self._cancelled = Event()
        self._lock = Lock()

    def cancel(self) -> None:
        """Request cancellation; the polling loop observes it within 50 ms."""
        self._cancelled.set()

    def run(
        self,
        tasks: tuple[WorkerTask, ...],
        *,
        multiprocessing: bool,
        progress: ProgressCallback | None = None,
    ) -> WorkerBatchResult:
        with self._lock:
            self._cancelled.clear()
        started = monotonic()
        if progress is not None:
            progress(ScanProgress(0, len(tasks), 0, 0, None))
        if not multiprocessing:
            return self._sequential(tasks, started, progress)
        return self._parallel(tasks, started, progress)

    def _sequential(
        self, tasks: tuple[WorkerTask, ...], started: float, progress: ProgressCallback | None
    ) -> WorkerBatchResult:
        results: list[WorkerResult] = []
        for task in tasks:
            if self._cancelled.is_set():
                return WorkerBatchResult(tuple(results), True)
            result = run_pipeline_task(task)
            if self._cancelled.is_set():
                return WorkerBatchResult(tuple(results), True)
            if isinstance(result.result, Err):
                return WorkerBatchResult(tuple(results), False, result.result)
            results.append(result)
            self._progress(progress, len(results), len(tasks), results, started)
        return WorkerBatchResult(tuple(results), False)

    def _parallel(
        self, tasks: tuple[WorkerTask, ...], started: float, progress: ProgressCallback | None
    ) -> WorkerBatchResult:
        executor = self._executor_factory()
        pending: dict[Future[WorkerResult], WorkerTask] = {}
        results: list[WorkerResult] = []
        # Pages that failed for a reason that may pass, read once more when the pool is gone.
        again: list[WorkerTask] = []
        submitted = 0
        stopped = True
        try:
            while pending or submitted < len(tasks):
                while submitted < len(tasks) and len(pending) < self._max_in_flight:
                    if self._cancelled.is_set():
                        return WorkerBatchResult(tuple(results), True)
                    task = tasks[submitted]
                    pending[executor.submit(run_pipeline_task, task)] = task
                    submitted += 1
                done, _ = wait(tuple(pending), timeout=0.05, return_when=FIRST_COMPLETED)
                if self._cancelled.is_set():
                    return WorkerBatchResult(tuple(results), True)
                for future in done:
                    task = pending[future]
                    try:
                        result = future.result()
                    except BrokenProcessPool:
                        raise
                    except BaseException:  # noqa: BLE001  worker boundary must report every failure to the UI
                        del pending[future]
                        again.append(task)
                        continue
                    del pending[future]
                    if _source_changed(result):
                        assert isinstance(result.result, Err)
                        return WorkerBatchResult(tuple(results), False, result.result)
                    if _may_pass(result):
                        again.append(task)
                        continue
                    results.append(result)
                    self._progress(progress, len(results), len(tasks), results, started)
            stopped = False
        except BrokenProcessPool:
            # A worker died; whatever is not read yet is read here.
            again.extend(pending.values())
            again.extend(tasks[submitted:])
            stopped = False
        finally:
            for future in pending:
                future.cancel()
            executor.shutdown(wait=not stopped, cancel_futures=stopped)
        # The workers have exited and given their memory back.
        for task in sorted(again, key=lambda item: item.ordinal):
            if self._cancelled.is_set():
                return WorkerBatchResult(tuple(results), True)
            result = _run_again(task)
            if isinstance(result.result, Err):
                return WorkerBatchResult(tuple(results), False, result.result)
            results.append(result)
            self._progress(progress, len(results), len(tasks), results, started)
        return WorkerBatchResult(tuple(sorted(results, key=lambda item: item.ordinal)), False)

    @staticmethod
    def _progress(
        callback: ProgressCallback | None,
        completed: int,
        total: int,
        results: list[WorkerResult],
        started: float,
    ) -> None:
        if callback is None:
            return
        failures = sum(isinstance(item.result, PipelineFailure) for item in results)
        elapsed_ms = int((monotonic() - started) * 1000)
        remaining = total - completed
        eta_ms = int(elapsed_ms * remaining / completed) if completed else None
        callback(ScanProgress(completed - failures, total, failures, elapsed_ms, eta_ms))


def _source_changed(result: WorkerResult) -> bool:
    """The PDF is no longer the file the scan started with: reading on cannot help."""
    return isinstance(result.result, Err) and any(
        error.code == "SCAN_SOURCE_CHANGED" for error in result.result.errors
    )


def _may_pass(result: WorkerResult) -> bool:
    """Whether a failure can come from the moment (memory, a sharing conflict), not the page."""
    outcome = result.result
    if isinstance(outcome, PipelineFailure):
        return all(error.code != "FORM_NOT_FOUND" for error in outcome.failure.errors)
    return isinstance(outcome, Err)


def _run_again(task: WorkerTask) -> WorkerResult:
    """Read a page whose worker failed once more, alone: a memory shortage usually passes."""
    try:
        return run_pipeline_task(task)
    except BaseException as error:  # noqa: BLE001  the page is reported as failed instead
        return _task_failure(task, "WORKER_TASK_FAILED", type(error).__name__)


def _task_failure(task: WorkerTask, code: str, cause: str) -> WorkerResult:
    error = ErrorInfo(
        code, f"error.{code.lower()}", context={"manual_review": True}, cause_type=cause
    )
    from omr_grader.recognition.pipeline import _failure

    return WorkerResult(task.ordinal, _failure(task.pipeline_input.page_ref, error))
