#!/usr/bin/env python3
"""Create authenticated Playwright storage state for twitter_fetcher."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

from . import DEFAULT_STATE_PATH

try:
    from playwright.sync_api import sync_playwright
except ImportError as e:  # pragma: no cover
    sys.stderr.write(
        "playwright is not installed. Run:\n"
        "  python -m pip install -r collect/requirements.txt\n"
        "  python -m playwright install chromium\n"
    )
    raise SystemExit(2) from e


LOGIN_URL = "https://x.com/login"
HOME_URL = "https://x.com/home"
PRIVATE_RUNTIME_DIR = DEFAULT_STATE_PATH.parent / ".private"
PROFILE_PREFIX = "login-profile-"
STATE_DOMAINS = ("x.com", "twitter.com")
PARTIAL_CLEANUP_MESSAGE = (
    "<<< Temporary authentication data could not be removed; "
    "manual cleanup is required in the save-state directory.\n"
)
DNS_NAME_PATTERN = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)


class ProfileCleanupError(RuntimeError):
    """Signal that the dedicated login profile could not be removed."""


class ChromeShutdownError(RuntimeError):
    """Signal that the dedicated unmanaged Chrome process may still run."""


def _is_allowed_state_domain(
    value: object, *, allow_cookie_dot: bool = True
) -> bool:
    if not isinstance(value, str) or not value.isascii():
        return False
    domain = value.lower()
    if domain.startswith("."):
        if not allow_cookie_dot:
            return False
        domain = domain[1:]
    if DNS_NAME_PATTERN.fullmatch(domain) is None:
        return False
    return any(
        domain == allowed or domain.endswith(f".{allowed}")
        for allowed in STATE_DOMAINS
    )


def _is_allowed_state_origin(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.username is None
        and parsed.password is None
        and port is None
        and parsed.path == ""
        and not parsed.query
        and not parsed.fragment
        and _is_allowed_state_domain(
            parsed.hostname, allow_cookie_dot=False
        )
        and value == f"https://{parsed.hostname}"
    )


def find_chrome_executable() -> Path | None:
    """Find installed stable Google Chrome without invoking Playwright."""
    located = shutil.which("chrome.exe") or shutil.which("chrome")
    if located:
        path = Path(located)
        if path.is_file():
            return path

    suffix = Path("Google") / "Chrome" / "Application" / "chrome.exe"
    for variable in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        root = os.environ.get(variable)
        if root:
            candidate = Path(root) / suffix
            if candidate.is_file():
                return candidate
    return None


def _remove_empty_runtime_directories() -> None:
    """Remove the temporary profile parent when it is empty.

    The auth package itself is permanent. The cleanup leaves a nonempty
    private directory in place for the operator or other active login.
    """
    try:
        PRIVATE_RUNTIME_DIR.rmdir()
    except OSError:
        pass


def remove_file(
    path: Path | None, attempts: int = 10, delay: float = 0.1
) -> bool:
    if path is None:
        return True
    for attempt in range(attempts):
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 == attempts:
                return False
            time.sleep(delay)
    return False


def remove_profile_directory(
    profile: Path, attempts: int = 10, delay: float = 0.1
) -> bool:
    try:
        private_root = PRIVATE_RUNTIME_DIR.resolve()
        profile_parent = profile.parent.resolve()
    except (OSError, RuntimeError):
        return False
    if (
        profile_parent != private_root
        or not profile.name.startswith(PROFILE_PREFIX)
    ):
        return False
    owned_profile = private_root / profile.name
    try:
        metadata = owned_profile.lstat()
    except FileNotFoundError:
        _remove_empty_runtime_directories()
        return True
    except OSError:
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attributes = getattr(metadata, "st_file_attributes", 0)
    if stat.S_ISLNK(metadata.st_mode) or bool(file_attributes & reparse_flag):
        return False
    for attempt in range(attempts):
        try:
            shutil.rmtree(owned_profile)
            _remove_empty_runtime_directories()
            return True
        except FileNotFoundError:
            _remove_empty_runtime_directories()
            return True
        except OSError:
            if attempt + 1 == attempts:
                return False
            time.sleep(delay)
    return False


@contextmanager
def temporary_profile_directory() -> Iterator[Path]:
    PRIVATE_RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    try:
        profile = Path(
            tempfile.mkdtemp(prefix=PROFILE_PREFIX, dir=PRIVATE_RUNTIME_DIR)
        )
    except BaseException:
        _remove_empty_runtime_directories()
        raise
    try:
        yield profile
    finally:
        if not remove_profile_directory(profile):
            raise ProfileCleanupError("temporary profile cleanup failed")


def _stop_process(process: subprocess.Popen) -> bool:
    def exited() -> bool:
        try:
            return process.poll() is not None
        except OSError:
            return False

    if exited():
        return True
    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
        return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    if exited():
        return True
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return exited()


@contextmanager
def unmanaged_chrome_process(
    chrome: Path, profile: Path
) -> Iterator[subprocess.Popen]:
    command = [
        str(chrome),
        f"--user-data-dir={profile.resolve()}",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        LOGIN_URL,
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        if not _stop_process(process):
            raise ChromeShutdownError("dedicated Chrome shutdown was not confirmed")


def create_state_partial(destination: str | Path) -> Path:
    destination_path = Path(destination)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=destination_path.parent,
        prefix=f".{destination_path.name}.",
        suffix=".part",
        delete=False,
    ) as temporary_file:
        return Path(temporary_file.name)


def export_profile_state(profile: Path, partial: Path) -> bool:
    """Export an authenticated dedicated profile without network access."""
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile.resolve()),
            channel="chrome",
            headless=True,
            offline=True,
        )
        try:
            authenticated = any(
                cookie.get("name") == "auth_token"
                and isinstance(cookie.get("value"), str)
                and bool(cookie["value"])
                for cookie in context.cookies(HOME_URL)
            )
            if not authenticated:
                return False
            state = context.storage_state()
            cookies = state.get("cookies")
            origins = state.get("origins")
            if not isinstance(cookies, list) or not isinstance(origins, list):
                raise RuntimeError("invalid browser storage state")
            filtered_state = {
                "cookies": [
                    cookie
                    for cookie in cookies
                    if isinstance(cookie, dict)
                    and _is_allowed_state_domain(cookie.get("domain"))
                ],
                "origins": [
                    origin
                    for origin in origins
                    if isinstance(origin, dict)
                    and _is_allowed_state_origin(origin.get("origin"))
                ],
            }
            if not any(
                cookie.get("name") == "auth_token"
                and isinstance(cookie.get("value"), str)
                and bool(cookie["value"])
                for cookie in filtered_state["cookies"]
            ):
                return False
            partial.write_text(
                json.dumps(filtered_state, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.chmod(partial, stat.S_IRUSR | stat.S_IWUSR)
            return True
        finally:
            context.close()


class RedactedArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        self.exit(2, "<<< Invalid login-helper arguments.\n")


def build_arg_parser() -> argparse.ArgumentParser:
    """Define the login helper's output option.

    The default is the same private session file that the collector reads.
    An explicit path is passed through unchanged.

    Returns:
        A parser for --save-state, a string path to the state file.
    """
    parser = RedactedArgumentParser(prog="python -m auth", description="twitter_fetcher login helper")
    parser.add_argument(
        "--save-state",
        default=str(DEFAULT_STATE_PATH),
        help="where to save the X session (default: auth/storage-state.json)",
    )
    return parser


def _finish_failure(
    message: str, partial: Path | None = None, status: int = 1
) -> int:
    cleanup_failed = not remove_file(partial)
    sys.stderr.write(message)
    if cleanup_failed:
        sys.stderr.write(PARTIAL_CLEANUP_MESSAGE)
        return 1
    return status


def run(args: argparse.Namespace) -> int:
    """Authenticate in a separate Chrome window and export the session offline.

    The helper removes the temporary profile before replacing the state file.
    It leaves any existing state in place when login or export fails.

    Args:
        args: Parsed options with save_state, a string path to the state file.

    Returns:
        0 after a successful export, 1 on failure, or 130 on interruption.
    """
    sys.stderr.write(
        ">>> Security: the saved state grants access to your X session. "
        "Keep it local and never share or commit it.\n"
    )
    try:
        chrome = find_chrome_executable()
    except Exception:
        chrome = None
    if chrome is None:
        return _finish_failure(
            "<<< Installed Google Chrome could not be found; "
            "no output was written.\n"
        )

    destination = Path(args.save_state)
    partial: Path | None = None
    try:
        try:
            with temporary_profile_directory() as profile:
                try:
                    with unmanaged_chrome_process(chrome, profile) as process:
                        sys.stderr.write(
                            ">>> Complete the X login in the dedicated Chrome window.\n"
                            "    After https://x.com/home loads, close that Chrome "
                            "window to export state.\n"
                        )
                        return_code = process.wait()
                except ChromeShutdownError:
                    return _finish_failure(
                        "<<< Dedicated Google Chrome could not be stopped. Close "
                        "its window and remove stale data from "
                        "auth/.private; existing output was preserved.\n"
                    )
                except KeyboardInterrupt:
                    raise
                except Exception:
                    return _finish_failure(
                        "<<< Installed Google Chrome could not be started; "
                        "no output was written.\n"
                    )

                if return_code != 0:
                    return _finish_failure(
                        "<<< Dedicated Google Chrome closed unexpectedly; "
                        "no output was written.\n"
                    )

                try:
                    partial = create_state_partial(destination)
                    authenticated = export_profile_state(profile, partial)
                except KeyboardInterrupt:
                    raise
                except Exception:
                    return _finish_failure(
                        "<<< Temporary Chrome profile could not be exported; "
                        "existing output was preserved.\n",
                        partial,
                    )

                if not authenticated:
                    return _finish_failure(
                        "<<< Authentication was not detected; state was not saved.\n",
                        partial,
                    )
        except ProfileCleanupError:
            return _finish_failure(
                "<<< Temporary Chrome profile could not be removed. Close the "
                "dedicated Chrome window and remove stale data from "
                "auth/.private; existing output was preserved.\n",
                partial,
            )
        except KeyboardInterrupt:
            return _finish_failure(
                "<<< Login was interrupted; state was not saved.\n",
                partial,
                130,
            )
        except Exception:
            return _finish_failure(
                "<<< Temporary Chrome profile could not be prepared; "
                "no output was written.\n",
                partial,
            )

        try:
            assert partial is not None
            os.replace(partial, destination)
        except KeyboardInterrupt:
            return _finish_failure(
                "<<< Login was interrupted; state was not saved.\n",
                partial,
                130,
            )
        except Exception:
            return _finish_failure(
                "<<< Storage state could not be saved; "
                "existing output was preserved.\n",
                partial,
            )

        sys.stderr.write("<<< Storage state saved.\n")
        if os.name == "nt":
            sys.stderr.write(
                "<<< Windows note: file ACLs remain inherited; restrict access "
                "to the state file if other users can access this directory.\n"
            )
        return 0
    except BaseException:
        if not remove_file(partial):
            try:
                sys.stderr.write(PARTIAL_CLEANUP_MESSAGE)
            except Exception:
                pass
        raise
    finally:
        remove_file(partial)


def main(argv: list[str] | None = None) -> int:
    """Run the login helper."""
    return run(build_arg_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
