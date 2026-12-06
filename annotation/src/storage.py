"""Locate runtime artifacts and protect writes with an OS lock and atomic replaces."""

from __future__ import annotations

import errno
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from .errors import AnnotationError

_STAGE_PREFIX = ".twitterannotator-"
_STAGE_SUFFIX = ".tmp"


class RuntimePaths:
    """Resolve all writable artifacts below one application data directory.

    Existing redirects such as symbolic links or junctions are not valid artifact
    locations. Packaged frontend files are resolved separately by the launcher.

    Args:
        root (Path): Project directory or directory containing the executable.
    """

    def __init__(self, root: Path):
        """Remember the canonical root without creating any directories.

        Args:
            root (Path): Directory adjacent to the application's entry point in use.
        """
        self.root = root.resolve()
        self.data = self.root / "data"

    @classmethod
    def locate_runtime(cls) -> RuntimePaths:
        """Select the project root in source mode or the executable's directory.

        The current working directory does not affect output locations.

        Returns:
            (RuntimePaths) Paths rooted at the current application location.
        """
        root = (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parents[2]
        )
        return cls(root)

    def resolve_artifact(self, relative: str) -> Path:
        """Build a path from a canonical, relative artifact name.

        A stored name cannot select a drive, traverse directories, or redirect into
        another artifact or tree. Calls do not create any files.

        Args:
            relative (str): Forward-slash separated path within data/, without `.` or `..`.

        Returns:
            (Path) Absolute, non-redirected path under data/.

        Raises:
            AnnotationError: If the path is invalid, redirected or inaccessible.
        """
        parts = relative.split("/")
        if any(
            not part or part in {".", ".."} or part[-1] in " ." for part in parts
        ) or re.search(r'[\\:<>|?*"\x00-\x1f]', relative):
            raise AnnotationError("INVALID_SESSION", "A saved file path is invalid.")
        target = self.data.joinpath(*parts)
        try:
            if target.resolve() != target:
                raise AnnotationError(
                    "INVALID_SESSION",
                    f"The application will not use the redirected path {target}.",
                )
        except (OSError, RuntimeError) as error:
            raise file_error(target, "access") from error
        return target


def file_error(target: Path, action: str) -> AnnotationError:
    """Describe a failed filesystem operation without exposing raw file contents.

    Args:
        target (Path): File or directory involved in the attempted operation.
        action (str): English verb identifying the operation that failed.

    Returns:
        (AnnotationError) Retryable IO_ERROR with the path and corrective steps.
    """
    return AnnotationError(
        "IO_ERROR",
        f"Could not {action} {target}. Check the directory permissions and close any program using the file, then retry.",
        True,
    )


def encode_json(value: object) -> bytes:
    """Encode validated, JSON-compatible annotation data as deterministic UTF-8.

    Source objects keep their column order. UTF-8 characters are not escaped and
    unsupported floating-point values are rejected.

    Args:
        value (object): JSON value; dictionaries have string keys and scalar or
            recursively JSON-compatible values. Callers validate their own schemas.

    Returns:
        (bytes) Indented UTF-8 JSON with one trailing newline.

    Raises:
        ValueError: If a number is not finite or a string cannot be encoded as UTF-8.
        TypeError: If value contains a non-JSON type.
    """
    return (
        json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    ).encode("utf-8")


def decode_json(payload: bytes) -> object:
    """Decode UTF-8 JSON without accepting duplicate keys or non-finite literals.

    Each caller checks the resulting JSON shape against its specific schema.

    Args:
        payload (bytes): Complete UTF-8 JSON file contents.

    Returns:
        (object) The decoded JSON scalar, list, or string-keyed object with nested values.

    Raises:
        ValueError: If UTF-8, JSON syntax, or object keys are not valid.
    """

    def collect_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
        """Collect an ordered list of JSON field pairs without losing duplicate keys.

        Args:
            pairs (list[tuple[str, object]]): Key and decoded value for each field,
                in file order; values can be any decoded JSON type.

        Returns:
            (dict[str, object]) Decoded fields in order, with unique string keys.

        Raises:
            ValueError: If any key repeats in the same object.
        """
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("Duplicate JSON object key")
        return values

    def reject_number(_: str) -> float:
        """Reject a nonstandard JSON constant passed by the decoder.

        Args:
            _ (str): NaN, Infinity, or -Infinity from the file.

        Raises:
            ValueError: Whenever the decoder finds one of these constants.
        """
        raise ValueError("Non-finite JSON number")

    return json.loads(
        payload.decode("utf-8"),
        object_pairs_hook=collect_fields,
        parse_constant=reject_number,
    )


