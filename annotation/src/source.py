"""Read the two SQLite datasets without modifying or normalizing their values."""

from __future__ import annotations

import math
import re
import sqlite3
from bisect import bisect_left
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict, cast

from .errors import AnnotationError
from .storage import file_error

Dataset = Literal["posts", "replies"]
DATASETS: tuple[Dataset, Dataset] = ("posts", "replies")
FIELDS: dict[Dataset, tuple[str, str]] = {
    "posts": ("post_content", "published_at"),
    "replies": ("reply_content", "replied_at"),
}
Scalar = str | int | float | None
Row = dict[str, Scalar]


class DatasetCounts(TypedDict):
    """Report raw row totals for each dataset, including invalid records.

    Both fields are required non-negative integers, even for empty tables.
    """

    posts: int
    replies: int


def is_safe_account(value: object) -> bool:
    """Check whether a filename stem can form part of a portable artifact name.

    This rejects separators, Windows filename punctuation and invalid Unicode.

    Args:
        value (object): Candidate account string taken from a source filename stem.

    Returns:
        (bool) True only for a nonempty, safe UTF-8 account string.
    """
    return (
        isinstance(value, str)
        and value not in {"", ".", ".."}
        and not re.search(r'[\\/:<>|?*"\x00-\x1f\ud800-\udfff]', value)
    )


@dataclass(frozen=True, slots=True)
class DatasetRows:
    """Pair unaltered source rows with ordered raw indices of eligible text.

    These values are used for navigation and export. After construction, no caller
    mutates the row objects. Extra columns are retained but not used to classify.

    Args:
        rows (list[Row]): Source-order objects with original column keys and scalar
            values (text, integer, finite float, or null). Required content is text
            or null and the required timestamp is text, using the dataset's FIELDS.
        eligible (tuple[int, ...]): Increasing zero-based raw indices of nonblank text.
    """

    rows: list[Row]
    eligible: tuple[int, ...]

    @classmethod
    def validate_rows(cls, dataset: Dataset, payload: object) -> DatasetRows:
        """Validate source values and derive eligibility without rewriting the values.

        The same rules apply to SQL query results and hashed snapshots on disk.

        Args:
            dataset (Dataset): Posts or replies; this defines the required field names.
            payload (object): Candidate list of row objects matching the rows schema above.

        Returns:
            (DatasetRows) The original validated rows and raw eligible indices, in order.

        Raises:
            AnnotationError: If any row omits a required field or contains an unsupported value.
        """
        if not isinstance(payload, list):
            raise AnnotationError(
                "UNSUPPORTED_VALUE",
                f"The {dataset} data must contain an array of rows.",
            )
        content, timestamp = FIELDS[dataset]
        eligible: list[int] = []
        for index, row in enumerate(payload):
            if not isinstance(row, dict) or content not in row or timestamp not in row:
                raise AnnotationError(
                    "UNSUPPORTED_VALUE",
                    f"Row {index + 1} of {dataset} is missing {content} or {timestamp}.",
                )
            text = row[content]
            if (
                text is not None
                and not isinstance(text, str)
                or not isinstance(row[timestamp], str)
            ):
                raise AnnotationError(
                    "UNSUPPORTED_VALUE",
                    f"Row {index + 1} of {dataset} needs text or null in {content} and text in {timestamp}.",
                )
            for field, value in row.items():
                if (
                    not isinstance(field, str)
                    or re.search(r"[\ud800-\udfff]", field)
                    or not _is_json_scalar(value)
                ):
                    raise AnnotationError(
                        "UNSUPPORTED_VALUE",
                        f"Row {index + 1} of {dataset} has a value that cannot be saved as UTF-8 JSON.",
                    )
            if isinstance(text, str) and text.strip():
                eligible.append(index)
        return cls(cast(list[Row], payload), tuple(eligible))

    def adjacent_index(
        self, index: int | None, direction: Literal[-1, 1]
    ) -> int | None:
        """Find the previous or next eligible raw index without wrapping.

        The service guarantees that a non-null cursor is eligible before calling.

        Args:
            index (int | None): Current raw index, null only for an empty dataset.
            direction (Literal[-1, 1]): -1 to move backward or 1 to move forward.

        Returns:
            (int | None) The adjacent eligible index, or null at the boundary.
        """
        if index is None:
            return None
        position = bisect_left(self.eligible, index) + direction
        return self.eligible[position] if 0 <= position < len(self.eligible) else None


@dataclass(frozen=True, slots=True)
class SourceData:
    """Carry the database identity and both datasets from one read transaction.

    Paths here refer to the input, not the app's writable runtime directory.

    Args:
        path (Path): Resolved input database path.
        account_name (str): Original filename stem, with case preserved.
        datasets (dict[Dataset, DatasetRows]): Both posts and replies, including all
            original scalar fields and nonempty text indices.
    """

    path: Path
    account_name: str
    datasets: dict[Dataset, DatasetRows]

    def count_rows(self) -> DatasetCounts:
        """Report sizes for database selection and initial dataset choice.

        Invalid text records count toward the raw total.

        Returns:
            (DatasetCounts) Required posts and replies row totals.
        """
        return {
            "posts": len(self.datasets["posts"].rows),
            "replies": len(self.datasets["replies"].rows),
        }


