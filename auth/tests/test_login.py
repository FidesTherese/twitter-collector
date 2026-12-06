import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from auth.login import (
    LOGIN_URL,
    build_arg_parser,
    create_state_partial,
    export_profile_state,
    find_chrome_executable,
    remove_file,
    remove_profile_directory,
    run,
    temporary_profile_directory,
    unmanaged_chrome_process,
)


class FakeProcess:
    def __init__(self, return_code=0, events=None):
        self.return_code = return_code
        self.events = events if events is not None else []
        self.running = True
        self.terminated = False
        self.killed = False

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        self.running = False
        return self.return_code

    def poll(self):
        return None if self.running else self.return_code

    def terminate(self):
        self.terminated = True
        self.running = False

    def kill(self):
        self.killed = True
        self.running = False


class InterruptingProcess(FakeProcess):
    def __init__(self):
        super().__init__()
        self.wait_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.wait_calls == 1:
            raise KeyboardInterrupt()
        return super().wait(timeout)


class UnstoppableProcess(FakeProcess):
    def wait(self, timeout=None):
        if timeout is None:
            raise KeyboardInterrupt()
        raise OSError("wait-secret")

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True
        raise OSError("terminate-secret")

    def kill(self):
        self.killed = True
        raise OSError("kill-secret")


class BrowserLifecycleTests(unittest.TestCase):
    def test_find_chrome_uses_path_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            chrome = Path(directory) / "chrome.exe"
            chrome.write_bytes(b"")
            with patch("auth.login.shutil.which", return_value=str(chrome)):
                self.assertEqual(chrome, find_chrome_executable())

    def test_find_chrome_uses_standard_windows_location(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chrome = root / "Google" / "Chrome" / "Application" / "chrome.exe"
            chrome.parent.mkdir(parents=True)
            chrome.write_bytes(b"")
            with (
                patch("auth.login.shutil.which", return_value=None),
                patch.dict(
                    "auth.login.os.environ",
                    {"LOCALAPPDATA": str(root)},
                    clear=True,
                ),
            ):
                self.assertEqual(chrome, find_chrome_executable())

    def test_temporary_profile_is_private_and_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / "auth" / ".private"
            with patch("auth.login.PRIVATE_RUNTIME_DIR", private):
                with temporary_profile_directory() as profile:
                    self.assertEqual(private, profile.parent)
                    self.assertTrue(profile.name.startswith("login-profile-"))
                    self.assertTrue(profile.is_dir())
                self.assertFalse(profile.exists())

    def test_unmanaged_command_contains_no_automation_surface(self):
        process = FakeProcess()
        chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
        profile = Path("C:/private/login-profile-random")
        with patch("auth.login.subprocess.Popen", return_value=process) as popen:
            with unmanaged_chrome_process(chrome, profile) as returned:
                self.assertIs(process, returned)
                process.wait()

        command = popen.call_args.args[0]
        self.assertEqual(
            [
                str(chrome),
                f"--user-data-dir={profile.resolve()}",
                "--new-window",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-mode",
                LOGIN_URL,
            ],
            command,
        )
        self.assertEqual(subprocess.DEVNULL, popen.call_args.kwargs["stdout"])
        self.assertEqual(subprocess.DEVNULL, popen.call_args.kwargs["stderr"])

    def test_unmanaged_context_stops_only_its_process_on_interrupt(self):
        process = FakeProcess()
        chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
        profile = Path("C:/private/login-profile-random")
        with (
            patch("auth.login.subprocess.Popen", return_value=process),
            self.assertRaises(KeyboardInterrupt),
        ):
            with unmanaged_chrome_process(chrome, profile):
                raise KeyboardInterrupt()
        self.assertTrue(process.terminated)
        self.assertFalse(process.killed)

    def test_profile_cleanup_retries_a_transient_windows_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / "private"
            profile = private / "login-profile-random"
            profile.mkdir(parents=True)
            with (
                patch("auth.login.PRIVATE_RUNTIME_DIR", private),
                patch(
                    "auth.login.shutil.rmtree",
                    side_effect=[PermissionError("locked"), None],
                ) as rmtree,
                patch("auth.login.time.sleep") as sleep,
                patch("auth.login._remove_empty_runtime_directories"),
            ):
                self.assertTrue(
                    remove_profile_directory(profile, attempts=2, delay=0.01)
                )
            self.assertEqual(2, rmtree.call_count)
            sleep.assert_called_once_with(0.01)

    def test_profile_cleanup_rejects_non_profile_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / "auth" / ".private"
            sibling = private / "operator-data"
            sibling.mkdir(parents=True)
            sentinel = sibling / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")

            with patch("auth.login.PRIVATE_RUNTIME_DIR", private):
                self.assertFalse(remove_profile_directory(sibling))

            self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))

    def test_profile_cleanup_rejects_prefixed_path_outside_private_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / "auth" / ".private"
            outside = root / "login-profile-outside"
            outside.mkdir()
            sentinel = outside / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")

            with patch("auth.login.PRIVATE_RUNTIME_DIR", private):
                self.assertFalse(remove_profile_directory(outside))

            self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))

    def test_profile_cleanup_rejects_in_root_symlink_to_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / "auth" / ".private"
            target = private / "login-profile-target"
            link = private / "login-profile-link"
            target.mkdir(parents=True)
            sentinel = target / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")
            try:
                link.symlink_to(target, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"directory symlinks unavailable: {type(error).__name__}")

            with patch("auth.login.PRIVATE_RUNTIME_DIR", private):
                self.assertFalse(remove_profile_directory(link))

            self.assertTrue(link.is_symlink())
            self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))

    def test_partial_cleanup_reports_exhausted_retries(self):
        path = Path("C:/private/state.part")
        with (
            patch("auth.login.Path.unlink", side_effect=PermissionError("locked")),
            patch("auth.login.time.sleep"),
        ):
            self.assertFalse(remove_file(path, attempts=2, delay=0))


