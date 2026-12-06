"""Read account timelines that X exposes to an authorized browser session."""

from __future__ import annotations

import random
import re
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Protocol
from urllib.parse import urlsplit

from .twitter_parser import NormalizedPost, parse_timeline_payload


_TIMELINE_OPERATIONS = {
    "UserTweetsAndReplies": frozenset({"UserTweetsAndReplies", "UserRepliesTimeline"}),
    "UserTweets": frozenset({"UserTweets", "UserOriginalsTimeline"}),
}
SUPPORTED_OPERATIONS = frozenset().union(*_TIMELINE_OPERATIONS.values())
_TIMELINE_HOSTS = {"x.com", "api.x.com", "twitter.com", "api.twitter.com"}
_ARCHIVE_USER_RE = re.compile(r"[A-Za-z0-9_]{1,15}\Z")
_LOGIN_PATHS = ("/i/flow/login", "/login")
_CHALLENGE_PATHS = ("/account/access", "/i/flow/consent", "/challenge")
_SCROLL_DELAY = 1.5


class TimelineSink(Protocol):
    """Send browser collection results to a caller without owning their storage.

    The crawler publishes typed items and calls flush outside the page listener
    so a sink can defer work such as downloads until the action settles.
    """

    def emit(self, event: Mapping[str, object]) -> None:
        """Receive a diagnostic about an account collection.

        The sink gets no raw response or credential data from the browser.

        Args:
            event: A diagnostic with type='error' or 'warning', string code
                and message, optional string postId, and Boolean fatal for errors.
        """

    def emit_post(self, post: NormalizedPost) -> None:
        """Receive one accepted timeline record.

        The sink must not make additional browser calls from this callback.

        Args:
            post: Parsed ID, time, content, author, kind, and optional reply
                target, plus ordered attachments, omitted media count, and metrics.
        """

    def flush(self) -> None:
        """Finish writing any events buffered during the last page action.

        The crawler also calls this before it returns or propagates an error.
        """


class PaginationTracker:
    """Distinguish a finished timeline from one that stopped moving.

    The tracker keeps cursor history and stops after repeated attempts with
    no new items or cursor progress.
    """
    def __init__(self) -> None:
        self._idle_cycles = 0
        self._idle_had_response = False
        self._seen_cursors: set[str] = set()

    def observe(
        self,
        new_ids: set[str],
        bottom_cursor: str | None,
        timeline_found: bool,
        *,
        follow_advancing_cursor: bool = False,
    ) -> str | None:
        """Advance pagination after a recognized timeline response.

        An account page can consist only of filtered entries, so a fresh
        cursor can show progress even when nothing on that page was accepted.

        Args:
            new_ids: IDs of unique eligible items seen during this action.
            bottom_cursor: Next page token, or None when the timeline ends.
            timeline_found: Whether the response carried a recognized timeline.
            follow_advancing_cursor: Whether a new cursor alone counts as progress.

        Returns:
            A stop reason string, or None to continue pagination.
        """
        if not timeline_found:
            return None
        if bottom_cursor is None:
            return "cursor_exhausted"
        new_cursor = bottom_cursor not in self._seen_cursors
        if new_ids or (follow_advancing_cursor and new_cursor):
            if not new_cursor:
                return "stalled"
            self._idle_cycles = 0
            self._idle_had_response = False
        else:
            self._idle_cycles += 1
            self._idle_had_response = True
        self._seen_cursors.add(bottom_cursor)
        if self._idle_cycles >= 3:
            return "stalled"
        return None

    def observe_idle(self) -> str | None:
        self._idle_cycles += 1
        if self._idle_cycles < 3:
            return None
        return "stalled" if self._idle_had_response else "client_idle"

    def observe_response_without_progress(self) -> str | None:
        self._idle_cycles += 1
        self._idle_had_response = True
        if self._idle_cycles >= 3:
            return "stalled"
        return None


