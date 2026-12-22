"""Typed presentation controller joining Qt pages to application service ports."""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Event
from typing import Final, Protocol
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox, QWidget

from omr_grader import __version__
from omr_grader.application.detail_presenter import (
    DetailLoadRequest,
    DetailLoadResult,
    DetailPageDisplay,
    DetailPageRequest,
    DetailPreviewResult,
    DetailSaveResult,
    DetailStudentDisplay,
)
from omr_grader.application.dto import (
    AnswerKeyRequest,
    BackupExportResult,
    BackupRestoreResult,
    CancelOperationCommand,
    CollisionPolicy,
    CommitGenerationResult,
    ImportResponseCommand,
    PermanentDeleteResult,
    ProfileImportRequest,
    ProfileImportResult,
    RegradeCommand,
    ScanCommand,
    ScanProgress,
    ScanSource,
    SessionCreateResult,
    Settings,
    SettingsSaveCommand,
    SettingsSaveResult,
    SoftDeleteResult,
    TrashRestoreResult,
)
from omr_grader.application.grading_presenter import (
    AnswerKeyValidationDisplay,
    ConnectedSessionDisplay,
    GradingPageRequest,
    GradingPresenter,
    GradingProgressDisplay,
)
from omr_grader.application.id_fix_use_case import StudentIdFixCommand
from omr_grader.application.ports import (
    AnswerKeyUseCase,
    GradingUseCase,
    ResponseImportUseCase,
    ScanUseCase,
)
from omr_grader.application.settings_use_case import SettingsState
from omr_grader.domain.enums import ExamTerm, SessionState
from omr_grader.domain.errors import Err, ErrorInfo, Ok, Result
from omr_grader.domain.models import DashboardIndexEntry
from omr_grader.infrastructure.backup_prefs import BackupPreferences, reminder_text
from omr_grader.infrastructure.backup_prefs import now_text as backup_now_text
from omr_grader.infrastructure.dashboard_repository import DashboardListing
from omr_grader.infrastructure.data_import import ImportProgress, ImportSummary
from omr_grader.infrastructure.disk_space import (
    LOW_SPACE_BYTES,
    free_bytes,
    same_drive,
    scan_needs,
    shortfall,
    size_text,
)
from omr_grader.infrastructure.form_detection import FormDetection
from omr_grader.infrastructure.full_backup import (
    FullBackupProgress,
    FullBackupSummary,
    FullRestoreProgress,
    FullRestoreSummary,
)
from omr_grader.infrastructure.profile_store import ProfileCatalogItem
from omr_grader.infrastructure.roster_history import EXAM_ROSTER_PREFIX, RosterChoice
from omr_grader.infrastructure.student_reports import StudentReportRequest, StudentReportSummary
from omr_grader.infrastructure.update_check import (
    RELEASES_PAGE_URL,
    ReleaseInfo,
    UpdatePreferences,
    is_newer,
    now_text,
    offer,
)
from omr_grader.ingestion.roster import preview_roster, roster_reason
from omr_grader.resources.messages import MESSAGE_CATALOG, get_message
from omr_grader.ui.combined_report_dialog import CombinedReportDialog
from omr_grader.ui.dashboard_model import DashboardSelection
from omr_grader.ui.dashboard_page import DashboardGlobalRequest, DashboardPage, DashboardRequest
from omr_grader.ui.detail_page import DetailPage
from omr_grader.ui.form_confirm_dialog import FormConfirmDialog
from omr_grader.ui.grading_page import GradingPage
from omr_grader.ui.id_fix_dialog import IdFixDialog
from omr_grader.ui.import_widgets import ImportKind, ImportSelection
from omr_grader.ui.main_window import MainWindow
from omr_grader.ui.profile_labels import form_label, form_summary
from omr_grader.ui.roster_history_dialog import RosterHistoryDialog
from omr_grader.ui.scan_page import (
    ScanPage,
    ScanPageRequest,
    ValidatedProfileState,
    roster_summary_text,
    roster_warning_text,
)
from omr_grader.ui.settings_page import (
    SettingsPage,
    SettingsPageRequest,
    SettingsProfileCandidate,
)
from omr_grader.ui.student_report_dialog import StudentReportDialog
from omr_grader.ui.worker_bridge import CancelHook, Operation, WorkerBridge, WorkerError

ProfilePicker = Callable[[], ImportSelection | None]
SelectionPicker = Callable[[ImportKind], ImportSelection | None]
AnswerKeyPicker = Callable[[GradingPageRequest], tuple[str, str] | None]
ResponsePicker = Callable[[GradingPageRequest], tuple[str, str] | None]
ResponseSelectionImport = Callable[
    [GradingPageRequest, tuple[str, str]], Result[ConnectedSessionDisplay]
]
FreshResponsePicker = Callable[["FreshResponseIntent"], tuple[str, str] | None]
FreshResponseSelectionImport = Callable[
    ["FreshResponseIntent", tuple[str, str]], Result[ConnectedSessionDisplay]
]
FormConfirmFactory = Callable[[bytes, str, str | None, QWidget | None], QDialog]
_LOGGER = logging.getLogger("omr_grader.ui.controller")
IntentHandler = Callable[[GradingPageRequest], None]


class WriteCommand(Protocol):
    @property
    def operation_id(self) -> str: ...


ScanContextOperation = Callable[[ScanCommand, Event, Callable[[object], None]], object]
GradingContextOperation = Callable[[RegradeCommand, Event, Callable[[object], None]], object]
FormDetect = Callable[
    [tuple[str, ...], Callable[[int, int], None] | None], Result[FormDetection]
]
ReportingOperation = Callable[[Callable[[object], None]], object]


@dataclass(frozen=True, slots=True)
class _FormDetectionProgress:
    """Sample pages read so far while the form of the chosen scans is recognised."""

    pages_done: int
    pages_total: int


@dataclass(frozen=True, slots=True)
class FreshResponseIntent:
    """Value-only request to create a new generation-one response session."""

    operation_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or not self.operation_id:
            raise ValueError("operation_id must be a non-empty string")


@dataclass(frozen=True, slots=True)
class _IdFixOutcome:
    """A committed student-ID fix and the detail page reopened at its revision (if it opened)."""

    committed: CommitGenerationResult
    reopened: DetailPageDisplay | None


@dataclass(frozen=True, slots=True)
class ServicePorts:
    """Explicit controller dependencies; page widgets never perform adapter I/O."""

    scan: ScanUseCase | None = None
    response_import: ResponseImportUseCase | None = None
    grading: GradingUseCase | None = None
    answer_key: AnswerKeyUseCase | None = None
    scan_context: ScanContextOperation | None = None
    grading_context: GradingContextOperation | None = None
    cancel_operation: Callable[[CancelOperationCommand], Result[None]] | None = None
    profile_picker: ProfilePicker | None = None
    source_picker: SelectionPicker | None = None
    roster_picker: SelectionPicker | None = None
    answer_key_picker: AnswerKeyPicker | None = None
    other_response_picker: ResponsePicker | None = None
    import_response_selection: ResponseSelectionImport | None = None
    fresh_response_picker: FreshResponsePicker | None = None
    import_fresh_response_selection: FreshResponseSelectionImport | None = None
    sample_roster: Callable[[], None] | None = None
    # Distinct rosters of the exams here, newest first.
    exam_rosters: Callable[[], tuple[RosterChoice, ...]] | None = None
    sample_answer_key: IntentHandler | None = None
    result_navigation: IntentHandler | None = None
    profile_catalog: Callable[[], Result[tuple[ProfileCatalogItem, ...]]] | None = None
    profile_import: Callable[[ProfileImportRequest], Result[ProfileImportResult]] | None = None
    form_detect: FormDetect | None = None
    form_save: Callable[[bytes, str], Result[ProfileImportResult]] | None = None
    session_display: (
        Callable[[SessionCreateResult | CommitGenerationResult], Result[ConnectedSessionDisplay]]
        | None
    ) = None
    dashboard_load: Callable[[], Result[DashboardListing]] | None = None
    dashboard_detail: Callable[[DashboardSelection], Result[DetailPageDisplay]] | None = None
    dashboard_delete: Callable[[DashboardSelection], Result[SoftDeleteResult]] | None = None
    dashboard_backup: Callable[[DashboardRequest], Result[BackupExportResult]] | None = None
    dashboard_restore: Callable[[DashboardGlobalRequest], Result[BackupRestoreResult]] | None = None
    dashboard_trash: (
        Callable[[DashboardRequest], Result[TrashRestoreResult | PermanentDeleteResult]] | None
    ) = None
    dashboard_trash_load: Callable[[], Result[DashboardListing]] | None = None
    detail_load: Callable[[DetailLoadRequest], Result[DetailLoadResult]] | None = None
    detail_preview: Callable[[DetailPageRequest], Result[DetailPreviewResult]] | None = None
    detail_save: Callable[[DetailPageRequest], Result[DetailSaveResult]] | None = None
    detail_close: Callable[[DetailPageRequest], Result[None]] | None = None
    settings_load: Callable[[], Result[SettingsState]] | None = None
    settings_save: Callable[[SettingsSaveCommand], Result[SettingsSaveResult]] | None = None
    data_dir: Path | None = None
    combined_export: Callable[[tuple[str, ...], str | None, str], Result[object]] | None = None
    subject_sample: Callable[[str], Result[None]] | None = None
    # 개인별 결과지 (PDF) and the sample of its 시험 범위 workbook.
    student_reports: Callable[[StudentReportRequest], Result[StudentReportSummary]] | None = None
    range_sample: Callable[[str], Result[None]] | None = None
    # Update check: GitHub request (run off the GUI thread) and the stored preference.
    update_fetch: Callable[[], Result[ReleaseInfo]] | None = None
    update_prefs_load: Callable[[], UpdatePreferences] | None = None
    update_prefs_save: Callable[[UpdatePreferences], None] | None = None
    # Copy exams, forms and settings from an older install folder.
    data_import: Callable[[str, Callable[[object], None]], Result[ImportSummary]] | None = None
    # 전체 백업 into a chosen folder and 전체 복구 from such a folder (progress-reporting).
    full_backup: Callable[[str, Callable[[object], None]], Result[FullBackupSummary]] | None = None
    full_restore: Callable[[str, Callable[[object], None]], Result[FullRestoreSummary]] | None = None
    # backup.json beside the program: last full backup and the reminder switch.
    backup_prefs_load: Callable[[], BackupPreferences] | None = None
    backup_prefs_save: Callable[[BackupPreferences], None] | None = None
    # Fix (or undo the fix of) one answer sheet's student ID.
    id_fix: Callable[[StudentIdFixCommand], Result[CommitGenerationResult]] | None = None
    # A fresh folder. The controller no longer asks about importing on first start; the
    # dashboard offers it while it is empty. Kept so existing callers still construct this.
    first_run: bool = False


class _UpdateRelay(QObject):
    """Carries a finished update check from its thread back to the GUI thread."""

    finished = Signal(object, bool)


@dataclass(frozen=True, slots=True)
class _DashboardWorkerValue:
    """Dashboard entries and diagnostic snapshots safe for a queued Qt signal."""

    entries: tuple[DashboardIndexEntry, ...]
    warnings: tuple[WorkerError, ...]


@dataclass(frozen=True, slots=True)
class _TrashBatchResult:
    """What a trash action did to the chosen exams; one failure does not stop the others."""

    action: str
    succeeded: int
    failed: int
    reason: str


def _run_trash_batch(
    handler: Callable[[DashboardRequest], object], request: DashboardRequest
) -> _TrashBatchResult:
    """Run a restore or permanent delete exam by exam and count both outcomes."""
    succeeded = 0
    failed = 0
    reason = ""
    for session_id, revision in zip(
        request.selection.session_ids, request.selection.revisions, strict=True
    ):
        single = DashboardRequest(request.action, DashboardSelection((session_id,), (revision,)))
        error: object | None = None
        try:
            outcome = handler(single)
            if isinstance(outcome, Err):
                error = outcome.errors[0]
        except Exception as raised:  # noqa: BLE001 - the remaining exams must still be tried
            error = raised
        if error is None:
            succeeded += 1
            continue
        failed += 1
        _LOGGER.error(
            f"trash_action_failed action={request.action} code={_error_code(error)} "
            f"context={_error_context(error)}"
        )
        reason = reason or _error_text(error)
    return _TrashBatchResult(request.action, succeeded, failed, reason)


