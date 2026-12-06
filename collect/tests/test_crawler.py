import io
import json
import unittest
from typing import Mapping
from unittest.mock import patch

from collect.crawler import (
    PaginationTracker,
    _TimelineCapture,
    _perform_page_action,
    _scroll_timeline,
    build_target_url,
    operation_from_url,
)
from collect.twitter_parser import NormalizedPost, ParsedTimeline, ParserDiagnostic, parse_timeline_payload


class RecordingSink:
    """Keep browser outcomes in memory for the assertions in this module.

    The tests use one JSON object per line to check diagnostic order and to
    search for accidentally disclosed response content.

    Args:
        stream: In-memory text stream that receives each event.
    """

    def __init__(self, stream: io.StringIO):
        """Attach the recorder to the test's in-memory stream.

        The test owns the stream. The sink writes only text to it.

        Args:
            stream: Writable in-memory stream.
        """
        self.stream = stream

    def emit(self, event: Mapping[str, object]) -> None:
        """Record a diagnostic or projected post so the test can read it back.

        Each event gets a line so the original order is easy to check.

        Args:
            event: An event with a string type. Warnings and errors have code,
                message, and optional postId and fatal fields. Post events
                contain only type='post' and the string postId.
        """
        self.stream.write(json.dumps(dict(event)) + "\n")

    def emit_post(self, post: NormalizedPost) -> None:
        """Project a typed timeline record into the test stream.

        The tests need only the decimal ID to check order and duplicates.

        Args:
            post: Timeline item with ID, author, text, UTC time, kind, optional
                reply target, metrics, and ordered media descriptors.
        """
        self.emit({"type": "post", "postId": post.id})

    def flush(self) -> None:
        """Finish the current batch without writing to disk.

        The in-memory stream already holds every emitted event.
        """


class FakeResponse:
    def __init__(self, url, status, payload):
        self.url = url
        self.status = status
        self._payload = payload

    def json(self):
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


class FakePage:
    def __init__(self):
        self.url = "https://x.com/alice/with_replies"
        self.waits = []

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)


def timeline_payload(post_id="1", cursor="NEXT"):
    """Build an Alice timeline response for browser outcome tests.

    The test uses one authored post and optionally a bottom cursor.

    Args:
        post_id: String X item ID to place in the response.
        cursor: Next page token, or None to build a terminal page.

    Returns:
        An account result at data.user.result.timeline_v2.timeline with one
        instructions entry of type TimelineAddEntries and a list of items.
    """
    entries = [
        {
            "entryId": f"tweet-{post_id}",
            "content": {
                "itemContent": {
                    "tweet_results": {
                        "result": {
                            "__typename": "Tweet",
                            "rest_id": post_id,
                            "core": {
                                "user_results": {
                                    "result": {"legacy": {"screen_name": "alice"}}
                                }
                            },
                            "legacy": {
                                "created_at": "Tue Sep 08 14:25:30 +0000 2026",
                                "full_text": f"post {post_id}",
                            },
                        }
                    }
                }
            },
        }
    ]
    if cursor is not None:
        entries.append(
            {"entryId": "cursor-bottom-1", "content": {"value": cursor}}
        )
    timeline = {"instructions": [{"type": "TimelineAddEntries", "entries": entries}]}
    return {"data": {"user": {"result": {"timeline_v2": {"timeline": timeline}}}}}