def build_target_url(account: str, *, exclude_replies: bool = False) -> str:
    """Build the X page URL for one account tab.

    The selected tab determines which timeline responses the browser receives.

    Args:
        account: A valid X handle, optionally starting with @.
        exclude_replies: Select the Posts tab instead of the Replies tab.

    Returns:
        The fully qualified account tab URL.

    Raises:
        ValueError: If the handle is invalid.
    """
    handle = account.removeprefix("@")
    if not _ARCHIVE_USER_RE.fullmatch(handle):
        raise ValueError("The target must be a valid X account name")
    suffix = "" if exclude_replies else "/with_replies"
    return f"https://x.com/{handle}{suffix}"


def operation_from_url(url: str) -> str | None:
    """Identify a known timeline response from an official X browser URL.

    This only labels requests made by the browser; it does not replay them.

    Args:
        url: Browser response URL, including its origin and operation path.

    Returns:
        The known operation name, or None for an unrelated URL.
    """
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in _TIMELINE_HOSTS:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    try:
        graphql_index = parts.index("graphql")
        operation = parts[graphql_index + 2]
    except (ValueError, IndexError):
        return None
    if graphql_index + 3 != len(parts):
        return None
    return operation if operation in SUPPORTED_OPERATIONS else None


@dataclass(frozen=True)
class CollectionResult:
    """Report the observed volume and why the account collection ended.

    The caller decides whether the stop reason and any storage warnings make
    the archive incomplete.

    Args:
        posts: Number of accepted posts and replies combined.
        pages: Number of matching responses decoded as JSON.
        stop_reason: Fixed label for exhaustion, operator limit, or failure.
    """

    posts: int
    pages: int
    stop_reason: str

    @property
    def exhausted(self) -> bool:
        """Tell the command whether every requested tab reached the end.

        A stop caused by a cap or browser idle does not count as exhaustion.

        Returns:
            True only if the last page of every requested tab was confirmed.
        """
        return self.stop_reason == "cursor_exhausted"


@dataclass(frozen=True)
class _ResponseOutcome:
    kind: str
    status: int
    new_ids: frozenset[str] = frozenset()
    bottom_cursor: str | None = None
    timeline_found: bool = False


