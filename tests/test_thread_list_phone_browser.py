"""On a phone, the List's title line opens the conversation; only the agents disclosure opens or folds agents."""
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
from test_subagent_close import attach
from agent_coord.jev_settings import JevSettings
from agent_coord.ui import make_ui_server


# Every point of the title's box, one pixel apart vertically and two horizontally, and the element each reaches.
PROBE_TITLE = """open => {
  const rect = open.getBoundingClientRect(), missed = [];
  let probes = 0;
  for (let y = Math.ceil(rect.top) + 0.5; y < rect.bottom; y += 1)
    for (let x = Math.ceil(rect.left) + 0.5; x < rect.right; x += 2) {
      probes++;
      const hit = document.elementFromPoint(x, y);
      if (!open.contains(hit)) missed.push([x, y, hit?.className || hit?.tagName || null]);
    }
  return {probes, missed: missed.slice(0, 12), top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right};
}"""

# The title line beside a short title belongs to the row, which also opens the conversation.
PROBE_TITLE_LINE = """row => {
  const open = row.querySelector(".tl-open"), head = open.parentElement.getBoundingClientRect();
  const rect = open.getBoundingClientRect(), taken = [];
  for (let y = Math.ceil(rect.top) + 0.5; y < rect.bottom; y += 1)
    for (let x = Math.ceil(rect.right) + 0.5; x < head.right; x += 4) {
      const hit = document.elementFromPoint(x, y);
      if (hit?.closest(".tl-agents")) taken.push([x, y]);
    }
  const agents = row.querySelector(".tl-agents").getBoundingClientRect();
  const center = document.elementFromPoint(agents.left + agents.width / 2, agents.top + agents.height / 2);
  return {taken: taken.slice(0, 12), agentsReachable: !!center?.closest(".tl-agents")};
}"""


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class PhoneThreadListBrowserTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        create = lambda name: self.sessions.create({"name": name, "cwd": str(self.root)})["session"]["thread_id"]
        # A supervisor like the standing agents: one worker in the List and one quiet worker parked outside it.
        self.supervisor, listed, parked = create("rook"), create("Listed worker"), create("Parked worker")
        attach(self.store, self.supervisor, listed)
        attach(self.store, self.supervisor, parked)
        self.store.threads.update(parked, quiet=True, attention="later")
        for thread in (self.supervisor, listed, parked):
            self.store.touch(thread, turn_active=False)
        JevSettings(self.store.database_path).configure({"action": "dismiss"})

    def start_workspace(self):
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        self.addCleanup(worker.join, 2); self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        browser = getattr(driver, os.environ.get("PHONE_LIST_BROWSER", "chromium")).launch()
        self.addCleanup(browser.close)
        return f"http://127.0.0.1:{server.server_address[1]}/", browser

    def test_overview_actions_follow_the_toolbar_on_resize(self):
        origin, browser = self.start_workspace()
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(origin)
        page.locator(".thread-list .tl-row").first.wait_for()
        for width, selector in [(390, ".workspace-tools #welcome-new"),
                                (1280, ".view-utilities #tile-threads + #leave-tiles"),
                                (1024, "#mobile-view-actions #tile-threads"),
                                (390, ".workspace-tools #welcome-new"),
                                (1280, ".view-utilities #tile-threads + #leave-tiles")]:
            page.set_viewport_size({"width": width, "height": 800})
            page.locator(selector).wait_for(state="attached", timeout=5000)
            self.assertEqual(page.locator("#tile-threads").count(), 1)
            self.assertEqual(failures, [], (width, failures))

    def test_filtered_list_keeps_title_and_options_reachable(self):
        origin, browser = self.start_workspace()
        for width, height in [(360, 740), (844, 390)]:
            with self.subTest(width=width):
                page = browser.new_page(viewport={"width": width, "height": height}, has_touch=True)
                self.addCleanup(page.close)
                page.goto(origin)
                page.locator(".thread-list .tl-row").first.wait_for()
                page.locator("#search").fill("rook")
                page.locator('.tl-search:is([data-status="ready"], [data-status="limited"])').wait_for(timeout=5000)
                row = page.locator(f".tl-row[data-thread='{self.supervisor}']")
                options = row.locator(".tl-options")
                title = row.locator(".tl-open")
                hits = options.evaluate("""button => {
                  const {x, y, width, height} = button.getBoundingClientRect();
                  return [1, 22, 43].flatMap(dx => [1, 22, 43].map(dy =>
                    width >= 44 && height >= 44 && button.contains(document.elementFromPoint(x + dx, y + dy))));
                }""")
                self.assertEqual(hits, [True] * 9)
                title.focus()
                page.locator("#thread-hover:not([hidden])").wait_for(timeout=5000)
                page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                self.assertEqual(title.evaluate(PROBE_TITLE)["missed"], [])
                page.keyboard.press("Alt+ArrowDown")
                self.assertTrue(page.locator("#thread-hover").evaluate("panel => panel.contains(document.activeElement)"))
                page.keyboard.press("Escape")
                self.assertTrue(title.evaluate("button => button === document.activeElement"))
                page.close()

    def test_title_line_opens_the_conversation_without_the_agent_sheet(self):
        origin, browser = self.start_workspace()
        context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        page = context.new_page()
        failures = []; page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(origin)
        row = page.locator(f".thread-list .tl-row[data-thread='{self.supervisor}']")
        row.locator(".tl-agents").wait_for()
        self.assertTrue(page.evaluate("document.body.classList.contains('mobile-chat')"))
        # The parked worker is outside the List, so the family is open and the disclosure folds it in place.
        self.assertRegex(row.locator(".tl-agents").inner_text(), r"^2 agents")
        self.assertEqual(row.locator(".tl-agents").get_attribute("aria-expanded"), "true")

        title = row.locator(".tl-open").evaluate(PROBE_TITLE)
        self.assertGreater(title["probes"], 100, title)
        self.assertEqual(title["missed"], [], title)
        line = row.evaluate(PROBE_TITLE_LINE)
        self.assertEqual(line["taken"], [], line)
        self.assertTrue(line["agentsReachable"], line)

        # The disclosure folds and reopens the listed worker without leaving the List.
        listed_rows = lambda: page.locator(".thread-list .tl-row").count()
        before = listed_rows()
        row.locator(".tl-agents").tap()
        page.wait_for_function("count => document.querySelectorAll('.thread-list .tl-row').length < count", arg=before)
        self.assertEqual(row.locator(".tl-agents").get_attribute("aria-expanded"), "false")
        row.locator(".tl-agents").tap()
        page.wait_for_function("count => document.querySelectorAll('.thread-list .tl-row').length === count", arg=before)
        self.assertFalse(page.locator("#conversation").is_visible())

        # A tap on the lower edge of the title, where the disclosure's target used to reach, opens the conversation.
        page.touchscreen.tap(title["left"] + 8, title["bottom"] - 1.5)
        page.wait_for_function("id => location.hash.includes(id)", arg=self.supervisor)
        page.locator("#conversation").wait_for(state="visible")
        page.wait_for_function("() => document.getElementById('session-name').textContent === 'rook'")
        # The agent tree would open its sheet as soon as the selection settled; let that moment pass.
        page.evaluate("() => new Promise(resolve => setTimeout(resolve, 500))")
        self.assertFalse(page.evaluate("() => document.getElementById('mobile-thread-sheet').open"))
        self.assertFalse(page.evaluate("() => document.getElementById('conversation').classList.contains('agents-visible')"))
        self.assertEqual(failures, [])
        context.close()


if __name__ == "__main__":
    unittest.main()
