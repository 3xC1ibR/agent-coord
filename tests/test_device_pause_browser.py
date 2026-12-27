"""Exercise the real workspace loader and Settings frame in isolated iPad browser contexts."""
import os
from pathlib import Path
import tempfile
import threading
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord.jev_settings import JevSettings
from agent_coord.ui import make_ui_server


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class DevicePauseBrowserTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.store = CoordinationStore(root / "state.sqlite3")
        JevSettings(self.store.database_path).configure({"action": "dismiss"})
        sessions = BrowserSessions(self.store, str(root), rpc_factory=FakeCodex)
        self.addCleanup(sessions.close)
        sessions.models = lambda client: []
        # Pause records must also work with optional visit collection disabled.
        sessions.activity.configure(False)
        self.first, self.second = [sessions.create({"name": title, "cwd": str(root)})["session"]["thread_id"]
                                   for title in ("First conversation", "Second conversation")]
        server = make_ui_server(self.store, port=0, cwd=str(root), browser_sessions=sessions)
        for component in (server.app_control, sessions.inbox_wake, sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.history = server.remote_access.pauses
        self.base = f"http://127.0.0.1:{server.server_port}/"
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        self.browser = getattr(driver, os.getenv("DEVICE_PAUSE_ENGINE", "chromium")).launch()
        self.addCleanup(self.browser.close)
        self.errors = []

    def device(self, theme="light"):
        context = self.browser.new_context(viewport={"width": 834, "height": 1194}, is_mobile=True,
                                           has_touch=True, color_scheme=theme)
        self.addCleanup(context.close)
        context.set_default_timeout(7000)
        context.on("weberror", lambda failure: self.errors.append(str(failure.error)))
        return context

    def capture(self, page, name):
        if directory := os.getenv("DEVICE_PAUSE_ARTIFACTS"):
            page.screenshot(path=Path(directory) / (name + ".png"), animations="disabled")

    def pause(self, page, theme=None):
        page.bring_to_front()
        page.wait_for_selector('html[data-startup="loaded"]')
        page.locator("#menu-toggle").click()
        page.locator("#open-settings").click()
        choice = page.frame_locator("#settings-frame").get_by_role("combobox", name="Pause Ribbon Field on this device")
        choice.evaluate('element => element.scrollIntoView({block: "center"})')
        self.assertGreaterEqual(choice.bounding_box()["height"], 44)
        if theme:
            self.capture(page, "settings-" + theme)
        # Scripted change events must not start a pause. Native type-ahead selects 15 minutes.
        choice.evaluate('el => { el.value = "60"; el.dispatchEvent(new Event("change")); }')
        self.assertIsNone(self.interval(page))
        choice.focus()
        page.keyboard.press("1")
        page.keyboard.press("Enter")
        page.get_by_role("button", name="Resume now").wait_for()
        page.wait_for_function("!localStorage.getItem('agent-coord.device-pause.receipts')")
        self.assertEqual(page.locator("button").count(), 1)
        self.assertTrue(page.locator("h1").inner_text().startswith("Paused until "))
        if theme:
            self.capture(page, "paused-" + theme)
        interval = self.interval(page)
        self.assertEqual(interval["until_ms"] - interval["started_ms"], 900000)
        return interval

    def ready(self, page):
        page.locator("#connection[data-state=connected]").first.wait_for(state="attached")

    def interval(self, page):
        return page.evaluate("JSON.parse(localStorage.getItem('agent-coord.device-pause'))")

    def test_conversation_links_tabs_and_other_device(self):
        for theme in ("light", "dark"):
            device = self.device(theme)
            sibling = device.new_page()
            sibling.goto(self.base)
            sibling.locator("#menu-toggle").wait_for()
            page = device.new_page()
            page.goto(self.base + "#" + self.first)
            page.locator("#conversation").wait_for()
            interval = self.pause(sibling, theme)
            self.assertTrue(self.history.quiet("local", interval["started_ms"] / 1000))
            page.get_by_text("Resume now", exact=True).wait_for()
            page.reload()
            self.assertEqual(self.interval(page), interval)
            self.store.threads.checkpoint(self.second, {"phase": "discussion", "summary": "Waiting for review."})
            previous = self.store.threads.get(self.second)["seen_checkpoint_id"]
            link = device.new_page()
            visits = []
            link.on("request", lambda request: visits.append(request.url) if "/api/browser/" in request.url else None)
            for path in ("settings", "activity", "usage", "usage/coordination", "#" + self.second):
                link.goto(self.base + path)
                link.get_by_text("Resume now", exact=True).wait_for()
                self.assertEqual(self.interval(link), interval)
            self.assertEqual(visits, [])
            other = self.device().new_page()
            other.goto(self.base + "#" + self.first)
            other.locator("#conversation").wait_for()
            self.assertIsNone(self.interval(other))
            self.assertEqual(self.store.threads.get(self.second)["seen_checkpoint_id"], previous)
            link.get_by_role("button", name="Resume now").tap()
            link.locator("#conversation").wait_for()
            self.assertTrue(link.url.endswith("#" + self.second))
            page.locator("#conversation").wait_for()
            sibling.wait_for_selector('html[data-startup="loaded"]', state="attached")
            self.assertFalse(sibling.evaluate("document.documentElement.hidden"))
            self.assertIsNone(self.interval(page))
            link.wait_for_function("!localStorage.getItem('agent-coord.device-pause.receipts')")
            self.assertFalse(self.history.quiet("local", (interval["until_ms"] - 1) / 1000))
            for tab in (page, sibling, other, link):
                self.ready(tab)
            device.close()
            other.context.close()
        self.assertEqual(self.errors, [])

    def test_expiry_open_closed_and_invalid_storage(self):
        for closed in (False, True):
            device = self.device()
            page = device.new_page()
            page.goto(self.base)
            self.pause(page)
            device.clock.install()
            page.reload()
            page.get_by_text("Resume now", exact=True).wait_for()
            if closed:
                page.close()
            device.clock.fast_forward(901000)
            if closed:
                page = device.new_page()
                page.goto(self.base)
            page.locator("#menu-toggle").wait_for()
            self.assertIsNone(self.interval(page))
            self.ready(page)
            for value in ("{", "null", '{"until_ms":9999999999999}', '{"started_ms":1,"until_ms":9999999999999}'):
                page.evaluate("value => localStorage.setItem('agent-coord.device-pause', value)", value)
                page.reload()
                self.ready(page)
            device.close()
        self.assertEqual(self.errors, [])
