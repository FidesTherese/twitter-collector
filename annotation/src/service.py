"""Run the annotation workflow independently of the desktop UI and collector."""

from __future__ import annotations

from bisect import bisect_left
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypedDict, cast
from uuid import uuid4

from .errors import AnnotationError
from .models import (
    MAX_REVISION,
    DatasetSession,
    Decision,
    MutationContext,
    Preferences,
    ProjectState,
    ProjectSummary,
    WorkspaceState,
    build_workspace,
    is_uuid,
    utc_now,
    validate_labels,
)
from .repository import ProjectRepository
from .source import DATASETS, Dataset, DatasetCounts, DatasetRows, read_source

Mutation = Literal["annotate", "skip", "navigate", "jump", "clear", "undo", "switch"]


class DatabaseInspection(TypedDict):
    """Report validated source identity and the raw row counts before extraction.

    Path is resolved and counts always contains both dataset names.
    """

    account_name: str
    counts: DatasetCounts
    path: str


class ExtractionView(TypedDict):
    """Report the published extraction and a token for creating one project.

    The token is opaque to JavaScript and depends on both exact snapshot hashes.
    """

    account_name: str
    counts: DatasetCounts
    token: str


@dataclass(frozen=True, slots=True)
class ExtractionReceipt:
    """Bind the most recent extraction token to a source and two exact hashes.

    Project creation rereads the files and verifies this receipt before proceeding.

    Args:
        token (str): Unpredictable, one-use identifier scoped to this application instance.
        account_name (str): Preserved source filename stem.
        source_db (str): Resolved original database path.
        hashes (dict[Dataset, str]): SHA-256 hex digest of each saved dataset.
    """

    token: str
    account_name: str
    source_db: str
    hashes: dict[Dataset, str]


@dataclass(slots=True)
class OpenProject:
    """Hold an open project's exact snapshots and acknowledged metadata.

    A committed-but-unpublished candidate is kept separately, so the UI cannot
    accidentally treat an unacknowledged decision as a new record to edit.

    Args:
        acknowledged (ProjectState): Last workspace state confirmed to the caller.
        rows (dict[Dataset, DatasetRows]): Both exact source snapshots, in raw order.
        pending_repair (ProjectState | None): Committed candidate awaiting reconciliation.
    """

    acknowledged: ProjectState
    rows: dict[Dataset, DatasetRows]
    pending_repair: ProjectState | None = None