def _is_json_scalar(value: object) -> bool:
    """Verify the value can round-trip as a supported SQLite and JSON scalar.

    The extractor does not coerce binary values, non-finite numbers or bad text.

    Args:
        value (object): Candidate SQLite scalar or one decoded from a snapshot.

    Returns:
        (bool) True for null, integer, finite float or UTF-8 text; false otherwise.
    """
    if isinstance(value, str):
        return not re.search(r"[\ud800-\udfff]", value)
    return (
        value is None
        or type(value) is int
        or (isinstance(value, float) and math.isfinite(value))
    )


def _resolve_source(value: object) -> Path:
    """Resolve a user-selected local .db path without opening it for writing.

    SQLite receives a filesystem path, never a URI supplied by the user.

    Args:
        value (object): Path string from a text field or the native picker.

    Returns:
        (Path) Absolute path to an existing readable database candidate.

    Raises:
        AnnotationError: If the path is missing, not local, or not a .db file.
    """
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise AnnotationError("INVALID_PATH", "Enter the path to a local .db file.")
    try:
        candidate = Path(value).expanduser()
        if candidate.drive.startswith("\\\\") or candidate.suffix.lower() != ".db":
            raise AnnotationError(
                "INVALID_PATH", "Choose a local file whose name ends in .db."
            )
        path = candidate.resolve(strict=True)
        if (
            path.drive.startswith("\\\\")
            or not path.is_file()
            or path.suffix.lower() != ".db"
            or not is_safe_account(path.stem)
        ):
            raise AnnotationError(
                "INVALID_PATH", "Choose a local .db file with a valid filename."
            )
    except (OSError, RuntimeError, ValueError) as error:
        raise AnnotationError(
            "INVALID_PATH",
            "The database path could not be opened. Check the filename and that the file is readable.",
        ) from error
    return path


def _check_tables(connection: sqlite3.Connection) -> None:
    """Verify the required columns and the meaning of rowid on both tables.

    An INTEGER PRIMARY KEY aliases rowid only if SQLite did not create a separate
    primary-key index (the column-level DESC form is a notable exception).

    Args:
        connection (sqlite3.Connection): Read-only connection in a read transaction.

    Raises:
        AnnotationError: If a required ordinary table, column or rowid is missing.
        sqlite3.Error: If SQLite cannot read the schema.
    """
    tables = {row["name"]: row for row in connection.execute("PRAGMA main.table_list")}
    for dataset in DATASETS:
        table = tables.get(dataset)
        if table is None:
            raise AnnotationError(
                "SCHEMA_MISMATCH", f"The database does not contain the {dataset} table."
            )
        if table["type"] != "table" or table["wr"]:
            raise AnnotationError(
                "SCHEMA_MISMATCH",
                f"The {dataset} table must be an ordinary SQLite table with a rowid.",
            )
        columns = list(connection.execute(f"PRAGMA main.table_xinfo({dataset})"))
        names = {row["name"] for row in columns}
        for required in FIELDS[dataset]:
            if required not in names:
                raise AnnotationError(
                    "SCHEMA_MISMATCH",
                    f"The {dataset} table is missing the {required} column.",
                )
        for column in columns:
            if column["name"].lower() == "rowid" and (
                column["type"].upper() != "INTEGER"
                or column["pk"] != 1
                or any(
                    row["origin"] == "pk"
                    for row in connection.execute(f"PRAGMA main.index_list({dataset})")
                )
            ):
                raise AnnotationError(
                    "SCHEMA_MISMATCH",
                    f"The {dataset} table has a column that hides the SQLite rowid. Use a database with unambiguous row ordering.",
                )


def read_source(value: object) -> SourceData:
    """Read and fully validate both sets of rows in a single read-only transaction.

    Only fixed SQL table names are used. URI encoding protects special characters
    in the path, and `mode=ro` ensures SQLite cannot create or alter the archive.

    Args:
        value (object): User-facing path to a local .db file; must be a string.

    Returns:
        (SourceData) Resolved path and account with both ordered, validated datasets.

    Raises:
        AnnotationError: If path, database format, schema, or row values are invalid.
    """
    path = _resolve_source(value)
    try:
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        ) as connection:
            connection.row_factory = sqlite3.Row
            connection.text_factory = bytes.decode
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("BEGIN")
            _check_tables(connection)
            datasets = {
                dataset: DatasetRows.validate_rows(
                    dataset,
                    [
                        dict(row)
                        for row in connection.execute(
                            f"SELECT * FROM main.{dataset} ORDER BY rowid ASC"
                        )
                    ],
                )
                for dataset in DATASETS
            }
    except UnicodeError as error:
        raise AnnotationError(
            "UNSUPPORTED_VALUE", "The database contains text that is not valid Unicode."
        ) from error
    except sqlite3.Error as error:
        base_code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if base_code in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
            sqlite3.SQLITE_IOERR,
            sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_PERM,
        ):
            raise file_error(path, "read the SQLite database at") from error
        raise AnnotationError(
            "INVALID_DATABASE",
            f"SQLite could not read {path}. Choose a valid SQLite database.",
        ) from error
    return SourceData(path, path.stem, datasets)
