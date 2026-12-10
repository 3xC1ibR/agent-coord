"""Exercise the actual Ribbon Field ask controls and HTTP/store path at phone and desktop sizes."""
import json
import os
import subprocess
from pathlib import Path
import threading
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

import test_asks
from daily_retro_schema import DAILY_RETRO, DAILY_VALUES
from agent_coord.jev_settings import JevSettings
from agent_coord.ui import make_ui_server


# The shape of a reported `agent-coord ask --fields-json` decision: no preset options, 17 typed fields and a
# multi-paragraph rationale. Its Answer was the only resolution and was missing from the conversation strip.
STRUCTURED_DECISION = json.loads(Path(__file__).with_name("structured_decision_schema.json").read_text())

# Where the Answer control sits, whether anything clips or covers it, and whether it is drawn as the primary action.
MEASURE_ANSWER = """button => {
  const rect = button.getBoundingClientRect();
  const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
  const clippedBy = [];
  for (let node = button.parentElement; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (!/hidden|auto|scroll|clip/.test(style.overflowX + style.overflowY)) continue;
    const box = node.getBoundingClientRect();
    if (rect.top < box.top - 0.5 || rect.bottom > box.bottom + 0.5 || rect.left < box.left - 0.5 || rect.right > box.right + 0.5)
      clippedBy.push(node.id || node.className);
  }
  const probe = document.createElement("span"); probe.style.background = "var(--accent)"; button.append(probe);
  const accent = getComputedStyle(probe).backgroundColor; probe.remove();
  const ids = [...document.querySelectorAll("[id]")].map(node => node.id);
  return {top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right, width: rect.width, height: rect.height,
    viewportWidth: innerWidth, viewportHeight: innerHeight, hit: button.contains(hit), clippedBy,
    background: getComputedStyle(button).backgroundColor, accent, disabled: button.disabled,
    duplicateIds: ids.filter((id, index) => ids.indexOf(id) !== index)};
}"""


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class StructuredAskBrowserTests(unittest.TestCase):
    setUp = test_asks.AskAttentionTests.setUp

    def start_workspace(self):
        """Serve the workspace for this test's store and return its origin and a launched browser."""
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        self.addCleanup(worker.join, 2); self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        browser = getattr(driver, os.environ.get("STRUCTURED_ASK_BROWSER", "chromium")).launch()
        self.addCleanup(browser.close)
        return f"http://127.0.0.1:{server.server_address[1]}/", browser

    def assertAnswerUsable(self, answer, state):
        """The Answer control is inside the viewport, unclipped, uncovered, enabled and primary."""
        measured = answer.evaluate(MEASURE_ANSWER)
        with self.subTest(state=state):
            self.assertGreaterEqual(measured["top"], 0, measured)
            self.assertLessEqual(measured["bottom"], measured["viewportHeight"], measured)
            self.assertGreaterEqual(measured["left"], 0, measured)
            self.assertLessEqual(measured["right"], measured["viewportWidth"], measured)
            self.assertGreaterEqual(measured["height"], 36, measured)
            self.assertEqual(measured["clippedBy"], [], measured)
            self.assertTrue(measured["hit"], measured)
            self.assertFalse(measured["disabled"], measured)
            self.assertEqual(measured["background"], measured["accent"], measured)
            self.assertEqual(measured["duplicateIds"], [], measured)
        return measured

    def fill_structured_decision(self, scope, prefix):
        for index, field in enumerate(STRUCTURED_DECISION["fields"]):
            value = STRUCTURED_DECISION["values"][field["id"]]
            if field["type"] == "boolean" or field["type"] == "rating" and field["max"] - field["min"] <= 12:
                text = ("Yes" if value else "No") if field["type"] == "boolean" else str(value)
                scope.get_by_role("button", name=f"{field['label']}: {text}", exact=True).click()
            elif field["type"] == "select":
                scope.locator(f"[id='{prefix}-field-{index}']").select_option(label=value)
            else:
                scope.locator(f"[id='{prefix}-field-{index}']").fill(str(value))

    def test_seventeen_field_decision_answers_from_the_conversation_and_the_asks_view(self):
        # A new workspace offers Jev setup in a card over the conversation's lower edge; the user has passed it.
        JevSettings(self.store.database_path).configure({"action": "dismiss"})
        origin, browser = self.start_workspace()
        artifact = os.environ.get("STRUCTURED_ASK_ARTIFACTS")
        measurements = {}
        for name, viewport, phone in (("desktop", {"width": 1280, "height": 800}, False), ("phone", {"width": 390, "height": 844}, True)):
            with self.subTest(viewport=name):
                context = browser.new_context(viewport=viewport, is_mobile=phone, has_touch=phone)
                page = context.new_page()
                failures = []; page.on("pageerror", lambda error: failures.append(str(error)))
                question = STRUCTURED_DECISION["question"]
                ask = self.store.asks.create(self.thread, f"{question} ({name}, conversation)", blocking=True,
                                             context=STRUCTURED_DECISION["context"], fields=STRUCTURED_DECISION["fields"])
                self.assertEqual((ask["kind"], ask["options"]), ("decision", []))
                page.goto(origin + "#" + self.thread)
                strip = page.locator("#thread-asks")
                strip.locator(".ask-field").last.wait_for(state="attached")
                self.assertEqual(page.evaluate("document.body.classList.contains('mobile-chat')"), phone)
                self.assertEqual(strip.locator(".ask-field").count(), 17)
                answer = strip.get_by_role("button", name="Answer", exact=True)
                self.assertEqual(answer.count(), 1)
                page.locator(".ask-context-toggle").first.wait_for()
                measurements[f"{name}-conversation-clamped"] = self.assertAnswerUsable(answer, f"{name} clamped")
                # The fields scroll beneath a stationary Answer.
                fields = strip.locator(".ask-fields")
                self.assertGreater(fields.evaluate("node => node.scrollHeight - node.clientHeight"), 0)
                fields.evaluate("node => node.scrollTop = node.scrollHeight")
                self.assertAnswerUsable(answer, f"{name} clamped, last field")
                if artifact:
                    Path(artifact).mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(Path(artifact) / f"conversation-{name}-clamped.png"), animations="disabled")

                # Required fields are reported in place; the ask stays open.
                answer.click()
                self.assertEqual(strip.locator(".ask-field-error:visible").count(), 3)
                self.assertEqual(self.store.asks.get(ask["id"])["status"], "open")
                measurements[f"{name}-conversation-invalid"] = self.assertAnswerUsable(answer, f"{name} after validation")

                # With the whole rationale open the row scrolls as one, and Answer stays pinned at its bottom.
                # On a phone the press that ends editing holds the strip's height until it is released.
                strip.locator(".ask-context-toggle").click()
                self.assertEqual(strip.locator(".ask-context-toggle").text_content(), "Less")
                page.wait_for_function("() => !document.getElementById('thread-asks').classList.contains('thread-asks-held')")
                row = strip.locator(".ask-row:not(.ask-row-folded)")
                for position in ("0", "node.scrollHeight / 2", "node.scrollHeight"):
                    row.evaluate(f"node => node.scrollTop = {position}")
                    state = f"{name} expanded at {position}"
                    measurements[f"{name}-conversation-expanded-{position}"] = self.assertAnswerUsable(answer, state)
                    edges = row.evaluate("""row => {
                      const entry = row.querySelector('.ask-entry').getBoundingClientRect(), box = row.getBoundingClientRect();
                      const last = row.querySelector('.ask-field:last-child').getBoundingClientRect();
                      return {gap: box.bottom - entry.bottom, lastFieldBottom: last.bottom, entryTop: entry.top,
                              atEnd: row.scrollTop + row.clientHeight >= row.scrollHeight - 1};
                    }""")
                    with self.subTest(state=state):
                        # The pinned row is flush with the strip's edge: nothing shows beneath Answer.
                        self.assertLessEqual(abs(edges["gap"]), 1, edges)
                        if edges["atEnd"]:
                            self.assertLessEqual(edges["lastFieldBottom"], edges["entryTop"] + 1, edges)
                if artifact:
                    page.screenshot(path=str(Path(artifact) / f"conversation-{name}-expanded.png"), animations="disabled")
                strip.locator(".ask-context-toggle").click()

                self.fill_structured_decision(strip, f"thread-ask-{ask['id']}")
                measurements[f"{name}-conversation-filled"] = self.assertAnswerUsable(answer, f"{name} filled")
                answer.click()
                page.wait_for_function("() => document.getElementById('thread-asks').hidden")
                saved = self.store.asks.get(ask["id"])
                self.assertEqual((saved["status"], saved["resolution"]), ("resolved", "answered"))
                self.assertEqual(saved["values"], STRUCTURED_DECISION["values"])

                # The asks view, opened over the same conversation, resolves the same shape of ask.
                ask = self.store.asks.create(self.thread, f"{question} ({name}, asks view)", blocking=True,
                                             context=STRUCTURED_DECISION["context"], fields=STRUCTURED_DECISION["fields"])
                page.wait_for_function("() => document.getElementById('open-asks-view')?.onclick")
                page.locator("#open-asks-view").evaluate("node => node.click()")
                view = page.locator(f"#asks-dialog .ask-row[data-id='{ask['id']}']")
                view.locator(".ask-field").last.wait_for()
                strip.locator(".ask-field").last.wait_for(state="attached")
                answer = view.get_by_role("button", name="Answer", exact=True)
                answer.scroll_into_view_if_needed()
                measurements[f"{name}-asks-view"] = self.assertAnswerUsable(answer, f"{name} asks view")
                answer.click()
                self.assertEqual(view.locator(".ask-field-error:visible").count(), 3)
                self.fill_structured_decision(view, f"ask-{ask['id']}")
                answer.scroll_into_view_if_needed()
                self.assertAnswerUsable(answer, f"{name} asks view filled")
                if artifact:
                    page.screenshot(path=str(Path(artifact) / f"asks-view-{name}.png"), animations="disabled")
                answer.click()
                page.locator("#asks-dialog .asks-empty").wait_for()
                saved = self.store.asks.get(ask["id"])
                self.assertEqual((saved["status"], saved["resolution"]), ("resolved", "answered"))
                self.assertEqual(saved["values"], STRUCTURED_DECISION["values"])
                self.assertFalse(failures)
                context.close()
        if artifact:
            (Path(artifact) / "answer-measurements.json").write_text(json.dumps(measurements, indent=2) + "\n")

    def test_daily_retro_renders_and_submits_on_mobile_and_desktop(self):
        origin, browser = self.start_workspace()
        for width, theme in ((390, "light"), (1280, "dark")):
            with self.subTest(width=width):
                ask = self.store.asks.create(self.thread, f"Daily Retro {width}", blocking=True, fields=DAILY_RETRO)
                page = browser.new_page(viewport={"width": width, "height": 950}, color_scheme=theme)
                failures = []; page.on("pageerror", lambda error: failures.append(str(error)))
                artifact = os.environ.get("STRUCTURED_ASK_ARTIFACTS")
                baseline = os.environ.get("STRUCTURED_ASK_BASELINE")
                if artifact and baseline:
                    source = subprocess.check_output(["git", "show", baseline + ":plugins/agent-coord/scripts/agent_coord/web/dist/app.js"], cwd=Path(__file__).resolve().parents[1])
                    page.route("**/dist/app.js*", lambda route: route.fulfill(body=source, content_type="text/javascript"))
                    page.goto(origin)
                    page.wait_for_function("() => document.getElementById('open-asks-view')?.onclick")
                    page.locator("#open-asks-view").evaluate("node => node.click()")
                    page.locator("#asks-dialog .ask-resolve").wait_for()
                    page.screenshot(path=str(Path(artifact) / f"ribbon-field-{width}-before.png"), full_page=True)
                    page.unroute("**/dist/app.js*")
                page.goto(origin)
                page.wait_for_function("() => document.getElementById('open-asks-view')?.onclick")
                page.locator("#open-asks-view").evaluate("node => node.click()")
                form = page.locator("#asks-dialog .ask-resolve")
                form.locator(".ask-field").last.wait_for()
                self.assertEqual(form.locator(".ask-field").count(), 10)
                self.assertEqual(form.locator('input[type="range"]').count(), 1)
                self.assertEqual(form.get_by_label("Vyvanse dose mg", exact=True).input_value(), "50")
                self.assertEqual(form.get_by_label("Vyvanse % taken", exact=True).input_value(), "")
                form.get_by_role("button", name="Energy: 8", exact=True).click()
                form.get_by_role("button", name="Energy: 8", exact=True).click()
                self.assertEqual(form.get_by_role("button", name="Energy: 8", exact=True).get_attribute("aria-pressed"), "false")
                for label, value in (("Went well", DAILY_VALUES["went_well"]), ("Vyvanse time", "08:30"), ("Notes / deliverable shipped", DAILY_VALUES["notes"])):
                    form.get_by_label(label, exact=True).fill(value)
                for name, value in (("Energy", 8), ("Focus", 7), ("Mood", 9)):
                    form.get_by_role("button", name=f"{name}: {value}", exact=True).click()
                form.get_by_label("Vyvanse % taken", exact=True).fill("100")
                form.get_by_role("button", name="Real food with Vyvanse: No", exact=True).click()
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                artifact = os.environ.get("STRUCTURED_ASK_ARTIFACTS")
                if artifact:
                    Path(artifact).mkdir(parents=True, exist_ok=True)
                    form.get_by_role("button", name="Answer", exact=True).scroll_into_view_if_needed()
                    page.mouse.move(0, 0)
                    page.screenshot(path=str(Path(artifact) / f"ribbon-field-{width}-bottom.png"), full_page=True, animations="disabled")
                    page.locator("#asks-dialog").evaluate("node => node.scrollTop = 0")
                    page.screenshot(path=str(Path(artifact) / f"ribbon-field-{width}.png"), full_page=True, animations="disabled")
                form.get_by_role("button", name="Answer", exact=True).click()
                page.locator("#asks-dialog .asks-empty").wait_for()
                saved = self.store.asks.get(ask["id"])
                self.assertEqual(saved["values"], DAILY_VALUES)
                self.assertEqual(json.loads(self.store.inbox(self.thread, mark_delivered=False)[-1]["body"].split("\n\nValues: ")[1]), DAILY_VALUES)
                self.assertFalse(failures)
                page.close()
