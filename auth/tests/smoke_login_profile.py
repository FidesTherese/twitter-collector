import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright as real_sync_playwright

from auth.login import (
    create_state_partial,
    export_profile_state,
    remove_file,
)


class RecordingChromium:
    def __init__(self, chromium, requests):
        self._chromium = chromium
        self._requests = requests

    def launch_persistent_context(self, **kwargs):
        context = self._chromium.launch_persistent_context(**kwargs)

        def observe(page):
            page.on("request", lambda request: self._requests.append(request.url))

        for page in context.pages:
            observe(page)
        context.on("page", observe)
        return context


class RecordingPlaywrightManager:
    def __init__(self, requests):
        self._manager = real_sync_playwright()
        self._requests = requests

    def __enter__(self):
        self._playwright = self._manager.__enter__()
        self.chromium = RecordingChromium(
            self._playwright.chromium, self._requests
        )
        return self

    def __exit__(self, *args):
        return self._manager.__exit__(*args)


class LoginProfileSmokeTests(unittest.TestCase):
    def test_synthetic_profile_exports_offline_without_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            destination = root / "state.json"

            with real_sync_playwright() as playwright:
                context = playwright.chromium.launch_persistent_context(
                    user_data_dir=str(profile),
                    channel="chrome",
                    headless=True,
                    offline=True,
                )
                context.add_cookies(
                    [
                        {
                            "name": "auth_token",
                            "value": "synthetic-not-an-account-secret",
                            "domain": ".x.com",
                            "path": "/",
                            "secure": True,
                            "httpOnly": True,
                            "sameSite": "Lax",
                            "expires": 2_000_000_000,
                        }
                    ]
                )
                context.close()

            partial = create_state_partial(destination)
            requests = []
            try:
                with patch(
                    "auth.login.sync_playwright",
                    return_value=RecordingPlaywrightManager(requests),
                ):
                    self.assertTrue(export_profile_state(profile, partial))
                state = json.loads(partial.read_text(encoding="utf-8"))
                self.assertTrue(
                    any(
                        cookie.get("name") == "auth_token"
                        and cookie.get("value")
                        == "synthetic-not-an-account-secret"
                        for cookie in state["cookies"]
                    )
                )
                self.assertEqual([], requests)
            finally:
                self.assertTrue(remove_file(partial))


if __name__ == "__main__":
    unittest.main()