class AnnotationService:
    """Control one active project and one pending extraction token.

    The caller serializes operations and holds the writer lock for the repository.
    No operation needs a user interface, native browser, or crawler credentials.

    Args:
        store (ProjectRepository): Repository for the exclusively held runtime root.
    """

    def __init__(self, store: ProjectRepository):
        """Initialize the empty service without opening a project or touching the disk.

        Args:
            store (ProjectRepository): Reads and writes validated annotation artifacts.
        """
        self._store = store
        self._open: OpenProject | None = None
        self._receipt: ExtractionReceipt | None = None
        self._repairs: tuple[str, ...] = ()

    def inspect_database(self, path: object) -> DatabaseInspection:
        """Validate the database without publishing or creating any project files.

        Args:
            path (object): Expected string containing a local .db path.

        Returns:
            (DatabaseInspection) Account name, resolved path, and raw counts for posts and replies.

        Raises:
            AnnotationError: If the path, schema or values are invalid.
        """
        source = read_source(path)
        return {
            "account_name": source.account_name,
            "counts": source.count_rows(),
            "path": str(source.path),
        }

    def extract_database(
        self, path: object, overwrite_confirmed: object
    ) -> ExtractionView:
        """Re-read and publish both datasets, then issue a project creation token.

        A new successful extraction supersedes the previous token. The token does
        not grant permission to use a changed or partially published snapshot.

        Args:
            path (object): Expected string containing the source database path.
            overwrite_confirmed (object): True only after confirmation; must be boolean.

        Returns:
            (ExtractionView) Opaque token, account name, and both raw dataset counts.

        Raises:
            AnnotationError: If the inputs, extracted data, or publication are invalid.
        """
        if type(overwrite_confirmed) is not bool:
            raise AnnotationError(
                "INVALID_SESSION",
                "Confirm snapshot replacement with a true or false choice.",
            )
        source = read_source(path)
        hashes = self._store.extract_snapshots(source, overwrite_confirmed)
        token = uuid4().hex
        self._receipt = ExtractionReceipt(
            token, source.account_name, str(source.path), hashes
        )
        return {
            "account_name": source.account_name,
            "counts": source.count_rows(),
            "token": token,
        }

    def create_project(
        self, token: object, labels: object, initial_dataset: object
    ) -> WorkspaceState:
        """Lock the label set and allocate two dataset sessions from exact snapshots.

        Invalid labels or failed project creation do not consume the current token.

        Args:
            token (object): Opaque token from the most recent successful extraction.
            labels (object): Nonempty ordered array of distinct Unicode strings after trimming.
            initial_dataset (object): User's explicit choice of posts or replies.

        Returns:
            (WorkspaceState) Newly persisted project, initial cursor, and both progress objects.

        Raises:
            AnnotationError: If an open project, invalid input, or invalid snapshot prevents creation.
        """
        self._require_closed()
        receipt = self._receipt
        if receipt is None or not isinstance(token, str) or receipt.token != token:
            raise AnnotationError(
                "INVALID_SESSION",
                "Validate and extract the database before starting this project.",
            )
        label_set = validate_labels(labels)
        dataset = self._validate_dataset(initial_dataset)
        rows = self._store.load_snapshots(receipt.account_name, receipt.hashes)
        project = self._store.allocate_project(
            receipt.account_name,
            receipt.source_db,
            label_set,
            dataset,
            receipt.hashes,
            rows,
        )
        self._open = OpenProject(project, rows)
        self._receipt = None
        return self.get_state()

    def _require_closed(self) -> None:
        """Require callers to close the active project before opening another one.

        This avoids losing the current session when a new project fails to open.

        Raises:
            AnnotationError: If the service already holds a project.
        """
        if self._open is not None:
            raise AnnotationError(
                "INVALID_SESSION",
                "Save and close the current project before opening another one.",
            )

    def list_projects(self) -> list[ProjectSummary]:
        """List saved projects with progress or an actionable unavailability reason.

        This does not change the current project or repair any artifacts.

        Returns:
            (list[ProjectSummary]) Project identities and available metadata/progress, newest first.

        Raises:
            AnnotationError: If the project directory cannot be read.
        """
        return self._store.list_projects()

    def resume_project(self, project_id: object) -> WorkspaceState:
        """Open a saved project only after validation and export reconciliation.

        The original source database is not needed on resume.

        Args:
            project_id (object): Expected canonical UUID from the saved projects list.

        Returns:
            (WorkspaceState) Saved labels, active dataset, position and available actions.

        Raises:
            AnnotationError: If identity, metadata, snapshots or export repairs fail.
        """
        self._require_closed()
        if not isinstance(project_id, str) or not is_uuid(project_id):
            raise AnnotationError(
                "INVALID_SESSION", "Select a saved project with a valid ID."
            )
        project, rows = self._store.open_project(project_id)
        self._repairs = self._store.reconcile_exports(project, rows)
        self._open = OpenProject(project, rows)
        self._receipt = None
        return self.get_state()

    def _require_open(self) -> OpenProject:
        """Find the current project without accepting a client-supplied fallback.

        Returns:
            (OpenProject) Acknowledged state, checked rows and optional pending repair.

        Raises:
            AnnotationError: If no project is active.
        """
        if self._open is None:
            raise AnnotationError(
                "NO_ACTIVE_PROJECT", "Open or create a project first."
            )
        return self._open

    def get_state(self) -> WorkspaceState:
        """Return the latest acknowledged workspace even if recovery is required.

        A pending candidate becomes visible only after successful reconciliation.

        Returns:
            (WorkspaceState) Current acknowledged values and saved/recovery status.

        Raises:
            AnnotationError: If no project is active.
        """
        current = self._require_open()
        return build_workspace(
            current.acknowledged, current.rows, current.pending_repair is not None
        )

    def _validate_dataset(self, value: object) -> Dataset:
        """Require one of the two supported dataset names, without defaulting.

        Args:
            value (object): Expected posts or replies string.

        Returns:
            (Dataset) The validated literal name.

        Raises:
            AnnotationError: If the caller did not select a valid dataset.
        """
        if value not in DATASETS:
            raise AnnotationError("INVALID_SESSION", "Choose Posts or Replies.")
        return cast(Dataset, value)

    def _match_context(self, context: object, project: ProjectState) -> None:
        """Reject malformed contexts and stale actions before applying any change.

        Project, revision, active dataset and cursor must all match exactly.

        Args:
            context (object): Candidate MutationContext JSON with all four required fields.
            project (ProjectState): Currently acknowledged project and active raw cursor.

        Raises:
            AnnotationError: INVALID_SESSION for malformed context, STALE_REVISION for mismatch.
        """
        if (
            not isinstance(context, dict)
            or context.keys() != {"project_id", "revision", "dataset", "index"}
            or (
                not is_uuid(context["project_id"])
                or type(context["revision"]) is not int
                or context["revision"] < 0
                or context["dataset"] not in DATASETS
                or (
                    context["index"] is not None
                    and (type(context["index"]) is not int or context["index"] < 0)
                )
            )
        ):
            raise AnnotationError(
                "INVALID_SESSION",
                "The workspace sent invalid selection information. Open the project again.",
            )
        expected: MutationContext = {
            "project_id": project["project_id"],
            "revision": project["revision"],
            "dataset": project["active_dataset"],
            "index": project["datasets"][project["active_dataset"]]["current_index"],
        }
        if context != expected:
            raise AnnotationError(
                "STALE_REVISION",
                "The project changed before that action could be saved. Check the current record before trying again.",
            )

    def mutate(
        self, context: object, operation: Mutation, argument: object = None
    ) -> WorkspaceState:
        """Persist a single validated operation and acknowledge only a complete write.

        Decision changes affect just one dataset's result. Navigation and switching
        persist the cursor or dataset without touching export bytes.

        Args:
            context (object): MutationContext with project UUID, revision, active dataset and nullable raw index.
            operation (Mutation): Trusted operation selected by the bridge method.
            argument (object): Operation-specific label string, confirmation bool,
                previous/next direction, zero-based jump index, dataset name, or null.

        Returns:
            (WorkspaceState) Acknowledged state, including the new revision if anything changed.

        Raises:
            AnnotationError: If context, operation arguments, or persistence fails.
        """
        current = self._require_open()
        if current.pending_repair is not None:
            raise AnnotationError(
                "RECOVERY_REQUIRED",
                "The previous decision was recorded but the output needs repair. Choose Retry Save before making changes.",
                True,
            )
        previous = current.acknowledged
        self._match_context(context, previous)
        candidate = deepcopy(previous)
        dataset = previous["active_dataset"]
        changed_decisions = False
        if operation == "switch":
            candidate["active_dataset"] = self._validate_dataset(argument)
        else:
            session = candidate["datasets"][dataset]
            rows = current.rows[dataset]
            changed_decisions = self._apply_operation(
                session, rows, operation, argument, previous["labels"]
            )
            session["status"] = (
                "review_complete"
                if len(session["decisions"]) == len(rows.eligible)
                else "active"
            )
        if candidate == previous:
            return self.get_state()
        if previous["revision"] >= MAX_REVISION:
            raise AnnotationError(
                "INVALID_SESSION",
                "The project has reached its maximum revision. Start a new project to continue editing.",
            )
        candidate["revision"] += 1
        now = utc_now()
        if datetime.fromisoformat(now) >= datetime.fromisoformat(
            candidate["updated_at"]
        ):
            candidate["updated_at"] = now
        try:
            self._store.commit_project(
                previous,
                candidate,
                dataset if changed_decisions else None,
                current.rows,
            )
        except AnnotationError as error:
            if error.code == "RECOVERY_REQUIRED":
                current.pending_repair = candidate
            raise
        current.acknowledged = candidate
        return self.get_state()

    def _apply_operation(
        self,
        session: DatasetSession,
        rows: DatasetRows,
        operation: Mutation,
        argument: object,
        labels: list[str],
    ) -> bool:
        """Change a copy of one dataset session without affecting persisted state.

        Navigation never adds history. Decision operations add history only if
        the value changes, and undo restores the most recent prior state/cursor.

        Args:
            session (DatasetSession): Mutable candidate containing a checked cursor and decision history.
            rows (DatasetRows): The eligible indices and raw source rows for that session.
            operation (Mutation): Per-dataset action, excluding switch.
            argument (object): Raw input selected by the outer operation, or null.
            labels (list[str]): The ordered nonempty project label set.

        Returns:
            (bool) True if a decision changed and an existing output must be regenerated.

        Raises:
            AnnotationError: When the selected action, index or argument cannot apply.
        """
        cursor = session["current_index"]
        decisions = session["decisions"]
        if operation == "navigate":
            if argument not in ("previous", "next"):
                raise AnnotationError(
                    "INVALID_INDEX",
                    "Choose Previous or Next to move through eligible records.",
                )
            new_index = rows.adjacent_index(cursor, -1 if argument == "previous" else 1)
            if new_index is not None:
                session["current_index"] = new_index
            return False
        if operation == "jump":
            if type(argument) is not int or not 0 <= argument < len(rows.rows):
                raise AnnotationError(
                    "INVALID_INDEX",
                    f"Enter a record number from 1 to {len(rows.rows)}."
                    if rows.rows
                    else "This dataset has no records.",
                )
            position = bisect_left(rows.eligible, argument)
            if position == len(rows.eligible) or rows.eligible[position] != argument:
                raise AnnotationError(
                    "INVALID_INDEX",
                    f"Record {argument + 1} has no eligible text. Choose another record number.",
                )
            session["current_index"] = argument
            return False
        if operation == "undo":
            if not session["undo_history"]:
                raise AnnotationError(
                    "INVALID_INDEX", "There are no decisions to undo in this dataset."
                )
            entry = session["undo_history"].pop()
            key = str(entry["index"])
            if entry["prior_decision"] is None:
                decisions.pop(key, None)
            else:
                decisions[key] = entry["prior_decision"]
            session["current_index"] = entry["prior_cursor"]
            return True
        if cursor is None:
            raise AnnotationError(
                "INVALID_INDEX", "This dataset has no eligible record to classify."
            )
        key = str(cursor)
        prior = decisions.get(key)
        decision: Decision | None
        if operation == "annotate":
            if not isinstance(argument, str) or argument not in labels:
                raise AnnotationError(
                    "INVALID_LABEL",
                    "Choose exactly one label from this project's label list.",
                )
            decision = {"state": "annotated", "label": argument}
            session["output_created"] = True
        elif operation == "skip":
            if type(argument) is not bool or (
                prior and prior["state"] == "annotated" and not argument
            ):
                raise AnnotationError(
                    "INVALID_INDEX",
                    "Confirm skipping this record because skipping removes its current label.",
                )
            decision = {"state": "skipped"}
        elif operation == "clear":
            if not prior or prior["state"] != "annotated":
                raise AnnotationError(
                    "INVALID_INDEX", "The current record has no label to clear."
                )
            decision = None
        else:
            raise AnnotationError(
                "INTERNAL_ERROR", "The requested record action is not supported."
            )
        changed = prior != decision
        if changed:
            session["undo_history"].append(
                {
                    "index": cursor,
                    "prior_cursor": cursor,
                    "prior_decision": prior,
                    "operation": operation,
                }
            )
            if decision is None:
                decisions.pop(key)
            else:
                decisions[key] = decision
        if operation != "clear":
            following = rows.adjacent_index(cursor, 1)
            if following is not None:
                session["current_index"] = following
        return changed

    def save_project(self, project_id: object) -> WorkspaceState:
        """Reconcile committed decisions, even if the frontend revision is stale.

        The output keeps its fixed filename; successful recovery adopts the
        committed cursor rather than repeating a prior decision.

        Args:
            project_id (object): Expected UUID of the current active project.

        Returns:
            (WorkspaceState) Authoritative state after checking all owned outputs.

        Raises:
            AnnotationError: If the active project does not match or repair fails.
        """
        current = self._require_open()
        if project_id != current.acknowledged["project_id"]:
            raise AnnotationError(
                "NO_ACTIVE_PROJECT",
                "The project you requested is not the current project.",
            )
        committed = current.pending_repair or current.acknowledged
        try:
            self._repairs = self._store.reconcile_exports(committed, current.rows)
        except AnnotationError as error:
            if error.code == "RECOVERY_REQUIRED":
                current.pending_repair = committed
            raise
        current.acknowledged = committed
        current.pending_repair = None
        return self.get_state()

    def close_project(self, project_id: object) -> None:
        """Reconcile active output before releasing the project from memory.

        If reconciliation fails, the active state remains available for retry.

        Args:
            project_id (object): Expected UUID of the current project.

        Raises:
            AnnotationError: If there is no matching active project or safe reconciliation fails.
        """
        self.save_project(project_id)
        self._open = None

    def close_current(self) -> None:
        """Perform safe shutdown without needing a valid frontend state or revision.

        With no open project there is nothing to flush. Committed metadata is
        retained on failure so the caller can offer exit with pending repair.

        Raises:
            AnnotationError: If the open project's results need repair and it fails.
        """
        if self._open is not None:
            self.close_project(self._open.acknowledged["project_id"])

    def take_repairs(self) -> tuple[str, ...]:
        """Take the last successful operation's result-repair advisory once.

        Returns:
            (tuple[str, ...]) Basenames of repaired export files (empty if none).
        """
        repaired, self._repairs = self._repairs, ()
        return repaired

    def get_preferences(self) -> Preferences:
        """Read display preferences without opening or creating a project.

        Returns:
            (Preferences) Validated theme and integer content font size.

        Raises:
            AnnotationError: If the settings file exists but cannot be used.
        """
        return self._store.read_preferences()

    def set_preferences(self, theme: object, font_size: object) -> Preferences:
        """Persist validated settings outside all session and result files.

        Args:
            theme (object): Expected light or dark string.
            font_size (object): Expected whole number of CSS pixels from 12 to 28.

        Returns:
            (Preferences) Confirmed theme and font_size.

        Raises:
            AnnotationError: If either supplied value or its write is invalid.
        """
        return self._store.write_preferences(theme, font_size)