class FakePersistentContext:
    def __init__(
        self,
        cookies,
        events=None,
        write_error=None,
        close_error=None,
        state=None,
    ):
        self._cookies = cookies
        self.events = events if events is not None else []
        self.write_error = write_error
        self.close_error = close_error
        self.state = (
            state
            if state is not None
            else {
                "cookies": [
                    {**cookie, "domain": cookie.get("domain", ".x.com")}
                    for cookie in cookies
                ],
                "origins": [],
            }
        )

    def cookies(self, url):
        self.events.append(("cookies", url))
        return self._cookies

    def storage_state(self, *, path=None):
        self.events.append(("storage_state", path))
        if path is not None:
            Path(path).write_text(json.dumps(self.state), encoding="utf-8")
        if self.write_error is not None:
            raise self.write_error
        return self.state

    def close(self):
        self.events.append(("close", None))
        if self.close_error is not None:
            raise self.close_error


class FakePersistentPlaywright:
    def __init__(self, context, events=None, launch_error=None):
        self.chromium = self
        self.context = context
        self.events = events if events is not None else []
        self.launch_error = launch_error
        self.launch_kwargs = None

    def __enter__(self):
        self.events.append(("playwright_enter", None))
        return self

    def __exit__(self, *_args):
        self.events.append(("playwright_exit", None))

    def launch_persistent_context(self, **kwargs):
        self.launch_kwargs = kwargs
        self.events.append(("persistent_launch", None))
        if self.launch_error is not None:
            raise self.launch_error
        return self.context


