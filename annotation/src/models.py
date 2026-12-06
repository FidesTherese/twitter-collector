"""Define and validate the stable session, decision and workspace formats."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal, NotRequired, TypedDict, cast
from uuid import UUID

from .errors import AnnotationError
from .source import DATASETS, FIELDS, Dataset, DatasetRows, is_safe_account


class Annotated(TypedDict):
    """Record the one assigned string label from the project's ordered label set.

    The stored value is present only for an eligible, annotated record.
    """

    state: Literal["annotated"]
    label: str


class Skipped(TypedDict):
    """Record an explicit skip without carrying any label or export fields.

    This differs from an absent decision, which leaves a record unreviewed.
    """

    state: Literal["skipped"]


Decision = Annotated | Skipped
Operation = Literal["annotate", "skip", "clear"]
SessionStatus = Literal["active", "review_complete"]


class UndoEntry(TypedDict):
    """Store the information needed to reverse one changed decision.

    Indices are zero-based raw indices; null prior_decision means unreviewed.
    An entry's prior cursor is the record the command acted on.
    """

    index: int
    prior_decision: Decision | None
    prior_cursor: int
    operation: Operation


class DatasetSession(TypedDict):
    """Store one dataset's identity, cursor, decisions and fixed file references.

    Paths are relative to data/; the hash is lowercase SHA-256. The decisions use
    canonical decimal raw index keys; history is oldest first. A null cursor is
    valid only if the snapshot has no eligible records.
    """

    session_id: str
    extraction_path: str
    extraction_hash: str
    current_index: int | None
    output_path: str
    output_created: bool
    decisions: dict[str, Decision]
    undo_history: list[UndoEntry]
    status: SessionStatus


class ProjectState(TypedDict):
    """Represent the authoritative version 1 JSON document for one project.

    The project ID is a UUID, timestamps are UTC, and the input path is absolute
    provenance only. Both dataset sessions must be present. A project's ordered
    labels cannot be changed once this document is created.
    """

    schema_version: Literal[1]
    project_id: str
    account_name: str
    source_db: str
    labels: list[str]
    active_dataset: Dataset
    created_at: str
    updated_at: str
    revision: int
    datasets: dict[Dataset, DatasetSession]


class LabelCount(TypedDict):
    """Show an ordered label name with its non-negative annotated-record count.

    Counts of zero are included so the desktop can display every defined label.
    """

    label: str
    count: int


class Progress(TypedDict):
    """Describe one dataset's derived progress without any persisted counters.

    Total includes invalid rows. Eligible counts annotated, skipped and unreviewed
    rows; review_complete means the unreviewed count is zero.
    """

    total: int
    eligible: int
    invalid: int
    annotated: int
    skipped: int
    unreviewed: int
    label_counts: list[LabelCount]
    review_complete: bool


class RecordView(TypedDict):
    """Present one eligible record, with a raw zero-based index and a nullable label.

    The text and timestamp aliases keep their exact source values.
    """

    index: int
    text: str
    timestamp: str
    state: Literal["unreviewed", "annotated", "skipped"]
    label: str | None


class WorkspaceState(TypedDict):
    """Present the last acknowledged project and available workspace actions.

    The progress map holds both datasets. A null record means no eligible record;
    recovery_required means the UI must reconcile before accepting decisions.
    """

    project_id: str
    account_name: str
    source_db: str
    labels: list[str]
    active_dataset: Dataset
    revision: int
    progress: dict[Dataset, Progress]
    record: RecordView | None
    can_previous: bool
    can_next: bool
    can_undo: bool
    save_status: Literal["saved", "recovery_required"]


class ProjectSummary(TypedDict):
    """List a project directory even if its metadata or snapshots cannot be used.

    Null account, labels and update time mean unreadable metadata. A reason is
    required for an unavailable project; progress may be omitted for any failure.
    """

    project_id: str
    status: Literal["available", "unavailable"]
    account_name: str | None
    labels: list[str] | None
    updated_at: str | None
    reason: str | None
    progress: NotRequired[dict[Dataset, Progress]]


class Preferences(TypedDict):
    """Store the independent color mode and content font size in CSS pixels.

    Light mode and 16 px are the defaults; font_size is a whole number from 12–28.
    """

    theme: Literal["light", "dark"]
    font_size: int


class MutationContext(TypedDict):
    """Bind an operation to the workspace and record that a user acted on.

    Revision is a non-negative integer; index is zero-based or null for no record.
    """

    project_id: str
    revision: int
    dataset: Dataset
    index: int | None


MAX_REVISION = (1 << 53) - 1
PROJECT_KEYS = frozenset(ProjectState.__required_keys__)
SESSION_KEYS = frozenset(DatasetSession.__required_keys__)
HISTORY_KEYS = frozenset(UndoEntry.__required_keys__)


def utc_now() -> str:
    """Return a sortable ISO UTC timestamp with six fractional digits.

    Session creation and update times use the same UTC representation.

    Returns:
        (str) Timestamp of the form YYYY-MM-DDTHH:MM:SS.ffffffZ.
    """
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def snapshot_name(account: str, dataset: Dataset) -> str:
    """Construct the fixed snapshot path for a validated account and dataset.

    The repository resolves it against the writable data directory.

    Args:
        account (str): Safe filename stem as returned by the source reader.
        dataset (Dataset): Posts or replies.

    Returns:
        (str) Canonical extraction path relative to data/.
    """
    return f"extraction/extracted_{dataset}_{account}.json"


def export_prefix(account: str, dataset: Dataset) -> str:
    """Construct the canonical output prefix before its reserved timestamp.

    The posts filename deliberately uses singular `post`.

    Args:
        account (str): Safe filename stem as returned by the source reader.
        dataset (Dataset): Posts or replies.

    Returns:
        (str) Relative output prefix ending in an underscore.
    """
    return (
        f"annotated/annotated_{account}_{'post' if dataset == 'posts' else 'replies'}_"
    )


def is_uuid(value: object) -> bool:
    """Check for the canonical lowercase UUID format used in paths and metadata.

    Args:
        value (object): Candidate project or dataset session identifier.

    Returns:
        (bool) True when value is the canonical string representation of a UUID.
    """
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _is_utc(value: object) -> bool:
    """Validate an ISO UTC timestamp without rewriting persisted bytes.

    Args:
        value (object): Candidate timestamp ending in literal Z.

    Returns:
        (bool) True for a valid calendar timestamp with zero to six fractional digits.
    """
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z",
        value,
    ):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def validate_labels(value: object) -> list[str]:
    """Trim and validate a nonempty, ordered, case-sensitive set of labels.

    The returned list is independent of the input. No value is inferred or coerced.

    Args:
        value (object): JSON array of Unicode strings; surrounding whitespace is removed.

    Returns:
        (list[str]) Unique, nonblank, non-null UTF-8 labels in declared order.

    Raises:
        AnnotationError: If the list is absent, empty, or contains invalid or duplicate labels.
    """
    if not isinstance(value, list) or not value:
        raise AnnotationError(
            "INVALID_LABEL", "Add at least one label before starting the project."
        )
    labels: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if (
            not isinstance(raw, str)
            or not raw.strip()
            or re.search(r"[\ud800-\udfff]", raw)
        ):
            raise AnnotationError(
                "INVALID_LABEL", "Every label must be nonblank Unicode text."
            )
        label = raw.strip()
        if label in seen:
            raise AnnotationError(
                "INVALID_LABEL",
                "Labels must be unique after trimming surrounding whitespace.",
            )
        seen.add(label)
        labels.append(label)
    return labels


def _require(condition: bool, field: str) -> None:
    """Reject invalid saved metadata without echoing the untrusted value.

    Args:
        condition (bool): True only when the field satisfies its schema.
        field (str): Safe field or related invariant name for the diagnostic.

    Raises:
        AnnotationError: If the field or invariant check fails.
    """
    if not condition:
        raise AnnotationError(
            "INVALID_SESSION",
            f"The saved project has invalid {field}. Restore a valid project.json file before reopening it.",
        )


def _check_decision(value: object, labels: set[str]) -> None:
    """Validate a sparse decision, without allowing an explicit unreviewed entry.

    Args:
        value (object): An annotated decision with label, or a skipped decision with no label.
        labels (set[str]): All allowed non-null project labels after validation.

    Raises:
        AnnotationError: If the shape, state, or label is invalid.
    """
    _require(isinstance(value, dict), "decision entries")
    decision = cast(dict[str, object], value)
    _require(
        decision == {"state": "skipped"}
        or (
            decision.keys() == {"state", "label"}
            and decision.get("state") == "annotated"
            and isinstance(decision["label"], str)
            and decision["label"] in labels
        ),
        "decision entries",
    )


def _check_session(
    payload: object, account: str, dataset: Dataset, labels: set[str]
) -> DatasetSession:
    """Validate one session's structure and walk its undo history backward.

    Each history entry must reverse an actual decision change. Reversing every
    entry must leave no explicit decisions because the initial session is blank.

    Args:
        payload (object): Candidate DatasetSession JSON, including nested decision and history shapes.
        account (str): Validated project filename stem.
        dataset (Dataset): Dataset with the corresponding exact artifact prefixes.
        labels (set[str]): All allowed labels of this project.

    Returns:
        (DatasetSession) Same validated data, not copied or modified.

    Raises:
        AnnotationError: If session paths, history, decisions or state are invalid.
    """
    _require(
        isinstance(payload, dict) and payload.keys() == SESSION_KEYS, "dataset fields"
    )
    session = cast(DatasetSession, payload)
    _require(is_uuid(session["session_id"]), "session identifiers")
    _require(
        session["extraction_path"] == snapshot_name(account, dataset), "snapshot paths"
    )
    digest = session["extraction_hash"]
    _require(
        isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
        "snapshot hashes",
    )
    output = session["output_path"]
    prefix = export_prefix(account, dataset)
    _require(
        isinstance(output, str)
        and output.startswith(prefix)
        and re.fullmatch(r"[0-9]{8}T[0-9]{12}Z\.json", output[len(prefix) :])
        is not None,
        "output paths",
    )
    try:
        datetime.strptime(output[len(prefix) :], "%Y%m%dT%H%M%S%fZ.json")
    except ValueError:
        _require(False, "output timestamps")
    cursor = session["current_index"]
    _require(cursor is None or (type(cursor) is int and cursor >= 0), "cursor indices")
    _require(type(session["output_created"]) is bool, "output ownership flags")
    _require(session["status"] in ("active", "review_complete"), "dataset status")
    decisions = session["decisions"]
    history = session["undo_history"]
    _require(isinstance(decisions, dict), "decision maps")
    _require(isinstance(history, list), "undo history")
    for key, decision in decisions.items():
        _require(
            isinstance(key, str)
            and re.fullmatch(r"0|[1-9][0-9]{0,15}", key) is not None,
            "decision indices",
        )
        _check_decision(decision, labels)
    replay = decisions.copy()
    for entry in reversed(history):
        _require(
            isinstance(entry, dict) and entry.keys() == HISTORY_KEYS,
            "undo history fields",
        )
        index = entry["index"]
        prior_cursor = entry["prior_cursor"]
        prior = entry["prior_decision"]
        _require(
            type(index) is int
            and index >= 0
            and type(prior_cursor) is int
            and prior_cursor == index,
            "undo indices",
        )
        if prior is not None:
            _check_decision(prior, labels)
        key = str(index)
        after = replay.get(key)
        operation = entry["operation"]
        if operation == "annotate":
            _require(
                after is not None
                and after["state"] == "annotated"
                and session["output_created"],
                "annotation history",
            )
        elif operation == "skip":
            _require(after == {"state": "skipped"}, "skip history")
        elif operation == "clear":
            _require(
                after is None and prior is not None and prior["state"] == "annotated",
                "clear history",
            )
        else:
            _require(False, "undo operation")
        _require(prior != after, "unchanged undo entries")
        if prior is None:
            replay.pop(key, None)
        else:
            replay[key] = prior
    _require(not replay, "initial decisions")
    return session


def validate_project(payload: object, project_id: str) -> ProjectState:
    """Validate the version 1 metadata and expected names before accessing artifacts.

    Snapshot-dependent invariants are checked separately, after hash verification.

    Args:
        payload (object): Decoded JSON matching the ProjectState and nested session schemas.
        project_id (str): The canonical UUID directory name expected to own project.json.

    Returns:
        (ProjectState) Validated metadata with both dataset sessions, not mutated.

    Raises:
        AnnotationError: If a field, identity, decision, or path does not meet the schema.
    """
    from pathlib import PurePosixPath, PureWindowsPath

    _require(
        isinstance(payload, dict) and payload.keys() == PROJECT_KEYS, "project fields"
    )
    meta = cast(ProjectState, payload)
    _require(
        type(meta["schema_version"]) is int and meta["schema_version"] == 1,
        "schema version",
    )
    _require(
        is_uuid(project_id) and meta["project_id"] == project_id, "project identifier"
    )
    _require(is_safe_account(meta["account_name"]), "account name")
    source = meta["source_db"]
    _require(
        isinstance(source, str)
        and not re.search(r"[\x00\ud800-\udfff]", source)
        and (
            PureWindowsPath(source).is_absolute() or PurePosixPath(source).is_absolute()
        ),
        "original database path",
    )
    try:
        labels = validate_labels(meta["labels"])
    except AnnotationError:
        _require(False, "labels")
        raise AssertionError("unreachable")
    _require(labels == meta["labels"], "untrimmed labels")
    _require(meta["active_dataset"] in DATASETS, "active dataset")
    _require(
        _is_utc(meta["created_at"]) and _is_utc(meta["updated_at"]), "UTC timestamps"
    )
    _require(
        datetime.fromisoformat(meta["created_at"])
        <= datetime.fromisoformat(meta["updated_at"]),
        "update timestamp",
    )
    revision = meta["revision"]
    _require(type(revision) is int and 0 <= revision <= MAX_REVISION, "revision number")
    sessions = meta["datasets"]
    _require(
        isinstance(sessions, dict) and sessions.keys() == set(DATASETS), "dataset list"
    )
    allowed = set(labels)
    for dataset in DATASETS:
        _check_session(sessions[dataset], meta["account_name"], dataset, allowed)
    _require(
        len({project_id, *(session["session_id"] for session in sessions.values())})
        == 3,
        "duplicate identifiers",
    )
    return meta


def validate_cursors(meta: ProjectState, snapshots: dict[Dataset, DatasetRows]) -> None:
    """Check that saved indices reference eligible raw rows in the exact snapshots.

    This also verifies each saved dataset's review status against eligibility.

    Args:
        meta (ProjectState): Already validated metadata; both dataset sessions required.
        snapshots (dict[Dataset, DatasetRows]): Hashed posts and replies; each includes ordered eligible indices.

    Raises:
        AnnotationError: If any saved index or status cannot apply to those rows.
    """
    for dataset in DATASETS:
        session = meta["datasets"][dataset]
        eligible = set(snapshots[dataset].eligible)
        cursor = session["current_index"]
        _require(
            cursor in eligible if eligible else cursor is None,
            "cursor for the snapshot",
        )
        _require(
            all(int(key) in eligible for key in session["decisions"]),
            "decision indices for the snapshot",
        )
        _require(
            all(entry["index"] in eligible for entry in session["undo_history"]),
            "undo indices for the snapshot",
        )
        complete = len(session["decisions"]) == len(eligible)
        _require(
            complete == (session["status"] == "review_complete"),
            "review state for the snapshot",
        )


def summarize_progress(
    project: ProjectState, rows: dict[Dataset, DatasetRows]
) -> dict[Dataset, Progress]:
    """Calculate both progress objects from their exact snapshots and decisions.

    Skips count as reviewed but not annotated. Label counts use the declared order.

    Args:
        project (ProjectState): Validated project with both decision maps.
        rows (dict[Dataset, DatasetRows]): Both datasets' complete rows and eligible indices.

    Returns:
        (dict[Dataset, Progress]) Exactly posts and replies, each with raw, eligible,
        invalid, annotated, skipped and unreviewed counts, ordered label_counts and review_complete.
    """
    progress: dict[Dataset, Progress] = {}
    for dataset in DATASETS:
        decisions = project["datasets"][dataset]["decisions"]
        counts = dict.fromkeys(project["labels"], 0)
        for decision in decisions.values():
            if decision["state"] == "annotated":
                counts[decision["label"]] += 1
        annotated = sum(counts.values())
        total = len(rows[dataset].rows)
        eligible = len(rows[dataset].eligible)
        unreviewed = eligible - len(decisions)
        progress[dataset] = {
            "total": total,
            "eligible": eligible,
            "invalid": total - eligible,
            "annotated": annotated,
            "skipped": len(decisions) - annotated,
            "unreviewed": unreviewed,
            "review_complete": unreviewed == 0,
            "label_counts": [
                {"label": label, "count": count} for label, count in counts.items()
            ],
        }
    return progress


def build_workspace(
    project: ProjectState, rows: dict[Dataset, DatasetRows], recovery: bool
) -> WorkspaceState:
    """Return a display-only view of the current acknowledged project.

    An eligible selected record always has text, while its label can be null.
    Read-only stats stay visible while a committed decision awaits export repair.

    Args:
        project (ProjectState): The last acknowledged version of the project.
        rows (dict[Dataset, DatasetRows]): Validated posts and replies snapshots.
        recovery (bool): Whether the project requires a save reconciliation.

    Returns:
        (WorkspaceState) Acknowledged project identity, progress, record and controls.
    """
    dataset = project["active_dataset"]
    session = project["datasets"][dataset]
    selected = session["current_index"]
    record: RecordView | None = None
    if selected is not None:
        content, timestamp = FIELDS[dataset]
        row = rows[dataset].rows[selected]
        decision = session["decisions"].get(str(selected))
        record = {
            "index": selected,
            "text": cast(str, row[content]),
            "timestamp": cast(str, row[timestamp]),
            "state": decision["state"] if decision else "unreviewed",
            "label": decision["label"]
            if decision and decision["state"] == "annotated"
            else None,
        }
    return {
        "project_id": project["project_id"],
        "account_name": project["account_name"],
        "source_db": project["source_db"],
        "labels": project["labels"].copy(),
        "active_dataset": dataset,
        "revision": project["revision"],
        "progress": summarize_progress(project, rows),
        "record": record,
        "can_previous": rows[dataset].adjacent_index(selected, -1) is not None,
        "can_next": rows[dataset].adjacent_index(selected, 1) is not None,
        "can_undo": bool(session["undo_history"]),
        "save_status": "recovery_required" if recovery else "saved",
    }
