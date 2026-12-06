"""Verify the archive command with real files and scripted browser responses."""

import io
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, closing, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError


PROJECT = Path(__file__).resolve().parents[2]
PHOTO = {
    "type": "photo",
    "media_url_https": "https://pbs.twimg.com/media/one?format=png",
}
VIDEO = {
    "type": "video",
    "video_info": {
        "variants": [
            {
                "content_type": "video/mp4",
                "bitrate": 256,
                "url": "https://video.twimg.com/one.mp4",
            },
        ]
    },
}


def make_entry(
    item_id: int,
    *,
    author: str = "Alice",
    reply_to: str | None = None,
    media: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    """Build a timeline entry with a fully readable tweet result.

    The fixture gives the parser the author and timestamp X normally supplies.

    Args:
        item_id: Positive X status ID.
        author: X handle from the author record.
        reply_to: Target handle, or None for an original post.
        media: Ordered media objects, each with a type string. Photos use a
            media_url_https string; videos use a video_info object with a
            variants list of content_type, URL, and optional integer bitrate.

    Returns:
        A timeline entry with entryId and content.itemContent.tweet_results.result.
        The result supplies rest_id, the author at core.user_results.result,
        and legacy text, time, reply target, and optional media.
    """
    legacy = {
        "created_at": "Tue Sep 08 14:25:30 +0200 2026",
        "full_text": f"Text {item_id}",
    }
    if reply_to:
        legacy.update(in_reply_to_screen_name=reply_to, in_reply_to_status_id_str="9")
    if media:
        legacy["extended_entities"] = {"media": list(media)}
    result = {
        "__typename": "Tweet",
        "rest_id": str(item_id),
        "legacy": legacy,
        "core": {"user_results": {"result": {"core": {"screen_name": author}}}},
    }
    return {
        "entryId": f"tweet-{item_id}",
        "content": {"itemContent": {"tweet_results": {"result": result}}},
    }


def make_timeline(
    *entries: dict[str, object], cursor: str | None = None, current: bool = False
) -> dict[str, object]:
    """Wrap timeline entries in a response as received from the account tab.

    The fixture includes a bottom cursor only when another page is available.

    Args:
        *entries: Ordered tweet objects with entryId and content from make_entry.
        cursor: Opaque bottom cursor string, or None on the last page.
        current: Use the timeline envelope observed in the current X tabs.

    Returns:
        A data.user.result object containing timeline or timeline_v2. Inside
        it, timeline.instructions holds a TimelineAddEntries object and entries.
    """
    items = list(entries)
    if cursor:
        items.append({"entryId": "cursor-bottom-1", "content": {"value": cursor}})
    timeline = {"instructions": [{"type": "TimelineAddEntries", "entries": items}]}
    key = "timeline" if current else "timeline_v2"
    return {"data": {"user": {"result": {key: {"timeline": timeline}}}}}


class ScriptedPage:
    """Deliver example X responses without opening a browser or using credentials.

    The page delivers one response per action and advances a simulated clock
    while the real crawler waits for additional responses.

    Args:
        pages: Ordered timeline payloads; each is shaped like make_timeline.
        operation: Timeline operation the browser exposes for this tab.
        status: HTTP status for the navigation response.
    """

    def __init__(
        self, pages: tuple[dict[str, object], ...], operation: str, status: int = 200
    ):
        """Set up a browser page that advances through the supplied responses.

        The fake keeps only the response listener and its current URL and time.

        Args:
            pages: Ordered X timeline payloads, each from make_timeline.
            operation: Name of the timeline operation to expose.
            status: HTTP status that the navigation will return.
        """
        self.pages = iter(pages)
        self.operation = operation
        self.status = status
        self.url = "about:blank"
        self.clock = 0.0

    def on(self, event, callback):
        """Register the crawler's listener for browser responses.

        The fake keeps the listener so it can deliver responses synchronously.

        Args:
            event: Event name; the crawler uses response.
            callback: Callable receiving a response with url, status, and json().
        """
        self.listener = callback

    def goto(self, url, *, wait_until, timeout):
        """Open the requested X tab and expose its first timeline response.

        The fake records the URL and reports the configured navigation status.

        Args:
            url: Requested browser page URL.
            wait_until: Navigation lifecycle condition, ignored by the fake.
            timeout: Navigation timeout in milliseconds, ignored by the fake.

        Returns:
            A navigation response object with the integer status attribute.
        """
        self.url = url
        self.send_response()
        return SimpleNamespace(status=self.status)

    def evaluate(self, expression):
        """Expose the next response when the crawler scrolls the page.

        This fake does not execute JavaScript; it just delivers the result.

        Args:
            expression: Browser scroll expression, ignored by the fake.
        """
        self.send_response()

    def wait_for_timeout(self, milliseconds):
        """Advance the simulated time without slowing the tests.

        The crawler still makes its normal timeout decisions against this clock.

        Args:
            milliseconds: Requested delay in milliseconds.
        """
        self.clock += milliseconds / 1000

    def close(self):
        """Close the fake page at the end of a timeline pass.

        The fake owns no browser and therefore has nothing to release.
        """

    def send_response(self):
        """Send the next response, or leave the page idle if none remains.

        The frame uses the supplied X operation and the original test payload.
        """
        body = next(self.pages, None)
        if body is not None:
            self.listener(
                SimpleNamespace(
                    url=f"https://x.com/i/api/graphql/hash/{self.operation}",
                    status=200,
                    json=lambda: body,
                )
            )


class AccountArchiveTests(unittest.TestCase):
    """Check Python CLI behavior, table contents, and attachment files.

    The tests substitute only the browser and HTTP responses. SQLite and all
    file operations run on a fresh temporary directory.
    """

    def setUp(self):
        """Provide an isolated local directory and a fake state filename.

        The Playwright test double returns a test cookie; no real login is used.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.account_dir = self.root / "data" / "Alice"
        self.state_path = self.root / "auth" / "storage-state.json"
        self.state_path.parent.mkdir()
        self.state_path.write_text("{}", encoding="utf-8")

    def invoke_collect(
        self,
        page: ScriptedPage,
        *args: str,
        open_media=None,
        post_page: ScriptedPage | None = None,
    ) -> tuple[int, str]:
        """Run the real command and capture its output without network access.

        Playwright calls the real response listener through the scripted page.

        Args:
            page: Browser fixture with a fixed sequence of timeline responses.
            *args: Ordered CLI arguments after the account handle.
            open_media: Optional test callable taking URL and timeout and
                returning a readable HTTP response context manager.
            post_page: Optional second tab, defaulting to a valid empty Posts page.

        Returns:
            A pair of the integer exit code and combined stdout and stderr text.
        """
        from collect.cli import main

        def reject_media(*args, **kwargs):
            """Fail the test if it forgot to supply a media response.

            The fake prevents a test from sending a real network request.

            Args:
                *args: Positional request arguments, which are not used.
                **kwargs: Request options, which are not used.

            Raises:
                AssertionError: Whenever a media file would have been fetched.
            """
            raise AssertionError("unexpected media request")

        opened = []
        tabs = iter((page, post_page or ScriptedPage((make_timeline(),), "UserTweets")))

        def open_page():
            """Return the next scripted page and let its clock drive the waits.

            The test browser opens the pages in the requested order.

            Returns:
                The next ScriptedPage for the new timeline tab.
            """
            opened.append(next(tabs))
            return opened[-1]

        context = SimpleNamespace(
            cookies=lambda _url: [{"name": "auth_token", "value": "fixture"}],
            new_page=open_page,
            close=lambda: None,
        )
        browser = SimpleNamespace(
            new_context=lambda **kwargs: context, close=lambda: None
        )
        playwright = SimpleNamespace(
            chromium=SimpleNamespace(launch=lambda **kwargs: browser)
        )
        stream = io.StringIO()
        with (
            chdir(self.root),
            redirect_stdout(stream),
            redirect_stderr(stream),
            patch(
                "playwright.sync_api.sync_playwright",
                return_value=nullcontext(playwright),
            ),
            patch("collect.cli.DATA_ROOT", self.root / "data"),
            patch("collect.cli.DEFAULT_STATE_PATH", self.state_path),
            patch("collect.crawler.time", SimpleNamespace(monotonic=lambda: opened[-1].clock)),
            patch(
                "collect.archive_media.build_opener",
                return_value=SimpleNamespace(open=open_media or reject_media),
            ),
        ):
            result = main(["@Alice", *args])
        return result, stream.getvalue()

    def test_empty_archive_uses_account_data_directory(self):
        """Check that even an empty archive uses the per-account disk layout.

        A verified empty timeline should save the database and prepare the
        attachments directory without leaving archive files at the root.
        """
        page = ScriptedPage((make_timeline(),), "UserTweetsAndReplies")
        code, output = self.invoke_collect(page)
        self.assertEqual(code, 0, output)
        archive = self.root / "data/Alice"
        self.assertTrue((archive / "Alice.db").is_file())
        self.assertTrue((archive / "attachments").is_dir())
        self.assertFalse((self.root / "Alice.db").exists())

    def test_missing_session_does_not_create_account_data(self):
        """Check that startup fails before creating a new account directory.

        A missing state file should point the operator at the new login command.
        """
        self.state_path.unlink()
        code, output = self.invoke_collect(ScriptedPage((), "UserTweetsAndReplies"))
        self.assertEqual(code, 2, output)
        self.assertIn("python -m auth", output)
        self.assertFalse((self.root / "data").exists())

    def test_default_session_path_uses_auth_directory(self):
        """Check that the collector finds the state where the login helper writes it.

        The default path is independent of the shell's working directory.
        """
        from collect.cli import build_parser

        with chdir(self.root):
            state = build_parser().parse_args(["Alice"]).storage_state
        self.assertEqual(state, PROJECT / "auth" / "storage-state.json")

    def test_module_help(self):
        """Check that Python can find the command and describe its options.

        This smoke test runs the user-facing module rather than importing it.
        """
        run = subprocess.run(
            [sys.executable, "-m", "collect", "--help"],
            cwd=PROJECT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("--max-post", run.stdout)
        self.assertIn("-exclude-replies", run.stdout)

    def test_archives_multiple_pages_and_saves_media_for_both_tables(self):
        """Check the exact table shapes, joined media paths, and repeated runs.

        A duplicate and another author's thread context must not become rows.
        """
        first = make_timeline(make_entry(21, media=(PHOTO, VIDEO)), cursor="NEXT")
        last = make_timeline(
            make_entry(21),
            make_entry(22, reply_to="Bob", media=(PHOTO,)),
            make_entry(23, author="Bob"),
            make_entry(24),
        )
        media_requests = []

        def serve_media(url: str, *, timeout: int):
            """Return fixed bytes in a response matching the requested media type.

            The stub supplies the HTTP fields that the downloader validates.

            Args:
                url: The media URL supplied by the timeline response.
                timeout: Socket timeout in seconds.

            Returns:
                A readable context manager with status 200 and header strings.
            """
            media_requests.append(url)
            body = io.BytesIO(b"video bytes" if ".mp4" in url else b"png bytes")
            body.status = 200
            body.headers = {
                "Content-Type": "video/mp4" if ".mp4" in url else "image/png"
            }
            return body

        for _ in range(2):
            page = ScriptedPage((first, last), "UserTweetsAndReplies")
            code, output = self.invoke_collect(page, open_media=serve_media)
            self.assertEqual(code, 0, output)
            self.assertEqual(page.url, "https://x.com/Alice/with_replies")
            self.assertIn("cursor_exhausted", output)
        self.assertEqual(
            media_requests,
            [
                "https://pbs.twimg.com/media/one?format=png&name=orig",
                "https://video.twimg.com/one.mp4",
                "https://pbs.twimg.com/media/one?format=png&name=orig",
            ],
        )
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(
                db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"
                ).fetchall(),
                [("posts",), ("replies",)],
            )
            self.assertEqual(
                [c[1] for c in db.execute("PRAGMA table_info(posts)")],
                [
                    "user_name",
                    "post_content",
                    "published_at",
                    "is_attached",
                    "attachment",
                ],
            )
            self.assertEqual(
                [c[1] for c in db.execute("PRAGMA table_info(replies)")],
                [
                    "author_name",
                    "reply_to",
                    "replied_at",
                    "is_attached",
                    "attachment",
                    "reply_content",
                ],
            )
            self.assertEqual(
                db.execute("SELECT rowid, * FROM posts ORDER BY rowid").fetchall(),
                [
                    (
                        21,
                        "Alice",
                        "Text 21",
                        "2026-09-08T12:25:30Z",
                        1,
                        "attachments/21",
                    ),
                    (24, "Alice", "Text 24", "2026-09-08T12:25:30Z", 0, None),
                ],
            )
            self.assertEqual(
                db.execute("SELECT rowid, * FROM replies").fetchall(),
                [
                    (
                        22,
                        "Alice",
                        "Bob",
                        "2026-09-08T12:25:30Z",
                        1,
                        "attachments/22",
                        "Text 22",
                    ),
                ],
            )
        for item_id, pattern, contents in (
            (21, "01-*.png", b"png bytes"),
            (21, "02-*.mp4", b"video bytes"),
            (22, "01-*.png", b"png bytes"),
        ):
            files = list((self.account_dir / f"attachments/{item_id}").glob(pattern))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_bytes(), contents)

    def test_rerun_adds_reply_text_to_an_existing_archive(self):
        """Check that an older archive gains text without losing rows or media.

        A reply X does not expose again must keep its metadata and NULL text.
        An empty later response must not erase text the archive already saved.
        """
        path = self.account_dir / "Alice.db"
        media_file = self.account_dir / "attachments/201/original.png"
        media_file.parent.mkdir(parents=True)
        media_file.write_bytes(b"old attachment")
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA application_id = 1480675907;
                CREATE TABLE posts (
                    user_name TEXT NOT NULL, post_content TEXT NOT NULL,
                    published_at TEXT NOT NULL, is_attached INTEGER NOT NULL,
                    attachment TEXT
                );
                CREATE TABLE replies (
                    author_name TEXT NOT NULL, reply_to TEXT NOT NULL,
                    replied_at TEXT NOT NULL, is_attached INTEGER NOT NULL,
                    attachment TEXT
                );
                INSERT INTO posts (rowid, user_name, post_content, published_at, is_attached)
                VALUES (200, 'Alice', 'keep this post', '2026-09-08T12:25:30Z', 0);
                INSERT INTO replies (rowid, author_name, reply_to, replied_at, is_attached, attachment)
                VALUES (201, 'Alice', 'Bob', '2026-09-08T12:25:30Z', 1, 'attachments/201'),
                       (202, 'Alice', 'Carol', '2026-09-07T08:00:00Z', 0, NULL);
            """)
        text = "A full reply…\n返信 🌸"
        reply = make_entry(201, reply_to="Bob")
        result = reply["content"]["itemContent"]["tweet_results"]["result"]
        result["note_tweet"] = {"note_tweet_results": {"result": {"text": text}}}
        empty = make_entry(201, reply_to="Bob")
        empty["content"]["itemContent"]["tweet_results"]["result"]["legacy"][
            "full_text"
        ] = ""
        for entry in (reply, empty):
            page = ScriptedPage(
                (make_timeline(entry, current=True),), "UserRepliesTimeline"
            )
            code, output = self.invoke_collect(page)
            self.assertEqual(code, 0, output)

        self.assertEqual(media_file.read_bytes(), b"old attachment")
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(
                db.execute("SELECT rowid, post_content FROM posts").fetchall(),
                [(200, "keep this post")],
            )
            self.assertEqual(
                db.execute("SELECT rowid, * FROM replies ORDER BY rowid").fetchall(),
                [
                    (
                        201,
                        "Alice",
                        "Bob",
                        "2026-09-08T12:25:30Z",
                        1,
                        "attachments/201",
                        text,
                    ),
                    (202, "Alice", "Carol", "2026-09-07T08:00:00Z", 0, None, None),
                ],
            )

    def test_reads_current_posts_and_replies_tabs_with_one_cap(self):
        """Check the two current operations and the shared item budget.

        X now returns replies and originals separately in a new envelope.
        """
        reply_page = ScriptedPage(
            (make_timeline(make_entry(25, reply_to="Bob"), current=True),),
            "UserRepliesTimeline",
        )
        post_page = ScriptedPage(
            (make_timeline(make_entry(26), make_entry(27), current=True),),
            "UserOriginalsTimeline",
        )
        code, output = self.invoke_collect(
            reply_page, "--max-post", "2", post_page=post_page
        )
        self.assertEqual(code, 0, output)
        self.assertEqual(post_page.url, "https://x.com/Alice")
        self.assertIn("max_items", output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT rowid FROM posts").fetchall(), [(26,)])
            self.assertEqual(
                db.execute("SELECT rowid FROM replies").fetchall(), [(25,)]
            )

    def test_reply_filter_runs_before_the_item_cap(self):
        """Check the posts-only tab and both spellings of the exclusion flag.

        Three advancing pages containing only filtered replies must not stop
        paging or consume the cap before an original post arrives.
        """
        pages = tuple(
            make_timeline(make_entry(i, reply_to="Bob"), cursor=f"next-{i}")
            for i in (31, 32, 33)
        )
        pages += (make_timeline(make_entry(34), make_entry(35)),)
        for option in ("-exclude-replies", "--exclude-replies"):
            page = ScriptedPage(pages, "UserTweets")
            code, output = self.invoke_collect(page, option, "--max-post", "1")
            self.assertEqual(code, 0, output)
            self.assertEqual(page.url, "https://x.com/Alice")
            self.assertIn("max_items", output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT rowid FROM posts").fetchall(), [(34,)])
            self.assertEqual(db.execute("SELECT rowid FROM replies").fetchall(), [])

    def test_item_cap_includes_replies_by_default(self):
        """Check that replies count toward the shared limit when included.

        Two eligible items arrive together; only the first one is accepted.
        """
        page = ScriptedPage(
            (make_timeline(make_entry(41, reply_to="Bob"), make_entry(42)),),
            "UserTweetsAndReplies",
        )
        code, output = self.invoke_collect(page, "--max-post", "1")
        self.assertEqual(code, 0, output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT rowid FROM posts").fetchall(), [])
            self.assertEqual(
                db.execute("SELECT rowid FROM replies").fetchall(), [(41,)]
            )

    def test_idle_browser_reports_incomplete_and_keeps_committed_rows(self):
        """Check that a cursor without follow-up responses is not exhaustion.

        The first page is valid and remains readable after the nonzero exit.
        """
        page = ScriptedPage(
            (make_timeline(make_entry(51), cursor="NEXT"),), "UserTweetsAndReplies"
        )
        code, output = self.invoke_collect(page)
        self.assertNotEqual(code, 0, output)
        self.assertIn("client_idle", output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT rowid FROM posts").fetchall(), [(51,)])

    def test_rejected_navigation_does_not_create_an_empty_archive(self):
        """Check that a forbidden X page is reported as a live access failure.

        A failed page request supplies no evidence that the profile is empty.
        """
        code, output = self.invoke_collect(
            ScriptedPage((), "UserTweetsAndReplies", status=403)
        )
        self.assertNotEqual(code, 0, output)
        self.assertIn("403", output)
        self.assertFalse((self.account_dir / "Alice.db").exists())

    def test_confirmed_empty_timeline_creates_both_tables(self):
        """Check that a valid empty result is different from an access error.

        The empty archive must still provide both tables for downstream queries.
        """
        code, output = self.invoke_collect(
            ScriptedPage((make_timeline(),), "UserTweetsAndReplies")
        )
        self.assertEqual(code, 0, output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT * FROM posts").fetchall(), [])
            self.assertEqual(db.execute("SELECT * FROM replies").fetchall(), [])

    def test_missing_attachments_preserve_rows_and_do_not_publish_bad_files(self):
        """Check that declared media stays flagged even with no saved path.

        The server fails the first request with 429. The command must not
        request the remaining video, and the third item has no usable variant.
        """
        requests = []

        def reject_media(url, *, timeout):
            """Simulate a media rate limit without an actual HTTP request.

            The fake records attempts so the test can verify no follow-up fetch.

            Args:
                url: URL that the downloader attempted to fetch.
                timeout: Socket timeout in seconds.

            Raises:
                HTTPError: Always, with an HTTP 429 response.
            """
            requests.append(url)
            raise HTTPError(url, 429, "Too Many Requests", {}, None)

        page = ScriptedPage(
            (
                make_timeline(
                    make_entry(61, media=(PHOTO, VIDEO)),
                    make_entry(62, media=({"type": "video"},)),
                ),
            ),
            "UserTweetsAndReplies",
        )
        code, output = self.invoke_collect(page, open_media=reject_media)
        self.assertNotEqual(code, 0, output)
        self.assertEqual(len(requests), 1)
        self.assertIn("missing attachments: 3", output.lower())
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(
                db.execute(
                    "SELECT rowid, is_attached, attachment FROM posts"
                ).fetchall(),
                [(61, 1, None), (62, 1, None)],
            )
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_truncated_download_does_not_publish_a_file(self):
        """Check that success headers cannot disguise a partial media transfer.

        The downloader writes into a temporary file, then verifies the size.
        """
        body = io.BytesIO(b"tiny")
        body.status = 200
        body.headers = {"Content-Type": "image/png", "Content-Length": "16"}
        page = ScriptedPage(
            (make_timeline(make_entry(71, media=(PHOTO,))),), "UserTweetsAndReplies"
        )
        code, output = self.invoke_collect(page, open_media=lambda url, timeout: body)
        self.assertNotEqual(code, 0, output)
        self.assertEqual(list((self.account_dir / "attachments").rglob("*.*")), [])

    def test_unapproved_media_url_is_never_requested(self):
        """Check that untrusted response data cannot redirect media off the CDN.

        The test sends an off-site photo URL and does not provide an HTTP stub.
        """
        page = ScriptedPage(
            (
                make_timeline(
                    make_entry(
                        81,
                        media=(
                            {
                                "type": "photo",
                                "media_url_https": "https://other.example/one.png",
                            },
                        ),
                    )
                ),
            ),
            "UserTweetsAndReplies",
        )
        code, output = self.invoke_collect(page)
        self.assertNotEqual(code, 0, output)
        self.assertIn("missing attachments: 1", output.lower())

    def test_existing_unrelated_database_is_not_changed(self):
        """Check that a same-name database does not get overwritten or adopted.

        The database contains a user table without the archive application ID.
        """
        path = self.account_dir / "Alice.db"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE other (note TEXT)")
            db.execute("INSERT INTO other VALUES ('keep')")
        before = path.read_bytes()
        page = ScriptedPage((make_timeline(make_entry(91)),), "UserTweetsAndReplies")
        code, output = self.invoke_collect(page)
        self.assertNotEqual(code, 0, output)
        self.assertIn("already exists", output)
        self.assertEqual(path.read_bytes(), before)

    def test_empty_run_rejects_marked_database_missing_a_table(self):
        """Check that the marker is not enough to accept a damaged schema.

        An empty timeline still requires both of the requested tables.
        """
        self.account_dir.mkdir(parents=True)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db, db:
            db.execute("PRAGMA application_id = 1480675907")  # 0x58415243, XARC
        page = ScriptedPage((make_timeline(),), "UserTweetsAndReplies")
        code, output = self.invoke_collect(page)
        self.assertNotEqual(code, 0, output)
        self.assertIn("schema", output)

    def test_unrecognized_page_does_not_confirm_the_end(self):
        """Check that failed interpretation is distinct from cursor exhaustion.

        An unknown page or malformed bottom cursor after a valid first page
        must leave the archive incomplete without removing the accepted row.
        """
        bad_instruction_pages = (
            [{"type": "NewPageShape", "unrecognized": []}],
            [
                {
                    "type": "TimelineAddEntries",
                    "entries": [
                        {
                            "entryId": "cursor-bottom-2",
                            "content": {"cursorType": "Bottom"},
                        },
                    ],
                }
            ],
        )
        for instructions in bad_instruction_pages:
            with self.subTest(instruction=instructions[0]["type"]):
                first = make_timeline(make_entry(101), cursor="NEXT")
                last = {
                    "data": {
                        "user": {
                            "result": {
                                "timeline_v2": {
                                    "timeline": {"instructions": instructions}
                                }
                            }
                        }
                    }
                }
                page = ScriptedPage((first, last), "UserTweetsAndReplies")
                code, output = self.invoke_collect(page)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("cursor_exhausted", output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT rowid FROM posts").fetchall(), [(101,)])

    def test_incomplete_reply_never_saves_its_text_and_can_be_corrected(self):
        """Check that a parent user ID alone prevents classifying a reply as a post.

        When an existing row is later confirmed as a reply, its old post row
        cannot remain alongside the new reply metadata.
        """
        incomplete = make_entry(102)
        incomplete["content"]["itemContent"]["tweet_results"]["result"]["legacy"][
            "in_reply_to_user_id_str"
        ] = "11"
        page = ScriptedPage((make_timeline(incomplete),), "UserTweetsAndReplies")
        code, output = self.invoke_collect(page)
        self.assertNotEqual(code, 0, output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM posts").fetchone(), (0,))
        for item in (make_entry(102), make_entry(102, reply_to="Bob")):
            code, output = self.invoke_collect(
                ScriptedPage((make_timeline(item),), "UserTweetsAndReplies")
            )
            self.assertEqual(code, 0, output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM posts").fetchone(), (0,))
            self.assertEqual(
                db.execute("SELECT rowid, reply_to FROM replies").fetchall(),
                [(102, "Bob")],
            )

    def test_tweet_without_an_id_is_unreadable_not_unavailable(self):
        """Check that malformed tweets cannot produce a false clean result.

        The incomplete item has no ID, but the valid sibling should be saved.
        """
        bad = make_entry(103)
        del bad["content"]["itemContent"]["tweet_results"]["result"]["rest_id"]
        page = ScriptedPage(
            (make_timeline(bad, make_entry(104)),), "UserTweetsAndReplies"
        )
        code, output = self.invoke_collect(page)
        self.assertNotEqual(code, 0, output)
        self.assertIn("1 unreadable, 0 marked unavailable", output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT rowid FROM posts").fetchall(), [(104,)])

    def test_rerun_repairs_missing_photo_without_reusing_the_wrong_file(self):
        """Check that a missing first photo does not rename the second photo.

        The rerun supplies the first photo and finds the already saved second.
        """
        second_photo = {
            "type": "photo",
            "media_url_https": "https://pbs.twimg.com/media/two?format=png",
        }
        requests = []

        def serve_photo(url, *, timeout):
            """Return different file bodies for the two example photo URLs.

            Both responses claim a PNG so the test checks the saved identity.

            Args:
                url: Requested absolute photo URL, containing one or two.
                timeout: Socket timeout in seconds.

            Returns:
                Readable fake response with an HTTP 200 and image/png header.
            """
            requests.append(url)
            body = io.BytesIO(b"second" if "/two?" in url else b"first")
            body.status = 200
            body.headers = {"Content-Type": "image/png"}
            return body

        partial = make_entry(105, media=({"type": "photo"}, second_photo))
        code, output = self.invoke_collect(
            ScriptedPage((make_timeline(partial),), "UserTweetsAndReplies"),
            open_media=serve_photo,
        )
        self.assertNotEqual(code, 0, output)
        full = make_entry(105, media=(PHOTO, second_photo))
        # Some X responses include photos in entities, not extended_entities.
        legacy = full["content"]["itemContent"]["tweet_results"]["result"]["legacy"]
        legacy["entities"] = legacy.pop("extended_entities")
        code, output = self.invoke_collect(
            ScriptedPage((make_timeline(full),), "UserTweetsAndReplies"),
            open_media=serve_photo,
        )
        self.assertEqual(code, 0, output)
        self.assertEqual(len(requests), 2)
        media = sorted((self.account_dir / "attachments/105").glob("*.png"))
        self.assertEqual([path.read_bytes() for path in media], [b"first", b"second"])

    def test_login_redirect_overrides_a_valid_terminal_page(self):
        """Check that a last-minute login redirect is not clean exhaustion.

        The parsed row remains available, but the run is marked incomplete.
        """
        page = ScriptedPage((make_timeline(make_entry(106)),), "UserTweetsAndReplies")
        advance = page.wait_for_timeout

        def redirect(milliseconds):
            """Move to login during the browser's response settlement.

            The earlier response is still valid and remains available to save.

            Args:
                milliseconds: Wait duration for the scripted browser clock.
            """
            advance(milliseconds)
            page.url = "https://x.com/i/flow/login"

        with patch.object(page, "wait_for_timeout", side_effect=redirect):
            code, output = self.invoke_collect(page)
        self.assertNotEqual(code, 0, output)
        self.assertIn("authentication_failed", output)
        with closing(sqlite3.connect(self.account_dir / "Alice.db")) as db:
            self.assertEqual(db.execute("SELECT rowid FROM posts").fetchall(), [(106,)])
