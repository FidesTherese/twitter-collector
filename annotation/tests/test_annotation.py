"""Exercise annotation using real SQLite databases and on-disk JSON files."""

import hashlib
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from annotation.src import repository
from annotation.src.bridge import AnnotationBridge
from annotation.src.errors import AnnotationError
from annotation.src.repository import ProjectRepository
from annotation.src.service import AnnotationService
from annotation.src.storage import RuntimePaths, writer_lock


def make_database(
    path,
    posts=(
        "  同じ 🐈\nhttps://example.org <b>tag</b>  ",
        None,
        "  \t",
        "  同じ 🐈\nhttps://example.org <b>tag</b>  ",
    ),
    replies=("Reply",),
):
    """Write a small archive with distinct raw indices, defaults, and extra fields.

    SQLite assigns increasing rowids in insertion order; source time and flags
    also let the tests distinguish otherwise identical posts.

    Args:
        path (Path): Destination file in the test directory.
        posts (tuple[str | None, ...]): Ordered post text, including null or blank text.
        replies (tuple[str | None, ...]): Ordered reply text, including null or blank text.
    """
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript("""
            CREATE TABLE posts(post_content TEXT, published_at TEXT, is_attached INTEGER, extra TEXT);
            CREATE TABLE replies(reply_content TEXT, replied_at TEXT, author_name TEXT);
        """)
        connection.executemany(
            "INSERT INTO posts VALUES (?, ?, 1, NULL)",
            ((text, f" time {i} ") for i, text in enumerate(posts)),
        )
        connection.executemany(
            "INSERT INTO replies VALUES (?, 'reply time', 'account')",
            ((text,) for text in replies),
        )


def context(state):
    """Copy the active revision and cursor into a bridge request for that record.

    The bridge accepts a null index for an empty active dataset.

    Args:
        state (dict): Workspace state with project_id (str), revision (int),
            active_dataset ('posts' or 'replies'), and nullable record with index (int).

    Returns:
        (dict) Required project_id, revision, dataset, and nullable index fields.
    """
    return {
        "project_id": state["project_id"],
        "revision": state["revision"],
        "dataset": state["active_dataset"],
        "index": state["record"]["index"] if state["record"] else None,
    }


