"use strict";

const assert = require("node:assert/strict");
const {test} = require("node:test");
const {readFileSync, mkdirSync} = require("node:fs");
const {resolve} = require("node:path");
let webkit;
try { ({webkit} = require("../demo/node_modules/playwright")); } catch { /* Optional browser dependency. */ }
const web = resolve(__dirname, "../plugins/agent-coord/scripts/agent_coord/web");

async function preparePage(page) {
  const markup = readFileSync(resolve(web, "index.html"), "utf8")
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, "")
    .replace(/<link\b[^>]*>/g, "");
  await page.setContent(markup);
  await page.addStyleTag({path: resolve(web, "dist/app.css")});
  for (const script of ["thread-groups.js", "working-set.js", "views.js", "thread-tabs.js", "thread-actions.js"]) {
    await page.addScriptTag({path: resolve(web, script)});
  }
  await page.evaluate(() => {
    document.body.classList.add("sidebar-collapsed");
    document.querySelector("#welcome").hidden = true;
    document.querySelector("#conversation").hidden = false;
    document.querySelector(".conversation-head").prepend(document.querySelector(".conversation-tab-strip"));
  });
}

test("conversation tabs use the full header width and keep Inbox reachable", {skip: !webkit}, async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage();
    await preparePage(page);
    await page.evaluate(() => {
      const tabs = new ThreadTabs({document, container: document.querySelector("#conversation-tabs"),
        onSelect() {}});
      tabs.setProject("/workspace");
      for (let i = 0; i < 12; i++) tabs.open({thread_id: `thread-${i}`, title: `Conversation ${i} with a long title`});
    });
    for (const theme of ["light", "dark"]) {
      await page.evaluate(theme => document.documentElement.dataset.theme = theme, theme);
      for (const width of [2560, 1440, 1024]) {
        await page.setViewportSize({width, height: 900});
        for (const draft of [false, true]) {
          await page.evaluate(draft => document.querySelector("#conversation").classList.toggle("session-draft", draft), draft);
          const geometry = await page.evaluate(() => {
            const header = document.querySelector(".conversation-head").getBoundingClientRect();
            const strip = document.querySelector(".conversation-tab-strip").getBoundingClientRect();
            const inbox = document.querySelector(".overview-tab").getBoundingClientRect();
            const hit = document.elementFromPoint(inbox.left + inbox.width / 2, inbox.top + inbox.height / 2);
            return {leftInset: strip.left - header.left, rightInset: header.right - strip.right,
              controlsWidth: document.querySelector(".conversation-controls").getBoundingClientRect().width,
              inboxReachable: !!hit?.closest(".overview-tab"), inboxWidth: inbox.width};
          });
          if (process.env.RF_TAB_SCREENSHOTS && width === 2560 && !draft) {
            mkdirSync(process.env.RF_TAB_SCREENSHOTS, {recursive: true});
            await page.screenshot({path: resolve(process.env.RF_TAB_SCREENSHOTS, `conversation-${theme}.png`)});
          }
          assert.ok(geometry.leftInset < 1, JSON.stringify({width, draft, ...geometry}));
          assert.ok(geometry.rightInset <= geometry.controlsWidth + 8, JSON.stringify({width, draft, ...geometry}));
          assert.ok(geometry.inboxWidth > 0 && geometry.inboxReachable, JSON.stringify({width, draft, ...geometry}));
        }
      }
    }
  } finally { await browser.close(); }
});

test("conversation tabs share typography and rename inline by gesture or menu", {skip: !webkit}, async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1100, height: 700}});
    await preparePage(page);
    await page.evaluate(() => {
      document.documentElement.dataset.theme = "dark";
      window.renames = [];
      const container = document.querySelector("#conversation-tabs");
      const tabs = window.tabs = new ThreadTabs({document, container,
        threadActions: createThreadActions(document, window),
        onSelect: id => tabs.selectConversation(id, id),
        onRename: (id, title) => { window.renames.push([id, title]); },
      });
      tabs.setProject("/workspace");
      tabs.open({thread_id: "rook", title: "Rook"});
      tabs.open({thread_id: "diagnosis", title: "Rook wake volume diagnosis"});
      tabs.open({thread_id: "adaptive", title: "Adaptive Home casting verification"});
    });
    const adaptive = page.locator('[data-thread-tab="adaptive"]');
    const rook = page.locator('[data-thread-tab="rook"]');
    const editor = page.getByRole("textbox", {name: "Conversation title"});
    const styles = tab => tab.evaluate(el => {
      const {fontFamily, fontSize, fontWeight} = getComputedStyle(el);
      return {fontFamily, fontSize, fontWeight};
    });
    assert.deepEqual(await styles(adaptive), await styles(rook));
    assert.notEqual(await adaptive.evaluate(el => getComputedStyle(el.parentElement).borderBottomColor),
      await rook.evaluate(el => getComputedStyle(el.parentElement).borderBottomColor));
    assert.equal(await page.getByRole("button", {name: "Rename conversation", exact: true}).count(), 0);
    const screenshots = process.env.RF_TAB_SCREENSHOTS;
    if (screenshots) {
      mkdirSync(screenshots, {recursive: true});
      await page.screenshot({path: resolve(screenshots, "conversation-tabs-dark.png")});
    }
    await adaptive.click();
    assert.equal(await editor.count(), 0);
    await adaptive.dblclick();
    await editor.fill("Adaptive Home verification");
    await page.evaluate(() => tabs.update([{thread_id: "rook", title: "Rook", response_state: "working"}]));
    assert.equal(await editor.inputValue(), "Adaptive Home verification");
    assert.equal(await editor.evaluate(el => document.activeElement === el), true);
    if (screenshots) await page.screenshot({path: resolve(screenshots, "conversation-tabs-editing.png")});
    await editor.press("Enter");
    await adaptive.getByText("Adaptive Home verification").waitFor();
    assert.deepEqual(await page.evaluate(() => renames), [["adaptive", "Adaptive Home verification"]]);
    assert.equal(await adaptive.evaluate(el => document.activeElement === el), true);

    await rook.click({button: "right"});
    const menu = page.getByRole("menu", {name: "Thread options · Rook"});
    await menu.getByRole("menuitem", {name: "Rename"}).waitFor();
    if (screenshots) await page.screenshot({path: resolve(screenshots, "conversation-tabs-context-menu.png")});
    await menu.getByRole("menuitem", {name: "Rename"}).click();
    assert.equal(await editor.inputValue(), "Rook");
    await editor.fill("Unsaved title");
    await editor.press("Escape");
    assert.equal(await rook.textContent(), "Rook");
    assert.equal(await adaptive.getAttribute("aria-selected"), "true");
    await rook.press("Shift+F10");
    await menu.getByRole("menuitem", {name: "Rename"}).press("Enter");
    await editor.fill("Rook status");
    await editor.blur();
    await page.getByRole("tab", {name: "Rook status"}).waitFor();

    await rook.dblclick();
    assert.equal(await editor.inputValue(), "Rook status");
    await editor.press("Escape");
    assert.equal(await rook.getAttribute("aria-selected"), "true");
    assert.deepEqual(await page.evaluate(() => renames), [["adaptive", "Adaptive Home verification"], ["rook", "Rook status"]]);
  } finally { await browser.close(); }
});
