"""Write the two-table SQLite archive and group attachments by X item ID."""

from __future__ import annotations

import re
import sqlite3
import stat
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from .archive_media import (
    MEDIA_TYPES,
    MediaError,
    MediaRateLimited,
    inspect_archive_path,
    save_attachment,
)
from .twitter_parser import NormalizedPost


HANDLE_PATTERN = re.compile(r"[A-Za-z0-9_]{1,15}")
_APPLICATION_ID = 0x58415243  # XARC
_TABLE_COLUMNS = {
    "posts": ("user_name", "post_content", "published_at", "is_attached", "attachment"),
    "replies": (
        "author_name",
        "reply_to",
        "replied_at",
        "is_attached",
        "attachment",
        "reply_content",
    ),
}
_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)
}


class ArchiveError(Exception):
    """Report a local archive error without printing paths or underlying data.

    The command preserves rows that it committed before the error.
    """


def _ensure_archive_directory(path: Path) -> None:
    """Create a local archive directory or verify that it can safely be used.

    The caller checks each level it owns before creating files beneath it.

    Args:
        path: Local directory whose parent already exists.

    Raises:
        OSError: If the path is a link, is not a directory, or cannot be created.
    """
    info = inspect_archive_path(path)
    if info is None:
        path.mkdir(mode=0o700)
    elif not stat.S_ISDIR(info.st_mode):
        raise OSError("Expected an archive directory")