class _TimelineCapture:
    """Interpret matching browser responses and count unique eligible items.

    The capture owns pagination evidence and does not perform disk writes.

    Args:
        emitter: Destination for records and diagnostics.
        archive_user: Target handle without @.
        max_items: Accepted item limit, with zero meaning unlimited.
        expected_operation: Browser operation name, or None to select by tab.
        exclude_replies: Whether to ignore replies before applying the item limit.
        seen_ids: Optional shared set of already accepted IDs across account tabs.
    """

    def __init__(
        self,
        emitter: TimelineSink,
        archive_user: str,
        max_items: int,
        expected_operation: str | None = None,
        *,
        exclude_replies: bool = False,
        seen_ids: set[str] | None = None,
    ) -> None:
        """Prepare counters and select the expected timeline operation.

        A posts-only job subscribes to the Posts tab's operation by default.

        Args:
            emitter: Timeline record and diagnostic sink.
            archive_user: Target handle without @.
            max_items: Maximum accepted IDs, or zero for unlimited.
            expected_operation: Explicit operation name, or None for the default.
            exclude_replies: Whether to filter all replies.
            seen_ids: Shared set of accepted decimal IDs, or None for a new set.
                The capture adds accepted IDs to the supplied set.
        """
        self.emitter = emitter
        self.archive_user = archive_user
        self.max_items = max_items
        self.exclude_replies = exclude_replies
        default_operation = "UserTweets" if exclude_replies else "UserTweetsAndReplies"
        operation = expected_operation or default_operation
        self.expected_operations = _TIMELINE_OPERATIONS.get(operation, frozenset({operation}))
        self.tracker = PaginationTracker()
        self.seen_ids = seen_ids if seen_ids is not None else set()
        self.outcomes: list[_ResponseOutcome] = []
        self.matching_responses = 0
        self.pages = 0
        self.stop_reason: str | None = None
        self._fatal_emitted = False

    @property
    def posts(self) -> int:
        return len(self.seen_ids)

    def emit_error(self, code: str, message: str) -> None:
        if self._fatal_emitted:
            return
        self._fatal_emitted = True
        self.emitter.emit(
            {"type": "error", "code": code, "message": message, "fatal": True}
        )

    def handle(self, response: Any) -> None:
        """Accept one timeline response and publish its unique eligible items.

        The capture filters replies before it counts accepted IDs. A sink can
        queue the accepted records to save them after the callback returns.

        Args:
            response: Playwright response with a string URL, integer HTTP
                status, and json() returning the original response body.
        """
        operation = operation_from_url(response.url)
        if operation not in self.expected_operations:
            return
        self.matching_responses += 1
        status = response.status
        if status in {401, 403}:
            self.outcomes.append(_ResponseOutcome("authentication_failed", status))
            return
        if status == 429:
            self.outcomes.append(_ResponseOutcome("rate_limited", status))
            return
        if 500 <= status <= 599:
            self.outcomes.append(_ResponseOutcome("transient", status))
            return
        if status != 200:
            return
        try:
            payload = response.json()
        except Exception:
            self.outcomes.append(_ResponseOutcome("json_decode_failed", status))
            return

        self.pages += 1
        if not isinstance(payload, Mapping):
            self.emitter.emit(
                {
                    "type": "warning",
                    "code": "timeline_shape_unrecognized",
                    "message": "A supported operation did not contain a timeline payload",
                }
            )
            self.outcomes.append(_ResponseOutcome("not_timeline", status))
            return
        try:
            parsed = parse_timeline_payload(payload, archive_user=self.archive_user)
        except Exception:
            self.outcomes.append(_ResponseOutcome("normalization_failed", status))
            return
        if not parsed.timeline_found:
            self.emitter.emit(
                {
                    "type": "warning",
                    "code": "timeline_shape_unrecognized",
                    "message": "A supported operation did not contain a timeline payload",
                }
            )
            self.outcomes.append(_ResponseOutcome("not_timeline", status))
            return

        new_ids: set[str] = set()
        for diagnostic in parsed.diagnostics:
            self.emitter.emit(diagnostic.to_event_dict())
        for post in parsed.posts:
            if post.id in self.seen_ids or (self.exclude_replies and post.kind == "reply"):
                continue
            if self.max_items and len(self.seen_ids) >= self.max_items:
                break
            self.seen_ids.add(post.id)
            new_ids.add(post.id)
            self.emitter.emit_post(post)

        if self.max_items and len(self.seen_ids) >= self.max_items:
            self.stop_reason = "max_items"
        if not parsed.page_recognized:
            self.emitter.emit({
                "type": "warning",
                "code": "timeline_page_incomplete",
                "message": "An X timeline response did not provide usable pagination evidence",
            })
            self.outcomes.append(_ResponseOutcome("not_timeline", status))
            return
        self.outcomes.append(
            _ResponseOutcome(
                "success",
                status,
                frozenset(new_ids),
                parsed.bottom_cursor,
                parsed.timeline_found,
            )
        )

    def settle_action(self, outcomes: list[_ResponseOutcome]) -> None:
        """Use the action's timeline responses to decide whether to continue.

        A new cursor shows progress on an account timeline even if every item
        on that page was excluded by the account or reply filter.

        Args:
            outcomes: Ordered observed outcomes with kind, HTTP status,
                newly accepted IDs, and optional bottom cursor.
        """
        successes = [outcome for outcome in outcomes if outcome.kind == "success"]
        if not successes or self.stop_reason == "max_items":
            return
        new_ids: set[str] = set()
        cursors: list[str] = []
        for outcome in successes:
            new_ids.update(outcome.new_ids)
            if outcome.bottom_cursor is not None:
                cursors.append(outcome.bottom_cursor)
        cursor = cursors[-1] if cursors else None
        reason = self.tracker.observe(
            new_ids, cursor, True, follow_advancing_cursor=True
        )
        if reason is not None:
            self.stop_reason = reason

    def settle_idle_action(self) -> None:
        reason = self.tracker.observe_idle()
        if reason is not None:
            self.stop_reason = reason

    def settle_response_without_progress_action(self) -> None:
        reason = self.tracker.observe_response_without_progress()
        if reason is not None:
            self.stop_reason = reason


