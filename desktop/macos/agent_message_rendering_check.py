#!/usr/bin/env python3
"""Check watchdog alert cards (stalled, unattended approval, failed turn) in WKWebView.

The page serves the real bundled stylesheet and agent-messages.js under the
real HTTP content policy, from an isolated temporary database. It renders the
three watchdog alerts and a malformed alert, then verifies in WebKit: the
attention or failure colour of each title, WCAG AA contrast of every visible
text, the card and guidance disclosures, the clickable agent link, the event
row popover, and the safe fallback for unreadable alert text.
"""
from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[2]

PAGE = '''<!doctype html><html data-theme="THEME"><head><meta charset="utf-8">
<link rel="stylesheet" href="/dist/app.css"><script src="/agent-messages.js"></script>
<style>body { margin: 24px; background: var(--paper); color: var(--ink); } #timeline { max-width: 760px; }</style>
</head><body><main id="timeline"></main>
<script>
(async () => {
  const theme = document.documentElement.dataset.theme;
  const failures = [];
  const verify = (condition, message) => { if (!condition) failures.push(message); return condition; };
  const frame = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  // A closed disclosure keeps its content's layout box in WebKit; checkVisibility sees the fold.
  const visible = element => { const box = element.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && element.checkVisibility({visibilityProperty: true, contentVisibilityAuto: true}); };
  const watchdog = (event, values) => JSON.stringify({event, source: 'runtime',
    stage: event === 'app_agent_turn_failed' ? 'failed_turn' : 'watchdog', session_id: 'child id', turn_id: 'turn-4',
    incident_id: 12, sequence: 2, url: '/#child%20id',
    guidance: 'Review this exact turn and its last confirmed progress. No reply is required.', ...values});
  const alerts = {
    app_agent_stalled: watchdog('app_agent_stalled', {classification: 'stalled', inactivity_seconds: 840,
      detail: 'No provider events for 14 minutes.', actionable_inbox_count: 2, oldest_actionable_age_seconds: 300,
      user_escalated: true}),
    app_agent_unattended_approval: watchdog('app_agent_unattended_approval', {classification: 'waiting_for_approval',
      inactivity_seconds: 720, sequence: 1, detail: 'Claude is waiting for approval: Bash rm -rf build'}),
    app_agent_turn_failed: watchdog('app_agent_turn_failed', {classification: 'failed_turn', unrecovered_seconds: 7500,
      detail: 'Provider stream ended unexpectedly.', agent_owned_work: ['2 queued actionable requests'],
      recovery: 'agent-coord thread resume --session-id child --expected-turn-id turn-4'}),
  };
  const message = (id, thread_id, body) => ({id, direction: 'received', created_at: 1796890000, thread_id, body,
    status: 'Delivered', counterpart: {session_id: 'child id', title: 'Share sheet worker', available: true}});
  const titleOf = id => id === 'child id' ? 'Share sheet worker' : null;
  const opened = [];
  const open = (thread, messageId) => opened.push([thread, messageId]);
  const timeline = document.getElementById('timeline');
  let id = 50;
  for (const [event, body] of Object.entries(alerts))
    timeline.append(AgentMessages.card(document, message(++id, 'app-agent-stall:12:' + id, body), {titleOf, open}));
  timeline.append(AgentMessages.card(document, message(++id, 'app-agent-stall:12:' + id, '{unparsed'), {titleOf, open}));
  const delivery = '[Automatic Agent Coord message delivery — not a human message]\\n' +
    'Handle the coordination messages supplied here.\\n' + JSON.stringify({id: 90, sender_session_id: 'child id',
      sender_name: 'Share sheet worker', classification: 'action_required', thread_id: 'app-agent-stall:12:90',
      reply_required: false, body: alerts.app_agent_unattended_approval});
  const prompt = AgentMessages.automaticPrompt({type: 'userMessage', content: [{type: 'text', text: delivery}]});
  verify(prompt?.kind === 'event', 'An uncarded watchdog delivery is not recognised as an event.');
  const row = AgentMessages.promptRow(document, prompt, {titleOf});
  timeline.append(row);
  await frame();

  // Theme and role colours resolve from the real tokens.
  const probe = document.createElement('span');
  document.body.append(probe);
  // Alert titles take their role colour mixed toward ink (agent-messages.css).
  const resolved = token => { probe.style.color = 'color-mix(in srgb, var(' + token + ') 85%, var(--ink))'; return getComputedStyle(probe).color; };
  const paper = getComputedStyle(document.body).backgroundColor;
  verify(theme === 'dark' ? paper === 'rgb(18, 18, 21)' : paper === 'rgb(245, 245, 244)', 'Unexpected ' + theme + ' paper ' + paper);
  const cards = [...timeline.querySelectorAll('article.agent-message')];
  verify(cards.length === 4, 'Expected four cards, found ' + cards.length);
  for (const card of cards.slice(0, 3)) {
    const event = card.dataset.event;
    verify(card.classList.contains('agent-message-alert'), event + ' is not marked as an alert.');
    const title = card.querySelector('.agent-message-event-title');
    const role = event === 'app_agent_turn_failed' ? '--danger' : '--warm';
    verify(title && visible(title) && getComputedStyle(title).color === resolved(role),
      event + ' title does not use ' + role + ': ' + (title && getComputedStyle(title).color));
    verify(getComputedStyle(title).fontWeight >= 600, event + ' title is not semibold.');
    const preview = card.querySelector('.agent-message-preview');
    verify(visible(preview) && preview.textContent.includes('Share sheet worker'), event + ' preview omits the agent.');
    verify(!/[{}]|"event"|undefined|NaN/.test(preview.textContent), event + ' preview shows raw data: ' + preview.textContent);
    const details = card.querySelector('details.agent-message-content');
    verify(!details.open && !visible(card.querySelector('.agent-message-body')), event + ' card starts open.');
  }

  // The disclosure opens on the summary; the open card keeps the alert's title.
  const first = cards[0], details = first.querySelector('details.agent-message-content');
  first.querySelector('summary').click();
  await frame();
  verify(details.open && visible(first.querySelector('.agent-message-body')), 'The stalled card did not open.');
  verify(!visible(first.querySelector('.agent-message-preview')), 'The preview stays visible in an open card.');
  const lead = first.querySelector('.agent-message-body .agent-message-event-title');
  verify(lead && visible(lead) && lead.textContent === 'App agent stalled' && getComputedStyle(lead).color === resolved('--warm'),
    'The open stalled card lost its alert title.');
  // The heading links the watched agent through the workspace's navigation, without toggling the card.
  const link = first.querySelector('.agent-message-heading a.agent-message-peer');
  verify(link && visible(link) && link.textContent === 'Share sheet worker', 'The stalled agent link is not visible.');
  if (link) {
    const box = link.getClientRects()[0];  // A wrapped link's first line box.
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    verify(hit === link || link.contains(hit), 'The agent link is covered at its centre.');
    link.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, button: 0}));
    await frame();
    verify(JSON.stringify(opened) === JSON.stringify([['child id', 51]]), 'The agent link opened ' + JSON.stringify(opened));
    verify(details.open, 'Following the agent link toggled the card.');
  }
  const guidance = first.querySelector('details.agent-message-guidance');
  verify(guidance && !guidance.open, 'Guidance is not folded by default.');
  verify(!visible(guidance.querySelector('p')), 'Folded guidance is visible.');
  guidance.querySelector('summary').click();
  await frame();
  verify(guidance.open && visible(guidance.querySelector('p')), 'Guidance did not open.');
  verify(!first.querySelector('.agent-message-raw').open, 'The event JSON is not folded.');
  // The approval card stays folded, so its preview and title colour remain in view.
  const failed = cards[2];
  failed.querySelector('summary').click();
  failed.querySelector('details.agent-message-guidance summary').click();
  await frame();
  verify(visible(failed.querySelector('.agent-message-guidance code')), 'The failed-turn recovery command is not visible.');

  // An unreadable alert keeps its exact text and no alert styling.
  const fallback = cards[3];
  verify(!fallback.classList.contains('agent-message-alert') && !fallback.querySelector('.agent-message-event-title'),
    'A malformed alert was styled as an alert.');
  fallback.querySelector('summary').click();
  await frame();
  verify(fallback.querySelector('.agent-message-body').textContent === '{unparsed', 'A malformed alert lost its text.');

  // The event row opens a popover that links the agent.
  const trigger = row.querySelector('.agent-coord-row-trigger'), panel = row.querySelector('.agent-coord-popover');
  verify(row.querySelector('.agent-coord-row-detail').textContent.startsWith('App agent needs approval · Share sheet worker'),
    'The event row omits the alert summary.');
  trigger.click();
  await frame();
  const shown = panel.matches(':popover-open') || !panel.hidden;
  verify(shown && visible(panel), 'The event row popover did not open.');
  const fragment = panel.querySelector('a.agent-message-peer');
  verify(fragment?.getAttribute('href') === '/#child%20id' && fragment.href === location.origin + '/#child%20id' && visible(fragment),
    'The popover omits the agent link.');

  // Every visible text meets WCAG AA on its composited surface.
  const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1;
  const context = canvas.getContext('2d', {willReadFrequently: true});
  const paint = colors => {
    context.clearRect(0, 0, 1, 1);
    for (const color of colors) { context.fillStyle = 'rgba(0,0,0,0)'; context.fillStyle = color; context.fillRect(0, 0, 1, 1); }
    return [...context.getImageData(0, 0, 1, 1).data];
  };
  const luminance = rgb => {
    const [r, g, b] = rgb.slice(0, 3).map(value => { const c = value / 255; return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const samples = [];
  for (const element of [...timeline.querySelectorAll('*'), ...panel.querySelectorAll('*')]) {
    const own = [...element.childNodes].filter(node => node.nodeType === 3 && node.textContent.trim()).map(node => node.textContent.trim()).join(' ');
    const style = getComputedStyle(element);
    if (!own || !visible(element) || style.visibility !== 'visible') continue;
    const chain = [];
    for (let node = element; node; node = node.parentElement) chain.unshift(getComputedStyle(node).backgroundColor);
    const [high, low] = [luminance(paint(chain)), luminance(paint([...chain, style.color]))].sort((a, b) => b - a);
    samples.push({text: own.slice(0, 60), ratio: Math.round((high + 0.05) / (low + 0.05) * 100) / 100});
  }
  samples.sort((a, b) => a.ratio - b.ratio);
  const minimum = samples.length ? samples[0].ratio : 0;
  verify(samples.length > 20 && minimum >= 4.5, 'Text contrast ' + minimum + ':1 is below 4.5:1: ' + JSON.stringify(samples.slice(0, 3)));
  const report = {kind: 'result', passed: !failures.length, theme, cards: cards.length, text_samples: samples.length,
    minimum_contrast: minimum, lowest: samples.slice(0, 3)};
  if (failures.length) report.error = failures.join(' ');
  window.webkit.messageHandlers.pageCheck.postMessage(report);
})().catch(error => window.webkit.messageHandlers.pageCheck.postMessage({kind: 'failure', message: String(error && error.stack || error)}));
</script></body></html>'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scripts", type=Path, default=ROOT / "plugins/agent-coord/scripts",
                        help="Backend scripts to test, including an installed plugin's scripts directory.")
    parser.add_argument("--theme", choices=("dark", "light"), default="light", help="Workspace theme to render.")
    parser.add_argument("--screenshot", type=Path, help="Save the native WebKit result as a PNG.")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("This check requires macOS and the Swift compiler.")
    sys.path.insert(0, str(args.scripts.resolve()))
    from agent_coord.store import CoordinationStore
    from agent_coord.ui import _handler

    with tempfile.TemporaryDirectory(prefix="agent-message-webkit-") as directory:
        temporary = Path(directory)
        base_handler = _handler(CoordinationStore(temporary / "state.sqlite3"), None, None)
        page = PAGE.replace("THEME", args.theme).encode()

        class Handler(base_handler):
            def do_GET(self):
                if self.path == "/agent-message-check" and self._local_request():
                    self._send(HTTPStatus.OK, "text/html; charset=utf-8", page)
                else:
                    super().do_GET()

        binary = temporary / "webkit-page-check"
        subprocess.run(["swiftc", "-module-cache-path", str(ROOT / "build/macos/module-cache"),
                        str(Path(__file__).with_name("webkit_page_check.swift")), "-o", str(binary)],
                       check=True, timeout=180)
        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                # WebKit closes its connections when the check exits.
                if not isinstance(sys.exc_info()[1], ConnectionError):
                    super().handle_error(request, client_address)

        server = Server(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            command = [str(binary), f"http://127.0.0.1:{server.server_port}/agent-message-check"]
            if args.screenshot:
                args.screenshot.parent.mkdir(parents=True, exist_ok=True)
                command.append(str(args.screenshot.resolve()))
            result = subprocess.run(command, capture_output=True, text=True, timeout=60)
            print(result.stdout.strip())
            if result.returncode:
                print(result.stderr[-4000:], file=sys.stderr)
                return result.returncode
            rendered = json.loads(result.stdout.strip().splitlines()[-1])
            if rendered.get("theme") != args.theme:
                print(f"Rendered theme {rendered.get('theme')!r}, expected {args.theme!r}.", file=sys.stderr)
                return 1
            return 0
        finally:
            server.shutdown()
            server.server_close()
            worker.join(2)


if __name__ == "__main__":
    raise SystemExit(main())
