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
from agent_coord.ui import make_ui_server


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class StructuredAskBrowserTests(unittest.TestCase):
    setUp = test_asks.AskAttentionTests.setUp

    def test_daily_retro_renders_and_submits_on_mobile_and_desktop(self):
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        self.addCleanup(worker.join, 2); self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        browser = getattr(driver, os.environ.get("STRUCTURED_ASK_BROWSER", "chromium")).launch()
        self.addCleanup(browser.close)
        for width, theme in ((390, "light"), (1280, "dark")):
            with self.subTest(width=width):
                ask = self.store.asks.create(self.thread, f"Daily Retro {width}", blocking=True, fields=DAILY_RETRO)
                page = browser.new_page(viewport={"width": width, "height": 950}, color_scheme=theme)
                failures = []; page.on("pageerror", lambda error: failures.append(str(error)))
                origin = f"http://127.0.0.1:{server.server_address[1]}/"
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
