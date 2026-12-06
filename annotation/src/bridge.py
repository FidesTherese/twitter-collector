"""Expose the desktop's named operations and serialize access to the service."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from threading import Event, Lock, Thread
from typing import TypeVar

from .errors import AnnotationError, Result
from .models import Preferences, ProjectSummary, WorkspaceState
from .service import AnnotationService, DatabaseInspection, ExtractionView

T = TypeVar("T")


def _unexpected_error() -> AnnotationError:
    """Report an unexpected failure without leaking source text or a traceback.

    The frontend can still ask for the current saved state after this result.

    Returns:
        (AnnotationError) Safe INTERNAL_ERROR with a next step for the user.
    """
    return AnnotationError(
        "INTERNAL_ERROR",
        "Twitter Annotator could not finish this action. Reopen the project to check its saved state.",
    )


class AnnotationBridge:
    """Expose only the named GUI operations to the embedded browser.

    PyWebView calls public methods on worker threads. A mutex serializes them;
    native callbacks and other objects stay private so they are not exposed.

    Args:
        service (AnnotationService): Local domain service using the held writer lock.
        picker (Callable[[], str | None] | None): Native file chooser; null means cancellation.
        confirm_exit (Callable[[str], bool] | None): Native confirmation after a repair fails.
        close_window (Callable[[], None] | None): Schedules approved native destruction.
        report_repairs (Callable[[tuple[str, ...]], None] | None): UI advisory with repaired export basenames.
    """

    def __init__(
        self,
        service: AnnotationService,
        *,
        picker: Callable[[], str | None] | None = None,
        confirm_exit: Callable[[str], bool] | None = None,
        close_window: Callable[[], None] | None = None,
        report_repairs: Callable[[tuple[str, ...]], None] | None = None,
    ):
        """Connect domain operations and optional native callbacks to one bridge.

        The optional callbacks allow offline tests to use exactly the same API.

        Args:
            service (AnnotationService): Owns the active project and its state.
            picker (Callable[[], str | None] | None): Returns the selected path or null.
            confirm_exit (Callable[[str], bool] | None): Returns true to exit with pending repair.
            close_window (Callable[[], None] | None): Schedules native close, without waiting.
            report_repairs (Callable[[tuple[str, ...]], None] | None): Receives repaired file basenames in dataset order.
        """
        self._service = service
        self._picker = picker
        self._confirm_exit = confirm_exit
        self._close_window = close_window
        self._report_repairs = report_repairs
        self._serial = Lock()
        self._exit_claim = Lock()
        self._exit_approved = Event()

    def _run(self, operation: Callable[[], T]) -> Result[T]:
        """Execute a callable under the mutex and wrap its validated JSON result.

        Optional repair notification failures do not invalidate a successful save.

        Args:
            operation (Callable[[], T]): One operation returning its declared JSON shape.

        Returns:
            (Result[T]) Success with typed data, or error with code, message and retryable flag.
        """
        try:
            with self._serial:
                if self._exit_claim.locked() or self._exit_approved.is_set():
                    raise AnnotationError(
                        "INVALID_SESSION",
                        "The application is closing. Wait for the current action to finish.",
                        True,
                    )
                result = operation()
                repairs = self._service.take_repairs()
                if repairs and self._report_repairs is not None:
                    with suppress(Exception):
                        self._report_repairs(repairs)
            return {"ok": True, "data": result}
        except AnnotationError as error:
            return error.to_result()
        except Exception:
            return _unexpected_error().to_result()

    def pick_database(self) -> Result[str | None]:
        """Let the user choose one local .db file using the native picker.

        Cancelling never changes the database selection or creates a project.

        Returns:
            (Result[str | None]) Success with selected path or null, or a safe error.
        """
        return self._run(self._picker if self._picker is not None else lambda: None)

    def inspect_database(self, path: object) -> Result[DatabaseInspection]:
        """Validate a source before extracting it, without writing files.

        Args:
            path (object): String path to an existing local .db file.

        Returns:
            (Result[DatabaseInspection]) Account, resolved path and both raw counts, or an error.
        """
        return self._run(lambda: self._service.inspect_database(path))

    def extract_database(
        self, path: object, overwrite_confirmed: object
    ) -> Result[ExtractionView]:
        """Validate and publish the source arrays under the writer lock.

        Args:
            path (object): String path to the local SQLite database.
            overwrite_confirmed (object): Boolean; true authorizes a permitted overwrite only.

        Returns:
            (Result[ExtractionView]) Account, raw counts and opaque token, or an error.
        """
        return self._run(
            lambda: self._service.extract_database(path, overwrite_confirmed)
        )

    def create_project(
        self, token: object, labels: object, initial_dataset: object
    ) -> Result[WorkspaceState]:
        """Create and open a project using the verified extraction and locked labels.

        Args:
            token (object): String token returned by the most recent extraction.
            labels (object): Ordered array of one or more distinct, nonblank Unicode strings.
            initial_dataset (object): Explicit posts or replies selection.

        Returns:
            (Result[WorkspaceState]) Newly persisted project state or a safe validation/write error.
        """
        return self._run(
            lambda: self._service.create_project(token, labels, initial_dataset)
        )

    def list_projects(self) -> Result[list[ProjectSummary]]:
        """List saved projects, including those that cannot be opened.

        This read does not alter metadata or repair any generated result.

        Returns:
            (Result[list[ProjectSummary]]) Newest-first summaries with availability or an error.
        """
        return self._run(self._service.list_projects)

    def resume_project(self, project_id: object) -> Result[WorkspaceState]:
        """Validate a project and reconcile its results before displaying it.

        Args:
            project_id (object): String UUID from the saved project list.

        Returns:
            (Result[WorkspaceState]) Reopened workspace or an integrity/repair error.
        """
        return self._run(lambda: self._service.resume_project(project_id))

    def get_state(self) -> Result[WorkspaceState]:
        """Refresh the current view after a stale request without repeating it.

        The recovery flag does not expose a new cursor before reconciliation.

        Returns:
            (Result[WorkspaceState]) Last acknowledged workspace or no-active-project error.
        """
        return self._run(self._service.get_state)

    def annotate(self, context: object, label: object) -> Result[WorkspaceState]:
        """Assign one existing label to the selected raw record and advance safely.

        Args:
            context (object): MutationContext with project_id, revision, dataset and nullable index.
            label (object): One exact string from the ordered label set; never an array.

        Returns:
            (Result[WorkspaceState]) New acknowledged state or an error without optimistic advance.
        """
        return self._run(lambda: self._service.mutate(context, "annotate", label))

    def skip(self, context: object, confirmed: object) -> Result[WorkspaceState]:
        """Record an explicit skip and move to the next eligible record.

        Args:
            context (object): MutationContext with project_id, revision, dataset and nullable index.
            confirmed (object): Boolean consent to remove an existing label, required only if labeled.

        Returns:
            (Result[WorkspaceState]) New acknowledged state or a confirmation/write error.
        """
        return self._run(lambda: self._service.mutate(context, "skip", confirmed))

    def navigate(self, context: object, direction: object) -> Result[WorkspaceState]:
        """Move among eligible records without changing any decisions or undo history.

        Args:
            context (object): MutationContext with project_id, revision, dataset and nullable index.
            direction (object): The string previous or next; movement never wraps.

        Returns:
            (Result[WorkspaceState]) Acknowledged state with the persisted cursor, or an error.
        """
        return self._run(lambda: self._service.mutate(context, "navigate", direction))

    def jump(self, context: object, index: object) -> Result[WorkspaceState]:
        """Visit an exact raw record, refusing an index without eligible text.

        Args:
            context (object): MutationContext with project_id, revision, dataset and nullable index.
            index (object): Zero-based integer raw index; the UI converts one-based input.

        Returns:
            (Result[WorkspaceState]) State at the requested index, or a diagnostic.
        """
        return self._run(lambda: self._service.mutate(context, "jump", index))

    def clear_annotation(self, context: object) -> Result[WorkspaceState]:
        """Remove the current label without moving the cursor.

        Args:
            context (object): MutationContext with project_id, revision, dataset and nullable index.

        Returns:
            (Result[WorkspaceState]) Acknowledged unreviewed record or an error.
        """
        return self._run(lambda: self._service.mutate(context, "clear"))

    def undo(self, context: object) -> Result[WorkspaceState]:
        """Reverse the latest decision in the active dataset only.

        Args:
            context (object): MutationContext with project_id, revision, dataset and nullable index.

        Returns:
            (Result[WorkspaceState]) Restored decision and cursor, or a diagnostic.
        """
        return self._run(lambda: self._service.mutate(context, "undo"))

    def switch_dataset(
        self, context: object, dataset: object
    ) -> Result[WorkspaceState]:
        """Open the other dataset at its own saved position.

        Args:
            context (object): MutationContext with project_id, revision, dataset and nullable index.
            dataset (object): Destination dataset string posts or replies.

        Returns:
            (Result[WorkspaceState]) Persisted active dataset and both progress objects, or an error.
        """
        return self._run(lambda: self._service.mutate(context, "switch", dataset))

    def save_project(self, project_id: object) -> Result[WorkspaceState]:
        """Reconcile a project's committed state and generated results.

        Args:
            project_id (object): String UUID of the active project, independent of its revision.

        Returns:
            (Result[WorkspaceState]) Reconciled authoritative state or repair error.
        """
        return self._run(lambda: self._service.save_project(project_id))

    def close_project(self, project_id: object) -> Result[None]:
        """Reconcile the current project and release it before opening another one.

        Args:
            project_id (object): String UUID of the active project.

        Returns:
            (Result[None]) Null after safe close, or a failure that leaves the project open.
        """
        return self._run(lambda: self._service.close_project(project_id))

    def get_preferences(self) -> Result[Preferences]:
        """Load local theme and font settings independently of any project.

        Returns:
            (Result[Preferences]) Theme light/dark and integer font_size, or a diagnostic.
        """
        return self._run(self._service.get_preferences)

    def set_preferences(self, theme: object, font_size: object) -> Result[Preferences]:
        """Validate and save local appearance settings.

        Args:
            theme (object): Light or dark string in lowercase.
            font_size (object): Whole content font size in CSS pixels, from 12 to 28.

        Returns:
            (Result[Preferences]) Persisted theme and font_size, or a diagnostic.
        """
        return self._run(lambda: self._service.set_preferences(theme, font_size))

    def request_exit(self) -> Result[None]:
        """Begin the same guarded shutdown used for a native title-bar close.

        Duplicate requests do not interrupt the already queued shutdown.

        Returns:
            (Result[None]) Null once shutdown is scheduled, or an error if repair prevents it.
        """
        if not self._exit_claim.acquire(blocking=False):
            return {"ok": True, "data": None}
        return self._finish_exit()

    def _on_window_closing(self) -> bool:
        """Answer the native closing event without waiting for disk work or a prompt.

        WinForms calls this on its UI thread. Only a previously approved close can
        proceed; a new request moves the reconciliation to a worker.

        Returns:
            (bool) True if the native window may close now, otherwise false.
        """
        if self._exit_approved.is_set():
            return True
        if self._exit_claim.acquire(blocking=False):
            Thread(
                target=self._finish_exit, name="annotation-shutdown", daemon=True
            ).start()
        return False

    def _finish_exit(self) -> Result[None]:
        """Wait for ongoing operations and reconcile before approving native close.

        An explicit confirmation can close with pending repair. This never discards
        committed metadata. The caller owns the exit claim when entering.

        Returns:
            (Result[None]) Null once the close is scheduled; safe failure if it remains open.
        """
        try:
            with self._serial:
                if not self._exit_approved.is_set():
                    try:
                        self._service.close_current()
                    except AnnotationError as error:
                        if self._confirm_exit is None or not self._confirm_exit(
                            f"{error}\n\nExit anyway? Saved decisions will be kept. Repair the result when you reopen the project."
                        ):
                            return error.to_result()
                    self._exit_approved.set()
                    if self._close_window is not None:
                        self._close_window()
            return {"ok": True, "data": None}
        except Exception:
            self._exit_approved.clear()
            return _unexpected_error().to_result()
        finally:
            self._exit_claim.release()