def _diagnostic(message: str) -> None:
    sys.stderr.write(f"[crawler] {message}\n")
    sys.stderr.flush()


def _blocked_page_reason(url: str) -> str | None:
    path = urlsplit(url).path.casefold()
    if any(path.startswith(prefix) for prefix in _LOGIN_PATHS):
        return "authentication_failed"
    if any(path.startswith(prefix) for prefix in _CHALLENGE_PATHS):
        return "challenge"
    return None


def _wait_for_blocked_page(
    page: Any, *, headed: bool, manual_wait_seconds: float
) -> str | None:
    blocked_reason = _blocked_page_reason(page.url)
    if blocked_reason is None or not headed:
        return blocked_reason
    deadline = time.monotonic() + max(0.0, manual_wait_seconds)
    while blocked_reason is not None and time.monotonic() < deadline:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        page.wait_for_timeout(min(500, remaining_ms))
        blocked_reason = _blocked_page_reason(page.url)
    return blocked_reason


def _next_action_outcome(
    page: Any,
    capture: _TimelineCapture,
    start_index: int,
    timeout_seconds: float = 30.0,
) -> list[_ResponseOutcome]:
    deadline = time.monotonic() + timeout_seconds
    inspected = start_index
    matched: list[_ResponseOutcome] = []
    while time.monotonic() < deadline:
        activity = False
        while inspected < len(capture.outcomes):
            outcome = capture.outcomes[inspected]
            inspected += 1
            activity = True
            if outcome.kind == "not_timeline":
                continue
            matched.append(outcome)
        if matched:
            quiet_deadline = time.monotonic() + 0.25
            settlement_deadline = time.monotonic() + 2.0
            while time.monotonic() < quiet_deadline and time.monotonic() < settlement_deadline:
                page.wait_for_timeout(50)
                activity = False
                while inspected < len(capture.outcomes):
                    outcome = capture.outcomes[inspected]
                    inspected += 1
                    activity = True
                    if outcome.kind != "not_timeline":
                        matched.append(outcome)
                if activity:
                    quiet_deadline = time.monotonic() + 0.25
            return matched
        page.wait_for_timeout(100)
    return matched


