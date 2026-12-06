"""Check release paths and missing-runtime diagnostics without opening a window."""

import sys
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from annotation.src import launcher
from annotation.src.storage import RuntimePaths


class WindowsLauncherTests(TestCase):
    """Test the launcher decisions that do not require a native window.

    No Windows registry keys or installed runtimes are changed by the tests.
    """

    def test_frozen_paths_follow_the_executable_and_not_the_working_directory(self):
        """A relocated executable must keep its data next to its own location.

        An arbitrary current working directory cannot change that choice.
        """
        base = Path(__file__).resolve().parent / "portable test"
        with (
            patch.object(sys, "executable", str(base / "TwitterAnnotator.exe")),
            patch.object(sys, "frozen", True, create=True),
        ):
            self.assertEqual(RuntimePaths.locate_runtime().data, base / "data")

    @skipUnless(sys.platform == "win32", "The desktop launcher targets Windows")
    def test_missing_webview2_has_an_actionable_diagnostic(self):
        """Abort startup with an install instruction when Windows has no runtime.

        This simulates an absent runtime via the detector, without altering the OS.
        """
        with (
            patch.object(launcher, "_read_webview_version", return_value=None),
            patch.object(launcher, "_show_startup_error") as show,
        ):
            self.assertEqual(launcher.main(), 1)
        self.assertEqual(show.call_count, 1)
        self.assertIn("Install", show.call_args.args[0])
        self.assertIn("WebView2", show.call_args.args[0])
