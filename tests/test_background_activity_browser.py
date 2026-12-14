"""In the actual workspace, a Stoic wake reads as a system row, a compaction opens to its summary,
and the thread options menu folds background activity so only the user's messages and the
agent's replies to the user stand out, on a desktop and a phone, in light and dark themes.
The setting is saved with the thread and survives a reload."""
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord.jev_settings import JevSettings
from agent_coord.ui import make_ui_server

BASE = 1765700000
# The reminder fires at the time of the Stoic wake turn (BASE + 100), as a real occurrence would.
OCCURRENCE = datetime.fromtimestamp(BASE + 100, timezone.utc).isoformat()
STOIC_WAKE = ("Stoic execution context (immutable occurrence):\n"
              + json.dumps({"occurrence_id": "6f1c0d0e-2a7b-4f55-9c1e-1d2b3c4d5e6f", "run_id": "b7e2c9a1-run",
                            "scheduled_at": OCCURRENCE, "source": "task",
                            "source_id": "3a9e7d21-task"}, sort_keys=True)
              + "\n\nInstructions:\nA Stoic task reminder fired for the chief-of-staff role.\n\n"
              "Task ID: 3a9e7d21-task\nTitle: Renew the passport\nStatus: open\nDue: 2025-12-20T17:00:00+00:00\n"
              "Reminder: 2025-12-14T15:40:00+00:00\n\nDescription:\nBook the appointment before the trip.\n\n"
              "Instructions:\nDecide whether to act on it now, surface it to the user, or hold it.")
DELIVERY = ("[Automatic Agent Coord message delivery — not a human message]\n"
            "Handle the coordination messages supplied here. If their bodies are missing, retrieve them with "
            "agent-coord inbox --unread.\n"
            + json.dumps({"id": 9001, "sender_name": "Marshall", "classification": "action_required",
                          "reply_required": False, "body": "The release build finished."}))
SCHEDULED = "Check the overnight build.\n\n[Automatic Agent Coord scheduled prompt — not a human message]"
SUMMARY = ("# Resuming from a compaction\n\n## User requests\n\n1. Ship the timeline changes.\n\n"
           "## Progress\n\n- Stoic wakes render as rows\n- Compaction summaries are readable")
HUMAN_REPLY = "The login bug is fixed and covered by a regression test."
DELIVERY_REPLY = "Marshall reports the release build finished; it is ready for your review."

# The conversation as a reader sees it: top-level timeline rows, in order.
TIMELINE = """() => [...document.querySelectorAll("#timeline > *")].filter(node => node.offsetParent !== null).map(node => {
  if (node.matches("article.message")) return (node.classList.contains("user") ? "user: " : "agent: ") +
    node.querySelector(":scope > .text").textContent.trim().slice(0, 60);
  if (node.matches("details.background-activity")) return "background: " + node.querySelector(".background-activity-title").textContent;
  if (node.matches(".agent-coord-row")) return "row: " + node.dataset.kind;
  if (node.matches("details.tool")) return "tool: " + node.querySelector(".tool-label").textContent;
  if (node.matches("details.turn-work")) return "work";
  return node.tagName.toLowerCase() + "." + node.className;
})"""


def turn(identifier, started, items, **extra):
    return {"id": identifier, "status": "completed", "startedAt": started, "completedAt": started + 30, "items": items, **extra}


def user(identifier, text):
    return {"id": identifier, "type": "userMessage", "content": [{"type": "text", "text": text}]}


