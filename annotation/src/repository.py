"""Publish snapshot pairs and persist authoritative projects and derived results."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

from .errors import AnnotationError
from .models import (
    DatasetSession,
    Preferences,
    ProjectState,
    ProjectSummary,
    export_prefix,
    is_uuid,
    snapshot_name,
    summarize_progress,
    utc_now,
    validate_cursors,
    validate_project,
)
from .source import DATASETS, FIELDS, Dataset, DatasetRows, SourceData, is_safe_account
from .storage import (
    RuntimePaths,
    decode_json,
    encode_json,
    file_error,
    publish,
    remove_stage,
    stage_bytes,
    write_atomic,
)

DEFAULT_PREFERENCES: Preferences = {"theme": "light", "font_size": 16}
SETTINGS_PATH = "annotation-settings.json"


class ProjectRepository:
    """Own the on-disk representation of projects and their generated files.

    A caller must hold the runtime writer lock and serialize access. The repository
    does not keep an active project in memory or accept unvalidated output paths.

    Args:
        paths (RuntimePaths): Resolved writable root for all app-created artifacts.
    """

    def __init__(self, paths: RuntimePaths):
        """Keep the runtime root without creating a session or changing any files.

        Args:
            paths (RuntimePaths): Root containing the exclusively held data directory.
        """
        self.paths = paths

    def _pending_path(self, account: str) -> Path:
        """Locate the interruption marker for the named extraction pair.

        Args:
            account (str): Already validated account filename stem.

        Returns:
            (Path) Marker in the extraction directory, not necessarily present.

        Raises:
            AnnotationError: If the artifact path is redirected or inaccessible.
        """
        return self.paths.resolve_artifact(f"extraction/.pending_{account}.json")

    def _project_ids(self) -> Iterator[str]:
        """Yield visible session directories, including corrupt or unexpected names.

        The caller decides whether each directory holds a usable project.

        Yields:
            (str) A directory name under data/sessions/, normally a canonical UUID.

        Raises:
            AnnotationError: If the session directory cannot be listed.
        """
        root = self.paths.resolve_artifact("sessions")
        try:
            for entry in sorted(root.iterdir()):
                if entry.is_dir() or entry.is_symlink():
                    yield entry.name
        except FileNotFoundError:
            return
        except OSError as error:
            raise file_error(root, "list projects in") from error

    def _metadata_path(self, project_id: str) -> Path:
        """Resolve the authoritative document for a canonical project ID.

        Args:
            project_id (str): Expected lowercase hyphenated UUID.

        Returns:
            (Path) The canonical project.json destination.

        Raises:
            AnnotationError: If the ID or resolved path is invalid.
        """
        if not is_uuid(project_id):
            raise AnnotationError(
                "INVALID_SESSION",
                "The saved project directory does not have a valid project ID.",
            )
        return self.paths.resolve_artifact(f"sessions/{project_id}/project.json")

    def _read_metadata(self, project_id: str) -> object:
        """Read a metadata document without giving it permission to select files.

        Args:
            project_id (str): Canonical UUID of the saved project directory.

        Returns:
            (object) Decoded UTF-8 JSON; callers validate ProjectState before use.

        Raises:
            AnnotationError: If the document is missing, inaccessible, or not strict JSON.
        """
        path = self._metadata_path(project_id)
        try:
            return decode_json(path.read_bytes())
        except (FileNotFoundError, ValueError, RecursionError) as error:
            raise AnnotationError(
                "INVALID_SESSION",
                f"The project file {path} is missing or unreadable. Restore it before reopening the project.",
            ) from error
        except OSError as error:
            raise file_error(path, "read") from error

    def _check_snapshot_protection(self, account: str, affected: str) -> None:
        """Prevent replacement of snapshots that might belong to an unfinished project.

        A valid completed project may keep its exports after its snapshot has
        changed. If its original pair is still present, verify its completion
        against the exact rows rather than trusting only the stored status.

        Args:
            account (str): Candidate source stem; comparisons cover Windows case aliases.
            affected (str): Display names of files that would be published.

        Raises:
            AnnotationError: If another project needs the pair or ownership cannot be checked.
        """
        target_names = {
            snapshot_name(account, dataset).casefold() for dataset in DATASETS
        }
        for project_id in self._project_ids():
            try:
                raw = self._read_metadata(project_id)
                if (
                    isinstance(raw, dict)
                    and is_safe_account(raw.get("account_name"))
                    and raw["account_name"].casefold() != account.casefold()
                ):
                    sessions = raw.get("datasets")
                    references = (
                        {
                            entry["extraction_path"].casefold()
                            for entry in sessions.values()
                            if isinstance(entry, dict)
                            and isinstance(entry.get("extraction_path"), str)
                        }
                        if isinstance(sessions, dict)
                        else set()
                    )
                    if not references & target_names:
                        continue
                project = validate_project(raw, project_id)
                if project["account_name"].casefold() != account.casefold():
                    continue
                unfinished = any(
                    session["status"] != "review_complete"
                    or any(
                        decision["state"] == "skipped"
                        for decision in session["decisions"].values()
                    )
                    for session in project["datasets"].values()
                )
                if unfinished:
                    raise AnnotationError(
                        "EXTRACTION_CONFLICT",
                        f"Unfinished project {project_id} uses this extraction. It protects {affected}. Use its original database or choose a different account filename.",
                    )
                try:
                    rows = self.load_snapshots(
                        account,
                        {
                            dataset: project["datasets"][dataset]["extraction_hash"]
                            for dataset in DATASETS
                        },
                    )
                except AnnotationError as error:
                    if error.code != "SNAPSHOT_MISMATCH":
                        raise
                else:
                    validate_cursors(project, rows)
            except AnnotationError as error:
                if error.code == "EXTRACTION_CONFLICT":
                    raise
                raise AnnotationError(
                    "EXTRACTION_CONFLICT",
                    f"Could not verify whether project {project_id} protects {affected}. Restore the saved project file before replacing these snapshots.",
                ) from error

    def extract_snapshots(
        self, source: SourceData, overwrite_confirmed: bool
    ) -> dict[Dataset, str]:
        """Compare and publish the two validated snapshots as a recoverable pair.

        Complete equality reuses existing files. Any potential overwrite checks
        project protection before asking the user for confirmation.

        Args:
            source (SourceData): Validated source path, account, and both complete datasets.
            overwrite_confirmed (bool): Whether the user agreed to a permitted replacement.

        Returns:
            (dict[Dataset, str]) Lowercase SHA-256 digests for posts and replies.

        Raises:
            AnnotationError: On an overwrite conflict or failed artifact publication.
        """
        account = source.account_name
        payloads = {
            dataset: encode_json(source.datasets[dataset].rows) for dataset in DATASETS
        }
        targets = {
            dataset: self.paths.resolve_artifact(snapshot_name(account, dataset))
            for dataset in DATASETS
        }
        pending = self._pending_path(account)
        previous: dict[Dataset, bytes | None] = {}
        for dataset, path in targets.items():
            try:
                previous[dataset] = path.read_bytes()
            except FileNotFoundError:
                previous[dataset] = None
            except OSError as error:
                raise file_error(path, "read the existing extraction at") from error
        changed = [
            dataset for dataset in DATASETS if previous[dataset] != payloads[dataset]
        ]
        if changed:
            affected = " and ".join(targets[dataset].name for dataset in changed)
            self._check_snapshot_protection(account, affected)
            if (
                any(previous[dataset] is not None for dataset in changed)
                and not overwrite_confirmed
            ):
                raise AnnotationError(
                    "EXTRACTION_CONFLICT",
                    f"The database differs from the saved extraction. Replace {affected}? Projects that used the old extraction may no longer reopen; their exported labels remain available.",
                    True,
                )
            self._publish_pair(
                pending,
                [
                    (targets[dataset], payloads[dataset], previous[dataset])
                    for dataset in changed
                ],
            )
        else:
            try:
                # A new validated read can clear an interrupted transaction with identical bytes.
                pending.unlink(missing_ok=True)
            except OSError as error:
                raise file_error(
                    pending, "clear the extraction recovery marker at"
                ) from error
        return {
            dataset: hashlib.sha256(payloads[dataset]).hexdigest()
            for dataset in DATASETS
        }

    def _publish_pair(
        self, pending: Path, changes: list[tuple[Path, bytes, bytes | None]]
    ) -> None:
        """Stage all changed files and keep the pair invalid until publication finishes.

        Rollback restores replaced files in reverse order. If rollback itself fails,
        the marker prevents any session from accepting the inconsistent snapshots.

        Args:
            pending (Path): Persistent marker for this account's extraction pair.
            changes (list[tuple[Path, bytes, bytes | None]]): In dataset order, target
                path, fully validated new bytes, and original bytes (null if absent).

        Raises:
            AnnotationError: If staging, publication, rollback, or marker cleanup fails.
        """
        staged: dict[Path, Path] = {}
        rollback: dict[Path, Path] = {}
        published: list[Path] = []
        target = pending
        had_marker = pending.exists()
        marker_written = False
        try:
            for target, payload, original in changes:
                staged[target] = stage_bytes(target, payload)
                if original is not None:
                    rollback[target] = stage_bytes(target, original)
            target = pending
            write_atomic(pending, b"{}\n")
            marker_written = True
            for target, temporary in staged.items():
                publish(temporary, target)
                published.append(target)
            target = pending
            pending.unlink()
        except OSError as error:
            try:
                for changed_target in reversed(published):
                    if changed_target in rollback:
                        publish(rollback[changed_target], changed_target)
                    else:
                        changed_target.unlink()
                if marker_written and not had_marker:
                    pending.unlink(missing_ok=True)
            except OSError:
                raise AnnotationError(
                    "IO_ERROR",
                    f"Could not restore both snapshots after writing {target}. Close programs using the files and extract the database again before starting a project.",
                    True,
                ) from error
            raise file_error(target, "publish the extraction at") from error
        finally:
            for temporary in (*staged.values(), *rollback.values()):
                remove_stage(temporary)

    def load_snapshots(
        self, account: str, hashes: dict[Dataset, str]
    ) -> dict[Dataset, DatasetRows]:
        """Load both snapshots only if their exact stored bytes match their digests.

        An unfinished publication marker blocks use even when one file looks valid.
        This does not require access to the original database.

        Args:
            account (str): Validated project or extraction account stem.
            hashes (dict[Dataset, str]): Required posts and replies SHA-256 hex digests.

        Returns:
            (dict[Dataset, DatasetRows]) Both validated original row arrays with eligibility.

        Raises:
            AnnotationError: If the snapshots are missing, changed, invalid, or inaccessible.
        """
        if self._pending_path(account).exists():
            raise AnnotationError(
                "SNAPSHOT_MISMATCH",
                "The extraction did not finish publishing. Extract the original database again before using these snapshots.",
            )
        rows: dict[Dataset, DatasetRows] = {}
        for dataset in DATASETS:
            path = self.paths.resolve_artifact(snapshot_name(account, dataset))
            try:
                payload = path.read_bytes()
            except FileNotFoundError as error:
                raise AnnotationError(
                    "SNAPSHOT_MISMATCH",
                    f"Snapshot {path} is missing. Restore the original file to reopen this project.",
                ) from error
            except OSError as error:
                raise file_error(path, "read the project snapshot at") from error
            if hashlib.sha256(payload).hexdigest() != hashes[dataset]:
                raise AnnotationError(
                    "SNAPSHOT_MISMATCH",
                    f"Snapshot {path} changed. Restore the original file to reopen this project.",
                )
            try:
                rows[dataset] = DatasetRows.validate_rows(dataset, decode_json(payload))
            except (ValueError, RecursionError, AnnotationError) as error:
                raise AnnotationError(
                    "SNAPSHOT_MISMATCH",
                    f"Snapshot {path} does not contain valid source rows. Restore the original file.",
                ) from error
        return rows

    def _reserved_outputs(self, excluding: str | None = None) -> set[str]:
        """Collect known reserved export paths without reading any snapshots.

        Even an otherwise invalid project's readable output name is reserved.
        Entirely unreadable metadata cannot identify an output path; existing files
        still prevent allocation of that filename.

        Args:
            excluding (str | None): Optional project ID whose own claims are ignored.

        Returns:
            (set[str]) Case-folded relative output paths named in other project metadata.
        """
        claimed: set[str] = set()
        for project_id in self._project_ids():
            if project_id == excluding:
                continue
            try:
                raw = self._read_metadata(project_id)
            except AnnotationError:
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("datasets"), dict):
                continue
            for session in raw["datasets"].values():
                if isinstance(session, dict) and isinstance(
                    session.get("output_path"), str
                ):
                    claimed.add(session["output_path"].casefold())
        return claimed

    def allocate_project(
        self,
        account: str,
        source_db: str,
        labels: list[str],
        active: Dataset,
        hashes: dict[Dataset, str],
        rows: dict[Dataset, DatasetRows],
    ) -> ProjectState:
        """Reserve independent session IDs, cursors and unused export names.

        The first atomic metadata write is the only step that creates the project.
        No export is created at this point, even when a dataset is empty.

        Args:
            account (str): Validated source filename stem.
            source_db (str): Resolved original database path, for provenance only.
            labels (list[str]): Validated nonempty list of distinct, trimmed labels in order.
            active (Dataset): User-selected initial dataset.
            hashes (dict[Dataset, str]): Exact SHA-256 extraction digest per dataset.
            rows (dict[Dataset, DatasetRows]): Both snapshots with ordered raw rows and eligibility.

        Returns:
            (ProjectState) The saved new project, at revision zero.

        Raises:
            AnnotationError: If the repository cannot reserve or save a new project.
        """
        reserved = self._reserved_outputs()
        stamp = datetime.now(UTC)
        sessions: dict[Dataset, DatasetSession] = {}
        for dataset in DATASETS:
            while True:
                output = export_prefix(account, dataset) + stamp.strftime(
                    "%Y%m%dT%H%M%S%fZ.json"
                )
                stamp += timedelta(microseconds=1)
                if (
                    output.casefold() not in reserved
                    and not self.paths.resolve_artifact(output).exists()
                ):
                    break
            eligible = rows[dataset].eligible
            sessions[dataset] = {
                "session_id": str(uuid4()),
                "extraction_path": snapshot_name(account, dataset),
                "extraction_hash": hashes[dataset],
                "output_path": output,
                "output_created": False,
                "current_index": eligible[0] if eligible else None,
                "decisions": {},
                "undo_history": [],
                "status": "active" if eligible else "review_complete",
            }
        while True:
            project_id = str(uuid4())
            path = self._metadata_path(project_id)
            if not path.parent.exists():
                break
        now = utc_now()
        project: ProjectState = {
            "schema_version": 1,
            "project_id": project_id,
            "account_name": account,
            "source_db": source_db,
            "labels": labels,
            "active_dataset": active,
            "created_at": now,
            "updated_at": now,
            "revision": 0,
            "datasets": sessions,
        }
        try:
            write_atomic(path, encode_json(project))
        except OSError as error:
            with suppress(OSError):
                path.parent.rmdir()
            raise file_error(path, "create the project file at") from error
        return project

    def open_project(
        self, project_id: str
    ) -> tuple[ProjectState, dict[Dataset, DatasetRows]]:
        """Validate the metadata, snapshot identity, and index invariants for one project.

        This method never writes results; resume decides when reconciliation is safe.

        Args:
            project_id (str): Canonical UUID from the saved project list.

        Returns:
            (tuple[ProjectState, dict[Dataset, DatasetRows]]) Validated metadata and both datasets.

        Raises:
            AnnotationError: If any project, snapshot, or index invariant is invalid.
        """
        project = validate_project(self._read_metadata(project_id), project_id)
        return project, self._load_project_rows(project)

    def _load_project_rows(self, project: ProjectState) -> dict[Dataset, DatasetRows]:
        """Check a validated project's snapshots and cross-check all stored indices.

        Args:
            project (ProjectState): Version 1 metadata including both references and sessions.

        Returns:
            (dict[Dataset, DatasetRows]) Verified source data keyed by posts and replies.

        Raises:
            AnnotationError: If the pair or any stored index is invalid.
        """
        rows = self.load_snapshots(
            project["account_name"],
            {
                dataset: project["datasets"][dataset]["extraction_hash"]
                for dataset in DATASETS
            },
        )
        validate_cursors(project, rows)
        return rows

    def list_projects(self) -> list[ProjectSummary]:
        """List available and unavailable projects without repairing or changing them.

        Metadata fields remain visible when only the project's snapshots are missing.
        The most recently updated readable projects appear first.

        Returns:
            (list[ProjectSummary]) An ordered list of summaries with availability and optional progress.

        Raises:
            AnnotationError: If the session directory itself cannot be listed.
        """
        summaries: list[ProjectSummary] = []
        for project_id in self._project_ids():
            summary: ProjectSummary = {
                "project_id": project_id,
                "status": "unavailable",
                "reason": None,
                "account_name": None,
                "labels": None,
                "updated_at": None,
            }
            try:
                project = validate_project(self._read_metadata(project_id), project_id)
                summary.update(
                    account_name=project["account_name"],
                    labels=project["labels"],
                    updated_at=project["updated_at"],
                )
                rows = self._load_project_rows(project)
                self._check_output_claims(project)
                summary["progress"] = summarize_progress(project, rows)
                summary["status"] = "available"
            except AnnotationError as error:
                summary["reason"] = str(error)
            summaries.append(summary)
        return sorted(
            summaries, key=lambda project: project["updated_at"] or "", reverse=True
        )

    def _check_output_claims(self, project: ProjectState) -> None:
        """Prevent writing over an output path that another project also claims.

        Args:
            project (ProjectState): Validated project with both reserved output paths.

        Raises:
            AnnotationError: If another saved project reserves either of the same filenames.
        """
        reserved = self._reserved_outputs(project["project_id"])
        for session in project["datasets"].values():
            if session["output_path"].casefold() in reserved:
                raise AnnotationError(
                    "INVALID_SESSION",
                    f"More than one project claims {session['output_path']}. Restore valid project files before saving.",
                )

    def _export_bytes(
        self, session: DatasetSession, dataset: Dataset, rows: DatasetRows
    ) -> bytes:
        """Project annotated rows into the exact three-field public result format.

        Results sort by original extraction index; skips and invalid rows never
        appear, and the two datasets keep their different time field names.

        Args:
            session (DatasetSession): Dataset state with a valid sparse decision map.
            dataset (Dataset): Selects post_content/published_at or reply_content/replied_at.
            rows (DatasetRows): Exact ordered snapshot that the decision keys reference.

        Returns:
            (bytes) UTF-8 JSON array, empty if no labels remain, with string text,
            timestamp and annotation fields in each object.
        """
        content, time = FIELDS[dataset]
        decisions = session["decisions"]
        output: list[dict[str, str]] = []
        for index in sorted(map(int, decisions)):
            decision = decisions[str(index)]
            if decision["state"] == "annotated":
                row = rows.rows[index]
                output.append(
                    {
                        content: cast(str, row[content]),
                        time: cast(str, row[time]),
                        "annotation": decision["label"],
                    }
                )
        return encode_json(output)

    def commit_project(
        self,
        previous: ProjectState,
        candidate: ProjectState,
        dataset: Dataset | None,
        rows: dict[Dataset, DatasetRows],
    ) -> None:
        """Stage metadata and affected export, then commit in authoritative order.

        Before a first export the reserved name must still be unoccupied. A failure
        after metadata commit must be reconciled, not retried as a new decision.

        Args:
            previous (ProjectState): Last acknowledged metadata and export ownership flags.
            candidate (ProjectState): Valid next revision with decision or cursor updates.
            dataset (Dataset | None): Dataset whose decisions changed, or null for navigation.
            rows (dict[Dataset, DatasetRows]): Both snapshots; only affected bytes are exported.

        Raises:
            AnnotationError: IO_ERROR before a commit; RECOVERY_REQUIRED after a commit
                whose generated result could not be published.
        """
        target = metadata = self._metadata_path(candidate["project_id"])
        staged_metadata: Path | None = None
        staged_export: Path | None = None
        export: Path | None = None
        first_export = False
        committed = False
        try:
            if dataset is not None and candidate["datasets"][dataset]["output_created"]:
                session = candidate["datasets"][dataset]
                target = export = self.paths.resolve_artifact(session["output_path"])
                first_export = not previous["datasets"][dataset]["output_created"]
                if first_export:
                    self._check_output_claims(candidate)
                    if export.exists():
                        raise AnnotationError(
                            "IO_ERROR",
                            f"Another file occupies the reserved result path {export}. Move that file before assigning a label.",
                            True,
                        )
                staged_export = stage_bytes(
                    export, self._export_bytes(session, dataset, rows[dataset])
                )
            target = metadata
            staged_metadata = stage_bytes(metadata, encode_json(candidate))
            if first_export and export is not None and export.exists():
                raise AnnotationError(
                    "IO_ERROR",
                    f"Another file occupies {export}. Move it before assigning a label.",
                    True,
                )
            publish(staged_metadata, metadata)
            committed = True
            if staged_export is not None and export is not None:
                target = export
                publish(staged_export, export)
        except OSError as error:
            if committed:
                raise AnnotationError(
                    "RECOVERY_REQUIRED",
                    f"Your decision was recorded, but {target} needs repair. Close other programs using it, then choose Retry Save.",
                    True,
                ) from error
            raise file_error(target, "save") from error
        finally:
            for staged in (staged_metadata, staged_export):
                if staged is not None:
                    remove_stage(staged)

    def reconcile_exports(
        self, project: ProjectState, rows: dict[Dataset, DatasetRows]
    ) -> tuple[str, ...]:
        """Restore missing or divergent owned results from authoritative project state.

        A reserved but never-created output is not owned and is left alone. No
        decisions are imported from an edited result file.

        Args:
            project (ProjectState): Valid committed metadata; ownership flags control writes.
            rows (dict[Dataset, DatasetRows]): Verified posts and replies snapshots for that project.

        Returns:
            (tuple[str, ...]) Basenames of repaired results, in dataset order, possibly empty.

        Raises:
            AnnotationError: If output ownership is invalid or a required repair fails.
        """
        self._check_output_claims(project)
        repaired: list[str] = []
        for dataset in DATASETS:
            session = project["datasets"][dataset]
            if not session["output_created"]:
                continue
            target = self.paths.resolve_artifact(session["output_path"])
            expected = self._export_bytes(session, dataset, rows[dataset])
            try:
                try:
                    unchanged = target.read_bytes() == expected
                except FileNotFoundError:
                    unchanged = False
                if not unchanged:
                    write_atomic(target, expected)
                    repaired.append(target.name)
            except OSError as error:
                raise AnnotationError(
                    "RECOVERY_REQUIRED",
                    f"Could not repair {target}. Close any program using the file and check the directory permissions, then retry. Saved decisions will be kept.",
                    True,
                ) from error
        return tuple(repaired)

    def read_preferences(self) -> Preferences:
        """Load theme and content font size, defaulting only when no file exists.

        A corrupt file produces a warning-worthy error rather than changing a session.

        Returns:
            (Preferences) Theme light/dark and whole font_size from 12 through 28.

        Raises:
            AnnotationError: If the settings cannot be read or do not match the schema.
        """
        path = self.paths.resolve_artifact(SETTINGS_PATH)
        try:
            data = decode_json(path.read_bytes())
        except FileNotFoundError:
            return DEFAULT_PREFERENCES.copy()
        except OSError as error:
            raise file_error(path, "read preferences from") from error
        except (ValueError, RecursionError) as error:
            raise AnnotationError(
                "INVALID_SESSION",
                f"Preferences in {path} are unreadable. Defaults will be used.",
            ) from error
        if not isinstance(data, dict) or data.keys() != {"theme", "font_size"}:
            raise AnnotationError(
                "INVALID_SESSION",
                f"Preferences in {path} have unexpected fields. Defaults will be used.",
            )
        return self._validate_preferences(data["theme"], data["font_size"])

    def _validate_preferences(self, theme: object, font_size: object) -> Preferences:
        """Accept only the documented theme names and whole CSS pixel sizes.

        Args:
            theme (object): Expected light or dark string.
            font_size (object): Expected integer from 12 to 28, not a bool.

        Returns:
            (Preferences) Validated settings with both required keys.

        Raises:
            AnnotationError: If either setting falls outside the supported values.
        """
        if (
            theme not in ("light", "dark")
            or type(font_size) is not int
            or not 12 <= font_size <= 28
        ):
            raise AnnotationError(
                "INVALID_SESSION",
                "Preferences must use Light or Dark mode and a font size from 12 to 28 pixels.",
            )
        return cast(Preferences, {"theme": theme, "font_size": font_size})

    def write_preferences(self, theme: object, font_size: object) -> Preferences:
        """Persist validated preferences independently from any open project.

        Args:
            theme (object): Expected light or dark string.
            font_size (object): Expected integer from 12 to 28, not a bool.

        Returns:
            (Preferences) The theme and font_size values written to disk.

        Raises:
            AnnotationError: If settings are invalid or their file cannot be saved.
        """
        preferences = self._validate_preferences(theme, font_size)
        target = self.paths.resolve_artifact(SETTINGS_PATH)
        try:
            write_atomic(target, encode_json(preferences))
        except OSError as error:
            raise file_error(target, "save preferences to") from error
        return preferences
