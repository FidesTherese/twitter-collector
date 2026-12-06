"""Start the offline WebView2 window with the Python writer lock held."""

from __future__ import annotations

import json
import platform
import re
import struct
import sys
from pathlib import Path
from threading import Timer
from time import monotonic

from .bridge import AnnotationBridge
from .errors import AnnotationError
from .repository import ProjectRepository
from .service import AnnotationService
from .storage import RuntimePaths, file_error, writer_lock

TITLE = "Twitter Annotator"
MIN_WEBVIEW_MAJOR = 122
WEBVIEW_CLIENT = (
    r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
)


def _read_webview_version() -> int | None:
    """Read the newest installed Evergreen WebView2 version's major number.

    Windows can install the runtime per machine or per user. The x64 runtime's
    machine record is in the 32-bit view of the EdgeUpdate registry keys.

    Returns:
        (int | None) Largest valid positive major version, or null if none is registered.
    """
    import winreg

    versions = []
    for hive, view in (
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
        (winreg.HKEY_CURRENT_USER, 0),
    ):
        try:
            with winreg.OpenKey(hive, WEBVIEW_CLIENT, 0, winreg.KEY_READ | view) as key:
                value, _ = winreg.QueryValueEx(key, "pv")
        except OSError:
            continue
        if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", value):
            versions.append(int(value.split(".", 1)[0]))
    return max(versions, default=0) or None


def _require_webview2() -> None:
    """Reject an absent or obsolete renderer instead of falling back to MSHTML.

    The Vite bundle targets Chromium 122. The application never attempts to set
    up or update the OS runtime itself.

    Raises:
        AnnotationError: If a current Microsoft Edge WebView2 Runtime is not registered.
    """
    if (_read_webview_version() or 0) < MIN_WEBVIEW_MAJOR:
        raise AnnotationError(
            "INTERNAL_ERROR",
            f"Install or update the Microsoft Edge WebView2 Evergreen Runtime (x64, version {MIN_WEBVIEW_MAJOR} or later), then reopen Twitter Annotator.",
        )


def _read_frontend() -> str:
    """Read the built UI from the read-only project or PyInstaller resource tree.

    The HTML contains all bundled frontend code and styles; it does not fetch
    additional resources from a file URL, server, or CDN.

    Returns:
        (str) Complete trusted UTF-8 HTML for the native WebView.

    Raises:
        AnnotationError: If the UI has not been built or the package is damaged.
    """
    path = Path(__file__).resolve().parents[1] / "GUI" / "dist" / "index.html"
    try:
        html = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise AnnotationError(
            "INTERNAL_ERROR",
            "The desktop interface is missing. Rebuild the executable or run npm run build in annotation/GUI before launching from Python.",
        ) from error
    if not html or len(html.encode("utf-8")) >= 2 * 1024 * 1024:
        raise AnnotationError(
            "INTERNAL_ERROR",
            "The built desktop interface is empty or too large for WebView2. Rebuild the executable.",
        )
    return html


def _show_startup_error(message: str) -> None:
    """Display startup failures even when the release executable has no console.

    The report is safe text; it never includes a traceback or source content.

    Args:
        message (str): Plain English instruction for resolving startup failure.
    """
    if sys.platform == "win32":
        from ctypes import windll

        windll.user32.MessageBoxW(None, message, TITLE, 0x10)
    elif sys.stderr is not None:
        print(f"{TITLE}: {message}", file=sys.stderr)