def _dashboard_worker_value(result: object) -> object:
    """Adapt only dashboard results, before they leave their worker thread."""
    listing = result.value if isinstance(result, Ok) else result
    if not isinstance(listing, DashboardListing):
        return result
    warnings = tuple(WorkerError.from_error_info(item) for item in listing.warnings)
    outer = (
        tuple(WorkerError.from_error_info(item) for item in result.warnings)
        if isinstance(result, Ok)
        else ()
    )
    # Repository results also expose the same diagnostics on Ok.warnings.
    # Preserve distinct outer warnings without presenting that duplicate twice.
    return _DashboardWorkerValue(
        listing.entries, warnings + tuple(item for item in outer if item not in warnings)
    )


def _unmarked_rows_note(detection: FormDetection) -> str | None:
    """On reuse, say that some blocks' first rows were never marked in these scans."""
    if detection.unmarked_first_rows <= 0:
        return None
    return (
        f"이번 답안지들은 문항 블록 {detection.unmarked_first_rows}곳의 맨 윗줄을 아무도 칠하지 "
        "않았습니다. 저장된 양식이 머리글 줄을 문항으로 세고 있지 않은지 문항 범위를 확인하세요."
    )


def _header_rows_note(detection: FormDetection) -> str | None:
    """Say that unmarked first rows were left out, so a wrong cut can be noticed."""
    if detection.dropped_header_rows <= 0:
        return None
    return (
        f"문항 블록 {detection.dropped_header_rows}곳의 맨 윗줄은 어느 답안지에서도 칠해지지 "
        "않아 머리글로 보고 문항에서 뺐습니다. 1번이 빠지지 않았는지 문항 범위를 확인하세요."
    )


def _mixed_form_warning(detection: FormDetection) -> str | None:
    """Say how many checked pages look like another form, or ``None`` when all match."""
    if detection.pages_matching >= detection.pages_checked:
        return None
    return (
        f"확인한 {detection.pages_checked}쪽 가운데 "
        f"{detection.pages_checked - detection.pages_matching}쪽은 양식이 달라 보입니다. "
        "다른 양식의 답안지가 섞여 있는지 확인하세요."
    )


# More pages than this in one scan are confirmed first: rendering keeps about 15 MB per page.
LARGE_SCAN_PAGES: Final = 200


def scan_page_count(paths: tuple[str, ...]) -> int:
    """Pages a scan selection holds, counted without rendering: PDF pages plus image files."""
    from omr_grader.ingestion.images import IMAGE_EXTENSIONS
    from omr_grader.ingestion.pdf import count_pdf_pages

    total = 0
    for raw in paths:
        path = Path(raw)
        try:
            if path.is_dir():
                total += sum(
                    1
                    for child in path.iterdir()
                    if child.is_file() and child.suffix.casefold() in IMAGE_EXTENSIONS
                )
            elif path.suffix.casefold() == ".pdf":
                total += count_pdf_pages(path) or 0
            elif path.suffix.casefold() in IMAGE_EXTENSIONS:
                total += 1
        except OSError:
            continue
    return total


def _scan_session_progress(progress: ScanProgress) -> str:
    """The side-panel line for the current scan phase."""
    if progress.phase == "prepare":
        return f"스캔 준비 {progress.completed} / {progress.total}쪽"
    if progress.phase == "save":
        return "인식 결과 저장 중"
    processed = progress.completed + progress.failed
    percent = round(processed * 100 / progress.total) if progress.total else 0
    return f"OMR 인식 {processed} / {progress.total} ({percent}%)"


def _detection_reporter(report: Callable[[object], None]) -> Callable[[int, int], None]:
    """Forward the detector's page counts to the UI thread as value objects."""
    return lambda done, total: report(_FormDetectionProgress(done, total))


_RESULT_BOOK_KINDS = ("최종성적표", "채점결과", "응답결과")


def _result_book(folder: Path) -> Path | None:
    """The workbook to open for an exam: final book, else score book, else responses."""
    books = [path for path in folder.glob("*.xlsx") if path.is_file()]
    for kind in _RESULT_BOOK_KINDS:
        found = sorted(path for path in books if f"_{kind}_" in path.name)
        if found:
            return found[-1]
    return None


def _error_text(error: object) -> str:
    if isinstance(error, ErrorInfo):
        message_key = error.message_key
        context = error.context
    elif isinstance(error, WorkerError):
        message_key = error.message_key
        context = dict(error.context)
    else:
        return "작업을 완료하지 못했습니다. 입력과 실행 환경을 확인하세요."
    message = MESSAGE_CATALOG.get(message_key)
    if message is not None:
        return message
    reason = context.get("reason")
    if isinstance(reason, str) and reason:
        return reason
    return "작업을 완료하지 못했습니다. 입력과 실행 환경을 확인하세요."


def _error_code(error: object) -> str:
    return error.code if isinstance(error, ErrorInfo | WorkerError) else "UI_OPERATION_FAILED"


def _error_context(error: object) -> dict[str, object]:
    if isinstance(error, ErrorInfo):
        return dict(error.context)
    if isinstance(error, WorkerError):
        return dict(error.context)
    return {"reason": str(error) or type(error).__name__}


# Said when an action is asked for while another one still runs.
_BUSY_TITLE = "작업 중"
_REPORT_TITLE = "개인별 결과지"
_BUSY_TEXT = "다른 작업이 끝난 뒤 다시 시도하세요."
# Diagnostics that only mean the list was rebuilt; the exam list is right, so they are logged
# but never shown over a finished action's message.
_HIDDEN_WARNING_CODES = frozenset({"DASHBOARD_INDEX_STALE"})
# What a desktop action shows on the settings page while it runs.
_SETTINGS_BUSY_TEXT = {
    "profile-import": "OMR 프로필을 가져오고 있습니다.",
    "data-import": "이전 버전 자료를 가져오고 있습니다.",
}
# Long dashboard jobs that report progress and finish with their own summary dialog.
_FULL_BACKUP_KINDS = frozenset({"full-backup", "full-restore"})

# What the status bar says once a dashboard action has gone through.
_DASHBOARD_DONE: dict[type[object], str] = {
    SoftDeleteResult: "시험을 휴지통으로 옮겼습니다.",
    TrashRestoreResult: "휴지통에서 시험을 복원했습니다.",
    PermanentDeleteResult: "시험을 영구 삭제했습니다.",
    BackupExportResult: "백업 파일을 저장했습니다.",
    BackupRestoreResult: "백업을 복구했습니다.",
}

