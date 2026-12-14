"""A long press on a conversation message opens Copy in the actual workspace, by touch on a phone and by mouse on a desktop."""
import os
import tempfile
import threading
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord.jev_settings import JevSettings
from agent_coord.ui import make_ui_server


REQUEST = "Summarize the release notes for the team."
RESPONSE = ("## Release notes\n\n"
            "- **Faster** conversation loading\n"
            "- Fixed `copy` on [iOS](https://example.com/ios)\n\n"
            "Everything else is unchanged.")

# Where the open menu sits, which items it offers and whether each is reachable at its centre.
MEASURE_MENU = """() => {
  const menu = document.querySelector(".message-action-menu");
  if (!menu) return null;
  const rect = menu.getBoundingClientRect(), viewport = visualViewport;
  const items = [...menu.querySelectorAll("button")].map(button => {
    const box = button.getBoundingClientRect();
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    return {label: button.textContent, height: box.height, reachable: button.contains(hit)};
  });
  return {left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom,
    viewportWidth: viewport.width, viewportHeight: viewport.height, items,
    role: menu.getAttribute("role"), highlighted: document.querySelectorAll("[data-message-menu]").length};
}"""


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class MessageActionsBrowserTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({"name": "Release notes", "cwd": str(self.root)})["session"]["thread_id"]
        self.sessions._remember_thread({"id": self.thread, "status": {"type": "idle"}, "turns": [
            {"id": "turn-0", "status": "completed", "items": [
                {"id": "user", "type": "userMessage", "content": [{"type": "text", "text": REQUEST}]},
                {"id": "answer", "type": "agentMessage", "text": RESPONSE},
            ]}]})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread))
        self.store.touch(self.thread, turn_active=False)
        # A new workspace offers Jev setup over the conversation's lower edge; the user has passed it.
        JevSettings(self.store.database_path).configure({"action": "dismiss"})

    def start_workspace(self):
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        self.addCleanup(worker.join, 2); self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        browser = driver.chromium.launch()
        self.addCleanup(browser.close)
        return f"http://127.0.0.1:{server.server_address[1]}/", browser

    def open_conversation(self, browser, origin, **options):
        context = browser.new_context(permissions=["clipboard-read", "clipboard-write"], **options)
        self.addCleanup(context.close)
        page = context.new_page()
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(origin + "#" + self.thread)
        page.locator("#timeline .message.agent .markdown li").first.wait_for()
        return page, failures

    def assertMenuUsable(self, page, labels, state):
        menu = page.evaluate(MEASURE_MENU)
        with self.subTest(state=state):
            self.assertIsNotNone(menu, state)
            self.assertEqual(menu["role"], "menu")
            self.assertEqual([item["label"] for item in menu["items"]], labels)
            self.assertTrue(all(item["reachable"] for item in menu["items"]), menu)
            self.assertGreaterEqual(menu["left"], 0, menu); self.assertGreaterEqual(menu["top"], 0, menu)
            self.assertLessEqual(menu["right"], menu["viewportWidth"], menu)
            self.assertLessEqual(menu["bottom"], menu["viewportHeight"], menu)
            self.assertEqual(menu["highlighted"], 1, menu)
        return menu

    def capture(self, page, name):
        artifacts = os.environ.get("MESSAGE_ACTIONS_ARTIFACTS")
        if artifacts:
            Path(artifacts).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(artifacts) / f"{name}.png"), animations="disabled")

    def copy_and_read(self, page, activate):
        page.evaluate("navigator.clipboard.writeText('')")
        activate(page.locator(".message-action-menu button", has_text="Copy"))
        page.locator(".message-action-menu button", has_text="Copied").wait_for()
        page.locator(".message-action-menu").wait_for(state="detached")
        return page.evaluate("navigator.clipboard.readText()")

    def test_touch_long_press_copies_messages_without_taking_scrolls_or_links(self):
        origin, browser = self.start_workspace()
        page, failures = self.open_conversation(browser, origin, viewport={"width": 390, "height": 844},
                                                is_mobile=True, has_touch=True, device_scale_factor=2)
        session = page.context.new_cdp_session(page)

        def touch(locator, hold_ms, move_y=0):
            box = locator.bounding_box()
            x, y = box["x"] + min(box["width"] / 2, 60), box["y"] + box["height"] / 2
            session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
            if move_y:
                for step in range(1, 5):
                    session.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y + move_y * step / 4}]})
            page.wait_for_timeout(hold_ms)
            session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

        self.assertTrue(page.evaluate("document.body.classList.contains('mobile-chat')"))
        response = page.locator("#timeline .message.agent .markdown p").last
        touch(response, 150)
        self.assertIsNone(page.evaluate(MEASURE_MENU), "a tap is not a long press")
        touch(response, 40, move_y=60)
        self.assertIsNone(page.evaluate(MEASURE_MENU), "a scroll is not a long press")
        touch(page.locator("#timeline .message.agent .markdown a"), 700)
        self.assertIsNone(page.evaluate(MEASURE_MENU), "a link keeps its own long press")

        touch(response, 700)
        menu = self.assertMenuUsable(page, ["Copy", "Select text"], "phone response")
        self.assertTrue(all(item["height"] >= 44 for item in menu["items"]), menu)
        self.capture(page, "phone-response-menu")
        self.assertEqual(self.copy_and_read(page, lambda button: button.tap()), RESPONSE)

        touch(page.locator("#timeline .message.user .text"), 700)
        self.assertMenuUsable(page, ["Copy", "Select text"], "phone request")
        self.capture(page, "phone-request-menu")
        page.locator(".message-action-menu button", has_text="Select text").tap()
        self.assertEqual(page.evaluate("getSelection().toString().trim()"), REQUEST)
        self.assertEqual(page.locator(".message-pressing").count(), 0)
        self.assertEqual(failures, [])

    def test_mouse_long_press_copies_and_click_drag_still_selects(self):
        origin, browser = self.start_workspace()
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                page, failures = self.open_conversation(browser, origin, viewport={"width": 1280, "height": 800},
                                                        color_scheme=scheme)
                paragraph = page.locator("#timeline .message.agent .markdown p").last
                box = paragraph.bounding_box()
                page.mouse.move(box["x"] + 10, box["y"] + box["height"] / 2)
                page.mouse.down(); page.mouse.move(box["x"] + 160, box["y"] + box["height"] / 2, steps=8); page.mouse.up()
                page.wait_for_timeout(700)
                self.assertIsNone(page.evaluate(MEASURE_MENU), "click-drag selects text")
                self.assertTrue(page.evaluate("getSelection().toString().length > 0"))
                page.evaluate("getSelection().removeAllRanges()")

                page.mouse.move(box["x"] + 40, box["y"] + box["height"] / 2)
                page.mouse.down(); page.wait_for_timeout(700); page.mouse.up()
                self.assertMenuUsable(page, ["Copy"], f"desktop {scheme}")
                self.capture(page, f"desktop-{scheme}-menu")
                page.keyboard.press("Escape")
                self.assertIsNone(page.evaluate(MEASURE_MENU), "Escape dismisses")

                page.mouse.move(box["x"] + 40, box["y"] + box["height"] / 2)
                page.mouse.down(); page.wait_for_timeout(700); page.mouse.up()
                page.mouse.click(5, 400)
                self.assertIsNone(page.evaluate(MEASURE_MENU), "a click outside dismisses")

                page.mouse.move(box["x"] + 40, box["y"] + box["height"] / 2)
                page.mouse.down(); page.wait_for_timeout(700); page.mouse.up()
                self.assertEqual(self.copy_and_read(page, lambda button: button.click()), RESPONSE)
                self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
