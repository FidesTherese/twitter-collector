"""Archive the posts and replies that X exposes for an account."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Mapping, Sequence

from auth import DEFAULT_STATE_PATH

from . import crawler
from .archive_store import HANDLE_PATTERN, ArchiveError, ArchiveStore
from .twitter_parser import NormalizedPost


DATA_ROOT = Path(__file__).resolve().parents[1] / "data"


class ArchiveOutput:
    """Save accepted timeline items and count problems for the command summary.

    The page listener queues typed items. The crawler calls flush when the
    page action finishes so file writes do not block the browser callback.

    Args:
        store: Open-on-demand archive store owned by the command.
    """

    def __init__(self, store: ArchiveStore) -> None:
        """Prepare to receive items without creating any local output yet.

        The first save opens the database, not the start of browser navigation.

        Args:
            store: Archive store that writes database rows and attachments.
        """
        self._store = store
        self._pending: list[NormalizedPost] = []
        self.posts = 0
        self.replies = 0
        self.missing_media = 0
        self.malformed_items = 0
        self.unavailable_items = 0
        self.incomplete_pages = 0
        self._last_progress = 0

    def emit(self, event: Mapping[str, object]) -> None:
        """Publish access diagnostics and count unreadable items.

        The archive stores accepted items, not browser responses.

        Args:
            event: An error or warning identified by the string type field.
                Diagnostics carry a fixed string code and message, optional
                postId, and a fatal flag for errors.
        """
        if event.get("type") == "error":
            print(f"Error: {event['message']}.", file=sys.stderr)
        elif event.get("code") == "tweet_malformed":
            self.malformed_items += 1
        elif event.get("code") == "tweet_unavailable":
            self.unavailable_items += 1
        elif event.get("code") == "timeline_page_incomplete":
            self.incomplete_pages += 1

    def emit_post(self, post: NormalizedPost) -> None:
        """Queue a parsed item until the current page action finishes.

        The typed record can be kept without retaining the raw response body.

        Args:
            post: Accepted X item with ID, author, time, kind, content, reply
                target if a reply, and ordered media plus omitted media count.
        """
        self._pending.append(post)

    def flush(self) -> None:
        """Write the pending items and count each successful row once.

        The store commits each row, so later failure does not erase earlier rows.

        Raises:
            ArchiveError: If the store cannot save a pending item locally.
        """
        pending, self._pending = self._pending, []
        for post in pending:
            self.missing_media += self._store.save_post(post)
            if post.kind == "reply":
                self.replies += 1
            else:
                self.posts += 1
        total = self.posts + self.replies
        if total - self._last_progress >= 250:
            print(
                f"Progress: saved {self.posts} posts and {self.replies} replies.",
                file=sys.stderr,
                flush=True,
            )
            self._last_progress = total


def _parse_handle(value: str) -> str:
    """Validate the requested handle and strip an optional leading @.

    This keeps page URLs and local filenames free of path separators.

    Args:
        value: User-supplied account name (one to fifteen ASCII letters,
            digits, or underscores, optionally starting with @).

    Returns:
        The valid handle without @, preserving its case.

    Raises:
        argparse.ArgumentTypeError: If the name does not match the format.
    """
    account = value.removeprefix("@")
    if not HANDLE_PATTERN.fullmatch(account):
        raise argparse.ArgumentTypeError(
            "use an X handle with 1 to 15 letters, digits, or underscores"
        )
    return account


def _parse_post_limit(value: str) -> int:
    """Require a positive integer when the operator asks for an item limit.

    Omitting the flag is the only way to request an uncapped run.

    Args:
        value: Command-line text for the maximum item count.

    Returns:
        Maximum number of posts and replies to collect this run.

    Raises:
        argparse.ArgumentTypeError: If the value is not a positive integer.
    """
    try:
        limit = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if limit < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return limit


def build_parser() -> argparse.ArgumentParser:
    """Define and describe the account archive's command-line options.

    The default command reads both posts and replies with no item cap.

    Returns:
        A parser for the required account and optional max_post,
        exclude_replies, storage_state, and headed settings.
    """
    parser = argparse.ArgumentParser(
        prog="python -m collect",
        allow_abbrev=False,
        description="Save an X account's available posts, replies, photos, and videos locally.",
    )
    parser.add_argument(
        "account",
        metavar="X_USER_NAME",
        type=_parse_handle,
        help="X handle, with or without @",
    )
    parser.add_argument(
        "--max-post",
        metavar="N",
        type=_parse_post_limit,
        help="maximum total posts and replies to collect this run (default: no limit)",
    )
    parser.add_argument(
        "-exclude-replies",
        "--exclude-replies",
        action="store_true",
        help="collect posts only; do not collect replies",
    )
    parser.add_argument(
        "--storage-state",
        metavar="PATH",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help="authorized X browser session (default: auth/storage-state.json)",
    )
    parser.add_argument(
        "--headed", action="store_true", help="show Chromium for manual interaction"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one account collection and report whether the result is complete.

    The command saves each account under the repository's data directory and
    releases the database even when the browser or a transfer fails. It never
    treats an idle browser as proof of timeline exhaustion.

    Args:
        argv: Ordered command arguments without the program name, or None to
            read the process arguments.

    Returns:
        0 after a clean timeline end or requested cap, 1 after an incomplete
        run, 2 for a missing session file, or 130 on interruption.

    Raises:
        SystemExit: Argparse exits for invalid arguments or --help.
    """
    args = build_parser().parse_args(argv)
    if not args.storage_state.is_file():
        print(
            "Error: X session file not found. Run python -m auth, or pass --storage-state PATH.",
            file=sys.stderr,
        )
        return 2

    store = ArchiveStore(DATA_ROOT, args.account)
    output = ArchiveOutput(store)
    try:
        result = crawler.collect(
            args.account,
            str(args.storage_state),
            output,
            max_items=args.max_post or 0,
            exclude_replies=args.exclude_replies,
            headed=args.headed,
        )
        stop_reason = result.stop_reason
        if result.exhausted:
            store.prepare_database()
    except ArchiveError as error:
        print(f"Error: {error}.", file=sys.stderr)
        stop_reason = "storage_error"
    except OSError:
        print("Error: A local file or browser could not be accessed.", file=sys.stderr)
        stop_reason = "local_error"
    except KeyboardInterrupt:
        stop_reason = "interrupted"
    finally:
        store.close()

    if store.media_rate_limited:
        print(
            "X rate-limited attachment downloads; this run made no new media requests after that.",
            file=sys.stderr,
        )
    if output.malformed_items or output.unavailable_items:
        print(
            f"Skipped timeline items: {output.malformed_items} unreadable, "
            f"{output.unavailable_items} marked unavailable by X.",
            file=sys.stderr,
        )
    if output.incomplete_pages:
        print(
            f"X returned {output.incomplete_pages} timeline pages without usable pagination information.",
            file=sys.stderr,
        )
    complete = stop_reason in {"cursor_exhausted", "max_items"} and not (
        output.missing_media or output.malformed_items or output.incomplete_pages
    )
    target = (
        f" in {store.database_path.relative_to(DATA_ROOT.parent).as_posix()}"
        if output.posts or output.replies or stop_reason == "cursor_exhausted"
        else ""
    )
    print(
        f"Saved {output.posts} posts and {output.replies} replies{target}. "
        f"Missing attachments: {output.missing_media}. "
        f"{'Stopped' if complete else 'Incomplete'}: {stop_reason}."
    )
    if stop_reason in {"authentication_failed", "invalid_storage_state"}:
        print(
            "Create a fresh X session with python -m auth and rerun the command.",
            file=sys.stderr,
        )
    elif stop_reason == "rate_limited":
        print("Wait for X's rate limit to clear before rerunning.", file=sys.stderr)
    if stop_reason == "interrupted":
        return 130
    return 0 if complete else 1