class AppController(QObject):
    """Single owner of write authority and all worker-to-view transitions."""

    def __init__(
        self,
        main_window: MainWindow,
        scan_page: ScanPage,
        grading_page: GradingPage,
        services: ServicePorts,
        *,
        write_enabled: bool,
        diagnostic: str | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.main_window, self.scan_page, self.grading_page = main_window, scan_page, grading_page
        self.dashboard_page: DashboardPage = main_window.dashboard_page
        self.detail_page: DetailPage = main_window.detail_page
        self.settings_page: SettingsPage = main_window.settings_page
        self.services = services
        self._write_capability = write_enabled
        self.write_enabled = write_enabled
        self._active_page: ScanPage | GradingPage | DashboardPage | SettingsPage | None = None
        self._active_operation_id: str | None = None
        self._active_bridge: WorkerBridge | None = None
        self._active_cancellable = False
        self._retired_bridges: deque[WorkerBridge] = deque()
        self._closing = False
        self._close_finished_handled = False
        self._active_kind = ""
        self._validation_request: AnswerKeyRequest | None = None
        self._active_session_identity: tuple[str, int] | None = None
        self._settings_snapshot: Settings | None = None
        self._settings_revision: int | None = None
        self._pending_detail_exit: DetailPageRequest | None = None
        self._desktop_success: Callable[[object], None] | None = None
        self._desktop_busy: Callable[[bool], None] | None = None
        self._pending_navigation_page: int | None = None
        self._form_confirm_factory: FormConfirmFactory = FormConfirmDialog
        self._combined_dialog_factory = CombinedReportDialog
        self._report_dialog_factory = StudentReportDialog
        self._form_detection_paths: tuple[str, ...] | None = None
        self._form_detection_stale = False
        self._form_detection_choices = 0
        # A dashboard reload asked for while another action ran; it runs when that ends.
        self._dashboard_reload_pending = False
        # Trash entries just loaded; the dialog opens once the loading worker has ended, so
        # the page is no longer busy and the dialog's request can start a new worker.
        self._trash_entries_pending: tuple[DashboardIndexEntry, ...] | None = None
        self._pending_id_fix: tuple[DetailPageDisplay, str] | None = None
        self._backup_reminder_checked = False
        self._id_fix_running = False
        self._status_after_work: str | None = None
        # An action asked for while the previous worker's thread was only ending; it starts
        # once that thread is gone.
        self._deferred_start: Callable[[], bool] | None = None
        # Reload the exam list even if the running dashboard action fails half way.
        self._refresh_after_action = False
        self._update_relay = _UpdateRelay(self)
        self._update_relay.finished.connect(self._finish_update_check)
        self._update_running = False
        self._offered_release: ReleaseInfo | None = None
        self._bind_pages()
        self.main_window.set_close_requires_controller(True)
        self._apply_access(diagnostic)
        self._start_update_features()

    def _bind_pages(self) -> None:
        self.scan_page.recognition_requested.connect(self.start_scan)
        self.scan_page.fresh_response_requested.connect(self.start_fresh_response)
        self.scan_page.cancel_requested.connect(self.cancel_active)
        self.scan_page.grading_requested.connect(
            lambda: self.main_window.navigate_to(self.main_window.GRADING_PAGE)
        )
        self.scan_page.help_requested.connect(self.main_window.show_help)
        self.scan_page.reset_requested.connect(self._reset_scan)
        self.scan_page.profile_browse_requested.connect(self._pick_profile)
        self.scan_page.profile_import_requested.connect(self._import_profile)
        self.scan_page.source_browse_requested.connect(self._pick_source)
        self.scan_page.source_changed.connect(self._detect_form)
        self.scan_page.roster_browse_requested.connect(self._pick_roster)
        self.scan_page.roster_chosen.connect(self._check_roster)
        self.scan_page.sample_roster_requested.connect(self._sample_roster)
        self.scan_page.exam_roster_requested.connect(self._choose_exam_roster)
        self.grading_page.answer_key_browse_requested.connect(self._pick_answer_key)
        self.grading_page.answer_key_dropped.connect(self._validate_answer_key)
        self.grading_page.other_response_requested.connect(self._pick_other_response)
        self.grading_page.sample_download_requested.connect(self._sample_answer_key)
        self.grading_page.grade_requested.connect(self.start_grading)
        self.grading_page.cancel_requested.connect(self.cancel_active)
        # Grading has no stop that works; the button shows only if a service provides one.
        self.grading_page.set_cancel_available(self.services.cancel_operation is not None)
        self.grading_page.result_navigation_requested.connect(self._navigate_results)
        self.dashboard_page.request_emitted.connect(self._handle_dashboard_request)
        self.dashboard_page.set_busy_probe(self._worker_active)
        self.dashboard_page.busy_blocked.connect(self._refuse_busy)
        self.detail_page.back_requested.connect(self._detail_back)
        self.detail_page.save_requested.connect(self._save_detail)
        self.detail_page.discard_requested.connect(self._discard_detail)
        self.detail_page.close_requested.connect(self._close_detail)
        self.detail_page.unsaved_changes_requested.connect(self._confirm_detail_exit)
        self.detail_page.work_item_load_requested.connect(self._load_detail_work_item)
        self.detail_page.preview_requested.connect(self._preview_detail)
        self.detail_page.id_fix_requested.connect(self._fix_student_id)
        self.settings_page.save_requested.connect(self._save_settings)
        self.settings_page.profile_browse_requested.connect(self._pick_settings_profile)
        self.settings_page.profile_import_requested.connect(self._import_profile)
        self.settings_page.data_folder_requested.connect(self._open_data_folder)
        self.settings_page.update_check_toggled.connect(self._set_update_check)
        self.settings_page.update_check_requested.connect(lambda: self._check_for_update(True))
        self.settings_page.data_import_requested.connect(self._import_previous)
        self.main_window.update_download_requested.connect(self._open_release_page)
        self.main_window.update_skip_requested.connect(self._skip_release)
        self.main_window.backup_now_requested.connect(self._backup_all)
        self.settings_page.backup_reminder_toggled.connect(self._set_backup_reminder)
        if self.services.data_dir is not None:
            self.settings_page.set_data_path_display(str(self.services.data_dir))
        self.main_window.write_authority_requested.connect(self.set_write_authority)
        self.main_window.detail_navigation_requested.connect(self._detail_navigation_requested)
        self.main_window.close_requested.connect(self.close)
        self._load_g006_pages()

    def _apply_access(self, diagnostic: str | None) -> None:
        self.main_window.set_write_authority(self.write_enabled)
        self.scan_page.set_write_enabled(self.write_enabled)
        self.grading_page.set_write_enabled(self.write_enabled)
        self.detail_page.set_write_enabled(self.write_enabled)
        self.settings_page.set_write_enabled(self.write_enabled, diagnostic)
        self.dashboard_page.set_import_available(
            self.write_enabled and self.services.data_import is not None
        )
        if not self.write_enabled:
            self.main_window.set_status(get_message("status.read_only"))
            self.main_window.show_diagnostic(diagnostic or get_message("bootstrap.read_only_body"))

    def _load_g006_pages(self) -> None:
        dashboard_load = self.services.dashboard_load
        if dashboard_load is None:
            self.main_window.show_diagnostic(_error_text(self._unavailable()))
        else:
            self._start_desktop_action(
                self.dashboard_page,
                dashboard_load,
                self._finish_dashboard_load,
                self.dashboard_page.set_busy,
            )
        self._refresh_profile_catalog()
        settings_load = self.services.settings_load
        if settings_load is None:
            self.settings_page.set_settings_unavailable(_error_text(self._unavailable()))
            return
        settings_result = settings_load()
        if isinstance(settings_result, Ok) and isinstance(settings_result.value, SettingsState):
            self._apply_settings_snapshot(
                settings_result.value.settings, settings_result.value.revision
            )
            self._present_warnings(settings_result.warnings)
        else:
            error = (
                settings_result.errors[0]
                if isinstance(settings_result, Err)
                else self._invalid_service_result()
            )
            self.settings_page.set_settings_unavailable(_error_text(error))

    def _finish_dashboard_load(self, result: object) -> None:
        if not isinstance(result, DashboardListing | _DashboardWorkerValue):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        self.dashboard_page.set_entries(result.entries)
        self._present_warnings(result.warnings)
        self._show_space_warning()
        if not self._backup_reminder_checked and self.write_enabled:
            # A read-only install cannot record a backup, so it would remind at every start.
            # Once per start: '나중에' hides it until the program is opened again.
            self._backup_reminder_checked = True
            self.main_window.show_backup_reminder(
                reminder_text(
                    self._backup_prefs(),
                    [(e.session_id, e.revision, e.display_folder) for e in result.entries],
                    datetime.now(UTC),
                )
            )

    def _show_space_warning(self) -> None:
        folder = self.services.data_dir
        free = None if folder is None else free_bytes(folder)
        self.dashboard_page.set_space_warning(
            None
            if free is None or free >= LOW_SPACE_BYTES
            else f"프로그램이 있는 드라이브에 남은 공간이 {size_text(free)}뿐입니다. 공간이 모자라면"
            " 스캔과 채점을 할 수 없으니 필요 없는 파일을 지우세요."
        )

    def _backup_prefs(self) -> BackupPreferences:
        load = self.services.backup_prefs_load
        return BackupPreferences() if load is None else load()

    def _save_backup_prefs(self, prefs: BackupPreferences) -> None:
        save = self.services.backup_prefs_save
        if save is not None and self.write_enabled:
            save(prefs)

    def _set_backup_reminder(self, enabled: bool) -> None:
        prefs = self._backup_prefs()
        self._save_backup_prefs(BackupPreferences(enabled, prefs.last_full_backup_at, prefs.revisions))
        if not enabled:
            self.main_window.show_backup_reminder(None)

    def _backup_all(self) -> None:
        operation = self.services.full_backup
        if operation is None:
            self.main_window.show_error_dialog("전체 백업", _error_text(self._unavailable()))
            return
        if self._worker_active():
            self._refuse_busy()
            return
        folder = QFileDialog.getExistingDirectory(
            self.main_window, "전체 백업을 저장할 폴더 선택 (다른 드라이브나 USB 권장)"
        )
        if not folder:
            return
        data_dir = self.services.data_dir
        if (
            data_dir is not None
            and same_drive(Path(folder), data_dir)
            and QMessageBox.question(
                self.main_window,
                "같은 드라이브",
                "프로그램과 같은 드라이브입니다. 디스크가 고장 나면 백업도 함께 잃습니다.\n"
                "다른 드라이브나 USB를 권장합니다. 그래도 여기에 백업할까요?",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        started = self._start_reporting_action(
            self.dashboard_page,
            partial(operation, folder),
            self._finish_full_backup,
            self.dashboard_page.set_busy,
            kind="full-backup",
        )
        if started:
            self.main_window.set_status("전체 백업을 하고 있습니다. 시험이 많으면 몇 분 걸립니다.")

    def _finish_full_backup(self, result: object) -> None:
        if not isinstance(result, FullBackupSummary):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        lines = [f"시험 {result.total}개 중 {result.exams}개를 백업했습니다."]
        if result.failed:
            lines.append(f"백업하지 못한 시험: {', '.join(result.failed)}")
        if result.profiles:
            lines.append(f"답안지 양식 {result.profiles}개와 설정도 함께 담았습니다.")
        lines.append(f"백업 폴더: {result.folder}")
        lines.append("복구할 때는 '백업 복구하기'에서 '전체 백업 폴더'를 고르세요.")
        prefs = self._backup_prefs()
        if result.exams:
            # Exams that failed keep their old revision, so they still count as not backed up.
            self._save_backup_prefs(
                BackupPreferences(prefs.enabled, backup_now_text(), dict(result.revisions))
            )
            self.main_window.show_backup_reminder(None)
        self.main_window.set_status(lines[0])
        self.main_window.show_info_dialog("전체 백업", "\n".join(lines))

    def _restore_all(self) -> None:
        operation = self.services.full_restore
        if operation is None or not self.write_enabled:
            self.main_window.show_error_dialog("전체 복구", _error_text(self._unavailable()))
            return
        if self._worker_active():
            self._refuse_busy()
            return
        folder = QFileDialog.getExistingDirectory(
            self.main_window, "전체 백업 폴더 선택 (OMR-Grader-backup-…)"
        )
        if not folder:
            return
        started = self._start_reporting_action(
            self.dashboard_page,
            partial(operation, folder),
            self._finish_full_restore,
            self.dashboard_page.set_busy,
            kind="full-restore",
        )
        if started:
            self.main_window.set_status("전체 백업에서 복구하고 있습니다. 시험이 많으면 몇 분 걸립니다.")

    def _finish_full_restore(self, result: object) -> None:
        if not isinstance(result, FullRestoreSummary):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        lines = [f"시험 {result.exams}개를 복구했습니다."]
        if result.already_present:
            lines.append(
                f"이미 있는 시험 {result.already_present}개(휴지통에 있는 것 포함)는 건너뛰었습니다."
            )
        if result.failed:
            lines.append(f"복구하지 못한 시험: {', '.join(result.failed)}")
        if result.profiles:
            lines.append(f"답안지 양식 {result.profiles}개를 가져왔습니다.")
        if result.settings is not None:
            lines.append("환경 설정도 복구했습니다.")
        elif result.settings_failed:
            lines.append("환경 설정은 저장하지 못해 복구하지 않았습니다.")
        else:
            lines.append("환경 설정은 지금 쓰는 설정을 그대로 두었습니다.")
        self.main_window.set_status(lines[0])
        self.main_window.show_info_dialog("전체 복구", "\n".join(lines))
        self._dashboard_reload_pending = True
        self._reload_settings_page()

    def _handle_dashboard_request(
        self, request: DashboardRequest | DashboardGlobalRequest
    ) -> None:
        if request.action == "report" and isinstance(request, DashboardRequest):
            self._make_student_reports(request.selection)
            return
        if request.action == "combine" and isinstance(request, DashboardRequest):
            self._combine_from_dashboard(request.selection)
            return
        if request.action == "refresh":
            self._reload_dashboard()
            return
        if request.action == "import_previous":
            self._import_previous()
            return
        if request.action == "backup_all":
            self._backup_all()
            return
        if request.action == "restore_all":
            self._restore_all()
            return
        if isinstance(request, DashboardRequest) and request.action in {
            "grade",
            "open_book",
            "open_folder",
        }:
            entry = self.dashboard_page.model.entry_for(request.selection.session_ids[0])
            if entry is None:
                return
            if request.action == "grade":
                self._grade_from_dashboard(entry)
            else:
                self._open_from_dashboard(entry, book=request.action == "open_book")
            return
        if request.action == "detail":
            if not isinstance(request, DashboardRequest):
                self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
                return
            detail_handler = self.services.dashboard_detail
            detail_operation = (
                None if detail_handler is None else partial(detail_handler, request.selection)
            )
            self._start_desktop_action(
                self.dashboard_page,
                detail_operation,
                self._show_detail,
                self.dashboard_page.set_busy,
            )
            return
        if request.action == "trash":
            self._start_desktop_action(
                self.dashboard_page,
                self.services.dashboard_trash_load,
                self._show_trash,
                self.dashboard_page.set_busy,
            )
            return
        handlers: dict[str, tuple[Callable[..., object] | None, type[object], bool]] = {
            "delete": (self.services.dashboard_delete, SoftDeleteResult, True),
            "backup": (self.services.dashboard_backup, BackupExportResult, False),
            "restore": (self.services.dashboard_restore, BackupRestoreResult, True),
            "trash_restore": (self.services.dashboard_trash, TrashRestoreResult, True),
            "trash_delete": (self.services.dashboard_trash, PermanentDeleteResult, True),
        }
        item = handlers.get(request.action)
        if item is None:
            self.main_window.show_diagnostic(_error_text(self._unavailable()))
            return
        action_handler, expected_type, refresh_dashboard = item
        operation: Callable[[], object] | None
        if request.action.startswith("trash_"):
            # Chosen exams are tried one by one so a failure leaves the others alone.
            if not isinstance(request, DashboardRequest):
                self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
                return
            started = self._start_desktop_action(
                self.dashboard_page,
                None
                if action_handler is None
                else partial(_run_trash_batch, action_handler, request),
                self._finish_trash_batch,
                self.dashboard_page.set_busy,
                kind="dashboard-action",
            )
            self._refresh_after_action = started
            return
        if action_handler is None:
            operation = None
        elif request.action in {"backup", "restore"}:
            operation = partial(action_handler, request)
        else:
            if not isinstance(request, DashboardRequest):
                self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
                return
            operation = partial(action_handler, request.selection)
        started = self._start_desktop_action(
            self.dashboard_page,
            operation,
            lambda result: self._finish_dashboard_action(
                result, expected_type, refresh_dashboard=refresh_dashboard
            ),
            self.dashboard_page.set_busy,
            kind="dashboard-action",
        )
        self._refresh_after_action = started and refresh_dashboard

    def _combine_from_dashboard(self, selection: DashboardSelection) -> None:
        """Ask for part order, subjects and destination, then build the combined report."""
        if self._worker_active():
            self._refuse_busy()
            return
        entries = tuple(
            entry
            for session_id in selection.session_ids
            if (entry := self.dashboard_page.model.entry_for(session_id)) is not None
        )
        export = self.services.combined_export
        if export is None or len(entries) < 2:
            self.main_window.show_error_dialog("합산 성적표", _error_text(self._unavailable()))
            return
        dialog = self._combined_dialog_factory(entries, self.main_window)
        dialog.sample_requested.connect(
            partial(self._save_sample, self.services.subject_sample, "과목 구성")
        )
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        choice = dialog.choice
        dialog.deleteLater()
        if not accepted or choice is None:
            return
        self._start_desktop_action(
            self.dashboard_page,
            partial(export, choice.session_ids, choice.subject_config_path, choice.destination),
            lambda result: self._finish_combined_report(result, choice.destination),
            self.dashboard_page.set_busy,
            kind="dashboard-action",
        )

    def _finish_combined_report(self, result: object, destination: str) -> None:
        lines = [f"합산 성적표를 저장했습니다.\n{destination}"]
        students = getattr(result, "students", None)
        if isinstance(students, int):
            absent = getattr(result, "absent", 0)
            lines.append(
                f"학생 {students}명 · 확인 필요 {getattr(result, 'needs_review', 0)}명 · "
                + (f"미응시 {absent}명 · " if absent else "")
                + f"학번 확인 필요 {getattr(result, 'unreadable', 0)}건"
            )
        self.main_window.show_result_dialog("합산 성적표", "\n".join(lines), destination)

    def _make_student_reports(self, selection: DashboardSelection) -> None:
        """Ask what the reports show and where they go, then make them."""
        if self._worker_active():
            self._refuse_busy()
            return
        entries = tuple(
            entry
            for session_id in selection.session_ids
            if (entry := self.dashboard_page.model.entry_for(session_id)) is not None
        )
        make = self.services.student_reports
        if make is None or not entries:
            self.main_window.show_error_dialog(_REPORT_TITLE, _error_text(self._unavailable()))
            return
        dialog = self._report_dialog_factory(entries, self.main_window)
        write, kind = (
            (self.services.subject_sample, "과목 구성")
            if dialog.combined
            else (self.services.range_sample, "시험 범위")
        )
        dialog.sample_requested.connect(partial(self._save_sample, write, kind))
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        request = dialog.request
        dialog.deleteLater()
        if not accepted or request is None:
            return
        self._start_desktop_action(
            self.dashboard_page,
            partial(make, request),
            partial(self._finish_student_reports, separate=request.separate),
            self.dashboard_page.set_busy,
            kind="dashboard-action",
        )

    def _finish_student_reports(self, result: object, *, separate: bool) -> None:
        if not isinstance(result, StudentReportSummary):
            return
        lines = [f"개인별 결과지 {result.reports}명분을 저장했습니다.", result.path]
        if result.skipped:
            lines += ["", "만들지 않은 결과지"]
            lines += [
                f"· {reason} {count}{'명' if '학생' in reason else '장'}"
                for reason, count in result.skipped
            ]
        if result.uncovered:
            lines += [
                "",
                f"엑셀의 어느 범위에도 들지 않은 문항이 {result.uncovered}개 있습니다. "
                "점수에는 들어가지만 범위별 결과에는 나오지 않습니다.",
            ]
        self.main_window.show_result_dialog(
            _REPORT_TITLE, "\n".join(lines), result.path, "폴더 열기" if separate else "파일 열기"
        )

    def _save_sample(
        self, write: Callable[[str], Result[None]] | None, kind: str, path: str
    ) -> None:
        result = Err((self._unavailable(),)) if write is None else write(path)
        if isinstance(result, Err):
            self.main_window.show_error_dialog("샘플 저장", _error_text(result.errors[0]))
        else:
            self.main_window.show_result_dialog(
                "샘플 저장", f"{kind} 샘플을 저장했습니다.\n{path}", path
            )

    def _update_prefs(self) -> UpdatePreferences:
        load = self.services.update_prefs_load
        return UpdatePreferences() if load is None else load()

    def _save_update_prefs(self, prefs: UpdatePreferences) -> None:
        save = self.services.update_prefs_save
        if save is not None and self.write_enabled:
            save(prefs)

    def _start_update_features(self) -> None:
        prefs = self._update_prefs()
        self.settings_page.set_update_state(prefs.enabled)
        self.settings_page.set_backup_reminder(self._backup_prefs().enabled)
        if self.services.update_fetch is None:
            self.settings_page.update_check_box.setEnabled(False)
            self.settings_page.update_now_button.setEnabled(False)
        elif prefs.due(datetime.now(UTC)):
            # Let the window settle first; the check never blocks it.
            QTimer.singleShot(2000, self.main_window, lambda: self._check_for_update(False))

    def _check_for_update(self, manual: bool) -> None:
        fetch = self.services.update_fetch
        if fetch is None or self._update_running or self._closing:
            return
        self._update_running = True
        if manual:
            self.settings_page.set_update_state(
                self._update_prefs().enabled, "새 버전을 확인하는 중입니다…"
            )
        relay = self._update_relay

        def run() -> None:
            try:
                result: object = fetch()
            except Exception:  # noqa: BLE001 - a failed check must never reach the user
                result = None
            try:
                relay.finished.emit(result, manual)
            except RuntimeError:
                pass  # the window closed while GitHub was answering

        threading.Thread(target=run, name="omr-update-check", daemon=True).start()

    def _finish_update_check(self, result: object, manual: bool) -> None:
        self._update_running = False
        if self._closing:
            return
        prefs = self._update_prefs()
        if not isinstance(result, Ok) or not isinstance(result.value, ReleaseInfo):
            if manual:
                reason = (
                    result.errors[0].context.get("reason")
                    if isinstance(result, Err) and result.errors
                    else None
                )
                self.settings_page.set_update_state(
                    prefs.enabled, f"확인하지 못했습니다. {reason or '인터넷 연결을 확인하세요.'}"
                )
            return
        release = result.value
        self._save_update_prefs(
            UpdatePreferences(prefs.enabled, now_text(), prefs.skipped_version)
        )
        newer = is_newer(release.version, __version__)
        if newer and (manual or offer(release, __version__, prefs)):
            self._offered_release = release
            self.main_window.show_update(release.version)
        if manual:
            self.settings_page.set_update_state(
                prefs.enabled,
                f"새 버전 v{release.version}이 있습니다. 왼쪽 아래 안내에서 받으세요."
                if newer
                else f"최신 버전입니다 (v{__version__}).",
            )

    def _set_update_check(self, enabled: bool) -> None:
        prefs = self._update_prefs()
        self._save_update_prefs(
            UpdatePreferences(enabled, prefs.last_checked, prefs.skipped_version)
        )
        self.settings_page.set_update_state(
            enabled,
            "프로그램을 켤 때 새 버전을 확인합니다."
            if enabled
            else "새 버전을 자동으로 확인하지 않습니다. '지금 확인'으로 직접 확인할 수 있습니다.",
        )

    def _open_release_page(self) -> None:
        release = self._offered_release
        QDesktopServices.openUrl(QUrl(release.page_url if release else RELEASES_PAGE_URL))

    def _skip_release(self) -> None:
        release = self._offered_release
        if release is not None:
            prefs = self._update_prefs()
            self._save_update_prefs(
                UpdatePreferences(prefs.enabled, prefs.last_checked, release.version)
            )
        self.main_window.show_update(None)

    def _import_previous(self) -> None:
        importer = self.services.data_import
        if importer is None or not self.write_enabled:
            self.main_window.show_error_dialog("가져오기", _error_text(self._unavailable()))
            return
        if self._worker_active():
            self._refuse_busy()
            return
        folder = QFileDialog.getExistingDirectory(
            self.main_window, "예전 OMR Grader 폴더 선택 (OMR Grader.exe가 있는 폴더)"
        )
        if not folder:
            return
        started = self._start_reporting_action(
            self.settings_page,
            partial(importer, folder),
            self._finish_import,
            self.settings_page.set_busy,
            kind="data-import",
        )
        if started:
            self.settings_page.set_update_state(
                self._update_prefs().enabled,
                "이전 버전 자료를 가져오는 중입니다. 시험이 많으면 몇 분 걸립니다.",
            )

    def _finish_import(self, result: object) -> None:
        if not isinstance(result, ImportSummary):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        lines = [f"시험 {result.exams}개를 가져왔습니다."]
        if result.already_present:
            lines.append(f"이미 있는 시험 {result.already_present}개는 건너뛰었습니다.")
        if result.failed:
            lines.append(f"확인이 필요한 시험: {', '.join(result.failed)}")
        if result.trash:
            lines.append(f"예전 휴지통의 시험 {result.trash}개는 휴지통으로 가져왔습니다.")
        if result.profiles:
            lines.append(f"답안지 양식 {result.profiles}개를 가져왔습니다.")
        if result.settings is not None:
            lines.append("환경 설정도 가져왔습니다.")
        elif result.settings_failed:
            lines.append("환경 설정은 저장하지 못해 가져오지 않았습니다.")
        lines.append("예전 폴더는 그대로 남아 있습니다.")
        message = "\n".join(lines)
        self.settings_page.set_update_state(self._update_prefs().enabled, message)
        self.main_window.set_status(lines[0])
        self.main_window.show_info_dialog("이전 버전 자료 가져오기", message)
        self._dashboard_reload_pending = True
        self._reload_settings_page()

    def _reload_settings_page(self) -> None:
        loader = self.services.settings_load
        if loader is None:
            return
        loaded = loader()
        if isinstance(loaded, Ok) and isinstance(loaded.value, SettingsState):
            self._apply_settings_snapshot(loaded.value.settings, loaded.value.revision)

    def _open_data_folder(self) -> None:
        folder = self.services.data_dir
        if folder is None or not folder.is_dir():
            self.main_window.show_error_dialog(
                "열 수 없음", "데이터 폴더가 아직 없습니다. 첫 시험을 저장하면 만들어집니다."
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _grade_from_dashboard(self, entry: DashboardIndexEntry) -> None:
        """Connect a saved exam to the grading page, as a finished scan does."""
        if self._worker_active():
            # A job that ends later would reconnect the grading page to its own exam.
            self._refuse_busy()
            return
        session = ConnectedSessionDisplay(
            entry.session_id,
            entry.revision,
            entry.exam_name,
            "세션 내 응답 결과",
            entry.state is SessionState.GRADED,
        )
        self.grading_page.set_connected_session(session)
        self.grading_page.clear_result_available()
        self.grading_page.set_operation_id(uuid4().hex)
        self.main_window.set_current_session(entry.exam_name)
        self.main_window.set_grading_available(True)
        self.main_window.navigate_to(self.main_window.GRADING_PAGE)

    def _open_from_dashboard(self, entry: DashboardIndexEntry, *, book: bool) -> None:
        folder = (
            None if self.services.data_dir is None else self.services.data_dir / entry.display_folder
        )
        if folder is None or not folder.is_dir():
            self.main_window.show_error_dialog(
                "열 수 없음", "시험 폴더를 찾을 수 없습니다. 새로고침한 뒤 다시 시도하세요."
            )
            return
        target: Path | None = folder
        if book:
            target = _result_book(folder)
            if target is None:
                self.main_window.show_error_dialog(
                    "열 수 없음", "이 시험 폴더에 결과 엑셀이 없습니다."
                )
                return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _show_detail(self, result: object) -> None:
        if not isinstance(result, DetailPageDisplay):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        self.detail_page.set_display(result)
        self.main_window.show_detail()

    def _show_trash(self, result: object) -> None:
        if not isinstance(result, DashboardListing | _DashboardWorkerValue):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        self._present_warnings(result.warnings)
        # This runs while the loading worker is still winding down: a dialog opened now
        # would start with its buttons disabled and its requests refused.
        self._trash_entries_pending = tuple(result.entries)

    def _open_trash(self) -> None:
        entries = self._trash_entries_pending
        self._trash_entries_pending = None
        if entries is None or self._closing:
            return
        if self._worker_active():
            # Another action started first; open when it ends.
            self._trash_entries_pending = entries
            return
        dialog = self.dashboard_page.create_trash_dialog(entries)
        dialog.exec()
        dialog.deleteLater()

    def _start_desktop_action(
        self,
        page: DashboardPage | SettingsPage,
        operation: Callable[[], object] | None,
        completed: Callable[[object], None],
        busy: Callable[[bool], None],
        *,
        operation_id: str | None = None,
        kind: str = "desktop-service",
    ) -> bool:
        return self._start_reporting_action(
            page,
            None if operation is None else lambda _report: operation(),
            completed,
            busy,
            operation_id=operation_id,
            kind=kind,
        )

    def _start_reporting_action(
        self,
        page: DashboardPage | SettingsPage,
        operation: ReportingOperation | None,
        completed: Callable[[object], None],
        busy: Callable[[bool], None],
        *,
        operation_id: str | None = None,
        kind: str = "desktop-service",
    ) -> bool:
        """Run a desktop action whose operation may report progress values.

        Returns whether the action started; a refused one has already told the user why.
        """
        if self._closing:
            return False
        if self._worker_active():
            self._refuse_busy()
            return False
        if operation is None:
            self.main_window.show_diagnostic(_error_text(self._unavailable()))
            return False
        self._desktop_success = completed
        self._desktop_busy = busy
        return self._start(
            page,
            operation_id or uuid4().hex,
            lambda _cancelled, report: _dashboard_worker_value(operation(report)),
            kind=kind,
        )

    def _finish_dashboard_action(
        self, result: object, expected_type: type[object], *, refresh_dashboard: bool = False
    ) -> None:
        if not isinstance(result, expected_type):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        done = _DASHBOARD_DONE.get(expected_type)
        if done is not None:
            self.main_window.set_status(done)
        if refresh_dashboard:
            # This action's worker is still winding down; reload once it has finished.
            self._dashboard_reload_pending = True

    def _finish_trash_batch(self, result: object) -> None:
        if not isinstance(result, _TrashBatchResult):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        # Whatever happened, the list on screen is out of date once this action has ended.
        self._dashboard_reload_pending = True
        if result.failed == 0:
            done = _DASHBOARD_DONE[
                TrashRestoreResult if result.action == "trash_restore" else PermanentDeleteResult
            ]
            self.main_window.set_status(done)
            return
        verb = "복원" if result.action == "trash_restore" else "영구 삭제"
        total = result.succeeded + result.failed
        if result.succeeded == 0:
            summary = f"시험 {result.failed}개를 {verb}하지 못했습니다."
        else:
            summary = (
                f"시험 {total}개 중 {result.succeeded}개를 {verb}했고 "
                f"{result.failed}개는 하지 못했습니다."
            )
        self.main_window.show_diagnostic(summary)
        detail = f"\n{result.reason}" if result.reason else ""
        self.main_window.show_error_dialog("작업을 완료하지 못했습니다", summary + detail)

    def _reload_dashboard(self) -> None:
        loader = self.services.dashboard_load
        if loader is None or self._closing:
            return
        if self._worker_active():
            self._dashboard_reload_pending = True
            return
        shown = self.main_window.status_label.text()
        if shown != get_message("status.processing"):
            self._status_after_work = shown
        self._start_desktop_action(
            self.dashboard_page,
            loader,
            self._finish_dashboard_load,
            self.dashboard_page.set_busy,
        )

    def _fix_student_id(self, display: object, student: object) -> None:
        """Ask for the right ID of one answer sheet and commit it as a new generation.

        The commit and the reopening of the detail page at the new revision both run in the
        worker; the detail page stays locked until the worker has finished.
        """
        if not isinstance(display, DetailPageDisplay) or not isinstance(
            student, DetailStudentDisplay
        ):
            return
        if self._worker_active():
            self._refuse_busy()
            return
        handler = self.services.id_fix
        if handler is None or not self.write_enabled:
            self.main_window.show_diagnostic(_error_text(self._unavailable()))
            return
        others = {
            item.student_id: item.name or f"석차 {item.rank or '-'}"
            for item in display.students
            if item.work_item_id != student.work_item_id and item.student_id
        }
        dialog = IdFixDialog(display.exam_name, student, display.roster, others, self.main_window)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        chosen, undo = dialog.chosen_id, dialog.undo
        dialog.deleteLater()
        if not accepted or (chosen is None and not undo):
            return
        command = StudentIdFixCommand(
            display.session_id,
            display.revision,
            uuid4().hex,
            student.work_item_id,
            None if undo else chosen,
        )
        opener = self.services.dashboard_detail
        invalid = self._invalid_service_result()

        def operation() -> object:
            fixed = handler(command)
            if isinstance(fixed, Err):
                return fixed
            if not isinstance(fixed, Ok) or not isinstance(fixed.value, CommitGenerationResult):
                return Err((invalid,))
            reopened: DetailPageDisplay | None = None
            if opener is not None:
                opened = opener(
                    DashboardSelection((fixed.value.session_id,), (fixed.value.revision,))
                )
                if isinstance(opened, Ok) and isinstance(opened.value, DetailPageDisplay):
                    reopened = opened.value
            return _IdFixOutcome(fixed.value, reopened)

        self._pending_id_fix = (display, student.work_item_id)
        self._id_fix_running = True
        self.detail_page.set_busy(True)
        started = self._start_desktop_action(
            self.dashboard_page,
            operation,
            self._finish_id_fix,
            lambda _busy: None,
            operation_id=command.operation_id,
        )
        if not started:
            self._end_id_fix()

    def _end_id_fix(self) -> None:
        self._pending_id_fix = None
        self._id_fix_running = False
        self.detail_page.set_busy(False)

    def _finish_id_fix(self, result: object) -> None:
        pending, self._pending_id_fix = self._pending_id_fix, None
        if not isinstance(result, _IdFixOutcome) or pending is None:
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        old, work_item_id = pending
        # The exam list shows the new revision once this action's worker has finished.
        self._dashboard_reload_pending = True
        closer = self.services.detail_close
        if result.reopened is None:
            self.main_window.show_diagnostic(
                "학번을 고쳤습니다. 상세 화면을 새로 열지 못해 시험 관리로 돌아갑니다."
                " 시험 관리에서 다시 열어 확인하세요."
            )
            self._end_id_fix()
            self._finish_detail_exit(
                DetailPageRequest(
                    old.session_id, old.revision, "back", (), old.detail_handle, uuid4().hex
                )
            )
            return
        if closer is not None and old.detail_handle is not None:
            closer(
                DetailPageRequest(
                    old.session_id, old.revision, "close", (), old.detail_handle, uuid4().hex
                )
            )
        self.main_window.set_status("학번을 고쳤습니다. 결과 엑셀과 채점 이미지를 새로 만들었습니다.")
        self.detail_page.set_display(result.reopened)
        self.detail_page.select_work_item(work_item_id)

    def _load_detail_work_item(self, request: object) -> None:
        if not isinstance(request, DetailLoadRequest):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        handler = self.services.detail_load
        if handler is None:
            self.main_window.show_diagnostic(_error_text(self._unavailable()))
            return
        result = handler(request)
        if isinstance(result, Err):
            self.main_window.show_diagnostic(_error_text(result.errors[0]))
            return
        if (
            not isinstance(result, Ok)
            or not isinstance(result.value, DetailLoadResult)
            or result.value.correlation_id != request.correlation_id
            or result.value.student.work_item_id != request.work_item_id
        ):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        self.detail_page.apply_loaded_work_item(result.value)

    def _preview_detail(self, request: object) -> None:
        if not isinstance(request, DetailPageRequest) or request.intent != "preview":
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        handler = self.services.detail_preview
        if handler is None:
            self.main_window.show_diagnostic(_error_text(self._unavailable()))
            return
        result = handler(request)
        if isinstance(result, Err):
            self.main_window.show_diagnostic(_error_text(result.errors[0]))
            return
        if (
            not isinstance(result, Ok)
            or not isinstance(result.value, DetailPreviewResult)
            or result.value.correlation_id != request.correlation_id
            or not (
                result.value.display.session_id == request.session_id
                and result.value.display.revision == request.revision
                and result.value.display.detail_handle == request.detail_handle
            )
        ):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        self.detail_page.apply_preview(result.value)

    def _save_detail(self, request: object) -> None:
        if not self.write_enabled:
            self._clear_pending_detail_navigation()
            self.detail_page.set_write_enabled(False)
            if isinstance(request, DetailPageRequest):
                self.detail_page.save_failed(request.correlation_id)
            return
        if not isinstance(request, DetailPageRequest) or request.intent != "save":
            self._clear_pending_detail_navigation()
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        handler = self.services.detail_save
        if handler is None:
            self._clear_pending_detail_navigation()
            self.detail_page.save_failed(request.correlation_id)
            self.main_window.show_diagnostic(_error_text(self._unavailable()))
            return
        result = handler(request)
        if isinstance(result, Err):
            self._clear_pending_detail_navigation()
            self.detail_page.save_failed(request.correlation_id)
            self.main_window.show_diagnostic(_error_text(result.errors[0]))
            return
        if (
            not isinstance(result, Ok)
            or not isinstance(result.value, DetailSaveResult)
            or result.value.correlation_id != request.correlation_id
            or not self._matches_detail_save(result.value.display, request)
        ):
            self._clear_pending_detail_navigation()
            self.detail_page.save_failed(request.correlation_id)
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        self.detail_page.save_completed(result.value)
        if self._pending_detail_exit is not None:
            self._finish_detail_exit(
                replace(
                    self._pending_detail_exit,
                    session_id=result.value.display.session_id,
                    revision=result.value.display.revision,
                    detail_handle=result.value.display.detail_handle,
                )
            )

    @staticmethod
    def _matches_detail_save(display: DetailPageDisplay, request: DetailPageRequest) -> bool:
        return display.session_id == request.session_id and display.revision > request.revision

    def _detail_back(self, request: object) -> None:
        if self._id_fix_running:
            self._refuse_busy()
            return
        if isinstance(request, DetailPageRequest):
            self._finish_detail_exit(request)

    def _close_detail(self, request: object) -> None:
        if self._id_fix_running:
            self._refuse_busy()
            self.main_window.cancel_close_request()
            return
        if isinstance(request, DetailPageRequest):
            self._finish_detail_exit(request)

    def _discard_detail(self, request: object) -> None:
        if isinstance(request, DetailPageRequest):
            self._finish_detail_exit(request)

    def _confirm_detail_exit(self, request: object) -> None:
        if not isinstance(request, DetailPageRequest):
            self._clear_pending_detail_navigation()
            return
        self._pending_detail_exit = request
        decision = self.main_window.confirm_detail_exit()
        if decision == "save":
            self._save_detail(replace(request, intent="save"))
        elif decision == "discard":
            self._discard_detail(replace(request, intent="discard"))
        else:
            self._clear_pending_detail_navigation()
            self.main_window.cancel_close_request()

    def _detail_navigation_requested(self, page_index: int) -> None:
        if self._id_fix_running:
            self._refuse_busy()
            return
        self._pending_navigation_page = page_index
        self.detail_page.request_back()

    def _clear_pending_detail_navigation(self) -> None:
        self._pending_detail_exit = None
        self._pending_navigation_page = None

    def _finish_detail_exit(self, request: DetailPageRequest) -> None:
        if request.detail_handle is not None:
            handler = self.services.detail_close
            if handler is None:
                self._clear_pending_detail_navigation()
                self.main_window.show_diagnostic(_error_text(self._unavailable()))
                return
            result = handler(replace(request, intent="close", edits=()))
            if isinstance(result, Err):
                self._clear_pending_detail_navigation()
                self.main_window.show_diagnostic(_error_text(result.errors[0]))
                return
            if not isinstance(result, Ok) or result.value is not None:
                self._clear_pending_detail_navigation()
                self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
                return
            self._present_warnings(result.warnings)
        target = self._pending_navigation_page
        self._clear_pending_detail_navigation()
        self.detail_page.set_display(None)
        if target is not None:
            self.main_window.show_dashboard()
            self.main_window.navigate_to(target)
        elif request.intent == "close":
            self._shutdown_for_close()
        else:
            self.main_window.show_dashboard()

    def _save_settings(self, request: SettingsPageRequest) -> None:
        if not self.write_enabled:
            self.settings_page.set_write_enabled(False, get_message("status.read_only"))
            return
        if self._settings_snapshot is None:
            self.settings_page.set_settings_unavailable(_error_text(self._unavailable()))
            return
        handler = self.services.settings_save
        if handler is None:
            self.settings_page.set_save_error(self._unavailable())
            return
        if request.expected_revision != self._settings_revision or not isinstance(
            request.settings, Settings
        ):
            self.settings_page.set_save_error(self._invalid_service_result())
            return
        command = SettingsSaveCommand(request.settings, request.expected_revision, uuid4().hex)
        self._start_desktop_action(
            self.settings_page,
            lambda: handler(command),
            lambda result: self._finish_settings_save(result, command),
            self.settings_page.set_busy,
            operation_id=command.operation_id,
        )

    def _finish_settings_save(self, result: object, command: SettingsSaveCommand) -> None:
        if (
            not isinstance(result, SettingsSaveResult)
            or not result.committed
            or result.operation_id != command.operation_id
            or command.operation_id != self._active_operation_id
            or result.revision <= command.expected_revision
        ):
            self.settings_page.set_save_error(self._invalid_service_result())
            return
        loader = self.services.settings_load
        if loader is None:
            self.settings_page.set_save_error(self._unavailable())
            return
        reloaded = loader()
        if (
            not isinstance(reloaded, Ok)
            or not isinstance(reloaded.value, SettingsState)
            or reloaded.value.revision != result.revision
        ):
            error = (
                reloaded.errors[0] if isinstance(reloaded, Err) else self._invalid_service_result()
            )
            self.settings_page.set_save_error(error)
            return
        self._apply_settings_snapshot(reloaded.value.settings, reloaded.value.revision)
        self.settings_page.set_saved(result)
        self._present_warnings(reloaded.warnings)

    def set_write_authority(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise TypeError("write authority must be bool")
        self.write_enabled = self.write_enabled and self._write_capability and enabled
        self._apply_access(None)

    def start_scan(self, request: ScanPageRequest) -> None:
        if not self.write_enabled:
            self._present_error(
                self.scan_page, ErrorInfo("ROOT_WRITE_DENIED", "error.root_write_denied")
            )
            return
        if self._worker_active():
            self._refuse_busy()
            return
        settings = self._settings_snapshot
        if settings is None:
            self._present_error(
                self.scan_page,
                ErrorInfo("SETTINGS_UNAVAILABLE", "error.settings_unavailable"),
            )
            return
        pages = scan_page_count(request.source.paths)
        data_dir = self.services.data_dir
        short = (
            None
            if data_dir is None
            else shortfall(data_dir, scan_needs(request.source.paths, pages))
        )
        if short is not None:
            self.main_window.show_error_dialog(
                "공간 부족",
                f"프로그램이 있는 드라이브에 공간이 모자라 인식을 시작하지 않았습니다.\n{short}\n"
                "필요 없는 파일을 지우거나 PDF를 나눠 넣으세요.",
            )
            self.main_window.set_status("공간이 모자라 인식을 시작하지 않았습니다.")
            return
        if pages > LARGE_SCAN_PAGES and not self.main_window.confirm_large_scan(pages):
            self.main_window.set_status("인식을 시작하지 않았습니다. PDF를 나눠 넣을 수 있습니다.")
            return
        command = ScanCommand(
            request.session_id or f"scan-{uuid4().hex}",
            uuid4().hex,
            0,
            request.exam_name,
            None,
            ExamTerm.UNSPECIFIED,
            request.profile.path,
            request.roster_path,
            ScanSource(request.source.paths),
            request.sensitivity,
            settings.use_multiprocessing,
        )
        self.main_window.set_session_progress("OMR 인식을 준비하고 있습니다.")
        self.grading_page.clear_result_available()
        service = self.services.scan
        self._start_write(
            self.scan_page,
            command,
            None if service is None else service.run_scan,
            None if service is None else service.cancel_scan,
            context_operation=self.services.scan_context,
        )

    def start_import(self, command: ImportResponseCommand) -> None:
        if self._worker_active():
            self._refuse_busy()
            return
        self.grading_page.clear_result_available()
        service = self.services.response_import
        self._start_write(
            self.scan_page, command, None if service is None else service.import_response_book
        )

    def start_fresh_response(self) -> None:
        """Pick and atomically import a response workbook as a new session."""
        if not self.write_enabled:
            self._present_error(
                self.scan_page, ErrorInfo("ROOT_WRITE_DENIED", "error.root_write_denied")
            )
            return
        if self._worker_active():
            self._refuse_busy()
            return
        picker = self.services.fresh_response_picker
        importer = self.services.import_fresh_response_selection
        if picker is None or importer is None:
            self._present_error(self.scan_page, self._unavailable())
            return
        intent = FreshResponseIntent(uuid4().hex)
        selection = picker(intent)
        if selection is None:
            return

        def import_response(value: FreshResponseIntent) -> object:
            return importer(value, selection)

        self.grading_page.clear_result_available()
        self._start_write(
            self.scan_page,
            intent,
            import_response,
            kind="fresh-response-import",
        )

    def start_grading(self, request: GradingPageRequest) -> None:
        if request.answer_key_path is None or request.answer_key_sheet is None:
            self._present_error(self.grading_page, self._unavailable())
            return
        command = RegradeCommand(
            request.session_id,
            request.revision,
            request.answer_key_path,
            request.answer_key_sheet,
            request.operation_id,
        )
        service = self.services.grading
        self._start_write(
            self.grading_page,
            command,
            None if service is None else service.regrade,
            self.services.cancel_operation,
            context_operation=self.services.grading_context,
            kind="grading",
            session_identity=(request.session_id, request.revision),
        )

    def _start_write[CommandT: WriteCommand](
        self,
        page: ScanPage | GradingPage,
        command: CommandT,
        operation: Callable[[CommandT], object] | None,
        cancel: Callable[[CancelOperationCommand], Result[None]] | None = None,
        *,
        context_operation: Callable[[CommandT, Event, Callable[[object], None]], object]
        | None = None,
        kind: str = "write",
        session_identity: tuple[str, int] | None = None,
    ) -> None:
        if not self.write_enabled:
            self._present_error(page, ErrorInfo("ROOT_WRITE_DENIED", "error.root_write_denied"))
            return
        if operation is None and context_operation is None:
            self._present_error(page, self._unavailable())
            return
        operation_id = command.operation_id

        def worker(cancelled: Event, progress: Callable[[object], None]) -> object:
            if context_operation is not None:
                return context_operation(command, cancelled, progress)
            if operation is None:
                raise RuntimeError("operation contract disappeared")
            return operation(command)

        cancel_hook: CancelHook | None = None
        if cancel is not None:

            def cancel_hook() -> Result[None]:
                cancelled = cancel(CancelOperationCommand(operation_id))
                if isinstance(cancelled, Ok) and cancelled.value is None:
                    return cancelled
                if isinstance(cancelled, Err):
                    return cancelled
                return Err((self._invalid_service_result(),))

        self._start(
            page,
            operation_id,
            worker,
            cancel_hook,
            kind=kind,
            session_identity=session_identity,
        )

    def _start(
        self,
        page: ScanPage | GradingPage | DashboardPage | SettingsPage,
        operation_id: str,
        operation: Operation,
        cancel_hook: CancelHook | None = None,
        *,
        kind: str = "write",
        session_identity: tuple[str, int] | None = None,
    ) -> bool:
        if self._closing:
            return False
        if self._worker_active():
            self._refuse_busy()
            return False
        if self._active_bridge is not None:
            # The previous operation has returned and only its thread is ending (see
            # _worker_active): start as soon as that thread is gone, never in parallel.
            self._deferred_start = partial(
                self._start,
                page,
                operation_id,
                operation,
                cancel_hook,
                kind=kind,
                session_identity=session_identity,
            )
            return True
        bridge = WorkerBridge(parent=self)
        self._active_page, self._active_operation_id, self._active_bridge = (
            page,
            operation_id,
            bridge,
        )
        self._active_kind = kind
        self._active_session_identity = session_identity
        self._active_cancellable = cancel_hook is not None
        bridge.progress.connect(self._progress)
        bridge.succeeded.connect(self._succeeded)
        bridge.failed.connect(self._failed)
        bridge.cancelled.connect(self._cancelled)
        bridge.terminal.connect(self._terminal)
        bridge.finished.connect(self._finished)
        bridge.close_finished.connect(self._close_finished)
        self.main_window.set_close_requires_controller(True)
        self._set_busy(page, True, operation_id)
        self.main_window.set_status(get_message("status.processing"))
        bridge.start(operation, cancel_hook=cancel_hook)
        return True

    def _worker_active(self) -> bool:
        """Whether work is still in progress, so a new action has to be refused.

        Once ``_terminal`` has run the pages look idle although the worker thread is still
        ending for a few milliseconds; refusing the next action then was wrong, so it waits
        for the thread instead (``_start``). ``_active_page`` is set by ``_start`` and
        cleared only by ``_terminal``, which marks exactly that moment.
        """
        if self._deferred_start is not None:
            return True
        bridge = self._active_bridge
        return bridge is not None and bridge.active and self._active_page is not None

    def _refuse_busy(self) -> None:
        """Tell the user an action must wait for the running one."""
        if self._closing:
            return
        _LOGGER.info(f"action_refused_busy kind={self._active_kind or 'unknown'}")
        self.main_window.show_error_dialog(_BUSY_TITLE, _BUSY_TEXT)

    def cancel_active(self, operation_id: object = None) -> None:
        if (
            not isinstance(operation_id, str)
            or not operation_id
            or operation_id != self._active_operation_id
            or self._active_bridge is None
        ):
            return
        self._active_bridge.cancel()

    def close(self) -> None:
        if self._closing:
            return
        if self.main_window.exam_page.currentWidget() is self.detail_page:
            self.detail_page.request_close()
            return
        self._closing = True
        self._shutdown_for_close()

    def _shutdown_for_close(self) -> None:
        self._closing = True
        self._deferred_start = None
        self._desktop_success = None
        self._desktop_busy = None
        bridge = self._active_bridge
        if bridge is None or not bridge.active:
            self.main_window.allow_close()
            return
        bridge.close()

    def _finished(self) -> None:
        bridge = self.sender()
        if not isinstance(bridge, WorkerBridge) or bridge is not self._active_bridge:
            return
        self._active_bridge = None
        self._retired_bridges.append(bridge)
        if len(self._retired_bridges) > 64:
            self._retired_bridges.popleft().deleteLater()
        if not self._closing:
            self.main_window.set_close_requires_controller(True)
        if self._id_fix_running:
            self._end_id_fix()
        if self._dashboard_reload_pending and not self._closing:
            self._dashboard_reload_pending = False
            # Tied to the page so a closing window cancels it.
            QTimer.singleShot(0, self.dashboard_page, self._reload_dashboard)
        if self._trash_entries_pending is not None and not self._closing:
            QTimer.singleShot(0, self.dashboard_page, self._open_trash)
        if self._form_detection_stale and not self._closing:
            self._form_detection_stale = False
            self._form_detection_paths = None
            current = self.scan_page.current_source()
            if current is not None:
                QTimer.singleShot(0, partial(self._detect_form, current))
        deferred, self._deferred_start = self._deferred_start, None
        if deferred is not None and not self._closing:
            deferred()

    def _close_finished(self) -> None:
        if not self._closing or self._close_finished_handled:
            return
        self._close_finished_handled = True
        self.main_window.allow_close()

    def _progress(self, progress: object) -> None:
        if self._closing or self._active_page is None:
            return
        if isinstance(progress, FullBackupProgress | FullRestoreProgress):
            verb = "백업" if isinstance(progress, FullBackupProgress) else "복구"
            self.main_window.set_status(f"전체 {verb} 중… 시험 {progress.done}/{progress.total}")
            return
        if isinstance(progress, ImportProgress):
            self.settings_page.set_update_state(
                self._update_prefs().enabled,
                f"이전 버전 자료를 가져오는 중입니다… 시험 {progress.done}/{progress.total}",
            )
            return
        if self._active_kind == "form-detection":
            # Detection runs beside the scan inputs, which stay editable meanwhile, so
            # pages of scans that were cleared or replaced are not shown.
            current = self.scan_page.current_source()
            if (
                isinstance(progress, _FormDetectionProgress)
                and not self._form_detection_stale
                and current is not None
                and tuple(current.paths) == self._form_detection_paths
            ):
                self.scan_page.set_form_detection_progress(
                    progress.pages_done, progress.pages_total
                )
            return
        if isinstance(self._active_page, ScanPage) and isinstance(progress, ScanProgress):
            self._active_page.set_progress(
                progress.completed,
                progress.total,
                progress.failed,
                elapsed_seconds=progress.elapsed_ms / 1000,
                eta_seconds=None if progress.eta_ms is None else progress.eta_ms / 1000,
                phase=progress.phase,
            )
            self.main_window.set_session_progress(_scan_session_progress(progress))
        elif isinstance(self._active_page, GradingPage) and isinstance(
            progress, GradingProgressDisplay
        ):
            self._active_page.set_grading_progress(progress)

    def _succeeded(self, result: object) -> None:
        if self._closing:
            return
        if self._active_kind in {
            "desktop-service",
            "profile-import",
            "data-import",
            "form-detection",
            "dashboard-action",
            *_FULL_BACKUP_KINDS,
        }:
            callback = self._desktop_success
            if callback is not None:
                callback(result)
            return
        if self._closing or self._active_page is None:
            return
        page = self._active_page
        connected_session: ConnectedSessionDisplay | None = None
        if self._active_kind in {"response-import", "fresh-response-import"}:
            if not isinstance(result, ConnectedSessionDisplay):
                self._present_error(page, self._invalid_service_result())
                self.main_window.set_status(get_message("status.failed"))
                return
            if self._active_kind == "fresh-response-import" and (
                result.revision != 1 or result.is_regrade
            ):
                self._present_error(page, self._invalid_service_result())
                self.main_window.set_status(get_message("status.failed"))
                return
            connected_session = result
        elif self._active_kind in {"write", "grading"}:
            if (
                not isinstance(result, SessionCreateResult | CommitGenerationResult)
                or not result.committed
                or result.operation_id != self._active_operation_id
            ):
                self._present_error(page, self._invalid_service_result())
                self.main_window.set_status(get_message("status.failed"))
                return
            session_display = self.services.session_display
            if session_display is None:
                self._present_error(page, self._unavailable())
                self.main_window.set_status(get_message("status.failed"))
                return
            session_display_result = session_display(result)
            if isinstance(session_display_result, Err):
                self._present_error(page, session_display_result.errors[0])
                self.main_window.set_status(get_message("status.failed"))
                return
            if not isinstance(session_display_result, Ok) or not isinstance(
                session_display_result.value, ConnectedSessionDisplay
            ):
                self._present_error(page, self._invalid_service_result())
                self.main_window.set_status(get_message("status.failed"))
                return
            connected_session = session_display_result.value
            if (
                connected_session.session_id != result.session_id
                or connected_session.revision != result.revision
            ):
                self._present_error(page, self._invalid_service_result())
                self.main_window.set_status(get_message("status.failed"))
                return
            self._present_warnings(session_display_result.warnings)

        if self._active_kind == "answer-key-validation" and self._validation_request is not None:
            if not isinstance(result, AnswerKeyValidationDisplay):
                self._present_error(page, self._invalid_service_result())
                self.main_window.set_status(get_message("status.failed"))
                return
            self.grading_page.set_validation_result(result)
        elif isinstance(page, ScanPage):
            if self._active_kind == "fresh-response-import":
                page.set_result(result, "응답 엑셀을 불러왔습니다.")
            else:
                page.set_result(result)
        elif self._active_kind == "grading":
            identity = self._active_session_identity
            if (
                identity is None
                or not isinstance(result, CommitGenerationResult)
                or not result.committed
                or result.session_id != identity[0]
                or result.revision != identity[1] + 1
                or connected_session is None
                or connected_session.session_id != result.session_id
                or connected_session.revision != result.revision
            ):
                self._present_error(page, self._invalid_service_result())
                self.main_window.set_status(get_message("status.failed"))
                return

        if connected_session is not None:
            self.grading_page.set_connected_session(connected_session)
            if self._active_kind == "grading":
                self.grading_page.set_result_available(
                    connected_session.session_id, connected_session.revision
                )
                self.grading_page.set_grading_history(connected_session.regrade_note)
            else:
                self.grading_page.set_grading_history("")
                self.grading_page.clear_result_available()
            self.grading_page.set_operation_id(uuid4().hex)
            self.main_window.set_current_session(connected_session.exam_name)
            self.main_window.set_grading_available(True)
            if self._active_kind == "grading":
                self.main_window.set_session_progress("정답/채점 완료")
            if self._active_kind == "fresh-response-import":
                self.main_window.navigate_to(self.main_window.GRADING_PAGE)
            elif isinstance(page, ScanPage):
                # Only the label: a session ID here would make the next scan reuse it.
                page.set_session(None, connected_session.exam_name)
                self.main_window.set_next_step(self.main_window.GRADING_PAGE)
        if isinstance(page, ScanPage):
            self.main_window.set_session_progress(
                "응답 엑셀을 불러왔습니다."
                if self._active_kind == "fresh-response-import"
                else "OMR 인식 완료"
            )
        self.main_window.set_status(get_message("status.completed"))

    def _failed(self, error: object) -> None:
        if self._closing:
            return
        code = _error_code(error)
        context = _error_context(error)
        if code == "ROOT_WRITE_DENIED" or getattr(error, "cause_type", None) in {
            "PermissionError",
            "UnauthorizedAccessException",
        }:
            diagnostic = _error_text(error)
            self.set_write_authority(False)
            self.main_window.show_diagnostic(diagnostic)
        _LOGGER.error(
            f"operation_failed kind={self._active_kind or 'unknown'} "
            f"operation_id={self._active_operation_id or 'none'} code={code} "
            f"context={context} cause={getattr(error, 'cause_type', None)}"
        )
        if self._active_kind == "form-detection":
            # Detection only helps choosing a profile, so it reports beside that choice.
            current = self.scan_page.current_source()
            expected, self._form_detection_paths = self._form_detection_paths, None
            if expected is not None and current is not None and tuple(current.paths) != expected:
                self._form_detection_stale = True
                return
            self._fail_form_detection(_error_text(error))
            return
        if self._active_kind in {
            "desktop-service",
            "profile-import",
            "data-import",
            "dashboard-action",
            *_FULL_BACKUP_KINDS,
        }:
            text = _error_text(error)
            self.main_window.show_diagnostic(text)
            if self._active_kind in _FULL_BACKUP_KINDS:
                title = "전체 백업" if self._active_kind == "full-backup" else "전체 복구"
                self.main_window.show_error_dialog(title, f"끝내지 못했습니다. {text}")
                if self._active_kind == "full-restore":
                    # Exams restored before the failure are listed once the list is read again.
                    self._dashboard_reload_pending = True
            if self._active_kind == "dashboard-action":
                self.main_window.show_error_dialog("작업을 완료하지 못했습니다", text)
                if self._refresh_after_action:
                    # The action may have changed some exams before it failed.
                    self._dashboard_reload_pending = True
            if self._active_page is self.settings_page:
                # The settings page says itself why its action did not happen.
                self.settings_page.set_save_error(message=text)
            if self._active_kind == "profile-import":
                self.scan_page.set_profile_import_error(text)
            if self._active_kind == "data-import":
                message = f"가져오지 못했습니다. {text}"
                self.settings_page.set_update_state(self._update_prefs().enabled, message)
                self.main_window.show_error_dialog("이전 버전 자료 가져오기", message)
                # Exams copied before the failure are listed once the dashboard is read again.
                self._dashboard_reload_pending = True
            return
        if not self._closing and self._active_page is not None:
            message = f"{_error_text(error)}\n오류 코드: {code}"
            log_path = self.main_window.diagnostic_log_path
            if log_path is not None:
                message += f"\n상세 로그: {log_path}"
            if isinstance(self._active_page, ScanPage | GradingPage):
                self._active_page.set_error(message)
            else:
                self.main_window.show_diagnostic(message)
            self.main_window.set_session_progress(f"작업 실패 · 오류 코드 {code}")
            self.main_window.set_status(get_message("status.failed"))

    def _cancelled(self) -> None:
        if self._closing:
            return
        if self._active_kind in {
            "desktop-service",
            "dashboard-action",
            "data-import",
            *_FULL_BACKUP_KINDS,
        }:
            self.main_window.set_status("작업이 취소되었습니다")
            return
        if self._closing or self._active_page is None:
            return
        if isinstance(self._active_page, ScanPage):
            self._active_page.set_cancelled()
            self.main_window.set_session_progress("OMR 인식 취소됨")
        elif isinstance(self._active_page, GradingPage):
            self._active_page.complete_cancel()
        self.main_window.set_status("작업이 취소되었습니다")

    def _terminal(self) -> None:
        page = self._active_page
        if page is not None and not self._closing:
            next_operation_id = uuid4().hex if isinstance(page, GradingPage) else None
            self._set_busy(page, False, next_operation_id)
            # Actions that report nothing themselves must not leave "처리 중" behind; a
            # reload after an action keeps that action's message.
            if self.main_window.status_label.text() == get_message("status.processing"):
                self.main_window.set_status(self._status_after_work or get_message("status.ready"))
        self._status_after_work = None
        self._active_page, self._active_operation_id = None, None
        self._active_kind = ""
        self._active_session_identity = None
        self._active_cancellable = False
        self._refresh_after_action = False
        self._desktop_success = None
        self._desktop_busy = None

    def _set_busy(
        self,
        page: ScanPage | GradingPage | DashboardPage | SettingsPage,
        busy: bool,
        operation_id: str | None,
    ) -> None:
        if isinstance(page, ScanPage):
            page.set_busy(
                busy,
                operation_id,
                cancellable=busy and self._active_cancellable,
            )
        elif isinstance(page, GradingPage):
            page.set_operation_id(operation_id)
            page.set_busy(busy)
            if busy and not self._active_cancellable:
                page.cancel_button.setEnabled(False)
        elif isinstance(page, SettingsPage):
            page.set_busy(busy, _SETTINGS_BUSY_TEXT.get(self._active_kind) if busy else None)
        else:
            page.set_busy(busy)

    def _present_error(
        self,
        page: ScanPage | GradingPage | DashboardPage | SettingsPage,
        error: object,
    ) -> None:
        code = _error_code(error)
        context = _error_context(error)
        _LOGGER.error(
            f"operation_rejected kind={self._active_kind or 'synchronous'} "
            f"operation_id={self._active_operation_id or 'none'} code={code} "
            f"context={context} cause={getattr(error, 'cause_type', None)}"
        )
        if isinstance(page, ScanPage | GradingPage):
            message = f"{_error_text(error)}\n오류 코드: {code}"
            log_path = self.main_window.diagnostic_log_path
            if log_path is not None:
                message += f"\n상세 로그: {log_path}"
            page.set_error(message)
            self.main_window.set_session_progress(f"작업 실패 · 오류 코드 {code}")
        else:
            self.main_window.show_diagnostic(_error_text(error))

    def _pick_profile(self) -> None:
        picker = self.services.profile_picker
        if picker is None:
            self._present_error(self.scan_page, self._unavailable())
            return
        selection = picker()
        if selection is None:
            self.scan_page.set_profile_picker_cancelled()
        else:
            self._import_profile(selection)

    def _pick_settings_profile(self) -> None:
        if not self.write_enabled:
            self.settings_page.set_write_enabled(False, get_message("status.read_only"))
            return
        picker = self.services.profile_picker
        if picker is None:
            self.settings_page.set_save_error(self._unavailable())
            return
        selection = picker()
        if selection is not None:
            self._import_profile(selection)

    def _refresh_profile_catalog(self) -> tuple[SettingsProfileCandidate, ...]:
        catalog_loader = self.services.profile_catalog
        if catalog_loader is None:
            self.scan_page.set_profiles(())
            self.settings_page.set_profile_candidates(())
            return ()
        catalog = catalog_loader()
        if isinstance(catalog, Err):
            self.settings_page.set_save_error(catalog.errors[0])
            return ()
        profiles: list[ValidatedProfileState] = []
        candidates: list[SettingsProfileCandidate] = []
        for item in catalog.value:
            diagnostic = (
                None
                if item.is_valid
                else _error_text(item.diagnostics[0])
                if item.diagnostics
                else "프로필을 검증할 수 없습니다."
            )
            candidates.append(SettingsProfileCandidate(item.filename, item.is_valid, diagnostic))
            if item.profile is not None:
                dimensions = (
                    (item.profile.page.source_width, item.profile.page.source_height)
                    if item.profile.page is not None
                    else None
                )
                profiles.append(
                    ValidatedProfileState(
                        form_label(item.profile, item.filename),
                        item.filename,
                        dimensions,
                        form_summary(item.profile),
                        tuple(_error_text(error) for error in item.diagnostics),
                        validated=item.is_valid,
                    )
                )
        self.scan_page.set_profiles(tuple(profiles))
        self.settings_page.set_profile_candidates(tuple(candidates))
        return tuple(candidates)

    def _import_profile(self, selection: ImportSelection) -> None:
        if not isinstance(selection, ImportSelection) or selection.kind is not ImportKind.PROFILE:
            raise TypeError("selection must be a profile ImportSelection")
        if not self.write_enabled:
            self._present_error(
                self.scan_page, ErrorInfo("ROOT_WRITE_DENIED", "error.root_write_denied")
            )
            return
        if self._settings_snapshot is None:
            self._present_error(
                self.scan_page,
                ErrorInfo("SETTINGS_UNAVAILABLE", "error.settings_unavailable"),
            )
            return
        importer = self.services.profile_import
        if importer is None:
            self._present_error(self.scan_page, self._unavailable())
            return
        self.scan_page.set_profile_importing(selection.paths[0])
        self._start_desktop_action(
            self.settings_page,
            lambda: importer(
                ProfileImportRequest(selection.paths[0], CollisionPolicy.ERROR, None, "controller")
            ),
            self._finish_profile_import,
            self.settings_page.set_busy,
            kind="profile-import",
        )

    def _finish_profile_import(self, result: object) -> None:
        if not isinstance(result, ProfileImportResult):
            self.settings_page.set_save_error(self._invalid_service_result())
            return
        candidates = self._refresh_profile_catalog()
        candidate = next((item for item in candidates if item.name == result.stored_name), None)
        if candidate is None:
            self.settings_page.set_save_error(self._invalid_service_result())
            self.scan_page.set_profile_import_error(
                "불러온 OMR 프로필을 목록에서 찾을 수 없습니다."
            )
            return
        self.settings_page.set_imported_profile(candidate, candidates)
        self.scan_page.select_profile(result.stored_name)

    def _detect_form(self, selection: ImportSelection) -> None:
        """Identify the form of newly chosen scans in the background."""
        detect = self.services.form_detect
        if detect is None or self._closing:
            return
        if (
            self._active_kind == "form-detection"
            and self._worker_active()
            and tuple(selection.paths) == self._form_detection_paths
        ):
            self._form_detection_stale = False
            return  # the same scans are already being detected
        if self._worker_active():
            # Detection only helps; the profile can still be chosen by hand meanwhile. It
            # runs for the current scans once the other action ends, and no result for
            # earlier scans stays on screen until then.
            self._form_detection_stale = True
            self.scan_page.set_form_detecting()
            return
        paths = tuple(selection.paths)
        self._form_detection_paths = paths
        self._form_detection_stale = False
        self._form_detection_choices = self.scan_page.manual_profile_choices
        self.scan_page.set_form_detecting()
        self._start_reporting_action(
            self.dashboard_page,
            lambda report: detect(paths, _detection_reporter(report)),
            self._finish_form_detection,
            self.dashboard_page.set_busy,
            kind="form-detection",
        )

    def _finish_form_detection(self, result: object) -> None:
        # Desktop actions never reset the "processing" status, and detection ends quietly.
        self.main_window.set_status(get_message("status.ready"))
        current = self.scan_page.current_source()
        expected, self._form_detection_paths = self._form_detection_paths, None
        if expected is not None and (current is None or tuple(current.paths) != expected):
            # The user picked other scans (or cleared them) meanwhile: this result
            # describes the old scans, so it is dropped and the new ones are detected.
            self._form_detection_stale = current is not None
            return
        if not isinstance(result, FormDetection):
            self._fail_form_detection(_error_text(self._invalid_service_result()))
            return
        if self.scan_page.manual_profile_choices != self._form_detection_choices:
            # A profile picked by hand while detection ran stands; nothing is saved either.
            self.scan_page.set_form_detected(
                f"{result.summary}\n직접 고른 프로필을 그대로 사용합니다."
            )
            return
        profile_filename = result.profile_filename
        if profile_filename is None:
            self._confirm_new_form(result)
            return
        self._refresh_profile_catalog()
        if self.scan_page.select_profile(profile_filename):
            notes = [
                note
                for note in (_unmarked_rows_note(result), _mixed_form_warning(result))
                if note is not None
            ]
            self.scan_page.set_form_detected(
                f"{result.summary}\n저장된 양식 '{profile_filename}'을(를) 찾아 지정했습니다. "
                "다른 양식이면 목록에서 바꾸세요." + "".join(f"\n{note}" for note in notes),
                warning=bool(notes),
            )
        else:
            self._fail_form_detection(
                "저장된 양식을 목록에서 찾을 수 없습니다. OMR 프로필을 직접 선택하세요."
            )

    def _confirm_new_form(self, detection: FormDetection) -> None:
        notes = [
            note
            for note in (_header_rows_note(detection), _mixed_form_warning(detection))
            if note is not None
        ]
        dialog = self._form_confirm_factory(
            detection.preview_png,
            detection.summary,
            " ".join(notes) if notes else None,
            self.main_window,
        )
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if not accepted:
            self.scan_page.set_form_detection_failed(
                "자동 인식한 양식을 사용하지 않았습니다. OMR 프로필을 직접 선택하세요."
            )
            return
        self._save_detected_form(detection)

    def _save_detected_form(self, detection: FormDetection) -> None:
        if not self.write_enabled:
            self._form_save_failed(ErrorInfo("ROOT_WRITE_DENIED", "error.root_write_denied"))
            return
        save = self.services.form_save
        if save is None:
            self._form_save_failed(self._unavailable())
            return
        payload = detection.generated_profile
        if payload is None:
            self._form_save_failed(self._invalid_service_result())
            return
        saved = save(payload, detection.suggested_filename)
        if isinstance(saved, Err):
            self._form_save_failed(saved.errors[0])
            return
        if not isinstance(saved, Ok) or not isinstance(saved.value, ProfileImportResult):
            self._form_save_failed(self._invalid_service_result())
            return
        stored_name = saved.value.stored_name
        self._refresh_profile_catalog()
        if self.scan_page.select_profile(stored_name):
            self.scan_page.set_form_detected(
                f"{detection.summary}\n새 양식으로 저장해 지정했습니다: '{stored_name}'"
            )
        else:
            self._fail_form_detection(
                "저장한 양식을 목록에서 찾을 수 없습니다. OMR 프로필을 직접 선택하세요."
            )

    def _form_save_failed(self, error: ErrorInfo) -> None:
        self._present_error(self.scan_page, error)
        self._fail_form_detection(_error_text(error))

    def _fail_form_detection(self, message: str) -> None:
        self.scan_page.set_form_detection_failed(message)
        self.main_window.set_status(get_message("status.failed"))

    def _apply_settings_snapshot(self, settings: Settings, revision: int) -> None:
        self._settings_snapshot = settings
        self._settings_revision = revision
        self.settings_page.set_settings(settings, revision)
        self.scan_page.set_defaults(settings.default_profile, settings.default_sensitivity)

    def _pick_source(self, kind: ImportKind) -> None:
        picker = self.services.source_picker
        if picker is None:
            self._present_error(self.scan_page, self._unavailable())
            return
        selection = picker(kind)
        if selection is None:
            self.scan_page.set_source_picker_cancelled()
        else:
            self.scan_page.set_source(selection)

    def _pick_roster(self, kind: ImportKind) -> None:
        picker = self.services.roster_picker
        if picker is None:
            self._present_error(self.scan_page, self._unavailable())
            return
        selection = picker(kind)
        if selection is None:
            self.scan_page.set_roster_picker_cancelled()
        else:
            self.scan_page.set_roster(selection.paths[0])

    def _check_roster(self, path: str) -> None:
        # A quick read of the chosen roster: what is wrong shows now rather than after the
        # scan, the columns read can be checked, and rows sharing a student ID are easy to miss:
        # the scan would quietly use the first row's name.
        preview = preview_roster(path)
        if isinstance(preview, Err):
            error = preview.errors[0]
            self.scan_page.set_roster_summary("명단을 읽지 못했습니다")
            self.scan_page.set_roster_warning(roster_reason(error.code, error.field_path))
            return
        self.scan_page.set_roster_summary(roster_summary_text(preview.value))
        self.scan_page.set_roster_warning(roster_warning_text(preview.value))

    def _choose_exam_roster(self) -> None:
        if self.services.exam_rosters is None:
            self._present_error(self.scan_page, self._unavailable())
            return
        dialog = RosterHistoryDialog(self.services.exam_rosters(), self.main_window)
        chosen = dialog.selected() if dialog.exec() == QDialog.DialogCode.Accepted else None
        dialog.deleteLater()
        if chosen is not None:
            self.scan_page.set_exam_roster(
                EXAM_ROSTER_PREFIX + chosen.session_id, chosen.exam_name, chosen.students
            )

    def _sample_roster(self) -> None:
        if not self.write_enabled:
            self._present_error(
                self.scan_page, ErrorInfo("ROOT_WRITE_DENIED", "error.root_write_denied")
            )
            return
        if self.services.sample_roster is None:
            self._present_error(self.scan_page, self._unavailable())
            return
        self.services.sample_roster()

    def _pick_answer_key(self, request: GradingPageRequest) -> None:
        if self._worker_active():
            self._refuse_busy()
            return
        picker = self.services.answer_key_picker
        if picker is None:
            self._present_error(self.grading_page, self._unavailable())
            return
        selection = picker(request)
        if selection is not None:
            self.grading_page.set_answer_key_selection(*selection)
            self._validate_answer_key(
                replace(
                    request,
                    answer_key_path=selection[0],
                    answer_key_sheet=selection[1],
                )
            )

    def _validate_answer_key(self, request: GradingPageRequest) -> None:
        if request.answer_key_path is None or request.answer_key_sheet is None:
            self._present_error(self.grading_page, self._unavailable())
            return
        service = self.services.answer_key
        if service is None:
            self._present_error(self.grading_page, self._unavailable())
            return
        validation_request = AnswerKeyRequest(request.answer_key_path, request.answer_key_sheet)
        self._validation_request = validation_request
        grading = self.services.grading

        def validate(_: Event, __: Callable[[object], None]) -> object:
            # The exam's answer sheets decide how many questions the summary counts.  If they
            # cannot be read here, grading still refuses a key that asks past the form.
            printed = (
                grading.form_questions(request.session_id, request.revision)
                if grading is not None
                else None
            )
            display = GradingPresenter.validation(
                service.validate_answer_key(validation_request),
                printed.value if isinstance(printed, Ok) else None,
            )
            return replace(
                display,
                source_path=validation_request.path,
                sheet_name=validation_request.sheet_name,
            )

        self._start(
            self.grading_page,
            request.operation_id,
            validate,
            kind="answer-key-validation",
        )

    def _pick_other_response(self, request: GradingPageRequest) -> None:
        if self._worker_active():
            self._refuse_busy()
            return
        picker = self.services.other_response_picker
        importer = self.services.import_response_selection
        if picker is None or importer is None:
            self._present_error(self.grading_page, self._unavailable())
            return
        selection = picker(request)
        if selection is None:
            return

        def import_response(command: GradingPageRequest) -> object:
            return importer(command, selection)

        self.grading_page.clear_result_available()
        self._start_write(
            self.grading_page,
            request,
            import_response,
            kind="response-import",
        )

    def _sample_answer_key(self, request: GradingPageRequest) -> None:
        if not self.write_enabled:
            self._present_error(
                self.grading_page, ErrorInfo("ROOT_WRITE_DENIED", "error.root_write_denied")
            )
            return
        if self.services.sample_answer_key is None:
            self._present_error(self.grading_page, self._unavailable())
            return
        self.services.sample_answer_key(request)

    def _navigate_results(self, request: GradingPageRequest) -> None:
        navigation = self.services.result_navigation
        if navigation is None:
            self._present_error(self.grading_page, self._unavailable())
            return
        loader = self.services.dashboard_load
        if loader is None:
            navigation(request)
            return
        self._start_desktop_action(
            self.dashboard_page,
            loader,
            lambda result: self._finish_result_navigation(result, request),
            self.dashboard_page.set_busy,
        )

    def _finish_result_navigation(
        self, result: object, request: GradingPageRequest
    ) -> None:
        if not isinstance(result, DashboardListing | _DashboardWorkerValue):
            self.main_window.show_diagnostic(_error_text(self._invalid_service_result()))
            return
        self.dashboard_page.set_entries(result.entries)
        navigation = self.services.result_navigation
        if navigation is not None:
            navigation(request)
        self._present_warnings(result.warnings)

    def _reset_scan(self) -> None:
        self.main_window.set_status("입력 항목을 초기화했습니다.")

    def _present_warnings(self, warnings: tuple[ErrorInfo | WorkerError, ...]) -> None:
        for warning in warnings:
            _LOGGER.warning(
                f"operation_warning kind={self._active_kind or 'synchronous'} "
                f"code={warning.code} context={_error_context(warning)} "
                f"cause={warning.cause_type}"
            )
            if warning.code in _HIDDEN_WARNING_CODES:
                continue
            self.main_window.show_diagnostic(_error_text(warning))

    @staticmethod
    def _unavailable() -> ErrorInfo:
        return ErrorInfo(
            "SERVICE_UNAVAILABLE",
            "error.service_unavailable",
            context={"reason": "현재 작업 서비스를 사용할 수 없습니다."},
        )

    @staticmethod
    def _invalid_service_result() -> ErrorInfo:
        return ErrorInfo(
            "INVALID_SERVICE_RESULT",
            "error.invalid_service_result",
            context={"reason": "작업 서비스가 올바르지 않은 응답을 반환했습니다."},
        )


__all__ = ["AppController", "FreshResponseIntent", "ServicePorts"]
