"""Unit tests for clipchamp-tts Playwright browser manager and CLI."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import browser  # noqa: E402
import clipchamp_tts  # noqa: E402


class BrowserManagerTests(unittest.TestCase):
    def test_disable_translate_offer_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "prof"
            browser.disable_translate_offer(prof)
            prefs = json.loads((prof / "Default" / "Preferences").read_text("utf-8"))
            self.assertIs(prefs["translate"]["enabled"], False)

    def test_strategy_marker_and_downgrade_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "prof"
            prof.mkdir()
            (prof / "Last Version").write_text("149.0.7827.200", encoding="utf-8")
            with mock.patch.object(browser, "installed_chromium_version", return_value="145.0.0.0"):
                with self.assertRaises(browser.ProfileDowngradeError):
                    browser.ensure_profile_engine_compatible(prof, channel=None)
                browser.ensure_profile_engine_compatible(prof, channel="chrome")

            browser.write_browser_strategy(prof, "chrome")
            self.assertEqual(browser.read_browser_strategy(prof), "chrome")

    def test_profile_lease_prevents_same_process_reentry(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                prof = Path(td) / "prof"
                prof.mkdir()
                async with browser.ProfileLease(prof):
                    with self.assertRaises(browser.ProfileLockedError):
                        async with browser.ProfileLease(prof):
                            pass
                async with browser.ProfileLease(prof):
                    pass

        asyncio.run(_run())

    def test_launch_kwargs_headed_with_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "prof"
            kw = browser.generation_launch_kwargs(prof, channel="chrome", window_mode="background")
            self.assertFalse(kw["headless"])
            self.assertTrue(kw["accept_downloads"])
            self.assertIn("--enable-automation", kw["ignore_default_args"])
            self.assertIn("--disable-blink-features=AutomationControlled", kw["args"])


class ClipchampCliTests(unittest.TestCase):
    def test_offline_voices_uses_bundled_snapshot(self) -> None:
        script = REPO_ROOT / "scripts" / "clipchamp_tts.py"
        with tempfile.TemporaryDirectory() as td:
            env = {"XDG_CACHE_HOME": td, "PATH": "/usr/bin:/bin"}
            res = subprocess.run(
                [sys.executable, str(script), "voices"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["source"], "bundled_snapshot")
            self.assertGreater(len(data["voices"]), 0)

    def test_doctor_reports_playwright_chrome_and_ffprobe(self) -> None:
        script = REPO_ROOT / "scripts" / "clipchamp_tts.py"
        res = subprocess.run(
            [sys.executable, str(script), "doctor"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["playwright_installed"])
        self.assertTrue(bool(data["ffprobe_binary"]))

    def test_normalize_text_and_login_url_detection(self) -> None:
        self.assertEqual(clipchamp_tts._normalize_text("a\r\nb\n\n"), "a\nb")
        self.assertTrue(clipchamp_tts._is_login_url("https://login.live.com/oauth20_authorize.srf"))
        self.assertTrue(clipchamp_tts._is_login_url("https://app.clipchamp.com/login"))
        self.assertFalse(clipchamp_tts._is_login_url("https://app.clipchamp.com/consumer/home"))


if __name__ == "__main__":
    unittest.main()