class CollectorUnitTests(unittest.TestCase):

    def test_builds_posts_and_replies_url(self):
        """Check that the same handle selects the expected account tab.

        An optional @ must not appear in either URL.
        """
        self.assertEqual("https://x.com/NASA/with_replies", build_target_url("@NASA"))
        self.assertEqual("https://x.com/NASA", build_target_url("@NASA", exclude_replies=True))

    def test_extracts_supported_operation_only(self):
        """Check that account collection does not accept search responses.

        The operation of the requested account tab remains recognized.
        """
        self.assertEqual(
            "UserTweetsAndReplies",
            operation_from_url("https://x.com/i/api/graphql/hash/UserTweetsAndReplies"),
        )
        self.assertIsNone(operation_from_url("https://x.com/i/api/graphql/hash/HomeTimeline"))
        self.assertIsNone(operation_from_url("https://x.com/i/api/graphql/hash/SearchTimeline"))


    def test_tracker_requires_explicit_missing_cursor_for_exhaustion(self):
        tracker = PaginationTracker()
        self.assertIsNone(tracker.observe({"1"}, "NEXT", True))
        self.assertEqual("cursor_exhausted", tracker.observe({"2"}, None, True))

    def test_tracker_marks_three_idle_cycles_incomplete(self):
        tracker = PaginationTracker()
        tracker.observe({"1"}, "NEXT", True)
        self.assertIsNone(tracker.observe(set(), "NEXT", True))
        self.assertIsNone(tracker.observe(set(), "NEXT", True))
        self.assertEqual("stalled", tracker.observe(set(), "NEXT", True))

    def test_three_response_free_end_reaches_stop_as_client_idle(self):
        tracker = PaginationTracker()
        self.assertIsNone(tracker.observe_idle())
        self.assertIsNone(tracker.observe_idle())
        self.assertEqual("client_idle", tracker.observe_idle())

    def test_response_backed_no_progress_remains_stalled(self):
        tracker = PaginationTracker()
        self.assertIsNone(tracker.observe(set(), "NEXT", True))
        self.assertIsNone(tracker.observe_idle())
        self.assertEqual("stalled", tracker.observe_idle())

    def test_new_ids_reset_response_free_client_idle_streak(self):
        tracker = PaginationTracker()
        self.assertIsNone(tracker.observe_idle())
        self.assertIsNone(tracker.observe_idle())
        self.assertIsNone(tracker.observe({"1"}, "NEXT", True))
        self.assertIsNone(tracker.observe_idle())
        self.assertIsNone(tracker.observe_idle())
        self.assertEqual("client_idle", tracker.observe_idle())

    def test_new_ids_clear_response_backed_stall_streak_before_client_idle(self):
        tracker = PaginationTracker()
        self.assertIsNone(tracker.observe(set(), "NEXT-1", True))
        self.assertIsNone(tracker.observe({"1"}, "NEXT-2", True))
        self.assertIsNone(tracker.observe_idle())
        self.assertIsNone(tracker.observe_idle())
        self.assertEqual("client_idle", tracker.observe_idle())

    def test_repeated_cursor_with_new_ids_remains_stalled(self):
        tracker = PaginationTracker()
        self.assertIsNone(tracker.observe({"1"}, "NEXT", True))
        self.assertEqual("stalled", tracker.observe({"2"}, "NEXT", True))

    def test_matching_json_without_timeline_emits_only_a_warning(self):
        """Check that an unrecognized timeline does not emit raw data.

        The browser reader publishes a safe warning rather than the body.
        """
        stream = io.StringIO()
        capture = _TimelineCapture(RecordingSink(stream), "alice", 0)
        capture.handle(
            FakeResponse(
                "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                200,
                {"data": {}},
            )
        )

        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(["warning"], [event["type"] for event in events])
        self.assertEqual("timeline_shape_unrecognized", events[0]["code"])

    def test_non_object_json_emits_only_an_unrecognized_warning(self):
        """Check that scalar or array response bodies are not emitted.

        The caller still receives a warning that the shape is unsupported.
        """
        for payload in ([1, 2], "valid scalar", 7, None):
            with self.subTest(payload=payload):
                stream = io.StringIO()
                capture = _TimelineCapture(RecordingSink(stream), "alice", 0)
                capture.handle(
                    FakeResponse(
                        "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                        200,
                        payload,
                    )
                )
                events = [
                    json.loads(line) for line in stream.getvalue().splitlines()
                ]
                self.assertEqual(["warning"], [event["type"] for event in events])
                self.assertNotIn("body", events[0])
                self.assertEqual("timeline_shape_unrecognized", events[0]["code"])

    def test_parseable_response_emits_one_post_and_suppresses_duplicates(self):
        """Check that repeated account responses publish one typed post.

        The sink should not receive either raw response body.
        """
        stream = io.StringIO()
        capture = _TimelineCapture(RecordingSink(stream), "alice", 0)
        response = FakeResponse(
            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
            200,
            timeline_payload(),
        )

        capture.handle(response)
        capture.handle(response)

        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(["post"], [event["type"] for event in events])
        self.assertEqual("1", events[0]["postId"])

    def test_401_and_403_emit_authentication_failure(self):
        for status in (401, 403):
            with self.subTest(status=status):
                stream = io.StringIO()
                capture = _TimelineCapture(RecordingSink(stream), "alice", 0)
                page = FakePage()

                reason = _perform_page_action(
                    page,
                    capture,
                    lambda: capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            status,
                            {},
                        )
                    ),
                )

                events = [
                    json.loads(line) for line in stream.getvalue().splitlines()
                ]
                self.assertEqual("authentication_failed", reason)
                self.assertEqual(["error"], [event["type"] for event in events])
                self.assertEqual("authentication_failed", events[0]["code"])

    def test_rate_limit_stops_immediately_but_server_errors_are_retried(self):
        """Distinguish X's request to slow down from a transient server error.

        The collector stops on 429 and retries a 503 at most three times.
        """
        cases = ((429, "rate_limited", 0), (503, "server_error", 3))
        for status, expected_code, retries in cases:
            with self.subTest(status=status):
                stream = io.StringIO()
                capture = _TimelineCapture(RecordingSink(stream), "alice", 0)
                page = FakePage()
                action_count = 0

                def action():
                    nonlocal action_count
                    action_count += 1
                    capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            status,
                            {},
                        )
                    )

                reason = _perform_page_action(page, capture, action)
                events = [
                    json.loads(line) for line in stream.getvalue().splitlines()
                ]

                self.assertEqual(expected_code, reason)
                self.assertEqual(1 + retries, action_count)
                self.assertEqual(retries, len([wait for wait in page.waits if wait >= 1000]))
                self.assertEqual(expected_code, events[0]["code"])


    def test_late_login_redirect_overrides_missing_timeline(self):
        stream = io.StringIO()
        capture = _TimelineCapture(RecordingSink(stream), "alice", 0)
        page = FakePage()

        def late_redirect(*_args):
            page.url = "https://x.com/i/flow/login"
            return None

        with patch("collect.crawler._next_action_outcome", side_effect=late_redirect):
            reason = _perform_page_action(page, capture, lambda: None)

        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual("authentication_failed", reason)
        self.assertEqual("authentication_failed", events[0]["code"])

    def test_headed_mode_waits_boundedly_for_manual_challenge_resolution(self):
        stream = io.StringIO()
        capture = _TimelineCapture(RecordingSink(stream), "alice", 0)

        class ResolvingPage(FakePage):
            def __init__(self):
                super().__init__()
                self.url = "https://x.com/account/access"

            def wait_for_timeout(self, milliseconds):
                super().wait_for_timeout(milliseconds)
                self.url = "https://x.com/alice/with_replies"

        page = ResolvingPage()

        def action():
            capture.handle(
                FakeResponse(
                    "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                    200,
                    timeline_payload("1", None),
                )
            )

        reason = _perform_page_action(
            page,
            capture,
            action,
            initial=True,
            timeout_seconds=0.01,
            headed=True,
            manual_wait_seconds=0.01,
        )
        self.assertIsNone(reason)
        self.assertEqual("cursor_exhausted", capture.stop_reason)

        blocked = FakePage()
        blocked.url = "https://x.com/account/access"
        other_capture = _TimelineCapture(RecordingSink(io.StringIO()), "alice", 0)
        self.assertEqual(
            "challenge",
            _perform_page_action(
                blocked,
                other_capture,
                lambda: None,
                headed=True,
                manual_wait_seconds=0,
            ),
        )

    def test_late_headed_challenge_uses_manual_resolution_window(self):
        stream = io.StringIO()
        clock = {"seconds": 0.0}
        capture = _TimelineCapture(RecordingSink(stream), "alice", 0)

        class LateChallengePage(FakePage):
            def wait_for_timeout(self, milliseconds):
                super().wait_for_timeout(milliseconds)
                clock["seconds"] += milliseconds / 1000
                if self.url == "https://x.com/account/access":
                    self.url = "https://x.com/alice/with_replies"
                    capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            200,
                            timeline_payload("1", None),
                        )
                    )

        page = LateChallengePage()
        calls = 0

        def action_outcomes(_page, current_capture, start_index, _timeout):
            nonlocal calls
            calls += 1
            if calls == 1:
                page.url = "https://x.com/account/access"
                return []
            return current_capture.outcomes[start_index:]

        with (
            patch("collect.crawler._next_action_outcome", side_effect=action_outcomes),
            patch("collect.crawler.time.monotonic", side_effect=lambda: clock["seconds"]),
        ):
            reason = _perform_page_action(
                page,
                capture,
                lambda: None,
                initial=True,
                timeout_seconds=0.01,
                headed=True,
                manual_wait_seconds=0.5,
            )

        self.assertIsNone(reason)
        self.assertEqual("cursor_exhausted", capture.stop_reason)
        self.assertGreaterEqual(len(page.waits), 1)


    def test_json_decode_and_normalization_failures_have_distinct_safe_errors(self):
        cases = (
            (ValueError("SECRET RESPONSE BODY"), None, "json_decode_failed"),
            (timeline_payload(), RuntimeError("SECRET PARSER INPUT"), "normalization_failed"),
        )
        for payload, parser_error, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                stream = io.StringIO()
                capture = _TimelineCapture(RecordingSink(stream), "alice", 0)
                page = FakePage()

                def action():
                    capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            200,
                            payload,
                        )
                    )

                parser_patch = (
                    patch("collect.crawler.parse_timeline_payload", side_effect=parser_error)
                    if parser_error is not None
                    else patch("collect.crawler.parse_timeline_payload", wraps=parse_timeline_payload)
                )
                with parser_patch:
                    reason = _perform_page_action(page, capture, action)

                output = stream.getvalue()
                events = [json.loads(line) for line in output.splitlines()]
                self.assertEqual(expected_code, reason)
                self.assertEqual(expected_code, events[-1]["code"])
                self.assertNotIn("SECRET", output)

    def test_tab_filter_rejects_a_response_from_the_other_account_tab(self):
        """Check that account navigation counts only the current tab responses.

        Browser prefetches from the other tab must not add posts or pages.
        """
        cases = (
            ("UserTweets", "UserTweetsAndReplies"),
            ("UserTweetsAndReplies", "UserTweets"),
        )
        for expected, unrelated in cases:
            with self.subTest(expected=expected):
                stream = io.StringIO()
                capture = _TimelineCapture(
                    RecordingSink(stream),
                    "alice",
                    0,
                    expected_operation=expected,
                )
                capture.handle(
                    FakeResponse(
                        f"https://x.com/i/api/graphql/hash/{unrelated}",
                        200,
                        timeline_payload("900", None),
                    )
                )
                self.assertEqual([], stream.getvalue().splitlines())
                self.assertEqual(0, capture.pages)
                self.assertEqual(0, capture.posts)

    def test_action_settles_cursorless_and_cursor_responses_before_exhaustion(self):
        stream = io.StringIO()
        capture = _TimelineCapture(
            RecordingSink(stream), "alice", 0, expected_operation="UserTweetsAndReplies"
        )
        page = FakePage()

        def action():
            capture.handle(
                FakeResponse(
                    "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                    200,
                    timeline_payload("1", None),
                )
            )
            capture.handle(
                FakeResponse(
                    "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                    200,
                    timeline_payload("2", "NEXT"),
                )
            )

        reason = _perform_page_action(
            page, capture, action, initial=True, timeout_seconds=0.01
        )
        self.assertIsNone(reason)
        self.assertIsNone(capture.stop_reason)
        self.assertEqual(2, capture.pages)
        self.assertEqual(2, capture.posts)

    def test_action_settlement_uses_rolling_quiet_period_after_late_activity(self):
        stream = io.StringIO()
        clock = {"seconds": 0.0}
        capture = _TimelineCapture(
            RecordingSink(stream), "alice", 0, expected_operation="UserTweetsAndReplies"
        )

        class RollingPage(FakePage):
            def wait_for_timeout(self, milliseconds):
                super().wait_for_timeout(milliseconds)
                clock["seconds"] += milliseconds / 1000
                if len(self.waits) == 5:
                    capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            200,
                            {"data": {}},
                        )
                    )
                elif len(self.waits) == 9:
                    capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            200,
                            timeline_payload("2", "LATE-CURSOR"),
                        )
                    )

        page = RollingPage()

        def action():
            capture.handle(
                FakeResponse(
                    "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                    200,
                    timeline_payload("1", None),
                )
            )

        with patch("collect.crawler.time.monotonic", side_effect=lambda: clock["seconds"]):
            reason = _perform_page_action(
                page, capture, action, initial=True, timeout_seconds=0.01
            )

        self.assertIsNone(reason)
        self.assertIsNone(capture.stop_reason)
        self.assertEqual(3, capture.pages)
        self.assertEqual(2, capture.posts)

    def test_unrecognized_activity_cannot_extend_action_timeout_forever(self):
        stream = io.StringIO()
        clock = {"seconds": 0.0}
        capture = _TimelineCapture(
            RecordingSink(stream), "alice", 0, expected_operation="UserTweetsAndReplies"
        )

        class NoisyPage(FakePage):
            def wait_for_timeout(self, milliseconds):
                super().wait_for_timeout(milliseconds)
                clock["seconds"] += milliseconds / 1000
                if len(self.waits) <= 10:
                    capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            200,
                            {"data": {}},
                        )
                    )

        page = NoisyPage()
        with patch("collect.crawler.time.monotonic", side_effect=lambda: clock["seconds"]):
            reason = _perform_page_action(
                page,
                capture,
                lambda: None,
                initial=False,
                timeout_seconds=0.5,
            )

        self.assertIsNone(reason)
        self.assertLessEqual(clock["seconds"], 0.6)

    def test_unrecognized_pagination_responses_cannot_be_client_idle(self):
        stream = io.StringIO()
        capture = _TimelineCapture(
            RecordingSink(stream), "alice", 0, expected_operation="UserTweetsAndReplies"
        )
        page = FakePage()
        capture.handle(
            FakeResponse(
                "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                200,
                timeline_payload("1", "NEXT-1"),
            )
        )
        capture.settle_action(list(capture.outcomes))

        reasons = []
        for _ in range(3):
            reasons.append(
                _perform_page_action(
                    page,
                    capture,
                    lambda: capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            200,
                            {"data": {}},
                        )
                    ),
                    initial=False,
                    timeout_seconds=0.01,
                )
            )

        self.assertEqual([None, None, "stalled"], reasons)
        self.assertEqual("stalled", capture.stop_reason)

    def test_ignored_status_pagination_responses_cannot_be_client_idle(self):
        capture = _TimelineCapture(
            RecordingSink(io.StringIO()),
            "alice",
            0,
            expected_operation="UserTweetsAndReplies",
        )
        page = FakePage()

        reasons = []
        for _ in range(3):
            reasons.append(
                _perform_page_action(
                    page,
                    capture,
                    lambda: capture.handle(
                        FakeResponse(
                            "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                            418,
                            {},
                        )
                    ),
                    initial=False,
                    timeout_seconds=0.01,
                )
            )

        self.assertEqual([None, None, "stalled"], reasons)
        self.assertEqual("stalled", capture.stop_reason)

    def test_three_truly_response_free_actions_return_client_idle(self):
        capture = _TimelineCapture(
            RecordingSink(io.StringIO()),
            "alice",
            0,
            expected_operation="UserTweetsAndReplies",
        )
        page = FakePage()

        reasons = [
            _perform_page_action(
                page,
                capture,
                lambda: None,
                initial=False,
                timeout_seconds=0,
            )
            for _ in range(3)
        ]

        self.assertEqual([None, None, "client_idle"], reasons)
        self.assertEqual("client_idle", capture.stop_reason)

    def test_two_response_free_scrolls_do_not_end_collection_before_later_page(self):
        stream = io.StringIO()
        capture = _TimelineCapture(
            RecordingSink(stream), "alice", 0, expected_operation="UserTweetsAndReplies"
        )
        page = FakePage()
        capture.handle(
            FakeResponse(
                "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                200,
                timeline_payload("1", "NEXT-1"),
            )
        )
        self.assertIsNone(
            _perform_page_action(
                page, capture, lambda: None, initial=False, timeout_seconds=0
            )
        )
        self.assertIsNone(
            _perform_page_action(
                page, capture, lambda: None, initial=False, timeout_seconds=0
            )
        )

        def later_page():
            capture.handle(
                FakeResponse(
                    "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                    200,
                    timeline_payload("2", None),
                )
            )

        self.assertIsNone(
            _perform_page_action(
                page, capture, later_page, initial=False, timeout_seconds=0.01
            )
        )
        self.assertEqual("cursor_exhausted", capture.stop_reason)
        self.assertNotIn("timeline_missing", stream.getvalue())

    def test_tall_timeline_scroll_reaches_lazy_load_sentinel(self):
        stream = io.StringIO()
        capture = _TimelineCapture(
            RecordingSink(stream), "alice", 0, expected_operation="UserTweetsAndReplies"
        )
        capture.handle(
            FakeResponse(
                "https://x.com/i/api/graphql/hash/UserTweetsAndReplies",
                200,
                timeline_payload("1", "NEXT-1"),
            )
        )
        capture.settle_action(list(capture.outcomes))

        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 800, "height": 600})
                page.route(
                    "**/UserTweetsAndReplies",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        headers={"Access-Control-Allow-Origin": "*"},
                        body=json.dumps(timeline_payload("2", None)),
                    ),
                )
                page.on("response", capture.handle)
                page.set_content(
                    """
                    <div style="height: 6000px"></div>
                    <div id="sentinel" style="height: 1px"></div>
                    <script>
                    window.sentinelReached = false;
                    new IntersectionObserver((entries) => {
                      if (entries.some((entry) => entry.isIntersecting)) {
                        window.sentinelReached = true;
                        fetch("https://x.com/i/api/graphql/hash/UserTweetsAndReplies");
                      }
                    }).observe(document.getElementById("sentinel"));
                    </script>
                    """
                )
                self.assertFalse(page.evaluate("window.sentinelReached"))

                reason = _perform_page_action(
                    page,
                    capture,
                    lambda: _scroll_timeline(page, 0),
                    initial=False,
                    timeout_seconds=2,
                )
                geometry = page.evaluate(
                    """() => {
                      const root = document.scrollingElement || document.documentElement;
                      return [root.scrollTop, root.clientHeight, root.scrollHeight];
                    }"""
                )
            finally:
                browser.close()

        self.assertIsNone(reason)
        self.assertGreaterEqual(geometry[0] + geometry[1], geometry[2])
        self.assertEqual(2, capture.posts)
        self.assertEqual(2, capture.pages)
        self.assertEqual("cursor_exhausted", capture.stop_reason)

    def test_timeline_end_scroll_waits_for_configured_delay(self):
        page = FakePage()
        page.evaluate = lambda _expression: None

        _scroll_timeline(page, 1.5)

        self.assertEqual([1500], page.waits)

    def test_parser_diagnostics_emit_safe_warning_events(self):
        """Check that the parser warning precedes the item without a raw event.

        The warning names only the safe item ID and a fixed diagnostic.
        """
        payload = timeline_payload("777", "NEXT")
        parsed = parse_timeline_payload(payload, archive_user="alice")
        with patch("collect.crawler.parse_timeline_payload") as parser:
            parser.return_value = ParsedTimeline(
                parsed.posts,
                parsed.bottom_cursor,
                parsed.timeline_found,
                (
                    ParserDiagnostic(
                        "media_variant_missing",
                        "No downloadable supported media variant was exposed",
                        "777",
                    ),
                ),
            )
            stream = io.StringIO()
            capture = _TimelineCapture(
                RecordingSink(stream), "alice", 0, expected_operation="UserTweetsAndReplies"
            )
            capture.handle(
                FakeResponse(
                    "https://x.com/i/api/graphql/hash/UserTweetsAndReplies", 200, payload
                )
            )
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(["warning", "post"], [event["type"] for event in events])
        self.assertEqual("777", events[0]["postId"])
        self.assertEqual({"type", "code", "message", "postId"}, set(events[0]))


if __name__ == "__main__":
    unittest.main()
