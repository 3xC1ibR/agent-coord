"""In the actual Settings page, the user sets, turns off and resets the Antigravity
automatic-compaction threshold; the value persists on the server across reloads and
reaches the provider, on a desktop and a phone, in light and dark themes."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord import antigravity_compaction_settings
from agent_coord.antigravity import auto_compact_threshold
from agent_coord.ui import make_ui_server

SECTION = "#antigravity-compaction-settings"
LAYOUT = """() => {
  const section = document.querySelector("#antigravity-compaction-settings");
  const box = element => element.getBoundingClientRect();
  const toggle = box(document.querySelector("#antigravity-compaction-toggle"));
  const field = box(document.querySelector("#antigravity-compaction-tokens"));
  const reset = box(document.querySelector("#antigravity-compaction-default"));
  const content = box(section), checkbox = box(document.querySelector("#antigravity-compaction-enabled"));
  return {overflow: document.scrollingElement.scrollWidth - innerWidth,
    toggleHeight: toggle.height, toggleCenter: toggle.top + toggle.height / 2, checkboxCenter: checkbox.top + checkbox.height / 2, fieldHeight: field.height, resetHeight: reset.height,
    fieldInside: field.left >= content.left - 0.5 && field.right <= content.right + 0.5,
    statusColor: getComputedStyle(document.querySelector("#antigravity-compaction-status")).color,
    mutedColor: getComputedStyle(document.querySelector("#antigravity-compaction-description")).color};
}"""


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class AntigravityCompactionSettingsBrowserTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(antigravity_compaction_settings.ENVIRONMENT, None)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_address[1]}/"
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        self.browser = driver.chromium.launch()
        self.addCleanup(self.browser.close)

    def open_settings(self, **options):
        context = self.browser.new_context(**options)
        self.addCleanup(context.close)
        page = context.new_page()
        failures, saves = [], []
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.on("request", lambda request: saves.append(request.post_data_json)
                if request.method == "POST" and request.url.endswith("/api/browser/antigravity/compaction") else None)
        page.goto(self.origin + "settings")
        page.locator(SECTION).wait_for()
        return page, failures, saves

    def capture(self, page, name):
        artifacts = os.environ.get("SETTINGS_ARTIFACTS")
        if artifacts:
            Path(artifacts).mkdir(parents=True, exist_ok=True)
            page.locator(SECTION).scroll_into_view_if_needed()
            page.screenshot(path=str(Path(artifacts) / f"{name}.png"), animations="disabled")

    def status(self, page):
        return page.locator("#antigravity-compaction-status").inner_text()

    def reload(self, page):
        page.reload()
        page.locator(SECTION).wait_for()

    def exercise(self, page, saves, label):
        field, toggle = page.locator("#antigravity-compaction-tokens"), page.locator("#antigravity-compaction-enabled")
        reset = page.locator("#antigravity-compaction-default")
        # The default loads from the server.
        self.assertEqual(field.input_value(), "750,000")
        self.assertTrue(toggle.is_checked())
        self.assertTrue(reset.is_disabled())
        self.assertEqual(self.status(page), "Using the default.")
        self.capture(page, f"{label}-default")

        # An out-of-range value is refused in place and never sent.
        field.fill("50")
        field.press("Enter")
        self.assertEqual(field.get_attribute("aria-invalid"), "true")
        self.assertIn("from 100,000 to 1,048,576", self.status(page))
        self.assertEqual(saves, [])
        self.capture(page, f"{label}-invalid")

        # A custom value saves, reaches the provider, and survives a reload.
        field.fill("500000")
        field.press("Enter")
        page.locator("#antigravity-compaction-status", has_text="Saved.").wait_for()
        self.assertEqual(saves, [{"threshold_tokens": 500_000}])
        self.assertEqual(auto_compact_threshold(self.store), 500_000)
        self.reload(page)
        self.assertEqual(field.input_value(), "500,000")
        self.assertFalse(reset.is_disabled())
        self.assertEqual(self.status(page), "The default is 750,000 tokens.")
        self.capture(page, f"{label}-custom")

        # Turning it off disables the field and persists.
        toggle.uncheck()
        page.locator("#antigravity-compaction-status", has_text="Off.").wait_for()
        page.wait_for_selector("#antigravity-compaction-tokens:disabled")
        self.assertEqual(auto_compact_threshold(self.store), 0)
        self.reload(page)
        self.assertFalse(toggle.is_checked())
        self.assertTrue(field.is_disabled())
        self.assertEqual(field.input_value(), "500,000")
        self.assertTrue(self.status(page).startswith("Off."))
        self.capture(page, f"{label}-off")

        # Turning it back on restores the user's threshold, not the default.
        toggle.check()
        page.wait_for_selector("#antigravity-compaction-tokens:enabled")
        self.assertEqual(saves[-1], {"enabled": True})
        self.assertEqual(auto_compact_threshold(self.store), 500_000)
        self.reload(page)
        self.assertTrue(toggle.is_checked())
        self.assertEqual(field.input_value(), "500,000")

        # Use default returns to 750,000 and turns compaction back on.
        reset.click()
        page.locator("#antigravity-compaction-status", has_text="Saved.").wait_for()
        page.wait_for_selector("#antigravity-compaction-default:disabled")
        self.assertEqual(saves[-1], {"enabled": True, "threshold_tokens": None})
        self.assertEqual(auto_compact_threshold(self.store), 750_000)
        self.reload(page)
        self.assertEqual(field.input_value(), "750,000")
        self.assertTrue(toggle.is_checked())
        layout = page.evaluate(LAYOUT)
        self.assertLessEqual(abs(layout["checkboxCenter"] - layout["toggleCenter"]), 1.5, layout)
        self.assertLessEqual(layout["overflow"], 0, layout)
        self.assertTrue(layout["fieldInside"], layout)
        self.assertEqual(layout["statusColor"], layout["mutedColor"], layout)
        return layout

    def test_desktop_light_and_dark(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                antigravity_compaction_settings.configure(self.store, {"enabled": True, "threshold_tokens": None})
                page, failures, saves = self.open_settings(viewport={"width": 1280, "height": 900}, color_scheme=scheme)
                self.exercise(page, saves, f"desktop-{scheme}")
                self.assertEqual(failures, [])

    def test_phone_light_and_dark_use_touch_targets(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                antigravity_compaction_settings.configure(self.store, {"enabled": True, "threshold_tokens": None})
                page, failures, saves = self.open_settings(viewport={"width": 390, "height": 844}, is_mobile=True,
                                                           has_touch=True, device_scale_factor=3, color_scheme=scheme)
                layout = self.exercise(page, saves, f"phone-{scheme}")
                for key in ("toggleHeight", "fieldHeight", "resetHeight"):
                    self.assertGreaterEqual(layout[key], 44, layout)
                self.assertEqual(failures, [])

    def test_save_failure_is_shown_and_recorded(self):
        page, failures, _ = self.open_settings(viewport={"width": 1280, "height": 900})
        alerts = []
        page.on("request", lambda request: alerts.append(request.post_data_json)
                if request.url.endswith("/api/browser/diagnostics/errors") else None)
        page.route("**/api/browser/antigravity/compaction", lambda route: route.abort())
        field = page.locator("#antigravity-compaction-tokens")
        field.fill("600000")
        field.press("Enter")
        page.locator("#settings-error").wait_for()
        self.assertIn("Not saved", self.status(page))
        status = page.locator("#antigravity-compaction-status")
        self.assertEqual(status.evaluate("element => getComputedStyle(element).color"),
                         page.locator("#settings-error").evaluate("element => getComputedStyle(element).color"))
        self.assertEqual(field.input_value(), "750,000")
        page.wait_for_timeout(200)
        self.assertEqual([alert["source"] for alert in alerts], ["client_toast"])
        self.assertEqual(auto_compact_threshold(self.store), 750_000)
        self.capture(page, "desktop-light-save-failure")
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
