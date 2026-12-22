"use strict";

const assert = require("node:assert/strict");
const {test} = require("node:test");
const {readFileSync, mkdirSync} = require("node:fs");
const {resolve} = require("node:path");
let webkit;
try { ({webkit} = require("../demo/node_modules/playwright")); } catch { /* Optional browser dependency. */ }
const web = resolve(__dirname, "../plugins/agent-coord/scripts/agent_coord/web");

test("conversation tabs use the full header width and keep Inbox reachable", {skip: !webkit}, async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage();
    const markup = readFileSync(resolve(web, "index.html"), "utf8")
      .replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, "")
      .replace(/<link\b[^>]*>/g, "");
    await page.setContent(markup);
    await page.addStyleTag({path: resolve(web, "dist/app.css")});
    await page.addScriptTag({path: resolve(web, "thread-groups.js")});
    await page.addScriptTag({path: resolve(web, "working-set.js")});
    await page.addScriptTag({path: resolve(web, "views.js")});
    await page.addScriptTag({path: resolve(web, "thread-tabs.js")});
    await page.evaluate(() => {
      document.body.classList.add("sidebar-collapsed");
      document.querySelector("#welcome").hidden = true;
      document.querySelector("#conversation").hidden = false;
      const strip = document.querySelector(".conversation-tab-strip");
      document.querySelector(".conversation-head").prepend(strip);
      const tabs = new ThreadTabs({document, container: document.querySelector("#conversation-tabs"),
        onSelect() {}, onRename() {}});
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