class ArchiveStore:
    """Own one account directory, its SQLite connection, and its attachments.

    The store opens the database on demand and commits one row at a time.
    The command must close it when it finishes. Use one writer per account.

    Args:
        root: The local data directory that contains all account directories.
        account: One to fifteen ASCII letters, digits, or underscores; no @.
    """

    def __init__(self, root: Path, account: str) -> None:
        """Compute safe archive names without creating anything yet.

        The constructor quotes Windows device names that cannot be filenames.

        Args:
            root: Path to the data directory, created on demand in an existing parent.
            account: Validated X account handle without a leading @.

        Raises:
            ArchiveError: If the account handle is not valid for a filename.
        """
        if not HANDLE_PATTERN.fullmatch(account):
            raise ArchiveError("Invalid archive account name")
        stem = (
            account
            if account.upper() not in _DEVICE_NAMES
            else "".join(f"%{ord(c):02X}" for c in account)
        )
        self._account = account.casefold()
        self._data_root = root
        self._account_dir = root / stem
        self.database_path = self._account_dir / f"{stem}.db"
        self._media_root = self._account_dir / "attachments"
        self._db: sqlite3.Connection | None = None
        self.media_rate_limited = False

    def prepare_database(self) -> sqlite3.Connection:
        """Open, create, or upgrade the account's SQLite archive.

        A marker distinguishes this format from an unrelated same-name file.
        The database and attachments live together under the account directory.
        Upgrading adds reply text without rewriting existing rows.

        Returns:
            The open SQLite connection, which remains owned by the store.

        Raises:
            ArchiveError: If the archive is unsafe, its layout is unrecognized,
                or it cannot be opened, initialized, or upgraded.
        """
        if self._db is not None:
            return self._db
        connection = None
        try:
            _ensure_archive_directory(self._data_root)
            _ensure_archive_directory(self._account_dir)
            info = inspect_archive_path(self.database_path)
            if info is not None and not stat.S_ISREG(info.st_mode):
                raise ArchiveError("The database path is not a regular file")
            connection = sqlite3.connect(self.database_path)
            if info is None:
                with connection:
                    connection.execute("BEGIN")
                    connection.execute("""CREATE TABLE posts (
                        user_name TEXT NOT NULL,
                        post_content TEXT NOT NULL,
                        published_at TEXT NOT NULL,
                        is_attached INTEGER NOT NULL CHECK (is_attached IN (0, 1)),
                        attachment TEXT
                    )""")
                    connection.execute("""CREATE TABLE replies (
                        author_name TEXT NOT NULL,
                        reply_to TEXT NOT NULL,
                        replied_at TEXT NOT NULL,
                        is_attached INTEGER NOT NULL CHECK (is_attached IN (0, 1)),
                        attachment TEXT,
                        reply_content TEXT
                    )""")
                    connection.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            elif connection.execute("PRAGMA application_id").fetchone() != (
                _APPLICATION_ID,
            ):
                raise ArchiveError(
                    "A database already exists for this name and is not an X archive"
                )
            else:
                self._upgrade_archive_schema(connection)
            _ensure_archive_directory(self._media_root)
            self._db = connection
            return connection
        except (OSError, sqlite3.Error):
            raise ArchiveError(
                "The SQLite archive could not be opened, created, or upgraded"
            ) from None
        finally:
            if connection is not None and self._db is None:
                connection.close()

    @staticmethod
    def _upgrade_archive_schema(connection: sqlite3.Connection) -> None:
        """Verify a marked archive and add the text column if it is missing.

        The write lock covers validation and the schema change. The older
        five-column reply layout is the only layout that can be upgraded.

        Args:
            connection: Open SQLite connection with the archive marker already
                verified and no active transaction. The store owns the connection.

        Raises:
            ArchiveError: If the tables or columns do not match a known layout.
            sqlite3.Error: If SQLite cannot access row IDs or change the schema.
        """
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            columns = {
                table: tuple(
                    row[1] for row in connection.execute(f"PRAGMA table_xinfo({table})")
                )
                for table in _TABLE_COLUMNS
            }
            current_replies = _TABLE_COLUMNS["replies"]
            if (
                tables != _TABLE_COLUMNS.keys()
                or columns["posts"] != _TABLE_COLUMNS["posts"]
                or columns["replies"] not in (current_replies, current_replies[:-1])
            ):
                raise ArchiveError(
                    "The existing archive has an incompatible database schema"
                )
            for table in _TABLE_COLUMNS:
                connection.execute(f"SELECT rowid FROM {table} LIMIT 0")
            if columns["replies"] != current_replies:
                connection.execute("ALTER TABLE replies ADD COLUMN reply_content TEXT")

    def save_post(self, post: NormalizedPost) -> int:
        """Save an authored post or reply and return its missing media count.

        The X ID is the implicit SQLite row ID. Repeating an item updates the
        existing entry without adding a duplicate. When X confirms the item
        is a reply, the store saves its text and removes any older misclassified
        post row. An empty reply on a later run does not erase saved text.

        Args:
            post: A parsed item with decimal ID, author, UTC publish_time,
                content, kind (tweet or reply), and a nonempty reply_to handle
                for replies. The ordered media tuple contains X URLs with their
                file extensions. omitted_media counts missing descriptors.

        Returns:
            The number of declared attachments that were not saved or reused.

        Raises:
            ArchiveError: If the record key or reply target is invalid, or if
                the database or required directory cannot be written.
        """
        if not re.fullmatch(r"[1-9][0-9]{0,18}", post.id) or int(post.id) >= 2**63:
            raise ArchiveError("A timeline item had an invalid X item ID")
        if post.author.casefold() != self._account or (
            post.kind == "reply" and not post.reply_to
        ):
            raise ArchiveError("A timeline item had an invalid author or reply target")
        db = self.prepare_database()
        item_id = int(post.id)
        try:
            if (
                post.kind == "tweet"
                and db.execute(
                    "SELECT 1 FROM replies WHERE rowid = ?", (item_id,)
                ).fetchone()
            ):
                raise ArchiveError(
                    "X returned an original post for an ID already saved as a confirmed reply"
                )
            attachment, missing = self._save_media(post)
            row_tail = (
                post.publish_time,
                int(bool(post.media or post.omitted_media)),
                attachment,
            )
            with db:
                if post.kind == "reply":
                    db.execute(
                        """INSERT INTO replies
                        (rowid, author_name, reply_to, replied_at, is_attached, attachment, reply_content)
                        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(rowid) DO UPDATE SET
                        author_name=excluded.author_name, reply_to=excluded.reply_to,
                        replied_at=excluded.replied_at,
                        is_attached=MAX(replies.is_attached, excluded.is_attached),
                        attachment=COALESCE(excluded.attachment, replies.attachment),
                        reply_content=COALESCE(NULLIF(excluded.reply_content, ''),
                                               replies.reply_content, excluded.reply_content)
                    """,
                        (item_id, post.author, post.reply_to, *row_tail, post.content),
                    )
                    db.execute("DELETE FROM posts WHERE rowid = ?", (item_id,))
                else:
                    db.execute(
                        """INSERT INTO posts
                        (rowid, user_name, post_content, published_at, is_attached, attachment)
                        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(rowid) DO UPDATE SET
                        user_name=excluded.user_name, post_content=excluded.post_content,
                        published_at=excluded.published_at,
                        is_attached=MAX(posts.is_attached, excluded.is_attached),
                        attachment=COALESCE(excluded.attachment, posts.attachment)
                    """,
                        (item_id, post.author, post.content, *row_tail),
                    )
        except sqlite3.Error:
            raise ArchiveError(
                "A row could not be saved in the SQLite archive"
            ) from None
        return missing

    def _save_media(self, post: NormalizedPost) -> tuple[str | None, int]:
        """Save all usable media from an item into its own directory.

        A failed file does not prevent the store from saving the item.

        Args:
            post: An item with a validated decimal ID, ordered media descriptors
                (URL, type, extension, and position), and an omitted descriptor count.

        Returns:
            A pair: the database-relative directory string if a file was saved
            or reused (None otherwise), and the count of missing files.

        Raises:
            ArchiveError: If a required output directory is unsafe or unwritable.
        """
        if not post.media:
            return None, post.omitted_media
        item_dir = self._media_root / post.id
        try:
            _ensure_archive_directory(self._media_root)
            _ensure_archive_directory(item_dir)
        except OSError:
            raise ArchiveError(
                "The attachment directory could not be created or used"
            ) from None
        successful = 0
        missing = post.omitted_media
        for media in post.media:
            if media.extension not in MEDIA_TYPES:
                missing += 1
                continue
            try:
                url = urlsplit(media.url)
                # Identify the asset by host/path, not by changing format or token parameters.
                key = sha256(f"{url.hostname}{url.path}".encode()).hexdigest()[:16]
                filename = f"{media.position:02d}-{key}{media.extension}"
                save_attachment(
                    media,
                    item_dir / filename,
                    allow_download=not self.media_rate_limited,
                )
            except (MediaError, ValueError) as error:
                self.media_rate_limited |= isinstance(error, MediaRateLimited)
                missing += 1
            else:
                successful += 1
        return (
            item_dir.relative_to(self.database_path.parent).as_posix()
            if successful
            else None,
            missing,
        )

    def close(self) -> None:
        """Release the SQLite connection if the store opened one.

        Rows have already been committed; closing does not publish new data.
        """
        if self._db is not None:
            self._db.close()
            self._db = None