def _start_window(paths: RuntimePaths, html: str) -> None:
    """Run one native window with its private browser data in the runtime root.

    PyWebView runs this window's message loop on the main thread and the bridge
    on workers. Native title-bar and in-app exits share the same save guard.

    Args:
        paths (RuntimePaths): Exclusively held writable directory for this copy.
        html (str): Trusted, self-contained frontend document from the local build.

    Raises:
        AnnotationError: If the desktop renderer cannot start.
    """
    import webview

    cache = paths.resolve_artifact(".webview")
    try:
        cache.mkdir(exist_ok=True)
    except OSError as error:
        raise file_error(cache, "write the WebView profile at") from error
    window: webview.Window

    def pick_database() -> str | None:
        """Return one path from the Windows SQLite file dialog, or null on cancel.

        The picker neither reads the database nor changes an active project.

        Returns:
            (str | None) Selected filesystem path, or null when dismissed.
        """
        files = window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=False,
            file_types=("SQLite databases (*.db)",),
        )
        return str(files[0]) if files else None

    def confirm_exit(message: str) -> bool:
        """Ask whether to close with pending repair after a native or menu exit.

        PyWebView marshals the prompt to WinForms while the shutdown worker waits.

        Args:
            message (str): Safe repair explanation and explicit exit question.

        Returns:
            (bool) True when the user chooses to exit anyway.
        """
        return window.create_confirmation_dialog("Result needs repair", message)

    def schedule_close() -> None:
        """Let the API reply before asking WinForms to destroy the approved window.

        Scheduling is nonblocking; the subsequent closing event is already approved.
        """
        timer = Timer(0.2, window.destroy)
        timer.daemon = True
        timer.start()

    def report_repair(filenames: tuple[str, ...]) -> None:
        """Notify the frontend that deterministic result files were repaired.

        Encode filenames as data, never as executable code or markup.

        Args:
            filenames (tuple[str, ...]): Basenames in dataset order, with at least one repaired file.
        """
        window.run_js(
            f"window.dispatchEvent(new CustomEvent('annotation-export-repaired', {{detail: {json.dumps(filenames)}}}))"
        )

    bridge = AnnotationBridge(
        AnnotationService(ProjectRepository(paths)),
        picker=pick_database,
        confirm_exit=confirm_exit,
        close_window=schedule_close,
        report_repairs=report_repair,
    )
    webview.settings["ALLOW_FILE_URLS"] = False
    webview.settings["ALLOW_DOWNLOADS"] = False
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
    window = webview.create_window(
        TITLE,
        html=html,
        js_api=bridge,
        width=1280,
        height=800,
        min_size=(960, 600),
        resizable=True,
        text_select=True,
    )
    window.events.closing += bridge._on_window_closing

    def check_window_ready() -> None:
        """Diagnose a renderer that fails to load despite its registry entry.

        The worker stops early when the window loads or the user closes it.
        """
        deadline = monotonic() + 20
        while monotonic() < deadline:
            if window.events.loaded.wait(0.25) or window.events.closed.is_set():
                return
        _show_startup_error(
            "The desktop view did not load. Repair or update Microsoft Edge WebView2 Runtime and reopen Twitter Annotator."
        )
        bridge.request_exit()

    webview.start(
        check_window_ready,
        gui="edgechromium",
        debug=False,
        http_server=False,
        private_mode=True,
        storage_path=str(cache),
    )


def main() -> int:
    """Start the standalone annotator, or report a startup diagnostic.

    The writer lock stays held until the final native window closes. This entry
    point does not initialize the collector, login helper, or a network server.

    Returns:
        (int) Zero after a normal exit, or one when startup fails.
    """
    try:
        if (
            sys.platform != "win32"
            or struct.calcsize("P") != 8
            or platform.machine().upper() not in ("AMD64", "X86_64")
        ):
            raise AnnotationError(
                "INTERNAL_ERROR",
                "Twitter Annotator requires Windows x64 and Microsoft Edge WebView2 Runtime.",
            )
        _require_webview2()
        html = _read_frontend()
        paths = RuntimePaths.locate_runtime()
        with writer_lock(paths):
            _start_window(paths, html)
    except AnnotationError as error:
        _show_startup_error(str(error))
        return 1
    except Exception:
        _show_startup_error(
            "Twitter Annotator could not open its desktop window. Check that the Microsoft Edge WebView2 Runtime and the application files are installed and readable."
        )
        return 1
    return 0
