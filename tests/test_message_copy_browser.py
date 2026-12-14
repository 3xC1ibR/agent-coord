"""In the actual workspace, highlighting message text offers Discuss, and the Copy icon beside a message's time copies it,
by mouse on a desktop and by touch on a phone, in light and dark themes."""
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
SELECTED = "Everything else"

# Geometry and reachability of each message's Copy control, and whether the message text stays selectable.
MEASURE_COPY = """() => [...document.querySelectorAll("#timeline .message.user, #timeline .message.agent")].map(message => {
  const footer = message.querySelector(":scope > .message-footer"), button = footer?.querySelector(".message-copy");
  const time = footer?.querySelector(".message-time"), text = message.querySelector(":scope > .text");
  const box = button?.getBoundingClientRect(), row = footer?.getBoundingClientRect();
  const hit = box && document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
  const icon = button?.querySelector("svg:not([style*='display: none'])")?.getBoundingClientRect();
  return {role: message.classList.contains("user") ? "request" : "response",
    label: button?.getAttribute("aria-label"), title: button?.title, type: button?.type,
    width: box?.width, height: box?.height, reachable: !!button?.contains(hit),
    rowHeight: row?.height, timeHeight: time && !time.hidden ? time.getBoundingClientRect().height : null,
    iconWidth: icon?.width, iconGap: time && !time.hidden && icon ? icon.left - time.getBoundingClientRect().right : null,
    textSelect: getComputedStyle(text).userSelect, messageSelect: getComputedStyle(message).userSelect,
    callout: getComputedStyle(message).webkitTouchCallout ?? null,
    color: getComputedStyle(button).color, mutedColor: time ? getComputedStyle(time).color : null};
})"""


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class MessageCopyBrowserTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({"name": "Release notes", "cwd": str(self.root)})["session"]["thread_id"]
        self.sessions._remember_thread({"id": self.thread, "status": {"type": "idle"}, "turns": [
            {"id": "turn-0", "status": "completed", "startedAt": 1765700000, "completedAt": 1765700200, "items": [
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

    def capture(self, page, name):
        artifacts = os.environ.get("MESSAGE_COPY_ARTIFACTS")
        if artifacts:
            Path(artifacts).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(artifacts) / f"{name}.png"), animations="disabled")

    def assertCopyControls(self, page, state, minimum):
        controls = page.evaluate(MEASURE_COPY)
        with self.subTest(state=state):
            self.assertEqual([control["role"] for control in controls], ["request", "response"], controls)
            for control in controls:
                self.assertEqual((control["label"], control["title"], control["type"]), ("Copy message", "Copy message", "button"))
                self.assertTrue(control["reachable"], control)
                self.assertGreaterEqual(min(control["width"], control["height"]), minimum, control)
                # The icon never makes the row taller than its time, and it sits just after the time.
                if control["timeHeight"]:
                    self.assertLessEqual(control["rowHeight"], control["timeHeight"] + 1, control)
                    self.assertGreaterEqual(control["iconGap"], 0, control)
                self.assertEqual(control["iconWidth"], 16, control)
                self.assertEqual(control["color"], control["mutedColor"], "the icon is as quiet as the time")
                # Nothing on a message suppresses native selection or its callout.
                self.assertNotEqual(control["textSelect"], "none", control)
                self.assertNotEqual(control["messageSelect"], "none", control)
                self.assertNotEqual(control["callout"], "none", control)
        return controls

    def copy_with(self, page, role, activate):
        page.evaluate("navigator.clipboard.writeText('')")
        button = page.locator(f"#timeline .message.{role} .message-footer .message-copy")
        activate(button)
        page.locator(f"#timeline .message.{role} .message-copy[data-copied]").wait_for()
        self.assertEqual(button.get_attribute("title"), "Copied")
        copied = page.evaluate("navigator.clipboard.readText()")
        page.locator(f"#timeline .message.{role} .message-copy:not([data-copied])").wait_for()
        self.assertEqual(button.get_attribute("title"), "Copy message")
        return copied

    def assertDiscussed(self, page):
        composer = page.locator("#message")
        self.assertEqual(composer.input_value(), "> " + SELECTED + "\n\n")
        self.assertTrue(page.evaluate("document.activeElement === document.getElementById('message')"))
        self.assertTrue(page.locator(".response-discuss").is_hidden())

    def test_desktop_selection_discusses_and_icon_copies_in_both_themes(self):
        origin, browser = self.start_workspace()
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                page, failures = self.open_conversation(browser, origin, viewport={"width": 1280, "height": 800},
                                                        color_scheme=scheme)
                self.assertCopyControls(page, f"desktop {scheme}", 24)
                self.capture(page, f"desktop-{scheme}")

                # A press held in place, then a drag, highlights text: no gesture replaces native selection.
                paragraph = page.locator("#timeline .message.agent .markdown p").last
                box = paragraph.bounding_box()
                start = page.evaluate("""() => {
                  const text = [...document.querySelectorAll('#timeline .message.agent .markdown p')].at(-1).firstChild;
                  const range = document.createRange(); range.setStart(text, 0); range.setEnd(text, %d);
                  const rects = range.getClientRects(); const first = rects[0], last = rects[rects.length - 1];
                  return {x: first.left + 1, y: first.top + first.height / 2, endX: last.right - 1};
                }""" % len(SELECTED))
                page.mouse.move(start["x"], start["y"]); page.mouse.down(); page.wait_for_timeout(700)
                page.mouse.move(start["endX"], start["y"], steps=8); page.mouse.up()
                self.assertEqual(page.evaluate("getSelection().toString()"), SELECTED)
                page.locator(".response-discuss").wait_for(state="visible")
                self.capture(page, f"desktop-{scheme}-discuss")
                page.locator(".response-discuss").click()
                self.assertDiscussed(page)
                page.locator("#message").fill("")

                # The request bubble's words highlight by drag as well.
                request = page.locator("#timeline .message.user .text").bounding_box()
                page.mouse.move(request["x"] + 2, request["y"] + request["height"] / 2); page.mouse.down()
                page.mouse.move(request["x"] + 120, request["y"] + request["height"] / 2, steps=8); page.mouse.up()
                self.assertTrue(REQUEST.startswith(page.evaluate("getSelection().toString()")))
                self.assertGreater(len(page.evaluate("getSelection().toString()")), 5)
                page.evaluate("getSelection().removeAllRanges()")

                self.assertEqual(self.copy_with(page, "agent", lambda button: button.click()), RESPONSE)
                page.locator("#timeline .message.agent .message-copy").hover()
                self.capture(page, f"desktop-{scheme}-copy-hover")
                self.assertEqual(self.copy_with(page, "user", lambda button: button.click()), REQUEST)

                # Keyboard: the control takes focus and Enter copies.
                def keyboard(button):
                    button.focus(); page.keyboard.press("Enter")
                self.assertEqual(self.copy_with(page, "agent", keyboard), RESPONSE)
                self.assertTrue(page.evaluate("document.activeElement.classList.contains('message-copy')"))
                self.assertEqual(page.locator(".message-action-menu, .message-pressing, [data-message-menu]").count(), 0)
                self.assertEqual(failures, [])

    def test_phone_touch_selection_discusses_and_icon_copies_in_both_themes(self):
        origin, browser = self.start_workspace()
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                page, failures = self.open_conversation(browser, origin, viewport={"width": 390, "height": 844},
                                                        is_mobile=True, has_touch=True, device_scale_factor=2,
                                                        color_scheme=scheme)
                self.assertTrue(page.evaluate("document.body.classList.contains('mobile-chat')"))
                controls = self.assertCopyControls(page, f"phone {scheme}", 44)
                self.capture(page, f"phone-{scheme}")

                # A long touch on a message opens nothing of ours; the platform keeps its selection gesture.
                session = page.context.new_cdp_session(page)
                paragraph = page.locator("#timeline .message.agent .markdown p").last.bounding_box()
                point = {"x": paragraph["x"] + 40, "y": paragraph["y"] + paragraph["height"] / 2}
                session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
                page.wait_for_timeout(700)
                session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
                self.assertEqual(page.locator(".message-action-menu, .message-pressing, [data-message-menu]").count(), 0)

                # A touch selection (as the platform's handles leave it) offers Discuss, and a tap discusses it.
                page.evaluate("""length => {
                  const text = [...document.querySelectorAll('#timeline .message.agent .markdown p')].at(-1).firstChild;
                  const range = document.createRange(); range.setStart(text, 0); range.setEnd(text, length);
                  getSelection().removeAllRanges(); getSelection().addRange(range);
                }""", len(SELECTED))
                page.locator(".response-discuss").wait_for(state="visible")
                self.capture(page, f"phone-{scheme}-discuss")
                page.locator(".response-discuss").tap()
                self.assertDiscussed(page)
                page.locator("#message").fill("")
                page.evaluate("document.activeElement.blur()")

                self.assertEqual(self.copy_with(page, "agent", lambda button: button.tap()), RESPONSE)
                self.assertEqual(self.copy_with(page, "user", lambda button: button.tap()), REQUEST)
                self.assertEqual(len(controls), 2)
                self.assertEqual(failures, [])

    def test_copy_falls_back_without_the_asynchronous_clipboard_and_reports_failure(self):
        origin, browser = self.start_workspace()
        page, failures = self.open_conversation(browser, origin, viewport={"width": 1280, "height": 800})
        page.evaluate("""() => {
          Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true});
          window.copiedByFallback = [];
          document.execCommand = command => {
            window.copiedByFallback.push([command, document.activeElement.value]);
            return true;
          };
        }""")
        button = page.locator("#timeline .message.agent .message-copy")
        button.click()
        page.locator("#timeline .message.agent .message-copy[data-copied]").wait_for()
        self.assertEqual(page.evaluate("window.copiedByFallback"), [["copy", RESPONSE]])
        self.assertEqual(page.locator(".response-copy-buffer").count(), 0)

        page.evaluate("document.execCommand = () => false")
        page.locator("#timeline .message.user .message-copy").click()
        page.locator("#error:not([hidden])").wait_for()
        self.assertIn("Couldn’t copy this message", page.locator("#error").inner_text())
        self.assertEqual(page.locator("#timeline .message.user .message-copy[data-copied]").count(), 0)
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