def _perform_page_action(
    page: Any,
    capture: _TimelineCapture,
    action: Callable[[], Any],
    *,
    initial: bool = True,
    timeout_seconds: float | None = None,
    headed: bool = False,
    manual_wait_seconds: float = 120.0,
) -> str | None:
    """Perform one browser action and wait for its timeline responses.

    Navigation and timeline errors have distinct results. A rate limit stops
    the run. A transient server error can be retried through the browser.

    Args:
        page: Playwright page used to navigate or scroll.
        capture: Listener that records outcomes for the expected timeline.
        action: Callback that navigates or scrolls. Navigation may return a
            response with an integer HTTP status; scrolling returns None.
        initial: Whether the action first opens the target page.
        timeout_seconds: Override for how long to wait for a timeline response.
        headed: Whether a user can interact with a visible browser.
        manual_wait_seconds: Maximum seconds for manual login or challenge handling.

    Returns:
        A stop reason on failure or lack of progress, or None if there was no
        action error. The capture separately records cursor exhaustion or limits.
    """
    for attempt in range(4):
        start_index = len(capture.outcomes)
        start_response_count = capture.matching_responses
        try:
            navigation = action()
        except Exception:
            capture.emit_error("browser_error", "Browser page action failed")
            return "browser_error"

        blocked_reason = _wait_for_blocked_page(
            page,
            headed=headed,
            manual_wait_seconds=manual_wait_seconds,
        )
        if blocked_reason is not None:
            capture.emit_error(
                blocked_reason,
                "Authenticated X access was redirected to a login or challenge flow",
            )
            return blocked_reason

        status = getattr(navigation, "status", None)
        if initial and isinstance(status, int) and status >= 400:
            reason = "rate_limited" if status == 429 else "page_http_error"
            capture.emit_error(reason, f"X returned HTTP {status} when opening the page")
            return reason

        action_timeout = timeout_seconds
        if action_timeout is None:
            action_timeout = 30.0 if initial else 5.0
        outcomes = _next_action_outcome(page, capture, start_index, action_timeout)
        if _blocked_page_reason(page.url) is not None:
            blocked_reason = _wait_for_blocked_page(
                page,
                headed=headed,
                manual_wait_seconds=manual_wait_seconds,
            )
            if blocked_reason is not None:
                capture.emit_error(
                    blocked_reason,
                    "Authenticated X access was redirected to a login or challenge flow",
                )
                return blocked_reason
            outcomes = _next_action_outcome(page, capture, start_index, action_timeout)
        if not outcomes:
            if not initial:
                if capture.matching_responses > start_response_count:
                    capture.settle_response_without_progress_action()
                else:
                    capture.settle_idle_action()
                return capture.stop_reason
            capture.emit_error(
                "timeline_missing",
                "No supported timeline response was observed within 30 seconds",
            )
            return "timeline_missing"
        fatal_outcome = next(
            (
                outcome
                for outcome in outcomes
                if outcome.kind
                in {"authentication_failed", "rate_limited", "json_decode_failed", "normalization_failed"}
            ),
            None,
        )
        if fatal_outcome is not None:
            outcome = fatal_outcome
        elif any(outcome.kind == "success" for outcome in outcomes):
            capture.settle_action(outcomes)
            return None
        else:
            outcome = outcomes[-1]
        if outcome.kind == "authentication_failed":
            capture.emit_error(
                "authentication_failed",
                "X rejected the authenticated timeline request",
            )
            return "authentication_failed"
        if outcome.kind == "rate_limited":
            capture.emit_error("rate_limited", "X rate-limited timeline requests (HTTP 429)")
            return "rate_limited"
        if outcome.kind == "json_decode_failed":
            capture.emit_error(
                "json_decode_failed", "A timeline response was not valid JSON"
            )
            return "json_decode_failed"
        if outcome.kind == "normalization_failed":
            capture.emit_error(
                "normalization_failed", "Timeline response normalization failed"
            )
            return "normalization_failed"
        if attempt == 3:
            capture.emit_error("server_error", "X timeline requests remained unavailable after three retries")
            return "server_error"
        delay_seconds = (2**attempt) + random.uniform(0, 0.5)
        _diagnostic(f"transient timeline response; retry {attempt + 1} of 3")
        page.wait_for_timeout(int(delay_seconds * 1000))
    raise AssertionError("unreachable")


def _authenticated(cookies: Iterable[Mapping[str, Any]]) -> bool:
    return any(
        cookie.get("name") == "auth_token"
        and isinstance(cookie.get("value"), str)
        and bool(cookie["value"])
        for cookie in cookies
    )


def _scroll_timeline(page: Any, delay: float) -> None:
    page.evaluate(
        "window.scrollTo(0, (document.scrollingElement || "
        "document.documentElement).scrollHeight)"
    )
    page.wait_for_timeout(max(400, int(delay * 1000)))