class OfflineExportTests(unittest.TestCase):
    def test_export_uses_same_profile_offline_without_navigation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            events = []
            context = FakePersistentContext(
                [{"name": "auth_token", "value": "secret"}], events
            )
            manager = FakePersistentPlaywright(context, events)

            with patch("auth.login.sync_playwright", return_value=manager):
                self.assertTrue(export_profile_state(profile, partial))

            self.assertEqual(
                {
                    "user_data_dir": str(profile.resolve()),
                    "channel": "chrome",
                    "headless": True,
                    "offline": True,
                },
                manager.launch_kwargs,
            )
            self.assertEqual(
                [
                    ("playwright_enter", None),
                    ("persistent_launch", None),
                    ("cookies", "https://x.com/home"),
                    ("storage_state", None),
                    ("close", None),
                    ("playwright_exit", None),
                ],
                events,
            )
            self.assertTrue(partial.exists())

    def test_missing_auth_closes_context_without_serializing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            events = []
            manager = FakePersistentPlaywright(
                FakePersistentContext([{"name": "ct0", "value": "secret"}], events),
                events,
            )

            with patch("auth.login.sync_playwright", return_value=manager):
                self.assertFalse(export_profile_state(profile, partial))

            self.assertNotIn("storage_state", [event[0] for event in events])
            self.assertIn(("close", None), events)

    def test_empty_auth_token_closes_context_without_serializing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            events = []
            manager = FakePersistentPlaywright(
                FakePersistentContext(
                    [{"name": "auth_token", "value": ""}], events
                ),
                events,
            )

            with patch("auth.login.sync_playwright", return_value=manager):
                self.assertFalse(export_profile_state(profile, partial))

            self.assertNotIn("storage_state", [event[0] for event in events])
            self.assertIn(("close", None), events)

    def test_export_failure_closes_context_and_preserves_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            events = []
            manager = FakePersistentPlaywright(
                FakePersistentContext(
                    [{"name": "auth_token", "value": "secret"}],
                    events,
                    RuntimeError("cookie-value-secret"),
                ),
                events,
            )

            with (
                patch("auth.login.sync_playwright", return_value=manager),
                self.assertRaisesRegex(RuntimeError, "cookie-value-secret"),
            ):
                export_profile_state(profile, partial)
            self.assertIn(("close", None), events)

    def test_locked_profile_open_failure_exits_playwright(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            events = []
            manager = FakePersistentPlaywright(
                FakePersistentContext([], events),
                events,
                RuntimeError("locked-profile-secret"),
            )
            with (
                patch("auth.login.sync_playwright", return_value=manager),
                self.assertRaisesRegex(RuntimeError, "locked-profile-secret"),
            ):
                export_profile_state(profile, partial)
            self.assertEqual(
                [
                    ("playwright_enter", None),
                    ("persistent_launch", None),
                    ("playwright_exit", None),
                ],
                events,
            )

    def test_context_close_failure_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            events = []
            manager = FakePersistentPlaywright(
                FakePersistentContext(
                    [{"name": "auth_token", "value": "secret"}],
                    events,
                    close_error=RuntimeError("close-secret"),
                ),
                events,
            )
            with (
                patch("auth.login.sync_playwright", return_value=manager),
                self.assertRaisesRegex(RuntimeError, "close-secret"),
            ):
                export_profile_state(profile, partial)
            self.assertIn(("close", None), events)

    def test_export_requests_owner_only_partial_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            context = FakePersistentContext(
                [{"name": "auth_token", "value": "secret"}]
            )
            manager = FakePersistentPlaywright(context)
            with (
                patch("auth.login.sync_playwright", return_value=manager),
                patch("auth.login.os.chmod") as chmod,
            ):
                self.assertTrue(export_profile_state(profile, partial))
            chmod.assert_called_once_with(partial, stat.S_IRUSR | stat.S_IWUSR)

    def test_export_keeps_only_x_and_twitter_browser_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            state = {
                "cookies": [
                    {"name": "auth_token", "value": "synthetic", "domain": ".x.com"},
                    {"name": "ct0", "value": "synthetic", "domain": "x.com"},
                    {"name": "legacy", "value": "synthetic", "domain": ".twitter.com"},
                    {"name": "third_party", "value": "synthetic", "domain": ".example.com"},
                    {"name": "lookalike", "value": "synthetic", "domain": "x.com.example"},
                    {"name": "slashes", "value": "synthetic", "domain": "unrelated/..x.com"},
                    {"name": "bad_label", "value": "synthetic", "domain": "-bad.x.com"},
                    {"name": "two_dots", "value": "synthetic", "domain": "..x.com"},
                    {"name": "unicode", "value": "synthetic", "domain": "ß.x.com"},
                ],
                "origins": [
                    {"origin": "https://x.com", "localStorage": [{"name": "x", "value": "1"}]},
                    {
                        "origin": "https://mobile.twitter.com",
                        "localStorage": [{"name": "twitter", "value": "1"}],
                    },
                    {"origin": "http://x.com", "localStorage": [{"name": "http", "value": "1"}]},
                    {
                        "origin": "https://x.com.example",
                        "localStorage": [{"name": "lookalike", "value": "1"}],
                    },
                    {
                        "origin": "https://x.com/not-an-origin",
                        "localStorage": [{"name": "path", "value": "1"}],
                    },
                    {
                        "origin": "https://x.com:invalid-port",
                        "localStorage": [{"name": "port", "value": "1"}],
                    },
                    {
                        "origin": "https://x.com:443",
                        "localStorage": [{"name": "default-port", "value": "1"}],
                    },
                    {
                        "origin": "https://x.com/",
                        "localStorage": [{"name": "slash", "value": "1"}],
                    },
                    {
                        "origin": "https://unrelated.example\\.x.com",
                        "localStorage": [{"name": "backslash", "value": "1"}],
                    },
                    {
                        "origin": "https://%78.com",
                        "localStorage": [{"name": "percent", "value": "1"}],
                    },
                    {
                        "origin": "https://.x.com",
                        "localStorage": [{"name": "leading-dot", "value": "1"}],
                    },
                    {
                        "origin": "https://..x.com",
                        "localStorage": [{"name": "two-leading-dots", "value": "1"}],
                    },
                    {
                        "origin": "https://accounts.example.com",
                        "localStorage": [{"name": "third-party", "value": "1"}],
                    },
                ],
            }
            manager = FakePersistentPlaywright(
                FakePersistentContext(
                    [{"name": "auth_token", "value": "synthetic"}], state=state
                )
            )

            with patch("auth.login.sync_playwright", return_value=manager):
                self.assertTrue(export_profile_state(profile, partial))

            exported = json.loads(partial.read_text(encoding="utf-8"))
            self.assertEqual(
                ["auth_token", "ct0", "legacy"],
                [cookie["name"] for cookie in exported["cookies"]],
            )
            self.assertEqual(
                ["https://x.com", "https://mobile.twitter.com"],
                [origin["origin"] for origin in exported["origins"]],
            )

    def test_export_rejects_snapshot_that_lost_auth_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            partial = create_state_partial(root / "state.json")
            manager = FakePersistentPlaywright(
                FakePersistentContext(
                    [{"name": "auth_token", "value": "synthetic"}],
                    state={
                        "cookies": [
                            {"name": "ct0", "value": "synthetic", "domain": ".x.com"}
                        ],
                        "origins": [],
                    },
                )
            )

            with patch("auth.login.sync_playwright", return_value=manager):
                self.assertFalse(export_profile_state(profile, partial))

            self.assertEqual(b"", partial.read_bytes())


class LoginArgumentTests(unittest.TestCase):
    def test_default_state_path_is_sensitive_local_file(self):
        """Check where the login helper saves the default session.

        The session belongs under auth rather than the shell directory.
        """
        args = build_arg_parser().parse_args([])
        expected = Path(__file__).resolve().parents[1] / "storage-state.json"
        self.assertEqual(str(expected), args.save_state)

    def test_custom_state_path_is_preserved(self):
        args = build_arg_parser().parse_args(
            ["--save-state", "private/session.json"]
        )
        self.assertEqual("private/session.json", args.save_state)

    def test_removed_input_state_option_is_rejected(self):
        stderr = io.StringIO()
        with (
            patch("auth.login.sys.stderr", stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            build_arg_parser().parse_args(
                ["--storage-state", "private-old-state.json"]
            )
        self.assertEqual(2, raised.exception.code)
        self.assertEqual(
            "<<< Invalid login-helper arguments.\n", stderr.getvalue()
        )
        self.assertNotIn("private-old-state", stderr.getvalue())


class LoginTransactionTests(unittest.TestCase):
    def make_args(self, path):
        return build_arg_parser().parse_args(["--save-state", str(path)])

    def test_wait_export_cleanup_publish_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            profile = root / "profile"
            profile.mkdir()
            partial = root / ".state.part"
            partial.write_text("new-state", encoding="utf-8")
            events = []
            process = FakeProcess(events=events)

            def profile_context():
                @contextmanager
                def manager():
                    try:
                        yield profile
                    finally:
                        events.append(("profile_cleanup", None))

                return manager()

            def process_context(_chrome, _profile):
                @contextmanager
                def manager():
                    yield process

                return manager()

            def export(_profile, _partial):
                events.append(("export", None))
                return True

            def replace(_partial, _destination):
                events.append(("publish", None))

            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory", side_effect=profile_context),
                patch("auth.login.unmanaged_chrome_process", side_effect=process_context),
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", side_effect=export),
                patch("auth.login.os.replace", side_effect=replace),
                patch("auth.login.sys.stderr", io.StringIO()),
            ):
                self.assertEqual(0, run(self.make_args(destination)))

            self.assertEqual(
                [
                    ("wait", None),
                    ("export", None),
                    ("profile_cleanup", None),
                    ("publish", None),
                ],
                events,
            )

    def test_missing_auth_removes_partial_and_preserves_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            destination.write_bytes(b"existing")
            partial = root / ".state.part"
            partial.write_bytes(b"")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", return_value=False),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                self.assertEqual(1, run(self.make_args(destination)))
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertFalse(partial.exists())
            self.assertIn("Authentication was not detected", stderr.getvalue())

    def test_profile_cleanup_failure_prevents_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "private-state-name.json"
            destination.write_bytes(b"existing")
            partial = root / ".state.part"
            partial.write_bytes(b"cookie-value-secret")
            stderr = io.StringIO()

            def failed_profile_context():
                from auth.login import ProfileCleanupError

                @contextmanager
                def manager():
                    yield root / "profile"
                    raise ProfileCleanupError("secret profile path")

                return manager()

            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory", side_effect=failed_profile_context),
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", return_value=True),
                patch("auth.login.os.replace") as replace,
                patch("auth.login.sys.stderr", stderr),
            ):
                processes.return_value.__enter__.return_value = FakeProcess()
                self.assertEqual(1, run(self.make_args(destination)))
            replace.assert_not_called()
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertFalse(partial.exists())
            visible = stderr.getvalue()
            self.assertIn("auth/.private", visible)
            for secret in (
                str(destination),
                "private-state-name",
                "cookie-value-secret",
                "secret profile path",
                "Traceback",
            ):
                self.assertNotIn(secret, visible)

    def test_keyboard_interrupt_stops_before_export_and_returns_130(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            stderr = io.StringIO()
            process = InterruptingProcess()
            private = root / "auth" / ".private"
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.PRIVATE_RUNTIME_DIR", private),
                patch("auth.login.subprocess.Popen", return_value=process),
                patch("auth.login.export_profile_state") as export,
                patch("auth.login.sys.stderr", stderr),
            ):
                self.assertEqual(130, run(self.make_args(destination)))
            export.assert_not_called()
            self.assertTrue(process.terminated)
            self.assertFalse(process.killed)
            self.assertFalse(private.exists())
            self.assertFalse(destination.exists())
            self.assertIn("Login was interrupted", stderr.getvalue())

    def test_publication_interrupt_removes_sensitive_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            destination.write_bytes(b"existing")
            partial = root / ".state.part"
            partial.write_bytes(b"sensitive-partial")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", return_value=True),
                patch("auth.login.os.replace", side_effect=KeyboardInterrupt),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                status = run(self.make_args(destination))
            self.assertEqual(130, status)
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertFalse(partial.exists())
            self.assertIn("Login was interrupted; state was not saved", stderr.getvalue())

    def test_system_exit_during_export_removes_sensitive_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            partial = root / ".state.part"
            partial.write_bytes(b"sensitive-partial")
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", side_effect=SystemExit(7)),
                patch("auth.login.sys.stderr", io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                run(self.make_args(destination))
            self.assertFalse(partial.exists())

    def test_system_exit_reports_failed_final_partial_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            partial = root / ".state.part"
            partial.write_bytes(b"sensitive-partial")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", side_effect=SystemExit(7)),
                patch("auth.login.remove_file", return_value=False) as remove,
                patch("auth.login.sys.stderr", stderr),
                self.assertRaises(SystemExit),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                run(self.make_args(destination))
            remove.assert_called_with(partial)
            self.assertIn(
                "Temporary authentication data could not be removed",
                stderr.getvalue(),
            )

    def test_diagnostic_write_failure_cannot_skip_partial_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            partial = root / ".state.part"
            partial.write_bytes(b"sensitive-partial")
            stderr = Mock()

            def fail_after_prompts(_message):
                if stderr.write.call_count >= 3:
                    raise OSError("stderr closed")

            stderr.write.side_effect = fail_after_prompts
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", return_value=False),
                patch("auth.login.sys.stderr", stderr),
                self.assertRaises(OSError),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                run(self.make_args(destination))
            self.assertFalse(partial.exists())

    def test_export_failure_is_redacted_and_preserves_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "private-state-name.json"
            destination.write_bytes(b"existing")
            partial = root / ".state.part"
            partial.write_bytes(b"cookie-value-secret")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch(
                    "auth.login.export_profile_state",
                    side_effect=RuntimeError("cookie-value-secret"),
                ),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                self.assertEqual(1, run(self.make_args(destination)))
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertFalse(partial.exists())
            for secret in (
                str(destination),
                "private-state-name",
                "cookie-value-secret",
                "Traceback",
            ):
                self.assertNotIn(secret, stderr.getvalue())

    def test_chrome_not_found_is_fixed_and_preserves_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "private-state-name.json"
            destination.write_bytes(b"existing")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=None),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.sys.stderr", stderr),
            ):
                self.assertEqual(1, run(self.make_args(destination)))
            profiles.assert_not_called()
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertEqual(
                ">>> Security: the saved state grants access to your X session. "
                "Keep it local and never share or commit it.\n"
                "<<< Installed Google Chrome could not be found; "
                "no output was written.\n",
                stderr.getvalue(),
            )
            self.assertNotIn(str(destination), stderr.getvalue())

    def test_process_start_failure_is_fixed_and_preserves_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "private-state-name.json"
            destination.write_bytes(b"existing")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch(
                    "auth.login.unmanaged_chrome_process",
                    side_effect=OSError("cookie-value-secret"),
                ),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                self.assertEqual(1, run(self.make_args(destination)))
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertIn("Google Chrome could not be started", stderr.getvalue())
            self.assertNotIn("cookie-value-secret", stderr.getvalue())
            self.assertNotIn(str(destination), stderr.getvalue())

    def test_unconfirmed_owned_process_shutdown_is_fixed_and_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "private-state-name.json"
            destination.write_bytes(b"existing")
            stderr = io.StringIO()
            process = UnstoppableProcess()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.subprocess.Popen", return_value=process),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "login-profile-test"
                self.assertEqual(1, run(self.make_args(destination)))
            self.assertTrue(process.terminated)
            self.assertTrue(process.killed)
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertIn("Google Chrome could not be stopped", stderr.getvalue())
            for secret in (
                "wait-secret",
                "terminate-secret",
                "kill-secret",
                "private-state-name",
            ):
                self.assertNotIn(secret, stderr.getvalue())

    def test_nonzero_chrome_exit_preserves_destination_without_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            destination.write_bytes(b"existing")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial") as create_partial,
                patch("auth.login.export_profile_state") as export,
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess(return_code=9)
                self.assertEqual(1, run(self.make_args(destination)))
            create_partial.assert_not_called()
            export.assert_not_called()
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertIn("closed unexpectedly", stderr.getvalue())

    def test_partial_cleanup_exhaustion_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            destination.write_bytes(b"existing")
            partial = root / ".state.part"
            partial.write_bytes(b"sensitive-partial")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", return_value=False),
                patch("auth.login.remove_file", return_value=False),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                self.assertEqual(1, run(self.make_args(destination)))
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertTrue(partial.exists())
            self.assertIn("Authentication was not detected", stderr.getvalue())
            self.assertIn("save-state directory", stderr.getvalue())
            self.assertNotIn("sensitive-partial", stderr.getvalue())

    def test_atomic_publication_failure_removes_partial_and_preserves_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "private-state-name.json"
            destination.write_bytes(b"existing")
            partial = root / ".state.part"
            partial.write_bytes(b"cookie-value-secret")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", return_value=True),
                patch(
                    "auth.login.os.replace",
                    side_effect=OSError("private-state-name cookie-value-secret"),
                ),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                self.assertEqual(1, run(self.make_args(destination)))
            self.assertEqual(b"existing", destination.read_bytes())
            self.assertFalse(partial.exists())
            self.assertIn("Storage state could not be saved", stderr.getvalue())
            self.assertNotIn("private-state-name", stderr.getvalue())
            self.assertNotIn("cookie-value-secret", stderr.getvalue())

    @unittest.skipUnless(os.name == "nt", "Windows ACL guidance is Windows-only")
    def test_success_publishes_state_and_prints_windows_acl_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "state.json"
            partial = root / ".state.part"
            partial.write_bytes(b"new-state")
            stderr = io.StringIO()
            with (
                patch("auth.login.find_chrome_executable", return_value=Path("chrome.exe")),
                patch("auth.login.temporary_profile_directory") as profiles,
                patch("auth.login.unmanaged_chrome_process") as processes,
                patch("auth.login.create_state_partial", return_value=partial),
                patch("auth.login.export_profile_state", return_value=True),
                patch("auth.login.sys.stderr", stderr),
            ):
                profiles.return_value.__enter__.return_value = root / "profile"
                processes.return_value.__enter__.return_value = FakeProcess()
                self.assertEqual(0, run(self.make_args(destination)))
            self.assertEqual(b"new-state", destination.read_bytes())
            self.assertFalse(partial.exists())
            self.assertIn("Storage state saved", stderr.getvalue())
            self.assertIn("file ACLs remain inherited", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