class AnnotationTests(unittest.TestCase):
    """Check decisions, artifact ownership, and recovery across bridge calls.

    Each test gets a disposable runtime root and source that never touches the
    real archive unless explicitly opening the sample in read-only mode.
    """

    def setUp(self):
        """Create a separate runtime root and source for one test.

        The source filename includes URI characters and a Unicode letter.
        """
        temp = self.enterContext(
            tempfile.TemporaryDirectory(
                prefix=".test-", dir=Path(__file__).resolve().parents[1]
            )
        )
        self.root = Path(temp)
        self.database = self.root / "Éxample #100%.db"
        self.paths = RuntimePaths(self.root)
        self.enterContext(writer_lock(self.paths))
        self.api = self.new_bridge()

    def new_bridge(self):
        """Build a bridge with fresh memory to simulate starting the app again.

        It uses the same files and the test's existing writer lock.

        Returns:
            (AnnotationBridge) An independent service with no project open.
        """
        return AnnotationBridge(AnnotationService(ProjectRepository(self.paths)))

    def assert_error(self, result, code):
        """Require a consistent error envelope rather than a thrown exception.

        The test checks the code and the presence of a usable explanation.

        Args:
            result (dict): Result with ok (bool) and, on error, error with code,
                message (both str), and retryable (bool).
            code (str): Expected stable error code.
        """
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], code)
        self.assertTrue(result["error"]["message"])
        self.assertIs(type(result["error"]["retryable"]), bool)

    def create_project(self, labels=(" good ", "悪い", "__proto__"), dataset="posts"):
        """Extract the current database and start a new project through the bridge.

        The database must already exist; repeat calls may reuse the snapshots.

        Args:
            labels (tuple[str, ...]): Nonempty, ordered and unique labels after trimming.
            dataset (str): Initial dataset, either posts or replies.

        Returns:
            (dict) Workspace state from GUI-13 with labels, both progress objects,
            the active record or null, and the persisted revision.
        """
        extraction = self.api.extract_database(str(self.database), False)["data"]
        return self.api.create_project(extraction["token"], list(labels), dataset)[
            "data"
        ]

    def metadata_path(self, project_id):
        """Locate the authoritative JSON file for an existing project.

        The path is relative to the test runtime, independent of the source.

        Args:
            project_id (str): UUID assigned by the bridge.

        Returns:
            (Path) The session's project.json path, which is not opened here.
        """
        return self.root / "data" / "sessions" / project_id / "project.json"

    def test_extraction_retains_fields_order_duplicates_and_source_bytes(self):
        """Confirm that the read-only extractor keeps raw text, ordering and nulls.

        The output retains the extra column and never introduces a rowid column.
        """
        make_database(self.database)
        original = self.database.read_bytes()
        view = self.api.inspect_database(str(self.database))["data"]
        self.assertEqual(
            view,
            {
                "account_name": "Éxample #100%",
                "path": str(self.database.resolve()),
                "counts": {"posts": 4, "replies": 1},
            },
        )
        state = self.create_project()
        path = self.root / "data/extraction/extracted_posts_Éxample #100%.json"
        rows = json.loads(path.read_bytes())
        self.assertEqual(
            rows[0],
            {
                "post_content": "  同じ 🐈\nhttps://example.org <b>tag</b>  ",
                "published_at": " time 0 ",
                "is_attached": 1,
                "extra": None,
            },
        )
        self.assertIsNone(rows[1]["post_content"])
        self.assertEqual(rows[3]["post_content"], rows[0]["post_content"])
        self.assertIn("🐈".encode(), path.read_bytes())
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(state["progress"]["posts"]["invalid"], 2)
        self.assertEqual(state["record"]["index"], 0)

    def test_workspace_response_matches_the_shared_frontend_fixture(self):
        """Keep the exact snake_case response compatible with the Vue renderer.

        Only the generated project ID and fixture-specific source path vary.
        """
        make_database(self.database, posts=())
        self.create_project(labels=("Good",), dataset="replies")
        expected = json.loads(
            Path(__file__).with_name("bridge-workspace.json").read_bytes()
        )
        response = self.api.get_state()
        response["data"]["project_id"] = expected["data"]["project_id"]
        response["data"]["source_db"] = expected["data"]["source_db"]
        self.assertEqual(response, expected)

    def test_sample_archive_counts_and_null_replies(self):
        """Check the supplied archive when it is available without writing into it.

        The temporary runtime contains all writes, including the two snapshots.
        """
        sample = (
            Path(__file__).resolve().parents[2]
            / "data/SnowfairySerina/SnowfairySerina.db"
        )
        if not sample.is_file():
            self.skipTest("Local sample archive is not present")
        before = hashlib.sha256(sample.read_bytes()).digest()
        self.database = sample
        state = self.create_project(dataset="replies")
        self.assertEqual(state["progress"]["posts"]["total"], 926)
        self.assertEqual(state["progress"]["replies"]["total"], 1202)
        rows = json.loads(
            (
                self.root / "data/extraction/extracted_replies_SnowfairySerina.json"
            ).read_bytes()
        )
        self.assertEqual(sum(row["reply_content"] is None for row in rows), 3)
        self.assertEqual(
            set(rows[0]),
            {
                "author_name",
                "reply_to",
                "replied_at",
                "is_attached",
                "attachment",
                "reply_content",
            },
        )
        self.assertGreaterEqual(state["progress"]["replies"]["invalid"], 3)
        self.assertEqual(hashlib.sha256(sample.read_bytes()).digest(), before)

    def test_rejects_invalid_sources_without_creating_artifacts(self):
        """Reject invalid paths, databases, schemas, row ordering and values.

        An extra column with a BLOB must fail even though exports omit it.
        """
        self.assert_error(self.api.inspect_database(str(self.database)), "INVALID_PATH")
        self.assert_error(self.api.inspect_database(str(self.root)), "INVALID_PATH")
        garbage = self.root / "garbage.db"
        garbage.write_bytes(b"not SQLite")
        self.assert_error(self.api.inspect_database(str(garbage)), "INVALID_DATABASE")
        cases = {
            "missing-table": (
                "CREATE TABLE posts(post_content, published_at)",
                "SCHEMA_MISMATCH",
            ),
            "missing-field": (
                "CREATE TABLE posts(text, published_at); CREATE TABLE replies(reply_content, replied_at)",
                "SCHEMA_MISMATCH",
            ),
            "rowless": (
                "CREATE TABLE posts(post_content PRIMARY KEY, published_at) WITHOUT ROWID; CREATE TABLE replies(reply_content, replied_at)",
                "SCHEMA_MISMATCH",
            ),
            "shadowed": (
                "CREATE TABLE posts(rowid INTEGER PRIMARY KEY DESC, post_content, published_at); CREATE TABLE replies(reply_content, replied_at)",
                "SCHEMA_MISMATCH",
            ),
            "view": (
                "CREATE VIEW posts AS SELECT 't' AS post_content, 's' AS published_at; CREATE TABLE replies(reply_content, replied_at)",
                "SCHEMA_MISMATCH",
            ),
            "blob": (
                "CREATE TABLE posts(post_content, published_at, extra); INSERT INTO posts VALUES ('text', 'date', x'12'); CREATE TABLE replies(reply_content, replied_at)",
                "UNSUPPORTED_VALUE",
            ),
            "timestamp": (
                "CREATE TABLE posts(post_content, published_at); INSERT INTO posts VALUES ('text', 1); CREATE TABLE replies(reply_content, replied_at)",
                "UNSUPPORTED_VALUE",
            ),
            "nonfinite": (
                "CREATE TABLE posts(post_content, published_at, extra); INSERT INTO posts VALUES ('text', 'date', 1e999); CREATE TABLE replies(reply_content, replied_at)",
                "UNSUPPORTED_VALUE",
            ),
            "invalid-text": (
                "CREATE TABLE posts(post_content, published_at); INSERT INTO posts VALUES (CAST(x'FF' AS TEXT), 'date'); CREATE TABLE replies(reply_content, replied_at)",
                "UNSUPPORTED_VALUE",
            ),
        }
        for stem, (sql, code) in cases.items():
            with self.subTest(stem=stem):
                path = self.root / f"{stem}.db"
                with closing(sqlite3.connect(path)) as connection, connection:
                    connection.executescript(sql)
                self.assert_error(self.api.extract_database(str(path), False), code)
        self.assertFalse((self.root / "data/extraction").exists())
        self.assertEqual(self.api.list_projects()["data"], [])

    def test_integer_primary_key_rowid_is_ordered_and_preserved(self):
        """Keep a declared rowid column only when it aliases SQLite's actual ID.

        Insertion order differs from ID order in this fixture.
        """
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript(
                "CREATE TABLE posts(rowid INTEGER PRIMARY KEY, post_content, published_at); INSERT INTO posts VALUES (20, 'later', ''), (3, 'earlier', ''); CREATE TABLE replies(reply_content, replied_at)"
            )
        self.assertEqual(self.create_project()["record"]["text"], "earlier")
        path = self.root / "data/extraction/extracted_posts_Éxample #100%.json"
        self.assertEqual(
            [row["rowid"] for row in json.loads(path.read_bytes())], [3, 20]
        )

    def test_decisions_navigation_undo_and_export_schema(self):
        """Apply decisions by raw index and keep export order independent of label order.

        Skipping an annotated record requires confirmation and remains undoable.
        """
        make_database(self.database)
        state = self.create_project()
        self.assertEqual(state["labels"], ["good", "悪い", "__proto__"])
        self.assert_error(self.api.jump(context(state), 1), "INVALID_INDEX")
        self.assert_error(self.api.jump(context(state), 4), "INVALID_INDEX")
        self.assert_error(self.api.annotate(context(state), ["good"]), "INVALID_LABEL")
        state = self.api.jump(context(state), 3)["data"]
        state = self.api.annotate(context(state), "悪い")["data"]
        self.assertFalse(state["can_next"])
        state = self.api.navigate(context(state), "previous")["data"]
        state = self.api.annotate(context(state), "good")["data"]
        self.assertEqual(
            state["progress"]["posts"]["label_counts"],
            [
                {"label": "good", "count": 1},
                {"label": "悪い", "count": 1},
                {"label": "__proto__", "count": 0},
            ],
        )
        self.assertTrue(state["progress"]["posts"]["review_complete"])
        (posts,) = (self.root / "data/annotated").glob("*_post_*.json")
        self.assertRegex(
            posts.name, r"^annotated_Éxample #100%_post_\d{8}T\d{12}Z\.json$"
        )
        exported = json.loads(posts.read_bytes())
        self.assertEqual(
            [item["published_at"] for item in exported], [" time 0 ", " time 3 "]
        )
        self.assertEqual(
            set(exported[0]), {"post_content", "published_at", "annotation"}
        )
        self.assert_error(self.api.skip(context(state), False), "INVALID_INDEX")
        state = self.api.skip(context(state), True)["data"]
        self.assertEqual(state["progress"]["posts"]["skipped"], 1)
        state = self.api.undo(context(state))["data"]
        self.assertEqual(state["record"]["label"], "悪い")
        state = self.api.clear_annotation(context(state))["data"]
        self.assertEqual(state["record"]["state"], "unreviewed")
        self.assertEqual(state["record"]["index"], 3)
        state = self.api.switch_dataset(context(state), "replies")["data"]
        state = self.api.annotate(context(state), "__proto__")["data"]
        (reply,) = (self.root / "data/annotated").glob("*_replies_*.json")
        self.assertEqual(
            json.loads(reply.read_bytes()),
            [
                {
                    "reply_content": "Reply",
                    "replied_at": "reply time",
                    "annotation": "__proto__",
                }
            ],
        )
        state = self.api.undo(context(state))["data"]
        self.assertTrue(reply.exists())
        self.assertEqual(json.loads(reply.read_bytes()), [])
        self.assertEqual(
            self.api.navigate(context(state), "next")["data"]["revision"],
            state["revision"],
        )

    def test_reopen_restores_cursors_history_and_fixed_exports(self):
        """Restore both dataset sessions from disk without reopening the original DB.

        A missing owned result is repaired without reserving a new filename.
        """
        make_database(self.database, replies=("First", "Second"))
        state = self.create_project()
        state = self.api.annotate(context(state), "good")["data"]
        state = self.api.switch_dataset(context(state), "replies")["data"]
        state = self.api.annotate(context(state), "悪い")["data"]
        project = state["project_id"]
        self.api.close_project(project)
        self.database.unlink()
        (reply,) = (self.root / "data/annotated").glob("*_replies_*.json")
        reply.unlink()
        self.api = self.new_bridge()
        state = self.api.resume_project(project)["data"]
        self.assertEqual(state["active_dataset"], "replies")
        self.assertEqual(state["record"]["index"], 1)
        self.assertTrue(state["can_undo"])
        self.assertTrue(reply.is_file())
        state = self.api.switch_dataset(context(state), "posts")["data"]
        self.assertEqual(state["record"]["index"], 3)
        state = self.api.undo(context(state))["data"]
        self.assertEqual(state["record"]["index"], 0)
        self.assertEqual(state["progress"]["posts"]["annotated"], 0)
        self.assertEqual(len(list((self.root / "data/annotated").iterdir())), 2)

    def test_token_hashes_and_label_validation(self):
        """Reject invalid labels and a token whose snapshot no longer matches.

        Neither failure may create a session.
        """
        make_database(self.database)
        token = self.api.extract_database(str(self.database), False)["data"]["token"]
        for labels in ([], ["\u0085 "], [" x ", "x"], [["x"]], ["\ud800"]):
            self.assert_error(
                self.api.create_project(token, labels, "posts"), "INVALID_LABEL"
            )
        snapshot = self.root / "data/extraction/extracted_posts_Éxample #100%.json"
        snapshot.write_bytes(snapshot.read_bytes() + b" ")
        self.assert_error(
            self.api.create_project(token, ["x"], "posts"), "SNAPSHOT_MISMATCH"
        )
        self.assertEqual(self.api.list_projects()["data"], [])

    def test_protects_skipped_snapshots_then_allows_confirmed_replacement(self):
        """Block even confirmed replacement while a reviewed record is skipped.

        Replacing a completed snapshot makes resume unavailable, not destructive.
        """
        make_database(self.database, posts=("one",), replies=())
        state = self.create_project()
        project = state["project_id"]
        state = self.api.skip(context(state), False)["data"]
        self.assertTrue(state["progress"]["posts"]["review_complete"])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE posts SET post_content = 'different'")
        error = self.api.extract_database(str(self.database), True)
        self.assert_error(error, "EXTRACTION_CONFLICT")
        self.assertFalse(error["error"]["retryable"])
        self.assertIn(project, error["error"]["message"])
        self.api.annotate(context(state), "good")
        self.api.close_project(project)
        error = self.api.extract_database(str(self.database), False)
        self.assert_error(error, "EXTRACTION_CONFLICT")
        self.assertTrue(error["error"]["retryable"])
        self.assertTrue(self.api.extract_database(str(self.database), True)["ok"])
        (summary,) = self.api.list_projects()["data"]
        self.assertEqual(summary["status"], "unavailable")
        self.assert_error(self.api.resume_project(project), "SNAPSHOT_MISMATCH")
        self.assertEqual(len(list((self.root / "data/annotated").iterdir())), 1)

    def test_projects_reuse_identical_snapshots_but_reserve_independent_outputs(self):
        """Create two projects over the same data without sharing decisions or files.

        The first project is unfinished when the second extraction reuses it.
        """
        make_database(self.database)
        first = self.create_project()
        self.api.annotate(context(first), "good")
        self.api.close_project(first["project_id"])
        second = self.create_project(labels=("other",))
        self.assertEqual(second["progress"]["posts"]["annotated"], 0)
        self.api.annotate(context(second), "other")
        exports = list((self.root / "data/annotated").glob("*_post_*.json"))
        self.assertEqual(len(exports), 2)
        self.assertEqual(
            {json.loads(path.read_bytes())[0]["annotation"] for path in exports},
            {"good", "other"},
        )

    def test_empty_sets_and_all_invalid_do_not_open_a_record(self):
        """Keep switching usable when both datasets have no eligible records.

        Empty projects create metadata, but never create a result file.
        """
        make_database(self.database, posts=(None, "\u0085"), replies=())
        state = self.create_project()
        self.assertIsNone(state["record"])
        self.assertTrue(state["progress"]["posts"]["review_complete"])
        self.assert_error(self.api.annotate(context(state), "good"), "INVALID_INDEX")
        state = self.api.switch_dataset(context(state), "replies")["data"]
        self.assertIsNone(state["record"])
        self.assertEqual(state["progress"]["replies"]["total"], 0)
        self.assertTrue(self.api.save_project(state["project_id"])["ok"])
        self.assertFalse((self.root / "data/annotated").exists())

    def test_metadata_commit_failure_keeps_old_state_and_retry_works(self):
        """A failed metadata replace must not publish the export or advance.

        Retrying with the original context commits the decision only once.
        """
        make_database(self.database)
        state = self.create_project()
        with patch.object(repository, "publish", side_effect=OSError("blocked")):
            error = self.api.annotate(context(state), "good")
        self.assert_error(error, "IO_ERROR")
        self.assertTrue(error["error"]["retryable"])
        self.assertEqual(self.api.get_state()["data"], state)
        self.assertFalse(list((self.root / "data/annotated").glob("*.json")))
        self.assertEqual(
            self.api.annotate(context(state), "good")["data"]["record"]["index"], 3
        )

    def test_export_publish_failure_freezes_state_and_is_repairable(self):
        """Keep acknowledged state visible when only the result file failed to save.

        A later Save adopts the committed cursor rather than repeating a label.
        """
        make_database(self.database)
        state = self.create_project()
        real_publish = repository.publish

        def fail_export(staged, target):
            """Fail only the result replacement after the metadata commit.

            Args:
                staged (Path): Temporary file holding the new bytes.
                target (Path): Metadata or export destination.

            Raises:
                OSError: If the target is an annotation result.
            """
            if target.parent.name == "annotated":
                raise OSError("in use")
            real_publish(staged, target)

        with patch.object(repository, "publish", side_effect=fail_export):
            error = self.api.annotate(context(state), "good")
        self.assert_error(error, "RECOVERY_REQUIRED")
        frozen = self.api.get_state()["data"]
        self.assertEqual(frozen["save_status"], "recovery_required")
        self.assertEqual(frozen["record"], state["record"])
        self.assert_error(
            self.api.annotate(context(state), "good"), "RECOVERY_REQUIRED"
        )
        saved = self.api.save_project(state["project_id"])["data"]
        self.assertEqual(saved["record"]["index"], 3)
        self.assertEqual(saved["progress"]["posts"]["annotated"], 1)
        self.assertEqual(saved["revision"], state["revision"] + 1)

    def test_interrupted_extraction_needs_a_fresh_validated_pair(self):
        """Stop an old token from using a pair whose second write and rollback failed.

        Re-extracting with permission replaces the pair and permits creation.
        """
        make_database(self.database)
        token = self.api.extract_database(str(self.database), False)["data"]["token"]
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript(
                "UPDATE posts SET post_content = 'New post'; UPDATE replies SET reply_content = 'New reply';"
            )
        real_publish = repository.publish
        attempts = 0

        def fail_pair(staged, target):
            """Allow only the first replacement; publication and rollback then fail.

            Args:
                staged (Path): Staged source or rollback bytes.
                target (Path): Final snapshot destination.

            Raises:
                OSError: On the second and later publication attempts.
            """
            nonlocal attempts
            attempts += 1
            if attempts > 1:
                raise OSError("locked")
            real_publish(staged, target)

        with patch.object(repository, "publish", side_effect=fail_pair):
            self.assert_error(
                self.api.extract_database(str(self.database), True), "IO_ERROR"
            )
        self.assert_error(
            self.api.create_project(token, ["good"], "posts"), "SNAPSHOT_MISMATCH"
        )
        self.assertEqual(self.api.list_projects()["data"], [])
        state = self.api.extract_database(str(self.database), True)["data"]
        workspace = self.api.create_project(state["token"], ["good"], "replies")["data"]
        self.assertEqual(workspace["record"]["text"], "New reply")

    def test_reopening_after_failed_export_adopts_the_committed_decision(self):
        """Reopen the project without saving or repeating its failed export.

        Only metadata was committed, so the new service must reconstruct the file.
        """
        make_database(self.database)
        state = self.create_project()
        real_publish = repository.publish

        def deny_result(staged, target):
            """Publish project metadata but deny the first result replacement.

            Args:
                staged (Path): Validated temporary metadata or result bytes.
                target (Path): The affected project or result path.

            Raises:
                OSError: If target is beneath the result directory.
            """
            if target.parent.name == "annotated":
                raise OSError("locked")
            real_publish(staged, target)

        with patch.object(repository, "publish", side_effect=deny_result):
            self.assert_error(
                self.api.annotate(context(state), "good"), "RECOVERY_REQUIRED"
            )
        self.api = self.new_bridge()
        restarted = self.api.resume_project(state["project_id"])["data"]
        self.assertEqual(restarted["record"]["index"], 3)
        self.assertEqual(restarted["progress"]["posts"]["annotated"], 1)
        (result,) = (self.root / "data/annotated").glob("*.json")
        self.assertEqual(len(json.loads(result.read_bytes())), 1)

    def test_unowned_reserved_file_is_not_overwritten(self):
        """Refuse to claim an externally occupied result before the first label.

        The failure leaves the original revision and unrelated bytes intact.
        """
        make_database(self.database)
        state = self.create_project()
        meta = json.loads(self.metadata_path(state["project_id"]).read_bytes())
        path = self.root / "data" / meta["datasets"]["posts"]["output_path"]
        path.parent.mkdir()
        path.write_bytes(b"unrelated")
        self.assert_error(self.api.annotate(context(state), "good"), "IO_ERROR")
        self.assertEqual(path.read_bytes(), b"unrelated")
        self.assertEqual(self.api.get_state()["data"], state)

    def test_corrupt_project_remains_visible_and_bad_history_blocks_resume(self):
        """Show, but do not open, a project with impossible undo history.

        A malformed project cannot be mistaken for an empty valid project.
        """
        make_database(self.database)
        state = self.create_project()
        self.api.annotate(context(state), "good")
        self.api.close_project(state["project_id"])
        path = self.metadata_path(state["project_id"])
        metadata = json.loads(path.read_bytes())
        metadata["datasets"]["posts"]["undo_history"][0]["index"] = 1
        path.write_text(json.dumps(metadata), encoding="utf-8")
        (summary,) = self.api.list_projects()["data"]
        self.assertEqual(summary["status"], "unavailable")
        self.assertTrue(summary["reason"])
        self.assert_error(
            self.api.resume_project(state["project_id"]), "INVALID_SESSION"
        )

    def test_simultaneous_requests_cannot_apply_twice(self):
        """Serialize requests with an identical context; reject the stale one.

        The next record remains unreviewed even though both requests label.
        """
        make_database(self.database)
        state = self.create_project()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.api.annotate, context(state), "good")
            second = pool.submit(self.api.annotate, context(state), "悪い")
        results = [first.result(), second.result()]
        (error,) = [result for result in results if not result["ok"]]
        self.assert_error(error, "STALE_REVISION")
        latest = self.api.get_state()["data"]
        self.assertEqual(latest["record"]["index"], 3)
        self.assertEqual(latest["record"]["state"], "unreviewed")

    def test_lock_and_preferences_are_separate_from_projects(self):
        """Reject a second writer and persist the allowed preference values.

        Opening the preferences does not create session state.
        """
        with self.assertRaises(AnnotationError) as locked:
            with writer_lock(self.paths):
                self.fail("The second writer acquired the lock")
        self.assertEqual(locked.exception.code, "APP_LOCKED")
        self.assertEqual(
            self.api.get_preferences()["data"], {"theme": "light", "font_size": 16}
        )
        self.assert_error(self.api.set_preferences("dark", True), "INVALID_SESSION")
        self.assertTrue(self.api.set_preferences("dark", 21)["ok"])
        self.assertEqual(
            self.new_bridge().get_preferences()["data"],
            {"theme": "dark", "font_size": 21},
        )
        self.assertFalse((self.root / "data/sessions").exists())