def _collect_tab(page: Any, capture: _TimelineCapture, target_url: str, *, headed: bool, delay: float) -> str:
    """Read a single tab until the timeline ends, stalls, or hits a limit.

    Save accepted items between browser actions, including a failed action.

    Args:
        page: A new Playwright page owned by the caller.
        capture: Response listener and pagination state for this tab.
        target_url: Account tab URL on X.
        headed: Whether the operator can use the visible browser manually.
        delay: Pause in seconds after each scroll.

    Returns:
        The stop reason for this tab.
    """
    page.on("response", capture.handle)
    reason = _perform_page_action(
        page, capture,
        lambda: page.goto(target_url, wait_until="domcontentloaded", timeout=45_000),
        initial=True, headed=headed,
    )
    while True:
        capture.outcomes.clear()
        capture.emitter.flush()
        stop = reason or capture.stop_reason
        if stop is not None:
            return stop
        reason = _perform_page_action(
            page, capture, lambda: _scroll_timeline(page, delay), initial=False, headed=headed,
        )


def collect(
    account: str,
    storage_state: str,
    emitter: TimelineSink,
    *,
    max_items: int = 0,
    exclude_replies: bool = False,
    headed: bool = False,
) -> CollectionResult:
    """Browse an account in X with an existing authorized session.

    This function closes Playwright when the run stops. It flushes the sink
    after each browser action and again at shutdown.

    Args:
        account: Target X handle, optionally starting with @.
        storage_state: Path to the local Playwright state file.
        emitter: Sink for typed items and safe diagnostics.
        max_items: Combined post and reply limit, or zero for unlimited.
        exclude_replies: Whether to open only the Posts tab and discard replies.
        headed: Whether to open a visible browser for manual interaction.

    Returns:
        The accepted item count, timeline response count, and stop reason.

    Raises:
        ValueError: If the account handle is invalid.
        Exception: The sink may propagate its own error while saving output.
    """
    archive_user = account.removeprefix("@")
    targets = [(build_target_url(account, exclude_replies=exclude_replies), exclude_replies)]
    if not exclude_replies:
        targets.append((build_target_url(account, exclude_replies=True), True))

    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        emitter.emit(
            {
                "type": "error",
                "code": "playwright_unavailable",
                "message": "Playwright is not installed",
                "fatal": True,
            }
        )
        return CollectionResult(0, 0, "playwright_unavailable")

    seen_ids: set[str] = set()
    tabs = [
        (url, _TimelineCapture(emitter, archive_user, max_items,
                               exclude_replies=posts_only, seen_ids=seen_ids))
        for url, posts_only in targets
    ]
    capture = tabs[0][1]
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=not headed)
            except PlaywrightError:
                capture.emit_error(
                    "browser_unavailable", "Could not launch Chromium; check the Playwright installation"
                )
                return CollectionResult(0, 0, "browser_unavailable")
            try:
                try:
                    context = browser.new_context(
                        storage_state=storage_state,
                        locale="en-US",
                        viewport={"width": 1280, "height": 900},
                    )
                except (OSError, ValueError):
                    capture.emit_error("invalid_storage_state", "The X session file could not be read")
                    return CollectionResult(0, 0, "invalid_storage_state")
                try:
                    if not _authenticated(context.cookies("https://x.com")):
                        capture.emit_error(
                            "authentication_failed",
                            "Storage state does not contain an authenticated X session",
                        )
                        return CollectionResult(0, 0, "authentication_failed")

                    stop_reason = None
                    for url, capture in tabs:
                        page = context.new_page()
                        try:
                            reason = _collect_tab(page, capture, url, headed=headed, delay=_SCROLL_DELAY)
                        finally:
                            page.close()
                        if reason == "cursor_exhausted":
                            continue
                        if reason in {"client_idle", "stalled", "timeline_missing"}:
                            stop_reason = stop_reason or reason
                            continue
                        # Access errors take precedence over an earlier stall.
                        stop_reason = (stop_reason or reason) if reason == "max_items" else reason
                        break
                    return CollectionResult(
                        len(seen_ids), sum(tab.pages for _, tab in tabs), stop_reason or "cursor_exhausted"
                    )
                finally:
                    context.close()
            finally:
                browser.close()
    except PlaywrightError:
        capture.emit_error("browser_error", "Authenticated browser collection failed")
        return CollectionResult(len(seen_ids), sum(tab.pages for _, tab in tabs), "browser_error")
    finally:
        emitter.flush()

