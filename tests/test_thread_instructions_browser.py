"""In the actual workspace, New Session offers thread instructions beside Folder, and a bound
thread shows its fixed instructions read-only, on a desktop and a phone, in light and dark themes."""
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
from test_browser_providers import claude_factory
from agent_coord import instruction_bindings
from agent_coord.jev_settings import JevSettings
from agent_coord.ui import make_ui_server

TEXT = "You review changes for correctness and test coverage. Don't edit files."
VIEWPORTS = {
    "desktop": {"viewport": {"width": 1280, "height": 860}},
    "phone": {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True},
}


@unittest.skipUnless(sync_playwright, "Playwright is required for browser verification")
class ThreadInstructionsBrowserTests(unittest.TestCase):
    def setUp(self):
        instruction_bindings.forget()
        self.addCleanup(instruction_bindings.forget)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / ".git").mkdir()
        (self.root / "AGENTS.md").write_text("Shared rules.")
        (self.root / "CLAUDE.md").write_text("Claude rules.")
        agents = self.root / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "reviewer.md").write_text("---\nname: reviewer\ndescription: Reviews changes.\n---\nReview only.\n")
        environment = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "claude-config")})
        environment.start()
        self.addCleanup(environment.stop)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, claude_factory=claude_factory)
        self.addCleanup(self.sessions.close)
        self.bound = self.sessions.create({"client": "claude", "name": "Review pass", "cwd": str(self.root),
                                           "system_instructions": TEXT, "primary_agent": "reviewer"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.bound))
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

    def capture(self, page, name):
        artifacts = os.environ.get("THREAD_INSTRUCTIONS_ARTIFACTS")
        if artifacts:
            Path(artifacts).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(artifacts) / f"{name}.png"), animations="disabled")

    def page(self, browser, origin, scheme, options, fragment=""):
        context = browser.new_context(color_scheme=scheme, **options)
        self.addCleanup(context.close)
        page = context.new_page()
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(origin + fragment)
        return page, failures

    def open_editor(self, browser, origin, options):
        page, failures = self.page(browser, origin, "light", options)
        page.set_default_timeout(10000)
        page.locator("#welcome-new").wait_for()
        page.evaluate("NewSessionDefaults.write({client: 'codex', model: null, effort: null, yolo: false})")
        page.locator("#welcome-new").click()
        project = self.root / "project"
        project.mkdir(exist_ok=True)
        page.locator("#draft-working-directory").click()
        page.locator("#folder-path").fill(str(project))
        page.locator("#folder-submit").click()
        page.locator("#folder-dialog").wait_for(state="hidden")
        page.locator("#draft-instructions").click()
        page.locator(".instruction-editor textarea").wait_for()
        return page, failures

    def choose_device_file(self, page, data):
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="Choose file…").click()
        chooser.value.set_files({"name": "instructions.md", "mimeType": "text/markdown", "buffer": data})

    def test_file_contents_reach_new_thread_verbatim(self):
        origin, browser = self.start_workspace()
        source = self.root / ".shared" / "review notes.md"
        source.parent.mkdir()
        # A link beside its folder's other files, as ~/.claude/CLAUDE.md can be.
        link = self.root / ".client" / "CLAUDE.md"
        link.parent.mkdir()
        link.symlink_to(source)
        tablet = {"viewport": {"width": 834, "height": 1194}, "is_mobile": True, "has_touch": True}
        self.sessions.rpc.fast_turn = True
        for device in ("mac", "ipad"):
            for method in ("path", "path and save", "linked path", "picker"):
                with self.subTest(device=device, method=method):
                    content = f"  Review {device} {method}.\r\n\tUse café examples.\n"
                    page, failures = self.open_editor(browser, origin, tablet if device == "ipad" else VIEWPORTS["desktop"])
                    dialog = page.locator(".instruction-editor")
                    if method != "picker":
                        source.write_bytes(content.encode())
                        dialog.get_by_label("Mac file path").fill(str(link if method == "linked path" else source))
                        if method != "path and save":
                            dialog.get_by_role("button", name="Load").click()
                    else:
                        self.choose_device_file(page, content.encode())
                    save = dialog.get_by_role("button", name="Save")
                    if method != "path and save":
                        page.wait_for_function("() => document.querySelector('.instruction-editor textarea').value.length > 0")
                        self.assertEqual(dialog.locator("textarea").input_value(), content.replace("\r\n", "\n"))
                    save.click()
                    dialog.wait_for(state="detached")
                    source.unlink(missing_ok=True)
                    page.locator("#draft-instructions", has_text="Custom instructions").click()
                    save.click()
                    page.locator("#message").fill("Review the changes.")
                    with page.expect_response(lambda response: response.url.endswith("/api/browser/sessions")
                                              and response.request.method == "POST") as creation:
                        with page.expect_response(lambda response: response.url.endswith("/messages")
                                                  and response.request.method == "POST") as sent:
                            page.locator("#send").click()
                    self.assertTrue(sent.value.ok)
                    session = creation.value.json()["session"]
                    self.assertEqual(session["cwd"], str(self.root / "project"))
                    with self.store.reading(), self.store._connection() as db:
                        stored = db.execute("SELECT instruction_text FROM thread_instruction_bindings WHERE thread_id = ?",
                                            (session["thread_id"],)).fetchone()
                    self.assertEqual(stored[0], content)
                    self.assertEqual(failures, [])
                    page.context.close()

    def test_invalid_files_preserve_current_text(self):
        origin, browser = self.start_workspace()
        page, failures = self.open_editor(browser, origin, VIEWPORTS["desktop"])
        dialog = page.locator(".instruction-editor")
        dialog.locator("textarea").fill(TEXT)
        source = self.root / "instructions.md"
        path = dialog.get_by_label("Mac file path")
        error = dialog.locator("#instruction-file-error")
        for data, expected in ((None, "Cannot access"), (b"x" * 32769, "too large"),
                               (b"abc\x00", "UTF-8"), (b"\xff", "UTF-8"), (b"  ", "empty")):
            with self.subTest(expected=expected):
                if data is not None:
                    source.write_bytes(data)
                path.fill(str(source))
                path.press("Enter")
                error.wait_for()
                self.assertIn(expected, error.inner_text())
                self.assertEqual(dialog.locator("textarea").input_value(), TEXT)
                dialog.get_by_role("button", name="Save").click()
                error.wait_for()
                self.assertTrue(dialog.is_visible())
                self.assertEqual(dialog.locator("textarea").input_value(), TEXT)
                path.fill("")
                if data is not None:
                    self.choose_device_file(page, data)
                    error.wait_for()
                    self.assertIn(expected, error.inner_text())
                    self.assertEqual(dialog.locator("textarea").input_value(), TEXT)
        self.assertEqual(failures, [])

    def test_superseded_instruction_reads(self):
        origin, browser = self.start_workspace()
        for change in ("home", "return", "draft", "modal", "second read"):
            with self.subTest(change=change):
                page, failures = self.page(browser, origin, "light", VIEWPORTS["desktop"], "#" + self.bound)
                page.locator("#status-instructions").wait_for()
                result = page.evaluate("""async change => {
                    const trigger = document.getElementById("status-instructions");
                    const id = state.selected;
                    const viewer = state.threadInstructions;
                    const original = viewer.api;
                    let release;
                    viewer.api = () => new Promise(resolve => { release = resolve });
                    const pending = trigger.onclick();
                    viewer.api = original;
                    if (change === "home" || change === "return") goHome();
                    if (change === "return") await select(id);
                    if (change === "draft") await newSession();
                    if (change === "modal") document.getElementById("settings-dialog").showModal();
                    if (change === "second read") await trigger.onclick();
                    const focused = document.activeElement;
                    release({session: {instruction_binding: {
                        has_system_instructions: true, system_instructions: "obsolete"
                    }}});
                    await pending;
                    return [focused === document.activeElement,
                        document.querySelector(".thread-instructions-text")?.textContent ?? null];
                }""", change)
                self.assertEqual(result, [True, TEXT if change == "second read" else None])
                self.assertEqual(failures, [])
                page.context.close()

    def test_instruction_header_tracks_landscape_and_agent_identity(self):
        origin, browser = self.start_workspace()
        for agent in (None, "None"):
            with self.subTest(agent=agent):
                page, failures = self.page(browser, origin, "dark", VIEWPORTS["desktop"], "#" + self.bound)
                pinned = page.locator("#status-instructions")
                pinned.wait_for()
                binding = {"primary_agent": agent, "has_system_instructions": True, "system_instructions": TEXT}
                page.route("**/sessions/*?limit=1", lambda route: route.fulfill(json={"session": {
                    "instruction_binding": binding}}))
                pinned.click()
                viewer = page.get_by_role("dialog", name="Thread instructions", exact=True)
                group = viewer.get_by_role("group", name="Agent" if agent else "No agent", exact=True)
                group.wait_for()
                for width, height in ((844, 390), (320, 568), (568, 320), (1024, 740)):
                    page.set_viewport_size({"width": width, "height": height})
                    compact = height <= 390 and not agent
                    page.wait_for_function("""compact => {
                        const group = document.querySelector(".instruction-viewer [role=group]");
                        return (group.innerText === "No agent") === compact;
                    }""", arg=compact, timeout=3000)
                    self.assertEqual(group.evaluate("e => !!e.closest('header')"), bool(agent) or compact)
                    self.assertEqual(group.locator(":scope > :last-child").inner_text(), agent or "No agent")
                    self.assertEqual(group.inner_text().count("No agent"), 0 if agent else 1)
                    if not compact:
                        self.assertTrue(group.get_by_text("Agent", exact=True).is_visible())
                    self.assertEqual(viewer.get_by_role("region", name="System instructions").text_content(), TEXT)
                self.assertEqual(failures, [])
                page.context.close()

    def test_bound_instruction_lines_on_tablet(self):
        origin, browser = self.start_workspace()
        page, failures = self.page(browser, origin, "light", VIEWPORTS["desktop"], "#" + self.bound)
        pinned = page.locator("#status-instructions")
        pinned.wait_for()
        content = "\n".join(f"Review item {number}" for number in range(70))
        binding = {"primary_agent": "reviewer", "has_system_instructions": True, "system_instructions": content}
        page.route("**/sessions/*?limit=1", lambda route: route.fulfill(json={"session": {
            "instruction_binding": binding}}))
        pinned.click()
        text = page.get_by_role("region", name="System instructions", exact=True)
        self.assertEqual(text.text_content(), content)
        for height in (1024, 1000, 1040):
            page.set_viewport_size({"width": 768, "height": height})
            page.wait_for_function("""() => {
                const text = document.querySelector(".thread-instructions-text");
                const bottom = text.getBoundingClientRect().bottom;
                const range = document.createRange();
                range.selectNodeContents(text);
                const visible = [...range.getClientRects()].filter(r => r.width && r.top < bottom);
                return visible.length > 0 && visible.every(r => r.bottom <= bottom);
            }""", timeout=3000)
        text.press("End")
        page.locator(".thread-instructions-heading").get_by_text("End", exact=True).wait_for()
        self.assertTrue(text.evaluate("e => e.scrollTop + e.clientHeight >= e.scrollHeight - 1"))
        self.assertEqual(failures, [])

    def test_bound_agent_identity_and_verbatim_reuse(self):
        origin, browser = self.start_workspace()
        cases = (
            (None, "  Café\r\n\t<literal>\r\n", True, "New draft with instructions"),
            ("None", "  Café\r\n\t<literal>\r\n", True, "New draft with agent and instructions"),
            ("reviewer", "Café\n  <literal>", True, "New draft with agent and instructions"),
            (None, "Café\n\t<literal>", True, "New draft with instructions"),
            ("reviewer", "Café  guide\n<literal>", False, "New draft with agent and instructions"),
            ("None", None, False, "New draft with agent"),
        )
        for agent, content, fixed_width, action in cases:
            with self.subTest(agent=agent, action=action, fixed_width=fixed_width):
                page, failures = self.page(browser, origin, "light", VIEWPORTS["desktop"], "#" + self.bound)
                pinned = page.locator("#status-instructions")
                pinned.wait_for()
                binding = {"primary_agent": agent, "has_system_instructions": content is not None}
                if content:
                    binding["system_instructions"] = content
                page.route("**/sessions/*?limit=1", lambda route: route.fulfill(json={"session": {
                    "instruction_binding": binding}}))
                pinned.click()
                dialog = page.locator(".thread-instructions-dialog")
                group = dialog.get_by_role("group", name="Agent" if agent else "No agent", exact=True)
                self.assertEqual(group.locator(":scope > :last-child").inner_text(), agent or "No agent")
                expected = {}
                text = dialog.locator("pre")
                if content:
                    self.assertEqual(text.text_content(), content)
                    self.assertEqual(text.locator("*").count(), 0)
                    family = "--font-mono" if fixed_width else "--font-sans"
                    self.assertTrue(text.evaluate("""(element, token) => {
                        const style = getComputedStyle(element);
                        return style.fontFamily.startsWith(style.getPropertyValue(token).trim().split(",")[0])
                            && style.fontSize === "16px" && style.lineHeight === "24px";
                    }""", family))
                    page.set_viewport_size({"width": 320, "height": 568})
                    self.assertEqual(text.evaluate("""element => {
                        const style = getComputedStyle(element);
                        return [style.fontSize, style.lineHeight, element.textContent];
                    }"""), ["16px", "24px", content])
                    expected["system_instructions"] = {"verbatim": content} if content != content.strip() else content
                else:
                    self.assertEqual(text.count(), 0)
                    self.assertTrue(dialog.get_by_text("Not set", exact=True).is_visible())
                reuse = dialog.get_by_role("button", name=action, exact=True)
                settings = "agent and system instructions" if agent and content else (
                    "agent" if agent else "system instructions")
                self.assertEqual(reuse.inner_text(), action)
                self.assertEqual(reuse.get_attribute("aria-description"),
                                 f"Opens an unsent draft with the same {settings}.")
                reuse.click()
                page.wait_for_function("() => state.newSessionDraft?.binding?.system_instructions || "
                                       "state.newSessionDraft?.binding?.primary_agent")
                if agent:
                    expected["primary_agent"] = agent
                self.assertEqual(page.evaluate("state.newSessionDraft.binding"), expected)
                self.assertEqual(page.evaluate("state.newSessionDraft.session.client"), "claude")
                self.assertFalse(page.evaluate("state.newSessionDraft.createdId"))
                self.assertEqual(failures, [])
                page.context.close()

    def test_new_session_instructions_and_bound_thread_inspection(self):
        origin, browser = self.start_workspace()
        for layout, options in VIEWPORTS.items():
            for scheme in ("light", "dark"):
                with self.subTest(layout=layout, scheme=scheme):
                    page, failures = self.page(browser, origin, scheme, options)
                    page.locator("#welcome-new").wait_for()
                    page.evaluate("NewSessionDefaults.write({client: 'claude', model: null, effort: null, yolo: false})")
                    page.locator("#welcome-new").click()
                    trigger = page.locator("#draft-instructions")
                    trigger.wait_for()
                    self.assertEqual(trigger.inner_text(), "Instructions…")
                    if layout == "phone":
                        self.assertGreaterEqual(trigger.bounding_box()["height"], 44)
                    self.capture(page, f"{layout}-{scheme}-new-session")
                    trigger.click()
                    dialog = page.locator(".thread-instructions-dialog")
                    dialog.locator("textarea").wait_for()
                    dialog.locator(".thread-instructions-rules summary").click()
                    self.assertIn("CLAUDE.md", dialog.locator(".thread-instructions-rules").inner_text())
                    dialog.locator("textarea").fill(TEXT)
                    dialog.locator("select").select_option("reviewer")
                    self.capture(page, f"{layout}-{scheme}-dialog")
                    dialog.get_by_role("button", name="Save").click()
                    page.locator("#draft-instructions", has_text="reviewer + instructions").wait_for()
                    self.capture(page, f"{layout}-{scheme}-new-session-set")
                    self.assertEqual(failures, [])

                    page, failures = self.page(browser, origin, scheme, options, "#" + self.bound)
                    if layout == "desktop":
                        pinned = page.locator("#status-instructions")
                        pinned.wait_for()
                        self.assertEqual(pinned.inner_text(), "reviewer + instructions")
                        self.capture(page, f"{layout}-{scheme}-bound-thread")
                        pinned.click()
                    else:
                        page.locator("#timeline").wait_for()
                        page.locator("#status-instructions:not([hidden])").wait_for(state="attached")
                        page.evaluate("document.getElementById('status-instructions').click()")
                    dialog = page.locator(".thread-instructions-dialog")
                    dialog.locator(".thread-instructions-text").wait_for()
                    self.assertEqual(dialog.locator(".thread-instructions-text").text_content(), TEXT)
                    self.assertEqual(dialog.locator("textarea, input, select").count(), 0)
                    self.capture(page, f"{layout}-{scheme}-bound-dialog")
                    reuse = dialog.get_by_role("button", name="New draft with agent and instructions", exact=True)
                    self.assertEqual(reuse.get_attribute("aria-description"),
                                     "Opens an unsent draft with the same agent and system instructions.")
                    reuse.click()
                    page.locator("#draft-instructions", has_text="reviewer + instructions").click()
                    editor = page.locator(".instruction-editor")
                    self.assertEqual(editor.locator("textarea").input_value(), TEXT)
                    self.assertEqual(editor.locator("select").input_value(), "reviewer")
                    editor.locator("select").select_option("")
                    editor.locator("textarea").fill("Draft only")
                    editor.get_by_role("button", name="Save", exact=True).click()
                    self.assertEqual(page.evaluate("state.newSessionDraft.binding"),
                                     {"system_instructions": "Draft only"})
                    self.assertFalse(page.evaluate("state.newSessionDraft.createdId"))
                    original = instruction_bindings.detail(self.store, self.bound)
                    self.assertEqual(original["system_instructions"], TEXT)
                    self.assertEqual(original["primary_agent"], "reviewer")
                    self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