def agent(identifier, text):
    return {"id": identifier, "type": "agentMessage", "text": text}


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class BackgroundActivityBrowserTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({"name": "Chief of staff", "cwd": str(self.root)})["session"]["thread_id"]
        base = BASE
        command = {"id": "s-tool", "type": "commandExecution", "command": "tasks.py touch --hold", "status": "completed",
                   "aggregatedOutput": "held", "exitCode": 0}
        self.sessions._remember_thread({"id": self.thread, "status": {"type": "idle"}, "turns": [
            turn("human", base, [user("h-u", "Please fix the login bug."), agent("h-a", HUMAN_REPLY)]),
            turn("stoic", base + 100, [user("s-u", STOIC_WAKE), command, agent("s-a", "Held the reminder until Friday.")]),
            turn("delivery", base + 200, [user("d-u", DELIVERY), agent("d-a", DELIVERY_REPLY)]),
            turn("schedule", base + 300, [user("p-u", SCHEDULED), agent("p-a", "The overnight build is green.")]),
            turn("compact", base + 400, [user("c-u", "/compact"), {"id": "c-c", "type": "contextCompaction",
                 "detail": "Antigravity reported 812,345 context tokens.", "summary": SUMMARY}],
                 trigger={"kind": "contextCompaction"}),
        ]})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread))
        self.store.touch(self.thread, turn_active=False)
        with self.store._connection() as db:
            for key, origin, silent in (("stoic", "external_work", 1), ("delivery", "coordination", 0),
                                        ("schedule", "schedule", 1), ("compact", "compaction", 0)):
                db.execute("""INSERT INTO turn_notification_context (thread_id, turn_key, origin, silent_completed)
                    VALUES (?, ?, ?, ?)""", (self.thread, key, origin, silent))
        JevSettings(self.store.database_path).configure({"action": "dismiss"})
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

    def open(self, **options):
        context = self.browser.new_context(**options)
        self.addCleanup(context.close)
        page = context.new_page()
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(self.origin + "#" + self.thread)
        page.locator("#timeline article.message.agent").first.wait_for()
        return page, failures

    def capture(self, page, name):
        artifacts = os.environ.get("BACKGROUND_ACTIVITY_ARTIFACTS")
        if artifacts:
            Path(artifacts).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(artifacts) / f"{name}.png"), animations="disabled")

    def toggle(self, page, phone, label):
        if phone:
            page.locator("#mobile-chat-actions").click()
            page.locator("#collapse-background", has_text=label).click()
            if page.locator("#mobile-thread-sheet").is_visible():
                page.keyboard.press("Escape")
        else:
            page.locator("#thread-actions").click()
            page.get_by_role("menuitem", name=label).click()

    def set_collapsed(self, value):
        self.sessions.update_work_thread(self.thread, {"collapse_background_activity": value})

    def assertFullTimeline(self, page):
        shown = page.evaluate(TIMELINE)
        self.assertIn("row: stoic", shown)
        self.assertIn("row: delivery", shown)
        self.assertIn("row: schedule", shown)
        self.assertFalse(any("not a human message" in entry for entry in shown), shown)
        self.assertIn("agent: Held the reminder until Friday.", shown)
        self.assertNotIn("background: 2 background events", shown)
        self.assertFalse(any("immutable occurrence" in entry for entry in shown), shown)
        return shown

    def assertCollapsedTimeline(self, page):
        page.locator("#timeline > details.background-activity").first.wait_for()
        shown = page.evaluate(TIMELINE)
        standing = [entry for entry in shown if not entry.startswith("background: ")]
        self.assertEqual(standing, ["user: Please fix the login bug.", "agent: " + HUMAN_REPLY[:60],
                                    "agent: " + DELIVERY_REPLY[:60]], shown)
        self.assertEqual([entry for entry in shown if entry.startswith("background: ")],
                         ["background: 2 background events", "background: 2 background events"], shown)
        return shown

    def exercise(self, phone, scheme, viewport, **options):
        self.set_collapsed(False)
        page, failures = self.open(viewport=viewport, color_scheme=scheme, **options)
        prefix = ("phone-" if phone else "desktop-") + scheme
        self.assertFullTimeline(page)

        # The Stoic wake: a titled row, with readable details and no raw context outside the exact prompt.
        row = page.locator("#timeline .agent-coord-row[data-kind='stoic']")
        self.assertEqual(row.locator(".agent-coord-row-title").inner_text(), "Stoic task reminder")
        self.assertEqual(row.locator(".agent-coord-row-detail").count(), 1)
        row.locator(".agent-coord-row-trigger").click()
        popover = row.locator(".agent-coord-popover")
        popover.wait_for()
        self.assertIn("Renew the passport", popover.inner_text())
        self.assertNotIn("run_id", popover.inner_text())
        self.assertNotIn("3a9e7d21", popover.inner_text())
        self.capture(page, prefix + "-stoic-wake")
        row.locator(".agent-coord-row-trigger").click()

        # The compaction: its count once in the header, its summary when opened.
        compaction = page.locator("#timeline details.tool", has=page.locator(".tool-label", has_text="Conversation compaction"))
        self.assertEqual(compaction.locator(".tool-preview").inner_text(), "812,345 context tokens")
        compaction.locator(":scope > summary").click()
        summary = compaction.locator(".compaction-summary")
        summary.wait_for()
        self.assertEqual(summary.locator("h1").inner_text(), "Resuming from a compaction")
        self.assertEqual(compaction.inner_text().count("context tokens"), 1)
        compaction.scroll_into_view_if_needed()
        self.capture(page, prefix + "-compaction")
        compaction.locator(":scope > summary").click()

        # The menu folds background activity; the server keeps the choice.
        self.toggle(page, phone, "Collapse background activity")
        self.assertCollapsedTimeline(page)
        page.evaluate("document.querySelector('#timeline').scrollTop = 0")
        self.capture(page, prefix + "-collapsed")
        self.assertIs(self.sessions.work_thread(self.thread)["collapse_background_activity"], True)
        layout = page.evaluate("""() => [...document.querySelectorAll('#timeline > details.background-activity')].map(row => {
            const summary = row.querySelector('summary').getBoundingClientRect(), icon = row.querySelector('.background-icon');
            return {height: summary.height, icon: getComputedStyle(icon).maskImage !== 'none', overflow: summary.right - innerWidth};
        })""")
        for entry in layout:
            self.assertTrue(entry["icon"], layout)
            self.assertLessEqual(entry["overflow"], 0, layout)
            self.assertLessEqual(entry["height"], 48, layout)

        # Opening a folded run shows its turns as the unfolded timeline would.
        first = page.locator("#timeline > details.background-activity").first
        first.locator(":scope > summary").click()
        first.locator(".agent-coord-row[data-kind='stoic']").wait_for()
        self.assertIn("Held the reminder until Friday.", first.inner_text())
        self.capture(page, prefix + "-collapsed-open")

        reloaded, reload_failures = self.open(viewport=viewport, color_scheme=scheme, **options)
        self.assertCollapsedTimeline(reloaded)
        self.toggle(reloaded, phone, "Show background activity")
        reloaded.locator("#timeline .agent-coord-row[data-kind='stoic']").wait_for()
        self.assertFullTimeline(reloaded)
        self.assertIs(self.sessions.work_thread(self.thread)["collapse_background_activity"], False)
        self.assertEqual(failures + reload_failures, [])

    def test_desktop_in_both_themes(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                self.exercise(False, scheme, {"width": 1280, "height": 900})

    def test_phone_in_both_themes(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                self.exercise(True, scheme, {"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                              device_scale_factor=3)


if __name__ == "__main__":
    unittest.main()