def remove_stage(path: Path) -> None:
    """Remove a staging file if possible without masking an earlier write failure.

    The next writer also checks for abandoned files in known staging directories.

    Args:
        path (Path): Temporary path allocated by stage_bytes.
    """
    with suppress(OSError):
        path.unlink(missing_ok=True)


def stage_bytes(target: Path, payload: bytes) -> Path:
    """Write and flush bytes next to their final destination.

    This step never modifies the destination. The caller publishes or removes the
    temporary file, including when a later step fails.

    Args:
        target (Path): Final validated path under data/.
        payload (bytes): Complete bytes to publish, already validated by the caller.

    Returns:
        (Path) The closed, flushed temporary file in the target directory.

    Raises:
        OSError: If the directory or staging file cannot be created or flushed.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        dir=target.parent, prefix=_STAGE_PREFIX, suffix=_STAGE_SUFFIX
    )
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        remove_stage(staged)
        raise
    return staged


def publish(staged: Path, target: Path) -> None:
    """Atomically replace the destination with its closed staging file.

    This guarantee applies to one path, not to a group of files.

    Args:
        staged (Path): Flushed temporary file in the same directory as the target.
        target (Path): Final destination that this operation owns.

    Raises:
        OSError: If the operating system refuses the replace.
    """
    os.replace(staged, target)


def write_atomic(target: Path, payload: bytes) -> None:
    """Stage and replace one file, cleaning the staging file on failure.

    The caller decides what to report if the replacement fails.

    Args:
        target (Path): Validated destination owned by the caller.
        payload (bytes): Complete bytes to write.

    Raises:
        OSError: If staging or publishing fails.
    """
    staged = stage_bytes(target, payload)
    try:
        publish(staged, target)
    finally:
        remove_stage(staged)


def clean_staging_files(paths: RuntimePaths) -> None:
    """Remove abandoned staging files after this process obtains the writer lock.

    Only known artifact directories are visited. Pending extraction markers remain
    intact so a half-published pair cannot be used by a project.

    Args:
        paths (RuntimePaths): Paths for the exclusively held runtime root.
    """
    directories = [paths.data, paths.data / "extraction", paths.data / "annotated"]
    sessions = paths.data / "sessions"
    with suppress(OSError, RuntimeError):
        if sessions.resolve() == sessions:
            directories.extend(
                path
                for path in sessions.iterdir()
                if re.fullmatch(r"[0-9a-f-]{36}", path.name)
            )
    for directory in directories:
        with suppress(OSError, RuntimeError):
            if directory.resolve() != directory:
                continue
            for staged in directory.glob(f"{_STAGE_PREFIX}*{_STAGE_SUFFIX}"):
                if staged.is_file() and not staged.is_symlink():
                    remove_stage(staged)


@contextmanager
def writer_lock(paths: RuntimePaths) -> Iterator[None]:
    """Hold a non-blocking, OS-released exclusive lock on the runtime directory.

    The lock file persists so another instance cannot lock a newly created file
    while the first instance still holds the old one open. A probe checks that the
    process can create files in data/ even when the lock file already exists.

    Args:
        paths (RuntimePaths): Root for writable preferences, snapshots, and sessions.

    Yields:
        Control to the single writer until the caller leaves the context.

    Raises:
        AnnotationError: If another instance holds the lock or data/ is inaccessible.
    """
    path = paths.resolve_artifact(".twitterannotator.lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = path.open("a+b")
    except OSError as error:
        raise file_error(path, "open the writer lock at") from error
    with stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise AnnotationError(
                    "APP_LOCKED",
                    f"Another Twitter Annotator is using {paths.data}. Close it before opening this copy.",
                    True,
                ) from error
            raise file_error(path, "lock") from error
        try:
            remove_stage(stage_bytes(path, b""))
        except OSError as error:
            raise file_error(paths.data, "write to") from error
        clean_staging_files(paths)
        yield
